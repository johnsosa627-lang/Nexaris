"""El servicio que corre 24/7 en Easypanel.

    python -m fabrica.servicio

Variables de entorno (ver .env.example): MODO (papel | testnet | real), LIVE_TRADING,
BINANCE_API_KEY, BINANCE_API_SECRET, TELEGRAM_TOKEN, TELEGRAM_CHAT_ID, FABRICA_DATOS,
FABRICA_RESULTADOS, FABRICA_VIVO.
"""
import json
import logging
import os
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from logging.handlers import RotatingFileHandler
from typing import Callable, Optional
from zoneinfo import ZoneInfo

from .config import RAIZ, cargar_config
from .datos import tf_ms
from .examen import banco

log = logging.getLogger("fabrica")

# Alerta preventiva de drawdown (NO es un parámetro de trading: no cambia riesgo, stops ni frenos).
# Escalera de la cuenta de evaluación, medido desde el pico (el desafío usa límite 'trailing'):
#   4,0% = aviso preventivo (esta constante)  →  4,8% = Nexaris ya frena solo (margen_freno 0,8 × 6%)
#   →  6,0% = límite duro del desafío (perdida_total_pct). El aviso llega ANTES del más restrictivo.
ALERTA_DD_PCT = 4.0


def decidir_alerta_dd(caida_pct: float, alerta_activa: bool, umbral: float = ALERTA_DD_PCT):
    """Decide si mandar el aviso preventivo de drawdown y cuál es el nuevo estado del candado por episodio.
    Avisa UNA vez al cruzar el umbral hacia arriba; no repite hasta que la caída baja del umbral (se recupera).
    Devuelve (enviar: bool, nueva_alerta_activa: bool)."""
    if caida_pct >= umbral and not alerta_activa:
        return True, True
    if caida_pct < umbral and alerta_activa:
        return False, False
    return False, alerta_activa


def texto_error(e: Exception) -> str:
    """Aviso de Telegram para un error del bucle, en palabras simples cuando es un corte con Binance."""
    try:
        import ccxt
        corte = isinstance(e, ccxt.NetworkError)  # sin respuesta a tiempo, conexión cortada, Binance caído
    except ImportError:
        corte = False
    if corte:
        return "⚠️ Binance no respondió a tiempo. Vuelvo a intentar solo en 5 segundos, no hace falta que hagas nada."
    return f"⚠️ Error: {str(e)[:300]}"


