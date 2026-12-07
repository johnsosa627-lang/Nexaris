"""INVESTIGACIÓN de calidad de selección de titulares (SOLO LECTURA, no toca nada).

Método sin fuga de datos:
  - SELECCIÓN = operaciones hasta un corte global por fecha.
  - VALIDACIÓN = operaciones después del corte. NUNCA se usa para elegir.
Los filtros se aplican con datos de SELECCIÓN; el rendimiento se mide en VALIDACIÓN.

Compara filtros para las 🧪 (objetivos 1 y 2): el actual (≥5 ops, R>0) contra versiones más duras
(más operaciones, y prueba estadística t≥2). Para cada uno reporta:
  - cuántas estrategias SOBREVIVEN el filtro (el costo en oportunidades),
  - cómo rinde el equipo de titulares así elegido EN LA VALIDACIÓN (neto, DD, PF, % rompe),
  - comparado con el equipo EN VIVO actual (objetivo 5),
  - y cuáles de los 8 titulares actuales pasarían cada filtro.

No modifica estado, config, estrategias ni riesgo. Es un proceso que arranca y termina.
"""
import json
import os
from datetime import datetime, timezone

import numpy as np
import pandas as pd

from fabrica.config import cargar_config
from fabrica import cuenta as C
from fabrica.examen import banco, retornos_diarios
from fabrica.probar_diversificacion import aplicar_tope
from fabrica.probar_mejoras import OOS_FRAC, _metricas, _serie_diaria, _trades_de_titular


def _t_stat(rs):
    rs = np.asarray(rs, float)
    if len(rs) < 2 or rs.std(ddof=1) == 0:
        return 0.0
    return float(rs.mean() / (rs.std(ddof=1) / np.sqrt(len(rs))))


