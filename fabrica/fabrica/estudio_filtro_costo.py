"""Medidor del FILTRO DE COSTO: ¿conviene NO abrir las operaciones de stop tan ajustado que el costo
se las come? SOLO LECTURA: no toca nada en vivo, no cambia parámetros, no manda órdenes. Corre y termina.

Idea (principiada, no minería de datos):
  El tamaño de cada operación es nocional = min(riesgo / (dist_stop/precio), apalancamiento_max). Cuando el
  stop es MUY ajustado (dist pequeña), el nocional llega al tope y la comisión + slippage de ida y vuelta se
  vuelve enorme comparada con lo que se arriesga. Con riesgo 0,30% y tope 3x, una operación tope paga en
  costo de ida y vuelta ~0,42% del capital contra 0,30% de riesgo: CUESTA MÁS DE LO QUE ARRIESGA.

  El filtro saltea las operaciones cuyo nocional superaría un tope (= stop demasiado ajustado). Es info que
  se conoce EN EL MOMENTO DE ENTRAR (no mira el futuro). No sube el riesgo, no toca los titulares ni el
  apalancamiento: solo evita operaciones estructuralmente caras.

Cómo se valida (honesto):
  - Se re-corre el backtest de cada titular (su historial guardado) y se juntan todas las operaciones.
  - Split temporal 70% DENTRO de muestra / 30% FUERA (el 30% final no se usa para elegir el tope).
  - DENTRO se elige el tope de nocional que deja mejor la ganancia neta. Ese MISMO tope se aplica FUERA.
  - Se reporta la ganancia neta, el profit factor y la cantidad de operaciones, con y sin filtro, en los dos
    tramos, y cuánto aportaban (o restaban) las operaciones que el filtro saca.

Uso en el servidor:
    python -m fabrica.estudio_filtro_costo
"""
import logging
from typing import Optional

import numpy as np
import pandas as pd

from .probar_mejoras import OOS_FRAC, _trades_de_titular

log = logging.getLogger("fabrica")

# Topes de nocional a probar, como fracción del apalancamiento máximo (1.0 = saltar solo las que llegan al
# tope; valores más bajos saltan también stops algo menos ajustados). None = sistema actual (sin filtro).
FRACCIONES_TOPE = (None, 1.0, 0.9, 0.8, 0.7, 0.6, 0.5)


def _costo_ida_vuelta(cfg) -> float:
    """Costo de ida y vuelta como fracción del nocional: comisión + slippage de entrada y de salida."""
    c = cfg["costos"]
    return 2.0 * (c["comision_pct"] + c["slippage_pct"]) / 100.0


def _riesgo_frac(cfg) -> float:
    f = cfg.get("fondeo") or {}
    riesgo = float(f.get("riesgo_pct") or cfg["riesgo"]["riesgo_por_operacion_pct"])
    return riesgo / 100.0


def _titulares(cfg, estado_path: Optional[str]):
    import json
    import os
    from .examen import banco
    vivo = os.getenv("FABRICA_VIVO") or cfg["datos"].get("vivo") or ""
    estado_path = estado_path or (os.path.join(vivo, "estado_liga.json") if vivo else "")
    if estado_path and os.path.exists(estado_path):
        e = json.load(open(estado_path, encoding="utf-8"))
        titulares = [b for b in e.get("bots", {}).values() if b.get("rol") == "titular"]
        if titulares:
            return titulares
    from .probar_examen import _variedad
    n = int((cfg.get("liga") or {}).get("max_titulares", 8))
    return _variedad([r for r in banco(cfg) if r.get("estrategia")], n)


def _equipo_trades(cfg, titulares) -> pd.DataFrame:
    partes = [p for p in (_trades_de_titular(cfg, b) for b in titulares) if p is not None and len(p)]
    if not partes:
        return pd.DataFrame(columns=["salida_ts", "retorno", "r", "apalancamiento"])
    return pd.concat(partes, ignore_index=True)


def _dividir(trades: pd.DataFrame):
    """Split temporal 70/30 por timestamp de salida (igual que el resto de las pruebas)."""
    if trades is None or len(trades) == 0:
        return trades, trades
    corte = trades["salida_ts"].quantile(1 - OOS_FRAC)
    return trades[trades["salida_ts"] <= corte], trades[trades["salida_ts"] > corte]


def _metricas(trades: pd.DataFrame) -> dict:
    """Ganancia neta (suma de retornos), profit factor y cantidad de operaciones."""
    if trades is None or len(trades) == 0:
        return {"neto_pct": 0.0, "profit_factor": float("nan"), "operaciones": 0}
    rs = trades["retorno"].to_numpy(dtype=float)
    ganan = rs[rs > 0].sum()
    pierden = -rs[rs < 0].sum()
    pf = (ganan / pierden) if pierden > 0 else float("inf")
    return {"neto_pct": float(rs.sum()) * 100.0, "profit_factor": pf, "operaciones": int(len(rs))}


def _aplicar(trades: pd.DataFrame, tope_nocional: Optional[float]) -> pd.DataFrame:
    """Deja solo las operaciones que el filtro NO saltearía (nocional por debajo del tope)."""
    if trades is None or len(trades) == 0 or tope_nocional is None:
        return trades
    return trades[trades["apalancamiento"] < tope_nocional]


