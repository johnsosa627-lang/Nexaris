"""SUPLENTES vs TITULARES (SOLO LECTURA) — ¿algún suplente mejora de VERDAD a un titular?

Punto 5 del proyecto "más días positivos — mayor rentabilidad sin aumentar el riesgo". NO toca nada vivo:
no cambia el motor, los titulares, el riesgo 0,30%, los stops, los TP ni la config. No opera, no despliega,
no usa claves de trading. Todo se mide re-corriendo el backtest de cada bot sobre su historial, con costos
reales (comisión + slippage + funding).

QUÉ HACE (la "prueba de reemplazo"):
  Para cada titular, prueba cambiarlo por cada suplente elegible y mide el EQUIPO completo resultante, sobre
  EXACTAMENTE los mismos períodos, datos y costos que el equipo actual. Un reemplazo es válido solo si el
  equipo sigue respetando las reglas de la liga (tope por moneda y tope de correlación). Se compara siempre
  contra los 8 titulares actuales.

CÓMO EVITA FALSOS POSITIVOS (lo más importante, y lo que se reforzó tras la auditoría):
  - Validación tipo walk-forward: en vez de un solo corte 70/30, el período fuera de muestra se parte en
    K tramos TEMPORALES consecutivos (de igual cantidad de días). Para cada tramo se mide la diferencia de
    neto del equipo candidato contra el equipo actual. Así se ve si la mejora es CONSISTENTE en el tiempo,
    no si tuvo suerte en una ventana.
  - Prueba de significancia por reemplazo: con las diferencias de los K tramos se hace un test t de una cola
    (H0: la mejora media ≤ 0). Da un valor p real, sin suponer un umbral de ganancia.
  - Corrección por comparaciones múltiples: como se prueban cientos de reemplazos y se elige "el mejor", eso
    infla la suerte. Se controla la tasa de falsos descubrimientos (FDR) con Benjamini-Hochberg sobre TODOS
    los reemplazos probados, a un nivel q estándar. Solo sobrevive lo que es significativo DESPUÉS de corregir.
  Etiquetas: COMPROBADO (sobrevive FDR y no empeora el riesgo de romper) / POSIBLE (significativo en crudo
  pero NO sobrevive la corrección) / AZAR-DESCARTE.

  No se usa ningún umbral arbitrario de rentabilidad: los criterios son estadísticos (valor p, nivel q de FDR)
  y de tamaño de muestra (mínimo de operaciones y de días por tramo, para que la medición tenga sentido).

La decisión es por BENEFICIO NETO del equipo, no por cantidad de días positivos (más días verdes no es más
rentabilidad: un día rojo grande se come muchos verdes chicos). Los días positivos/negativos se informan,
pero NO deciden.

Para no pasarse de tiempo, el examen de fondeo (caro, O(días²)) se corre para el equipo actual y para todos
los reemplazos significativos en crudo (son pocos); NO se descartan candidatos por un tope fijo.

Correr a mano (en el servidor, dentro del contenedor):
    python -m fabrica.estudio_suplentes
"""
import json
import math
import os
from collections import Counter

import numpy as np
import pandas as pd

from fabrica.config import cargar_config
from fabrica.probar_mejoras import OOS_FRAC, _metricas, _serie_diaria, _trades_de_titular
from fabrica.probar_diversificacion import aplicar_tope
from fabrica import cuenta as C

MIN_OPS_OOS = 40      # mínimo de operaciones fuera de muestra para medir un reemplazo (tamaño de muestra, no ganancia)
MIN_DIAS_FOLD = 10    # mínimo de días por tramo walk-forward para que el neto del tramo tenga sentido
K_MAX = 8             # tope de tramos walk-forward
K_MIN = 4             # mínimo de tramos para hacer el test t con algo de poder
Q_FDR = 0.05          # nivel de la tasa de falsos descubrimientos (Benjamini-Hochberg), estándar
COLS = ["entrada_ts", "salida_ts", "r", "velas", "motivo"]
FIN = "9999-12-31"    # borde superior del último tramo


