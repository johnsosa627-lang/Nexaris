"""¿NEXARIS DEMASIADO CONSERVADOR? — ¿se pueden captar MÁS operaciones RENTABLES? (SOLO LECTURA).

Responde lo que pidió John: ver si los filtros están dejando pasar operaciones buenas y si se puede ser
más decidido SIN bajar la calidad ni la protección del capital. NO toca nada: ni motor, ni titulares, ni
riesgo, ni config. No opera, no despliega.

Es el COMPLEMENTO de estudio_mejoras_rentabilidad: aquél busca FILTRAR MÁS (evitar el clima/día que pierde);
éste busca FILTRAR MENOS (relajar el filtro climático y la confirmación de entrada) para captar oportunidades
rentables que hoy se bloquean. Mantiene SIEMPRE: riesgo 0,30%, 8 titulares, tope de exposición 3%, stops y
freno diario. Solo se tocan (en el estudio, no en vivo) dos palancas que NO son protecciones de capital:

  Palanca A — FILTRO CLIMÁTICO: hoy un titular no entra en el clima donde en sus pruebas perdía (R≤0 con
     ≥min_ops_pruebas). Se mide: ¿esas entradas bloqueadas habrían sido rentables fuera de muestra?
  Palanca B — CONFIRMACIÓN DE ENTRADA: cada estrategia usa 1 disparador + filtros de confirmación. Se mide,
     FILTRO POR FILTRO, cuántas entradas frena cada uno y de ésas cuántas serían rentables y cuántas perdedoras
     (fuera de muestra, con costos), y qué pasa con el neto al sacar un filtro: ¿mejora sin bajar la calidad?

Todo fuera de muestra, con costos reales (comisión+slippage+funding), tope 3% y freno diario aplicados.
Se exige robustez: una mejora cuenta como COMPROBADA solo si ayuda en las DOS mitades del período reservado.

Uso (en el servidor, donde están las velas):
  docker exec $(docker ps -q -f name=orangutanjh_fabrica | head -1) \\
    sh -c 'PYTHONPATH="$PWD" python -m fabrica.estudio_decidido'
"""
import json
import os

import numpy as np
import pandas as pd

from fabrica.config import cargar_config
from fabrica.clima import clima_en, stats_por_clima
from fabrica.estrategia import FILTROS as FILTROS_CONFIRMACION
from fabrica.probar_mejoras import OOS_FRAC, _clima_serie, _metricas, _serie_diaria, _trades_de_titular
from fabrica.probar_diversificacion import aplicar_tope
from fabrica.estudio_mejoras_rentabilidad import _construir_evaluador

MARCA_RESUMEN = "RESUMEN:"
COLS = ["entrada_ts", "salida_ts", "r", "velas", "motivo"]


def _params(cfg) -> dict:
    f = cfg.get("fondeo") or {}
    r = cfg.get("riesgo") or {}
    cc = cfg.get("clima") or {}
    riesgo = float(f.get("riesgo_pct") or r.get("riesgo_por_operacion_pct", 1.0))
    return {
        "meta": float(f.get("meta_pct", 10)), "dia_pct": float(f.get("perdida_dia_pct", 4)),
        "total_pct": float(f.get("perdida_total_pct", 6)), "taper_piso": float(f.get("taper_piso", 0.25)),
        "riesgo": riesgo, "riesgo_frac": riesgo / 100.0,
        "max_abierto": float(r.get("riesgo_total_max_pct", 3.0)),
        "clima_activo": bool(cc.get("activo")),
        "min_ops_pruebas": int(cc.get("min_ops_pruebas", 20)),
    }


def medir(tr, p):
    """Mide un conjunto de operaciones como equipo: tope 3% + freno diario + costos ya incluidos.
    Devuelve métricas de fondeo (neto, DD, % aprueba, % rompe, ops) o None si queda vacío."""
    if tr is None or len(tr) == 0:
        return None
    acept, _ = aplicar_tope(tr, p["riesgo_frac"], p["max_abierto"])
    if acept is None or len(acept) == 0:
        return None
    return _metricas(acept, _serie_diaria(acept, p["riesgo_frac"]), p["meta"], p["dia_pct"],
                     p["total_pct"], p["taper_piso"])


