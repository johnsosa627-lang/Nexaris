"""ESTUDIO PROFUNDO DE SUPLENTES (SOLO LECTURA): ¿algún suplente mejora al equipo de 8 titulares?

NO toca nada: no agrega titulares, no reemplaza bots, no cambia parámetros ni archivos, no opera.

Mide a CADA bot (titulares + suplentes) EXCLUSIVAMENTE fuera de muestra: reconstruye sus operaciones
corriendo el backtest `desde` el corte del examen (tramo reservado), nunca el tramo de selección.

Para cada uno: beneficio neto %, Profit Factor, drawdown máximo, cantidad de operaciones (todo OOS, con
comisión/slippage/funding ya descontados), rendimiento por clima (alcista/bajista/lateral), consistencia
(primera mitad vs segunda mitad del período) y si tiene evidencia suficiente o todavía necesita práctica.

Después: ranking de suplentes, los 5 mejores candidatos, correlación con los titulares, si alguno SUPERA a
un titular, y un 'qué pasaría si' (reemplazar al titular más flojo por el mejor candidato) midiendo con las
reglas reales del examen (0.30%, tope 3% simultáneo, frenos, 4%/día, 6% total) si mejora el equipo y si
sube el riesgo de romper.

Uso en el servidor:
  curl -fsSL <raw-url>/fabrica/estudio_suplentes.py | docker exec -i $(docker ps -q -f name=orangutanjh_fabrica | head -1) python -
"""
import heapq
import json
import os
import statistics
from datetime import datetime, timezone

import numpy as np

from fabrica.config import cargar_config
from fabrica.examen import carpeta_banco, _evaluador, _por_clima, retornos_diarios
from fabrica.fondeo import taper
from fabrica import cuenta as C

DIA_MS = 86_400_000
UMBRAL_OPS_OOS = 30     # mínimo de operaciones fuera de muestra para tomar en serio PF/drawdown
MAX_ARRANQUES = 600


def _fecha(ms):
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).strftime("%Y-%m-%d")


def _moneda(s):
    return (s or "/").split("/")[0]


# ------------------------- reconstrucción fuera de muestra -------------------------
_EV_CACHE = {}


def _evaluador_cache(cfg, simbolo, tf):
    clave = (simbolo, tf)
    if clave not in _EV_CACHE:
        _EV_CACHE[clave] = _evaluador(cfg, simbolo, tf)
    return _EV_CACHE[clave]


def perfil_oos(cfg, reg, estado_bot):
    """Perfil fuera de muestra de un bot. Devuelve dict con métricas, clima, consistencia, trades y diarios."""
    simbolo, tf = reg["simbolo"], reg["tf"]
    corte = int(reg["corte_examen_ms"])
    velas, ev = _evaluador_cache(cfg, simbolo, tf)
    ts = velas["ts"].to_numpy()
    inicio = int(np.searchsorted(ts, corte, side="left"))
    res = ev.correr(reg["estrategia"], desde=inicio)
    ops = res.operaciones
    m = res.metricas
    n = len(ops)
    clima = _por_clima(cfg, ops) if n else {}
    diarios = retornos_diarios(ops) if n else {}
    # consistencia: primera mitad vs segunda mitad del período OOS (suma de retorno, en %)
    mitad1 = mitad2 = None
    trades = []
    if n:
        sal = ops["salida_ts"].to_numpy()
        ent = ops["entrada_ts"].to_numpy()
        ret = ops["retorno"].to_numpy()
        orden = np.argsort(sal)
        corte_i = n // 2
        mitad1 = float(ret[orden[:corte_i]].sum()) * 100
        mitad2 = float(ret[orden[corte_i:]].sum()) * 100
        for i in range(n):
            trades.append((int(ent[i]), int(sal[i]), float(ret[i])))
    # práctica en vivo (para los 🧪 exploración)
    rs = [t["r"] for t in (estado_bot.get("trades") or [])] if estado_bot else []
    pract_n = len(rs)
    pract_prom = (sum(rs) / len(rs)) if rs else 0.0
    exploracion = (estado_bot or {}).get("nivel") == "exploracion"
    return {
        "id": reg["id"], "simbolo": simbolo, "tf": tf, "moneda": _moneda(simbolo),
        "ops": int(m.get("operaciones", n)), "neto_pct": float(m.get("retorno_pct", 0.0)),
        "pf": float(m.get("profit_factor", 0.0)), "dd_pct": float(m.get("max_drawdown_pct", 0.0)),
        "clima": clima, "mitad1": mitad1, "mitad2": mitad2, "diarios": diarios, "trades": trades,
        "exploracion": exploracion, "pract_n": pract_n, "pract_prom": pract_prom,
        "span_dias": ((int(ops["salida_ts"].max()) - int(ops["entrada_ts"].min())) / DIA_MS) if n else 0.0,
    }


