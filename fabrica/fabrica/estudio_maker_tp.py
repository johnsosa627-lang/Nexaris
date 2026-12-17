"""MEDIDOR: ¿cuánto ahorra cerrar el take-profit como orden LÍMITE (maker) en vez de a MERCADO (taker)? (SOLO LECTURA)

Mide una sola mejora concreta de EJECUCIÓN, sin tocar nada vivo: no cambia el motor, el ejecutor, los 8
titulares, el riesgo 0,30%, los stops ni las entradas. No opera, no despliega, no usa claves de trading.

Idea: hoy el bot cierra en el take-profit con una orden a MERCADO (taker 0,055%). Si el TP se coloca como
orden LÍMITE reduceOnly en el precio objetivo (maker 0,020%), se llena por construcción cuando el precio llega
y cobra la comisión barata. Es un ahorro seguro, porque NO cambia qué operaciones se toman ni dónde salen:
solo baja la comisión de la salida en las operaciones que ya ganan por take-profit.

Cómo se mide (honesto):
  - Se reconstruyen las operaciones de los 8 titulares ACTUALES, con el tope de 3% abierto, igual que el resto.
  - Se parte el historial 70% / 30% y se mide SOLO en el 30% FUERA DE MUESTRA (no se usó para diseñar esto;
    de hecho esta mejora es mecánica, no se "entrenó" con ningún dato).
  - En cada salida por take-profit, el ahorro = nocional × (taker − maker) × (precio_salida / precio_entrada).
  - Se informa el ahorro en puntos de capital y como % de la ganancia bruta, separando REAL vs histórico.

Esto es una SIMULACIÓN de costos sobre datos históricos (backtest), NO ganancia real garantizada. Sirve para
dimensionar la mejora antes de que John decida implementarla. Nada se aplica.

Correr a mano (en el servidor, dentro del contenedor):
    python -m fabrica.estudio_maker_tp
"""
import json
import os

import pandas as pd

from fabrica.config import cargar_config
from fabrica.probar_mejoras import OOS_FRAC, _trades_de_titular
from fabrica.probar_diversificacion import aplicar_tope

# Fees reales de Bybit (perpetuos, cuenta estándar). El modelo del motor usa 0,05% parejo; en vivo el taker
# real es 0,055%. El ahorro se mide con las tasas REALES de lo que pasaría en la cuenta.
TAKER = 0.00055
MAKER = 0.00020
COLS = ["entrada_ts", "salida_ts", "precio_entrada", "precio_salida", "retorno", "r", "motivo", "apalancamiento"]


def _ahorro_tp(trades):
    """Ahorro total (fracción de capital) de pasar las salidas por take-profit de taker a maker."""
    tp = trades[trades["motivo"] == "take-profit"]
    if tp.empty:
        return 0.0, 0
    # nocional (= apalancamiento, múltiplo de capital) × (taker−maker) × (ps/pe)
    ahorro = (tp["apalancamiento"] * (TAKER - MAKER) * (tp["precio_salida"] / tp["precio_entrada"])).sum()
    return float(ahorro), int(len(tp))


def _bruto_neto(trades):
    """Retorno simple del tramo (suma de retornos por operación, en fracción de capital)."""
    return float(trades["retorno"].sum()) if len(trades) else 0.0


# Tasas de llenado como maker a considerar: NO asumimos que el 100% de los TP se llenan como maker.
# Un TP que no se llena como límite cae al cierre de respaldo a mercado (taker) = costo de HOY → ahorro 0 en ese.
# Por eso el ahorro neto a una tasa de llenado f es, de forma conservadora, ahorro_total × f.
TASAS_LLENADO = (1.00, 0.90, 0.80, 0.70)


def _sensibilidad(ahorro_full, tasas=TASAS_LLENADO):
    """Ahorro neto a distintas tasas de llenado maker. No asume que todos los TP se llenan como maker:
    los que caen al respaldo a mercado pagan taker (como hoy), así que no aportan ahorro ni penalizan."""
    return [(t, ahorro_full * t) for t in tasas]


