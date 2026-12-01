"""ÁREA 4 — ¿se puede elegir MEJOR el equipo de titulares? Compara 3 formas de elegir 8 titulares del banco,
para el examen de fondeo. READ-ONLY: no toca nada en vivo.

Formas que compara (todas: 8 titulares, máximo por moneda, mismo riesgo, mismo tope de 3% abierto):
  (A) actual        → los mejores del banco que no se parezcan (tope de correlación 0.5), como la liga hoy.
  (B) sin_control   → los 8 de mayor fitness, SIN mirar correlación (para ver si el control de correlación ayuda).
  (C) max_diversidad→ elige el conjunto con la MENOR correlación promedio entre sí (máxima diversificación).

Objetivo: ver si alguna forma gana MÁS que la actual SIN empeorar la robustez (que el % rompe FUERA de muestra
siga en 0). Si están dentro del ruido, la actual es la que vale.

Uso en el servidor:
    python -m fabrica.probar_seleccion
"""
import logging

from . import cuenta as C

log = logging.getLogger("fabrica")

N = 8


def _corr(a, b):
    return abs(C.correlacion(a["retornos_diarios"], b["retornos_diarios"]))


def _cabe(elegidos, r, max_moneda):
    return sum(1 for e in elegidos if e["simbolo"] == r["simbolo"]) < max_moneda


def sel_actual(registros, max_corr, max_moneda):
    elegidos = []
    for r in registros:
        if len(elegidos) >= N:
            break
        if _cabe(elegidos, r, max_moneda) and all(_corr(r, e) < max_corr for e in elegidos):
            elegidos.append(r)
    return elegidos


def sel_sin_control(registros, max_moneda):
    elegidos = []
    for r in registros:
        if len(elegidos) >= N:
            break
        if _cabe(elegidos, r, max_moneda):
            elegidos.append(r)
    return elegidos


def sel_max_diversidad(registros, max_moneda):
    """Arranca con la mejor y agrega en cada paso la candidata que MENOS se correlaciona con las ya elegidas."""
    if not registros:
        return []
    elegidos = [registros[0]]
    candidatos = registros[1:]
    while len(elegidos) < N and candidatos:
        mejor, mejor_corr = None, 2.0
        for r in candidatos:
            if not _cabe(elegidos, r, max_moneda):
                continue
            c = max(_corr(r, e) for e in elegidos)
            if c < mejor_corr:
                mejor, mejor_corr = r, c
        if mejor is None:
            break
        elegidos.append(mejor)
        candidatos.remove(mejor)
    return elegidos


def correr(cfg) -> dict:
    from .examen import banco
    from .probar_diversificacion import aplicar_tope
    from .probar_mejoras import OOS_FRAC, _metricas, _serie_diaria, _trades_de_titular

    f = cfg.get("fondeo") or {}
    meta, dia_pct, total_pct = float(f.get("meta_pct", 10)), float(f.get("perdida_dia_pct", 4)), float(f.get("perdida_total_pct", 6))
    taper_piso = float(f.get("taper_piso", 0.25))
    riesgo_frac = float(f.get("riesgo_pct") or cfg["riesgo"]["riesgo_por_operacion_pct"]) / 100.0
    max_abierto = float(cfg["riesgo"]["riesgo_total_max_pct"])
    L = cfg.get("liga") or {}
    max_corr, max_moneda = float(L.get("max_correlacion", 0.5)), int(L.get("max_titulares_por_moneda", 2))

    registros = [r for r in banco(cfg) if r.get("retornos_diarios") and r.get("estrategia")]
    resultado = {"disponibles": len(registros), "metodos": {}}
    if not registros:
        return resultado

    import pandas as pd

    def evaluar(equipo):
        partes = [p for p in (_trades_de_titular(cfg, r) for r in equipo) if p is not None and len(p)]
        if not partes:
            return None
        aceptadas, _ = aplicar_tope(pd.concat(partes, ignore_index=True), riesgo_frac, max_abierto)
        if aceptadas is None or len(aceptadas) == 0:
            return None
        corte = aceptadas["salida_ts"].quantile(1 - OOS_FRAC)
        dentro, fuera = aceptadas[aceptadas["salida_ts"] <= corte], aceptadas[aceptadas["salida_ts"] > corte]
        # correlación promedio del equipo (diversificación lograda)
        corrs = [_corr(a, b) for i, a in enumerate(equipo) for b in equipo[i + 1:]]
        return {
            "corr_promedio": float(sum(corrs) / len(corrs)) if corrs else 0.0,
            "dentro": _metricas(dentro, _serie_diaria(dentro, riesgo_frac), meta, dia_pct, total_pct, taper_piso),
            "fuera": _metricas(fuera, _serie_diaria(fuera, riesgo_frac), meta, dia_pct, total_pct, taper_piso),
        }

    metodos = {
        "actual": sel_actual(registros, max_corr, max_moneda),
        "sin_control": sel_sin_control(registros, max_moneda),
        "max_diversidad": sel_max_diversidad(registros, max_moneda),
    }
    for nombre, equipo in metodos.items():
        r = evaluar(equipo)
        if r:
            resultado["metodos"][nombre] = r
    return resultado


def texto(cfg) -> str:
    r = correr(cfg)
    L = ["🔬 ÁREA 4 — ¿se puede elegir MEJOR los 8 titulares? (análisis, no toca nada en vivo)",
         f"Banco: {r['disponibles']} estrategias · 8 titulares · split 70/30 · tope 3% modelado", ""]
    if not r["metodos"]:
        return "\n".join(L + ["No hay estrategias con historial para simular."])
    for nombre, v in r["metodos"].items():
        d, fu = v["dentro"], v["fuera"]
        L.append(f"• {nombre} (correlación promedio entre titulares: {v['corr_promedio']:.2f}):")
        L.append(f"    DENTRO: {d['pasa_pct']:.0f}% pasa / {d['rompe_pct']:.0f}% rompe · neto {d['neto_pct']:+.1f}% · "
                 f"DD {d['dd_max_pct']:.1f}% · PF {d['profit_factor']:.2f} · {d['operaciones']} ops")
        L.append(f"    FUERA:  {fu['pasa_pct']:.0f}% pasa / {fu['rompe_pct']:.0f}% rompe · neto {fu['neto_pct']:+.1f}% · "
                 f"DD {fu['dd_max_pct']:.1f}% · PF {fu['profit_factor']:.2f} · {fu['operaciones']} ops")
    L.append("")
    L.append("LECTURA: si 'max_diversidad' gana MÁS neto que 'actual' con el mismo 0% rompe FUERA, elegir por")
    L.append("diversificación mejora la selección. Si están parejos (dentro del ruido), la actual ya es buena.")
    L.append("(Aproximación honesta con datos pasados; costes y funding reales. No garantiza el futuro.)")
    return "\n".join(L)


def main():
    from .config import cargar_config
    print(texto(cargar_config()))


if __name__ == "__main__":
    main()
