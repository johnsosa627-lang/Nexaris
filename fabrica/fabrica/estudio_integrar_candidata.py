"""INTEGRAR UNA CANDIDATA SIN SUBIR EXPOSICIÓN (SOLO LECTURA).

Responde la pregunta de John sobre `rebote_volumen` (la candidata COMPROBADO+SUMA del estudio de los
lunes): si la queremos sumar PERO manteniendo 8 titulares y SIN subir la exposición, tiene que
REEMPLAZAR a uno. ¿A cuál conviene reemplazar, y cuánto cambia la ganancia neta, el drawdown y la
probabilidad de aprobar el fondeo?

Diferencia con `estudio_rentables` (el de los lunes): aquél mide la candidata SUMÁNDOLA a los 8
titulares (9+ fuentes abiertas a la vez → más exposición). Éste la mide REEMPLAZANDO a cada titular,
siempre 8, con el MISMO riesgo (0.30%), el MISMO tope de exposición total (riesgo_total_max_pct) y el
MISMO freno. No cambia nada: ni motor, ni titulares, ni riesgo, ni config. No opera, no despliega.

Modelo honesto:
  - La candidata se coloca en UN símbolo/timeframe (el mejor entre los que ya operan los titulares):
    es un reemplazo real 1 a 1, no una canasta multi-símbolo.
  - Para cada titular i: equipo = (los otros 7) + candidata. Se mide con el mismo examen de fondeo
    multi-arranque de `estudio_rentables` (respeta el tope de exposición total → no sube el riesgo).
  - Se marca si el reemplazo rompería el límite de titulares por moneda (max_titulares_por_moneda).

Límites: ventana OOS única; se elige "la mejor" entre muchas combinaciones (riesgo de azar); sumar
trades de salidas distintas es orientativo. La prueba final es en vivo, no en backtest.

Uso (en el servidor, donde están las velas):
  docker exec $(docker ps -q -f name=orangutanjh_fabrica | head -1) \\
    sh -c 'PYTHONPATH="$PWD" python -m fabrica.estudio_integrar_candidata'
"""
import json
import os

import numpy as np

from fabrica.config import cargar_config
from fabrica.examen import carpeta_banco, _evaluador, retornos_diarios
from fabrica import cuenta as C
# importar estudio_rentables aplica el parche E.condicion (gatillos nuevos en memoria) y nos da
# toda la maquinaria de examen de fondeo YA PROBADA (no la reescribimos):
from fabrica import estudio_rentables as ER

MARCA_RESUMEN = "RESUMEN:"
# qué candidata estudiar; por defecto la recomendada el lunes. Debe ser un gatillo de ER.PARAMS.
TIPO = os.getenv("FABRICA_CANDIDATA", "rebote_volumen")


def _moneda(simbolo: str) -> str:
    """Moneda base a partir del símbolo (BTC/USDT → BTC, BTCUSDT → BTC)."""
    s = simbolo.upper()
    if "/" in s:
        return s.split("/")[0]
    for q in ("USDT", "USDC", "BUSD", "USD"):
        if s.endswith(q):
            return s[: -len(q)]
    return s