def listo(p):
    """¿Tiene evidencia suficiente para considerarlo ya, o todavía necesita práctica?"""
    if p["ops"] < UMBRAL_OPS_OOS:
        return False, f"pocos datos OOS ({p['ops']} ops)"
    if p["exploracion"] and not (p["pract_n"] >= 5 and p["pract_prom"] > 0):
        return False, f"🧪 necesita práctica ({p['pract_n']}/5 ops, prom {p['pract_prom']:+.2f}R)"
    if p["neto_pct"] <= 0:
        return False, "perdió fuera de muestra"
    if p["pf"] < 1.1:
        return False, f"PF bajo ({p['pf']:.2f})"
    return True, "evidencia OK"


def clima_txt(clima):
    def one(k):
        d = clima.get(k)
        return f"{k[:3]} {d['r']:+.2f}R" if d else f"{k[:3]} —"
    return " · ".join(one(k) for k in ("alcista", "bajista", "lateral"))


# ------------------------- simulación del examen (igual que el estudio OOS) -------------------------
def correr_examen(trades, start_i, rp, base, meta, dia_lim, tot_lim, piso, freno_frac, cap_total):
    factor_r = rp / base if base else 1.0
    equity = pico = peor_total = 0.0
    abiertas = []
    start_ms = trades[start_i][0]
    dia_actual = None
    eq_dia = 0.0

    def realizar(s_ts, aporte):
        nonlocal equity, pico, peor_total, dia_actual, eq_dia
        d = _fecha(s_ts)
        if d != dia_actual:
            dia_actual = d
            eq_dia = equity
        equity += aporte
        if (equity - eq_dia) <= -dia_lim:
            return "roto_dia"
        pico = max(pico, equity)
        peor_total = max(peor_total, pico - equity)
        if (pico - equity) >= tot_lim:
            return "roto_total"
        if equity >= meta:
            return "aprobado"
        return None

    for j in range(start_i, len(trades)):
        t_open, t_close, ret = trades[j]
        while abiertas and abiertas[0][0] <= t_open:
            s_ts, ap = heapq.heappop(abiertas)
            e = realizar(s_ts, ap)
            if e:
                return e, (s_ts - start_ms) / DIA_MS, peor_total
        caida = pico - equity
        if caida >= freno_frac * tot_lim:
            continue
        if (len(abiertas) + 1) * rp > cap_total:
            continue
        heapq.heappush(abiertas, (t_close, ret * factor_r * taper(caida, tot_lim, piso)))
    while abiertas:
        s_ts, ap = heapq.heappop(abiertas)
        e = realizar(s_ts, ap)
        if e:
            return e, (s_ts - start_ms) / DIA_MS, peor_total
    return "sin_terminar", None, peor_total


