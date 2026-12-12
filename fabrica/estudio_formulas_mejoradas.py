"""FÓRMULAS NUEVAS MEJORADAS (SOLO LECTURA).

NO toca nada vivo: no modifica el motor, los titulares, el riesgo 0.30%, los stops ni la config. No opera, no
despliega. Agrega los gatillos nuevos SOLO en memoria para este estudio.

Mejoras sobre el estudio anterior:
  - La búsqueda ahora también AJUSTA los parámetros del gatillo (antes fijos), como haría la fábrica.
  - 3 variantes nuevas que COMBINAN ideas, buscando algo positivo y POCO CORRELACIONADO (que sume de verdad):
      * rebote_divergencia  — rebote tras caída fuerte CONFIRMADO con divergencia de RSI (reversión de alta convicción)
      * expansion_tendencia — ruptura NR7 solo a favor de la tendencia mayor (precio sobre/bajo su EMA 200)
      * rebote_volumen      — rebote tras caída con volumen de clímax (vela de reversión con mucho volumen)
  - Se mide el IMPACTO al sumar cada gatillo a los titulares: lo que importa no es ganar solo, sino que suba (o al
    menos no baje) la aprobación del fondeo. Un diversificador útil = positivo, poco correlacionado, que no diluya.

Cada gatillo + hasta 2 filtros reales + salidas reales. Selección en entrenamiento, medición FUERA DE MUESTRA,
costos reales (comisión+slippage+funding), mismo fitness de la fábrica.

Uso (a prueba de desconexión):
  curl -fsSL <raw-url>/fabrica/estudio_formulas_mejoradas.py | docker exec -i $(docker ps -q -f name=orangutanjh_fabrica | head -1) sh -c 'cat > /tmp/em.py; PYTHONPATH="$PWD" python /tmp/em.py > /tmp/em.out 2>&1 < /dev/null & echo lanzado'
  (esperar ~4 min)  docker exec $(docker ps -q -f name=orangutanjh_fabrica | head -1) cat /tmp/em.out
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
N_CANDIDATOS = 100
MIN_OPS_IS = 100
MIN_ACEPTA_IS = 30
MAX_FILTROS = 2

# gatillos nuevos y su grilla de parámetros (la búsqueda elige uno por candidata)
PARAMS = {
    "expansion_volatilidad": {"k": [4, 7, 10]},
    "expansion_tendencia": {"k": [4, 7, 10]},
    "rebote_caida": {"N": [5, 10, 20], "K": [2.0, 3.0, 4.0]},
    "rebote_divergencia": {"N": [5, 10, 20], "K": [2.0, 3.0, 4.0]},
    "rebote_volumen": {"N": [5, 10, 20], "K": [2.0, 3.0, 4.0]},
    "divergencia_rsi": {"w": [2, 3, 5]},
    "quiebre_estructura": {"w": [2, 3, 5]},
}
NUEVOS = set(PARAMS)


def _fecha(ms):
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).strftime("%Y-%m-%d")


def _rango_verdadero(h, l, c):
    prev = np.empty_like(c); prev[0] = c[0]; prev[1:] = c[:-1]
    return np.maximum(h - l, np.maximum(np.abs(h - prev), np.abs(l - prev)))


# ------------------------- señales (aceptan parámetros) -------------------------
def sig_divergencia_rsi(o, h, l, c, rsi, w=3):
    n = len(c); lg = np.zeros(n, bool); sh = np.zeros(n, bool)
    pl = [i for i in range(w, n - w) if l[i] == l[i - w:i + w + 1].min()]
    ph = [i for i in range(w, n - w) if h[i] == h[i - w:i + w + 1].max()]
    for k in range(1, len(pl)):
        p, q = pl[k], pl[k - 1]; conf = p + w
        if conf < n and l[p] < l[q] and not np.isnan(rsi[p]) and not np.isnan(rsi[q]) and rsi[p] > rsi[q]:
            lg[conf] = True
    for k in range(1, len(ph)):
        p, q = ph[k], ph[k - 1]; conf = p + w
        if conf < n and h[p] > h[q] and not np.isnan(rsi[p]) and not np.isnan(rsi[q]) and rsi[p] < rsi[q]:
            sh[conf] = True
    return lg, sh


def sig_quiebre_estructura(o, h, l, c, w=3):
    n = len(c); lg = np.zeros(n, bool); sh = np.zeros(n, bool)
    phv = np.full(n, np.nan); plv = np.full(n, np.nan)
    for i in range(w, n - w):
        if h[i] == h[i - w:i + w + 1].max() and i + w < n:
            phv[i + w] = h[i]
        if l[i] == l[i - w:i + w + 1].min() and i + w < n:
            plv[i + w] = l[i]
    ch = cl = np.nan
    for t in range(1, n):
        if not np.isnan(phv[t]):
            ch = phv[t]
        if not np.isnan(plv[t]):
            cl = plv[t]
        if not np.isnan(ch) and c[t] > ch and c[t - 1] <= ch:
            lg[t] = True
        if not np.isnan(cl) and c[t] < cl and c[t - 1] >= cl:
            sh[t] = True
    return lg, sh


def sig_expansion_volatilidad(o, h, l, c, k=7):
    n = len(c); lg = np.zeros(n, bool); sh = np.zeros(n, bool)
    tr = _rango_verdadero(h, l, c)
    for t in range(k + 1, n):
        b = t - 1
        if tr[b] == tr[b - k + 1:b + 1].min():
            if h[t] > h[b]:
                lg[t] = True
            if l[t] < l[b]:
                sh[t] = True
    return lg, sh


def sig_expansion_tendencia(o, h, l, c, ema, k=7):
    n = len(c); lg = np.zeros(n, bool); sh = np.zeros(n, bool)
    tr = _rango_verdadero(h, l, c)
    for t in range(k + 1, n):
        b = t - 1
        if np.isnan(ema[t]):
            continue
        if tr[b] == tr[b - k + 1:b + 1].min():
            if h[t] > h[b] and c[t] > ema[t]:
                lg[t] = True
            if l[t] < l[b] and c[t] < ema[t]:
                sh[t] = True
    return lg, sh


def sig_rebote_caida(o, h, l, c, atr, N=10, K=3.0):
    n = len(c); lg = np.zeros(n, bool); sh = np.zeros(n, bool)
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


def sig_rebote_volumen(o, h, l, c, atr, vol, volsma, N=10, K=3.0):
    n = len(c); lg = np.zeros(n, bool); sh = np.zeros(n, bool)
    for t in range(N, n):
        a = atr[t]
        if not a or np.isnan(a) or a <= 0:
            continue
        vs = volsma[t]
        if np.isnan(vs) or vs <= 0 or vol[t] < 1.5 * vs:  # exige volumen de clímax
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


def sig_rebote_divergencia(o, h, l, c, rsi, atr, N=10, K=3.0):
    n = len(c); lg = np.zeros(n, bool); sh = np.zeros(n, bool)
    for t in range(N, n):
        a = atr[t]
        if not a or np.isnan(a) or a <= 0:
            continue
        rango = h[t] - l[t]
        if rango <= 0:
            continue
        seg_l = l[t - N:t]; seg_h = h[t - N:t]
        pli = int(np.argmin(seg_l)) + (t - N)
        phi = int(np.argmax(seg_h)) + (t - N)
        hi = h[t - N:t + 1].max(); lo = l[t - N:t + 1].min()
        # rebote alcista con divergencia: nuevo mínimo pero RSI más alto que en el mínimo anterior
        if ((hi - l[t]) / a >= K and l[t] < l[pli] and not np.isnan(rsi[t]) and not np.isnan(rsi[pli])
                and rsi[t] > rsi[pli] and c[t] > o[t]):
            lg[t] = True
        if ((h[t] - lo) / a >= K and h[t] > h[phi] and not np.isnan(rsi[t]) and not np.isnan(rsi[phi])
                and rsi[t] < rsi[phi] and c[t] < o[t]):
            sh[t] = True
    return lg, sh


# ------------------------- parche: gatillos nuevos en el motor (solo memoria) -------------------------
_ORIG = E.condicion


def _clave(cond):
    return (cond["tipo"], tuple(sorted((k, v) for k, v in cond.items() if k != "tipo")))


def _sig(ctx, cond):
    cache = getattr(ctx, "_nc", None)
    if cache is None:
        cache = {}; ctx._nc = cache
    key = _clave(cond)
    if key not in cache:
        o = ctx.o.to_numpy(float); h = ctx.h.to_numpy(float)
        l = ctx.l.to_numpy(float); c = ctx.c.to_numpy(float)
        t = cond["tipo"]
        if t == "divergencia_rsi":
            cache[key] = sig_divergencia_rsi(o, h, l, c, ctx.ind("rsi", 14).to_numpy(), cond["w"])
        elif t == "quiebre_estructura":
            cache[key] = sig_quiebre_estructura(o, h, l, c, cond["w"])
        elif t == "expansion_volatilidad":
            cache[key] = sig_expansion_volatilidad(o, h, l, c, cond["k"])
        elif t == "expansion_tendencia":
            cache[key] = sig_expansion_tendencia(o, h, l, c, ctx.ind("ema", 200).to_numpy(), cond["k"])
        elif t == "rebote_caida":
            cache[key] = sig_rebote_caida(o, h, l, c, ctx.ind("atr", 14).to_numpy(), cond["N"], cond["K"])
        elif t == "rebote_volumen":
            cache[key] = sig_rebote_volumen(o, h, l, c, ctx.ind("atr", 14).to_numpy(),
                                            ctx.v.to_numpy(float), ctx.ind("volsma", 20).to_numpy(),
                                            cond["N"], cond["K"])
        elif t == "rebote_divergencia":
            cache[key] = sig_rebote_divergencia(o, h, l, c, ctx.ind("rsi", 14).to_numpy(),
                                                ctx.ind("atr", 14).to_numpy(), cond["N"], cond["K"])
    return cache[key]


def _condicion_ext(ctx, cond, lado):
    if cond["tipo"] in NUEVOS:
        lg, sh = _sig(ctx, cond)
        return lg if lado == 1 else sh
    return _ORIG(ctx, cond, lado)


E.condicion = _condicion_ext


# ------------------------- métricas y examen (como siempre) -------------------------
def dd_net(serie):
    eq = pico = peor = 0.0
    for f in sorted(serie):
        eq += serie[f]; pico = max(pico, eq); peor = max(peor, pico - eq)
    return peor * 100, eq * 100


def combinar(lista, scale):
    d = {}
    for dia in lista:
        for f, r in dia.items():
            d[f] = d.get(f, 0.0) + r * scale
    return d


def pf_y_falsas(rets):
    pos = sum(r for r in rets if r >= 0); neg = sum(r for r in rets if r < 0)
    return (pos / abs(neg) if neg < 0 else 999.0), (100.0 * sum(1 for r in rets if r < 0) / len(rets) if rets else 0.0)


def correr_examen(trades, start_i, rp, base, meta, dia_lim, tot_lim, piso, freno_frac, cap_total):
    factor_r = rp / base if base else 1.0
    equity = pico = peor_total = 0.0; abiertas = []; start_ms = trades[start_i][0]; dia_actual = None; eq_dia = 0.0

    def realizar(s_ts, ap):
        nonlocal equity, pico, peor_total, dia_actual, eq_dia
        d = _fecha(s_ts)
        if d != dia_actual:
            dia_actual = d; eq_dia = equity
        equity += ap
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
                return e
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
            return e
    return "sin_terminar"


def evaluar_trades(trades, rp, base, meta, dia_lim, tot_lim, piso, freno_frac, cap_total):
    trades = sorted(trades, key=lambda t: t[0])
    if not trades:
        return None
    conteo = {"aprobado": 0, "roto_dia": 0, "roto_total": 0, "sin_terminar": 0}
    n = len(trades); paso = max(1, n // MAX_ARRANQUES); arr = 0
    for i in range(0, n, paso):
        conteo[correr_examen(trades, i, rp, base, meta, dia_lim, tot_lim, piso, freno_frac, cap_total)] += 1
        arr += 1
    return {"pct_aprueba": 100.0 * conteo["aprobado"] / arr,
            "pct_rompe": 100.0 * (conteo["roto_dia"] + conteo["roto_total"]) / arr}


def trigger_aleatorio(rng, tipo):
    cond = {"tipo": tipo}
    for p, vals in PARAMS[tipo].items():
        cond[p] = E._elegir(rng, vals)
    return cond


def candidata(rng, tipo):
    reglas = [trigger_aleatorio(rng, tipo)]
    nf = int(rng.integers(0, MAX_FILTROS + 1))
    if nf:
        for tf in rng.choice(E.FILTROS, nf, replace=False):
            reglas.append(E.condicion_aleatoria(rng, str(tf)))
    return {"lado": E._elegir(rng, ["ambos", "ambos", "long", "short"]), "reglas": reglas,
            "salidas": E.salidas_aleatorias(rng)}


def mejor_en_entrenamiento(ev, inicio, tipo, seed):
    rng = np.random.default_rng(seed)
    mejor = None; mejor_fit = -1e9
    for _ in range(N_CANDIDATOS):
        est = candidata(rng, tipo)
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
        print("⚠️ No encontré el estado en vivo. Corré esto en el servidor.")
        return
    estado = json.load(open(ruta, encoding="utf-8"))
    bots = estado.get("bots", {})
    titulares_st = [b for b in bots.values() if b.get("rol") == "titular"]
    carpeta = carpeta_banco(cfg)

    print("🔬 FÓRMULAS NUEVAS MEJORADAS — parámetros ajustables + 3 variantes combinadas · FUERA DE MUESTRA · SOLO LECTURA")
    print(f"Cada gatillo + hasta {MAX_FILTROS} filtros + salidas reales · {N_CANDIDATOS} combinaciones por símbolo · mismo fitness\n")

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
            tits.append({"simbolo": simbolo, "tf": tf, "inicio": inicio, "ev": ev,
                         "diarios": retornos_diarios(ops) if len(ops) else {},
                         "trades": [(int(a), int(s_), float(r)) for a, s_, r in
                                    zip(ops["entrada_ts"], ops["salida_ts"], ops["retorno"])] if len(ops) else []})
        except Exception as e:  # noqa: BLE001
            print(f"  ✗ {b.get('id')}: {e}")
    if not tits:
        print("❌ No pude reconstruir titulares.")
        return

    tit_diarios = combinar([t["diarios"] for t in tits], RIESGO)
    tit_dd, tit_net = dd_net(tit_diarios)
    tit_trades = [tr for t in tits for tr in t["trades"]]
    tit_pf, tit_falsas = pf_y_falsas([r for (_, _, r) in tit_trades])
    base_f = evaluar_trades(tit_trades, RIESGO, base, meta, dia_lim, tot_lim, piso, freno_frac, cap_total)

    print("━━━ TITULARES ACTUALES (baseline, fuera de muestra) ━━━")
    print(f"  {len(tit_trades)} oport · neto {tit_net:+.1f}% · PF {tit_pf:.2f} · caída −{tit_dd:.1f}% · falsas {tit_falsas:.0f}%")
    if base_f:
        print(f"  Fondeo: {base_f['pct_aprueba']:.0f}% aprueba / {base_f['pct_rompe']:.0f}% rompe")
    print()

    unicos = {}
    for t in tits:
        unicos.setdefault((t["simbolo"], t["tf"]), t)

    resultados = []
    for tipo in sorted(NUEVOS):
        dlist = []; rets = []; trades_all = []; con = 0
        for (simbolo, tf), t in unicos.items():
            try:
                ev, inicio = t["ev"], t["inicio"]
                best = mejor_en_entrenamiento(ev, inicio, tipo, abs(hash((tipo, simbolo, tf))) % (2**32))
                if best is None:
                    continue
                con += 1
                ops = ev.correr(best, desde=inicio).operaciones
                if len(ops):
                    dlist.append(retornos_diarios(ops))
                    rets.extend(float(r) for r in ops["retorno"])
                    trades_all.extend((int(a), int(s_), float(r)) for a, s_, r in
                                      zip(ops["entrada_ts"], ops["salida_ts"], ops["retorno"]))
            except Exception as e:  # noqa: BLE001
                print(f"  ✗ {tipo} {simbolo} {tf}: {e}")
        if not trades_all:
            print(f"  · {tipo}: sin combinación viable.")
            continue
        diarios = combinar(dlist, RIESGO)
        dd, net = dd_net(diarios)
        pf, falsas = pf_y_falsas(rets)
        corr = abs(C.correlacion(diarios, tit_diarios))
        # impacto al sumarlo a los titulares
        con_f = evaluar_trades(tit_trades + trades_all, RIESGO, base, meta, dia_lim, tot_lim, piso, freno_frac, cap_total)
        d_ap = (con_f["pct_aprueba"] - base_f["pct_aprueba"]) if (con_f and base_f) else None
        d_ro = (con_f["pct_rompe"] - base_f["pct_rompe"]) if (con_f and base_f) else None
        resultados.append({"nombre": tipo, "ops": len(trades_all), "net": net, "pf": pf, "dd": dd,
                           "falsas": falsas, "corr": corr, "d_ap": d_ap, "d_ro": d_ro, "sym": con})

    # ranking: primero los que AYUDAN (suben aprobación sin subir rotura), luego por aprobación ganada
    def _score(r):
        ayuda = (r["pf"] >= 1.05 and r["net"] > 0 and (r["d_ap"] or 0) >= 0 and (r["d_ro"] or 0) <= 0)
        return (ayuda, r["d_ap"] if r["d_ap"] is not None else -999)
    resultados.sort(key=_score, reverse=True)

    print("━━━ GATILLOS MEJORADOS (fuera de muestra) · ordenados por si AYUDAN al fondeo ━━━")
    for r in resultados:
        ayuda = (r["pf"] >= 1.05 and r["net"] > 0 and (r["d_ap"] or 0) >= 0 and (r["d_ro"] or 0) <= 0)
        marca = "✅" if ayuda else ("+" if (r["pf"] >= 1.05 and r["net"] > 0) else "·")
        dap = f"{r['d_ap']:+.0f}" if r["d_ap"] is not None else "—"
        dro = f"{r['d_ro']:+.0f}" if r["d_ro"] is not None else "—"
        print(f"  {marca} {r['nombre']:22s}: {r['ops']:4d} op · neto {r['net']:+.1f}% · PF {r['pf']:.2f} · "
              f"caída −{r['dd']:.1f}% · corr {r['corr']:.2f} · fondeo aprob {dap} pts / rotura {dro} pts")
    print()

    ayudan = [r for r in resultados if (r["pf"] >= 1.05 and r["net"] > 0 and (r["d_ap"] or 0) >= 0 and (r["d_ro"] or 0) <= 0)]
    print("━━━ VEREDICTO ━━━")
    if ayudan:
        m = ayudan[0]
        print(f"  ✅ {m['nombre']} SUMA al fondeo: aprobación {m['d_ap']:+.0f} pts, rotura {m['d_ro']:+.0f} pts, "
              f"corr {m['corr']:.2f} (neto {m['net']:+.1f}%, PF {m['pf']:.2f}).")
        print("  → Candidato REAL a agregar como gatillo al motor para que la fábrica lo use (lo decidís vos).")
    else:
        positivos = [r for r in resultados if r["pf"] >= 1.05 and r["net"] > 0]
        if positivos:
            mejor = min(positivos, key=lambda r: abs(r["d_ap"] or 999))
            print(f"  Hay gatillos positivos (ej. {mejor['nombre']}: neto {mejor['net']:+.1f}%, PF {mejor['pf']:.2f}, "
                  f"corr {mejor['corr']:.2f}),")
            print(f"  pero NINGUNO sube la aprobación del fondeo al sumarlo (el mejor la mueve {mejor['d_ap']:+.0f} pts).")
            print("  → Confirmado: el motor ya está mejor. Ningún gatillo nuevo, ni mejorado, agrega valor hoy.")
        else:
            print("  Ni mejorados dan positivo de forma confiable. El motor ya exprime estos conceptos.")
    print()

    print("━━━ LIMITACIONES ━━━")
    print(f"• Búsqueda de {N_CANDIDATOS} combinaciones por símbolo (la fábrica usa genética y muchas más): muestra, no óptimo.")
    print("• Una sola ventana fuera de muestra: PF/caída/correlación son ruidosos.")
    print("• El impacto en el fondeo suma trades de salidas distintas: orientativo.")
    print("• Gatillos nuevos agregados SOLO en memoria. El motor vivo NO cambió. Nada se aplicó.")


if __name__ == "__main__":
    main()
