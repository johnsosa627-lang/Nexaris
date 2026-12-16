"""SUPLENTES vs TITULARES (SOLO LECTURA) — ¿algún suplente mejora de VERDAD a un titular?

Punto 5 del proyecto "más días positivos — mayor rentabilidad sin aumentar el riesgo". NO toca nada vivo:
no cambia el motor, los titulares, el riesgo 0,30%, los stops, los TP ni la config. No opera, no despliega,
no usa claves de trading. Todo se mide re-corriendo el backtest de cada bot sobre su historial, con costos
reales (comisión + slippage + funding).

QUÉ HACE (la "prueba de reemplazo"):
  Para cada titular, prueba cambiarlo por cada suplente elegible y mide el EQUIPO completo resultante, sobre
  EXACTAMENTE la misma ventana fuera de muestra, los mismos datos y los mismos costos que el equipo actual.
  Un reemplazo es válido solo si el equipo sigue respetando las reglas de la liga (tope por moneda y tope de
  correlación). Se compara siempre contra los 8 titulares actuales.

CÓMO DECIDE (sin autoengaños):
  - La decisión se toma por BENEFICIO NETO del equipo, no por cantidad de días positivos. Se informan los días
    positivos/negativos, pero NO deciden: más días verdes no es más rentabilidad (un día rojo grande se come
    muchos verdes chicos).
  - Robustez: un reemplazo solo es COMPROBADO si sube el neto y ADEMÁS ayuda en las DOS mitades del período
    fuera de muestra, no empeora el % que rompe el fondeo, y tiene suficientes operaciones fuera de muestra.
  - Como se prueban muchos reemplazos y se elige "el mejor", eso infla la suerte: se informa cuántos se
    probaron y se exige robustez en las dos mitades para no caer en azar/sobreajuste.
  Etiquetas: COMPROBADO / POSIBLE / AZAR-DESCARTE.

Para no pasarse de tiempo: el examen de fondeo (caro) se corre solo sobre el equipo actual y los finalistas;
el resto se descarta antes con métricas baratas (neto, PF, caída, días verdes).

Correr a mano (en el servidor, dentro del contenedor):
    python -m fabrica.estudio_suplentes
"""
import json
import os
from collections import Counter

import numpy as np
import pandas as pd

from fabrica.config import cargar_config
from fabrica.probar_mejoras import OOS_FRAC, _metricas, _serie_diaria, _trades_de_titular
from fabrica.probar_diversificacion import aplicar_tope
from fabrica import cuenta as C

