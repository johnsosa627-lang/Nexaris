"""ESTUDIO COMBINADO (solo lectura): ¿qué combinación sube el NETO SEMANAL de NEXARIS sin subir el riesgo?

Parte del equipo REAL en vivo (los titulares del estado del desafío, sin sesgo de supervivencia) y mide,
FUERA de muestra (último 30% por fecha de cierre), el sistema actual contra palancas que NO suben el riesgo
ni aflojan las protecciones:
  A) ACTUAL                      — 8 titulares, freno 2 pérdidas seguidas, tope 3% abierto, sin tope de duración
  B) ACTUAL + duración 96 velas  — corta operaciones largas (menos funding), mismo riesgo
  C) ACTUAL + freno -0.5R        — el freno cuenta sólo pérdidas peores que -0.5R (ignora rasguños)
  D) +4 diversificados (12)      — agrega hasta 4 titulares del banco con las reglas de la liga (corr<0.5, ≤2/moneda)
  E) COMBINADA (12 + duración 96)— la mejor diversificación + corte de duración

Todas respetan: riesgo por operación, tope 3% de riesgo abierto, máximo por moneda, correlación y el freno
diario. Ninguna sube la plata, el apalancamiento ni baja una protección.

Para cada variante reporta, DENTRO y FUERA de muestra:
  - neto total, drawdown máximo, % de exámenes de fondeo que PASA, % que ROMPE, profit factor, nº de ops
  - NETO SEMANAL: media y mediana por semana, peor semana, % de semanas positivas  ← el objetivo de John

Honestidad: los +4 se eligen mirando su historial, así que su magnitud va OPTIMISTA (sesgo de selección);
el historial en vivo es corto; datos pasados no garantizan el futuro. No toca estado, config, bot ni exchange.

Uso en el servidor:
    curl -fsSL <raw-url>/fabrica/probar_combinada.py | docker exec -i $(docker ps -q -f name=orangutanjh_fabrica | head -1) python -
"""
import json
import os
import statistics as st

import pandas as pd

from fabrica.config import cargar_config
from fabrica import cuenta as C
from fabrica.examen import banco, retornos_diarios
from fabrica.probar_diversificacion import aplicar_tope
from fabrica.probar_mejoras import OOS_FRAC, _metricas, _serie_diaria, _trades_de_titular