def _trades(cfg, reg):
    try:
        return _trades_de_titular(cfg, {"id": reg["id"], "simbolo": reg["simbolo"],
                                        "tf": reg["tf"], "estrategia": reg["estrategia"]})
    except Exception as e:  # noqa: BLE001
        print(f"  (saltada {reg.get('id')}: {str(e)[:80]})", flush=True)
        return None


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
    tam = int(L.get("max_titulares", 8))

    regs = [r for r in banco(cfg) if r.get("estrategia")]
    print(f"🔬 INVESTIGACIÓN calidad de selección — SOLO LECTURA. Banco: {len(regs)} estrategias.", flush=True)
    print("Backtesteando cada estrategia una vez (puede tardar varios minutos)...", flush=True)

    datos = []
    for i, r in enumerate(regs):
        t = _trades(cfg, r)
        if t is not None and len(t):
            datos.append((r, t))
        if (i + 1) % 50 == 0:
            print(f"  ... {i + 1}/{len(regs)}", flush=True)
    if not datos:
        print("No hay estrategias con operaciones. Fin.")
        return

    todas = pd.concat([t["salida_ts"] for _, t in datos])
    corte = float(todas.quantile(1 - OOS_FRAC))
    corte_fecha = datetime.fromtimestamp(corte / 1000, tz=timezone.utc).date().isoformat()

    info = []
    for r, t in datos:
        sel = t[t["salida_ts"] <= corte]
        val = t[t["salida_ts"] > corte]
        rs = sel["r"].to_numpy()
        info.append({
            "id": r["id"], "simbolo": r["simbolo"], "tf": r["tf"], "nivel": r.get("nivel"),
            "n_sel": int(len(rs)), "avgR_sel": float(rs.mean()) if len(rs) else 0.0,
            "t_sel": _t_stat(rs), "rd_sel": retornos_diarios(sel), "val": val,
        })

    def elegir(cands, n):
        orden = sorted(cands, key=lambda x: x["t_sel"], reverse=True)  # calidad en SELECCIÓN
        eq = []
        for x in orden:
            if len(eq) >= n:
                break
            if sum(1 for e in eq if e["simbolo"] == x["simbolo"]) >= max_moneda:
                continue
            if any(abs(C.correlacion(x["rd_sel"], e["rd_sel"])) >= max_corr for e in eq):
                continue
            eq.append(x)
        return eq

    def medir(miembros):
        partes = [m["val"] for m in miembros if m.get("val") is not None and len(m["val"])]
        if not partes:
            return None
        crudas = pd.concat(partes, ignore_index=True)
        acept, _ = aplicar_tope(crudas, riesgo_frac, max_abierto)
        if acept is None or len(acept) == 0:
            return None
        return _metricas(acept, _serie_diaria(acept, riesgo_frac), meta, dia_pct, total_pct, taper_piso)

    def linea(m):
        if m is None:
            return "sin datos en validación"
        return (f"{m['pasa_pct']:.0f}% pasa / {m['rompe_pct']:.0f}% rompe · neto {m['neto_pct']:+.1f}% · "
                f"DD {m['dd_max_pct']:.1f}% · PF {m['profit_factor']:.2f} · {m['operaciones']} ops")

    filtros = {
        "S0 actual (>=5 ops, R>0)": lambda x: x["n_sel"] >= 5 and x["avgR_sel"] > 0,
        "S1a (>=10 ops, R>0)": lambda x: x["n_sel"] >= 10 and x["avgR_sel"] > 0,
        "S1b (>=20 ops, R>0)": lambda x: x["n_sel"] >= 20 and x["avgR_sel"] > 0,
        "S2 (>=5 ops, t>=2)": lambda x: x["n_sel"] >= 5 and x["t_sel"] >= 2.0,
        "S3 duro (>=20 ops, t>=2)": lambda x: x["n_sel"] >= 20 and x["t_sel"] >= 2.0,
    }

    print(f"\nCorte: SELECCIÓN hasta {corte_fecha} · VALIDACIÓN después (nunca usada para elegir)")
    print(f"Equipos de {tam} titulares con reglas de la liga (correlación<{max_corr}, máx {max_moneda}/moneda).\n")
    for nombre, fn in filtros.items():
        pool = [x for x in info if fn(x)]
        eq = elegir(pool, tam)
        print(f"• {nombre}: sobreviven {len(pool)} de {len(info)} estrategias · equipo de {len(eq)}")
        print(f"    VALIDACIÓN: {linea(medir(eq))}")

    # Referencia: equipo EN VIVO actual, medido en la MISMA validación (objetivo 5).
    vivo = os.getenv("FABRICA_VIVO") or cfg["datos"].get("vivo") or ""
    ruta = os.path.join(vivo, "estado_liga.json") if vivo else ""
    if ruta and os.path.exists(ruta):
        est = json.load(open(ruta, encoding="utf-8"))
        tit = [b for b in est.get("bots", {}).values() if b.get("rol") == "titular"]
        by_id = {x["id"]: x for x in info}
        miembros = []
        for b in tit:
            if b["id"] in by_id:
                miembros.append(by_id[b["id"]])
                continue
            t = _trades(cfg, b)
            if t is not None and len(t):
                sel = t[t["salida_ts"] <= corte]
                rs = sel["r"].to_numpy()
                miembros.append({"id": b["id"], "simbolo": b["simbolo"], "tf": b["tf"],
                                 "n_sel": int(len(rs)), "avgR_sel": float(rs.mean()) if len(rs) else 0.0,
                                 "t_sel": _t_stat(rs), "val": t[t["salida_ts"] > corte]})
        print(f"\n• TU EQUIPO EN VIVO ({len(miembros)} titulares) — referencia:")
        print(f"    VALIDACIÓN: {linea(medir(miembros))}")
        print("\n¿Cuáles de tus titulares pasarían cada filtro (con sus datos de SELECCIÓN)?")
        for m in miembros:
            s0 = m["n_sel"] >= 5 and m["avgR_sel"] > 0
            s1b = m["n_sel"] >= 20 and m["avgR_sel"] > 0
            s3 = m["n_sel"] >= 20 and m["t_sel"] >= 2.0
            marca = " ".join([("S0" if s0 else "—"), ("S1b" if s1b else "—"), ("S3" if s3 else "—")])
            print(f"    {m['id']} {m['simbolo']} {m['tf']}: {m['n_sel']} ops · R {m['avgR_sel']:+.2f} · t {m['t_sel']:+.1f} → {marca}")
    else:
        print("\n⚠️ No encontré el estado en vivo: no puedo comparar contra tus 8 actuales.")

    print("\n━━━ LÍMITES HONESTOS ━━━")
    print("- SELECCIÓN y VALIDACIÓN son ventanas separadas por fecha; la de validación no se usa para elegir.")
    print("- El banco ya es un universo pre-aprobado (pasaron su examen al crearse): comparo filtros DENTRO de ese pool.")
    print("- Las estrategias se optimizaron sobre datos que incluyen la selección: la prueba definitiva es EN VIVO.")
    print("- El riesgo de cola (crashes) queda mal medido: hay pocos eventos de caída fuerte en el historial.")
    print("- Equipos de igual tamaño para comparar CALIDAD del filtro; 'sobreviven N' = costo en oportunidades.")


if __name__ == "__main__":
    main()