def correr(cfg, estado_path: Optional[str] = None) -> dict:
    titulares = _titulares(cfg, estado_path)
    trades = _equipo_trades(cfg, titulares)
    apal_max = float(cfg["riesgo"]["apalancamiento_max"])
    c_rt = _costo_ida_vuelta(cfg)
    riesgo_frac = _riesgo_frac(cfg)
    dentro, fuera = _dividir(trades)

    # Topes concretos (en unidades de nocional) a partir de las fracciones del apalancamiento máximo.
    topes = {}  # etiqueta -> tope_nocional (None = sin filtro)
    for fr in FRACCIONES_TOPE:
        topes["actual (sin filtro)" if fr is None else f"saltar nocional ≥ {fr * apal_max:.2f}x"] = \
            None if fr is None else fr * apal_max

    barrido = {}
    for etiqueta, tope in topes.items():
        barrido[etiqueta] = {
            "tope_nocional": tope,
            "dentro": _metricas(_aplicar(dentro, tope)),
            "fuera": _metricas(_aplicar(fuera, tope)),
        }

    # Elegir el tope que MÁS sube la neta DENTRO de muestra (sin mirar el 30% de afuera).
    candidatos = {k: v for k, v in barrido.items() if v["tope_nocional"] is not None}
    neto_actual_dentro = barrido["actual (sin filtro)"]["dentro"]["neto_pct"]
    mejor = max(candidatos, key=lambda k: candidatos[k]["dentro"]["neto_pct"], default=None)
    # Solo vale la pena si DENTRO de muestra mejora de verdad; si no, el filtro elegido es "ninguno".
    elegido = mejor if mejor and candidatos[mejor]["dentro"]["neto_pct"] > neto_actual_dentro else None

    # Diagnóstico del costo: cuántas operaciones cuestan (ida y vuelta) más de lo que arriesgan.
    dominadas = 0
    aporte_dominadas = 0.0
    if len(trades):
        costo_frac_cap = trades["apalancamiento"].to_numpy(dtype=float) * c_rt  # costo como fracción del capital
        mask_dom = costo_frac_cap > riesgo_frac
        dominadas = int(mask_dom.sum())
        aporte_dominadas = float(trades.loc[mask_dom, "retorno"].sum()) * 100.0

    return {
        "n_titulares": len(titulares),
        "operaciones_total": int(len(trades)),
        "apal_max": apal_max,
        "costo_ida_vuelta_pct": c_rt * 100.0,
        "riesgo_frac_pct": riesgo_frac * 100.0,
        "dominadas": dominadas,
        "aporte_dominadas_pct": aporte_dominadas,
        "barrido": barrido,
        "elegido": elegido,
        "n_dentro": int(len(dentro)) if dentro is not None else 0,
        "n_fuera": int(len(fuera)) if fuera is not None else 0,
    }


def texto(cfg, estado_path: Optional[str] = None) -> str:
    r = correr(cfg, estado_path)
    L = ["🔬 FILTRO DE COSTO — ¿conviene saltar las operaciones de stop tan ajustado que el costo se las come?",
         "SOLO LECTURA: no toca nada en vivo, no cambia parámetros, no manda órdenes.",
         f"Titulares: {r['n_titulares']} · operaciones: {r['operaciones_total']} "
         f"(dentro {r['n_dentro']} / fuera {r['n_fuera']}) · split 70/30 temporal",
         f"Costo ida y vuelta: {r['costo_ida_vuelta_pct']:.3f}% del nocional · riesgo por operación: "
         f"{r['riesgo_frac_pct']:.2f}% · apalancamiento máximo: {r['apal_max']:g}x",
         ""]
    L.append(f"Operaciones DOMINADAS por el costo (cuestan ida y vuelta MÁS de lo que arriesgan): "
             f"{r['dominadas']} · aporte neto de ellas: {r['aporte_dominadas_pct']:+.2f}% de capital")
    L.append("")
    L.append("Barrido de topes → [DENTRO] neto · PF · ops || [FUERA] neto · PF · ops")
    for etiqueta, v in r["barrido"].items():
        d, f = v["dentro"], v["fuera"]
        L.append(f"• {etiqueta}:")
        L.append(f"    DENTRO: neto {d['neto_pct']:+.2f}% · PF {d['profit_factor']:.2f} · {d['operaciones']} ops")
        L.append(f"    FUERA:  neto {f['neto_pct']:+.2f}% · PF {f['profit_factor']:.2f} · {f['operaciones']} ops")
    L.append("")
    if r["elegido"]:
        b = r["barrido"][r["elegido"]]
        base_f = r["barrido"]["actual (sin filtro)"]["fuera"]
        dif = b["fuera"]["neto_pct"] - base_f["neto_pct"]
        quitadas = base_f["operaciones"] - b["fuera"]["operaciones"]
        L.append(f"➡️ Tope elegido DENTRO de muestra: «{r['elegido']}».")
        L.append(f"   Aplicado FUERA de muestra: neto {base_f['neto_pct']:+.2f}% → {b['fuera']['neto_pct']:+.2f}% "
                 f"({dif:+.2f} puntos), sacando {quitadas} operaciones.")
        if dif > 0:
            L.append("   ✅ Mejora FUERA de muestra: hay evidencia a favor del filtro.")
        else:
            L.append("   ⚠️ NO mejora fuera de muestra: la mejora de adentro no se sostiene. NO conviene activarlo.")
    else:
        L.append("➡️ Ningún tope mejora la neta ni dentro de muestra: NO hay evidencia para activar el filtro.")
    L.append("")
    L.append("— LÍMITES HONESTOS —")
    L.append("• Son resultados de BACKTEST sobre el historial, no ganancias reales de la cuenta.")
    L.append("• El filtro solo SALTEA operaciones (nunca sube el riesgo, los titulares ni el apalancamiento).")
    L.append("• Sacar operaciones puede hacer que el examen de fondeo tarde más (menos operaciones por día).")
    L.append("• Nada se aplicó: el filtro en vivo está apagado (costos.filtro_nocional_max) hasta que John lo active.")
    return "\n".join(L)


def main():
    from .config import cargar_config
    print(texto(cargar_config()))


if __name__ == "__main__":
    main()