MIN_OPS_OOS = 40     # operaciones fuera de muestra para tomar en serio un reemplazo
TOP_FONDEO = 6       # a cuántos finalistas se les corre el examen de fondeo (caro)
COLS = ["entrada_ts", "salida_ts", "r", "velas", "motivo"]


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
    print("Mismos períodos, datos y costos para ambos. La decisión es por NETO, no por días verdes.\n")

    # --- Reconstrucción del backtest de cada bot UNA sola vez (lo caro), con costos reales. ---
    cache, diarios, id2sim, id2nom = {}, {}, {}, {}

    def preparar(b):
        bid = b.get("id")
        if bid in cache:
            return cache[bid] is not None
        t = _trades_de_titular(cfg, b)
        if t is None or len(t) == 0:
            cache[bid] = None
            return False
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
        return
    if not sup_ok:
        print("❌ No pude reconstruir ningún suplente con datos.")
        return

    base_ids = [b["id"] for b in tit_ok]

    # Corte fuera de muestra y mitades: se FIJAN con el equipo actual y se reusan para todos (mismos períodos).
    base_crudas = pd.concat([cache[i] for i in base_ids], ignore_index=True)
    base_acept, _ = aplicar_tope(base_crudas, riesgo_frac, max_abierto)
    if base_acept is None or len(base_acept) == 0:
        print("❌ El equipo actual no dejó operaciones medibles.")
        return
    corte = base_acept["salida_ts"].quantile(1 - OOS_FRAC)
    base_oos_df = base_acept[base_acept["salida_ts"] > corte]
    med = base_oos_df["salida_ts"].quantile(0.5) if len(base_oos_df) else corte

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
        h1 = oos[oos["salida_ts"] <= med]; h2 = oos[oos["salida_ts"] > med]
        pos, neg = _pct_dias(dias)
        return {"acept": acept, "oos": oos, "ops": int(len(oos)), "neto": _neto_pct(dias), "pf": _pf(oos),
                "dd": _dd_pct(dias), "pos": pos, "neg": neg,
                "neto_h1": _neto_pct(_serie_diaria(h1, riesgo_frac)),
                "neto_h2": _neto_pct(_serie_diaria(h2, riesgo_frac))}

    def fondeo(acept):
        oos = acept[acept["salida_ts"] > corte]
        return _metricas(oos, _serie_diaria(oos, riesgo_frac), meta, dia_pct, total_pct, taper_piso)

    def valido(ids):
        """El equipo candidato respeta las mismas reglas de la liga: tope por moneda y tope de correlación."""
        if any(v > max_moneda for v in Counter(id2sim[i] for i in ids).values()):
            return False
        for a in range(len(ids)):
            for b in range(a + 1, len(ids)):
                da, db = diarios.get(ids[a]), diarios.get(ids[b])
                if da and db and abs(C.correlacion(da, db)) >= max_corr:
                    return False
        return True

    base_c = cheap(base_ids)
    base_m = fondeo(base_acept)
    if base_c is None or base_m is None:
        print("❌ No pude medir el equipo actual fuera de muestra.")
        return

    print("━━━ EQUIPO ACTUAL (fuera de muestra = referencia) ━━━")
    print(f"  neto {base_c['neto']:+.1f}% · PF {base_c['pf']:.2f} · DD {base_c['dd']:.1f}% · {base_c['ops']} ops · "
          f"días + {base_c['pos']:.0f}% / − {base_c['neg']:.0f}% · aprueba {base_m['pasa_pct']:.0f}% · rompe {base_m['rompe_pct']:.0f}%\n")

    # --- Prueba de reemplazo: cada titular × cada suplente (barato primero). ---
    cands = []
    probados = saltados_validez = saltados_ops = 0
    for ti in tit_ok:
        for sj in sup_ok:
            if sj["id"] == ti["id"]:
                continue
            ids = [b["id"] for b in tit_ok if b["id"] != ti["id"]] + [sj["id"]]
            probados += 1
            if not valido(ids):
                saltados_validez += 1
                continue
            c = cheap(ids)
            if c is None:
                continue
            suf = c["ops"] >= MIN_OPS_OOS
            if not suf:
                saltados_ops += 1
            d_neto = c["neto"] - base_c["neto"]
            ayuda_ambas = (c["neto_h1"] - base_c["neto_h1"]) > 0 and (c["neto_h2"] - base_c["neto_h2"]) > 0
            cands.append({"ti": ti["id"], "sj": sj["id"], "c": c, "d_neto": d_neto,
                          "ayuda_ambas": ayuda_ambas, "suf": suf, "m": None, "etq": None})

    if not cands:
        print("No hubo ningún reemplazo válido para medir (los suplentes rompen el tope por moneda o de correlación).")
        _cierre(probados, saltados_validez, saltados_ops)
        return

    # Finalistas (los que podrían ser COMPROBADO) → se les corre el examen de fondeo (caro), por mayor neto.
    cands.sort(key=lambda x: -x["d_neto"])
    finalistas = [x for x in cands if x["d_neto"] > 0 and x["ayuda_ambas"] and x["suf"]][:TOP_FONDEO]
    for x in finalistas:
        x["m"] = fondeo(x["c"]["acept"])

    # Clasificación final.
    for x in cands:
        if x["m"] is not None and x["d_neto"] > 0 and x["ayuda_ambas"] and x["suf"] \
                and (x["m"]["rompe_pct"] - base_m["rompe_pct"]) <= 0:
            x["etq"] = "COMPROBADO"
        elif x["d_neto"] > 0:
            x["etq"] = "POSIBLE"
        else:
            x["etq"] = "AZAR-DESCARTE"

    orden = {"COMPROBADO": 0, "POSIBLE": 1, "AZAR-DESCARTE": 2}
    cands.sort(key=lambda x: (orden[x["etq"]], -x["d_neto"]))

    print(f"━━━ REEMPLAZOS PROBADOS (fuera de muestra · {probados} combinaciones) ━━━")
    mostrados = [x for x in cands if x["etq"] != "AZAR-DESCARTE"][:12]
    if not mostrados:
        print("  Ningún reemplazo sube el neto del equipo. Los 8 titulares actuales siguen siendo lo mejor.")
    for x in mostrados:
        c = x["c"]
        ap = f" · aprueba {x['m']['pasa_pct']:.0f}% ({x['m']['pasa_pct'] - base_m['pasa_pct']:+.0f}) · rompe {x['m']['rompe_pct']:.0f}% ({x['m']['rompe_pct'] - base_m['rompe_pct']:+.0f})" if x["m"] else ""
        print(f"  [{x['etq']:13s}] {id2nom[x['sj']]} reemplaza a {id2nom[x['ti']]}")
        print(f"      neto {c['neto']:+.1f}% ({x['d_neto']:+.1f} vs actual) · PF {c['pf']:.2f} · DD {c['dd']:.1f}% · "
              f"{c['ops']} ops · días + {c['pos']:.0f}% / − {c['neg']:.0f}%{ap}")
        print(f"      mitades fuera de muestra: 1ª {c['neto_h1'] - base_c['neto_h1']:+.1f} / 2ª {c['neto_h2'] - base_c['neto_h2']:+.1f} vs actual")
    print()

    print("━━━ VEREDICTO ━━━")
    comprobadas = [x for x in cands if x["etq"] == "COMPROBADO"]
    posibles = [x for x in cands if x["etq"] == "POSIBLE"]
    if comprobadas:
        print("  Reemplazos que suben el NETO del equipo y ayudan en las DOS mitades fuera de muestra, sin empeorar")
        print("  el riesgo de romper el fondeo (candidatos reales, a revisar por John antes de tocar nada):")
        for x in comprobadas:
            print(f"    ✅ {id2nom[x['sj']]} por {id2nom[x['ti']]}: {x['d_neto']:+.1f}% neto, "
                  f"rompe {x['m']['rompe_pct'] - base_m['rompe_pct']:+.0f} pts. COMPROBADO+SUMA")
        print("  Igual: son datos pasados. La prueba de verdad es en simulado/vivo. Nada se aplicó.")
    elif posibles:
        print(f"  Hay {len(posibles)} reemplazo(s) positivo(s) pero NO robusto(s): ganan en total pero fallan en una")
        print("  mitad o tienen pocas operaciones → probable azar. No se recomienda cambiar titulares.")
    else:
        print("  Ningún suplente mejora a un titular de forma robusta. El equipo actual de 8 sigue siendo lo mejor.")
    print()
    _cierre(probados, saltados_validez, saltados_ops)


def _cierre(probados, saltados_validez, saltados_ops):
    print("━━━ LÍMITES HONESTOS ━━━")
    print(f"• Se probaron {probados} reemplazos; {saltados_validez} se descartaron por romper el tope por moneda o de")
    print(f"  correlación, y {saltados_ops} tenían pocas operaciones fuera de muestra (no se toman en serio).")
    print("• Más reemplazos probados = más chance de un ganador por suerte: por eso se exige robustez en las dos mitades.")
    print("• 'Días positivos' se informa pero NO decide: la decisión es por beneficio neto del equipo.")
    print("• Una sola ventana fuera de muestra no es el futuro. Nada de esto se aplicó: el sistema vivo sigue igual.")


if __name__ == "__main__":
    main()