def _un_filtro_sacable(est) -> int:
    """Índice de un filtro de confirmación que se puede sacar (regla >0 cuyo tipo es un filtro). -1 si no hay.
    La regla 0 es el disparador y NO se toca; solo se relaja una confirmación."""
    for i, cond in enumerate(est.get("reglas", [])):
        if i >= 1 and cond.get("tipo") in FILTROS_CONFIRMACION:
            return i
    return -1


def _sin_un_filtro(est):
    """Estrategia con un filtro de confirmación menos (o None si no tiene ninguno que sacar)."""
    i = _un_filtro_sacable(est)
    if i < 0:
        return None, None
    quitado = est["reglas"][i]
    reglas = [c for j, c in enumerate(est["reglas"]) if j != i]
    return {**est, "reglas": reglas}, quitado


def _filtros_sacables(est) -> list:
    """Índices de TODOS los filtros de confirmación que se pueden sacar (reglas >0 cuyo tipo es un filtro).
    La regla 0 (disparador) nunca se toca."""
    return [i for i, c in enumerate(est.get("reglas", []))
            if i >= 1 and c.get("tipo") in FILTROS_CONFIRMACION]


def _sin_filtro_en(est, i: int):
    """Estrategia sin el filtro de confirmación del índice i (para medir qué bloquea ese filtro en concreto)."""
    reglas = [c for j, c in enumerate(est["reglas"]) if j != i]
    return {**est, "reglas": reglas}


def _climas_bloqueados(por_clima: dict, min_ops: int) -> set:
    """Climas donde la estrategia perdía en sus pruebas (R≤0 con ≥min_ops): el filtro climático la frena ahí.
    Réplica de la rama 'pruebas' de liga.no_gana_en_este_clima."""
    return {cl for cl, v in (por_clima or {}).items() if v["n"] >= min_ops and v["r"] <= 0}


def _con_clima(ops: pd.DataFrame, clima_serie) -> pd.DataFrame:
    ops = ops.copy()
    ops["clima"] = clima_en(ops["entrada_ts"].to_numpy(), clima_serie) if clima_serie is not None else None
    return ops


def _variante(ev, est, clima_serie, min_ops):
    """Corre una estrategia completa y devuelve sus operaciones con clima y el set de climas que el filtro
    climático bloquearía (según el rendimiento por clima de ESA estrategia)."""
    ops = ev.correr(est).operaciones
    ops = ops[ops["motivo"] != "fin de datos"].reset_index(drop=True) if len(ops) else ops
    if ops is None or len(ops) == 0:
        return ops, set()
    ops = _con_clima(ops, clima_serie)
    por_clima = stats_por_clima(ops, clima_serie) if clima_serie is not None else {}
    return ops, _climas_bloqueados(por_clima, min_ops)


def _oos(ops, corte):
    return ops[ops["salida_ts"] > corte] if ops is not None and len(ops) else ops


def _gated(ops, bloqueados):
    """Aplica el filtro climático: saca las operaciones abiertas en un clima bloqueado."""
    if ops is None or len(ops) == 0 or not bloqueados or "clima" not in ops.columns:
        return ops
    return ops[~ops["clima"].isin(bloqueados)].reset_index(drop=True)


