"""¿Cuánto cambia la FÁBRICA si suponemos un deslizamiento más realista? READ-ONLY: no toca nada en vivo,
no cambia parámetros, no opera, no escribe archivos. Es una corrida de análisis y termina.

Motivo (datos reales, dic/2026): en la demo de Binance el deslizamiento medido fue +0,044% por lado, pero
el backtest suponía 0,020%. Con costos optimistas, la fábrica puede estar aprobando estrategias que en vivo
rinden menos. La mejora propuesta: subir el supuesto a 0,045% (más exigente). Esto NO cambia el riesgo, los
titulares, los stops ni los frenos; solo cómo se PRUEBA y se SELECCIONA cada estrategia.

Qué mide, re-examinando CADA estrategia del banco en su mismo período de examen (los meses guardados que la
fábrica nunca usó para crearla), con los dos supuestos de deslizamiento:
  • base  = 0,020% por lado (lo que suponía la fábrica hasta ahora).
  • nuevo = 0,045% por lado (lo medido en la demo de Binance).
Para cada estrategia: operaciones, retorno NETO (con comisiones, deslizamiento y funding), profit factor y si
APRUEBA el examen con los mismos umbrales de hoy. Reporta cuántas dejarían de pasar con el supuesto nuevo
(esas son las que solo aprobaban por costos optimistas) y cuánto baja la neta en promedio.

Mismos umbrales, mismas velas, misma simulación: lo único que cambia entre las dos columnas es el supuesto de
deslizamiento, así la comparación es justa.

Uso en el servidor (solo lectura):
    python -m fabrica.estudio_deslizamiento
"""
import logging
from statistics import median
from typing import Optional

from .examen import _evaluador, banco
from .motor import Costos

log = logging.getLogger("fabrica")

SLIP_BASE = 0.020   # % por lado: lo que suponía la fábrica
SLIP_NUEVO = 0.045  # % por lado: lo medido en la demo de Binance (dic/2026)


def _costos(cfg: dict, slip_pct: float) -> Costos:
    """Costos iguales a los de la config PERO con el deslizamiento fijado (comisión y stop no cambian)."""
    c = cfg["costos"]
    return Costos(float(c["comision_pct"]), float(slip_pct) / 100.0, bool(c["usar_funding"]),
                  float(c.get("slippage_stop_pct", 0.03)))


def _umbrales_examen(cfg: dict, reg: dict) -> dict:
    e = dict(cfg["examen"])
    if reg.get("nivel") == "exploracion":
        e.update((cfg.get("exploracion") or {}).get("examen", {}))
    return e


def _pasa(cfg: dict, reg: dict, m: dict) -> tuple:
    """Mismos criterios que examen.examinar: operaciones, ganar plata, profit factor y caída prevista."""
    e = _umbrales_examen(cfg, reg)
    caida_prevista = (reg.get("montecarlo") or {}).get("drawdown_p95_pct") or cfg["filtros"]["max_drawdown_pct"]
    motivos = []
    if m["operaciones"] < e["min_operaciones"]:
        motivos.append(f"pocas operaciones ({m['operaciones']} < {e['min_operaciones']})")
    if m["retorno_pct"] <= 0:
        motivos.append(f"perdió plata ({m['retorno_pct']:+.1f}%)")
    if m["profit_factor"] < e["min_profit_factor"]:
        motivos.append(f"profit factor bajo ({m['profit_factor']:.2f} < {e['min_profit_factor']})")
    if m["max_drawdown_pct"] > caida_prevista:
        motivos.append(f"cayó más de lo previsto ({m['max_drawdown_pct']:.1f}% > {caida_prevista:.1f}%)")
    return (not motivos), motivos


