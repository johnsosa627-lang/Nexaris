"""INVESTIGACIÓN — ¿conviene AMPLIAR NEXARIS con estrategias de reversión? Simula por separado 3 familias
(rebote en soporte, rechazo en resistencia, reversión a la media en lateral) y las compara contra los
titulares actuales y contra el combinado. READ-ONLY: no toca nada en vivo, no agrega estrategias, no cambia
titulares, riesgo ni config.

Honestidad: parámetros ESTÁNDAR de manual (sin optimizar); la robustez se juzga probando la MISMA estrategia
sobre TODAS las monedas (no una elegida), fuera de muestra y con costes/slippage/funding reales. Reporta nº de
operaciones y período. "Qué pasa si las señales fallan" = peor caída, % de perdedoras y peor operación.

Uso en el servidor:
    python -m fabrica.probar_ampliacion
"""
import logging

import numpy as np
import pandas as pd

from . import cuenta as C

log = logging.getLogger("fabrica")

TF = "1h"
_SAL = {"stop_tipo": "atr", "stop": 2.0, "tp_tipo": "atr", "tp": 3.0, "trailing": 0.0, "max_velas": 48}
# 3 familias con parámetros estándar (NO optimizados)
FAMILIAS = {
    "rebote_soporte": {"lado": "long", "reglas": [{"tipo": "rebote_bollinger", "n": 20, "k": 2.0}], "salidas": _SAL},
    "rechazo_resistencia": {"lado": "short", "reglas": [{"tipo": "rebote_bollinger", "n": 20, "k": 2.0}], "salidas": _SAL},
    "reversion_lateral": {"lado": "ambos",
                          "reglas": [{"tipo": "extremo_cierres", "n": 7}, {"tipo": "adx_filtro", "op": "<", "nivel": 20}],
                          "salidas": {**_SAL, "tp": 2.0}},
}


def _trades_estrategia(cfg, simbolo, estrategia, tf=TF):
    from .probar_mejoras import _trades_de_titular
    return _trades_de_titular(cfg, {"id": "x", "simbolo": simbolo, "tf": tf, "estrategia": estrategia}, None)


def _trades_familia(cfg, estrategia):
    """Backtest de la MISMA estrategia sobre todas las monedas (robustez por amplitud, no por elegir una)."""
    from .probar_diversificacion import aplicar_tope
    simbolos = cfg["datos"]["simbolos"]
    riesgo_frac = float((cfg.get("fondeo") or {}).get("riesgo_pct") or cfg["riesgo"]["riesgo_por_operacion_pct"]) / 100.0
    partes = []
    for s in simbolos:
        t = _trades_estrategia(cfg, s, estrategia)
        if t is not None and len(t):
            partes.append(t)
    if not partes:
        return pd.DataFrame(columns=["entrada_ts", "salida_ts", "r", "velas"]), 0
    crudas = pd.concat(partes, ignore_index=True)
    aceptadas, rechazadas = aplicar_tope(crudas, riesgo_frac, float(cfg["riesgo"]["riesgo_total_max_pct"]))
    return aceptadas, rechazadas


def _trades_titulares(cfg):
    import json
    import os
    from .probar_diversificacion import aplicar_tope
    vivo = os.getenv("FABRICA_VIVO") or cfg["datos"].get("vivo") or ""
    ruta = os.path.join(vivo, "estado_liga.json") if vivo else ""
    if not ruta or not os.path.exists(ruta):
        return None, None
    estado = json.load(open(ruta, encoding="utf-8"))
    riesgo_frac = float((cfg.get("fondeo") or {}).get("riesgo_pct") or cfg["riesgo"]["riesgo_por_operacion_pct"]) / 100.0
    from .probar_mejoras import _trades_de_titular
    partes = []
    for b in estado.get("bots", {}).values():
        if b.get("rol") == "titular":
            t = _trades_de_titular(cfg, b, None)
            if t is not None and len(t):
                partes.append(t)
    if not partes:
        return None, None
    aceptadas, _ = aplicar_tope(pd.concat(partes, ignore_index=True), riesgo_frac, float(cfg["riesgo"]["riesgo_total_max_pct"]))
    return aceptadas, estado


def _clima_de(cfg, trades):
    if trades is None or len(trades) == 0:
        return trades
    from .clima import clima_en, serie_clima
    from .datos import SIMBOLO_LIDER, cargar_velas
    btc = cargar_velas(cfg["datos"]["carpeta"], SIMBOLO_LIDER, "4h")
    if btc.empty:
        return trades
    serie = serie_clima(btc, (cfg.get("clima") or {}).get("adx_min", 20), (cfg.get("clima") or {}).get("ema", 200))
    t = trades.copy()
    t["clima"] = clima_en(t["entrada_ts"].to_numpy(), serie)
    return t


