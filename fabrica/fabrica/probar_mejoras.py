"""Compara el sistema ACTUAL contra 3 mejoras propuestas, en el examen de fondeo. READ-ONLY: no toca nada
en vivo, no cambia parámetros. Es una corrida de análisis y termina.

Mejoras que compara (y las 3 combinadas):
  (1) freno diario que cuenta una pérdida solo si es peor que `umbral_R` (ej. -0.5R), no los "rasguños".
  (2) desempeño de los titulares por clima (alcista / bajista / lateral) — diagnóstico, no un cambio de regla.
  (3) tope de duración de las operaciones (máximo de velas), incluyendo el actual sin tope.

Para cada variante calcula, dentro y FUERA de muestra (split temporal 70/30): rentabilidad neta, drawdown
máximo, % de exámenes de fondeo superados (arrancando en cada día), % que rompe un límite, cantidad de
operaciones, profit factor, y riesgo de tocar el límite diario. Reporta el TAMAÑO de las muestras.

Supuestos (honestos): se re-corre el backtest de cada titular sobre su historial guardado; el freno diario se
aplica a la secuencia de operaciones del equipo por día; la simulación del examen arranca en cada día (como
`probar_examen`) y NO modela el tope de 3% de riesgo abierto simultáneo. El objetivo NO es la que más gana en
backtest, sino la que más veces PASA el examen sin romper los límites.

Uso en el servidor:
    python -m fabrica.probar_mejoras
"""
import logging
from typing import Optional

import numpy as np
import pandas as pd

log = logging.getLogger("fabrica")

OOS_FRAC = 0.30          # último 30% del historial = fuera de muestra (no se usa para elegir nada)
UMBRAL_FRENO_R = 0.5     # mejora (1): una pérdida cuenta para el freno solo si es peor que -0.5R
TOPES_DURACION = [None, 48, 96, 200]   # None = actual (sin tope extra); el resto, máximo de velas


def _trades_de_titular(cfg, bot, max_velas_cap: Optional[int] = None):
    """Re-corre el backtest de un titular y devuelve un DataFrame de operaciones (entrada_ts, salida_ts, r,
    velas). `max_velas_cap` acota la duración (mejora 3). Devuelve None si faltan datos."""
    from .datos import (SIMBOLO_LIDER, alinear_funding, cargar_funding, cargar_miedo_codicia, cargar_velas,
                        externos_para)
    from .generador import Evaluador
    from .bots import usa_externos
    from .motor import Costos

    carpeta = cfg["datos"]["carpeta"]
    velas = cargar_velas(carpeta, bot["simbolo"], bot["tf"])
    if velas.empty or len(velas) < 300:
        return None
    ts = velas["ts"].to_numpy()
    funding_df = cargar_funding(carpeta, bot["simbolo"])
    externos = None
    if usa_externos(bot["estrategia"]):
        externos = externos_para(ts, bot["tf"], funding_df, cargar_velas(carpeta, SIMBOLO_LIDER, bot["tf"]),
                                 cargar_miedo_codicia(carpeta))
    fund = alinear_funding(ts, funding_df, bot["tf"])  # funding COBRADO por vela (costo del motor)

    est = bot["estrategia"]
    if max_velas_cap is not None:
        est = {**est, "salidas": {**est["salidas"],
                                  "max_velas": min(est["salidas"].get("max_velas") or max_velas_cap, max_velas_cap)}}
    riesgo = float((cfg.get("fondeo") or {}).get("riesgo_pct") or cfg["riesgo"]["riesgo_por_operacion_pct"])
    ev = Evaluador(velas, fund, Costos.desde_config(cfg), riesgo_pct=riesgo,
                   apalancamiento_max=float(cfg["riesgo"]["apalancamiento_max"]), externos=externos)
    ops = ev.correr(est).operaciones
    return ops[ops["motivo"] != "fin de datos"].reset_index(drop=True) if not ops.empty else ops


def _clima_serie(cfg):
    """Serie de clima (alcista/bajista/lateral) de Bitcoin 4h sobre todo el historial, para etiquetar cada
    operación por el clima en que se abrió. Devuelve una pd.Series indexada por el ts de cierre de cada vela."""
    from .clima import serie_clima
    from .datos import SIMBOLO_LIDER, cargar_velas
    cc = cfg.get("clima") or {}
    btc = cargar_velas(cfg["datos"]["carpeta"], SIMBOLO_LIDER, "4h")
    if btc.empty:
        return None
    return serie_clima(btc, cc.get("adx_min", 20), cc.get("ema", 200))


