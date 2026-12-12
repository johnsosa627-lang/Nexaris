"""FÓRMULAS NUEVAS CON FILTROS Y SALIDAS DE NEXARIS (SOLO LECTURA).

NO toca nada: no modifica el motor en vivo, los titulares, el riesgo 0.30%, los stops ni la config. No opera,
no despliega. Agrega los 4 gatillos nuevos SOLO dentro de este estudio (parche en memoria), no en el código vivo.

Antes probamos los 4 gatillos nuevos "desnudos" (sin filtros, salida tonta) y perdían. John pidió lo justo:
probarlos COMO LOS USA NEXARIS = gatillo nuevo + filtros del motor + salidas optimizadas, seleccionando en el
tramo de ENTRENAMIENTO y midiendo FUERA DE MUESTRA, igual que la fábrica.

Para cada gatillo nuevo (divergencia_rsi, quiebre_estructura, expansion_volatilidad, rebote_caida):
  - En cada símbolo de los titulares, busca (búsqueda aleatoria, como un mini-ciclo de fábrica) la mejor
    combinación de ese gatillo + 0-2 filtros reales + salidas reales, PUNTUADA con el mismo fitness de la fábrica,
    usando SOLO el tramo de entrenamiento (nunca el examen).
  - Toma la ganadora de cada símbolo y la mide FUERA DE MUESTRA (examen), con comisión+slippage+funding.
  - Combina los símbolos y compara contra los 8 titulares: oportunidades, neto, PF, drawdown, señales falsas,
    correlación y un impacto orientativo en el fondeo.

Uso en el servidor:
  curl -fsSL <raw-url>/fabrica/estudio_formulas_filtradas.py | docker exec -i $(docker ps -q -f name=orangutanjh_fabrica | head -1) python -
"""
import heapq
import json
import os
from datetime import datetime, timezone

import numpy as np

from fabrica.config import cargar_config
from fabrica.examen import carpeta_banco, _evaluador, retornos_diarios
from fabrica.fondeo import taper
from fabrica import cuenta as C
from fabrica import estrategia as E
from fabrica import generador as G

DIA_MS = 86_400_000
RIESGO = 0.30
MAX_ARRANQUES = 400
N_CANDIDATOS = 200      # combinaciones de filtros/salidas probadas por gatillo y símbolo (como un mini-ciclo)
MIN_OPS_IS = 100        # referencia de operaciones para el fitness (igual criterio que la fábrica)
MIN_ACEPTA_IS = 30      # mínimo de operaciones en entrenamiento para tomar en serio una candidata
MAX_FILTROS = 2

NUEVOS = {"divergencia_rsi", "quiebre_estructura", "expansion_volatilidad", "rebote_caida"}


def _fecha(ms):
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).strftime("%Y-%m-%d")


# ------------------------- señales de los gatillos nuevos -------------------------
def _rango_verdadero(h, l, c):
    prev = np.empty_like(c)
    prev[0] = c[0]
    prev[1:] = c[:-1]
    return np.maximum(h - l, np.maximum(np.abs(h - prev), np.abs(l - prev)))


def sig_divergencia_rsi(o, h, l, c, rsi, w=3):
    n = len(c)
    lg = np.zeros(n, bool); sh = np.zeros(n, bool)
    piv_low = [i for i in range(w, n - w) if l[i] == l[i - w:i + w + 1].min()]
    piv_high = [i for i in range(w, n - w) if h[i] == h[i - w:i + w + 1].max()]
    for k in range(1, len(piv_low)):
        p, q = piv_low[k], piv_low[k - 1]; conf = p + w
        if conf < n and l[p] < l[q] and not np.isnan(rsi[p]) and not np.isnan(rsi[q]) and rsi[p] > rsi[q]:
            lg[conf] = True
    for k in range(1, len(piv_high)):
        p, q = piv_high[k], piv_high[k - 1]; conf = p + w
        if conf < n and h[p] > h[q] and not np.isnan(rsi[p]) and not np.isnan(rsi[q]) and rsi[p] < rsi[q]:
            sh[conf] = True
    return lg, sh


