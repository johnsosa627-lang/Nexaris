"""La liga de bots: titulares (operan) y suplentes (practican en paralelo con plata de mentira).

- Titulares: hasta N, que no se parezcan entre sí (correlación < 0,5) y hasta 2 por moneda (pero una sola
  posición abierta por moneda a la vez: Binance junta todo lo de una moneda en una única posición).
  En modo testnet operan en la cuenta Demo de Binance; en modo papel, simulados.
- Suplentes: SIEMPRE simulados con precios reales (Binance permite una sola posición por moneda
  en una cuenta, así que no pueden compartir la cuenta con los titulares).
- Ascenso: un suplente reemplaza a un titular solo con suficientes operaciones en vivo y siendo
  claramente mejor (prueba estadística, no una racha).
- Jubilación: si la caída en vivo supera la peor prevista por Monte Carlo, o si los resultados
  se alejan mucho de lo que prometía el backtest.
- Protección de la cuenta: riesgo chico por operación (config), 3% abierto total, freno diario y freno total.
"""
import csv
import json
import logging
import os
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Callable, Optional

import pandas as pd

from . import cuenta as C
from .bots import (cierre_de_vela, distancia_rango, niveles, resultado, revisar_vela, senal_contraria,
                   senal_ultima_vela, usa_externos)
from .datos import tf_ms

log = logging.getLogger("fabrica")

COLUMNAS_CSV = ["fecha", "bot", "rol", "modo", "simbolo", "tf", "lado", "entrada", "salida", "cantidad",
                "r", "pnl_usdt", "motivo"]


def _t_media(rs) -> float:
    """Qué tan claramente el promedio de `rs` es mayor que cero (t de una muestra)."""
    import math
    import numpy as np
    a = np.asarray(rs, float)
    if len(a) < 2 or a.std(ddof=1) == 0:
        return 0.0
    return float(a.mean() / (a.std(ddof=1) / math.sqrt(len(a))))


def _moneda(simbolo):
    return simbolo.split("/")[0]