def _reconstruir_titulares(cfg):
    """Devuelve la lista de titulares con su evaluador, trades (t_open, t_close, ret) y retornos diarios.
    None si no hay estado en vivo (no hay velas en el sandbox: esto corre en el servidor)."""
    vivo = os.getenv("FABRICA_VIVO") or (cfg.get("datos") or {}).get("vivo") or ""
    ruta = os.path.join(vivo, "estado_liga.json") if vivo else ""
    if not ruta or not os.path.exists(ruta):
        return None
    estado = json.load(open(ruta, encoding="utf-8"))
    bots = estado.get("bots", {})
    titulares_st = [b for b in bots.values() if b.get("rol") == "titular"]
    carpeta = carpeta_banco(cfg)
    tits = []
    for b in titulares_st:
        rb = os.path.join(carpeta, f"{b.get('id')}.json")
        if not os.path.exists(rb):
            continue
        try:
            reg = json.load(open(rb, encoding="utf-8"))
            simbolo, tf, corte = reg["simbolo"], reg["tf"], int(reg["corte_examen_ms"])
            velas, ev = _evaluador(cfg, simbolo, tf)
            inicio = int(np.searchsorted(velas["ts"].to_numpy(), corte, side="left"))
            ops = ev.correr(reg["estrategia"], desde=inicio).operaciones
            tits.append({
                "id": b.get("id"), "simbolo": simbolo, "tf": tf, "moneda": _moneda(simbolo),
                "inicio": inicio, "ev": ev,
                "diarios": retornos_diarios(ops) if len(ops) else {},
                "trades": [(int(a), int(s_), float(r)) for a, s_, r in
                           zip(ops["entrada_ts"], ops["salida_ts"], ops["retorno"])] if len(ops) else [],
            })
        except Exception as e:  # noqa: BLE001
            print(f"  ✗ titular {b.get('id')}: {e}")
    return tits


def _params_fondeo(cfg):
    f = cfg.get("fondeo") or {}
    r = cfg.get("riesgo") or {}
    return {
        "base": float(r.get("riesgo_por_operacion_pct", 1.0)),
        "meta": float(f.get("meta_pct", 10.0)) / 100.0,
        "dia_lim": float(f.get("perdida_dia_pct", 4.0)) / 100.0,
        "tot_lim": float(f.get("perdida_total_pct", 6.0)) / 100.0,
        "piso": float(f.get("taper_piso", 0.25)),
        "freno_frac": float(f.get("margen_freno", 0.8)),
        # tope de exposición total = el MISMO que en vivo → el reemplazo NO sube el riesgo:
        "cap_total": float(r.get("riesgo_total_max_pct", 3.0)),
    }


def _fondeo(trades, p):
    """pct_aprueba / pct_rompe del examen multi-arranque (misma maquinaria que estudio_rentables)."""
    return ER.evaluar_trades(trades, ER.RIESGO, p["base"], p["meta"], p["dia_lim"],
                             p["tot_lim"], p["piso"], p["freno_frac"], p["cap_total"])


def _neto_dd(trades):
    """Neto % y caída máxima % (sobre retornos diarios combinados, al riesgo del fondeo)."""
    diarios = ER.combinar([_diarios_de(trades)], ER.RIESGO)
    dd, net = ER.dd_net(diarios)
    return net, dd


def _diarios_de(trades):
    """Retornos diarios {fecha: suma_r} a partir de una lista de trades (t_open, t_close, ret)."""
    d = {}
    for _, t_close, ret in trades:
        d[ER._fecha(t_close)] = d.get(ER._fecha(t_close), 0.0) + ret
    return d


def _mejor_candidata_por_colocacion(tits):
    """Para cada (símbolo, tf) único de los titulares, busca la mejor candidata del tipo TIPO.
    Devuelve dict (simbolo, tf) -> {trades, diarios, net, pf, ops}. Vacío si ninguna es viable."""
    unicos = {}
    for t in tits:
        unicos.setdefault((t["simbolo"], t["tf"]), t)
    colocaciones = {}
    for (simbolo, tf), t in unicos.items():
        try:
            ev, inicio = t["ev"], t["inicio"]
            best = ER.mejor_en_entrenamiento(ev, inicio, TIPO, abs(hash((TIPO, simbolo, tf))) % (2**32))
            if best is None:
                continue
            ops = ev.correr(best, desde=inicio).operaciones
            if not len(ops):
                continue
            trades = [(int(a), int(s_), float(r)) for a, s_, r in
                      zip(ops["entrada_ts"], ops["salida_ts"], ops["retorno"])]
            rets = [r for (_, _, r) in trades]
            net = sum(rets) * ER.RIESGO * 100
            colocaciones[(simbolo, tf)] = {
                "trades": trades, "diarios": retornos_diarios(ops),
                "net": net, "pf": ER.pf_de(rets), "ops": len(trades),
                "moneda": _moneda(simbolo), "params": best,
            }
        except Exception as e:  # noqa: BLE001
            print(f"  ✗ candidata {TIPO} {simbolo} {tf}: {e}")
    return colocaciones


