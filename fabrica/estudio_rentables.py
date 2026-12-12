"""ESTRATEGIAS RENTABLES QUE SUMEN (SOLO LECTURA) — prioriza ganancia neta, no ganarle a los titulares.

NO toca nada vivo: no modifica el motor, los titulares, el riesgo 0.30%, los stops ni la config. No opera, no
despliega. Los gatillos nuevos se agregan SOLO en memoria para este estudio.

Objetivo (lo que pidió John): cualquier combinación —aunque sea simple o inesperada, aunque gane MENOS que los
titulares— que aporte ganancia neta positiva y SUME al conjunto. Prioriza:
  - beneficio neto después de TODOS los costos (comisión+slippage+funding)
  - Profit Factor > 1
  - drawdown controlado
  - operaciones suficientes
  - positivo en DISTINTOS períodos (no una sola vez de suerte)
  - BAJA correlación con los 8 titulares
  - cuánto beneficio adicional aporta al conjunto y si mejora la aprobación del fondeo

CLAVE: separa lo COMPROBADO de lo que puede ser AZAR. Como se prueban muchas combinaciones y se elige "la mejor",
se exige que sea positiva en las DOS mitades del período OOS (robustez), con suficientes operaciones y baja
correlación. Igual se informa cuántas combinaciones se probaron (mientras más, más riesgo de ganador por suerte).

Selección en entrenamiento, medición FUERA DE MUESTRA, mismo fitness de la fábrica.

Uso (a prueba de desconexión):
  curl -fsSL <raw-url>/fabrica/estudio_rentables.py | docker exec -i $(docker ps -q -f name=orangutanjh_fabrica | head -1) sh -c 'cat > /tmp/er.py; PYTHONPATH="$PWD" python /tmp/er.py > /tmp/er.out 2>&1 < /dev/null & echo lanzado'
  (esperar ~5 min)  docker exec $(docker ps -q -f name=orangutanjh_fabrica | head -1) cat /tmp/er.out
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
MIN_OPS_OOS = 40        # operaciones fuera de muestra para tomarlo en serio
MAX_CORR = 0.50         # correlación máxima con los titulares para que "sume" de verdad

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


def _rv(h, l, c):
    prev = np.empty_like(c); prev[0] = c[0]; prev[1:] = c[:-1]
    return np.maximum(h - l, np.maximum(np.abs(h - prev), np.abs(l - prev)))


# ------------------------- señales -------------------------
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
    tr = _rv(h, l, c)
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
    tr = _rv(h, l, c)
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
        if np.isnan(vs) or vs <= 0 or vol[t] < 1.5 * vs:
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
        pli = int(np.argmin(l[t - N:t])) + (t - N)
        phi = int(np.argmax(h[t - N:t])) + (t - N)
        hi = h[t - N:t + 1].max(); lo = l[t - N:t + 1].min()
        if ((hi - l[t]) / a >= K and l[t] < l[pli] and not np.isnan(rsi[t]) and not np.isnan(rsi[pli])
                and rsi[t] > rsi[pli] and c[t] > o[t]):
            lg[t] = True
        if ((h[t] - lo) / a >= K and h[t] > h[phi] and not np.isnan(rsi[t]) and not np.isnan(rsi[phi])
                and rsi[t] < rsi[phi] and c[t] < o[t]):
            sh[t] = True
    return lg, sh


# ------------------------- parche de gatillos nuevos (solo memoria) -------------------------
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


# ------------------------- métricas / examen -------------------------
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


def pf_de(rets):
    pos = sum(r for r in rets if r >= 0); neg = sum(r for r in rets if r < 0)
    return pos / abs(neg) if neg < 0 else (999.0 if pos > 0 else 0.0)


def correr_examen(trades, start_i, rp, base, meta, dia_lim, tot_lim, piso, freno_frac, cap_total):
    factor_r = rp / base if base else 1.0
    equity = pico = 0.0; abiertas = []; dia_actual = None; eq_dia = 0.0

    def realizar(s_ts, ap):
        nonlocal equity, pico, dia_actual, eq_dia
        d = _fecha(s_ts)
        if d != dia_actual:
            dia_actual = d; eq_dia = equity
        equity += ap
        if (equity - eq_dia) <= -dia_lim:
            return "roto_dia"
        pico = max(pico, equity)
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


# ------------------------- búsqueda -------------------------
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

    print("🔬 ESTRATEGIAS RENTABLES QUE SUMEN — prioriza ganancia y baja correlación · separa COMPROBADO de AZAR")
    print(f"Cada gatillo + hasta {MAX_FILTROS} filtros + salidas reales · {N_CANDIDATOS} combinaciones por símbolo")
    print("Selección en entrenamiento, medición FUERA DE MUESTRA, costos reales. SOLO LECTURA.\n")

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
    tit_trades = [tr for t in tits for tr in t["trades"]]
    base_f = evaluar_trades(tit_trades, RIESGO, base, meta, dia_lim, tot_lim, piso, freno_frac, cap_total)
    _, tit_net = dd_net(tit_diarios)
    print("━━━ TITULARES (baseline) ━━━")
    print(f"  {len(tit_trades)} oport · neto {tit_net:+.1f}% · fondeo {base_f['pct_aprueba']:.0f}% aprueba / {base_f['pct_rompe']:.0f}% rompe\n")

    unicos = {}
    for t in tits:
        unicos.setdefault((t["simbolo"], t["tf"]), t)
    combinaciones = N_CANDIDATOS * len(unicos)

    resultados = []
    for tipo in sorted(NUEVOS):
        dlist = []; trades_all = []; con = 0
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
                    trades_all.extend((int(a), int(s_), float(r)) for a, s_, r in
                                      zip(ops["entrada_ts"], ops["salida_ts"], ops["retorno"]))
            except Exception as e:  # noqa: BLE001
                print(f"  ✗ {tipo} {simbolo} {tf}: {e}")
        if not trades_all:
            print(f"  · {tipo}: sin combinación viable.")
            continue
        diarios = combinar(dlist, RIESGO)
        dd, net = dd_net(diarios)
        rets = [r for (_, _, r) in trades_all]
        pf = pf_de(rets)
        corr = abs(C.correlacion(diarios, tit_diarios))
        # robustez: positivo en las DOS mitades (por tiempo de salida)
        ordenados = sorted(trades_all, key=lambda x: x[1])
        mitad = len(ordenados) // 2
        net1 = sum(r for (_, _, r) in ordenados[:mitad]) * RIESGO * 100
        net2 = sum(r for (_, _, r) in ordenados[mitad:]) * RIESGO * 100
        # impacto al sumarlo a los titulares
        con_f = evaluar_trades(tit_trades + trades_all, RIESGO, base, meta, dia_lim, tot_lim, piso, freno_frac, cap_total)
        d_ap = con_f["pct_aprueba"] - base_f["pct_aprueba"]
        d_ro = con_f["pct_rompe"] - base_f["pct_rompe"]
        robusto = net > 0 and pf >= 1.1 and len(trades_all) >= MIN_OPS_OOS and net1 > 0 and net2 > 0 and corr < MAX_CORR
        suma = robusto and d_ap >= 0 and d_ro <= 0
        etiqueta = "COMPROBADO+SUMA" if suma else ("COMPROBADO" if robusto else
                   ("POSIBLE" if (net > 0 and pf >= 1.0) else "AZAR/DESCARTE"))
        resultados.append({"nombre": tipo, "ops": len(trades_all), "net": net, "pf": pf, "dd": dd, "corr": corr,
                           "net1": net1, "net2": net2, "d_ap": d_ap, "d_ro": d_ro, "sym": con, "etq": etiqueta})

    orden = {"COMPROBADO+SUMA": 0, "COMPROBADO": 1, "POSIBLE": 2, "AZAR/DESCARTE": 3}
    resultados.sort(key=lambda r: (orden[r["etq"]], -r["d_ap"]))

    print(f"━━━ RESULTADOS (fuera de muestra · se probaron ~{combinaciones} combinaciones por gatillo) ━━━")
    for r in resultados:
        print(f"  [{r['etq']:15s}] {r['nombre']:22s}: {r['ops']:4d} op · neto {r['net']:+.1f}% · PF {r['pf']:.2f} · "
              f"caída −{r['dd']:.1f}% · corr {r['corr']:.2f}")
        print(f"      mitades: 1ª {r['net1']:+.1f}% / 2ª {r['net2']:+.1f}% · fondeo: aprob {r['d_ap']:+.0f} pts / rotura {r['d_ro']:+.0f} pts")
    print()

    print("━━━ VEREDICTO (comprobado vs azar) ━━━")
    suman = [r for r in resultados if r["etq"] == "COMPROBADO+SUMA"]
    comprob = [r for r in resultados if r["etq"] == "COMPROBADO"]
    posibles = [r for r in resultados if r["etq"] == "POSIBLE"]
    if suman:
        for r in suman:
            print(f"  ✅ {r['nombre']}: positivo en las DOS mitades ({r['net1']:+.1f}% / {r['net2']:+.1f}%), "
                  f"corr {r['corr']:.2f}, y SUMA al fondeo ({r['d_ap']:+.0f} pts, rotura {r['d_ro']:+.0f}). Candidato real.")
    elif comprob:
        for r in comprob:
            print(f"  ◎ {r['nombre']}: robusto (positivo en las dos mitades, corr {r['corr']:.2f}), pero al sumarlo NO mejora "
                  f"el fondeo ({r['d_ap']:+.0f} pts). Rentable, pero no acelera la aprobación.")
    elif posibles:
        print(f"  ~ Hay positivos pero NO comprobados: {', '.join(r['nombre'] for r in posibles)}.")
        print("    Ganan en total pero fallan en una mitad o tienen pocas operaciones → probable AZAR. No confiar aún.")
    else:
        print("  Nada rentable y robusto. Ni buscando solo ganancia, estos gatillos aportan algo confiable hoy.")
    print()
    print("  Recordá: elegir 'la mejor' entre muchas combinaciones infla la suerte. 'COMPROBADO' = positivo en las dos")
    print("  mitades del período reservado; aun así, la prueba final de verdad es en vivo, no en backtest.")
    print()

    print("━━━ LIMITACIONES ━━━")
    print(f"• Se probaron ~{combinaciones} combinaciones por gatillo: cuantas más, más chance de un ganador por azar.")
    print("• Dos mitades de UNA ventana OOS no es lo mismo que años en vivo: es robustez mínima, no certeza.")
    print("• El impacto en el fondeo suma trades de salidas distintas: orientativo.")
    print("• Gatillos agregados SOLO en memoria. El motor vivo NO cambió. Nada se aplicó.")


if __name__ == "__main__":
    main()