def sig_quiebre_estructura(o, h, l, c, w=3):
    n = len(c)
    lg = np.zeros(n, bool); sh = np.zeros(n, bool)
    ph_val = np.full(n, np.nan); pl_val = np.full(n, np.nan)
    for i in range(w, n - w):
        if h[i] == h[i - w:i + w + 1].max() and i + w < n:
            ph_val[i + w] = h[i]
        if l[i] == l[i - w:i + w + 1].min() and i + w < n:
            pl_val[i + w] = l[i]
    cur_h = cur_l = np.nan
    for t in range(1, n):
        if not np.isnan(ph_val[t]):
            cur_h = ph_val[t]
        if not np.isnan(pl_val[t]):
            cur_l = pl_val[t]
        if not np.isnan(cur_h) and c[t] > cur_h and c[t - 1] <= cur_h:
            lg[t] = True
        if not np.isnan(cur_l) and c[t] < cur_l and c[t - 1] >= cur_l:
            sh[t] = True
    return lg, sh


def sig_expansion_volatilidad(o, h, l, c, k=7):
    n = len(c)
    lg = np.zeros(n, bool); sh = np.zeros(n, bool)
    tr = _rango_verdadero(h, l, c)
    for t in range(k + 1, n):
        b = t - 1
        if tr[b] == tr[b - k + 1:b + 1].min():
            if h[t] > h[b]:
                lg[t] = True
            if l[t] < l[b]:
                sh[t] = True
    return lg, sh


def sig_rebote_caida(o, h, l, c, atr, N=10, K=3.0):
    n = len(c)
    lg = np.zeros(n, bool); sh = np.zeros(n, bool)
    for t in range(N, n):
        a = atr[t]
        if not a or np.isnan(a) or a <= 0:
            continue
        rango = h[t] - l[t]
        if rango <= 0:
            continue
        hi = h[t - N:t + 1].max(); lo = l[t - N:t + 1].min()
        if (hi - l[t]) / a >= K and l[t] == lo and c[t] > o[t] and (c[t] - l[t]) >= 0.6 * rango:
            lg[t] = True
        if (h[t] - lo) / a >= K and h[t] == hi and c[t] < o[t] and (h[t] - c[t]) >= 0.6 * rango:
            sh[t] = True
    return lg, sh


# ------------------------- parche: agregar los gatillos nuevos al motor (solo en memoria) -------------------------
_ORIG_CONDICION = E.condicion


def _sig_para(ctx, tipo):
    cache = getattr(ctx, "_nuevos_cache", None)
    if cache is None:
        cache = {}
        ctx._nuevos_cache = cache
    if tipo not in cache:
        o = ctx.o.to_numpy(float); h = ctx.h.to_numpy(float)
        l = ctx.l.to_numpy(float); c = ctx.c.to_numpy(float)
        if tipo == "divergencia_rsi":
            cache[tipo] = sig_divergencia_rsi(o, h, l, c, ctx.ind("rsi", 14).to_numpy())
        elif tipo == "rebote_caida":
            cache[tipo] = sig_rebote_caida(o, h, l, c, ctx.ind("atr", 14).to_numpy())
        elif tipo == "quiebre_estructura":
            cache[tipo] = sig_quiebre_estructura(o, h, l, c)
        elif tipo == "expansion_volatilidad":
            cache[tipo] = sig_expansion_volatilidad(o, h, l, c)
    return cache[tipo]


def _condicion_ext(ctx, cond, lado):
    if cond["tipo"] in NUEVOS:
        lg, sh = _sig_para(ctx, cond["tipo"])
        return lg if lado == 1 else sh
    return _ORIG_CONDICION(ctx, cond, lado)


E.condicion = _condicion_ext   # senales() usa el global del módulo → toma el parche


# ------------------------- métricas combinadas (como en los otros estudios) -------------------------
def dd_net(serie):
    eq = pico = peor = 0.0
    for f in sorted(serie):
        eq += serie[f]; pico = max(pico, eq); peor = max(peor, pico - eq)
    return peor * 100, eq * 100


