"""NEXARIS LAB — investigador independiente (SOLO LECTURA, NO OPERA, NO TOCA PRODUCCIÓN).

Es un sistema aparte de la fábrica que opera en vivo. Su único trabajo es INVESTIGAR si hay formas de aumentar
el beneficio neto del equipo, y avisar por Telegram. Nunca manda órdenes ni cambia nada en producción.

CONTROLES DE SEGURIDAD (por diseño, no por confianza):
  1. Antes de correr nada, BORRA de su entorno las claves de API (BINANCE_API_KEY/SECRET) y apaga el modo
     fondeo (FONDEO_ACTIVO=false). Así, aunque un estudio intentara crear un ejecutor, no podría operar.
  2. No importa ni construye el ejecutor de órdenes. PUEDE_OPERAR = False, fijo.
  3. Lee los datos y el estado de la liga en SOLO LECTURA. Solo escribe en SU PROPIA carpeta (FABRICA_LAB),
     que se verifica distinta de la carpeta en vivo y de la de resultados de producción.
  4. Telegram solo para ENVIAR el informe (sin comandos, sin escuchar): no puede disparar nada en vivo.
  5. Recomendar NO es implementar: un cambio sigue siendo manual de John (rama → pull request → actualizar.sh).

REGLA PRINCIPAL: una estrategia solo se "recomienda" si demuestra mejora real del equipo completo, fuera de
muestra, estable en distintos períodos y con riesgo igual o menor. Más beneficio neto, no más operaciones.
Los estudios que corre ya aplican esa vara (etiqueta COMPROBADO+SUMA / COMPROBADO).

Correr a mano:   python -m fabrica.lab
Automatizar:     cron del host llamando a este módulo (ver INSTALACION al final).
"""
import json
import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

from .config import RAIZ, cargar_config
from .telegram import Telegram, limpiar_token

PUEDE_OPERAR = False  # fijo: el laboratorio NUNCA opera.

# Estudios (solo lectura) que corre cada semana, como módulos del paquete (viajan en la imagen Docker).
# Se pueden REEMPLAZAR con FABRICA_LAB_ESTUDIOS (coma) o AGREGAR con FABRICA_LAB_ESTUDIOS_EXTRA (coma).
# Lo aditivo sirve para prender un estudio pesado y puntual (p. ej. el Martín Fierro de la decisión de enero)
# unas semanas y después sacarlo, sin reescribir toda la lista ni reiniciar el servicio.
ESTUDIOS_POR_DEFECTO = ["fabrica.estudio_rentables", "fabrica.estudio_mejoras_rentabilidad",
                        "fabrica.estudio_decidido", "fabrica.estudio_integrar_candidata",
                        "fabrica.estudio_deslizamiento", "fabrica.estudio_confirmaciones"]

# Un estudio puede marcar líneas de RESUMEN (números clave) para que lleguen al Telegram, aunque no sean
# una "recomendación" (candidata que supera al equipo). Así los estudios de diagnóstico igual se ven.
MARCA_RESUMEN = "RESUMEN:"

TIEMPO_MAX_ESTUDIO = 1800  # segundos por estudio
CLAVES_PELIGROSAS = ("BINANCE_API_KEY", "BINANCE_API_SECRET", "BYBIT_API_KEY", "BYBIT_API_SECRET")


def estudios_a_correr(entorno=None) -> list:
    """Lista final de estudios: FABRICA_LAB_ESTUDIOS reemplaza la lista por defecto; FABRICA_LAB_ESTUDIOS_EXTRA
    agrega al final. Se quitan vacíos y repetidos (conservando el orden). Función pura: testeable sin correr nada."""
    env = entorno if entorno is not None else os.environ
    base = env.get("FABRICA_LAB_ESTUDIOS") or ",".join(ESTUDIOS_POR_DEFECTO)
    lista = [s.strip() for s in base.split(",") if s.strip()]
    lista += [s.strip() for s in (env.get("FABRICA_LAB_ESTUDIOS_EXTRA") or "").split(",") if s.strip()]
    vistos, salida = set(), []
    for e in lista:
        if e not in vistos:
            vistos.add(e)
            salida.append(e)
    return salida