def main(cfg=None, estado_path=None):
    cfg = cfg or cargar_config()
    riesgo = float((cfg.get("fondeo") or {}).get("riesgo_pct") or cfg["riesgo"]["riesgo_por_operacion_pct"])
    riesgo_frac = riesgo / 100.0
    max_abierto = float(cfg["riesgo"]["riesgo_total_max_pct"])

    if estado_path:
        ruta = estado_path
    else:
        vivo = os.getenv("FABRICA_VIVO") or (cfg.get("datos") or {}).get("vivo") or ""
        ruta = os.path.join(vivo, "estado_liga.json") if vivo else ""
    if not ruta or not os.path.exists(ruta):
        print("⚠️ No encontré el estado en vivo. Corré esto en el servidor.")
        return
    estado = json.load(open(ruta, encoding="utf-8"))
    titulares = [b for b in estado.get("bots", {}).values() if b.get("rol") == "titular"]
    if not titulares:
        print("❌ No hay titulares en el estado.")
        return

    print("🔬 TAKE-PROFIT MAKER vs TAKER — bajar el costo de la salida sin tocar nada más. SOLO LECTURA.")
    print(f"{len(titulares)} titulares · riesgo {riesgo}% · split entrenamiento {1 - OOS_FRAC:.0%} / fuera de muestra {OOS_FRAC:.0%}")
    print(f"Fees reales Bybit: taker {TAKER*100:.3f}% · maker {MAKER*100:.3f}% · ahorro por lado {(TAKER-MAKER)*100:.3f}%")
    print("Simulación de costos sobre histórico (backtest). Nada se aplicó: el sistema vivo sigue igual.\n")

    partes = []
    for b in titulares:
        t = _trades_de_titular(cfg, b)
        if t is not None and len(t):
            partes.append(t[[c for c in COLS if c in t.columns]])
    if not partes:
        print("❌ No pude reconstruir operaciones de los titulares.")
        return
    base = pd.concat(partes, ignore_index=True)
    acept, _ = aplicar_tope(base, riesgo_frac, max_abierto)
    if acept is None or len(acept) == 0:
        print("❌ El equipo no dejó operaciones medibles.")
        return

    corte = acept["salida_ts"].quantile(1 - OOS_FRAC)
    fuera = acept[acept["salida_ts"] > corte]
    # dos mitades del fuera de muestra, para mostrar que el ahorro es estable (no depende de un tramo)
    medio = fuera["salida_ts"].quantile(0.5)
    mitad1 = fuera[fuera["salida_ts"] <= medio]
    mitad2 = fuera[fuera["salida_ts"] > medio]

    print("━━━ RESULTADO FUERA DE MUESTRA (el 30% no usado para diseñar) ━━━")
    for etiqueta, tr in (("FUERA de muestra (todo)", fuera), ("  · 1ª mitad", mitad1), ("  · 2ª mitad", mitad2)):
        if len(tr) == 0:
            continue
        ahorro, n_tp = _ahorro_tp(tr)
        bruto = _bruto_neto(tr)
        n_total = len(tr)
        ahorro_pct = ahorro * 100.0
        print(f"{etiqueta}: {n_tp}/{n_total} salidas por TP · ahorro +{ahorro_pct:.2f} pts de capital "
              f"(neto del tramo {bruto*100:+.1f}%)")

    ahorro_tot, n_tp = _ahorro_tp(fuera)
    bruto = _bruto_neto(fuera)
    print()
    print("━━━ AHORRO NETO SEGÚN CUÁNTOS TP SE LLENAN COMO MAKER (no asumimos 100%) ━━━")
    for tasa, ahorro in _sensibilidad(ahorro_tot):
        linea = f"  {tasa*100:.0f}% de los TP como maker → +{ahorro*100:.2f} pts de capital"
        if bruto > 0:
            linea += f"  (+{(ahorro / bruto)*100:.1f}% sobre el neto del tramo)"
        print(linea)
    print("  (Los TP que NO se llenan como maker caen al cierre de respaldo a mercado = taker, como HOY: ahorro 0, sin penalizar.)")
    print()
    print("━━━ LECTURA ━━━")
    print(f"• En el fuera de muestra, {n_tp} de {len(fuera)} operaciones salieron por take-profit.")
    print(f"• Tope (todos maker): +{ahorro_tot*100:.2f} pts de capital" +
          (f" (+{(ahorro_tot / bruto)*100:.1f}% sobre el neto del tramo {bruto*100:+.1f}%)." if bruto > 0 else "."))
    print("• El TP es un precio objetivo: una orden límite reduceOnly puesta ahí se llena cuando el precio llega.")
    print()
    print("━━━ LÍMITES HONESTOS ━━━")
    print("• Usa operaciones de BACKTEST (histórico) y sus precios de salida modelados, NO el registro real de la cuenta.")
    print("• El '100%' es un TOPE (mejor caso). La tabla de arriba muestra el ahorro si parte de los TP no se llenan.")
    print("• No modela llenados parciales ni reversiones tras un TP no llenado; por eso se da un rango, no un número único.")
    print("• Solo baja la comisión de la salida por take-profit; entradas y stops siguen a mercado (taker) a propósito.")
    print("• La mejora es real pero modesta: es optimización de costo, no una ventaja nueva de estrategia.")
    print("• El ahorro real depende de tu nivel de comisión en Bybit (acá se usó estándar 0,055% / 0,020%).")
    print("• Nada se aplicó: los 8 titulares, el riesgo 0,30% y los parámetros siguen igual.")


if __name__ == "__main__":
    main()