def evaluar_equipo(perfiles, rp, base, meta, dia_lim, tot_lim, piso, freno_frac, cap_total):
    trades = []
    for p in perfiles:
        trades.extend(p["trades"])
    trades.sort(key=lambda t: t[0])
    if not trades:
        return None
    conteo = {"aprobado": 0, "roto_dia": 0, "roto_total": 0, "sin_terminar": 0}
    peor = 0.0
    dias_ok = []
    n = len(trades)
    paso = max(1, n // MAX_ARRANQUES)
    arranques = 0
    for i in range(0, n, paso):
        estado, dias, pt = correr_examen(trades, i, rp, base, meta, dia_lim, tot_lim, piso, freno_frac, cap_total)
        conteo[estado] += 1
        peor = max(peor, pt)
        if estado == "aprobado" and dias is not None:
            dias_ok.append(dias)
        arranques += 1
    pasa = conteo["aprobado"]
    rompe = conteo["roto_dia"] + conteo["roto_total"]
    return {
        "arranques": arranques, "pct_aprueba": 100.0 * pasa / arranques, "pct_rompe": 100.0 * rompe / arranques,
        "peor_total_pct": peor * 100, "dias_mediana": statistics.median(dias_ok) if dias_ok else None,
    }


# ------------------------- principal -------------------------
def main():
    cfg = cargar_config()
    f = cfg.get("fondeo") or {}
    meta = float(f.get("meta_pct", 10.0)) / 100.0
    dia_lim = float(f.get("perdida_dia_pct", 4.0)) / 100.0
    tot_lim = float(f.get("perdida_total_pct", 6.0)) / 100.0
    piso = float(f.get("taper_piso", 0.25))
    freno_frac = float(f.get("margen_freno", 0.8))
    base = float((cfg.get("riesgo") or {}).get("riesgo_por_operacion_pct", 1.0))
    cap_total = float((cfg.get("riesgo") or {}).get("riesgo_total_max_pct", 3.0))
    max_corr = float((cfg.get("liga") or {}).get("max_correlacion", 0.5))
    max_moneda = int((cfg.get("liga") or {}).get("max_titulares_por_moneda", 2))

    vivo = os.getenv("FABRICA_VIVO") or (cfg.get("datos") or {}).get("vivo") or ""
    ruta = os.path.join(vivo, "estado_liga.json") if vivo else ""
    if not ruta or not os.path.exists(ruta):
        print("⚠️ No encontré el estado en vivo (estado_liga.json). Corré esto en el servidor. No invento datos.")
        return
    estado = json.load(open(ruta, encoding="utf-8"))
    bots = estado.get("bots", {})
    titulares_st = [b for b in bots.values() if b.get("rol") == "titular"]
    suplentes_st = [b for b in bots.values() if b.get("rol") == "suplente"]
    carpeta = carpeta_banco(cfg)

    print("🔬 ESTUDIO PROFUNDO DE SUPLENTES — todo FUERA DE MUESTRA · SOLO LECTURA, no toca nada")
    print(f"Titulares: {len(titulares_st)} · Suplentes: {len(suplentes_st)} · evidencia mínima: {UMBRAL_OPS_OOS} ops OOS")
    print("Métricas netas (comisión+slippage+funding ya descontados). Reconstruido desde el corte del examen.\n")

    def perfilar(lista):
        out = []
        for b in lista:
            ruta_b = os.path.join(carpeta, f"{b.get('id')}.json")
            if not os.path.exists(ruta_b):
                continue
            try:
                reg = json.load(open(ruta_b, encoding="utf-8"))
                out.append(perfil_oos(cfg, reg, b))
            except Exception as e:  # noqa: BLE001
                print(f"  ✗ {b.get('id')} {b.get('simbolo')} {b.get('tf')}: no se pudo reconstruir ({e})")
        return out

    titulares = perfilar(titulares_st)
    suplentes = perfilar(suplentes_st)
    if not titulares:
        print("❌ No pude reconstruir los titulares. Sin base de comparación.")
        return

    # ---- Titulares (referencia) ----
    titulares.sort(key=lambda p: p["neto_pct"], reverse=True)
    print("━━━ TITULARES ACTUALES (fuera de muestra) ━━━")
    for p in titulares:
        print(f"  {p['id']} {p['moneda']} {p['tf']}: neto {p['neto_pct']:+.1f}% · PF {p['pf']:.2f} · "
              f"dd −{p['dd_pct']:.1f}% · {p['ops']} ops · [{clima_txt(p['clima'])}]")
    tit_neto_prom = statistics.mean(p["neto_pct"] for p in titulares)
    peor_tit = min(titulares, key=lambda p: p["neto_pct"])
    print(f"  → neto promedio titulares: {tit_neto_prom:+.1f}% · más flojo: {peor_tit['id']} "
          f"{peor_tit['moneda']} {peor_tit['tf']} ({peor_tit['neto_pct']:+.1f}%)\n")

    # ---- Suplentes: ranking compacto ----
    for p in suplentes:
        p["_listo"], p["_motivo"] = listo(p)
        p["_corr_tit"] = max((abs(C.correlacion(p["diarios"], t["diarios"])) for t in titulares), default=0.0)
    suplentes.sort(key=lambda p: (p["_listo"], p["neto_pct"]), reverse=True)
    print(f"━━━ LOS {len(suplentes)} SUPLENTES (fuera de muestra, ordenados) ━━━")
    for p in suplentes:
        marca = "✅" if p["_listo"] else "·"
        print(f"  {marca} {p['id']} {p['moneda']} {p['tf']}: neto {p['neto_pct']:+.1f}% · PF {p['pf']:.2f} · "
              f"dd −{p['dd_pct']:.1f}% · {p['ops']} ops · corr {p['_corr_tit']:.2f} · {p['_motivo']}")
    print()

    # ---- Top 5 candidatos (con evidencia) ----
    candidatos = [p for p in suplentes if p["_listo"]]
    print("━━━ TOP 5 CANDIDATOS (con evidencia fuera de muestra) ━━━")
    if not candidatos:
        print("  Ninguno pasa el filtro de evidencia hoy. Los demás necesitan más práctica o más datos OOS.\n")
    top5 = candidatos[:5]
    for p in top5:
        cons = "estable" if (p["mitad1"] is not None and p["mitad1"] > 0 and p["mitad2"] > 0) else "irregular"
        bloqueo = []
        if p["_corr_tit"] >= max_corr:
            bloqueo.append(f"correlación {p['_corr_tit']:.2f} ≥ {max_corr} (la liga lo bloquearía)")
        if sum(1 for t in titulares if t["moneda"] == p["moneda"]) >= max_moneda:
            bloqueo.append(f"ya hay {max_moneda} de {p['moneda']}")
        print(f"  • {p['id']} {p['moneda']} {p['tf']}: neto {p['neto_pct']:+.1f}% · PF {p['pf']:.2f} · "
              f"dd −{p['dd_pct']:.1f}% · {p['ops']} ops · {p['span_dias']:.0f} días")
        print(f"      clima [{clima_txt(p['clima'])}] · consistencia: {cons} "
              f"(1ª mitad {p['mitad1']:+.1f}% / 2ª mitad {p['mitad2']:+.1f}%) · corr máx {p['_corr_tit']:.2f}")
        # ¿supera a algún titular?
        supera = [t for t in titulares if p["neto_pct"] > t["neto_pct"] and p["pf"] >= t["pf"]
                  and p["dd_pct"] <= t["dd_pct"] + 0.5]
        if supera:
            peor_sup = min(supera, key=lambda t: t["neto_pct"])
            print(f"      ✅ SUPERA a {len(supera)} titular(es) (neto+PF mejores, dd no peor). "
                  f"Ej.: mejor que {peor_sup['id']} {peor_sup['moneda']} {peor_sup['tf']} ({peor_sup['neto_pct']:+.1f}%)")
        else:
            print("      — No supera claramente a ningún titular (neto+PF+dd a la vez).")
        if bloqueo:
            print(f"      ⚠️ {' ; '.join(bloqueo)}")
    print()

    # ---- Qué pasaría si reemplazamos al titular más flojo por el mejor candidato VÁLIDO ----
    print("━━━ 'QUÉ PASARÍA SI' — reemplazar al titular más flojo (examen a 0.30%, reglas reales) ━━━")
    def _dias(res):
        return f"{res['dias_mediana']:.0f}" if res and res.get("dias_mediana") is not None else "—"

    base_eval = evaluar_equipo(titulares, 0.30, base, meta, dia_lim, tot_lim, piso, freno_frac, cap_total)
    validos = [p for p in top5 if p["_corr_tit"] < max_corr
               and sum(1 for t in titulares if t["moneda"] == p["moneda"]) < max_moneda]
    if base_eval:
        print(f"  Equipo actual (8): {base_eval['pct_aprueba']:.0f}% pasa / {base_eval['pct_rompe']:.0f}% rompe · "
              f"peor caída −{base_eval['peor_total_pct']:.1f}% · días mediana {_dias(base_eval)}")
    if not validos:
        print("  No hay candidato VÁLIDO (que la liga aceptaría: correlación<0.5 y ≤2 por moneda). "
              "No se puede proponer un reemplazo limpio hoy.\n")
    else:
        mejor = validos[0]
        nuevo_equipo = [t for t in titulares if t["id"] != peor_tit["id"]] + [mejor]
        sw = evaluar_equipo(nuevo_equipo, 0.30, base, meta, dia_lim, tot_lim, piso, freno_frac, cap_total)
        print(f"  Reemplazo propuesto: sale {peor_tit['id']} {peor_tit['moneda']} {peor_tit['tf']} "
              f"({peor_tit['neto_pct']:+.1f}%) · entra {mejor['id']} {mejor['moneda']} {mejor['tf']} ({mejor['neto_pct']:+.1f}%)")
        if sw and base_eval:
            d_ap = sw["pct_aprueba"] - base_eval["pct_aprueba"]
            d_ro = sw["pct_rompe"] - base_eval["pct_rompe"]
            dm = (sw["dias_mediana"] - base_eval["dias_mediana"]) if (sw["dias_mediana"] and base_eval["dias_mediana"]) else None
            print(f"  Equipo con reemplazo: {sw['pct_aprueba']:.0f}% pasa / {sw['pct_rompe']:.0f}% rompe · "
                  f"peor caída −{sw['peor_total_pct']:.1f}% · días mediana {_dias(sw)}")
            print(f"  Cambio: aprobación {d_ap:+.0f} pts · rotura {d_ro:+.0f} pts · "
                  f"días {('%+.0f' % dm) if dm is not None else '—'}")
            if d_ro > 0:
                print("  ⚠️ El reemplazo SUBE el riesgo de romper. NO conviene.")
            elif d_ap <= 1 and (dm is None or dm > -3):
                print("  → Mejora chica o nula. No justifica el cambio.")
            else:
                print("  → Mejora real sin subir rotura. Sería defendible (pero decidís vos).")
    print()

    print("━━━ LIMITACIONES ━━━")
    print("• Fuera de muestra, pero la ventana por bot es corta: PF/drawdown con pocas ops son ruidosos.")
    print("• El 'qué pasaría si' usa arranques solapados (no independientes): orientativo, no exacto.")
    print("• La liga real no 'reemplaza' titulares a mano: promueve por fitness y baja a los 🧪 que pierden.")
    print("• Esto NO se aplicó. Es un estudio. Nada cambió en Nexaris.")


if __name__ == "__main__":
    main()