def _resumen(cfg, trades, nombre):
    from .probar_mejoras import OOS_FRAC, _metricas, _serie_diaria
    f = cfg.get("fondeo") or {}
    meta, dia_pct, total_pct = float(f.get("meta_pct", 10)), float(f.get("perdida_dia_pct", 4)), float(f.get("perdida_total_pct", 6))
    taper_piso = float(f.get("taper_piso", 0.25))
    riesgo_frac = float(f.get("riesgo_pct") or cfg["riesgo"]["riesgo_por_operacion_pct"]) / 100.0
    if trades is None or len(trades) == 0:
        return None
    t = _clima_de(cfg, trades)
    corte = t["salida_ts"].quantile(1 - OOS_FRAC)
    dentro, fuera = t[t["salida_ts"] <= corte], t[t["salida_ts"] > corte]
    rs = t["r"].to_numpy()
    por_clima = {}
    if "clima" in t.columns:
        for cl, g in t.groupby("clima"):
            if cl is not None:
                por_clima[cl] = {"n": int(len(g)), "r": round(float(g["r"].mean()), 3)}
    return {
        "nombre": nombre,
        "dentro": _metricas(dentro, _serie_diaria(dentro, riesgo_frac), meta, dia_pct, total_pct, taper_piso),
        "fuera": _metricas(fuera, _serie_diaria(fuera, riesgo_frac), meta, dia_pct, total_pct, taper_piso),
        "por_clima": por_clima,
        # qué pasa si las señales fallan:
        "pct_perdedoras": round(float((rs < 0).mean() * 100), 1),
        "peor_op_R": round(float(rs.min()), 2) if len(rs) else None,
        "serie_diaria": _serie_diaria(t, riesgo_frac),
    }


def _correlacion(serie_a, serie_b):
    da = dict(serie_a or [])
    db = dict(serie_b or [])
    comun = sorted(set(da) & set(db))
    if len(comun) < 20:
        return None
    a = np.array([da[d] for d in comun]); b = np.array([db[d] for d in comun])
    if a.std() == 0 or b.std() == 0:
        return 0.0
    return float(np.corrcoef(a, b)[0, 1])


def correr(cfg) -> dict:
    tit_trades, _ = _trades_titulares(cfg)
    base = _resumen(cfg, tit_trades, "NEXARIS actual (titulares)")
    res = {"base": base, "familias": {}}
    if base is None:
        return res
    for nombre, est in FAMILIAS.items():
        trades, rechazadas = _trades_familia(cfg, est)
        r = _resumen(cfg, trades, nombre)
        if r is None:
            res["familias"][nombre] = {"error": "sin operaciones"}
            continue
        r["correlacion_con_titulares"] = _correlacion(base["serie_diaria"], r["serie_diaria"])
        r["rechazadas_tope"] = rechazadas
        # combinado: titulares + esta familia (con el tope de 3% aplicado al conjunto)
        from .probar_diversificacion import aplicar_tope
        riesgo_frac = float((cfg.get("fondeo") or {}).get("riesgo_pct") or cfg["riesgo"]["riesgo_por_operacion_pct"]) / 100.0
        juntas, _ = aplicar_tope(pd.concat([tit_trades[["entrada_ts", "salida_ts", "r", "velas"]],
                                            trades[["entrada_ts", "salida_ts", "r", "velas"]]], ignore_index=True),
                                 riesgo_frac, float(cfg["riesgo"]["riesgo_total_max_pct"]))
        r["combinado"] = _resumen(cfg, juntas, f"titulares + {nombre}")
        res["familias"][nombre] = r
    return res


def _linea(m):
    return (f"pasa {m['pasa_pct']:.0f}% / rompe {m['rompe_pct']:.0f}% · neto {m['neto_pct']:+.1f}% · "
            f"DD {m['dd_max_pct']:.1f}% · PF {m['profit_factor']:.2f} · {m['operaciones']} ops")


def texto(cfg) -> str:
    r = correr(cfg)
    L = ["🔬 AMPLIACIÓN — ¿aportan las estrategias de REVERSIÓN? (análisis, no toca nada en vivo)",
         "Parámetros estándar (sin optimizar) · probado en TODAS las monedas · split 70/30 · costes y funding reales", ""]
    if r["base"] is None:
        return "\n".join(L + ["⚠️ No encontré los titulares en el estado en vivo. No invento datos."])
    b = r["base"]
    L.append(f"NEXARIS ACTUAL (titulares):")
    L.append(f"  FUERA: {_linea(b['fuera'])} · perdedoras {b['pct_perdedoras']}% · peor op {b['peor_op_R']}R")
    L.append("")
    for nombre, f in r["familias"].items():
        if "error" in f:
            L.append(f"• {nombre}: ⚠️ {f['error']}")
            continue
        corr = f["correlacion_con_titulares"]
        corr_txt = f"{corr:+.2f}" if corr is not None else "s/d"
        L.append(f"• {nombre.upper().replace('_', ' ')} (correlación con los titulares: {corr_txt}):")
        L.append(f"    SOLA  FUERA: {_linea(f['fuera'])}")
        L.append(f"    SOLA  DENTRO: {_linea(f['dentro'])}")
        clima = " · ".join(f"{k}:{v['r']:+.2f}R({v['n']})" for k, v in f["por_clima"].items()) or "s/d"
        L.append(f"    por clima: {clima}")
        L.append(f"    si fallan: {f['pct_perdedoras']}% perdedoras · peor op {f['peor_op_R']}R")
        if f.get("combinado"):
            L.append(f"    COMBINADO (titulares + esta) FUERA: {_linea(f['combinado']['fuera'])}")
    L += ["", "━━━ LECTURA ━━━",
          "Aporta ventaja real SI: gana neto FUERA de muestra, tiene correlación BAJA con los titulares (<0.3 →",
          "diversifica), y el COMBINADO mejora o iguala el actual SIN subir el drawdown ni el % rompe. Si pierde",
          "fuera de muestra, o está muy correlacionada, o empeora el combinado → se descarta.",
          "(Datos pasados, parámetros estándar sin optimizar; no garantiza el futuro.)"]
    return "\n".join(L)


def main():
    from .config import cargar_config
    print(texto(cargar_config()))


if __name__ == "__main__":
    main()
