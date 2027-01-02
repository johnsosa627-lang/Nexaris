"""DÍAS POSITIVOS/NEGATIVOS, COSTOS Y DEFENSA (SOLO LECTURA) — más rentabilidad y más días verdes, sin subir riesgo.

Puntos 1, 5 y 6 del proyecto. NO toca nada vivo: no cambia el motor, los 8 titulares, el riesgo 0,30%, los
stops, los TP ni la config. No opera, no despliega, no usa claves de trading. Todo se mide re-corriendo el
backtest de los 8 titulares ACTUALES sobre su historial, con costos reales (comisión + slippage + funding).

Tres bloques, todos con separación entrenamiento (dentro de muestra) / fuera de muestra:

  BLOQUE A (punto 1) — Características de los días positivos y negativos.
      Agrupa las operaciones del equipo por día y compara los días que ganan contra los que pierden:
      cuántas operaciones tienen, % ganadoras, R promedio, duración, clima y bloque horario dominante.
      Es DESCRIPTIVO (histórico): muestra el patrón de los días malos, no demuestra causa.

  BLOQUE B (punto 5) — Cuánto se comen de verdad la comisión, el slippage y el funding.
      Re-corre el equipo con el costo prendido por capas (bruto → +comisión → +slippage → neto real con
      funding) y mide cuánto neto se lleva cada componente, dentro y fuera de muestra. Medición real, no
      estimación: usa el mismo motor, apagando/prendiendo cada costo.

  BLOQUE C (punto 6) — ¿Se pueden recortar los días negativos sin perder rentabilidad?
      Reglas defensivas simples (evitar el peor bloque / el peor clima; freno diario con umbral). La regla
      se ELIGE con los datos de ENTRENAMIENTO y se MIDE FUERA DE MUESTRA (nunca se elige con el período de
      prueba y se presenta como validación). Reporta el canje: cuántos días negativos se recortan vs cuánto
      neto se gana o se pierde. SIMULACIÓN (what-if), no una recomendación.

El informe final ordena los hallazgos por impacto potencial, con su evidencia (dentro/fuera), riesgo y
dificultad de implementación. Separa SIEMPRE: histórico (dentro de muestra) / fuera de muestra / simulación.

Correr a mano (en el servidor, dentro del contenedor):
    python -m fabrica.estudio_dias_costos
"""
import json
import os
from collections import Counter

import pandas as pd

from fabrica.config import cargar_config
from fabrica.probar_mejoras import OOS_FRAC, _metricas, _serie_diaria, _trades_de_titular, _clima_serie
from fabrica.probar_diversificacion import aplicar_tope
from fabrica.clima import clima_en

BLOQUES = {0: "asia 0-8h", 1: "europa 8-16h", 2: "américa 16-24h"}
COLS = ["entrada_ts", "salida_ts", "r", "velas", "motivo"]
MIN_OPS_TRAMO = 20   # mínimo de operaciones para considerar un tramo "malo" (tamaño de muestra, no ganancia)


# ---------------------- helpers de días ----------------------
def _pct_dias(dias):
    if not dias:
        return 0.0, 0.0
    n = len(dias)
    return 100.0 * sum(1 for _, r in dias if r > 0) / n, 100.0 * sum(1 for _, r in dias if r < 0) / n


def _neto_pct(dias):
    return float(sum(r for _, r in dias)) * 100.0


def _n_neg(dias):
    return sum(1 for _, r in dias if r < 0)


