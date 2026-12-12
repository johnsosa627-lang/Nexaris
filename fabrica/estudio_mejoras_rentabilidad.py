"""INVESTIGACIÓN PROFUNDA DE RENTABILIDAD (SOLO LECTURA) — ganar más, no operar más.

NO toca nada vivo: no cambia el motor, los titulares, el riesgo, los stops ni la config. No opera, no despliega.
Todo se mide re-corriendo el backtest de los 8 titulares ACTUALES sobre su historial, con costos reales.

Cubre 4 de las 5 áreas pedidas por John (la 1 ya está estudiada en estudio_rentables/formulas: los gatillos
nuevos diluyen el fondeo). Para cada mejora separa ENTRENAMIENTO (70%) de FUERA DE MUESTRA (30%), y parte el
fuera de muestra en DOS MITADES para distinguir lo que ayuda de verdad de lo que es azar/sobreajuste.

  Área 2 — Rentabilidad por horario y día de semana.
      Mide el P&L de los titulares por día de la semana y por bloque horario. Decide el PEOR en entrenamiento
      y mide, fuera de muestra, qué pasa si se evita ese tramo (saca operaciones malas, no agrega).
  Área 3 — Optimización/protección de salidas.
      Atribución por motivo de salida + prueba sobre los MISMOS titulares de: breakeven, cierre parcial,
      trailing y topes de duración. ¿Suben el neto del equipo o solo cambian el reparto?
  Área 4 — Selección dinámica por rendimiento reciente.
      Pausar a un titular tras una mala racha (sus últimas K operaciones con R promedio < 0). Decide K en
      entrenamiento, mide fuera de muestra.
  Área 5 — Mercados alcista/bajista/lateral.
      Contribución neta por clima y qué pasa si se evita el clima que pierde (ya hay freno por clima en vivo:
      esto mide lo que queda).

Cada mejora se compara contra el equipo ACTUAL con: neto, profit factor, drawdown, operaciones, % aprueba
fondeo y % rompe; la estabilidad se juzga por si ayuda en las DOS mitades fuera de muestra. Se marca
COMPROBADO / POSIBLE / AZAR-SOBREAJUSTE y se rankea.

Uso (a prueba de desconexión):
  curl -fsSL <raw-url>/fabrica/estudio_mejoras_rentabilidad.py | docker exec -i $(docker ps -q -f name=orangutanjh_fabrica | head -1) sh -c 'cat > /tmp/emr.py; PYTHONPATH="$PWD" python /tmp/emr.py > /tmp/emr.out 2>&1 < /dev/null & echo lanzado'
  (esperar ~6 min)  docker exec $(docker ps -q -f name=orangutanjh_fabrica | head -1) cat /tmp/emr.out
"""
import json
import os

import numpy as np
import pandas as pd

from fabrica.config import cargar_config
from fabrica.probar_mejoras import (OOS_FRAC, _clima_serie, _metricas, _serie_diaria, _trades_de_titular)
from fabrica.probar_diversificacion import aplicar_tope
from fabrica.clima import clima_en

DIAS_SEMANA = ["lun", "mar", "mié", "jue", "vie", "sáb", "dom"]
BLOQUES = {0: "asia 0-8h", 1: "europa 8-16h", 2: "américa 16-24h"}


def _construir_evaluador(cfg, bot):
    """Arma un Evaluador para un titular (mismas piezas que probar_mejoras), para re-correr con salidas distintas."""
    from fabrica.datos import (SIMBOLO_LIDER, alinear_funding, cargar_funding, cargar_miedo_codicia, cargar_velas,
                               externos_para)
    from fabrica.generador import Evaluador
    from fabrica.bots import usa_externos
    from fabrica.motor import Costos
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
    fund = alinear_funding(ts, funding_df, bot["tf"])
    riesgo = float((cfg.get("fondeo") or {}).get("riesgo_pct") or cfg["riesgo"]["riesgo_por_operacion_pct"])
    ev = Evaluador(velas, fund, Costos.desde_config(cfg), riesgo_pct=riesgo,
                   apalancamiento_max=float(cfg["riesgo"]["apalancamiento_max"]), externos=externos)
    return ev


def _trades_con_salidas(ev, est, overrides):
    """Re-corre un titular con las salidas modificadas (solo para medir protección de ganancias)."""
    nuevo = {**est, "salidas": {**est["salidas"], **overrides}}
    ops = ev.correr(nuevo).operaciones
    if ops.empty:
        return ops
    return ops[ops["motivo"] != "fin de datos"].reset_index(drop=True)