class Servicio:
    def __init__(self, cfg: dict, liga, mercado, enviar: Callable[[str], None], reloj: Callable[[], float] = time.time,
                 lanzar_ciclo: Optional[Callable] = None, actualizar_datos: Optional[Callable] = None):
        self.cfg = cfg
        self.S = cfg["servicio"]
        self.liga = liga
        self.mercado = mercado
        self.enviar = enviar
        self.reloj = reloj
        self.tz = ZoneInfo(self.S["zona_horaria"])
        self._lanzar_ciclo = lanzar_ciclo or self._ciclo_en_subproceso
        self._actualizar_datos = actualizar_datos or self._datos_en_hilo
        self.ciclo_en_curso = None
        self.datos_en_curso = None
        self._arranque = True  # al prender: completar los datos que falten, sin esperar al día siguiente
        self._prendida_ms = int(reloj() * 1000)
        self._chequear = False  # chequeo de salud pendiente (después de cada descarga de datos)
        self._procesado = {}
        self._ultima_vigilancia = 0.0
        self._ultimo_radar = 0.0
        self._ultimo_clima = 0.0
        self.liga.e.setdefault("tareas", {})
        self.radar = None
        if cfg.get("radar", {}).get("activo"):
            from .radar import Radar
            self.radar = Radar(cfg, self.liga.e, mercado, enviar, reloj, carpeta=self.liga.carpeta)

    # ------------------------------------------------------------------ bucle
    def paso(self):
        self.liga.tick()
        self._velas()
        if self.reloj() - self._ultima_vigilancia >= self.cfg["liga"]["intervalo_vigilancia"]:
            self._ultima_vigilancia = self.reloj()
            self.liga.vigilar()
        self._clima()
        if self.radar and self.reloj() - self._ultimo_radar >= self.cfg["radar"]["intervalo_min"] * 60:
            self._ultimo_radar = self.reloj()
            self.radar.revisar()
            self.liga.guardar()
        self._agenda()

    def correr(self):
        while True:
            try:
                self.paso()
            except Exception as e:  # noqa: BLE001
                log.exception("Error en el bucle")
                self.liga._aviso_unico(f"error-{type(e).__name__}", texto_error(e))
            time.sleep(5)

    def _clima(self):
        """Cada 15 min: clima del mercado con las velas de 4 h de Bitcoin (alcista / bajista / lateral)."""
        c = self.cfg.get("clima") or {}
        if not c.get("activo") or self.reloj() - self._ultimo_clima < 15 * 60:
            return
        self._ultimo_clima = self.reloj()
        try:
            from .clima import clima_actual
            ahora_ms = int(self.reloj() * 1000)
            velas = self.mercado.velas("BTC/USDT:USDT", "4h", 400, ahora_ms)
            self.liga.actualizar_clima(clima_actual(velas, ahora_ms, c.get("adx_min", 20), c.get("ema", 200)))
        except Exception as e:  # noqa: BLE001 - sin clima, los bots operan como siempre
            log.warning("Clima: %s", e)

    def _velas(self):
        ahora_ms = int(self.reloj() * 1000) - 5_000  # 5 s de margen para que Binance cierre la vela
        for simbolo, tf in sorted(self.liga.mercados()):
            paso = tf_ms(tf)
            cerrada = (ahora_ms // paso) * paso - paso  # inicio de la última vela cerrada
            if self._procesado.get((simbolo, tf), 0) >= cerrada:
                continue
            velas = self.mercado.velas(simbolo, tf, self.cfg["liga"]["velas_historia"], int(self.reloj() * 1000))
            if len(velas) and int(velas["ts"].iloc[-1]) >= cerrada:
                self.liga.procesar_velas(simbolo, tf, velas)
                self._procesado[(simbolo, tf)] = cerrada

    # ------------------------------------------------------------------ agenda
    def _agenda(self):
        t = self.liga.e["tareas"]
        utc = datetime.fromtimestamp(self.reloj(), tz=timezone.utc)
        local = utc.astimezone(self.tz)
        hoy = utc.date().isoformat()

        if self.ciclo_en_curso is not None and self._ciclo_termino():
            self._al_terminar_ciclo()
        if self.datos_en_curso is not None and not self.datos_en_curso.is_alive():
            self.datos_en_curso = None
            self._chequear = True
            log.info("Actualización de datos terminada")

        toca_datos = t.get("datos") != hoy and utc.hour >= self.S["hora_actualizar_datos_utc"]
        if (toca_datos or self._arranque) and self.datos_en_curso is None:
            if toca_datos:
                t["datos"] = hoy
            self._arranque = False
            self.datos_en_curso = self._actualizar_datos()

        if t.get("revision") != hoy and utc.hour >= self.S["hora_revision_utc"]:
            t["revision"] = hoy
            self.liga.revisar()

        if self.ciclo_en_curso is None and self.datos_en_curso is None and t.get("ciclo_corriendo"):
            # había un ciclo andando cuando el sistema se apagó (por ejemplo, una actualización): se perdió
            self.enviar("🔁 El ciclo de la fábrica que estaba corriendo se cortó porque el sistema se reinició. "
                        "Lo vuelvo a arrancar solo.")
            self._arrancar_ciclo()

        semana = f"{utc.isocalendar()[0]}-{utc.isocalendar()[1]}"
        banco_vacio = not banco(self.cfg)
        toca_semanal = utc.weekday() == self.S["dia_ciclo_semanal"] and utc.hour >= self.S["hora_ciclo_utc"]
        # Primer ciclo: si no inventó nada (por ejemplo, faltaban datos), se reintenta una vez por día
        primera_vez = (banco_vacio and not t.get("primer_ciclo_ok") and t.get("primer_ciclo") != hoy
                       and not t.get("ciclo") and self._hay_datos())
        semanal = toca_semanal and t.get("ciclo") != semana
        if semanal and self.reloj() - t.get("ultimo_ciclo_fin", 0) < 24 * 3600:
            t["ciclo"] = semana  # un /ciclo a mano terminó hace menos de un día: ya cuenta como el de esta semana
            semanal = False
        if self.ciclo_en_curso is None and self.datos_en_curso is None and (semanal or primera_vez):
            if semanal:
                t["ciclo"] = semana
            else:
                t["primer_ciclo"] = hoy
            self._arrancar_ciclo()

        if self._chequear and self.datos_en_curso is None:
            self._chequear = False
            self.chequeo_salud(avisar=True)

        if local.hour >= self.S["hora_resumen"] and t.get("noche") != local.date().isoformat():
            t["noche"] = local.date().isoformat()
            resumen = self.liga.texto_noche()
            if (self.liga.e.get("maker_demo") or {}).get("cierres"):
                resumen += "\n\n" + self.liga.texto_maker()  # medición del TP maker si está corriendo en Demo
            self.enviar(resumen)

        # Alerta preventiva de drawdown: avisa UNA vez al cruzar el umbral y no repite hasta que se recupera.
        caida = self.liga.caida_desde_pico_pct()
        enviar_alerta, t["alerta_dd"] = decidir_alerta_dd(caida, bool(t.get("alerta_dd")))
        if enviar_alerta:
            self.enviar(f"⚠️ Aviso preventivo: la cuenta cayó {caida:.1f}% desde su máximo "
                        f"(aviso al {ALERTA_DD_PCT:.0f}%). Nexaris empieza a frenar solo al 4,8% y el límite del "
                        f"desafío es 6%. Todavía hay margen; te aviso para que estés al tanto.")
        self.liga.guardar()

    def chequeo_salud(self, avisar: bool = False) -> str:
        """Revisa datos, fábrica y disco. Con avisar=True manda Telegram solo si hay problemas (corre tras cada
        descarga de datos: al prender y una vez por día, así un problema que sigue se recuerda a diario)."""
        from . import salud
        try:
            r = salud.chequeo(self.cfg, int(self.reloj() * 1000), self.ciclo_en_curso is not None, self._prendida_ms,
                              list(self.liga.e["bots"].values()))
        except Exception as e:  # noqa: BLE001 - el chequeo nunca debe frenar el servicio
            log.exception("Falló el chequeo de salud")
            return f"🩺 No pude hacer el chequeo de salud: {e}"
        if avisar and r["problemas"]:
            self.enviar(salud.texto(r, completo=False))
        return salud.texto(r)

    def _arrancar_ciclo(self):
        self.enviar("🏭 Arranca un ciclo de la fábrica: inventar, filtrar y examinar estrategias nuevas. "
                    "Te aviso cuando termine.")
        self.ciclo_en_curso = self._lanzar_ciclo()
        # queda anotado: si el sistema se reinicia en el medio (actualización, caída), al prender lo retoma
        self.liga.e["tareas"]["ciclo_corriendo"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
        self.liga.guardar()

    def _inventadas_ultimo_ciclo(self) -> int:
        try:
            with open(os.path.join(self.cfg["salida"]["carpeta"], "ultimo_ciclo.txt"), encoding="utf-8") as f:
                carpeta = os.path.join(self.cfg["salida"]["carpeta"], f.read().strip())
            with open(os.path.join(carpeta, "embudo.json"), encoding="utf-8") as f:
                return int(json.load(f)["embudo"].get("inventadas", 0))
        except (OSError, ValueError, KeyError):
            return 0

    def _motivo_ciclo_vacio(self) -> str:
        try:
            with open(os.path.join(self.cfg["salida"]["carpeta"], "ultimo_ciclo.txt"), encoding="utf-8") as f:
                carpeta = os.path.join(self.cfg["salida"]["carpeta"], f.read().strip())
            with open(os.path.join(carpeta, "embudo.json"), encoding="utf-8") as f:
                mercados = json.load(f).get("por_mercado", [])
        except (OSError, ValueError):
            return "no encontré el detalle del ciclo"
        errores = [f"{m['simbolo'].split('/')[0]} {m['tf']}: {m['error']}" for m in mercados if m.get("error")]
        if not errores:
            return "ningún mercado dio error; revisá /salud"
        return "; ".join(errores[:4]) + (f" (y {len(errores) - 4} más)" if len(errores) > 4 else "")

    def _hay_datos(self) -> bool:
        carpeta = os.path.join(self.cfg["datos"]["carpeta"], "velas")
        return os.path.isdir(carpeta) and len(os.listdir(carpeta)) > 0

    def _ciclo_termino(self) -> bool:
        c = self.ciclo_en_curso
        return c.poll() is not None if hasattr(c, "poll") else not c.is_alive()

    def _al_terminar_ciclo(self):
        proceso, self.ciclo_en_curso = self.ciclo_en_curso, None
        self.liga.e["tareas"].pop("ciclo_corriendo", None)
        self.liga.e["tareas"]["ultimo_ciclo_fin"] = self.reloj()
        codigo = getattr(proceso, "returncode", 0)
        if codigo:  # el ciclo se cortó: lo que muestre /fabrica sería del ciclo anterior
            self.enviar(f"⚠️ El ciclo de la fábrica se cortó con un error (código {codigo}). "
                        "Se vuelve a intentar en el próximo turno; también podés mandar /ciclo.\n\n"
                        f"Detalle (mandale una foto de esto a quien te ayuda con el sistema):\n{self._error_del_ciclo()}")
            return
        if self._inventadas_ultimo_ciclo() > 0:
            self.liga.e["tareas"]["primer_ciclo_ok"] = True
        else:
            self.enviar("⚠️ Este ciclo no inventó NINGUNA estrategia, así que todo lo demás también da cero. "
                        f"Motivo: {self._motivo_ciclo_vacio()}. Se reintenta solo; también podés mandar /ciclo.")
        nuevos = self.liga.sincronizar_banco(banco(self.cfg))
        self.liga.completar_titulares()
        self.enviar(self.resumen_fabrica() + f"\n\nSe sumaron {len(nuevos)} suplente(s) nuevos a la liga.")
        self.enviar(self.liga.texto_semana() + "\n\n" + self.liga.texto_preparacion())

    def _error_del_ciclo(self) -> str:
        """Las últimas líneas del registro del ciclo (donde está el error), para verlas desde Telegram."""
        try:
            with open(os.path.join(self.liga.carpeta, "ultimo_ciclo.log"), encoding="utf-8", errors="replace") as f:
                lineas = [l.rstrip() for l in f if l.strip()]
        except OSError:
            return "(no encontré el registro del ciclo)"
        inicio = max((i for i, l in enumerate(lineas) if l.startswith("Traceback")), default=max(0, len(lineas) - 8))
        return "\n".join(lineas[inicio:][-12:])[-1500:]

    def _ciclo_en_subproceso(self):
        carpeta_log = self.liga.carpeta
        os.makedirs(carpeta_log, exist_ok=True)
        salida = open(os.path.join(carpeta_log, "ultimo_ciclo.log"), "w", encoding="utf-8")
        return subprocess.Popen([sys.executable, "-m", "fabrica.ciclo", "--procesos", str(self.S["procesos_ciclo"])],
                                stdout=salida, stderr=subprocess.STDOUT, cwd=str(RAIZ), env=os.environ.copy())

    def _datos_en_hilo(self):
        from .datos import actualizar

        def tarea():
            try:
                actualizar(self.cfg)
            except Exception as e:  # noqa: BLE001
                log.exception("Falló la actualización de datos")
                self.enviar(f"⚠️ No pude actualizar los datos de Binance: {e}")

        hilo = threading.Thread(target=tarea, name="datos", daemon=True)
        hilo.start()
        return hilo

    # ------------------------------------------------------------------ textos
    def resumen_fabrica(self) -> str:
        ruta = os.path.join(self.cfg["salida"]["carpeta"], "ultimo_ciclo.txt")
        if not os.path.exists(ruta):
            estado = "en curso" if self.ciclo_en_curso else "todavía no corrió"
            return f"🏭 La fábrica {estado}. Banco: {len(banco(self.cfg))} estrategias."
        with open(ruta, encoding="utf-8") as f:
            carpeta = os.path.join(self.cfg["salida"]["carpeta"], f.read().strip())
        with open(os.path.join(carpeta, "embudo.json"), encoding="utf-8") as f:
            e = json.load(f)["embudo"]
        examen = os.path.join(carpeta, "informe.txt")
        aprobaron = revision = ""
        if os.path.exists(examen):
            with open(examen, encoding="utf-8") as f:
                renglones = [l.strip() for l in f]
            aprobaron = next((l for l in renglones if l.startswith("Examen final")), "")
            revision = next((l for l in renglones if l.startswith("Revisión con datos nuevos")), "")
        conocidas = self._conocidas_aprobadas(carpeta)
        lineas = [f"🏭 Último ciclo de la fábrica ({os.path.basename(carpeta)}):",
                  f"Inventó {e['inventadas']} estrategias; {e['candidatas']} pasaron al colador.",
                  f"Pasaron cada filtro: " + " → ".join(str(e[k]) for k in sorted(e) if k[0].isdigit()), aprobaron,
                  revision, conocidas,
                  f"Banco total: {len(banco(self.cfg))} estrategias listas.",
                  "Ciclo en curso ahora." if self.ciclo_en_curso else
                  f"Próximo ciclo: el {['lunes', 'martes', 'miércoles', 'jueves', 'viernes', 'sábado', 'domingo'][self.S['dia_ciclo_semanal']]} "
                  f"a las {self.S['hora_ciclo_utc']}:00 UTC."]
        return "\n".join(l for l in lineas if l)

    @staticmethod
    def _conocidas_aprobadas(carpeta) -> str:
        """Qué estrategias famosas (o ganadoras en vivo) aprobaron el examen en ese ciclo, tal cual o mejoradas."""
        tal_cual, total = [], 0
        ruta = os.path.join(carpeta, "aprobadas")
        for nombre in sorted(os.listdir(ruta)) if os.path.isdir(ruta) else []:
            try:
                with open(os.path.join(ruta, nombre), encoding="utf-8") as f:
                    reg = json.load(f)
            except (OSError, ValueError):
                continue
            if not (reg.get("examen") or {}).get("aprobada"):
                continue
            total += 1
            famosa = (reg.get("estrategia") or {}).get("famosa")
            if famosa:
                tal_cual.append(f"  ⭐ {famosa} ({reg['simbolo'].split('/')[0]} {reg['tf']})")
        if not total:
            return ""
        if not tal_cual:
            return ("Estrategias conocidas que aprobaron tal cual: ninguna (las aprobadas son inventadas o "
                    "versiones mezcladas/mejoradas).")
        return "Estrategias conocidas que aprobaron tal cual:\n" + "\n".join(tal_cual[:8])

    # ------------------------------------------------------------------ comandos
    def registrar_comandos(self, tg):
        L = self.liga
        tg.registrar("/estado", lambda a: L.texto_estado())
        tg.registrar("/hoy", lambda a: L.texto_hoy())
        tg.registrar("/bots", lambda a: L.texto_bots())
        tg.registrar("/racha", lambda a: L.texto_racha())
        tg.registrar("/examen", lambda a: L.texto_examen())
        tg.registrar("/examen_prueba", self.cmd_examen_prueba)
        tg.registrar("/fabrica", lambda a: self.resumen_fabrica())
        tg.registrar("/informe", lambda a: L.texto_semana() + "\n\n" + self.resumen_fabrica() + "\n\n" + L.texto_preparacion())
        tg.registrar("/pausar", self.cmd_pausar)
        tg.registrar("/reanudar", self.cmd_reanudar)
        tg.registrar("/cerrar_todo", self.cmd_cerrar_todo)
        tg.registrar("/confirmar_real", self.cmd_confirmar_real)
        tg.registrar("/ciclo", self.cmd_ciclo)
        tg.registrar("/salud", lambda a: self.chequeo_salud())
        tg.registrar("/diagnostico", self.cmd_diagnostico)
        tg.registrar("/inteligencia", self.cmd_inteligencia)
        tg.registrar("/graduacion", lambda a: self.liga.texto_preparacion())
        tg.registrar("/maker", lambda a: L.texto_maker())
        tg.registrar("/radar", lambda a: self.radar.texto() if self.radar else "El radar externo está apagado (config.yaml).")
        tg.registrar("/clima", lambda a: L.texto_clima())
        tg.registrar("/noticias", lambda a: self.radar.texto_noticias() if self.radar else "El radar externo está apagado.")
        tg.registrar("/ayuda", lambda a: AYUDA)
        tg.registrar("/start", lambda a: AYUDA)

    def cmd_diagnostico(self, a=""):
        """Recalcula las señales de cada bot desde que entró en vivo (en segundo plano: tarda un poco)."""
        from . import diagnostico

        def tarea():
            try:
                bots = [dict(b) for b in self.liga.e["bots"].values()]
                self.enviar(diagnostico.texto(diagnostico.diagnosticar(self.cfg, bots, self.cfg["liga"]["velas_historia"])))
            except Exception as e:  # noqa: BLE001
                log.exception("Falló el diagnóstico")
                self.enviar(f"🔬 No pude hacer el diagnóstico: {e}")
        threading.Thread(target=tarea, name="diagnostico", daemon=True).start()
        return "🔬 Revisando las señales de cada bot. Tarda unos minutos; te mando el resultado."

    def cmd_examen_prueba(self, a=""):
        """¿Pasaría un examen de fondeo? Simula las reglas contra el historial del banco (en segundo plano)."""
        from . import probar_examen

        def tarea():
            try:
                self.enviar(probar_examen.texto(self.cfg))
            except Exception as e:  # noqa: BLE001
                log.exception("Falló la prueba del examen")
                self.enviar(f"🎓 No pude correr la prueba del examen: {e}")
        threading.Thread(target=tarea, name="examen_prueba", daemon=True).start()
        return "🎓 Probando si el sistema pasaría el examen de fondeo (con el historial). Te mando el resultado."

    def cmd_inteligencia(self, a=""):
        """Informe de inteligencia y supervisión (READ-ONLY): lee el estado y los datos y arma un tablero.
        NO abre/cierra/modifica operaciones, NO cambia estrategias, riesgo ni config. Corre en segundo plano."""
        from . import supervision

        def tarea():
            try:
                self.enviar(supervision.texto(self.cfg))
            except Exception as e:  # noqa: BLE001
                log.exception("Falló el informe de inteligencia")
                self.enviar(f"🧠 No pude armar el informe de inteligencia: {e}")
        threading.Thread(target=tarea, name="inteligencia", daemon=True).start()
        return "🧠 Armando el informe de inteligencia (solo lee, no toca nada). Te lo mando en un ratito."

    def cmd_ciclo(self, a=""):
        """Correr la fábrica ahora (no toca la plata: solo inventa y examina estrategias)."""
        if self.ciclo_en_curso is not None:
            return "🏭 Ya hay un ciclo de la fábrica en curso. Te aviso cuando termine."
        if self.datos_en_curso is not None:
            return "⏳ Estoy bajando los datos de Binance. Probá /ciclo de nuevo en un rato."
        if not self._hay_datos():
            return "Todavía no hay datos de precios para trabajar. Probá más tarde."
        self._arrancar_ciclo()
        return "✅ Listo, la fábrica arrancó (puede tardar varias horas)."

    def cmd_pausar(self, a=""):
        self.liga.e["pausado"] = True
        self.liga.guardar()
        return "⏸ Pausado: los titulares no abren operaciones nuevas. Las abiertas siguen con su stop. Para seguir: /reanudar"

    def cmd_reanudar(self, a=""):
        e = self.liga.e
        if e["apagado"]:
            if a != "confirmo":
                return (f"🛑 El sistema se apagó solo: {e['motivo_apagado']}.\nSi querés volver a prenderlo igual, "
                        "mandá: /reanudar confirmo")
            e.update(apagado=False, motivo_apagado="", pausado=False)
            e["cuenta"]["pico"] = e["cuenta"]["equity"]  # el freno total se mide desde ahora
            self.liga.guardar()
            return f"✅ Prendido de nuevo con {e['cuenta']['equity']:.2f} USDT."
        e["pausado"] = False
        self.liga.guardar()
        return "▶️ Reanudado."

    def cmd_cerrar_todo(self, a=""):
        self.liga.cerrar_todo("cierre manual (/cerrar_todo)")
        self.liga.e["pausado"] = True
        self.liga.guardar()
        return "🧹 Cerré todas las operaciones de los titulares y pausé. Para seguir: /reanudar"

    def cmd_confirmar_real(self, a=""):
        if self.liga.ejecutor_real is not None:
            self.liga.e["cuenta_real"]["confirmado"] = True
            self.liga.guardar()
            return ("💵 Confirmado: " + (", ".join(self.liga.bots_reales()) or "los bots que se ganen el lugar") + " opera con PLATA REAL "
                    f"(capital {self.liga.RP.get('capital', 50)} USDT, 1% de riesgo por operación). "
                    "Los demás bots siguen en la cuenta de práctica. Para frenarlo: /pausar")
        if self.liga.modo != "real":
            return "Esto solo sirve en modo real. Ahora estás en modo " + self.liga.modo + "."
        self.liga.e["real_confirmado"] = True
        self.liga.guardar()
        return "⚠️ Confirmado: los titulares operan con PLATA REAL, empezando con el capital de config.yaml."


AYUDA = ("Comandos:\n/estado — prendido o apagado, plata, práctica o real\n/hoy — resultado de hoy\n"
         "/bots — titulares y suplentes\n/racha — ganadas/perdidas de cada titular y cuánto falta para 20 ops\n"
         "/examen — examen de fondeo: cuánto falta para la meta y margen hasta los límites (si está prendido)\n"
         "/examen_prueba — ¿pasaría un examen de fondeo? (simula las reglas contra el historial)\n"
         "/fabrica — qué hizo la fábrica\n/informe — informe semanal\n"
         "/radar — qué pasa fuera del mercado (noticias, datos económicos)\n"
         "/noticias — qué hizo Bitcoin después de cada tipo de noticia (registro)\n"
         "/clima — clima del mercado (alcista, bajista o lateral) y qué titulares operan en él\n"
         "/ciclo — correr la fábrica ahora (inventar y examinar estrategias)\n"
         "/salud — chequeo: ¿datos completos? ¿la fábrica trabaja? ¿hay disco?\n"
         "/diagnostico — ¿hubo señales que no se operaron? (revisa cada bot)\n"
         "/inteligencia — informe de supervisión: cuenta, posiciones, mercado y escenarios (solo lee)\n"
         "/graduacion — ¿cuánto falta para poder usar plata real?\n"
         "/maker — medición del TP maker en Demo: % maker, comisiones y ahorro neto (si está activo)\n"
         "/pausar — no abrir operaciones nuevas\n/reanudar — seguir\n/cerrar_todo — cerrar todo y pausar")


def configurar_log(carpeta):
    os.makedirs(carpeta, exist_ok=True)
    fmt = logging.Formatter("%(asctime)s | %(levelname)s | %(message)s", "%Y-%m-%d %H:%M:%S")
    archivo = RotatingFileHandler(os.path.join(carpeta, "servicio.log"), maxBytes=3_000_000, backupCount=5, encoding="utf-8")
    archivo.setFormatter(fmt)
    consola = logging.StreamHandler()
    consola.setFormatter(fmt)
    raiz = logging.getLogger()
    raiz.setLevel(logging.INFO)
    raiz.handlers = [archivo, consola]


def tp_maker_permitido(pedido: bool, exchange: str, modo: str, fondeo_activo: bool) -> bool:
    """Triple candado del TP maker: SOLO puede funcionar en Binance Demo (práctica). Protegido por código:
    nunca en Bybit (HyroTrader), nunca con plata real (modo real), nunca en examen de fondeo. Ante CUALQUIER
    duda sobre exchange/modo/cuenta, devuelve False (apagado). Decide con lo que el propio bot tiene en el
    entorno, sin que nadie verifique a mano en qué cuenta corre."""
    return bool(pedido) and str(exchange).strip().lower() == "binance" \
        and str(modo).strip().lower() == "testnet" and not fondeo_activo


def main():
    from .ejecutor import EjecutorBinance, Mercado, crear_cliente_privado, ejecutor_para
    from .liga import Liga
    from .telegram import Telegram, limpiar_token
    cfg = cargar_config()
    carpeta_vivo = os.getenv("FABRICA_VIVO") or str(RAIZ / "vivo")
    configurar_log(carpeta_vivo)
    chat = os.getenv("TELEGRAM_CHAT_ID") or str(cfg.get("servicio", {}).get("telegram_chat_id") or "")
    token = limpiar_token(os.getenv("TELEGRAM_TOKEN", ""))
    tg = Telegram(token, chat.strip().rsplit("=", 1)[-1].strip())
    modo = (os.getenv("MODO") or "papel").strip().lower()
    exchange = (os.getenv("EXCHANGE") or "binance").strip().lower()  # 'bybit' = cuenta de fondeo (apagado por defecto)
    Ejecutor = ejecutor_para(exchange)
    clave, secreto = os.getenv("BINANCE_API_KEY", ""), os.getenv("BINANCE_API_SECRET", "")
    avisos = []
    if exchange not in ("binance", "bybit"):
        avisos.append(f"EXCHANGE '{exchange}' no existe; uso 'binance'.")
        exchange, Ejecutor = "binance", ejecutor_para("binance")
    if exchange == "bybit":
        avisos.append("⚠️ EXCHANGE=bybit: operando sobre Bybit (cuenta de fondeo), no sobre Binance.")
    if modo not in ("papel", "testnet", "real"):
        avisos.append(f"MODO '{modo}' no existe; uso 'papel'.")
        modo = "papel"
    if modo in ("testnet", "real") and not (clave and secreto):
        avisos.append(f"Faltan las claves de Binance para el modo {modo}: funciono en modo papel (simulado) mientras tanto.")
        modo = "papel"
    # ---------------------------------------------------------------- TRIPLE CANDADO del TP maker
    # El take-profit maker SOLO puede funcionar en Binance Demo (la cuenta de práctica). Protegido POR
    # CÓDIGO (no solo por config): nunca en Bybit (HyroTrader), nunca con plata real, nunca en examen de
    # fondeo. El bot detecta solo en qué cuenta corre (EXCHANGE/MODO/FONDEO) y ante CUALQUIER duda queda
    # apagado. Aunque config.yaml traiga tp_maker:true, la cuenta de fondeo y la real NO lo activan.
    tp_maker_pedido = bool(cfg["costos"].get("tp_maker", False))
    fondeo_activo = bool((cfg.get("fondeo") or {}).get("activo"))
    tp_maker = tp_maker_permitido(tp_maker_pedido, exchange, modo, fondeo_activo)  # <- único caso permitido
    if tp_maker_pedido and not tp_maker:
        avisos.append(f"🔒 Take-profit MAKER PEDIDO pero NO se activa (protegido por código): solo funciona en "
                      f"Binance Demo. Acá exchange={exchange}, modo={modo}, fondeo={'sí' if fondeo_activo else 'no'}. "
                      "Queda APAGADO para no tocar la cuenta de fondeo ni la real.")
    elif tp_maker:
        avisos.append("🏷️ Take-profit MAKER ACTIVO — SOLO en Binance Demo (práctica). Entradas y stops iguales; "
                      "si un límite no se llena, cae al cierre a mercado. La cuenta de fondeo y la real no se tocan.")
    ejecutor = None
    if modo in ("testnet", "real"):
        ejecutor = Ejecutor(crear_cliente_privado(modo, clave, secreto, exchange), cfg["riesgo"]["apalancamiento_max"],
                            cfg["costos"]["comision_pct"], tp_maker=tp_maker)
    if ejecutor is not None:
        try:
            saldo = ejecutor.saldo()
            log.info("Saldo en Binance Futuros (%s): %.2f USDT", modo, saldo)
            if saldo < float(cfg["riesgo"]["capital_inicial"]):
                avisos.append(f"En la billetera de Futuros de Binance ({modo}) hay {saldo:.2f} USDT y el sistema "
                              f"opera como si hubiera {cfg['riesgo']['capital_inicial']}: las órdenes pueden ser "
                              "rechazadas por falta de margen. Pasá USDT a la billetera de Futuros.")
        except Exception as e:  # noqa: BLE001
            avisos.append(f"No pude leer el saldo de Binance ({modo}): {str(e)[:200]}. Revisá las claves.")
    # Real parcial: solo los bots elegidos en config (real_parcial.bots) operan en la cuenta REAL de Binance
    ejecutor_real = None
    clave_r, secreto_r = os.getenv("BINANCE_REAL_API_KEY", "").strip(), os.getenv("BINANCE_REAL_API_SECRET", "").strip()
    if exchange != "binance":  # en el desafío de fondeo (Bybit) no se usa la cuenta real parcial de Binance
        clave_r = secreto_r = ""
    if clave_r and secreto_r and modo != "real":
        if os.getenv("LIVE_TRADING", "").strip().lower() != "true":
            avisos.append("Hay claves de la cuenta REAL pero falta LIVE_TRADING=true en la configuración: "
                          "por seguridad, ningún bot opera con plata real.")
        elif not ((cfg.get("real_parcial") or {}).get("bots") or ((cfg.get("real_parcial") or {}).get("auto") or {}).get("activo")):
            avisos.append("Hay claves de la cuenta REAL pero ningún bot elegido en config (real_parcial.bots).")
        else:
            # La cuenta REAL NUNCA usa TP maker: protegido por código, pase lo que pase en config.
            ejecutor_real = EjecutorBinance(crear_cliente_privado("real", clave_r, secreto_r),
                                            cfg["riesgo"]["apalancamiento_max"], cfg["costos"]["comision_pct"],
                                            tp_maker=False)
            try:
                saldo = ejecutor_real.saldo()
                log.info("Saldo en Binance Futuros (REAL): %.2f USDT", saldo)
                capital = float(cfg["real_parcial"].get("capital", 50))
                if saldo < capital:
                    avisos.append(f"💵 En la billetera de Futuros de la cuenta REAL hay {saldo:.2f} USDT y el bot "
                                  f"elegido opera como si hubiera {capital:g}: pasá USDT a Futuros o bajá real_parcial.capital.")
            except Exception as e:  # noqa: BLE001
                avisos.append(f"No pude leer el saldo de la cuenta REAL: {str(e)[:200]}. Revisá las claves reales.")
                ejecutor_real = None
    liga = Liga(cfg, carpeta_vivo, Mercado(), ejecutor, tg.enviar, modo=modo, ejecutor_real=ejecutor_real)
    if modo == "real" and os.getenv("LIVE_TRADING", "").strip().lower() != "true":
        liga.e.update(apagado=True, motivo_apagado="MODO=real necesita LIVE_TRADING=true en la configuración")
    servicio = Servicio(cfg, liga, liga.mercado, tg.enviar)
    servicio.registrar_comandos(tg)
    tg.iniciar()
    liga.sincronizar_banco(banco(cfg))
    liga.completar_titulares()
    for a in avisos:
        tg.enviar("⚠️ " + a)
    if modo == "real" and not liga.e["real_confirmado"] and not liga.e["apagado"]:
        tg.enviar("⚠️ Modo REAL: antes de operar con plata de verdad, confirmá con /confirmar_real")
    if ejecutor_real is not None and not liga.e["cuenta_real"].get("confirmado"):
        tg.enviar("💵 Listo para operar con PLATA REAL solo con: " + (", ".join(liga.bots_reales()) or "los que se lo ganen") +
                  f" (capital {cfg['real_parcial'].get('capital', 50)} USDT). Para activarlo mandá /confirmar_real")
    tg.enviar(f"🤖 Fábrica de bots prendida (modo {modo}).\n" + liga.texto_estado() + "\n\n" + AYUDA)
    servicio.correr()


if __name__ == "__main__":
    main()