# ---------------------- métricas de reporte ----------------------
def _diarios_R(trades) -> dict:
    """Resultado diario (en R) de un bot, para medir correlación con los demás. Escala-invariante."""
    if trades is None or len(trades) == 0:
        return {}
    dia = pd.to_datetime(trades["salida_ts"], unit="ms", utc=True).dt.strftime("%Y-%m-%d")
    return {d: float(v) for d, v in trades["r"].groupby(dia.values).sum().items()}


def _pct_dias(dias):
    """% de días positivos y negativos de una serie diaria [(fecha, retorno), ...]."""
    if not dias:
        return 0.0, 0.0
    n = len(dias)
    pos = sum(1 for _, r in dias if r > 0)
    neg = sum(1 for _, r in dias if r < 0)
    return 100.0 * pos / n, 100.0 * neg / n


def _neto_pct(dias):
    return float(sum(r for _, r in dias)) * 100.0


def _dd_pct(dias):
    """Caída máxima (drawdown) en % sobre la curva de capital diaria."""
    eq = pico = peor = 0.0
    for _, r in dias:
        eq += r
        pico = max(pico, eq)
        peor = max(peor, pico - eq)
    return peor * 100.0


def _pf(trades):
    if trades is None or len(trades) == 0:
        return 0.0
    r = trades["r"].to_numpy()
    pos = r[r > 0].sum()
    neg = -r[r < 0].sum()
    return float(pos / neg) if neg > 0 else (float("inf") if pos > 0 else 0.0)


# ---------------------- estadística (sin scipy) ----------------------
def _betacf(a, b, x):
    MAXIT, EPS, FPMIN = 300, 3e-12, 1e-300
    qab, qap, qam = a + b, a + 1.0, a - 1.0
    c = 1.0
    d = 1.0 - qab * x / qap
    if abs(d) < FPMIN:
        d = FPMIN
    d = 1.0 / d
    h = d
    for m in range(1, MAXIT + 1):
        m2 = 2 * m
        aa = m * (b - m) * x / ((qam + m2) * (a + m2))
        d = 1.0 + aa * d
        if abs(d) < FPMIN:
            d = FPMIN
        c = 1.0 + aa / c
        if abs(c) < FPMIN:
            c = FPMIN
        d = 1.0 / d
        h *= d * c
        aa = -(a + m) * (qab + m) * x / ((a + m2) * (qap + m2))
        d = 1.0 + aa * d
        if abs(d) < FPMIN:
            d = FPMIN
        c = 1.0 + aa / c
        if abs(c) < FPMIN:
            c = FPMIN
        d = 1.0 / d
        de = d * c
        h *= de
        if abs(de - 1.0) < EPS:
            break
    return h


def _betainc(a, b, x):
    """Beta incompleta regularizada I_x(a,b)."""
    if x <= 0.0:
        return 0.0
    if x >= 1.0:
        return 1.0
    lbeta = math.lgamma(a + b) - math.lgamma(a) - math.lgamma(b)
    front = math.exp(lbeta + a * math.log(x) + b * math.log(1.0 - x))
    if x < (a + 1.0) / (a + b + 2.0):
        return front * _betacf(a, b, x) / a
    return 1.0 - front * _betacf(b, a, 1.0 - x) / b


def _t_sf(t, df):
    """Cola superior de la t de Student: P(T > t). Para el test de una cola."""
    if df <= 0:
        return float("nan")
    x = df / (df + t * t)
    ib = 0.5 * _betainc(df / 2.0, 0.5, x)
    return ib if t > 0 else 1.0 - ib


def _pvalor_una_cola(deltas):
    """Test t de una cola de que la media de las diferencias por tramo es > 0. Devuelve (p, media)."""
    a = np.asarray(deltas, dtype=float)
    k = len(a)
    if k < 2:
        return 1.0, (float(a[0]) if k else 0.0)
    media = float(a.mean())
    sd = float(a.std(ddof=1))
    if sd == 0.0:
        return (0.0 if media > 0 else 1.0), media
    t = media / (sd / math.sqrt(k))
    return _t_sf(t, k - 1), media