def combinar_diarios(lista, scale):
    d = {}
    for dia in lista:
        for f, r in dia.items():
            d[f] = d.get(f, 0.0) + r * scale
    return d


def pf_y_falsas(rets):
    pos = sum(r for r in rets if r >= 0); neg = sum(r for r in rets if r < 0)
    pf = pos / abs(neg) if neg < 0 else 999.0
    falsas = 100.0 * sum(1 for r in rets if r < 0) / len(rets) if rets else 0.0
    return pf, falsas


def correr_examen(trades, start_i, rp, base, meta, dia_lim, tot_lim, piso, freno_frac, cap_total):
    factor_r = rp / base if base else 1.0
    equity = pico = peor_total = 0.0
    abiertas = []; start_ms = trades[start_i][0]; dia_actual = None; eq_dia = 0.0

    def realizar(s_ts, aporte):
        nonlocal equity, pico, peor_total, dia_actual, eq_dia
        d = _fecha(s_ts)
        if d != dia_actual:
            dia_actual = d; eq_dia = equity
        equity += aporte
        if (equity - eq_dia) <= -dia_lim:
            return "roto_dia"
        pico = max(pico, equity); peor_total = max(peor_total, pico - equity)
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
                return e, peor_total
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
            return e, peor_total
    return "sin_terminar", peor_total