def carpeta_lab() -> str:
    ruta = os.getenv("FABRICA_LAB") or str(RAIZ / "lab")
    os.makedirs(ruta, exist_ok=True)
    return ruta


def _verificar_modo_seguro(cfg: dict, lab: str):
    """Se asegura de que el laboratorio no pueda pisar producción. Levanta error si algo está mal configurado."""
    if PUEDE_OPERAR:
        raise RuntimeError("Nexaris Lab nunca puede operar: PUEDE_OPERAR debe ser False.")
    vivo = os.getenv("FABRICA_VIVO") or (cfg.get("datos") or {}).get("vivo") or str(RAIZ / "vivo")
    resultados = (cfg.get("salida") or {}).get("carpeta") or ""
    labr = os.path.realpath(lab)
    if labr == os.path.realpath(vivo):
        raise RuntimeError("La carpeta del laboratorio no puede ser la carpeta en vivo.")
    if resultados and labr == os.path.realpath(resultados):
        raise RuntimeError("La carpeta del laboratorio no puede ser la de resultados de producción.")
    return vivo


def _entorno_seguro() -> dict:
    """Entorno para los estudios: SIN claves de API y con el modo fondeo apagado. Solo lectura garantizada."""
    env = dict(os.environ)
    for k in CLAVES_PELIGROSAS:
        env.pop(k, None)
    env["FONDEO_ACTIVO"] = "false"
    env["PYTHONPATH"] = str(RAIZ)
    env.pop("EXCHANGE", None)
    return env


def correr_estudio(modulo: str, env: dict) -> dict:
    """Corre un estudio del paquete (python -m <modulo>) como proceso aparte (aislado) y captura su salida.
    Nunca levanta: devuelve el error. Los estudios viven dentro del paquete, así que viajan en la imagen."""
    try:
        r = subprocess.run([sys.executable, "-m", modulo], cwd=str(RAIZ), env=env,
                           capture_output=True, text=True, timeout=TIEMPO_MAX_ESTUDIO)
        salida = (r.stdout or "") + (("\n[errores]\n" + r.stderr) if r.returncode != 0 and r.stderr else "")
        return {"estudio": modulo, "ok": r.returncode == 0, "salida": salida.strip()}
    except subprocess.TimeoutExpired:
        return {"estudio": modulo, "ok": False, "salida": f"(se pasó de {TIEMPO_MAX_ESTUDIO}s y se cortó)"}
    except Exception as e:  # noqa: BLE001
        return {"estudio": modulo, "ok": False, "salida": f"(error: {e})"}


def extraer_recomendaciones(salida: str) -> list:
    """Según la REGLA PRINCIPAL, solo cuentan las líneas marcadas COMPROBADO+SUMA o el ✅ del veredicto."""
    recos = []
    for linea in salida.splitlines():
        s = linea.strip()
        if "COMPROBADO+SUMA" in s or s.startswith("✅"):
            recos.append(s)
    return recos


def extraer_resumen(salida: str) -> list:
    """Líneas de resumen que el estudio marcó con MARCA_RESUMEN, para mostrarlas en el Telegram (sin la marca)."""
    out = []
    for linea in salida.splitlines():
        s = linea.strip()
        if s.startswith(MARCA_RESUMEN):
            out.append(s[len(MARCA_RESUMEN):].strip())
    return out


def _baseline(salida: str) -> str:
    """Busca la línea de referencia del equipo actual, si el estudio la imprimió."""
    lineas = salida.splitlines()
    for i, l in enumerate(lineas):
        if "EQUIPO ACTUAL" in l and i + 1 < len(lineas):
            return lineas[i + 1].strip()
    return ""