def _bh_fdr(pares, q):
    """Benjamini-Hochberg: devuelve el conjunto de claves cuyos p sobreviven el control de FDR al nivel q."""
    m = len(pares)
    if m == 0:
        return set()
    orden = sorted(pares, key=lambda kp: kp[1])
    kmax = 0
    for i, (_, p) in enumerate(orden, start=1):
        if p <= q * i / m:
            kmax = i
    return {orden[i][0] for i in range(kmax)}


# ---------------------- validez / tramos ----------------------
def _valido(ids, id2sim, diarios, max_moneda, max_corr):
    """El equipo candidato respeta las reglas de la liga: tope por moneda y tope de correlación."""
    if any(v > max_moneda for v in Counter(id2sim[i] for i in ids).values()):
        return False
    for a in range(len(ids)):
        for b in range(a + 1, len(ids)):
            da, db = diarios.get(ids[a]), diarios.get(ids[b])
            if da and db and abs(C.correlacion(da, db)) >= max_corr:
                return False
    return True


def _bordes_tramos(base_dias, k):
    """K bordes superiores (fechas) que parten los días del equipo actual en K grupos contiguos de igual tamaño."""
    fechas = [f for f, _ in base_dias]
    bordes = []
    for i in range(1, k + 1):
        idx = min(len(fechas) - 1, i * len(fechas) // k - 1)
        bordes.append(fechas[idx])
    bordes[-1] = FIN
    return bordes


def _netos_por_tramo(dias, bordes):
    """Neto (%) de cada tramo, asignando cada día al primer borde que lo contiene."""
    netos = [0.0] * len(bordes)
    for f, r in dias:
        for i, e in enumerate(bordes):
            if f <= e:
                netos[i] += r
                break
    return [x * 100.0 for x in netos]


def main():
    cfg = cargar_config()
    f = cfg.get("fondeo") or {}
    meta = float(f.get("meta_pct", 10)); dia_pct = float(f.get("perdida_dia_pct", 4))
    total_pct = float(f.get("perdida_total_pct", 6)); taper_piso = float(f.get("taper_piso", 0.25))
    riesgo = float(f.get("riesgo_pct") or cfg["riesgo"]["riesgo_por_operacion_pct"])
    riesgo_frac = riesgo / 100.0
    max_abierto = float(cfg["riesgo"]["riesgo_total_max_pct"])
    L = cfg.get("liga") or {}
    max_corr = float(L.get("max_correlacion", 0.5)); max_moneda = int(L.get("max_titulares_por_moneda", 2))

    vivo = os.getenv("FABRICA_VIVO") or (cfg.get("datos") or {}).get("vivo") or ""
    ruta = os.path.join(vivo, "estado_liga.json") if vivo else ""
    if not ruta or not os.path.exists(ruta):
        print("⚠️ No encontré el estado en vivo. Corré esto en el servidor.")
        return
    estado = json.load(open(ruta, encoding="utf-8"))
    bots = estado.get("bots", {})
    titulares = [b for b in bots.values() if b.get("rol") == "titular"]
    suplentes = [b for b in bots.values() if b.get("rol") == "suplente"]
    if not titulares:
        print("❌ No hay titulares en el estado.")
        return
    if not suplentes:
        print("No hay suplentes en el estado: no hay reemplazos para estudiar.")
        return

    print("🔬 SUPLENTES vs TITULARES — ¿algún suplente mejora de verdad a un titular? SOLO LECTURA.")
    print(f"{len(titulares)} titulares · {len(suplentes)} suplentes · riesgo {riesgo}% · fuera de muestra {OOS_FRAC:.0%}")
    print("Walk-forward por tramos + test t + corrección por comparaciones múltiples (FDR). Decide el NETO.\n")

    # --- Reconstrucción del backtest de cada bot UNA sola vez (lo caro), con costos reales. Con guards. ---
    cache, diarios, id2sim, id2nom = {}, {}, {}, {}
    descartados = {"sin_estrategia": 0, "sin_datos": 0, "error": 0}

    def preparar(b):
        bid = b.get("id")
        if bid is None or bid in cache:
            return cache.get(bid) is not None
        if not isinstance(b.get("estrategia"), dict) or not b.get("estrategia"):
            cache[bid] = None; descartados["sin_estrategia"] += 1; return False
        if not b.get("simbolo") or not b.get("tf"):
            cache[bid] = None; descartados["sin_datos"] += 1; return False
        try:
            t = _trades_de_titular(cfg, b)
        except Exception:  # noqa: BLE001  (un bot malo no debe tumbar el estudio)
            cache[bid] = None; descartados["error"] += 1; return False
        if t is None or len(t) == 0:
            cache[bid] = None; descartados["sin_datos"] += 1; return False
        t = t[[c for c in COLS if c in t.columns]].copy()
        cache[bid] = t
        diarios[bid] = _diarios_R(t)
        id2sim[bid] = b.get("simbolo")
        id2nom[bid] = f"{b.get('id')} ({b.get('simbolo')} {b.get('tf')})"
        return True

    tit_ok = [b for b in titulares if preparar(b)]
    sup_ok = [b for b in suplentes if preparar(b)]
    if len(tit_ok) < 2:
        print("❌ No pude reconstruir suficientes titulares con datos.")
        _cierre(0, 0, 0, descartados, None)
        return
    if not sup_ok:
        print("❌ No pude reconstruir ningún suplente con datos.")
        _cierre(0, 0, 0, descartados, None)
        return

    base_ids = [b["id"] for b in tit_ok]

    # Corte fuera de muestra y tramos: se FIJAN con el equipo actual y se reusan para todos (mismos períodos).
    base_crudas = pd.concat([cache[i] for i in base_ids], ignore_index=True)
    base_acept, _ = aplicar_tope(base_crudas, riesgo_frac, max_abierto)
    if base_acept is None or len(base_acept) == 0:
        print("❌ El equipo actual no dejó operaciones medibles.")
        return
    corte = base_acept["salida_ts"].quantile(1 - OOS_FRAC)

    def cheap(ids):
        """Métricas baratas (sin examen de fondeo) de un equipo, fuera de muestra, con el corte fijo."""
        parts = [cache[i] for i in ids if cache.get(i) is not None]
        if not parts:
            return None
        acept, _ = aplicar_tope(pd.concat(parts, ignore_index=True), riesgo_frac, max_abierto)
        if acept is None or len(acept) == 0:
            return None
        oos = acept[acept["salida_ts"] > corte]
        if len(oos) == 0:
            return None
        dias = _serie_diaria(oos, riesgo_frac)
        pos, neg = _pct_dias(dias)
        return {"acept": acept, "oos": oos, "ops": int(len(oos)), "neto": _neto_pct(dias), "pf": _pf(oos),
                "dd": _dd_pct(dias), "pos": pos, "neg": neg, "dias": dias}

    def fondeo(acept):
        oos = acept[acept["salida_ts"] > corte]
        return _metricas(oos, _serie_diaria(oos, riesgo_frac), meta, dia_pct, total_pct, taper_piso)

    base_c = cheap(base_ids)
    base_m = fondeo(base_acept)
    if base_c is None or base_m is None:
        print("❌ No pude medir el equipo actual fuera de muestra.")
        return

    # Cuántos tramos walk-forward soporta la cantidad de días fuera de muestra (criterio de tamaño de muestra).
    n_dias = len(base_c["dias"])
    k = min(K_MAX, n_dias // MIN_DIAS_FOLD)
    walk = k >= K_MIN
    bordes = _bordes_tramos(base_c["dias"], k) if walk else None
    base_tramos = _netos_por_tramo(base_c["dias"], bordes) if walk else None

    print("━━━ EQUIPO ACTUAL (fuera de muestra = referencia) ━━━")
    print(f"  neto {base_c['neto']:+.1f}% · PF {base_c['pf']:.2f} · DD {base_c['dd']:.1f}% · {base_c['ops']} ops · "
          f"días + {base_c['pos']:.0f}% / − {base_c['neg']:.0f}% · aprueba {base_m['pasa_pct']:.0f}% · rompe {base_m['rompe_pct']:.0f}%")
    if walk:
        print(f"  Validación: walk-forward en {k} tramos fuera de muestra (~{n_dias // k} días cada uno) + FDR q={Q_FDR}.\n")
    else:
        print(f"  ⚠️ Pocos días fuera de muestra ({n_dias}) para walk-forward ({K_MIN} tramos mínimo): "
              "no se marcará nada COMPROBADO, solo POSIBLE como mucho.\n")

    # --- Prueba de reemplazo: cada titular × cada suplente (barato primero). ---
    cands = []
    probados = saltados_validez = saltados_ops = 0
    for ti in tit_ok:
        for sj in sup_ok:
            if sj["id"] == ti["id"]:
                continue
            ids = [bid for bid in base_ids if bid != ti["id"]] + [sj["id"]]
            probados += 1
            if not _valido(ids, id2sim, diarios, max_moneda, max_corr):
                saltados_validez += 1
                continue
            c = cheap(ids)
            if c is None:
                continue
            if c["ops"] < MIN_OPS_OOS:
                saltados_ops += 1
                continue
            d_neto = c["neto"] - base_c["neto"]
            if walk:
                deltas = [ct - bt for ct, bt in zip(_netos_por_tramo(c["dias"], bordes), base_tramos)]
                p, media = _pvalor_una_cola(deltas)
                tramos_pos = sum(1 for d in deltas if d > 0)
            else:
                deltas, p, media, tramos_pos = [], 1.0, d_neto, 0
            cands.append({"ti": ti["id"], "sj": sj["id"], "c": c, "d_neto": d_neto, "p": p, "media": media,
                          "tramos_pos": tramos_pos, "m": None, "etq": None})

    if not cands:
        print("No hubo ningún reemplazo válido y medible (los suplentes rompen el tope por moneda/correlación, o")
        print("tienen pocas operaciones fuera de muestra). El equipo actual de 8 sigue siendo lo mejor.")
        _cierre(probados, saltados_validez, saltados_ops, descartados, k if walk else None)
        return

    # Control por comparaciones múltiples (FDR) sobre TODOS los reemplazos medidos.
    sobreviven = _bh_fdr([((x["ti"], x["sj"]), x["p"]) for x in cands], Q_FDR) if walk else set()

    # Examen de fondeo (caro) para los significativos en crudo (son pocos): sin tope arbitrario.
    for x in cands:
        if walk and x["media"] > 0 and x["p"] < 0.05:
            x["m"] = fondeo(x["c"]["acept"])

    for x in cands:
        clave = (x["ti"], x["sj"])
        robusto_fdr = walk and clave in sobreviven and x["media"] > 0
        no_empeora = x["m"] is not None and (x["m"]["rompe_pct"] - base_m["rompe_pct"]) <= 0
        if robusto_fdr and no_empeora:
            x["etq"] = "COMPROBADO"
        elif x["d_neto"] > 0 and (not walk or x["p"] < 0.05):
            x["etq"] = "POSIBLE"
        else:
            x["etq"] = "AZAR-DESCARTE"

    orden = {"COMPROBADO": 0, "POSIBLE": 1, "AZAR-DESCARTE": 2}
    cands.sort(key=lambda x: (orden[x["etq"]], x["p"], -x["d_neto"]))

    print(f"━━━ REEMPLAZOS PROBADOS (fuera de muestra · {probados} combinaciones · FDR sobre {len(cands)} medidos) ━━━")
    mostrados = [x for x in cands if x["etq"] != "AZAR-DESCARTE"][:12]
    if not mostrados:
        print("  Ningún reemplazo sube el neto del equipo de forma significativa. Los 8 titulares siguen siendo lo mejor.")
    for x in mostrados:
        c = x["c"]
        ap = (f" · aprueba {x['m']['pasa_pct']:.0f}% ({x['m']['pasa_pct'] - base_m['pasa_pct']:+.0f}) · "
              f"rompe {x['m']['rompe_pct']:.0f}% ({x['m']['rompe_pct'] - base_m['rompe_pct']:+.0f})") if x["m"] else ""
        wf = f" · tramos+ {x['tramos_pos']}/{k} · p={x['p']:.3f}" if walk else ""
        print(f"  [{x['etq']:13s}] {id2nom[x['sj']]} reemplaza a {id2nom[x['ti']]}")
        print(f"      neto {c['neto']:+.1f}% ({x['d_neto']:+.1f} vs actual) · PF {c['pf']:.2f} · DD {c['dd']:.1f}% · "
              f"{c['ops']} ops · días + {c['pos']:.0f}% / − {c['neg']:.0f}%{wf}{ap}")
    print()

    print("━━━ VEREDICTO ━━━")
    comprobadas = [x for x in cands if x["etq"] == "COMPROBADO"]
    posibles = [x for x in cands if x["etq"] == "POSIBLE"]
    if comprobadas:
        print("  Reemplazos con mejora de neto CONSISTENTE en el tiempo (walk-forward) que sobreviven la corrección")
        print(f"  por comparaciones múltiples (FDR q={Q_FDR}) y no empeoran el riesgo de romper. Candidatos reales:")
        suplentes_vistos = set()
        for x in comprobadas:
            nota = "" if x["sj"] not in suplentes_vistos else "  (mismo suplente que arriba)"
            suplentes_vistos.add(x["sj"])
            print(f"    ✅ {id2nom[x['sj']]} por {id2nom[x['ti']]}: {x['d_neto']:+.1f}% neto, p={x['p']:.3f}, "
                  f"tramos+ {x['tramos_pos']}/{k}. COMPROBADO+SUMA{nota}")
        print("  Igual: son datos pasados. La prueba de verdad es en simulado/vivo. Nada se aplicó.")
    elif posibles:
        print(f"  Hay {len(posibles)} reemplazo(s) positivo(s) y significativo(s) en crudo, pero NINGUNO sobrevive la")
        print(f"  corrección por comparaciones múltiples (FDR q={Q_FDR}): con cientos de pruebas, es esperable por azar.")
        print("  No se recomienda cambiar titulares.")
    else:
        print("  Ningún suplente mejora a un titular de forma robusta. El equipo actual de 8 sigue siendo lo mejor.")
    print()
    _cierre(probados, saltados_validez, saltados_ops, descartados, k if walk else None)


def _cierre(probados, saltados_validez, saltados_ops, descartados, k):
    print("━━━ LÍMITES HONESTOS ━━━")
    print(f"• Se probaron {probados} reemplazos; {saltados_validez} rompían el tope por moneda/correlación y "
          f"{saltados_ops} tenían pocas operaciones fuera de muestra (mínimo {MIN_OPS_OOS}).")
    d = descartados or {}
    if any(d.values()):
        print(f"• Bots salteados al reconstruir: {d.get('sin_estrategia', 0)} sin estrategia, "
              f"{d.get('sin_datos', 0)} sin datos suficientes, {d.get('error', 0)} con error (no tumban el estudio).")
    if k:
        print(f"• Validación walk-forward en {k} tramos + test t de una cola + FDR (Benjamini-Hochberg) q={Q_FDR}: "
              "ningún umbral de ganancia inventado; los criterios son estadísticos y de tamaño de muestra.")
    else:
        print("• No alcanzaron los días fuera de muestra para walk-forward: resultados solo orientativos (no COMPROBADO).")
    print("• 'Días positivos' se informa pero NO decide: la decisión es por beneficio neto del equipo.")
    print("• Pocos tramos → poco poder estadístico: que algo quede 'POSIBLE' no prueba que sirva. Nada se aplicó.")


if __name__ == "__main__":
    main()