class Liga:
    def __init__(self, cfg: dict, carpeta: str, mercado, ejecutor=None, notificar: Callable[[str], None] = print,
                 reloj: Callable[[], float] = time.time, modo: str = "papel", ejecutor_real=None):
        self.cfg = cfg
        self.L = cfg["liga"]
        self.R = cfg["riesgo"]
        self.carpeta = carpeta
        self.mercado = mercado
        self.ejecutor = ejecutor          # solo para titulares en testnet/real
        self.ejecutor_real = ejecutor_real  # "real parcial": solo los bots elegidos operan con plata de verdad
        self.RP = cfg.get("real_parcial") or {}
        self.notificar = notificar
        self.reloj = reloj
        self.modo = modo
        c = cfg["costos"]
        self.comision, self.slippage = c["comision_pct"] / 100, c["slippage_pct"] / 100
        self.slip_stop = c.get("slippage_stop_pct", 0.03) / 100
        # Riesgo por operación: más bajo en modo examen de fondeo (para no pasarse de los límites de drawdown).
        f_fondeo = cfg.get("fondeo") or {}
        riesgo_op = float(f_fondeo.get("riesgo_pct", self.R["riesgo_por_operacion_pct"])) if f_fondeo.get("activo") \
            else float(self.R["riesgo_por_operacion_pct"])
        self.riesgo_frac = riesgo_op / 100
        self.ruta = os.path.join(carpeta, "estado_liga.json")
        self.ruta_csv = os.path.join(carpeta, "operaciones.csv")
        self._avisos = {}
        self._lock_guardar = threading.RLock()
        # En modo examen de fondeo el capital de arranque es el del desafío (ej. 5.000), no el capital_inicial
        # chico de Binance. Así las operaciones se dimensionan sobre la cuenta real del examen.
        capital = float(f_fondeo["capital"]) if f_fondeo.get("activo") and f_fondeo.get("capital") \
            else float(self.R["capital_inicial"])
        self.e = {"bots": {}, "pausado": False, "apagado": False, "motivo_apagado": "", "real_confirmado": False,
                  "cuenta": {"equity": capital, "pico": capital, "dia": "", "inicio_dia": capital,
                             "pnl_hoy": 0.0, "racha_hoy": 0, "freno_dia": ""}, "eventos": []}
        if os.path.exists(self.ruta):
            with open(self.ruta, encoding="utf-8") as f:
                guardado = json.load(f)
            self.e.update(guardado)
        cap_real = float(self.RP.get("capital", 50))
        self.e.setdefault("cuenta_real", {"equity": cap_real, "pico": cap_real, "dia": "", "inicio_dia": cap_real,
                                          "pnl_hoy": 0.0, "racha_hoy": 0, "freno_dia": "", "apagada": "",
                                          "confirmado": False})
        ahora_iso = self.ahora().isoformat(timespec="seconds")
        # desde cuándo practica este sistema (estados viejos: el bot o evento más antiguo que haya)
        fechas = [b.get("desde") for b in self.e["bots"].values() if b.get("desde")] + \
                 [ev.get("fecha") for ev in self.e.get("eventos", []) if ev.get("fecha")]
        if self.e.get("creado"):
            fechas.append(self.e["creado"])
        self.e["creado"] = min(fechas, key=lambda f: datetime.fromisoformat(f).timestamp()) if fechas else ahora_iso
        if modo == "testnet":
            self.e.setdefault("testnet_desde", ahora_iso)

    # ------------------------------------------------------------------ utilidades
    def guardar(self):
        # Lo llaman el bucle principal y los comandos de Telegram (otro hilo): de a uno, y cada hilo con su
        # archivo temporal (con uno solo compartido, el segundo os.replace fallaba con "No such file or directory")
        with self._lock_guardar:
            os.makedirs(self.carpeta, exist_ok=True)
            tmp = f"{self.ruta}.{threading.get_ident()}.tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self.e, f, indent=1, ensure_ascii=False)
            os.replace(tmp, self.ruta)

    def ahora(self) -> datetime:
        return datetime.fromtimestamp(self.reloj(), tz=timezone.utc)

    def hoy(self) -> str:
        return self.ahora().date().isoformat()

    def evento(self, texto: str, avisar: bool = True):
        self.e["eventos"] = (self.e["eventos"] + [{"fecha": self.ahora().isoformat(timespec="seconds"), "texto": texto}])[-300:]
        log.info(texto.replace("\n", " | "))
        if avisar:
            self.notificar(texto)

    def _aviso_unico(self, clave: str, texto: str):
        """Avisa una sola vez por día por cada tema (para no llenar Telegram)."""
        if self._avisos.get(clave) != self.hoy():
            self._avisos[clave] = self.hoy()
            self.evento(texto)

    def bots(self, rol: Optional[str] = None) -> list:
        return [b for b in self.e["bots"].values() if rol is None or b["rol"] == rol]

    def con_dinero(self, bot) -> bool:
        """¿Este titular opera (o tiene abierta) una posición en Binance? Una posición abierta en modo papel
        sigue simulada hasta cerrarse aunque después se pase a testnet/real: en el exchange no existe."""
        return self._ej(bot) is not None

    def _ej(self, bot):
        """Con qué cuenta de Binance opera este bot: la de práctica (o la del modo global), la REAL (si es uno de
        los elegidos para plata real) o ninguna (simulado). Una posición abierta sigue en la cuenta donde se abrió."""
        if bot["rol"] != "titular":
            return None
        pos = bot.get("posicion")
        if pos is not None:
            if pos.get("cuenta") == "real":
                return self.ejecutor_real
            return self.ejecutor if pos.get("modo", "papel") != "papel" else None
        return self.ejecutor_real if self.es_real(bot) else self.ejecutor

    def es_real(self, bot) -> bool:
        """¿Este bot abre su próxima operación con PLATA REAL? Solo si John lo eligió (config real_parcial.bots),
        hay claves reales, LIVE_TRADING=true, lo confirmó con /confirmar_real, ya gana practicando y la cuenta real
        no tiene frenos activados. Si algo falla, el bot sigue en la cuenta de práctica."""
        cr = self.e["cuenta_real"]
        return (self.ejecutor_real is not None and bot["rol"] == "titular" and bot["id"] in self.bots_reales()
                and cr.get("confirmado") and not cr.get("apagada") and not cr.get("freno_dia")
                and (bot.get("nivel") != "exploracion" or self.probada_en_practica(bot)))

    # ------------------------------------------------------------------ clima del mercado
    def clima(self) -> Optional[str]:
        c = self.e.get("clima") or {}
        return c.get("actual") if (self.cfg.get("clima") or {}).get("activo") else None

    def actualizar_clima(self, nuevo: Optional[str]):
        """Lo llama el servicio con el clima calculado de Bitcoin 4 h. Avisa cuando cambia."""
        if not nuevo:
            return
        c = self.e.setdefault("clima", {})
        anterior = c.get("actual")
        if nuevo != anterior:
            c.update(actual=nuevo, desde=self.ahora().isoformat(timespec="seconds"))
            if anterior and (self.cfg.get("clima") or {}).get("activo"):
                from .clima import ICONO
                frenados = [b["id"] for b in self.bots("titular") if self.no_gana_en_este_clima(b)]
                self.evento(f"🧭 Cambió el clima del mercado: de {anterior} a {ICONO.get(nuevo, '')} {nuevo.upper()}. "
                            + (f"No van a entrar en este clima (no ganan en él): {', '.join(frenados)}."
                               if frenados else "Todos los titulares ganan en este clima: siguen normal."))
            self.guardar()

    def no_gana_en_este_clima(self, bot) -> Optional[str]:
        """Motivo para no entrar si el bot NO gana en el clima actual (en sus pruebas o en vivo); si no, None."""
        clima = self.clima()
        if not clima:
            return None
        cc = self.cfg.get("clima") or {}
        vivo = [t["r"] for t in bot["trades"] if t.get("clima") == clima]
        if len(vivo) >= cc.get("min_ops_vivo", 5):  # con suficiente experiencia en vivo, manda lo vivido
            if sum(vivo) / len(vivo) <= 0:
                return f"clima {clima}: en vivo pierde en este clima ({len(vivo)} operaciones)"
            return None
        prueba = (bot.get("por_clima") or {}).get(clima)
        if prueba and prueba["n"] >= cc.get("min_ops_pruebas", 20) and prueba["r"] <= 0:
            return f"clima {clima}: en sus pruebas perdía en este clima ({prueba['n']} operaciones, {prueba['r']:+.2f}R)"
        return None

    def texto_clima(self) -> str:
        from .clima import ICONO
        clima = self.clima()
        if not clima:
            return "🧭 Clima del mercado: todavía sin medir (o apagado en config.yaml)."
        c = self.e.get("clima") or {}
        lineas = [f"🧭 Clima del mercado (Bitcoin 4 h): {ICONO.get(clima, '')} {clima.upper()} desde {c.get('desde', '?')[:16]}."]
        for b in self.bots("titular"):
            motivo = self.no_gana_en_este_clima(b)
            p = (b.get("por_clima") or {}).get(clima)
            pruebas = f"pruebas {p['r']:+.2f}R en {p['n']}" if p else "sin datos en sus pruebas"
            lineas.append(f"• {b['id']} {_moneda(b['simbolo'])} {b['tf']}: {'⛔ ' + motivo if motivo else '✅ opera'} ({pruebas})")
        lineas.append("Alcista/bajista = Bitcoin con tendencia (ADX alto) arriba/abajo de su media de 200; lateral = sin tendencia.")
        return "\n".join(lineas)

    def factor_riesgo(self, bot) -> float:
        """Riesgo por bot según lo que demostró en vivo (APAGADO salvo que John lo active en config.yaml):
        con muchas operaciones y ganancia comprobada arriesga más; si en vivo pierde, menos. El tope de riesgo
        abierto total y los frenos no cambian."""
        rb = self.cfg.get("riesgo_por_bot") or {}
        if not rb.get("activo"):
            return 1.0
        rs = [t["r"] for t in bot["trades"]]
        if len(rs) < rb.get("min_operaciones", 20):
            return 1.0
        if sum(rs) / len(rs) <= 0:
            return float(rb.get("factor_malo", 0.5))
        if _t_media(rs) >= rb.get("t_minimo", 2.0):
            return float(rb.get("factor_bueno", 1.5))
        return 1.0

    def bots_reales(self) -> list:
        """Los elegidos a mano (real_parcial.bots) más los que pasaron solos por ganar en vivo."""
        return list(dict.fromkeys(list(self.RP.get("bots") or []) + list(self.e["cuenta_real"].get("auto") or [])))

    def gana_para_real(self, bot) -> bool:
        """¿Demostró en vivo (práctica + real) que gana lo suficiente para operar con plata real?"""
        a = self.RP.get("auto") or {}
        rs = [t["r"] for t in bot["trades"]]
        return len(rs) >= a.get("min_operaciones", 10) and sum(rs) / len(rs) >= a.get("min_r_promedio", 0.2)

    def _actualizar_reales(self):
        """Pasa a plata real (solo) a los titulares que ganan en vivo, y devuelve a la demo a los que dejaron de
        ganar. Todos comparten el mismo capital real y sus frenos: más bots = más operaciones, no más riesgo."""
        if self.ejecutor_real is None or not (self.RP.get("auto") or {}).get("activo"):
            return
        cr = self.e["cuenta_real"]
        auto = list(cr.get("auto") or [])
        for bot in self.bots("titular"):
            if bot["id"] not in auto and bot["id"] not in (self.RP.get("bots") or []) and self.gana_para_real(bot):
                auto.append(bot["id"])
                rs = [t["r"] for t in bot["trades"]]
                self.evento(f"💵⬆️ {bot['id']} ({_moneda(bot['simbolo'])} {bot['tf']}) pasa a operar con PLATA REAL: "
                            f"{len(rs)} operaciones en vivo con promedio {sum(rs) / len(rs):+.2f}R.")
        for bid in list(auto):
            bot = self.e["bots"].get(bid)
            if bot is None or bot["rol"] != "titular" or not self.gana_para_real(bot):
                if bot is not None and bot.get("posicion") and bot["posicion"].get("cuenta") == "real":
                    continue  # que termine su operación real primero
                auto.remove(bid)
                if bot is not None:
                    self.evento(f"💵⬇️ {bid} ({_moneda(bot['simbolo'])} {bot['tf']}) vuelve a la cuenta de práctica: "
                                "dejó de ganar lo suficiente (o dejó de ser titular).")
        cr["auto"] = auto

    def capital(self) -> float:
        # En modo examen de fondeo el riesgo se calcula sobre el capital del desafío (ej. 5.000), no sobre
        # capital_inicial ni el saldo real de la cuenta demo (que puede ser mayor).
        f = self.cfg.get("fondeo") or {}
        base = float(f.get("capital")) if f.get("activo") and f.get("capital") else float(self.R["capital_inicial"])
        return C.capital_base(base, self.e["cuenta"]["equity"])

    def apalancamiento(self) -> float:
        """Tope de apalancamiento para el tamaño de la operación. En modo examen de fondeo se puede fijar uno
        propio (`fondeo.apalancamiento`) sin tocar el de la cuenta de Binance; por defecto es el mismo (3x), así
        que NO cambia nada hasta que John decida subirlo con datos. NO sube el riesgo por operación (eso lo marca
        el stop y el `riesgo_pct`): solo evita que el tope achique una operación de stop muy ajustado."""
        f = self.cfg.get("fondeo") or {}
        if f.get("activo") and f.get("apalancamiento"):
            return float(f["apalancamiento"])
        return float(self.R["apalancamiento_max"])

    def retornos_bt(self, bot) -> list:
        if bot.get("r_backtest"):
            return [r * self.riesgo_frac for r in bot["r_backtest"]]
        return bot.get("retornos_backtest", [])

    # ------------------------------------------------------------------ banco y titulares
    def _hacer_lugar_por_moneda(self, tope: int) -> int:
        """Si una moneda tiene más suplentes que el tope, saca los que todavía no operaron (vuelven al banco y
        pueden volver a entrar más adelante). Así hay lugar para las otras monedas."""
        sacados = 0
        for simbolo in {b["simbolo"] for b in self.bots("suplente")}:
            de_la_moneda = sorted((b for b in self.bots("suplente") if b["simbolo"] == simbolo),
                                  key=lambda b: (bool(b["trades"]), b["posicion"] is not None, b.get("fitness", 0.0)),
                                  reverse=True)
            for bot in de_la_moneda[tope:]:
                if not bot["trades"] and bot["posicion"] is None:
                    del self.e["bots"][bot["id"]]
                    sacados += 1
        return sacados

    def _parecidas(self, a: dict, b: dict) -> bool:
        """¿Hacen casi lo mismo? Misma moneda y temporalidad, y las mismas reglas de entrada o resultados
        diarios casi iguales. Dos así ganan y pierden juntas: cuentan doble y no enseñan nada nuevo."""
        if a["simbolo"] != b["simbolo"] or a["tf"] != b["tf"]:
            return False
        if a["estrategia"].get("reglas") == b["estrategia"].get("reglas"):
            return True
        # en vivo hacen lo mismo: entran juntas (mismo lado y precio) en casi todas sus operaciones
        ea = {(t.get("lado"), round(float(t.get("entrada", 0)), 8)) for t in a.get("trades") or []}
        eb = {(t.get("lado"), round(float(t.get("entrada", 0)), 8)) for t in b.get("trades") or []}
        comunes = len(ea & eb)
        if comunes >= 2 and comunes >= 0.8 * min(len(ea), len(eb)):
            return True
        umbral = self.L.get("max_correlacion_suplentes", 0.8)
        return C.correlacion(a.get("retornos_diarios") or {}, b.get("retornos_diarios") or {}) >= umbral

    def _sacar_repetidas(self) -> int:
        """Deja una sola de cada grupo de estrategias parecidas: primero los titulares, después la que más operó."""
        quedan, sacados = [], 0
        orden = self.bots("titular") + sorted(self.bots("suplente"), key=lambda b: (len(b["trades"]), b.get("fitness", 0.0)),
                                              reverse=True)
        for bot in orden:
            if bot["rol"] == "suplente" and bot["posicion"] is None and any(self._parecidas(bot, q) for q in quedan):
                del self.e["bots"][bot["id"]]
                sacados += 1
            else:
                quedan.append(bot)
        return sacados

    def _por_variedad(self, registros: list) -> list:
        """Ordena los candidatos para cubrir primero las monedas y temporalidades que faltan en la liga.
        Así el equipo opera en más mercados distintos (más robusto), sin bajar la calidad: dentro de cada
        combinación siguen primero los que van mejor con datos nuevos (ya vienen ordenados así del banco)."""
        presentes = {(b["simbolo"], b["tf"]) for b in self.bots("titular") + self.bots("suplente")}
        vistos = dict.fromkeys(presentes, 1)
        orden = []
        for i, reg in enumerate(registros):
            clave = (reg["simbolo"], reg["tf"])
            cuantos = vistos.get(clave, 0)
            vistos[clave] = cuantos + 1
            orden.append((cuantos, i, reg))  # menos repetida esa moneda+tf = antes; empate: orden del banco
        return [reg for _, _, reg in sorted(orden, key=lambda x: (x[0], x[1]))]

    def sincronizar_banco(self, registros: list) -> list:
        tope = self.L.get("max_suplentes_por_moneda") or self.L["max_suplentes"]
        repetidas = self._sacar_repetidas()
        sacados = self._hacer_lugar_por_moneda(tope)
        registros = self._por_variedad(registros)
        nuevos = []
        for reg in registros:
            if reg["id"] in self.e["bots"]:
                if reg.get("por_clima") and not self.e["bots"][reg["id"]].get("por_clima"):
                    self.e["bots"][reg["id"]]["por_clima"] = reg["por_clima"]
                continue
            if len(self.bots("suplente")) >= self.L["max_suplentes"]:
                break
            if sum(b["simbolo"] == reg["simbolo"] for b in self.bots("suplente")) >= tope:
                continue  # esa moneda ya tiene sus lugares: le toca a otra
            if any(self._parecidas(reg, b) for b in self.bots("titular") + self.bots("suplente")):
                continue  # ya hay una que hace casi lo mismo
            self.e["bots"][reg["id"]] = {
                "id": reg["id"], "rol": "suplente", "simbolo": reg["simbolo"], "tf": reg["tf"],
                "estrategia": reg["estrategia"], "explicacion": reg.get("explicacion", ""),
                "fitness": reg.get("fitness", 0.0), "nivel": reg.get("nivel", "estricto"),
                "mc_dd": (reg.get("montecarlo") or {}).get("drawdown_p95_pct", self.cfg["filtros"]["max_drawdown_pct"]),
                "r_backtest": reg.get("r_backtest", []), "retornos_backtest": reg.get("retornos_backtest", []),
                "retornos_diarios": reg.get("retornos_diarios", {}), "por_clima": reg.get("por_clima") or {},
                "posicion": None, "trades": [], "ultima_vela_ts": 0,
                "desde": self.ahora().isoformat(timespec="seconds"), "motivo_jubilacion": ""}
            nuevos.append(reg["id"])
        if repetidas:
            self.evento(f"🧹 {repetidas} suplente(s) que repetían a otra estrategia (mismas señales) salieron de la liga.",
                        avisar=False)
        if nuevos:
            self.evento(f"🆕 {len(nuevos)} estrategia(s) nueva(s) del banco entran como suplentes."
                        + (f" ({sacados} sin operaciones volvieron al banco para dar lugar a otras monedas.)"
                           if sacados else ""), avisar=False)
        self.guardar()
        return nuevos

    def elegible(self, bot, excluir: Optional[str] = None) -> bool:
        if bot["rol"] != "suplente" or bot["posicion"] is not None:
            return False
        if bot.get("nivel") == "exploracion" and self.modo == "real" and not self.graduado(bot):
            return False  # las de filtros flojos solo van a plata real si se graduaron operando en vivo
        if bot.get("nivel") == "exploracion" and not self.probada_en_practica(bot):
            return False  # una 🧪 primero tiene que ganar practicando como suplente
        if bot.get("no_operable") or not self.operable(bot):
            return False  # con este capital no llega al mínimo de Binance: no ocupa un lugar de titular
        titulares = [t for t in self.bots("titular") if t["id"] != excluir]
        if sum(t["simbolo"] == bot["simbolo"] for t in titulares) >= self.L.get("max_titulares_por_moneda", 1):
            return False  # pocos por moneda: igual opera de a una posición por moneda (ver _abrir)
        if any(self._parecidas(bot, t) for t in titulares):
            return False
        if any(abs(C.correlacion(bot["retornos_diarios"], t["retornos_diarios"])) >= self.L["max_correlacion"]
               for t in titulares):
            return False
        return not self.debe_jubilarse(bot)[0]

    def probada_en_practica(self, bot) -> bool:
        """¿Una 🧪 ya mostró en vivo (simulado o no) que gana? Mínimo de operaciones y promedio de R positivo."""
        rs = [t["r"] for t in bot["trades"]]
        return (len(rs) >= self.L.get("exploracion_min_ops_titular", 5)
                and sum(rs) / len(rs) > self.L.get("exploracion_min_r_titular", 0.0))

    def _bajar_titulares_que_pierden(self):
        """Titulares 🧪 que en vivo pierden en promedio vuelven a suplentes: siguen practicando simulados y
        recuperan el lugar si mejoran. Así los lugares de titular quedan para las que van ganando."""
        minimo = self.L.get("exploracion_min_ops_titular", 5)
        for tit in self.bots("titular"):
            if tit.get("nivel") != "exploracion" or tit["posicion"] is not None or len(tit["trades"]) < minimo:
                continue
            if not self.probada_en_practica(tit):
                rs = [t["r"] for t in tit["trades"]]
                tit["rol"] = "suplente"
                self.evento(f"↩️ {tit['id']} ({_moneda(tit['simbolo'])} {tit['tf']}) vuelve a suplente: en vivo lleva "
                            f"{len(rs)} operaciones con un promedio de {sum(rs) / len(rs):+.2f}R. Sigue practicando "
                            f"simulado y vuelve a titular si mejora.")

    def operable(self, bot) -> bool:
        """¿Puede operar con el capital actual respetando el riesgo por operación y el mínimo de Binance?"""
        try:
            _, min_nocional = self.mercado.limites(bot["simbolo"])
        except Exception:  # noqa: BLE001 - sin datos del mercado no se descarta
            return True
        if not min_nocional:
            return True
        capital = self.capital()
        maximo = capital * self.apalancamiento()
        if min_nocional > maximo:
            return False
        s = bot["estrategia"]["salidas"]
        if s["stop_tipo"] == "pct":  # con stop en %, el tamaño de la operación se sabe de antemano
            return min(capital * self.riesgo_frac / (s["stop"] / 100), maximo) >= min_nocional
        return True  # stop en ATR: depende del momento; si no alcanza, lo detecta al operar

    def completar_titulares(self):
        self._bajar_titulares_que_pierden()  # también al prender y al terminar un ciclo, no solo en la revisión diaria
        # Primero las que pasaron los filtros estrictos; las de exploración solo si sobra lugar
        candidatos = sorted(self.bots("suplente"), key=lambda b: (b.get("nivel") != "exploracion", b["fitness"]),
                            reverse=True)
        for bot in candidatos:
            if len(self.bots("titular")) >= self.L["max_titulares"]:
                break
            if self.elegible(bot):
                self._ascender(bot, "lugar libre en el equipo titular")
        self._ceder_lugar_a_probadas()
        self._actualizar_reales()
        self.guardar()

    def _r_medio(self, bot) -> float:
        rs = [t["r"] for t in bot["trades"]]
        return sum(rs) / len(rs) if rs else 0.0

    def _ceder_lugar_a_probadas(self):
        """Una 🧪 que ya ganó practicando y no entra por falta de lugar (en su moneda o en el equipo) reemplaza
        a un titular 🧪 que todavía no demostró nada en vivo."""
        probadas = sorted((b for b in self.bots("suplente")
                           if b.get("nivel") == "exploracion" and self.probada_en_practica(b)),
                          key=self._r_medio, reverse=True)
        for sup in probadas:
            sin_probar = sorted((t for t in self.bots("titular") if t.get("nivel") == "exploracion"
                                 and t["posicion"] is None and not self.probada_en_practica(t)),
                                key=lambda t: (t["simbolo"] != sup["simbolo"], self._r_medio(t)))
            for tit in sin_probar:
                lleno = len(self.bots("titular")) >= self.L["max_titulares"]
                if tit["simbolo"] != sup["simbolo"] and not lleno:
                    continue  # hay lugar en el equipo: si no entra es por otra razón (correlación, mínimo de Binance)
                if self.elegible(sup, excluir=tit["id"]):
                    tit["rol"] = "suplente"
                    self.evento(f"🔄 {tit['id']} ({_moneda(tit['simbolo'])} {tit['tf']}) vuelve a suplente: le deja el "
                                f"lugar a {sup['id']}, que ya gana practicando ({len(sup['trades'])} operaciones, "
                                f"promedio {self._r_medio(sup):+.2f}R).")
                    self._ascender(sup, "ya gana practicando y reemplaza a un titular sin resultados todavía")
                    break

    def _ascender(self, bot, motivo):
        bot["rol"] = "titular"
        bot["titular_desde"] = self.ahora().isoformat(timespec="seconds")
        for ej in (self.ejecutor, self.ejecutor_real if bot["id"] in self.bots_reales() else None):
            if ej is not None:
                ej.preparar(bot["simbolo"])
        prueba = " 🧪 (en prueba: filtros flojos, solo práctica)" if bot.get("nivel") == "exploracion" else ""
        self.evento(f"⬆️ {bot['id']} ({_moneda(bot['simbolo'])} {bot['tf']}) pasa a TITULAR{prueba}: {motivo}.\n"
                    f"Qué hace: {bot['explicacion']}")

    def debe_jubilarse(self, bot):
        rets = [t["retorno"] for t in bot["trades"]]
        if not rets:
            return False, ""
        dd = C.drawdown_pct(rets)
        if dd > bot["mc_dd"]:
            return True, f"su caída en vivo ({dd:.1f}%) superó la peor que había previsto Monte Carlo ({bot['mc_dd']:.1f}%)"
        if len(rets) >= self.L["min_operaciones_control"]:
            z = C.z_contra_backtest(rets, self.retornos_bt(bot))
            if z < self.L["z_jubilacion"]:
                return True, (f"después de {len(rets)} operaciones, sus resultados están muy por debajo de lo que "
                              f"prometía el backtest (prueba estadística z = {z:.1f})")
        return False, ""

    def revisar(self):
        """Revisión diaria: jubilaciones, ascensos y lugares libres."""
        for bot in self.bots("titular") + self.bots("suplente"):
            jubilar, motivo = self.debe_jubilarse(bot)
            if jubilar:
                if bot["posicion"] is not None:
                    self._cerrar(bot, "jubilación")
                era = bot["rol"]
                bot["rol"], bot["motivo_jubilacion"] = "jubilado", motivo
                self.evento(f"👴 {bot['id']} ({_moneda(bot['simbolo'])} {bot['tf']}) se jubila ({era}): {motivo}.",
                            avisar=(era == "titular"))
        # Titulares que una y otra vez no llegan al mínimo de Binance: dejan su lugar a otro
        for tit in self.bots("titular"):
            if tit.get("omitidas_seguidas", 0) >= self.L.get("max_senales_sin_operar", 3) and tit["posicion"] is None:
                tit["rol"], tit["no_operable"] = "suplente", True
                self.evento(f"↩️ {tit['id']} ({_moneda(tit['simbolo'])}) vuelve a suplente: con {self.capital():.2f} USDT "
                            f"no llega al mínimo de Binance en sus operaciones. Dejo su lugar a otro bot.")
        minimo = self.L["min_operaciones_ascenso"]
        for tit in self.bots("titular"):
            if tit["posicion"] is not None or len(tit["trades"]) < minimo:
                continue
            rets_t = [t["retorno"] for t in tit["trades"]]
            mejor, mejor_t = None, self.L["t_minimo_ascenso"]
            for sup in self.bots("suplente"):
                if len(sup["trades"]) < minimo or not self.elegible(sup, excluir=tit["id"]):
                    continue
                t = C.t_welch([x["retorno"] for x in sup["trades"]], rets_t)
                if t >= mejor_t:
                    mejor, mejor_t = sup, t
            if mejor:
                tit["rol"] = "suplente"
                self.evento(f"🔄 {tit['id']} vuelve al banco de suplentes: {mejor['id']} fue claramente mejor "
                            f"en vivo (t = {mejor_t:.1f}, con {len(mejor['trades'])} operaciones).")
                self._ascender(mejor, "fue claramente mejor que el titular que reemplaza")
        self._bajar_titulares_que_pierden()
        self.completar_titulares()
        self.e["ultima_revision"] = self.hoy()
        self.guardar()

    # ------------------------------------------------------------------ día y frenos
    def tick(self):
        for c in (self.e["cuenta"], self.e["cuenta_real"]):
            if c["dia"] != self.hoy():
                c.update(dia=self.hoy(), inicio_dia=c["equity"], pnl_hoy=0.0, racha_hoy=0, freno_dia="")
                self.guardar()

    def puede_operar(self) -> Optional[str]:
        """None si los titulares pueden abrir operaciones; si no, el motivo."""
        if self.e["apagado"]:
            return "apagado: " + self.e["motivo_apagado"]
        if self.e["pausado"]:
            return "pausado"
        if self.modo == "real" and not self.e["real_confirmado"]:
            return "modo real sin confirmar por Telegram"
        if self.e["cuenta"]["freno_dia"]:
            return "freno diario: " + self.e["cuenta"]["freno_dia"]
        radar = self.e.get("radar") or {}
        if radar.get("hasta", 0) > self.reloj():
            return "radar externo: " + radar.get("motivo", "")
        return None

    def _limites_frenos(self):
        """(% diario, % total) para frenar la cuenta principal. En modo examen de fondeo usa los límites
        del examen con un margen de seguridad: frena ANTES del límite real para no reventar el examen.
        Con el modo examen apagado devuelve los de siempre (no cambia nada)."""
        dia = float(self.R["perdida_max_dia_pct"])
        total = float(self.R["caida_max_desde_pico_pct"])
        f = self.cfg.get("fondeo") or {}
        if f.get("activo"):
            margen = float(f.get("margen_freno", 0.8))
            dia = min(dia, float(f.get("perdida_dia_pct", 4.0)) * margen)
            total = min(total, float(f.get("perdida_total_pct", 6.0)) * margen)
        return dia, total

    def _taper_examen(self):
        """Freno gradual del drawdown (solo en modo examen): achica el riesgo a medida que la cuenta principal
        cae desde su máximo, para no reventar el límite total. Fuera del examen devuelve 1.0 (no cambia nada)."""
        f = self.cfg.get("fondeo") or {}
        if not f.get("activo"):
            return 1.0
        from . import fondeo
        c = self.e["cuenta"]
        caida = (c["pico"] - c["equity"]) / c["pico"] if c.get("pico") else 0.0
        return fondeo.taper(caida, float(f.get("perdida_total_pct", 6.0)) / 100.0, float(f.get("taper_piso", 0.25)))

    def _controlar_cuenta(self):
        c = self.e["cuenta"]
        dia_pct, total_pct = self._limites_frenos()
        if not c["freno_dia"]:
            motivo = C.freno_diario(c["pnl_hoy"], c["racha_hoy"], c["inicio_dia"],
                                    dia_pct, self.R["perdidas_seguidas_max_dia"])
            if motivo:
                c["freno_dia"] = motivo
                self.evento(f"🧯 Freno diario: {motivo}. No abro más operaciones hasta mañana (las abiertas siguen con su stop).")
        cr = self.e["cuenta_real"]
        if not cr["freno_dia"]:
            motivo = C.freno_diario(cr["pnl_hoy"], cr["racha_hoy"], cr["inicio_dia"],
                                    self.R["perdida_max_dia_pct"], self.R["perdidas_seguidas_max_dia"])
            if motivo:
                cr["freno_dia"] = motivo
                self.evento(f"🧯💵 Freno diario de la cuenta REAL: {motivo}. Hasta mañana los bots elegidos siguen "
                            "en la cuenta de práctica.")
        if not cr.get("apagada") and C.freno_total(cr["equity"], cr["pico"], self.R["caida_max_desde_pico_pct"]):
            caida = (cr["pico"] - cr["equity"]) / cr["pico"] * 100
            cr["apagada"] = f"la cuenta real cayó {caida:.1f}% desde su máximo"
            self.evento(f"🛑💵 FRENO TOTAL de la cuenta REAL: cayó {caida:.1f}% ({cr['pico']:.2f} → {cr['equity']:.2f} "
                        "USDT). No abro más operaciones con plata real; las abiertas siguen con su stop. Todo sigue en "
                        "la cuenta de práctica.")
        if not self.e["apagado"] and C.freno_total(c["equity"], c["pico"], total_pct):
            caida = (c["pico"] - c["equity"]) / c["pico"] * 100
            self.cerrar_todo("freno total")
            self.e.update(apagado=True, motivo_apagado=f"la cuenta cayó {caida:.1f}% desde su máximo")
            self.evento(f"🛑 FRENO TOTAL: la cuenta cayó {caida:.1f}% desde su máximo ({c['pico']:.2f} → "
                        f"{c['equity']:.2f} USDT). Cerré todo y me apagué. Para volver: /reanudar confirmo")

    # ------------------------------------------------------------------ velas
    def mercados(self) -> set:
        return {(b["simbolo"], b["tf"]) for b in self.bots() if b["rol"] in ("titular", "suplente")}

    def procesar_velas(self, simbolo: str, tf: str, velas: pd.DataFrame):
        """Llamar cuando cierra una vela nueva de (simbolo, tf). `velas` = historia de velas cerradas."""
        if velas.empty:
            return
        ultima_ts = int(velas["ts"].iloc[-1])
        fresca = self.reloj() * 1000 - (ultima_ts + tf_ms(tf)) <= tf_ms(tf)
        externos_cache = None
        for bot in [b for b in self.bots() if b["rol"] in ("titular", "suplente") and b["simbolo"] == simbolo and b["tf"] == tf]:
            if not bot["ultima_vela_ts"]:
                # Recién llegado: arranca desde la próxima vela. Si operara la señal de una vela que cerró antes de
                # que entrara, lo haría tarde (y en simulado al precio de cierre ya pasado, que es ventaja falsa).
                bot["ultima_vela_ts"] = ultima_ts
                continue
            nuevas = velas[velas["ts"] > bot["ultima_vela_ts"]]
            for vela in nuevas.to_dict("records"):
                self._gestionar(bot, vela)
                bot["ultima_vela_ts"] = int(vela["ts"])
            if not (len(nuevas) and fresca and bot["rol"] in ("titular", "suplente")):
                continue
            if bot["posicion"] is not None and not bot["estrategia"]["salidas"].get("salida_contraria"):
                continue
            externos = None
            if usa_externos(bot["estrategia"]):
                if externos_cache is None:
                    externos_cache = self._externos(simbolo, tf, velas)
                externos = externos_cache
            if bot["posicion"] is not None:
                # Salida por señal contraria (como en las pruebas: en esta vela ya no se abre otra operación)
                if senal_contraria(bot["estrategia"], velas, bot["posicion"]["lado"], externos):
                    self._cerrar(bot, "señal de salida", precio_simulado=float(velas["close"].iloc[-1]))
                continue
            lado, atr = senal_ultima_vela(bot["estrategia"], velas, externos)
            if lado:
                self._abrir(bot, lado, atr, velas.iloc[-1].to_dict(), distancia_rango(bot["estrategia"], velas, lado))
        self._controlar_cuenta()
        self.guardar()

    def _externos(self, simbolo, tf, velas) -> dict:
        """Datos de afuera del gráfico para las estrategias que los usan. Si fallan, esas estrategias no entran."""
        try:
            return self.mercado.externos_vivo(simbolo, tf, velas, int(self.reloj() * 1000))
        except Exception as e:  # noqa: BLE001
            self._aviso_unico("externos", f"⚠️ No pude leer los datos externos (funding / Bitcoin / Miedo y Codicia): {e}. "
                                          "Las estrategias que los usan no abren operaciones hasta que vuelvan.")
            return {}

    def _gestionar(self, bot, vela):
        pos = bot["posicion"]
        if pos is None:
            return
        ej = self._ej(bot)
        if ej is not None:
            if ej.posicion(bot["simbolo"]) is None:  # lo cerró el stop o el take-profit del exchange
                salida, pnl = ej.resultado_cierre(bot["simbolo"], pos)
                self._registrar(bot, salida, pnl, pnl / pos["riesgo_usdt"], self._motivo(pos, salida) + " (exchange)")
                return
            nivel = pos.get("parcial") if not pos.get("parcial_hecha") else None
            if nivel is not None and (vela["high"] >= nivel if pos["lado"] == 1 else vela["low"] <= nivel):
                self._parcial_exchange(bot, ej)
        else:
            tocado = revisar_vela(pos, vela, self.slip_stop, self.slippage, self.comision)
            if tocado:
                self._cerrar_simulado(bot, *tocado)
                return
        stop_antes = pos["stop"]
        if cierre_de_vela(pos, vela, bot["estrategia"]["salidas"].get("max_velas", 0), self.comision) == "tiempo":
            self._cerrar(bot, "tiempo", precio_simulado=vela["close"])
        elif ej is not None and pos["stop"] != stop_antes:
            errores = ej.mover_stop(bot["simbolo"], pos["lado"], pos["cantidad"], pos["stop"], pos.get("tp"))
            if errores:
                self._aviso_unico(f"stop-{bot['id']}", f"⚠️ No pude mover el stop de {bot['id']}: {errores[0]}. "
                                                      "El software lo sigue vigilando.")

    def _parcial_exchange(self, bot, ej):
        """Salida parcial en Binance: cierra la mitad a mercado, pasa el stop a la entrada y vuelve a poner
        stop y toma de ganancia para lo que queda."""
        pos = bot["posicion"]
        pos["parcial_hecha"] = True  # una sola vez, aunque falle (no reintentar en cada vela)
        mitad = self.mercado.ajustar(bot["simbolo"], pos["cantidad"] / 2)
        if not mitad or mitad >= pos["cantidad"]:
            return  # con esta cantidad no se puede partir al medio: sigue entera
        try:
            precio = ej.cerrar_parcial(bot["simbolo"], pos["lado"], mitad)
        except Exception as e:  # noqa: BLE001
            self._aviso_unico(f"parcial-{bot['id']}", f"⚠️ No pude cerrar la mitad de {bot['id']}: {str(e)[:150]}. "
                                                       "La operación sigue entera con su stop.")
            return
        lado, entrada = pos["lado"], pos["entrada"]
        pos["realizado_usdt"] = pos.get("realizado_usdt", 0.0) + \
            lado * (precio - entrada) * mitad - self.comision * (entrada + precio) * mitad
        pos["cantidad"] = round(pos["cantidad"] - mitad, 12)
        nivel_be = entrada * (1 + lado * 2 * self.comision)
        if (nivel_be - pos["stop"]) * lado > 0:
            pos["stop"], pos["stop_movido"] = nivel_be, True
        errores = ej.mover_stop(bot["simbolo"], lado, pos["cantidad"], pos["stop"], pos.get("tp"))
        if errores:
            self._aviso_unico(f"stop-{bot['id']}", f"⚠️ No pude mover el stop de {bot['id']}: {errores[0]}. "
                                                  "El software lo sigue vigilando.")
        real = pos.get("cuenta") == "real"
        self.evento(f"{'💵 PLATA REAL · ' if real else ''}✂️ {bot['id']} cerró la MITAD de {_moneda(bot['simbolo'])} "
                    f"a {precio:.6g} ({pos['realizado_usdt']:+.2f} USDT asegurados). El resto sigue con el stop en la entrada.")

    @staticmethod
    def _motivo(pos, salida):
        if pos.get("tp") is not None and abs(salida - pos["tp"]) < abs(salida - pos["stop"]):
            return "take-profit"
        return "stop móvil" if pos.get("stop_movido") else "stop-loss"

    def _senal_perdida(self, bot, lado, motivo):
        """Anota una señal que el bot no operó y por qué (la muestra /diagnostico)."""
        perdidas = bot.setdefault("senales_perdidas", [])
        perdidas.append({"ts": int(self.reloj() * 1000), "lado": "compra" if lado == 1 else "venta", "motivo": motivo})
        del perdidas[:-30]

    def _abrir(self, bot, lado, atr, vela, dist_rango=None):
        if bot["rol"] == "titular":
            bloqueo = self.puede_operar()
            if bloqueo:
                self._senal_perdida(bot, lado, bloqueo)
                return
            cuenta = "real" if self._ej(bot) is not None and self._ej(bot) is self.ejecutor_real else "otra"
            motivo_clima = self.no_gana_en_este_clima(bot)
            if motivo_clima:
                self._senal_perdida(bot, lado, motivo_clima)
                return
            ocupada = next((t for t in self.bots("titular")
                            if t["id"] != bot["id"] and t["simbolo"] == bot["simbolo"] and t["posicion"]
                            and ("real" if t["posicion"].get("cuenta") == "real" else "otra") == cuenta), None)
            if ocupada:  # en Binance hay una sola posición por moneda: no se mezclan dos bots en la misma
                self._senal_perdida(bot, lado, f"{ocupada['id']} ya tiene una posición abierta en "
                                               f"{_moneda(bot['simbolo'])}")
                return
            ej = self._ej(bot)
            real = ej is not None and ej is self.ejecutor_real
            precio = ej.precio(bot["simbolo"]) if ej is not None else vela["close"]
            niv = niveles(bot["estrategia"]["salidas"], lado, precio, atr, dist_rango)
            if niv is None:
                self._senal_perdida(bot, lado, "no se pudo calcular el stop")
                return
            if real:  # la cuenta real tiene su propio capital y su propio tope de riesgo abierto
                capital = C.capital_base(float(self.RP.get("capital", 50)), self.e["cuenta_real"]["equity"])
                abierto = sum(b["posicion"]["riesgo_usdt"] for b in self.bots("titular")
                              if b["posicion"] and b["posicion"].get("cuenta") == "real")
            else:
                capital = self.capital()
                abierto = sum(b["posicion"]["riesgo_usdt"] for b in self.bots("titular")
                              if b["posicion"] and b["posicion"].get("cuenta") != "real")
            riesgo = capital * self.riesgo_frac * self.factor_riesgo(bot) * (self._taper_examen() if not real else 1.0)
            if not C.riesgo_abierto_permitido(abierto, riesgo, capital, self.R["riesgo_total_max_pct"]):
                self._senal_perdida(bot, lado, f"el riesgo abierto total pasaría el {self.R['riesgo_total_max_pct']}%")
                self._aviso_unico(f"riesgo-{bot['id']}", f"⏸ {bot['id']} tenía señal pero el riesgo abierto total llegaría "
                                                         f"a más de {self.R['riesgo_total_max_pct']}%: no entra.")
                return
            min_q, min_n = self.mercado.limites(bot["simbolo"])
            cantidad, motivo = C.tamano(riesgo, niv["dist"], precio, capital, self.apalancamiento(),
                                        lambda q: self.mercado.ajustar(bot["simbolo"], q), min_q, min_n)
            if not cantidad:
                self._senal_perdida(bot, lado, f"no llega al mínimo de Binance ({motivo})")
                bot["omitidas"] = bot.get("omitidas", 0) + 1
                bot["omitidas_seguidas"] = bot.get("omitidas_seguidas", 0) + 1
                self._aviso_unico(f"min-{bot['id']}", f"🚫 {bot['id']} ({_moneda(bot['simbolo'])}) tuvo señal pero no "
                                                      f"opera: {motivo}. Con {capital:.2f} USDT y {self.R['riesgo_por_operacion_pct']:g}% de riesgo no alcanza.")
                return
            if ej is not None:
                try:
                    entrada, cantidad = ej.abrir(bot["simbolo"], lado, cantidad)
                except Exception as e:  # noqa: BLE001 - el exchange rechazó la orden: no queda nada abierto
                    self._senal_perdida(bot, lado, f"el exchange rechazó la orden: {str(e)[:150]}")
                    ayuda = (" El exchange dice que no hay saldo suficiente en la billetera de Futuros: hay que pasar "
                             "USDT a Futuros." if "-2019" in str(e) or "insufficient" in str(e).lower() else "")
                    self._aviso_unico(f"orden-{type(e).__name__}-{str(e)[:40]}",
                                      f"⚠️ {bot['id']} ({_moneda(bot['simbolo'])}) tuvo señal pero el exchange rechazó la "
                                      f"orden: {str(e)[:200]}.{ayuda}")
                    return
                niv = niveles(bot["estrategia"]["salidas"], lado, entrada, atr, dist_rango)
            else:
                entrada = precio * (1 + self.slippage * lado)
                niv = niveles(bot["estrategia"]["salidas"], lado, entrada, atr, dist_rango)
            riesgo_real = cantidad * niv["dist"]
        else:
            entrada = vela["close"] * (1 + self.slippage * lado)
            niv = niveles(bot["estrategia"]["salidas"], lado, entrada, atr, dist_rango)
            if niv is None:
                self._senal_perdida(bot, lado, "no se pudo calcular el stop")
                return
            cantidad, riesgo_real = None, float(self.R["capital_inicial"]) * self.riesgo_frac
        bot["omitidas_seguidas"] = 0
        ej = self._ej(bot)
        en_exchange, real = ej is not None, ej is not None and ej is self.ejecutor_real
        bot["posicion"] = {"lado": lado, "entrada": entrada, "cantidad": cantidad, "riesgo_usdt": riesgo_real,
                           "modo": "real" if real else self.modo if en_exchange else "papel",
                           **({"cuenta": "real"} if real else {}),
                           "abierta_ts": int(self.reloj() * 1000), "velas": 0,
                           # precio de la señal (cierre de la vela): para medir cuánto peor se entró en Binance
                           "senal": float(vela["close"]),
                           **({"clima": self.clima()} if self.clima() else {}),
                           "abierta": self.ahora().isoformat(timespec="seconds"), **niv}
        if bot["rol"] == "titular":
            if en_exchange:
                errores = ej.proteger(bot["simbolo"], lado, cantidad, niv["stop"], niv["tp"])
                if errores:
                    self.evento(f"⚠️ No se pudieron poner las órdenes de protección de {bot['id']}: {errores[0]}. "
                                f"El software vigila el stop cada {self.L['intervalo_vigilancia']} segundos.")
            self.evento(f"{'💵 PLATA REAL · ' if real else ''}🚀 {bot['id']} {'COMPRA' if lado == 1 else 'VENDE EN CORTO'} {_moneda(bot['simbolo'])} "
                        f"a {entrada:.6g} ({cantidad:g} unidades). Si sale mal pierde ≈{riesgo_real:.2f} USDT "
                        f"(stop {niv['stop']:.6g}).")

    def _cerrar_simulado(self, bot, precio_bruto, motivo):
        res = resultado(bot["posicion"], precio_bruto, self.comision, self.slippage, self.riesgo_frac)
        self._registrar(bot, res["salida"], res["pnl_usdt"], res["r"], motivo)

    def _cerrar(self, bot, motivo, precio_simulado=None):
        pos = bot["posicion"]
        if pos is None:
            return
        ej = self._ej(bot)
        if ej is not None:
            salida, pnl = ej.cerrar(bot["simbolo"], pos)
            self._registrar(bot, salida, pnl, pnl / pos["riesgo_usdt"], motivo)
        else:
            precio = precio_simulado if precio_simulado is not None else self.mercado.precio(bot["simbolo"])
            self._cerrar_simulado(bot, precio, motivo)

    def _registrar(self, bot, salida, pnl, r, motivo):
        pos = bot["posicion"]
        ej = self._ej(bot)  # antes de limpiar la posición: para medir el TP maker si corresponde
        trade = {"fecha": self.ahora().isoformat(timespec="seconds"), "rol": bot["rol"], "lado": pos["lado"],
                 "entrada": pos["entrada"], "salida": salida, "cantidad": pos["cantidad"], "r": r,
                 "retorno": r * self.riesgo_frac, "pnl_usdt": pnl, "motivo": motivo, "modo": pos.get("modo", "papel")}
        if pos.get("clima"):
            trade["clima"] = pos["clima"]
        if pos.get("senal") and pos.get("modo", "papel") != "papel":
            # deslizamiento de entrada en % (positivo = entró peor que el precio de la señal)
            trade["desliz_pct"] = round(pos["lado"] * (pos["entrada"] - pos["senal"]) / pos["senal"] * 100, 4)
        bot["trades"].append(trade)
        bot["posicion"] = None
        self._csv(bot, trade)
        self._anotar_maker(bot, motivo, ej)
        if bot["rol"] == "titular":
            real = pos.get("cuenta") == "real"
            c = self.e["cuenta_real"] if real else self.e["cuenta"]
            c["equity"] += pnl
            c["pico"] = max(c["pico"], c["equity"])
            c["pnl_hoy"] += pnl
            c["racha_hoy"] = c.get("racha_hoy", 0) + 1 if pnl < 0 else 0  # pérdidas seguidas en el día
            self.evento(f"{'💵 PLATA REAL · ' if real else ''}{'✅' if pnl > 0 else '❌'} {bot['id']} cerró "
                        f"{_moneda(bot['simbolo'])}: {pnl:+.2f} USDT ({r:+.1f} veces lo arriesgado), por {motivo}. "
                        f"{'Cuenta real' if real else 'Cuenta'}: {c['equity']:.2f} USDT.")

    def _csv(self, bot, t):
        nuevo = not os.path.exists(self.ruta_csv)
        os.makedirs(self.carpeta, exist_ok=True)
        with open(self.ruta_csv, "a", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=COLUMNAS_CSV)
            if nuevo:
                w.writeheader()
            w.writerow({"fecha": t["fecha"], "bot": bot["id"], "rol": t["rol"],
                        "modo": t.get("modo", "papel"), "simbolo": bot["simbolo"],
                        "tf": bot["tf"], "lado": "LONG" if t["lado"] == 1 else "SHORT", "entrada": round(t["entrada"], 8),
                        "salida": round(t["salida"], 8), "cantidad": t["cantidad"] or "", "r": round(t["r"], 3),
                        "pnl_usdt": round(t["pnl_usdt"], 4), "motivo": t["motivo"]})

    # ------------------------------------------------------------------ medición del TP maker (Demo)
    def _anotar_maker(self, bot, motivo, ej):
        """Registra el desglose maker/taker de un cierre (medición del TP maker en Binance Demo). Solo cuando el
        ejecutor tiene tp_maker activo y trajo el desglose de la última salida. NO cambia cómo opera."""
        d = getattr(ej, "ultimo_desglose", None) if ej is not None and getattr(ej, "tp_maker", False) else None
        if not d:
            return
        ej.ultimo_desglose = None  # evitar contar dos veces el mismo cierre
        tot = self.e.setdefault("maker_demo", {"cierres": 0, "fills_maker": 0, "fills_taker": 0,
                                               "comision_salida": 0.0, "comision_taker_equiv": 0.0, "ahorro": 0.0})
        tot["cierres"] += 1
        for k in ("fills_maker", "fills_taker", "comision_salida", "comision_taker_equiv", "ahorro"):
            tot[k] += d[k]
        try:
            ruta = os.path.join(self.carpeta, "maker_demo.csv")
            nuevo = not os.path.exists(ruta)
            os.makedirs(self.carpeta, exist_ok=True)
            with open(ruta, "a", newline="", encoding="utf-8") as f:
                w = csv.writer(f)
                if nuevo:
                    w.writerow(["fecha", "bot", "simbolo", "motivo", "fills", "fills_maker", "fills_taker",
                                "nocional", "comision_salida", "comision_taker_equiv", "ahorro"])
                w.writerow([self.ahora().isoformat(timespec="seconds"), bot["id"], bot["simbolo"], motivo,
                            d["fills"], d["fills_maker"], d["fills_taker"], round(d["nocional"], 6),
                            round(d["comision_salida"], 8), round(d["comision_taker_equiv"], 8), round(d["ahorro"], 8)])
        except Exception as e:  # noqa: BLE001 - la medición nunca debe romper el cierre
            log.warning("No pude anotar el desglose maker: %s", e)

    def texto_maker(self) -> str:
        """Resumen de la medición del TP maker (comando /maker y resumen nocturno)."""
        activo = getattr(self.ejecutor, "tp_maker", False)
        t = self.e.get("maker_demo")
        if not t or not t.get("cierres"):
            return ("🏷️ TP maker ACTIVO en Demo, todavía sin cierres medidos." if activo
                    else "🏷️ TP maker apagado. Solo se mide con TP maker activo en Binance Demo (nunca en fondeo ni real).")
        fills = t["fills_maker"] + t["fills_taker"]
        pct = 100 * t["fills_maker"] / fills if fills else 0.0
        return ("🏷️ TP maker — medición real en Binance Demo:\n"
                f"• Cierres medidos: {t['cierres']} · ejecuciones de salida: {fills}\n"
                f"• Llenadas como MAKER: {t['fills_maker']} ({pct:.0f}%) · taker: {t['fills_taker']}\n"
                f"• Comisión de salida real: {t['comision_salida']:.4f} USDT · si fuera todo taker: {t['comision_taker_equiv']:.4f}\n"
                f"• Ahorro neto acumulado: {t['ahorro']:+.4f} USDT\n"
                "(Medición de backtest en vivo sobre Demo; no es plata real. La cuenta de fondeo y la real no se tocan.)")

    # ------------------------------------------------------------------ vigilancia y comandos
    def vigilar(self):
        """Cada 30 s: respaldo por software del stop/take-profit de los titulares con dinero."""
        for bot in self.bots("titular"):
            pos = bot["posicion"]
            ej = self._ej(bot)
            if pos is None or ej is None:
                continue
            if ej.posicion(bot["simbolo"]) is None:
                salida, pnl = ej.resultado_cierre(bot["simbolo"], pos)
                self._registrar(bot, salida, pnl, pnl / pos["riesgo_usdt"], self._motivo(pos, salida) + " (exchange)")
                continue
            precio = ej.precio(bot["simbolo"])
            lado = pos["lado"]
            nivel = pos.get("parcial") if not pos.get("parcial_hecha") else None
            if nivel is not None and (precio - nivel) * lado >= 0 and (precio - pos["stop"]) * lado > 0:
                self._parcial_exchange(bot, ej)
            if (lado == 1 and precio <= pos["stop"]) or (lado == -1 and precio >= pos["stop"]):
                self._cerrar(bot, self._motivo(pos, pos["stop"]) + " (software)")
            elif pos.get("tp") is not None and ((lado == 1 and precio >= pos["tp"]) or (lado == -1 and precio <= pos["tp"])):
                self._cerrar(bot, "take-profit (software)")
        self._controlar_cuenta()
        self.guardar()

    def cerrar_todo(self, motivo="cierre manual"):
        for bot in self.bots("titular"):
            if bot["posicion"] is not None:
                self._cerrar(bot, motivo)
        self.guardar()

    # ------------------------------------------------------------------ textos para Telegram
    def _stats(self, bot, desde: Optional[str] = None, rol: Optional[str] = None):
        """Operaciones del bot (desde una fecha y/o solo las que hizo con un rol: un titular nuevo trae las
        de su práctica como suplente, que no movieron la cuenta)."""
        trades = [t for t in bot["trades"] if (desde is None or t["fecha"] >= desde)
                  and (rol is None or t.get("rol") == rol)]
        n = len(trades)
        ganadas = sum(t["r"] > 0 for t in trades)
        return n, ganadas, sum(t["r"] for t in trades), sum(t["pnl_usdt"] for t in trades)

    def texto_estado(self) -> str:
        c = self.e["cuenta"]
        bloqueo = self.puede_operar()
        estado = "🟢 Prendido y operando" if not bloqueo else f"🟡 {bloqueo}" if not self.e["apagado"] else f"🔴 {bloqueo}"
        f_fondeo = self.cfg.get("fondeo") or {}
        if self.modo == "testnet" and f_fondeo.get("activo"):
            modo = (f"DESAFÍO DE FONDEO — {f_fondeo.get('empresa', '')} "
                    f"(cuenta del examen de {float(f_fondeo.get('capital', 0)):.0f} USDT)")
        else:
            modo = {"papel": "simulado (sin Binance)", "testnet": "PRÁCTICA (demo, plata de mentira)",
                    "real": "REAL (plata de verdad)"}[self.modo]
        abiertas = [b for b in self.bots("titular") if b["posicion"]]
        lineas = [f"📊 {estado}", f"Modo: {modo}",
                  f"Cuenta: {c['equity']:.2f} USDT (máximo {c['pico']:.2f}) · hoy {c['pnl_hoy']:+.2f} USDT",
                  f"Titulares: {len(self.bots('titular'))} · suplentes: {len(self.bots('suplente'))} · "
                  f"jubilados: {len(self.bots('jubilado'))}"]
        if self.clima():
            from .clima import ICONO
            lineas.append(f"🧭 Clima del mercado: {ICONO.get(self.clima(), '')} {self.clima()}")
        if self.ejecutor_real is not None:
            cr = self.e["cuenta_real"]
            elegidos = ", ".join(self.bots_reales()) or "ninguno"
            estado_real = ("🔴 apagada: " + cr["apagada"] if cr.get("apagada") else
                           "🟡 freno diario: " + cr["freno_dia"] if cr.get("freno_dia") else
                           "🟡 falta confirmar con /confirmar_real" if not cr.get("confirmado") else "🟢 activa")
            lineas.append(f"💵 Cuenta REAL: {cr['equity']:.2f} USDT · hoy {cr['pnl_hoy']:+.2f} · {estado_real} · "
                          f"bots con plata real: {elegidos}")
        if abiertas:
            lineas.append("Operaciones abiertas:")
            for b in abiertas:
                p = b["posicion"]
                lineas.append(f"  {'💵 ' if p.get('cuenta') == 'real' else ''}{b['id']} "
                              f"{'compra' if p['lado'] == 1 else 'venta'} {_moneda(b['simbolo'])} "
                              f"a {p['entrada']:.6g}, stop {p['stop']:.6g}")
        else:
            lineas.append("Sin operaciones abiertas.")
        return "\n".join(lineas)

    def texto_hoy(self) -> str:
        c = self.e["cuenta"]
        hoy = self.hoy()
        trades = [(b, t) for b in self.bots() for t in b["trades"] if t["fecha"].startswith(hoy) and t["rol"] == "titular"]
        if not trades:
            base = "Hoy todavía no se cerró ninguna operación."
        else:
            ganadas = sum(t["pnl_usdt"] > 0 for _, t in trades)
            base = (f"Hoy se cerraron {len(trades)} operaciones: {ganadas} ganaron y {len(trades) - ganadas} perdieron. "
                    f"Resultado: {c['pnl_hoy']:+.2f} USDT.")
        if c["freno_dia"]:
            base += f"\nEl freno diario está activo ({c['freno_dia']}): mañana se vuelve a operar."
        return f"📅 {base}\nLa cuenta tiene {c['equity']:.2f} USDT."

    def texto_examen(self) -> str:
        """Tablero del examen de fondeo (si está prendido en config: fondeo.activo)."""
        from . import fondeo
        return fondeo.texto(self.cfg, self.e["cuenta"])

    def texto_racha(self, meta: int = 20) -> str:
        """Resumen de la racha de cada titular: ganadas/perdidas, R, USDT y cuánto falta para `meta`
        operaciones (el mínimo para confiar en un bot, p. ej. antes de una cuenta de fondeo)."""
        reales = set(self.bots_reales()) if self.ejecutor_real is not None else set()
        titulares = self.bots("titular") or []
        lineas = ["🔥 RACHA — operaciones en vivo de los titulares", ""]
        tot_n = tot_g = 0
        tot_r = tot_pnl = 0.0
        for b in titulares:
            n, g, r, pnl = self._stats(b, rol="titular")
            tot_n += n; tot_g += g; tot_r += r; tot_pnl += pnl
            pct = g * 100 / n if n else 0
            falta = max(0, meta - n)
            resto = f"faltan {falta} para {meta}" if falta else f"✅ pasó las {meta}"
            marca = "💵 " if b["id"] in reales else ""
            lineas.append(f"{marca}{b['id']} {_moneda(b['simbolo'])} {b['tf']}: "
                          f"{n} ops · {g}✅/{n - g}❌ ({pct:.0f}%) · {r:+.1f}R ({pnl:+.2f} USDT) · {resto}")
        if not titulares:
            lineas.append("(todavía no hay titulares operando)")
        else:
            pct = tot_g * 100 / tot_n if tot_n else 0
            lineas += ["", f"📊 TOTAL: {tot_n} ops · {tot_g}✅/{tot_n - tot_g}❌ ({pct:.0f}%) · "
                           f"{tot_r:+.1f}R ({tot_pnl:+.2f} USDT)"]
        if reales:
            lineas.append(f"💵 = opera con plata real ({', '.join(sorted(reales))})")
        return "\n".join(lineas)

    def texto_bots(self) -> str:
        lineas = ["🏆 TITULARES"]
        for b in self.bots("titular") or []:
            n, g, r, pnl = self._stats(b, rol="titular")
            lineas.append(f"• {'🧪 ' if b.get('nivel') == 'exploracion' else ''}{b['id']} {_moneda(b['simbolo'])} {b['tf']}: {n} operaciones en vivo, {g} ganadas, "
                          f"{r:+.1f}R ({pnl:+.2f} USDT){' · abierta' if b['posicion'] else ''}")
        if not self.bots("titular"):
            lineas.append("(todavía ninguno)")
        suplentes = sorted(self.bots("suplente"), key=lambda x: -sum(t["r"] for t in x["trades"]))
        lineas.append(f"🪑 SUPLENTES (practican simulados): {len(suplentes)}")

        def linea(b):
            n, g, r, _ = self._stats(b)
            return f"• {'🧪 ' if b.get('nivel') == 'exploracion' else ''}{b['id']} {_moneda(b['simbolo'])} {b['tf']}: {n} operaciones, {g} ganadas, {r:+.1f}R"
        if len(suplentes) <= 10:
            lineas += [linea(b) for b in suplentes]
        else:  # los 5 mejores y los 5 peores: que las pérdidas también se vean
            lineas += ["Los 5 mejores:"] + [linea(b) for b in suplentes[:5]]
            lineas += [f"… ({len(suplentes) - 10} más en el medio)", "Los 5 peores:"] + [linea(b) for b in suplentes[-5:]]
        if not self.bots("suplente"):
            lineas.append("(ninguno)")
        lineas.append("R = veces lo arriesgado (+2R = ganó el doble de lo que arriesgaba).")
        if any(b.get("nivel") == "exploracion" for b in self.bots()):
            lineas.append("🧪 = en prueba con filtros flojos: solo practica, nunca con plata real.")
        return "\n".join(lineas)

    def texto_noche(self) -> str:
        c = self.e["cuenta"]
        # Últimas 24 horas (no el día UTC: a las 22 h de Montevideo el día UTC recién empieza y quedaría casi vacío)
        desde = (self.ahora() - timedelta(hours=24)).isoformat(timespec="seconds")
        titulares = [t for b in self.bots() for t in b["trades"] if t["fecha"] >= desde and t["rol"] == "titular"]
        reales = [t for t in titulares if t.get("modo") == "real"]
        demo = [t for t in titulares if t.get("modo") != "real"]
        n, pnl = len(demo), sum(t["pnl_usdt"] for t in demo)
        resultado_dia = "ganó" if pnl > 0 else "perdió" if pnl < 0 else "quedó igual"
        cuenta = "la cuenta de práctica" if self.ejecutor_real is not None else "la cuenta"
        partes = [f"🌙 Resumen de las últimas 24 horas: {cuenta} {resultado_dia} {abs(pnl):.2f} dólares con {n} "
                  f"operaciones y ahora tiene {c['equity']:.2f}."]
        if self.ejecutor_real is not None:
            pr = sum(t["pnl_usdt"] for t in reales)
            partes.append(f"💵 Cuenta REAL: {pr:+.2f} dólares con {len(reales)} operación(es); ahora tiene "
                          f"{self.e['cuenta_real']['equity']:.2f}.")
        abiertas = sum(1 for b in self.bots("titular") if b["posicion"])
        partes.append(f"Hay {len(self.bots('titular'))} bots titulares trabajando y {abiertas} operación(es) abierta(s).")
        practica = [t for b in self.bots() for t in b["trades"] if t["fecha"] >= desde and t["rol"] == "suplente"]
        if practica:
            r_total = sum(t["r"] for t in practica)
            ganadas = sum(1 for t in practica if t["r"] > 0)
            partes.append(f"Suplentes (práctica): {len(practica)} operación(es), {ganadas} ganada(s), {r_total:+.1f}R.")
        hechos = [e["texto"].split("\n")[0] for e in self.e["eventos"] if e["fecha"] >= desde
                  and e["texto"][:2] in ("⬆️", "👴", "🔄", "🧯", "🛑")]
        if hechos:
            partes.append("Novedades: " + " ".join(hechos[:2]))
        else:
            partes.append("Sin cambios en el equipo. Todo en orden." if not self.puede_operar() else f"Ojo: {self.puede_operar()}.")
        return "\n".join(partes)

    def caida_desde_pico_pct(self, real: bool = False) -> float:
        """Caída actual desde el máximo histórico de la cuenta, en %. Es la misma medida que usa el desafío
        (límite 'trailing' desde el pico) y el freno total. 0 si está en su máximo o no hay pico."""
        c = self.e["cuenta_real"] if real else self.e["cuenta"]
        pico = c.get("pico") or 0.0
        return (pico - c["equity"]) / pico * 100 if pico > 0 else 0.0

    def graduado(self, bot) -> bool:
        """¿Demostró en vivo que gana? Estrictas: 30+ operaciones ganando como en sus pruebas.
        🧪: más exigente, 30+ operaciones (config) y una prueba estadística de que su ganancia no es casualidad."""
        P = self.cfg.get("preparacion_real", {})
        rs = [t["r"] for t in bot["trades"]]
        if bot.get("nivel") == "exploracion":
            if len(rs) < P.get("min_operaciones_exploracion", 50):
                return False
            return _t_media(rs) >= P.get("t_minimo_exploracion", 2.0)
        if len(rs) < P.get("min_operaciones_bot", 30):
            return False
        z = C.z_contra_backtest([t["retorno"] for t in bot["trades"]], self.retornos_bt(bot))
        return sum(rs) / len(rs) > 0 and z >= -1.0

    def bots_listos(self) -> list:
        """Bots que ya se graduaron operando en vivo (estrictos o 🧪)."""
        return [b for b in self.bots("titular") + self.bots("suplente") if self.graduado(b)]

    def texto_preparacion(self) -> str:
        """Examen de graduación para la plata real: qué se cumple y qué falta. Solo informa, no cambia nada."""
        P = self.cfg.get("preparacion_real", {})
        ahora = self.reloj()
        semanas = (ahora - datetime.fromisoformat(self.e["creado"]).timestamp()) / (7 * 86400)
        c = self.e["cuenta"]
        listos = self.bots_listos()
        activos = self.bots("titular") + self.bots("suplente")
        mejor = max(activos, key=lambda b: len(b["trades"]), default=None)
        mas_ops = len(mejor["trades"]) if mejor else 0
        t_desde = self.e.get("testnet_desde")
        sem_testnet = (ahora - datetime.fromisoformat(t_desde).timestamp()) / (7 * 86400) if t_desde else 0.0
        cond = [
            (semanas >= P.get("min_semanas_practica", 4),
             f"Práctica en simulado: {semanas:.1f} de {P.get('min_semanas_practica', 4)} semanas"),
            (len(listos) >= P.get("min_bots_listos", 1),
             f"Bots que se graduaron operando en vivo: {len(listos)} de {P.get('min_bots_listos', 1)} "
             f"(estrictos: {P.get('min_operaciones_bot', 30)}+ operaciones ganando; 🧪: "
             f"{P.get('min_operaciones_exploracion', 50)}+ operaciones y ganancia comprobada). "
             f"El que más operó lleva {mas_ops}"),
            (c["equity"] >= float(self.R["capital_inicial"]),
             f"Cuenta de práctica sin pérdida: {c['equity']:.2f} de {float(self.R['capital_inicial']):.2f} USDT"),
            (not self.e["apagado"], "Sin freno total activado" if not self.e["apagado"] else
             f"Freno total activado: {self.e['motivo_apagado']}"),
            (sem_testnet >= P.get("min_semanas_testnet", 2),
             f"Cuenta de práctica de Binance (Demo Trading): {sem_testnet:.1f} de {P.get('min_semanas_testnet', 2)} semanas"
             + ("" if t_desde else " (falta verificar la identidad en Binance y crear las claves de práctica)")),
        ]
        lineas = ["🎓 EXAMEN DE GRADUACIÓN (para plata real)"] + [("✅ " if ok else "⏳ ") + t for ok, t in cond]
        faltan = sum(1 for ok, _ in cond if not ok)
        if faltan:
            lineas.append(f"\nFaltan {faltan} de {len(cond)}. Mientras tanto se sigue practicando solo, sin riesgo.")
        else:
            lineas.append("\n🎉 Se cumple todo. Recién ahora tiene sentido hablar de plata real (con poco, y lo decidís vos: "
                          "el sistema nunca cambia de modo solo).")
        return "\n".join(lineas)

    def _texto_ejecucion(self) -> list:
        """Real contra práctica: ¿en Binance se entra al precio que suponen las pruebas?"""
        lineas = []
        previsto = self.slippage * 100
        for nombre, modos in (("💵 Plata real", ("real",)), ("Demo de Binance", ("testnet",))):
            d = [t["desliz_pct"] for b in self.bots() for t in b["trades"]
                 if t.get("modo") in modos and t.get("desliz_pct") is not None]
            if not d:
                continue
            prom = sum(d) / len(d)
            juicio = ("✅ como en las pruebas" if prom <= previsto * 1.5 else
                      "⚠️ peor que en las pruebas: las ganancias reales van a ser algo menores")
            lineas.append(f"Ejecución ({nombre}, {len(d)} entradas): deslizamiento promedio {prom:+.3f}% "
                          f"(las pruebas suponen {previsto:.3f}%) {juicio}.")
        return lineas

    def texto_semana(self) -> str:
        desde = datetime.fromtimestamp(self.reloj() - 7 * 86400, tz=timezone.utc).isoformat(timespec="seconds")
        lineas = ["📰 INFORME SEMANAL"]
        total = 0.0
        for b in self.bots("titular") + self.bots("suplente"):
            for rol in ("titular", "suplente"):  # separado: solo lo que hizo como titular movió la cuenta
                n, g, r, pnl = self._stats(b, desde, rol)
                if not n:
                    continue
                if rol == "titular":
                    total += pnl
                como = rol if rol == b["rol"] else f"{b['rol']}, cuando era {rol}"
                usdt = f" · {pnl:+.2f} USDT" if rol == "titular" else ""
                lineas.append(f"• {b['id']} ({como}, {_moneda(b['simbolo'])} {b['tf']}): {n} operaciones, "
                              f"{g} ganadas, {r:+.1f}R{usdt}")
        lineas.insert(1, f"Resultado neto de los titulares en 7 días: {total:+.2f} USDT (ya con comisiones "
                         f"descontadas; NO incluye funding). Cuenta: {self.e['cuenta']['equity']:.2f} USDT.")
        # Drawdown desde el máximo (la misma medida que el límite 'trailing' del desafío).
        c = self.e["cuenta"]
        lineas.append(f"Drawdown (caída desde el máximo): {self.caida_desde_pico_pct():.1f}% "
                      f"(máximo {c['pico']:.2f} → ahora {c['equity']:.2f}).")
        # Comisiones ESTIMADAS: 0,05%/lado sobre el nocional (el sistema no guarda la comisión real por operación).
        # Mismo filtro que el neto: solo operaciones del período y hechas con rol titular (NO las de práctica
        # como suplente), con el mismo conjunto de bots que mira `_stats`.
        comision_est = sum(self.comision * (t.get("cantidad") or 0) * ((t.get("entrada") or 0) + (t.get("salida") or 0))
                           for b in self.bots("titular") + self.bots("suplente")
                           for t in b["trades"] if t["fecha"] >= desde and t.get("rol") == "titular")
        lineas.append(f"Comisiones ESTIMADAS pagadas: ~{comision_est:.2f} USDT "
                      f"(estimación 0,05%/lado; el funding no se mide).")
        lineas += self._texto_ejecucion()
        hechos = [e["texto"].split("\n")[0] for e in self.e["eventos"] if e["fecha"] >= desde
                  and e["texto"][:2] in ("⬆️", "👴", "🔄", "🧯", "🛑", "🆕")]
        lineas.append("Cambios en la liga:" if hechos else "Sin cambios en la liga esta semana.")
        lineas += [f"  {h}" for h in hechos[-10:]]
        return "\n".join(lineas)