def _reconstruir(cfg, clima_serie, p):
    """Para cada titular: operaciones (con clima) de su estrategia original y de la versión con un filtro de
    confirmación menos, más los climas que el filtro bloquea en cada caso. Solo lectura."""
    vivo = os.getenv("FABRICA_VIVO") or (cfg.get("datos") or {}).get("vivo") or ""
    ruta = os.path.join(vivo, "estado_liga.json") if vivo else ""
    if not ruta or not os.path.exists(ruta):
        return None
    estado = json.load(open(ruta, encoding="utf-8"))
    titulares = [b for b in estado.get("bots", {}).values() if b.get("rol") == "titular"]
    out = []
    for b in titulares:
        ev = _construir_evaluador(cfg, b)
        if ev is None:
            continue
        est = b["estrategia"]
        try:
            ops, bloq = _variante(ev, est, clima_serie, p["min_ops_pruebas"])
        except Exception as e:  # noqa: BLE001
            print(f"  ✗ titular {b.get('id')}: {e}")
            continue
        if ops is None or len(ops) == 0:
            continue
        rec = {"id": b.get("id"), "simbolo": b.get("simbolo"), "ops": ops, "bloq": bloq,
               "ops_relax": None, "bloq_relax": set(), "filtro_quitado": None, "variantes": {}}
        # Una variante por CADA filtro de confirmación sacable: así se mide qué bloquea cada filtro por separado.
        for i in _filtros_sacables(est):
            tipo = est["reglas"][i].get("tipo")
            if tipo in rec["variantes"]:
                continue
            try:
                ops_i, bloq_i = _variante(ev, _sin_filtro_en(est, i), clima_serie, p["min_ops_pruebas"])
            except Exception as e:  # noqa: BLE001
                print(f"  ✗ titular {b.get('id')} (sin {tipo}): {e}")
                continue
            if ops_i is not None and len(ops_i):
                rec["variantes"][tipo] = (ops_i, bloq_i)
        # Para la comparativa de escenarios se usa la primera confirmación sacable (comportamiento de siempre).
        primer = _filtros_sacables(est)
        if primer:
            tipo0 = est["reglas"][primer[0]].get("tipo")
            if tipo0 in rec["variantes"]:
                ops_r, bloq_r = rec["variantes"][tipo0]
                rec.update(ops_relax=ops_r, bloq_relax=bloq_r, filtro_quitado=tipo0)
        out.append(rec)
    return out


def _juntar(partes):
    partes = [t[COLS + (["clima"] if "clima" in t.columns else [])] for t in partes if t is not None and len(t)]
    return pd.concat(partes, ignore_index=True) if partes else pd.DataFrame(columns=COLS)