def correr(cfg: dict) -> dict:
    """Re-examina el banco con los dos supuestos de deslizamiento. Solo lectura (no escribe nada)."""
    import numpy as np

    registros = [r for r in banco(cfg, todas=True)
                 if r.get("estado", "banco") == "banco" and r.get("estrategia") and r.get("corte_examen_ms")]

    evaluadores: dict = {}
    filas = []
    for reg in registros:
        clave = (reg["simbolo"], reg["tf"])
        try:
            if clave not in evaluadores:
                evaluadores[clave] = _evaluador(cfg, *clave)
            velas, ev = evaluadores[clave]
        except Exception:  # noqa: BLE001 - sin datos de esa moneda, no se puede re-examinar
            log.warning("Deslizamiento: sin datos para %s %s", *clave)
            continue
        corte = int(reg["corte_examen_ms"])
        inicio = int(np.searchsorted(velas["ts"].to_numpy(), corte, side="left"))
        if inicio >= len(velas):
            continue
        try:
            sen = ev.senales(reg["estrategia"])  # se calcula una sola vez; solo cambian los costos
            mb = ev.correr(reg["estrategia"], desde=inicio, costos=_costos(cfg, SLIP_BASE), sen=sen).metricas
            mn = ev.correr(reg["estrategia"], desde=inicio, costos=_costos(cfg, SLIP_NUEVO), sen=sen).metricas
        except Exception:  # noqa: BLE001 - una estrategia rota no frena el estudio
            log.debug("Deslizamiento: no pude re-examinar %s", reg.get("id"))
            continue
        pasa_b, _ = _pasa(cfg, reg, mb)
        pasa_n, motivos_n = _pasa(cfg, reg, mn)
        filas.append({
            "id": reg.get("id"), "simbolo": reg["simbolo"], "tf": reg["tf"],
            "ops": int(mn["operaciones"]),
            "neto_base": float(mb["retorno_pct"]), "neto_nuevo": float(mn["retorno_pct"]),
            "pf_base": float(mb["profit_factor"]), "pf_nuevo": float(mn["profit_factor"]),
            "pasa_base": pasa_b, "pasa_nuevo": pasa_n, "motivos_nuevo": motivos_n,
        })

    pasa_base = [f for f in filas if f["pasa_base"]]
    caen = [f for f in filas if f["pasa_base"] and not f["pasa_nuevo"]]  # dejan de pasar al exigir más
    deltas = [f["neto_nuevo"] - f["neto_base"] for f in filas]
    deltas_pf = [f["pf_nuevo"] - f["pf_base"] for f in filas]
    return {
        "evaluadas": len(filas),
        "slip_base": SLIP_BASE, "slip_nuevo": SLIP_NUEVO,
        "costo_extra_ida_vuelta_pct": 2 * (SLIP_NUEVO - SLIP_BASE),
        "pasan_base": len(pasa_base),
        "pasan_nuevo": sum(1 for f in filas if f["pasa_nuevo"]),
        "dejan_de_pasar": caen,
        "delta_neto_medio": sum(deltas) / len(deltas) if deltas else 0.0,
        "delta_neto_mediana": median(deltas) if deltas else 0.0,
        "delta_pf_mediana": median(deltas_pf) if deltas_pf else 0.0,
        "filas": filas,
    }


def texto(cfg: dict) -> str:
    r = correr(cfg)
    L = ["🔬 ESTUDIO — deslizamiento 0,020% vs 0,045% (análisis, no toca nada en vivo)",
         f"Re-examina el banco en su mismo período de examen. Lo único que cambia es el supuesto de deslizamiento.",
         f"Costo extra por operación ida+vuelta al pasar a 0,045%: {r['costo_extra_ida_vuelta_pct']:.3f}% del nocional.",
         ""]
    if r["evaluadas"] == 0:
        L.append("No hay estrategias del banco con datos para re-examinar (¿faltan velas?).")
        return "\n".join(L)

    perdidas = len(r["dejan_de_pasar"])
    pct = 100 * perdidas / max(1, r["pasan_base"])
    L.append(f"Estrategias re-examinadas: {r['evaluadas']}")
    L.append(f"Aprueban con 0,020% (base): {r['pasan_base']}")
    L.append(f"Aprueban con 0,045% (nuevo): {r['pasan_nuevo']}")
    L.append(f"→ Dejan de aprobar al exigir más: {perdidas} ({pct:.0f}% de las que pasaban). "
             f"Esas aprobaban por costos optimistas.")
    L.append(f"Caída de la neta por el supuesto más duro: mediana {r['delta_neto_mediana']:+.2f} pp · "
             f"media {r['delta_neto_medio']:+.2f} pp · profit factor mediana {r['delta_pf_mediana']:+.3f}.")
    L.append("")
    if r["dejan_de_pasar"]:
        L.append("Las que dejan de pasar (solo aprobaban con costos optimistas):")
        for f in sorted(r["dejan_de_pasar"], key=lambda x: x["neto_nuevo"])[:20]:
            L.append(f"  {f['id']} {f['simbolo']} {f['tf']}: neto {f['neto_base']:+.1f}% → {f['neto_nuevo']:+.1f}% "
                     f"· {'; '.join(f['motivos_nuevo'])}")

    L.append("")
    L.append(f"RESUMEN: deslizamiento 0,020%→0,045% · re-examinadas {r['evaluadas']}")
    L.append(f"RESUMEN: aprueban {r['pasan_base']} (0,020%) → {r['pasan_nuevo']} (0,045%); "
             f"dejan de pasar {perdidas} ({pct:.0f}%)")
    L.append(f"RESUMEN: neta cae mediana {r['delta_neto_mediana']:+.2f} pp; "
             f"las que caen aprobaban por costos optimistas")
    L.append("RESUMEN: subir el supuesto EXIGE MÁS (no es riesgo). Decisión de John.")
    L.append("")
    L.append("CÓMO LEERLO: el 0,045% es lo MEDIDO en la demo de Binance. Si al usarlo muchas estrategias dejan")
    L.append("de pasar, es señal de que estaban aprobando con costos demasiado buenos y en vivo rendirían menos.")
    L.append("No baja la exigencia ni cambia el riesgo; la sube. (Datos pasados; no garantiza el futuro.)")
    return "\n".join(L)


def main():
    from .config import cargar_config
    logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(message)s")
    print(texto(cargar_config()))


if __name__ == "__main__":
    main()
