"""ÁREA 1 — ¿suma más titulares diversificados? Compara equipos de distinto tamaño (8/12/16 titulares NO
correlacionados, elegidos del banco con las MISMAS reglas que la liga: tope de correlación y máximo por
moneda), para el examen de fondeo. READ-ONLY: no toca nada en vivo, no cambia la config.

Clave de honestidad: modela el **tope de 3% de riesgo abierto simultáneo** (`riesgo_total_max_pct`). Más
titulares quieren operar a la vez, pero el 3% los frena — sin modelarlo, sumar titulares parecería mejor de
lo que es. Cada operación se procesa en orden; si el riesgo abierto ya está en el tope, esa señal NO entra.

Para cada tamaño calcula, DENTRO y FUERA de muestra (split temporal 70/30): rentabilidad neta, drawdown,
% de exámenes superados, % que rompe, operaciones (y cuántas rechazó el tope del 3%), profit factor. Objetivo:
ver si más diversificación sube la ganancia SIN empeorar la robustez (no romper).

Uso en el servidor:
    python -m fabrica.probar_diversificacion
"""
import logging
from typing import Optional

import pandas as pd

from . import cuenta as C

log = logging.getLogger("fabrica")

TAMANOS = [8, 12, 16]


def seleccionar(cfg, registros, n):
    """Elige hasta n estrategias del banco (mejor primero) que NO se parezcan entre sí: respeta el tope de
    correlación y el máximo por moneda, igual que la liga."""
    L = cfg.get("liga") or {}
    max_corr = float(L.get("max_correlacion", 0.5))
    max_moneda = int(L.get("max_titulares_por_moneda", 2))
    elegidos = []
    for r in registros:
        if len(elegidos) >= n:
            break
        if sum(1 for e in elegidos if e["simbolo"] == r["simbolo"]) >= max_moneda:
            continue
        if any(abs(C.correlacion(r["retornos_diarios"], e["retornos_diarios"])) >= max_corr for e in elegidos):
            continue
        elegidos.append(r)
    return elegidos


def aplicar_tope(trades: pd.DataFrame, riesgo_frac: float, max_pct: float):
    """Aplica el tope de riesgo abierto simultáneo: procesa las operaciones en orden de apertura y rechaza la
    que haría pasar el riesgo abierto del tope. Devuelve (operaciones_aceptadas, cuántas_rechazó)."""
    if trades is None or len(trades) == 0:
        return trades, 0
    t = trades.sort_values("entrada_ts").reset_index(drop=True)
    tope = max_pct / 100.0
    aceptadas, abiertas, rechazadas = [], [], 0
    for row in t.itertuples(index=False):
        ent = row.entrada_ts
        abiertas = [s for s in abiertas if s > ent]           # cerrar las que ya salieron
        if len(abiertas) * riesgo_frac + riesgo_frac > tope + 1e-9:
            rechazadas += 1
            continue
        aceptadas.append(row._asdict() if hasattr(row, "_asdict") else dict(row._asdict()))
        abiertas.append(row.salida_ts)
    return pd.DataFrame(aceptadas), rechazadas


def correr(cfg) -> dict:
    from .examen import banco
    from .probar_mejoras import OOS_FRAC, _metricas, _serie_diaria, _trades_de_titular

    f = cfg.get("fondeo") or {}
    meta, dia_pct, total_pct = float(f.get("meta_pct", 10)), float(f.get("perdida_dia_pct", 4)), float(f.get("perdida_total_pct", 6))
    taper_piso = float(f.get("taper_piso", 0.25))
    riesgo = float(f.get("riesgo_pct") or cfg["riesgo"]["riesgo_por_operacion_pct"])
    riesgo_frac = riesgo / 100.0
    max_abierto = float(cfg["riesgo"]["riesgo_total_max_pct"])

    registros = [r for r in banco(cfg) if r.get("retornos_diarios") and r.get("estrategia")]
    resultado = {"disponibles": len(registros), "tamanos": {}}
    if not registros:
        return resultado

    def dividir(trades):
        if trades is None or len(trades) == 0:
            return trades, trades
        corte = trades["salida_ts"].quantile(1 - OOS_FRAC)
        return trades[trades["salida_ts"] <= corte], trades[trades["salida_ts"] > corte]

    for n in TAMANOS:
        equipo = seleccionar(cfg, registros, n)
        partes = [_trades_de_titular(cfg, r) for r in equipo]
        partes = [p for p in partes if p is not None and len(p)]
        if not partes:
            continue
        crudas = pd.concat(partes, ignore_index=True)
        aceptadas, rechazadas = aplicar_tope(crudas, riesgo_frac, max_abierto)
        dentro, fuera = dividir(aceptadas)
        resultado["tamanos"][n] = {
            "titulares": len(equipo),
            "rechazadas_tope": rechazadas,
            "ops_totales": int(len(crudas)),
            "dentro": _metricas(dentro, _serie_diaria(dentro, riesgo_frac), meta, dia_pct, total_pct, taper_piso),
            "fuera": _metricas(fuera, _serie_diaria(fuera, riesgo_frac), meta, dia_pct, total_pct, taper_piso),
        }
    return resultado


def texto(cfg) -> str:
    r = correr(cfg)
    L = ["🔬 ÁREA 1 — ¿suma más titulares diversificados? (análisis, no toca nada en vivo)",
         f"Estrategias disponibles en el banco: {r['disponibles']} · split 70% dentro / 30% fuera · tope 3% riesgo abierto modelado",
         ""]
    if not r["tamanos"]:
        return "\n".join(L + ["No hay estrategias con historial para simular."])
    for n, v in r["tamanos"].items():
        d, fu = v["dentro"], v["fuera"]
        L.append(f"• {v['titulares']} titulares (rechazó {v['rechazadas_tope']} de {v['ops_totales']} ops por el tope del 3%):")
        L.append(f"    DENTRO: {d['pasa_pct']:.0f}% pasa / {d['rompe_pct']:.0f}% rompe · neto {d['neto_pct']:+.1f}% · "
                 f"DD {d['dd_max_pct']:.1f}% · PF {d['profit_factor']:.2f} · {d['operaciones']} ops ({d['dias']}d)")
        L.append(f"    FUERA:  {fu['pasa_pct']:.0f}% pasa / {fu['rompe_pct']:.0f}% rompe · neto {fu['neto_pct']:+.1f}% · "
                 f"DD {fu['dd_max_pct']:.1f}% · PF {fu['profit_factor']:.2f} · {fu['operaciones']} ops ({fu['dias']}d)")
    L.append("")
    L.append("LECTURA: si al subir titulares el % rompe FUERA sigue en 0 y sube el neto / las ops, más diversificación")
    L.append("suma sin empeorar la robustez. Si el tope rechaza muchas y el neto no sube, no vale la pena.")
    L.append("(Aproximación honesta con datos pasados; costes y funding reales incluidos. No garantiza el futuro.)")
    return "\n".join(L)


def main():
    from .config import cargar_config
    print(texto(cargar_config()))


if __name__ == "__main__":
    main()