def _serie_diaria(trades: pd.DataFrame, riesgo_frac: float, freno_umbral_R: Optional[float] = None):
    """Convierte operaciones (de todo el equipo) en una serie diaria de retorno (fracción del capital),
    aplicando el freno diario del equipo: tras 2 pérdidas seguidas EN EL DÍA (que cuenten), no entran más
    operaciones ese día. `freno_umbral_R`=None cuenta cualquier pérdida (sistema actual); =0.5 cuenta solo las
    peores que -0.5R (mejora 1)."""
    if trades is None or len(trades) == 0:
        return []
    t = trades.sort_values("salida_ts").reset_index(drop=True)
    t["dia"] = pd.to_datetime(t["salida_ts"], unit="ms", utc=True).dt.strftime("%Y-%m-%d")
    porfecha = {}
    for dia, grupo in t.groupby("dia"):
        seguidas = 0
        frenado = False
        suma = 0.0
        for r in grupo["r"]:
            if frenado:
                continue
            suma += r * riesgo_frac
            cuenta_perdida = r < 0 and (freno_umbral_R is None or r <= -freno_umbral_R)
            seguidas = seguidas + 1 if cuenta_perdida else 0
            if seguidas >= 2:
                frenado = True
        porfecha[dia] = suma
    return [(f, porfecha[f]) for f in sorted(porfecha)]


def _metricas(trades: pd.DataFrame, dias, meta, dia_pct, total_pct, taper_piso):
    from .probar_examen import simular_rolling
    roll = simular_rolling(dias, meta, dia_pct, total_pct, factor_base=1.0, taper_piso=taper_piso)
    rs = trades["r"].to_numpy() if trades is not None and len(trades) else np.array([])
    ganan = rs[rs > 0].sum()
    pierden = -rs[rs < 0].sum()
    pf = (ganan / pierden) if pierden > 0 else float("inf")
    neto = float(sum(r for _, r in dias))
    # riesgo de tocar el límite diario: % de días cuya pérdida supera el límite diario
    perd_dia = sum(1 for _, r in dias if -r >= dia_pct / 100.0)
    return {
        "operaciones": int(len(rs)),
        "neto_pct": neto * 100,
        "dd_max_pct": roll["peor_total_pct"],
        "pasa_pct": roll["pct_aprueba"],
        "rompe_pct": roll["pct_rompe"],
        "profit_factor": pf,
        "riesgo_limite_dia_pct": 100.0 * perd_dia / max(1, len(dias)),
        "dias": len(dias),
    }


