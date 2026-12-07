"""MEDICIÓN #1 (solo lectura): tu equipo EN VIVO (8 titulares) vs EN VIVO + 4 (12).

A diferencia de `probar_diversificacion` (que arma equipos nuevos desde el banco por backtest), este
arranca desde los 8 titulares REALES del estado en vivo y les agrega hasta 4 más del banco con las MISMAS
reglas de la liga (tope de correlación y máximo por moneda). Así mide la mejora SOBRE lo que ya corre.

READ-ONLY: no toca el estado, ni la config, ni el bot, ni el exchange. Es un proceso que arranca y termina.
No se despliega: se corre a mano una sola vez.
"""
import json
import os

import pandas as pd

from fabrica.config import cargar_config
from fabrica import cuenta as C
from fabrica.examen import banco, retornos_diarios
from fabrica.probar_diversificacion import aplicar_tope
from fabrica.probar_mejoras import OOS_FRAC, _metricas, _serie_diaria, _trades_de_titular


def main():
    cfg = cargar_config()
    f = cfg.get("fondeo") or {}
    meta = float(f.get("meta_pct", 10))
    dia_pct = float(f.get("perdida_dia_pct", 4))
    total_pct = float(f.get("perdida_total_pct", 6))
    taper_piso = float(f.get("taper_piso", 0.25))
    riesgo = float(f.get("riesgo_pct") or cfg["riesgo"]["riesgo_por_operacion_pct"])
    riesgo_frac = riesgo / 100.0
    max_abierto = float(cfg["riesgo"]["riesgo_total_max_pct"])
    L = cfg.get("liga") or {}
    max_corr = float(L.get("max_correlacion", 0.5))
    max_moneda = int(L.get("max_titulares_por_moneda", 2))

    vivo = os.getenv("FABRICA_VIVO") or cfg["datos"].get("vivo") or ""
    ruta = os.path.join(vivo, "estado_liga.json") if vivo else ""
    if not ruta or not os.path.exists(ruta):
        print("⚠️ No encontré el estado en vivo (estado_liga.json). No invento datos.")
        return
    estado = json.load(open(ruta, encoding="utf-8"))
    titulares = [b for b in estado.get("bots", {}).values() if b.get("rol") == "titular"]
    regs = [r for r in banco(cfg) if r.get("estrategia")]
    by_id = {r["id"]: r for r in regs}

    def trades_de(reg):
        return _trades_de_titular(cfg, {"id": reg.get("id", "x"), "simbolo": reg["simbolo"],
                                        "tf": reg["tf"], "estrategia": reg["estrategia"]})

    # Base = titulares en vivo, con sus retornos diarios (del banco por id, o del backtest) para la correlación.
    base = []
    for b in titulares:
        rd = b.get("retornos_diarios") or (by_id.get(b["id"], {}) or {}).get("retornos_diarios")
        if not rd:
            t = trades_de(b)
            rd = retornos_diarios(t) if t is not None and len(t) else {}
        base.append({"id": b["id"], "simbolo": b["simbolo"], "tf": b["tf"],
                     "estrategia": b["estrategia"], "retornos_diarios": rd})
    ids_base = {b["id"] for b in base}

    # Agregar hasta 4 más, sembrando desde la base (mismas reglas que la liga).
    equipo = list(base)
    nuevos = []
    for r in regs:
        if len(nuevos) >= 4:
            break
        if r["id"] in ids_base:
            continue
        if sum(1 for e in equipo if e["simbolo"] == r["simbolo"]) >= max_moneda:
            continue
        rd = r.get("retornos_diarios")
        if not rd:
            continue  # sin historial diario no puedo controlar la correlación: lo salteo
        if any(abs(C.correlacion(rd, e.get("retornos_diarios") or {})) >= max_corr for e in equipo):
            continue
        equipo.append({**r, "retornos_diarios": rd})
        nuevos.append(r)

    def medir(miembros):
        partes = [trades_de(m) for m in miembros]
        partes = [p for p in partes if p is not None and len(p)]
        crudas = pd.concat(partes, ignore_index=True)
        aceptadas, rech = aplicar_tope(crudas, riesgo_frac, max_abierto)
        corte = aceptadas["salida_ts"].quantile(1 - OOS_FRAC)
        dentro = aceptadas[aceptadas["salida_ts"] <= corte]
        fuera = aceptadas[aceptadas["salida_ts"] > corte]
        return {
            "rech": rech, "crudas": int(len(crudas)),
            "fuera": _metricas(fuera, _serie_diaria(fuera, riesgo_frac), meta, dia_pct, total_pct, taper_piso),
            "dentro": _metricas(dentro, _serie_diaria(dentro, riesgo_frac), meta, dia_pct, total_pct, taper_piso),
        }

    def linea(m):
        return (f"{m['pasa_pct']:.0f}% pasa / {m['rompe_pct']:.0f}% rompe · neto {m['neto_pct']:+.1f}% · "
                f"DD {m['dd_max_pct']:.1f}% · PF {m['profit_factor']:.2f} · {m['operaciones']} ops")

    print("🔬 MEDICIÓN #1 — tu equipo EN VIVO (8) vs EN VIVO + 4 (12). Solo lectura, no toca nada.")
    print(f"Titulares en vivo: {len(base)} · banco: {len(regs)} estrategias · split 70/30 · tope 3% modelado")

    r8 = medir(base)
    print(f"\nEQUIPO EN VIVO ({len(base)} titulares) (rechazó {r8['rech']} de {r8['crudas']} ops por el tope 3%):")
    print(f"  FUERA:  {linea(r8['fuera'])}")
    print(f"  DENTRO: {linea(r8['dentro'])}")

    if not nuevos:
        print("\nNo encontré titulares nuevos que cumplan las reglas (correlación < "
              f"{max_corr} y máximo {max_moneda} por moneda). Tu equipo ya cubre la diversificación disponible.")
    else:
        print(f"\nAgregué {len(nuevos)} titulares nuevos del banco:")
        for n in nuevos:
            print(f"  + {n['id']} {n['simbolo']} {n['tf']}")
        r12 = medir(equipo)
        print(f"\nEQUIPO EN VIVO + {len(nuevos)} ({len(equipo)} titulares) (rechazó {r12['rech']} de {r12['crudas']} ops por el tope 3%):")
        print(f"  FUERA:  {linea(r12['fuera'])}")
        print(f"  DENTRO: {linea(r12['dentro'])}")

    print("\n━━━ LECTURA ━━━")
    print("Vale la pena SI, con los 4 nuevos, el % rompe FUERA sigue en 0, sube el neto y el drawdown NO sube.")
    print("Si el neto no sube o el DD/el % rompe empeoran, el equipo de 8 ya está bien.")
    print("(Datos pasados, costes y funding reales. No garantiza el futuro.)")


if __name__ == "__main__":
    main()