def registrar(lab: str, fecha: str, resultados: list) -> str:
    """Guarda el registro histórico (append-only) y el informe completo del día. Devuelve la ruta del informe."""
    log = os.path.join(lab, "experimentos.jsonl")
    with open(log, "a", encoding="utf-8") as f:
        for r in resultados:
            f.write(json.dumps({
                "fecha": fecha, "estudio": r["estudio"], "ok": r["ok"],
                "recomendaciones": extraer_recomendaciones(r["salida"]),
                "resumen": extraer_resumen(r["salida"]),
                "baseline": _baseline(r["salida"]),
            }, ensure_ascii=False) + "\n")
    informe = os.path.join(lab, f"informe_{fecha}.txt")
    with open(informe, "w", encoding="utf-8") as f:
        for r in resultados:
            f.write(f"===== {r['estudio']} ({'ok' if r['ok'] else 'con problemas'}) =====\n{r['salida']}\n\n")
    return informe


def informe_telegram(fecha: str, resultados: list) -> str:
    recos = [x for r in resultados for x in extraer_recomendaciones(r["salida"])]
    base = next((_baseline(r["salida"]) for r in resultados if _baseline(r["salida"])), "")
    L = [f"🧪 NEXARIS LAB — informe semanal {fecha}",
         f"Estudios corridos: {sum(1 for r in resultados if r['ok'])}/{len(resultados)} (solo lectura)."]
    if base:
        L.append(f"Equipo actual (fuera de muestra): {base}")
    for r in resultados:
        res = extraer_resumen(r["salida"])
        if res:
            L.append(f"\n📊 {r['estudio'].split('.')[-1]} (diagnóstico):")
            L.extend(f"  {x}" for x in res[:16])
    if recos:
        L.append(f"\n✅ Candidatas que SUPERAN y suman al equipo ({len(recos)}):")
        L.extend(f"  • {r}" for r in recos[:10])
        L.append("\nSon candidatas comprobadas en backtest. Antes de tocar nada: revisión y decisión de John.")
    else:
        L.append("\nNinguna mejora robusta esta semana: el equipo actual sigue siendo lo mejor. No se recomienda cambiar nada.")
    problemas = [r["estudio"] for r in resultados if not r["ok"]]
    if problemas:
        L.append(f"\n⚠️ Estudios con problemas: {', '.join(problemas)}")
    L.append("\nNexaris Lab no operó ni tocó producción. El detalle quedó guardado en el laboratorio.")
    return "\n".join(L)


def _avisar_fallo(e: BaseException):
    """Mejor esfuerzo: si Lab se cae ENTERO (no un estudio, sino el propio main), intenta avisar por Telegram
    antes de salir con error. Si ni siquiera puede avisar, lo deja en el log (el cron lo captura)."""
    try:
        try:
            cfg = cargar_config()
        except Exception:  # noqa: BLE001
            cfg = {}
        token = limpiar_token(os.getenv("TELEGRAM_TOKEN", ""))
        chat = os.getenv("TELEGRAM_CHAT_ID") or str((cfg.get("servicio") or {}).get("telegram_chat_id") or "")
        tg = Telegram(token, chat)  # solo ENVIAR
        if tg.activo:
            tg.enviar(f"⚠️ NEXARIS LAB falló al ejecutarse: {type(e).__name__}: {e}\n"
                      "No operó ni tocó producción. Revisá el log del laboratorio en el VPS.")
    except Exception:  # noqa: BLE001
        pass