def correr(cfg, estado_path: Optional[str] = None) -> dict:
    """Devuelve un dict con las métricas de cada variante, dentro y fuera de muestra, y el desglose por clima."""
    import json
    import os
    from .examen import banco

    # Titulares: del estado del desafío si existe; si no, el equipo que elegiría la liga del banco.
    titulares = []
    vivo = os.getenv("FABRICA_VIVO") or cfg["datos"].get("vivo") or ""
    estado_path = estado_path or (os.path.join(vivo, "estado_liga.json") if vivo else "")
    if estado_path and os.path.exists(estado_path):
        e = json.load(open(estado_path, encoding="utf-8"))
        titulares = [b for b in e.get("bots", {}).values() if b.get("rol") == "titular"]
    if not titulares:
        from .probar_examen import _variedad
        n = int((cfg.get("liga") or {}).get("max_titulares", 8))
        titulares = _variedad([r for r in banco(cfg) if r.get("estrategia")], n)

    f = cfg.get("fondeo") or {}
    meta, dia_pct, total_pct = float(f.get("meta_pct", 10)), float(f.get("perdida_dia_pct", 4)), float(f.get("perdida_total_pct", 6))
    taper_piso = float(f.get("taper_piso", 0.25))
    riesgo = float(f.get("riesgo_pct") or cfg["riesgo"]["riesgo_por_operacion_pct"])
    riesgo_frac = riesgo / 100.0

    clima_data = _clima_serie(cfg)

    def etiquetar_clima(trades):
        if trades is None or len(trades) == 0 or clima_data is None:
            return trades
        from .clima import clima_en
        trades = trades.copy()
        trades["clima"] = clima_en(trades["entrada_ts"].to_numpy(), clima_data)
        return trades

    # Backtest base de cada titular (una vez) y con cada tope de duración
    cache = {}

    def equipo_trades(cap):
        if cap in cache:
            return cache[cap]
        partes = [_trades_de_titular(cfg, b, cap) for b in titulares]
        partes = [etiquetar_clima(p) for p in partes if p is not None and len(p)]
        combinado = pd.concat(partes, ignore_index=True) if partes else pd.DataFrame(columns=["entrada_ts", "salida_ts", "r", "velas"])
        cache[cap] = combinado
        return combinado

    def dividir(trades):
        """Split temporal 70/30 por timestamp de salida."""
        if trades is None or len(trades) == 0:
            return trades, trades
        corte = trades["salida_ts"].quantile(1 - OOS_FRAC)
        return trades[trades["salida_ts"] <= corte], trades[trades["salida_ts"] > corte]

    def medir(trades, freno_umbral):
        return _metricas(trades, _serie_diaria(trades, riesgo_frac, freno_umbral), meta, dia_pct, total_pct, taper_piso)

    base = equipo_trades(None)
    variantes = {
        "actual": {"cap": None, "freno": None},
        "freno_-0.5R": {"cap": None, "freno": UMBRAL_FRENO_R},
        "duracion_48": {"cap": 48, "freno": None},
        "duracion_96": {"cap": 96, "freno": None},
        "combinada (freno + duracion_96)": {"cap": 96, "freno": UMBRAL_FRENO_R},
    }
    resultado = {"n_titulares": len(titulares), "variantes": {}}
    for nombre, v in variantes.items():
        trades = equipo_trades(v["cap"])
        dentro, fuera = dividir(trades)
        resultado["variantes"][nombre] = {
            "dentro": medir(dentro, v["freno"]),
            "fuera": medir(fuera, v["freno"]),
        }

    # Desglose por clima (del sistema actual): rendimiento promedio por operación en cada clima
    resultado["clima"] = {}
    if "clima" in base.columns:
        for cl, g in base.groupby("clima"):
            if cl is None:
                continue
            rs = g["r"].to_numpy()
            resultado["clima"][cl] = {"operaciones": int(len(rs)), "r_promedio": float(rs.mean()),
                                      "r_total": float(rs.sum()), "pct_ganadoras": float(100 * (rs > 0).mean())}
    return resultado


def texto(cfg, estado_path: Optional[str] = None) -> str:
    r = correr(cfg, estado_path)
    L = ["🔬 COMPARATIVA DE MEJORAS — examen de fondeo (análisis, no toca nada en vivo)",
         f"Titulares analizados: {r['n_titulares']} · split temporal 70% dentro / 30% fuera de muestra", ""]
    L.append("Variante → [DENTRO] pasa/rompe · neto · DD · PF · ops · riesgo-límite-día || [FUERA] pasa/rompe · neto · DD · ops")
    for nombre, v in r["variantes"].items():
        d, fu = v["dentro"], v["fuera"]
        L.append(f"• {nombre}:")
        L.append(f"    DENTRO: {d['pasa_pct']:.0f}% pasa / {d['rompe_pct']:.0f}% rompe · neto {d['neto_pct']:+.1f}% · "
                 f"DD {d['dd_max_pct']:.1f}% · PF {d['profit_factor']:.2f} · {d['operaciones']} ops ({d['dias']}d) · "
                 f"límite-día {d['riesgo_limite_dia_pct']:.1f}%")
        L.append(f"    FUERA:  {fu['pasa_pct']:.0f}% pasa / {fu['rompe_pct']:.0f}% rompe · neto {fu['neto_pct']:+.1f}% · "
                 f"DD {fu['dd_max_pct']:.1f}% · PF {fu['profit_factor']:.2f} · {fu['operaciones']} ops ({fu['dias']}d)")
    if r["clima"]:
        L.append("")
        L.append("Rendimiento de los titulares por clima (sistema actual, todo el historial):")
        for cl, c in r["clima"].items():
            L.append(f"  {cl}: {c['operaciones']} ops · R promedio {c['r_promedio']:+.3f} · "
                     f"{c['pct_ganadoras']:.0f}% ganadoras · R total {c['r_total']:+.1f}")
    L.append("")
    L.append("OBJETIVO: la que MÁS PASA sin romper (no la que más gana). Mirá el % rompe FUERA de muestra primero.")
    L.append("(Aproximación honesta con datos pasados; no garantiza el futuro. Fijate el tamaño de las muestras.)")
    return "\n".join(L)


def main():
    from .config import cargar_config
    print(texto(cargar_config()))


if __name__ == "__main__":
    main()