def evaluar_trades(trades, rp, base, meta, dia_lim, tot_lim, piso, freno_frac, cap_total):
    trades = sorted(trades, key=lambda t: t[0])
    if not trades:
        return None
    conteo = {"aprobado": 0, "roto_dia": 0, "roto_total": 0, "sin_terminar": 0}
    n = len(trades); paso = max(1, n // MAX_ARRANQUES); arr = 0
    for i in range(0, n, paso):
        estado, _ = correr_examen(trades, i, rp, base, meta, dia_lim, tot_lim, piso, freno_frac, cap_total)
        conteo[estado] += 1; arr += 1
    return {"pct_aprueba": 100.0 * conteo["aprobado"] / arr,
            "pct_rompe": 100.0 * (conteo["roto_dia"] + conteo["roto_total"]) / arr}


# ------------------------- búsqueda de la mejor combinación por gatillo y símbolo -------------------------
def candidata_aleatoria(rng, tgatillo):
    reglas = [{"tipo": tgatillo}]
    n_f = int(rng.integers(0, MAX_FILTROS + 1))
    if n_f:
        for tf in rng.choice(E.FILTROS, n_f, replace=False):
            reglas.append(E.condicion_aleatoria(rng, str(tf)))
    return {"lado": E._elegir(rng, ["ambos", "ambos", "long", "short"]), "reglas": reglas,
            "salidas": E.salidas_aleatorias(rng)}


def mejor_en_entrenamiento(ev, inicio, tgatillo, seed):
    rng = np.random.default_rng(seed)
    mejor = None
    mejor_fit = -1e9
    for _ in range(N_CANDIDATOS):
        est = candidata_aleatoria(rng, tgatillo)
        try:
            m = ev.correr(est, hasta=inicio).metricas
        except Exception:  # noqa: BLE001
            continue
        if m["operaciones"] < MIN_ACEPTA_IS or m["retorno_pct"] <= 0:
            continue
        fit = G.fitness(m, est, MIN_OPS_IS)
        if fit > mejor_fit:
            mejor_fit = fit; mejor = est
    return mejor


# ------------------------- principal -------------------------
def main():
    cfg = cargar_config()
    base = float((cfg.get("riesgo") or {}).get("riesgo_por_operacion_pct", 1.0))
    f = cfg.get("fondeo") or {}
    meta = float(f.get("meta_pct", 10.0)) / 100.0
    dia_lim = float(f.get("perdida_dia_pct", 4.0)) / 100.0
    tot_lim = float(f.get("perdida_total_pct", 6.0)) / 100.0
    piso = float(f.get("taper_piso", 0.25))
    freno_frac = float(f.get("margen_freno", 0.8))
    cap_total = float((cfg.get("riesgo") or {}).get("riesgo_total_max_pct", 3.0))

    vivo = os.getenv("FABRICA_VIVO") or (cfg.get("datos") or {}).get("vivo") or ""
    ruta = os.path.join(vivo, "estado_liga.json") if vivo else ""
    if not ruta or not os.path.exists(ruta):
        print("⚠️ No encontré el estado en vivo. Corré esto en el servidor. No invento datos.")
        return
    estado = json.load(open(ruta, encoding="utf-8"))
    bots = estado.get("bots", {})
    titulares_st = [b for b in bots.values() if b.get("rol") == "titular"]
    carpeta = carpeta_banco(cfg)

    print("🔬 FÓRMULAS NUEVAS CON FILTROS Y SALIDAS DE NEXARIS — selección en entrenamiento, medición FUERA DE MUESTRA")
    print(f"Cada gatillo + hasta {MAX_FILTROS} filtros reales + salidas reales · {N_CANDIDATOS} combinaciones por símbolo")
    print("Mismo fitness de la fábrica. Costos reales. SOLO LECTURA, no toca nada.\n")

    tits = []
    for b in titulares_st:
        rb = os.path.join(carpeta, f"{b.get('id')}.json")
        if not os.path.exists(rb):
            continue
        try:
            reg = json.load(open(rb, encoding="utf-8"))
            simbolo, tf, corte = reg["simbolo"], reg["tf"], int(reg["corte_examen_ms"])
            velas, ev = _evaluador(cfg, simbolo, tf)
            ts = velas["ts"].to_numpy()
            inicio = int(np.searchsorted(ts, corte, side="left"))
            ops = ev.correr(reg["estrategia"], desde=inicio).operaciones
            tits.append({"id": reg["id"], "simbolo": simbolo, "tf": tf, "inicio": inicio, "ev": ev,
                         "diarios": retornos_diarios(ops) if len(ops) else {},
                         "trades": [(int(a), int(s_), float(r)) for a, s_, r in
                                    zip(ops["entrada_ts"], ops["salida_ts"], ops["retorno"])] if len(ops) else []})
        except Exception as e:  # noqa: BLE001
            print(f"  ✗ {b.get('id')} {b.get('simbolo')} {b.get('tf')}: {e}")
    if not tits:
        print("❌ No pude reconstruir titulares.")
        return

    tit_diarios = combinar_diarios([t["diarios"] for t in tits], RIESGO)
    tit_dd, tit_net = dd_net(tit_diarios)
    tit_trades = [tr for t in tits for tr in t["trades"]]
    tit_pf, tit_falsas = pf_y_falsas([r for (_, _, r) in tit_trades])
    base_fondeo = evaluar_trades(tit_trades, RIESGO, base, meta, dia_lim, tot_lim, piso, freno_frac, cap_total)

    print("━━━ TITULARES ACTUALES (baseline, fuera de muestra) ━━━")
    print(f"  {len(tit_trades)} oport · neto {tit_net:+.1f}% · PF {tit_pf:.2f} · caída −{tit_dd:.1f}% · falsas {tit_falsas:.0f}%")
    if base_fondeo:
        print(f"  Fondeo (orientativo): {base_fondeo['pct_aprueba']:.0f}% aprueba / {base_fondeo['pct_rompe']:.0f}% rompe")
    print()

    unicos = {}
    for t in tits:
        unicos.setdefault((t["simbolo"], t["tf"]), t)

    resultados = []
    for tgatillo in sorted(NUEVOS):
        diarios_list = []; rets = []; trades_all = []; con_cand = 0
        for (simbolo, tf), t in unicos.items():
            try:
                ev, inicio = t["ev"], t["inicio"]
                seed = abs(hash((tgatillo, simbolo, tf))) % (2**32)
                best = mejor_en_entrenamiento(ev, inicio, tgatillo, seed)
                if best is None:
                    continue
                con_cand += 1
                ops = ev.correr(best, desde=inicio).operaciones
                if len(ops):
                    diarios_list.append(retornos_diarios(ops))
                    rets.extend(float(r) for r in ops["retorno"])
                    trades_all.extend((int(a), int(s_), float(r)) for a, s_, r in
                                      zip(ops["entrada_ts"], ops["salida_ts"], ops["retorno"]))
            except Exception as e:  # noqa: BLE001
                print(f"  ✗ {tgatillo} en {simbolo} {tf}: {e}")
        if not trades_all:
            print(f"  · {tgatillo}: no encontró ninguna combinación viable en entrenamiento.")
            continue
        diarios = combinar_diarios(diarios_list, RIESGO)
        dd, net = dd_net(diarios)
        pf, falsas = pf_y_falsas(rets)
        corr = abs(C.correlacion(diarios, tit_diarios))
        resultados.append({"nombre": tgatillo, "ops": len(trades_all), "net": net, "pf": pf, "dd": dd,
                           "falsas": falsas, "corr": corr, "trades": trades_all,
                           "simbolos": con_cand, "total": len(unicos)})

    print("━━━ GATILLOS NUEVOS, YA CON FILTROS Y SALIDAS DE NEXARIS (fuera de muestra) ━━━")
    resultados.sort(key=lambda r: (r["pf"] >= 1.1 and r["net"] > 0, r["net"]), reverse=True)
    for r in resultados:
        marca = "✅" if (r["pf"] >= 1.1 and r["net"] > 0) else "·"
        print(f"  {marca} {r['nombre']:22s}: {r['ops']:4d} oport · neto {r['net']:+.1f}% · PF {r['pf']:.2f} · "
              f"caída −{r['dd']:.1f}% · falsas {r['falsas']:.0f}% · corr {r['corr']:.2f} · "
              f"candidatas en {r['simbolos']}/{r['total']} símbolos")
    print()

    buenos = [r for r in resultados if r["pf"] >= 1.1 and r["net"] > 0]
    print("━━━ IMPACTO EN EL FONDEO (orientativo) ━━━")
    if not buenos:
        print("  Ninguna, ni con los filtros y salidas de Nexaris, le gana o iguala a los titulares fuera de muestra.")
        print("  → El motor ya exprime esos conceptos; estos gatillos nuevos no agregan valor hoy.")
    else:
        mejor = buenos[0]
        con = evaluar_trades(tit_trades + mejor["trades"], RIESGO, base, meta, dia_lim, tot_lim, piso, freno_frac, cap_total)
        print(f"  Mejor gatillo: {mejor['nombre']} (neto {mejor['net']:+.1f}%, PF {mejor['pf']:.2f}, corr {mejor['corr']:.2f})")
        if base_fondeo and con:
            print(f"  Titulares solos:        {base_fondeo['pct_aprueba']:.0f}% aprueba / {base_fondeo['pct_rompe']:.0f}% rompe")
            print(f"  Titulares + gatillo:    {con['pct_aprueba']:.0f}% aprueba / {con['pct_rompe']:.0f}% rompe")
            da = con["pct_aprueba"] - base_fondeo["pct_aprueba"]; dr = con["pct_rompe"] - base_fondeo["pct_rompe"]
            print(f"  Cambio: aprobación {da:+.0f} pts · rotura {dr:+.0f} pts")
            if dr > 1:
                print("  ⚠️ Sube la rotura: no conviene.")
            elif da <= 1:
                print("  → Mejora chica. No justifica tocar el motor todavía.")
            else:
                print("  → Mejora real sin subir rotura: valdría la pena sumar ese gatillo al motor y dejar que la fábrica lo use.")
    print()

    print("━━━ LIMITACIONES ━━━")
    print(f"• Búsqueda de {N_CANDIDATOS} combinaciones por símbolo (la fábrica real usa genética y muchas más): es una muestra, no el óptimo.")
    print("• Selección en entrenamiento y medición fuera de muestra (protocolo honesto), pero una sola ventana OOS: ruidoso.")
    print("• El impacto en el fondeo es orientativo (suma los trades del gatillo a los de los titulares).")
    print("• Los gatillos nuevos se agregaron SOLO en memoria para este estudio: el motor vivo no cambió.")
    print("• Nada se aplicó. Es un estudio. Nada cambió en Nexaris.")


if __name__ == "__main__":
    main()