def main():
    cfg = cargar_config()
    lab = carpeta_lab()
    _verificar_modo_seguro(cfg, lab)
    env = _entorno_seguro()
    fecha = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    estudios = estudios_a_correr(env)

    print(f"🧪 NEXARIS LAB arrancó {fecha} — SOLO LECTURA, NO OPERA. Carpeta: {lab}")
    print(f"Claves de API borradas del entorno: {', '.join(CLAVES_PELIGROSAS)} → el laboratorio no puede operar.")
    print(f"Estudios a correr: {', '.join(estudios)}\n")

    resultados = []
    for nombre in estudios:
        print(f"→ corriendo {nombre} ...", flush=True)
        r = correr_estudio(nombre, env)
        resultados.append(r)
        print(f"  {'ok' if r['ok'] else 'con problemas'} · {len(extraer_recomendaciones(r['salida']))} recomendación(es)", flush=True)

    informe = registrar(lab, fecha, resultados)
    texto = informe_telegram(fecha, resultados)
    print("\n" + texto)
    print(f"\nInforme completo: {informe}")

    token = limpiar_token(os.getenv("TELEGRAM_TOKEN", ""))
    chat = os.getenv("TELEGRAM_CHAT_ID") or str((cfg.get("servicio") or {}).get("telegram_chat_id") or "")
    tg = Telegram(token, chat)  # solo para ENVIAR: no registra comandos ni escucha
    if tg.activo:
        tg.enviar(texto)
        print("Informe enviado por Telegram.")
    else:
        print("Telegram no configurado (faltan TELEGRAM_TOKEN/CHAT_ID): informe solo en el log.")


# ============================================================================
# INSTALACIÓN DE LA AUTOMATIZACIÓN (se hace UNA vez en el VPS, no la hace el código):
#   El cron llama al lanzador del host lab_cron.sh (está en el repo, junto a este paquete). Ese
#   lanzador corre Lab adentro del contenedor y, si el lanzamiento falla porque el contenedor está
#   caído o Docker no responde, avisa por Telegram SIN depender de que Lab haya arrancado.
#
#   1) Bajar el lanzador al host (una vez; repetir tras cada cambio del script):
#        sudo curl -fsSL https://raw.githubusercontent.com/johnsosa627-lang/Nexaris/main/fabrica/lab_cron.sh \
#             -o /usr/local/bin/nexaris_lab_cron.sh && sudo chmod +x /usr/local/bin/nexaris_lab_cron.sh
#
#   2) Crear el archivo de credenciales del host (NO va al repo; debe ser de root y 600):
#        sudo nano /etc/nexaris_lab.env   ->   TELEGRAM_TOKEN=...   y   TELEGRAM_CHAT_ID=...
#        sudo chown root:root /etc/nexaris_lab.env && sudo chmod 600 /etc/nexaris_lab.env
#      (Si no es de root y 600/400, el lanzador NO lo carga: no manda el aviso, pero no corre riesgo.)
#
#   3) Agregar al crontab (sudo crontab -e), cada lunes 09:40 de Uruguay, prioridad baja:
#        CRON_TZ=America/Montevideo
#        PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
#        40 9 * * 1  /usr/local/bin/nexaris_lab_cron.sh
#
#   - El flock va DENTRO del lanzador: nunca dos corridas a la vez, ni desde el cron ni a mano.
#   - Cobertura de fallos: estudio que falla -> informe con "⚠️ Estudios con problemas"; Lab se cae
#     adentro -> _avisar_fallo (código 3); contenedor caído / Docker no responde -> lo avisa lab_cron.sh,
#     que además confirma que Telegram aceptó el mensaje (HTTP 200 + "ok":true) antes de darlo por enviado.
# ============================================================================


if __name__ == "__main__":
    try:
        main()
    except Exception as e:  # noqa: BLE001
        import traceback
        traceback.print_exc()   # queda en el log del laboratorio
        _avisar_fallo(e)        # avisa por Telegram ante una caída interna
        # Sale con código 3 = "me caí pero YA avisé". El lanzador del host (lab_cron.sh) lo
        # distingue de un fallo de lanzamiento (contenedor caído) para no mandar un aviso repetido.
        sys.exit(3)