def correr(cfg) -> dict:
    p = _params(cfg)
    clima_serie = _clima_serie(cfg)
    recs = _reconstruir(cfg, clima_serie, p)
    if recs is None:
        return {"error": "sin_estado"}
    if not recs:
        return {"error": "sin_titulares"}

    # Corte temporal 70/30 (mismo que el resto de los estudios).
    todo = _juntar([r["ops"] for r in recs])
    if len(todo) == 0:
        return {"error": "sin_operaciones"}
    corte = todo["salida_ts"].quantile(1 - OOS_FRAC)
    mitad = todo[todo["salida_ts"] > corte]["salida_ts"].quantile(0.5) if (todo["salida_ts"] > corte).any() else corte

    # ---- Cuatro escenarios, cada uno aislando una palanca. Equipo completo, fuera de muestra. ----
    base_partes, clima_partes, confirm_partes, ambos_partes = [], [], [], []
    for r in recs:
        oos = _oos(r["ops"], corte)
        base_partes.append(_gated(oos, r["bloq"]))     # gate ON  (hoy)
        clima_partes.append(oos)                       # gate OFF (palanca A)
        if r["ops_relax"] is not None:
            oos_r = _oos(r["ops_relax"], corte)
            confirm_partes.append(_gated(oos_r, r["bloq_relax"]))  # confirmación relajada + gate ON (palanca B)
            ambos_partes.append(oos_r)                              # ambas
        else:
            confirm_partes.append(_gated(oos, r["bloq"]))
            ambos_partes.append(oos)

    esc = {
        "actual": _juntar(base_partes),
        "clima_relajado": _juntar(clima_partes),
        "confirmacion_relajada": _juntar(confirm_partes),
        "ambas": _juntar(ambos_partes),
    }
    base_oos = medir(esc["actual"], p)
    if base_oos is None:
        return {"error": "sin_base", "n_titulares": len(recs)}

    def media_mitades(tr):
        a = tr[tr["salida_ts"] <= mitad]
        b = tr[tr["salida_ts"] > mitad]
        return medir(a, p), medir(b, p)

    bh1, bh2 = media_mitades(esc["actual"])
    escenarios = {}
    for nombre, tr in esc.items():
        m = medir(tr, p)
        if nombre == "actual" or m is None or base_oos is None:
            escenarios[nombre] = {"m": m}
            continue
        h1, h2 = media_mitades(tr)
        d1 = (h1 or {}).get("neto_pct", 0) - (bh1 or {}).get("neto_pct", 0)
        d2 = (h2 or {}).get("neto_pct", 0) - (bh2 or {}).get("neto_pct", 0)
        d_neto = m["neto_pct"] - base_oos["neto_pct"]
        d_pasa = m["pasa_pct"] - base_oos["pasa_pct"]
        d_rompe = m["rompe_pct"] - base_oos["rompe_pct"]
        d_ops = m["operaciones"] - base_oos["operaciones"]
        # COMPROBADO: más neto en las DOS mitades y sin peor rotura (más decidido SIN perder protección).
        if d_neto > 0 and d1 > 0 and d2 > 0 and d_rompe <= 0:
            etq = "COMPROBADO"
        elif d_neto > 0 and d_rompe <= 0:
            etq = "POSIBLE"
        else:
            etq = "NO CONVIENE"
        escenarios[nombre] = {"m": m, "d_neto": d_neto, "d_pasa": d_pasa, "d_rompe": d_rompe,
                              "d_ops": d_ops, "h1": d1, "h2": d2, "etq": etq}

    # ---- Diagnóstico del filtro climático: ¿qué bloquea y si era rentable (fuera de muestra)? ----
    clima_diag = []
    for r in recs:
        if not r["bloq"]:
            continue
        oos = _oos(r["ops"], corte)
        if oos is None or len(oos) == 0 or "clima" not in oos.columns:
            continue
        bloq_ops = oos[oos["clima"].isin(r["bloq"])]
        if len(bloq_ops) == 0:
            continue
        rr = bloq_ops["r"].to_numpy(dtype=float)
        clima_diag.append({"id": r["id"], "simbolo": r["simbolo"], "climas": sorted(r["bloq"]),
                           "ops": int(len(rr)), "gana_pct": float(100 * (rr > 0).mean()),
                           "rentables": int((rr > 0).sum()), "perdedoras": int((rr <= 0).sum()),
                           "r_neto": float(rr.sum()), "r_prom": float(rr.mean())})
    # ¿Cuánta oportunidad rentable se bloquea en total? (suma de climas bloqueados con R neto > 0)
    bloq_rentable = [d for d in clima_diag if d["r_neto"] > 0]
    r_neto_bloqueado = sum(d["r_neto"] for d in clima_diag)

    # ---- QUÉ BLOQUEA CADA FILTRO (a nivel de entrada, fuera de muestra, con costos) ----
    # Para cada filtro de confirmación: entradas que aparecen al sacarlo y NO estaban con el equipo actual
    # (= las que ese filtro estaba bloqueando), y de ésas cuántas serían rentables y cuántas perdedoras.
    por_filtro = {}
    for r in recs:
        base_oos_ops = _oos(r["ops"], corte)
        base_ts = set(base_oos_ops["entrada_ts"].tolist()) if base_oos_ops is not None and len(base_oos_ops) else set()
        for tipo, (ops_i, _b) in (r.get("variantes") or {}).items():
            oos_i = _oos(ops_i, corte)
            if oos_i is None or len(oos_i) == 0:
                continue
            bloq_ops = oos_i[~oos_i["entrada_ts"].isin(base_ts)]
            if len(bloq_ops) == 0:
                continue
            rr = bloq_ops["r"].to_numpy(dtype=float)
            agg = por_filtro.setdefault(tipo, {"filtro": tipo, "bloquea": 0, "rentables": 0,
                                               "perdedoras": 0, "r_neto": 0.0, "titulares": 0})
            agg["bloquea"] += int(len(rr))
            agg["rentables"] += int((rr > 0).sum())
            agg["perdedoras"] += int((rr <= 0).sum())
            agg["r_neto"] += float(rr.sum())
            agg["titulares"] += 1
    # Tabla unificada: el filtro climático como una fila más, junto a las confirmaciones.
    tabla_filtros = []
    if p["clima_activo"]:
        c_bloquea = sum(d["ops"] for d in clima_diag)
        if c_bloquea:
            tabla_filtros.append({"filtro": "filtro climático",
                                  "bloquea": c_bloquea,
                                  "rentables": sum(d["rentables"] for d in clima_diag),
                                  "perdedoras": sum(d["perdedoras"] for d in clima_diag),
                                  "r_neto": float(r_neto_bloqueado),
                                  "titulares": len(clima_diag)})
    tabla_filtros += sorted(por_filtro.values(), key=lambda d: d["r_neto"], reverse=True)

    # ---- Diagnóstico de confirmación: cuántas entradas extra y su calidad ----
    confirm_diag = []
    for r in recs:
        if r["ops_relax"] is None:
            continue
        extra = len(_oos(r["ops_relax"], corte)) - len(_oos(r["ops"], corte))
        confirm_diag.append({"id": r["id"], "simbolo": r["simbolo"], "filtro": r["filtro_quitado"],
                             "ops_extra": int(extra)})

    # ---- Tope 3% (protección: se mantiene; solo se informa cuánto rechaza) ----
    _, rechaza_tope = aplicar_tope(esc["ambas"], p["riesgo_frac"], p["max_abierto"])

    return {
        "n_titulares": len(recs),
        "controles": {"riesgo_pct": p["riesgo"], "exp_max_pct": p["max_abierto"], "clima_activo": p["clima_activo"]},
        "base": base_oos,
        "escenarios": escenarios,
        "clima_diag": sorted(clima_diag, key=lambda d: d["r_neto"], reverse=True),
        "clima_bloquea_rentable": len(bloq_rentable),
        "clima_r_neto_bloqueado": r_neto_bloqueado,
        "tabla_filtros": tabla_filtros,
        "confirm_diag": [d for d in confirm_diag if d["ops_extra"] != 0],
        "rechaza_tope": int(rechaza_tope),
    }