def _enriquecer(trades, clima_serie):
    """Agrega a cada operación su bloque horario y el clima en que se abrió."""
    t = trades.copy()
    ent = pd.to_datetime(t["entrada_ts"], unit="ms", utc=True)
    t["dia"] = pd.to_datetime(t["salida_ts"], unit="ms", utc=True).dt.strftime("%Y-%m-%d")
    t["bloque"] = (ent.dt.hour.to_numpy() // 8)
    t["clima"] = clima_en(t["entrada_ts"].to_numpy(), clima_serie) if clima_serie is not None else None
    return t


def _caracterizar(trades, riesgo_frac):
    """Separa días positivos y negativos y describe cada grupo (promedios por día + modo de clima/bloque)."""
    if trades is None or len(trades) == 0:
        return None
    filas = []
    for dia, g in trades.groupby("dia"):
        neto = float(g["r"].sum()) * riesgo_frac
        clima = Counter([c for c in g["clima"] if c is not None]).most_common(1)
        bloque = Counter(int(b) for b in g["bloque"]).most_common(1)
        filas.append({"neto": neto, "ops": int(len(g)), "winrate": 100.0 * float((g["r"] > 0).mean()),
                      "r_prom": float(g["r"].mean()), "velas_prom": float(g["velas"].mean()) if "velas" in g else float("nan"),
                      "clima": clima[0][0] if clima else "?", "bloque": bloque[0][0] if bloque else -1})
    d = pd.DataFrame(filas)
    pos, neg = d[d["neto"] > 0], d[d["neto"] < 0]

    def resumen(x):
        if len(x) == 0:
            return None
        cl = Counter(x["clima"]).most_common(1)
        bl = Counter(int(b) for b in x["bloque"]).most_common(1)
        return {"dias": int(len(x)), "ops_dia": float(x["ops"].mean()), "winrate": float(x["winrate"].mean()),
                "r_prom": float(x["r_prom"].mean()), "velas": float(x["velas_prom"].mean()),
                "clima": cl[0][0] if cl else "?", "bloque": BLOQUES.get(bl[0][0], "?") if bl else "?"}
    return {"pos": resumen(pos), "neg": resumen(neg)}


# ---------------------- helper de costos ----------------------
def _trades_con_costos(cfg, bot, costos):
    """Re-corre el backtest de un bot con un objeto Costos a medida (para medir el impacto de cada costo)."""
    from fabrica.datos import (SIMBOLO_LIDER, alinear_funding, cargar_funding, cargar_miedo_codicia, cargar_velas,
                               externos_para)
    from fabrica.generador import Evaluador
    from fabrica.bots import usa_externos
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
    ev = Evaluador(velas, fund, costos, riesgo_pct=riesgo,
                   apalancamiento_max=float(cfg["riesgo"]["apalancamiento_max"]), externos=externos)
    ops = ev.correr(bot["estrategia"]).operaciones
    if ops.empty:
        return None
    return ops[ops["motivo"] != "fin de datos"].reset_index(drop=True)


def main(cfg=None, estado_path=None):
    cfg = cfg or cargar_config()
    f = cfg.get("fondeo") or {}
    meta = float(f.get("meta_pct", 10)); dia_pct = float(f.get("perdida_dia_pct", 4))
    total_pct = float(f.get("perdida_total_pct", 6)); taper_piso = float(f.get("taper_piso", 0.25))
    riesgo = float(f.get("riesgo_pct") or cfg["riesgo"]["riesgo_por_operacion_pct"])
    riesgo_frac = riesgo / 100.0
    max_abierto = float(cfg["riesgo"]["riesgo_total_max_pct"])

    if estado_path:
        ruta = estado_path
    else:
        vivo = os.getenv("FABRICA_VIVO") or (cfg.get("datos") or {}).get("vivo") or ""
        ruta = os.path.join(vivo, "estado_liga.json") if vivo else ""
    if not ruta or not os.path.exists(ruta):
        print("⚠️ No encontré el estado en vivo. Corré esto en el servidor.")
        return
    estado = json.load(open(ruta, encoding="utf-8"))
    titulares = [b for b in estado.get("bots", {}).values() if b.get("rol") == "titular"]
    if not titulares:
        print("❌ No hay titulares en el estado.")
        return

    print("🔬 DÍAS +/−, COSTOS Y DEFENSA — ganar más y más días verdes sin subir el riesgo. SOLO LECTURA.")
    print(f"{len(titulares)} titulares · riesgo {riesgo}% · split entrenamiento {1 - OOS_FRAC:.0%} / fuera de muestra {OOS_FRAC:.0%}")
    print("Costos reales (comisión+slippage+funding). Nada se aplicó: el sistema vivo sigue igual.\n")

    clima_serie = _clima_serie(cfg)

    # --- Base: operaciones del equipo (una vez), con clima/bloque, aceptadas por el tope de 3%. ---
    partes = []
    for b in titulares:
        t = _trades_de_titular(cfg, b)
        if t is None or len(t) == 0:
            continue
        partes.append(_enriquecer(t[[c for c in COLS if c in t.columns]], clima_serie))
    if not partes:
        print("❌ No pude reconstruir operaciones de los titulares.")
        return
    base = pd.concat(partes, ignore_index=True)
    acept, _ = aplicar_tope(base, riesgo_frac, max_abierto)
    if acept is None or len(acept) == 0:
        print("❌ El equipo no dejó operaciones medibles.")
        return
    # el tope reordena columnas: re-enriquezco por las dudas y fijo el corte
    acept = _enriquecer(acept, clima_serie)
    corte = acept["salida_ts"].quantile(1 - OOS_FRAC)
    dentro = acept[acept["salida_ts"] <= corte]
    fuera = acept[acept["salida_ts"] > corte]

    hallazgos = []  # (impacto, titulo, evidencia, riesgo, dificultad)

    # ================= BLOQUE A — características de los días (punto 1) =================
    print("━━━ BLOQUE A · CARACTERÍSTICAS DE LOS DÍAS (histórico, descriptivo) ━━━")
    for etiqueta, tr in (("DENTRO de muestra (histórico)", dentro), ("FUERA de muestra", fuera)):
        car = _caracterizar(tr, riesgo_frac)
        print(f"  [{etiqueta}]")
        if not car or not car["pos"] or not car["neg"]:
            print("    (sin suficientes días para separar)")
            continue
        p, n = car["pos"], car["neg"]
        print(f"    Días VERDES ({p['dias']}): {p['ops_dia']:.1f} ops/día · {p['winrate']:.0f}% ganadoras · "
              f"R prom {p['r_prom']:+.2f} · dur {p['velas']:.0f} velas · clima {p['clima']} · {p['bloque']}")
        print(f"    Días ROJOS  ({n['dias']}): {n['ops_dia']:.1f} ops/día · {n['winrate']:.0f}% ganadoras · "
              f"R prom {n['r_prom']:+.2f} · dur {n['velas']:.0f} velas · clima {n['clima']} · {n['bloque']}")
    print("  (Descriptivo: muestra el PATRÓN de los días malos, no demuestra causa.)\n")

    # ================= BLOQUE B — impacto real de los costos (punto 5) =================
    print("━━━ BLOQUE B · IMPACTO REAL DE COMISIÓN / SLIPPAGE / FUNDING ━━━")
    from fabrica.motor import Costos
    real = Costos.desde_config(cfg)
    capas = [
        ("bruto (sin costos)", Costos(0.0, 0.0, False, 0.0)),
        ("+ comisión", Costos(real.comision_pct, 0.0, False, 0.0)),
        ("+ slippage", Costos(real.comision_pct, real.slippage_pct, False, real.slippage_stop_pct)),
        ("+ funding = NETO real", real),
    ]
    netos_costos = {}
    for nombre, cost in capas:
        parts = []
        for b in titulares:
            t = _trades_con_costos(cfg, b, cost)
            if t is not None and len(t):
                parts.append(t[[c for c in COLS if c in t.columns]])
        if not parts:
            continue
        ac, _ = aplicar_tope(pd.concat(parts, ignore_index=True), riesgo_frac, max_abierto)
        if ac is None or len(ac) == 0:
            continue
        d = ac[ac["salida_ts"] <= corte]; fu = ac[ac["salida_ts"] > corte]
        netos_costos[nombre] = (_neto_pct(_serie_diaria(d, riesgo_frac)), _neto_pct(_serie_diaria(fu, riesgo_frac)))
        print(f"  {nombre:24s}: neto DENTRO {netos_costos[nombre][0]:+.1f}% · FUERA {netos_costos[nombre][1]:+.1f}%")
    # cuánto se comió cada capa (fuera de muestra)
    ordenc = [c[0] for c in capas if c[0] in netos_costos]
    if len(ordenc) >= 2:
        print("  Lo que se lleva cada costo (fuera de muestra, en puntos de neto):")
        for i in range(1, len(ordenc)):
            delta = netos_costos[ordenc[i]][1] - netos_costos[ordenc[i - 1]][1]
            print(f"    {ordenc[i]}: {delta:+.1f} pts")
        if "bruto (sin costos)" in netos_costos and "+ funding = NETO real" in netos_costos:
            bruto = netos_costos["bruto (sin costos)"][1]; neto = netos_costos["+ funding = NETO real"][1]
            comido = bruto - neto
            hallazgos.append((abs(comido),
                              f"Los costos se llevan {comido:+.1f} pts de neto (de {bruto:+.1f}% bruto a {neto:+.1f}% neto, fuera de muestra)",
                              "Medición real con el motor (no estimación), dentro y fuera de muestra",
                              "Ninguno: es diagnóstico, no cambia nada",
                              "No aplica (informativo). Bajar costos = mejor ejecución/menos operaciones, no un parámetro)"))
    print()

    # ================= BLOQUE C — recortar días negativos (punto 6) =================
    print("━━━ BLOQUE C · ¿RECORTAR DÍAS NEGATIVOS SIN PERDER NETO? (simulación) ━━━")
    base_dias_fuera = _serie_diaria(fuera, riesgo_frac)
    base_neg = _n_neg(base_dias_fuera); base_neto = _neto_pct(base_dias_fuera)
    base_m = _metricas(fuera, base_dias_fuera, meta, dia_pct, total_pct, taper_piso)
    print(f"  Equipo actual (FUERA de muestra): {base_neg} días negativos · neto {base_neto:+.1f}% · "
          f"rompe {base_m['rompe_pct']:.0f}%")

    def simular(nombre, filtro_mask_dentro_col, valor, nota):
        """Elige el peor valor en ENTRENAMIENTO y evita ese tramo FUERA de muestra. Devuelve el canje."""
        sim = fuera[fuera[filtro_mask_dentro_col] != valor]
        dias = _serie_diaria(sim, riesgo_frac)
        neg = _n_neg(dias); neto = _neto_pct(dias)
        m = _metricas(sim, dias, meta, dia_pct, total_pct, taper_piso)
        d_neg = neg - base_neg; d_neto = neto - base_neto
        print(f"  • {nombre}: {neg} días− ({d_neg:+d}) · neto {neto:+.1f}% ({d_neto:+.1f}) · rompe {m['rompe_pct']:.0f}%")
        # impacto = días negativos recortados, penalizado si pierde neto; riesgo = cuánto neto cuesta
        if d_neg < 0:
            hallazgos.append((abs(d_neg) + max(0.0, d_neto),
                              f"{nombre}: recorta {-d_neg} días negativos, cambio de neto {d_neto:+.1f}% (fuera de muestra)",
                              f"Regla elegida en ENTRENAMIENTO, medida FUERA de muestra. {nota}",
                              "Pierde neto" if d_neto < 0 else "No pierde neto",
                              "Media: es un filtro horario/clima, no cambia riesgo ni stops"))

    # peor bloque y peor clima decididos SOLO con entrenamiento
    por_blq = dentro.groupby("bloque")["r"].agg(["sum", "count"])
    cand_blq = por_blq[(por_blq["sum"] < 0) & (por_blq["count"] >= MIN_OPS_TRAMO)]
    if len(cand_blq):
        peor = int(cand_blq["sum"].idxmin())
        simular(f"evitar {BLOQUES.get(peor, peor)}", "bloque", peor, "peor bloque en entrenamiento")
    if "clima" in dentro.columns and dentro["clima"].notna().any():
        por_cl = dentro.groupby("clima")["r"].agg(["sum", "count"])
        cand_cl = por_cl[(por_cl["sum"] < 0) & (por_cl["count"] >= MIN_OPS_TRAMO)]
        for cl in cand_cl.index:
            if cl is not None:
                simular(f"evitar clima {cl}", "clima", cl, "peor clima en entrenamiento")
    # freno diario con umbral -0.5R (no evita tramos; cambia cuándo frena el día)
    dias_umbral = _serie_diaria(fuera, riesgo_frac, freno_umbral_R=0.5)
    neg_u = _n_neg(dias_umbral); neto_u = _neto_pct(dias_umbral)
    print(f"  • freno diario umbral −0.5R: {neg_u} días− ({neg_u - base_neg:+d}) · neto {neto_u:+.1f}% ({neto_u - base_neto:+.1f})")
    if not any(h for h in hallazgos if "recorta" in h[1]):
        print("  → Ninguna regla defensiva recorta días negativos sin costo claro. El equipo actual ya está parejo.")
    print("  (Simulación what-if: la regla se eligió en entrenamiento y se midió fuera de muestra. Nada se aplicó.)\n")

    # ================= RESUMEN ORDENADO POR IMPACTO =================
    print("━━━ RESUMEN ORDENADO POR IMPACTO POTENCIAL ━━━")
    if not hallazgos:
        print("  Sin hallazgos accionables con evidencia fuera de muestra. El equipo actual es difícil de mejorar aquí.")
    for _, titulo, evidencia, riesgo_h, dificultad in sorted(hallazgos, key=lambda x: -x[0]):
        print(f"  • {titulo}")
        print(f"      evidencia: {evidencia}")
        print(f"      riesgo: {riesgo_h} · dificultad: {dificultad}")
    print()
    print("━━━ LÍMITES HONESTOS ━━━")
    print("• Bloque A es DESCRIPTIVO (histórico): patrón, no causa. Bloque C es SIMULACIÓN what-if.")
    print("• Las reglas defensivas se eligieron SOLO con entrenamiento y se midieron FUERA de muestra: no se usó el")
    print("  período de prueba para elegir y después presentarlo como validación.")
    print("• Una sola ventana fuera de muestra no es el futuro. Recortar días rojos puede recortar también verdes.")
    print("• Nada de esto se aplicó: los 8 titulares, el riesgo 0,30% y los parámetros siguen igual.")


if __name__ == "__main__":
    main()