def _semanal(dias):
    """De la serie diaria [(YYYY-MM-DD, retorno_frac)] arma el neto por semana ISO y devuelve estadísticos."""
    if not dias:
        return {"semanas": 0, "media_pct": 0.0, "mediana_pct": 0.0, "peor_pct": 0.0, "pos_pct": 0.0}
    porsem = {}
    for f, r in dias:
        iso = pd.Timestamp(f).isocalendar()
        clave = f"{iso.year}-S{iso.week:02d}"
        porsem[clave] = porsem.get(clave, 0.0) + r
    vals = [v * 100 for v in porsem.values()]
    return {
        "semanas": len(vals),
        "media_pct": st.mean(vals),
        "mediana_pct": st.median(vals),
        "peor_pct": min(vals),
        "pos_pct": 100.0 * sum(1 for v in vals if v > 0) / len(vals),
    }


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
    cap_dur = 96                 # tope de duración a probar (velas); None = actual sin tope
    freno_umbral = 0.5           # -0.5R para la variante C

    vivo = os.getenv("FABRICA_VIVO") or cfg["datos"].get("vivo") or ""
    ruta = os.path.join(vivo, "estado_liga.json") if vivo else ""
    if not ruta or not os.path.exists(ruta):
        print("⚠️ No encontré el estado en vivo (estado_liga.json). No invento datos. Corré esto en el servidor.")
        return
    estado = json.load(open(ruta, encoding="utf-8"))
    titulares = [b for b in estado.get("bots", {}).values() if b.get("rol") == "titular"]
    if not titulares:
        print("⚠️ El estado no tiene titulares. No hay nada que medir.")
        return
    regs = [r for r in banco(cfg) if r.get("estrategia")]
    by_id = {r["id"]: r for r in regs}

    def meta_de(reg):
        return {"id": reg.get("id", "x"), "simbolo": reg["simbolo"], "tf": reg["tf"], "estrategia": reg["estrategia"]}

    def rd_de(b):
        rd = b.get("retornos_diarios") or (by_id.get(b.get("id"), {}) or {}).get("retornos_diarios")
        if not rd:
            t = _trades_de_titular(cfg, meta_de(b))
            rd = retornos_diarios(t) if t is not None and len(t) else {}
        return rd

    base = [{"id": b["id"], "simbolo": b["simbolo"], "tf": b["tf"], "estrategia": b["estrategia"],
             "retornos_diarios": rd_de(b)} for b in titulares]
    ids_base = {b["id"] for b in base}

    # Agregar hasta 4 diversificados (mismas reglas de la liga)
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
            continue
        if any(abs(C.correlacion(rd, e.get("retornos_diarios") or {})) >= max_corr for e in equipo):
            continue
        equipo.append({**r, "retornos_diarios": rd})
        nuevos.append(r)

    def medir(miembros, cap, freno):
        partes = [_trades_de_titular(cfg, meta_de(m), cap) for m in miembros]
        partes = [p for p in partes if p is not None and len(p)]
        if not partes:
            return None
        crudas = pd.concat(partes, ignore_index=True)
        aceptadas, rech = aplicar_tope(crudas, riesgo_frac, max_abierto)
        corte = aceptadas["salida_ts"].quantile(1 - OOS_FRAC)
        out = {"rech": rech, "crudas": int(len(crudas))}
        for etiqueta, sub in (("dentro", aceptadas[aceptadas["salida_ts"] <= corte]),
                              ("fuera", aceptadas[aceptadas["salida_ts"] > corte])):
            dias = _serie_diaria(sub, riesgo_frac, freno)
            m = _metricas(sub, dias, meta, dia_pct, total_pct, taper_piso)
            m["sem"] = _semanal(dias)
            out[etiqueta] = m
        return out

    variantes = [
        ("A) ACTUAL (8)", base, None, None),
        ("B) ACTUAL + duración 96 (8)", base, cap_dur, None),
        ("C) ACTUAL + freno -0.5R (8)", base, None, freno_umbral),
    ]
    if nuevos:
        variantes += [
            (f"D) +{len(nuevos)} diversificados ({len(equipo)})", equipo, None, None),
            (f"E) COMBINADA ({len(equipo)} + duración 96)", equipo, cap_dur, None),
        ]

    def linea(m):
        s = m["sem"]
        return (f"neto {m['neto_pct']:+.1f}% · DD {m['dd_max_pct']:.1f}% · {m['pasa_pct']:.0f}% pasa / "
                f"{m['rompe_pct']:.0f}% rompe · PF {m['profit_factor']:.2f} · {m['operaciones']} ops\n"
                f"          semana: media {s['media_pct']:+.2f}% · mediana {s['mediana_pct']:+.2f}% · "
                f"peor {s['peor_pct']:+.2f}% · {s['pos_pct']:.0f}% semanas en verde ({s['semanas']} sem)")

    print("🔬 ESTUDIO COMBINADO — ¿qué sube el NETO SEMANAL sin subir el riesgo? (solo lectura, no toca nada)")
    print(f"Equipo en vivo: {len(base)} titulares · banco: {len(regs)} · split 70/30 · tope 3% y freno modelados")
    if nuevos:
        print(f"Diversificados agregados ({len(nuevos)}): " + ", ".join(f"{n['id']} {n['simbolo']} {n['tf']}" for n in nuevos))
    else:
        print("No hubo titulares nuevos que cumplan correlación<%.1f y ≤%d por moneda: la diversificación ya está cubierta." % (max_corr, max_moneda))

    for nombre, miembros, cap, freno in variantes:
        r = medir(miembros, cap, freno)
        if r is None:
            print(f"\n{nombre}: sin datos suficientes."); continue
        print(f"\n{nombre}  (tope 3% rechazó {r['rech']} de {r['crudas']} ops)")
        print(f"  FUERA:  {linea(r['fuera'])}")
        print(f"  DENTRO: {linea(r['dentro'])}")

    print("\n━━━ CÓMO LEERLO ━━━")
    print("Mirá SIEMPRE el bloque FUERA (fuera de muestra). Una mejora vale la pena SÓLO si, contra A):")
    print("  • sube la MEDIA semanal y NO empeora la PEOR semana,")
    print("  • mantiene % rompe en 0 y el DD máximo igual o más bajo,")
    print("  • el PF no cae.")
    print("Si una variante sube el neto pero empeora la peor semana o el DD, NO sirve para el desafío.")
    print("Aviso honesto: los +4 (D, E) van optimistas por sesgo de selección; el historial en vivo es corto.")
    print("(Costes, comisiones y funding reales. Datos pasados no garantizan el futuro.)")


if __name__ == "__main__":
    main()