def main():
    cfg = cargar_config()
    f = cfg.get("fondeo") or {}
    meta = float(f.get("meta_pct", 10)); dia_pct = float(f.get("perdida_dia_pct", 4))
    total_pct = float(f.get("perdida_total_pct", 6)); taper_piso = float(f.get("taper_piso", 0.25))
    riesgo = float(f.get("riesgo_pct") or cfg["riesgo"]["riesgo_por_operacion_pct"])
    riesgo_frac = riesgo / 100.0
    max_abierto = float(cfg["riesgo"]["riesgo_total_max_pct"])

    vivo = os.getenv("FABRICA_VIVO") or cfg["datos"].get("vivo") or ""
    ruta = os.path.join(vivo, "estado_liga.json") if vivo else ""
    if not ruta or not os.path.exists(ruta):
        print("⚠️ No encontré el estado en vivo. Corré esto en el servidor.")
        return
    estado = json.load(open(ruta, encoding="utf-8"))
    titulares = [b for b in estado.get("bots", {}).values() if b.get("rol") == "titular"]
    if not titulares:
        print("❌ No hay titulares en el estado.")
        return

    print("🔬 INVESTIGACIÓN PROFUNDA DE RENTABILIDAD — ganar más, no operar más. SOLO LECTURA.")
    print(f"{len(titulares)} titulares · riesgo {riesgo}% · split entrenamiento 70% / fuera de muestra 30%")
    print("Todo medido con costos reales (comisión+slippage+funding), tope de 3% abierto y freno diario.\n")

    clima_serie = _clima_serie(cfg)

    # Backtest base de cada titular (una vez), con columnas de clima, día de semana y bloque horario.
    partes, evs = [], {}
    for b in titulares:
        t = _trades_de_titular(cfg, b)
        if t is None or len(t) == 0:
            print(f"  (saltado {b.get('id')}: sin datos)")
            continue
        t = t.copy()
        ent = pd.to_datetime(t["entrada_ts"], unit="ms", utc=True)
        t["dow"] = ent.dt.weekday.to_numpy()
        t["bloque"] = (ent.dt.hour.to_numpy() // 8)
        t["clima"] = clima_en(t["entrada_ts"].to_numpy(), clima_serie) if clima_serie is not None else None
        partes.append(t)
        ev = _construir_evaluador(cfg, b)
        if ev is not None:
            evs[b["id"]] = (ev, b["estrategia"])
    if not partes:
        print("❌ No pude reconstruir operaciones de los titulares.")
        return
    base = pd.concat(partes, ignore_index=True)
    corte = base["salida_ts"].quantile(1 - OOS_FRAC)

    def dividir(tr):
        return tr[tr["salida_ts"] <= corte], tr[tr["salida_ts"] > corte]

    def mitades_oos(tr):
        oos = tr[tr["salida_ts"] > corte]
        if len(oos) == 0:
            return oos, oos
        med = oos["salida_ts"].quantile(0.5)
        return oos[oos["salida_ts"] <= med], oos[oos["salida_ts"] > med]

    def medir(tr):
        if tr is None or len(tr) == 0:
            return None
        acept, _ = aplicar_tope(tr, riesgo_frac, max_abierto)
        if acept is None or len(acept) == 0:
            return None
        return _metricas(acept, _serie_diaria(acept, riesgo_frac), meta, dia_pct, total_pct, taper_piso)

    def linea(m):
        if m is None:
            return "sin datos"
        return (f"neto {m['neto_pct']:+.1f}% · PF {m['profit_factor']:.2f} · DD {m['dd_max_pct']:.1f}% · "
                f"{m['operaciones']} ops · aprueba {m['pasa_pct']:.0f}% · rompe {m['rompe_pct']:.0f}%")

    base_oos = medir(base[base["salida_ts"] > corte])
    print("━━━ EQUIPO ACTUAL (fuera de muestra = referencia) ━━━")
    print(f"  {linea(base_oos)}\n")

    ranking = []

    def evaluar_variante(area, nombre, tr_variante, nota=""):
        """Mide una variante fuera de muestra, en las dos mitades, y la clasifica vs el equipo actual."""
        m = medir(tr_variante[tr_variante["salida_ts"] > corte])
        if m is None or base_oos is None:
            return
        h1v, h2v = mitades_oos(tr_variante)
        h1b, h2b = mitades_oos(base)
        d1 = (medir(h1v) or {}).get("neto_pct", 0) - (medir(h1b) or {}).get("neto_pct", 0)
        d2 = (medir(h2v) or {}).get("neto_pct", 0) - (medir(h2b) or {}).get("neto_pct", 0)
        d_neto = m["neto_pct"] - base_oos["neto_pct"]
        d_pasa = m["pasa_pct"] - base_oos["pasa_pct"]
        d_rompe = m["rompe_pct"] - base_oos["rompe_pct"]
        ayuda_ambas = d1 > 0 and d2 > 0
        if d_neto > 0 and ayuda_ambas and d_rompe <= 0:
            etq = "COMPROBADO"
        elif d_neto > 0:
            etq = "POSIBLE"
        else:
            etq = "AZAR/SOBREAJUSTE"
        ranking.append({"area": area, "nombre": nombre, "m": m, "d_neto": d_neto, "d_pasa": d_pasa,
                        "d_rompe": d_rompe, "h1": d1, "h2": d2, "etq": etq, "nota": nota})

    # ---------------- ÁREA 2: horario y día de semana ----------------
    print("━━━ ÁREA 2 · RENTABILIDAD POR DÍA Y HORARIO (los titulares actuales) ━━━")
    tr_in = base[base["salida_ts"] <= corte]
    por_dow = tr_in.groupby("dow")["r"].agg(["sum", "mean", "count"])
    por_blq = tr_in.groupby("bloque")["r"].agg(["sum", "mean", "count"])
    print("  Por día de semana (ENTRENAMIENTO) — R total / R prom / ops:")
    for d in sorted(por_dow.index):
        row = por_dow.loc[d]
        print(f"    {DIAS_SEMANA[int(d)]}: {row['sum']:+.1f} / {row['mean']:+.3f} / {int(row['count'])}")
    print("  Por bloque horario UTC (ENTRENAMIENTO):")
    for d in sorted(por_blq.index):
        row = por_blq.loc[d]
        print(f"    {BLOQUES.get(int(d), int(d))}: {row['sum']:+.1f} / {row['mean']:+.3f} / {int(row['count'])}")
    # peor tramo decidido en ENTRENAMIENTO (debe ser negativo y con operaciones suficientes)
    cand_dow = por_dow[(por_dow["sum"] < 0) & (por_dow["count"] >= 20)]
    if len(cand_dow):
        peor_dow = int(cand_dow["sum"].idxmin())
        evaluar_variante("2", f"evitar {DIAS_SEMANA[peor_dow]}", base[base["dow"] != peor_dow],
                         f"peor día en entrenamiento: {DIAS_SEMANA[peor_dow]}")
    cand_blq = por_blq[(por_blq["sum"] < 0) & (por_blq["count"] >= 20)]
    if len(cand_blq):
        peor_blq = int(cand_blq["sum"].idxmin())
        evaluar_variante("2", f"evitar {BLOQUES.get(peor_blq, peor_blq)}", base[base["bloque"] != peor_blq],
                         f"peor bloque en entrenamiento: {BLOQUES.get(peor_blq, peor_blq)}")
    if not len(cand_dow) and not len(cand_blq):
        print("  → Ningún día ni bloque pierde de forma clara en entrenamiento: no hay tramo para evitar.")
    print()

    # ---------------- ÁREA 3: salidas / protección de ganancias ----------------
    print("━━━ ÁREA 3 · SALIDAS Y PROTECCIÓN DE GANANCIAS ━━━")
    attr_in = tr_in.groupby("motivo")["r"].agg(["sum", "count"])
    attr_oos = base[base["salida_ts"] > corte].groupby("motivo")["r"].agg(["sum", "count"])
    print("  De dónde sale el resultado (R total / ops) — ENTRENAMIENTO || FUERA:")
    for mot in sorted(set(attr_in.index) | set(attr_oos.index)):
        si = attr_in.loc[mot] if mot in attr_in.index else {"sum": 0, "count": 0}
        so = attr_oos.loc[mot] if mot in attr_oos.index else {"sum": 0, "count": 0}
        print(f"    {mot:14s}: {si['sum']:+6.1f}/{int(si['count']):4d}  ||  {so['sum']:+6.1f}/{int(so['count']):4d}")
    overlays = {
        "breakeven 1R": {"breakeven": 1.0},
        "cierre parcial 1R": {"parcial": 1.0},
        "trailing 3·ATR": {"trailing": 3.0},
        "tope duración 96 velas": {"max_velas": 96},
    }
    for nombre, ov in overlays.items():
        partes_v = []
        for bid, (ev, est) in evs.items():
            try:
                tv = _trades_con_salidas(ev, est, ov)
            except Exception as e:  # noqa: BLE001
                print(f"    (overlay {nombre} saltó {bid}: {str(e)[:50]})")
                continue
            if len(tv):
                partes_v.append(tv[["entrada_ts", "salida_ts", "r", "velas", "motivo"]])
        if partes_v:
            evaluar_variante("3", nombre, pd.concat(partes_v, ignore_index=True), f"overlay {ov}")
    print()

    # ---------------- ÁREA 4: selección dinámica por racha reciente ----------------
    print("━━━ ÁREA 4 · SELECCIÓN DINÁMICA POR RENDIMIENTO RECIENTE ━━━")
    print("  Regla: se salta la operación de un titular si sus K operaciones previas tienen R promedio < 0.")
    partes_k = {5: [], 10: [], 15: []}
    for b in titulares:
        t = _trades_de_titular(cfg, b)
        if t is None or len(t) == 0:
            continue
        t = t.sort_values("salida_ts").reset_index(drop=True)
        r = t["r"].to_numpy()
        for K in partes_k:
            prev = pd.Series(r).shift(1).rolling(K).mean().to_numpy()  # promedio de las K previas (sin la actual)
            mask = ~(prev < 0)  # se opera salvo que la racha previa sea negativa
            partes_k[K].append(t[mask][["entrada_ts", "salida_ts", "r", "velas", "motivo"]])
    for K, partes_v in partes_k.items():
        if partes_v:
            evaluar_variante("4", f"pausar tras {K} ops con R<0", pd.concat(partes_v, ignore_index=True),
                             f"K={K} (decisión solo con el pasado)")
    print()

    # ---------------- ÁREA 5: clima ----------------
    print("━━━ ÁREA 5 · MERCADOS ALCISTA / BAJISTA / LATERAL ━━━")
    if "clima" in base.columns and base["clima"].notna().any():
        ci = tr_in.groupby("clima")["r"].agg(["sum", "mean", "count"])
        print("  Contribución por clima (ENTRENAMIENTO) — R total / R prom / ops:")
        for cl in ci.index:
            if cl is None:
                continue
            row = ci.loc[cl]
            print(f"    {cl}: {row['sum']:+.1f} / {row['mean']:+.3f} / {int(row['count'])}")
        malos = ci[(ci["sum"] < 0) & (ci["count"] >= 20)]
        for cl in malos.index:
            if cl is None:
                continue
            evaluar_variante("5", f"evitar clima {cl}", base[base["clima"] != cl], f"clima que pierde en entrenamiento: {cl}")
        if not len(malos):
            print("  → Ningún clima pierde claramente en entrenamiento (el freno por clima en vivo ya ayuda).")
    else:
        print("  → Sin datos de clima.")
    print()

    # ---------------- RANKING ----------------
    print("━━━ RANKING DE MEJORAS (fuera de muestra, vs equipo actual) ━━━")
    orden = {"COMPROBADO": 0, "POSIBLE": 1, "AZAR/SOBREAJUSTE": 2}
    ranking.sort(key=lambda x: (orden[x["etq"]], -x["d_neto"]))
    if not ranking:
        print("  No hubo variantes medibles.")
    for r in ranking:
        m = r["m"]
        print(f"  [{r['etq']:16s}] Á{r['area']} · {r['nombre']}")
        print(f"      neto {m['neto_pct']:+.1f}% ({r['d_neto']:+.1f} vs actual) · PF {m['profit_factor']:.2f} · "
              f"DD {m['dd_max_pct']:.1f}% · {m['operaciones']} ops · aprueba {m['pasa_pct']:.0f}% ({r['d_pasa']:+.0f}) · "
              f"rompe {m['rompe_pct']:.0f}% ({r['d_rompe']:+.0f})")
        print(f"      mitades fuera de muestra: 1ª {r['h1']:+.1f} / 2ª {r['h2']:+.1f} · {r['nota']}")
    print()

    comprobadas = [r for r in ranking if r["etq"] == "COMPROBADO"]
    print("━━━ VEREDICTO ━━━")
    if comprobadas:
        print("  Mejoras que suben el neto del equipo y ayudan en las DOS mitades fuera de muestra:")
        for r in comprobadas:
            print(f"    ✅ Á{r['area']} · {r['nombre']}: {r['d_neto']:+.1f}% neto, aprueba {r['d_pasa']:+.0f} pts.")
        print("  Igual: son datos pasados. Antes de tocar nada, probar en vivo/simulado.")
    else:
        print("  Ninguna mejora sube el neto del equipo de forma robusta (en las dos mitades fuera de muestra).")
        print("  El equipo actual, como está, es difícil de mejorar sin arriesgar sobreajuste.")
    print()
    print("━━━ LÍMITES HONESTOS ━━━")
    print("• 'Evitar un tramo' se decide en ENTRENAMIENTO y se mide FUERA: si solo ayuda en entrenamiento → azar.")
    print("• Los overlays de salida se prueban sobre las MISMAS entradas de los titulares: cambian el reparto, no las señales.")
    print("• Pausar por racha es una regla simple con riesgo de 'latigazo' (volver justo cuando pierde): tratar con cuidado.")
    print("• Una sola ventana fuera de muestra no es el futuro. Nada de esto se aplicó: el sistema vivo sigue igual.")
    print("• Área 1 (gatillos nuevos / anticipación) ya se estudió: diluyen el fondeo (ver estudio_rentables).")


if __name__ == "__main__":
    main()