def _linea_m(m):
    if m is None:
        return "sin datos"
    return (f"neto {m['neto_pct']:+.1f}% · DD {m['dd_max_pct']:.1f}% · PF {m['profit_factor']:.2f} · "
            f"{m['operaciones']} ops · aprueba {m['pasa_pct']:.0f}% · rompe {m['rompe_pct']:.0f}%")


NOMBRES = {"clima_relajado": "Relajar filtro climático (entrar en todos los climas)",
           "confirmacion_relajada": "Relajar confirmación (sacar 1 filtro por titular)",
           "ambas": "Las dos palancas juntas"}


def texto(cfg) -> str:
    r = correr(cfg)
    if r.get("error") == "sin_estado":
        return ("🧭 NEXARIS MÁS DECIDIDO — no encontré el estado en vivo (estado_liga.json).\n"
                "Esto corre en el servidor, donde están las velas. En el sandbox no hay datos.")
    if r.get("error") in ("sin_titulares", "sin_operaciones", "sin_base"):
        return "🧭 NEXARIS MÁS DECIDIDO — no pude reconstruir operaciones fuera de muestra de los titulares."

    ctr = r["controles"]
    confirma = (f"Se mantienen {r['n_titulares']} titulares · riesgo {ctr['riesgo_pct']:.2f}% · "
                f"exposición máx {ctr['exp_max_pct']:.0f}% · stops y freno diario intactos.")
    L = ["🧭 ¿NEXARIS MÁS DECIDIDO? — captar más operaciones RENTABLES sin bajar la guardia (solo lectura)",
         confirma, "", f"EQUIPO ACTUAL (fuera de muestra): {_linea_m(r['base'])}", ""]

    # Tabla: qué bloquea CADA filtro y cuántas de esas entradas eran rentables / perdedoras (fuera de muestra)
    L.append("━━━ ¿QUÉ BLOQUEA CADA FILTRO? (entradas frenadas, fuera de muestra, con costos) ━━━")
    tf = r.get("tabla_filtros") or []
    if not tf:
        L.append("  Ningún filtro bloquea entradas con datos fuera de muestra (nada que soltar).")
    else:
        L.append(f"  {'filtro':<18} {'bloquea':>7} {'rentab.':>7} {'perded.':>7} {'R neto':>8}")
        for d in tf:
            L.append(f"  {d['filtro']:<18} {d['bloquea']:>7} {d['rentables']:>7} {d['perdedoras']:>7} "
                     f"{d['r_neto']:>+8.1f}")
        L.append("  (R neto = lo que esas entradas bloqueadas habrían sumado/restado, después de costos. "
                 "Positivo = el filtro deja pasar plata; negativo = protege.)")
    L.append("")

    # Palanca A — diagnóstico del filtro climático
    L.append("━━━ FILTRO CLIMÁTICO: ¿bloquea operaciones que eran rentables? ━━━")
    if not ctr["clima_activo"]:
        L.append("  El filtro climático está APAGADO en config: no bloquea nada hoy.")
    elif not r["clima_diag"]:
        L.append("  Ningún titular tiene climas bloqueados con operaciones fuera de muestra: no hay nada que soltar.")
    else:
        L.append("  Operaciones que el filtro bloquea hoy, medidas fuera de muestra (R neto = lo que dejó pasar):")
        for d in r["clima_diag"]:
            signo = "✅ eran RENTABLES" if d["r_neto"] > 0 else "✓ bien bloqueadas (perdían)"
            L.append(f"  • {d['simbolo']} [{', '.join(d['climas'])}]: {d['ops']} ops · {d['gana_pct']:.0f}% ganan · "
                     f"R neto {d['r_neto']:+.1f} → {signo}")
        L.append(f"  Resumen: {r['clima_bloquea_rentable']} titular(es) bloquean operaciones que eran rentables "
                 f"(R neto bloqueado total {r['clima_r_neto_bloqueado']:+.1f}).")
    L.append("")

    # Palanca B — diagnóstico de confirmación
    L.append("━━━ CONFIRMACIÓN DE ENTRADA: ¿cuántas entradas más si se saca un filtro? ━━━")
    if not r["confirm_diag"]:
        L.append("  Los titulares no tienen filtros de confirmación sacables (o no cambian las entradas).")
    else:
        for d in r["confirm_diag"]:
            L.append(f"  • {d['simbolo']}: sacar filtro «{d['filtro']}» → {d['ops_extra']:+d} entradas (fuera de muestra)")
    L.append("")

    # Comparativa de escenarios
    L.append("━━━ COMPARATIVA (fuera de muestra, costos reales, tope 3% y freno diario aplicados) ━━━")
    L.append(f"  ACTUAL: {_linea_m(r['base'])}")
    for clave in ("clima_relajado", "confirmacion_relajada", "ambas"):
        e = r["escenarios"].get(clave, {})
        m = e.get("m")
        if m is None:
            L.append(f"  {NOMBRES[clave]}: sin datos")
            continue
        L.append(f"  [{e['etq']:11s}] {NOMBRES[clave]}:")
        L.append(f"       {_linea_m(m)}")
        L.append(f"       Δ neto {e['d_neto']:+.1f}% · Δ ops {e['d_ops']:+d} · Δ aprueba {e['d_pasa']:+.0f} · "
                 f"Δ rompe {e['d_rompe']:+.0f} · mitades {e['h1']:+.1f}/{e['h2']:+.1f}")
    L.append("")
    if r["rechaza_tope"]:
        L.append(f"(El tope de exposición 3% —protección, se mantiene— rechazó {r['rechaza_tope']} entradas "
                 "simultáneas en el escenario más activo.)")

    # Veredicto
    comprobadas = [(k, e) for k, e in r["escenarios"].items() if e.get("etq") == "COMPROBADO"]
    posibles = [(k, e) for k, e in r["escenarios"].items() if e.get("etq") == "POSIBLE"]
    L.append("")
    L.append("━━━ VEREDICTO ━━━")
    if comprobadas:
        k, e = max(comprobadas, key=lambda x: x[1]["d_neto"])
        L.append(f"✅ Hay margen para ser más decidido SIN bajar la protección: «{NOMBRES[k]}» mejora el neto "
                 f"{e['d_neto']:+.1f}% ({e['d_ops']:+d} ops) en las dos mitades y sin peor rotura. Candidato a revisar.")
    elif posibles:
        k, e = max(posibles, key=lambda x: x[1]["d_neto"])
        L.append(f"~ «{NOMBRES[k]}» gana más neto ({e['d_neto']:+.1f}%) pero NO en las dos mitades: posible azar, "
                 "no comprobado. No conviene tocar todavía.")
    else:
        L.append("◎ Relajar los filtros NO mejora fuera de muestra: hoy el sistema conservador es lo correcto. "
                 "Ser más decidido bajaría el neto o subiría la rotura. No tocar.")
    # Cambio concreto: el filtro que más entradas rentables frena (si lo hay), atado a la robustez de arriba.
    top_rent = max((d for d in (r.get("tabla_filtros") or []) if d["r_neto"] > 0),
                   key=lambda d: d["r_neto"], default=None)
    if top_rent and comprobadas:
        L.append(f"➡️ Cambio concreto: sacar «{top_rent['filtro']}» (frena {top_rent['rentables']} rentables / "
                 f"{top_rent['perdedoras']} perdedoras, R neto {top_rent['r_neto']:+.1f}). Impacto esperado: el de "
                 f"«{NOMBRES[max(comprobadas, key=lambda x: x[1]['d_neto'])[0]]}» de la comparativa (COMPROBADO). "
                 "Listo para que John decida aplicarlo.")
    elif top_rent:
        L.append(f"➡️ Dónde está la oportunidad: «{top_rent['filtro']}» frena {top_rent['rentables']} entradas "
                 f"rentables / {top_rent['perdedoras']} perdedoras (R neto {top_rent['r_neto']:+.1f}), pero sin mejora "
                 "COMPROBADA en las dos mitades: candidato a VERIFICAR, no para aplicar todavía.")
    else:
        L.append("➡️ Ningún filtro frena entradas rentables netas: no hay cambio concreto que recomendar hoy.")
    L.append("Objetivo: más operaciones RENTABLES, no más operaciones. Lo que no mejora en las dos mitades es azar.")
    L.append("Límite honesto: ventana OOS única y backtest; la prueba de verdad es en vivo. Nada se aplicó.")

    # Bloque RESUMEN para el Nexaris Lab (Telegram).
    L.append("")
    L.append(f"{MARCA_RESUMEN} EQUIPO ACTUAL (fuera de muestra): {_linea_m(r['base'])}")
    if ctr["clima_activo"] and r["clima_diag"]:
        L.append(f"{MARCA_RESUMEN} filtro climático: bloquea {r['clima_bloquea_rentable']} fuente(s) rentables · "
                 f"R neto dejado pasar {r['clima_r_neto_bloqueado']:+.1f}")
    for d in (r.get("tabla_filtros") or [])[:4]:
        L.append(f"{MARCA_RESUMEN} filtro «{d['filtro']}»: frena {d['bloquea']} entradas "
                 f"({d['rentables']} rentab./{d['perdedoras']} perded.) · R neto {d['r_neto']:+.1f}")
    for clave in ("clima_relajado", "confirmacion_relajada", "ambas"):
        e = r["escenarios"].get(clave, {})
        if e.get("m") is not None:
            L.append(f"{MARCA_RESUMEN} [{e['etq']}] {NOMBRES[clave]}: Δneto {e['d_neto']:+.1f}% · Δops {e['d_ops']:+d} · "
                     f"Δrompe {e['d_rompe']:+.0f} · mitades {e['h1']:+.1f}/{e['h2']:+.1f}")
    reco = "revisar (hay margen)" if comprobadas else ("mirar con cuidado" if posibles else "NO tocar (ya está bien)")
    L.append(f"{MARCA_RESUMEN} {confirma} Recomendación: {reco}")
    return "\n".join(L)


def main():
    print(texto(cargar_config()))


if __name__ == "__main__":
    main()