def _armar_swaps(tits, cand_trades, cand_moneda, base_net, base_dd, base_f, p, max_por_moneda):
    """Para cada titular: equipo = (los otros 7) + candidata. Siempre 8, mismo tope de exposición.
    Función pura sobre trades (t_open, t_close, ret): no necesita velas, se puede testear sola."""
    swaps = []
    for t in tits:
        otros = [x for x in tits if x is not t]
        equipo_trades = [tr for x in otros for tr in x["trades"]] + list(cand_trades)
        f = _fondeo(equipo_trades, p)
        net, dd = _neto_dd(equipo_trades)
        monedas = [x["moneda"] for x in otros] + [cand_moneda]  # los 7 que quedan + la candidata
        swaps.append({
            "saca_id": t["id"], "saca_simbolo": t["simbolo"], "saca_moneda": t["moneda"],
            "net": net, "dd": dd, "pasa": f["pct_aprueba"], "rompe": f["pct_rompe"],
            "d_net": net - base_net, "d_dd": dd - base_dd,
            "d_pasa": f["pct_aprueba"] - base_f["pct_aprueba"],
            "d_rompe": f["pct_rompe"] - base_f["pct_rompe"],
            "valido_moneda": monedas.count(cand_moneda) <= max_por_moneda,
        })
    return swaps


def _elegir_mejor(swaps):
    """Mejor reemplazo válido: primero el que más aprueba, luego menos rompe, luego más neto.
    Devuelve (mejor, validos). Si ninguno es válido por moneda, elige entre todos (se avisa aparte)."""
    validos = [s for s in swaps if s["valido_moneda"]]
    mejor = max(validos or swaps, key=lambda s: (s["pasa"], -s["rompe"], s["net"]))
    return mejor, validos


def correr(cfg) -> dict:
    tits = _reconstruir_titulares(cfg)
    if tits is None:
        return {"error": "sin_estado"}
    if not tits:
        return {"error": "sin_titulares"}

    p = _params_fondeo(cfg)
    max_por_moneda = int((cfg.get("liga") or {}).get("max_titulares_por_moneda", 2))

    # Baseline: los 8 titulares tal cual.
    base_trades = [tr for t in tits for tr in t["trades"]]
    base_f = _fondeo(base_trades, p)
    base_net, base_dd = _neto_dd(base_trades)
    base_diarios = ER.combinar([t["diarios"] for t in tits], ER.RIESGO)

    # Candidata: mejor colocación única entre los símbolos que ya operan los titulares.
    colocaciones = _mejor_candidata_por_colocacion(tits)
    if not colocaciones:
        return {"error": "sin_candidata", "tipo": TIPO,
                "controles": {"riesgo_pct": ER.RIESGO, "exp_max_pct": p["cap_total"]},
                "base": {"ops": len(base_trades), "net": base_net, "dd": base_dd,
                         "pasa": base_f["pct_aprueba"], "rompe": base_f["pct_rompe"]}}

    # Elegir la mejor colocación por robustez simple: neto positivo, PF>=1.1 y suficientes ops;
    # entre las que cumplen, la de mayor neto. Si ninguna cumple, la de mayor neto igual (se avisa).
    def _clave(c):
        ok = c["net"] > 0 and c["pf"] >= 1.1 and c["ops"] >= ER.MIN_OPS_OOS
        return (1 if ok else 0, c["net"])
    (c_sim, c_tf), cand = max(colocaciones.items(), key=lambda kv: _clave(kv[1]))
    cand_robusta = cand["net"] > 0 and cand["pf"] >= 1.1 and cand["ops"] >= ER.MIN_OPS_OOS
    cand_moneda = cand["moneda"]
    corr = abs(C.correlacion(cand["diarios"], base_diarios))

    # Reemplazos: sacar cada titular i, meter la candidata. Siempre 8. Mismo tope de exposición.
    swaps = _armar_swaps(tits, cand["trades"], cand_moneda, base_net, base_dd, base_f, p, max_por_moneda)
    mejor, validos = _elegir_mejor(swaps)

    return {
        "tipo": TIPO,
        "n_titulares": len(tits),
        # controles que NO cambian: mismo riesgo por operación del fondeo y mismo tope de exposición total.
        "controles": {"riesgo_pct": ER.RIESGO, "exp_max_pct": p["cap_total"]},
        "base": {"ops": len(base_trades), "net": base_net, "dd": base_dd,
                 "pasa": base_f["pct_aprueba"], "rompe": base_f["pct_rompe"]},
        "candidata": {"simbolo": c_sim, "tf": c_tf, "moneda": cand_moneda, "ops": cand["ops"],
                      "net": cand["net"], "pf": cand["pf"], "corr": corr,
                      "robusta": cand_robusta, "n_colocaciones": len(colocaciones)},
        "swaps": swaps,
        "mejor": mejor,
        "sin_reemplazo_valido": not validos,
    }


def texto(cfg) -> str:
    r = correr(cfg)
    if r.get("error") == "sin_estado":
        return ("🧩 INTEGRAR CANDIDATA — no encontré el estado en vivo (estado_liga.json).\n"
                "Esto corre en el servidor, donde están las velas. En el sandbox no hay datos.")
    if r.get("error") == "sin_titulares":
        return "🧩 INTEGRAR CANDIDATA — no pude reconstruir titulares del estado en vivo."

    b = r["base"]
    ctr = r["controles"]
    confirma = (f"Se mantienen {r['n_titulares']} titulares · riesgo {ctr['riesgo_pct']:.2f}% por operación · "
                f"exposición máxima {ctr['exp_max_pct']:.0f}% (sin cambios).")
    L = [f"🧩 INTEGRAR CANDIDATA «{r['tipo']}» SIN SUBIR EXPOSICIÓN (solo lectura, no toca nada en vivo)",
         f"Mantiene los {r['n_titulares']} titulares: la candidata REEMPLAZA a uno (no se suma como novena).",
         confirma, ""]
    L.append(f"EQUIPO ACTUAL (baseline): {b['ops']} oport · neto {b['net']:+.1f}% · caída −{b['dd']:.1f}% · "
             f"fondeo {b['pasa']:.0f}% aprueba / {b['rompe']:.0f}% rompe")

    if r.get("error") == "sin_candidata":
        L.append("")
        L.append(f"No encontré ninguna variante viable de «{r['tipo']}» en los símbolos de los titulares. "
                 "No hay reemplazo que proponer: el equipo queda igual.")
        L.append("")
        L.append(f"{MARCA_RESUMEN} EQUIPO ACTUAL (8 titulares): aprueba {b['pasa']:.0f}% · rompe {b['rompe']:.0f}% · "
                 f"neto {b['net']:+.1f}% · caída −{b['dd']:.1f}%")
        L.append(f"{MARCA_RESUMEN} candidata «{r['tipo']}»: sin variante viable · equipo sin cambios")
        L.append(f"{MARCA_RESUMEN} {confirma} recomendación: NO TOCAR")
        return "\n".join(L)

    c = r["candidata"]
    etq = "robusta (positiva, PF≥1.1, ops suficientes)" if c["robusta"] else "DÉBIL (no llega a robusta; tomar con pinzas)"
    L.append(f"CANDIDATA elegida: {r['tipo']} en {c['simbolo']} {c['tf']} · {c['ops']} op · neto {c['net']:+.1f}% · "
             f"PF {c['pf']:.2f} · correlación con el equipo {c['corr']:.2f} · {etq}")
    L.append(f"(mejor de {c['n_colocaciones']} colocación/es probadas entre los símbolos de los titulares)")

    # Filas de reemplazo (una vez): se reutilizan en la tabla y en el bloque RESUMEN del Telegram.
    filas = []
    for s in sorted(r["swaps"], key=lambda x: (-x["pasa"], x["rompe"])):
        flag = "" if s["valido_moneda"] else " ⚠️ superaría el máx. por moneda"
        filas.append(f"saca {s['saca_simbolo']}: aprueba {s['pasa']:.0f}% ({s['d_pasa']:+.1f}) · "
                     f"rompe {s['rompe']:.0f}% ({s['d_rompe']:+.1f}) · neto {s['net']:+.1f}% ({s['d_net']:+.1f}) · "
                     f"caída −{s['dd']:.1f}% ({s['d_dd']:+.1f}){flag}")

    L.append("")
    L.append("REEMPLAZOS (saca 1 titular, entra la candidata · siempre 8 · mismo riesgo y tope de exposición):")
    L.extend(f"  • {fila}" for fila in filas)
    L.append("")

    m = r["mejor"]
    mejora = m["d_pasa"] > 0 and m["d_rompe"] <= 0
    if r["sin_reemplazo_valido"]:
        L.append("⚠️ Ningún reemplazo respeta el límite de titulares por moneda; el mejor de abajo lo superaría.")
    if mejora and c["robusta"]:
        L.append(f"✅ MEJOR OPCIÓN: sacar {m['saca_simbolo']} y entrar la candidata → "
                 f"aprueba {m['d_pasa']:+.1f} pts, rotura {m['d_rompe']:+.1f} pts, neto {m['d_net']:+.1f} pts. "
                 "Mejora la aprobación sin subir exposición.")
    elif c["robusta"]:
        L.append(f"◎ El mejor reemplazo (sacar {m['saca_simbolo']}) NO mejora la aprobación "
                 f"({m['d_pasa']:+.1f} pts / rotura {m['d_rompe']:+.1f}). Conviene NO tocar el equipo por ahora.")
    else:
        L.append("~ La candidata no llega a robusta en esta ventana: cualquier reemplazo es dudoso. NO tocar aún.")
    L.append("")
    L.append("OBJETIVO: más aprobación sin más exposición. Si ningún reemplazo mejora, el equipo actual gana.")
    L.append("Límites: ventana OOS única; se eligió la mejor entre muchas combinaciones (riesgo de azar); "
             "mezclar salidas distintas es orientativo. La prueba de verdad es en vivo.")

    # Bloque RESUMEN: lo que el Nexaris Lab reenvía a Telegram (equipo actual, cada reemplazo, el mejor, controles).
    L.append("")
    L.append(f"{MARCA_RESUMEN} EQUIPO ACTUAL (8 titulares): aprueba {b['pasa']:.0f}% · rompe {b['rompe']:.0f}% · "
             f"neto {b['net']:+.1f}% · caída −{b['dd']:.1f}%")
    L.append(f"{MARCA_RESUMEN} candidata {r['tipo']} en {c['simbolo']}/{c['tf']}: neto {c['net']:+.1f}% · "
             f"PF {c['pf']:.2f} · corr {c['corr']:.2f} · {'robusta' if c['robusta'] else 'DÉBIL'}")
    L.append(f"{MARCA_RESUMEN} reemplazos (saca 1 titular → entra la candidata · siempre 8):")
    L.extend(f"{MARCA_RESUMEN}   · {fila}" for fila in filas)
    cola = " (ninguno respeta el máx. por moneda)" if r["sin_reemplazo_valido"] else ""
    L.append(f"{MARCA_RESUMEN} MEJOR: sacar {m['saca_simbolo']} → aprueba {m['d_pasa']:+.1f}pts · "
             f"rotura {m['d_rompe']:+.1f}pts · neto {m['d_net']:+.1f}pts{cola}")
    L.append(f"{MARCA_RESUMEN} {confirma} Recomendación: {'INTEGRAR' if (mejora and c['robusta']) else 'NO TOCAR'}")
    return "\n".join(L)


def main():
    print(texto(cargar_config()))


if __name__ == "__main__":
    main()
