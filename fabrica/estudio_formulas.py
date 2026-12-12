"""ESTUDIO DE FÓRMULAS NUEVAS (SOLO LECTURA): ¿sirven ideas que el motor TODAVÍA NO tiene?

NO toca nada: no modifica el motor, los titulares, el riesgo 0.30%, los stops ni la config. No opera, no despliega.

El motor de Nexaris ya tiene casi todo (rebotes, rupturas, cambios de tendencia, volatilidad, clima, etc.) y la
fábrica lo combina sola cada semana. Este estudio prototipa SOLO las pocas ideas que el motor NO tiene hoy, las
backtestea EXCLUSIVAMENTE fuera de muestra (el tramo reservado del examen) con comisión + slippage + funding
reales, y las compara contra los 8 titulares.

Ideas nuevas prototipadas (disparadores que no existen en estrategia.py):
  1. divergencia_rsi     — precio hace mínimo más bajo pero el RSI más alto (divergencia alcista; espejo para short).
  2. quiebre_estructura  — el precio rompe el último pivote swing (no el máximo móvil): cambio/continuación temprana.
  3. expansion_volatilidad — vela más quieta de 7 (NR7) seguida de ruptura de su rango: la volatilidad se acelera.
  4. rebote_caida        — cayó >= K ATR en N velas y aparece una vela de reversión: rebote tras caída fuerte.

Cada idea se prueba con una salida GENÉRICA fija (stop 2 ATR / TP 4 ATR), igual para todas, para medir la calidad
cruda de la señal (no su techo: un buen disparador que gana con salida tonta, la fábrica después lo optimiza).

Mide por idea (sumando los símbolos de los titulares): oportunidades, beneficio neto %, Profit Factor, drawdown,
% de señales falsas (operaciones perdedoras) y correlación con los titulares. Y un impacto ORIENTATIVO en la
probabilidad de aprobar el fondeo.

Uso en el servidor:
  curl -fsSL <raw-url>/fabrica/estudio_formulas.py | docker exec -i $(docker ps -q -f name=orangutanjh_fabrica | head -1) python -
"""
import heapq
import json
import os
import statistics
from datetime import datetime, timezone

import numpy as np

from fabrica.config import cargar_config
from fabrica.examen import carpeta_banco, _evaluador, retornos_diarios
from fabrica.motor import Salidas, backtest
from fabrica.fondeo import taper
from fabrica import cuenta as C

DIA_MS = 86_400_000
RIESGO = 0.30
MAX_ARRANQUES = 400
SALIDA = Salidas("atr", 2.0, "atr", 4.0)   # salida genérica única para todas las ideas nuevas


def _fecha(ms):
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).strftime("%Y-%m-%d")


# ------------------------- señales nuevas (arrays booleanos sobre toda la historia) -------------------------
def _rango_verdadero(h, l, c):
    prev = np.empty_like(c)
    prev[0] = c[0]
    prev[1:] = c[:-1]
    return np.maximum(h - l, np.maximum(np.abs(h - prev), np.abs(l - prev)))


def sig_divergencia_rsi(o, h, l, c, rsi, w=3):
    n = len(c)
    lg = np.zeros(n, bool)
    sh = np.zeros(n, bool)
    piv_low = [i for i in range(w, n - w) if l[i] == l[i - w:i + w + 1].min()]
    piv_high = [i for i in range(w, n - w) if h[i] == h[i - w:i + w + 1].max()]
    for k in range(1, len(piv_low)):
        p, q = piv_low[k], piv_low[k - 1]
        conf = p + w
        if conf < n and l[p] < l[q] and not np.isnan(rsi[p]) and not np.isnan(rsi[q]) and rsi[p] > rsi[q]:
            lg[conf] = True
    for k in range(1, len(piv_high)):
        p, q = piv_high[k], piv_high[k - 1]
        conf = p + w
        if conf < n and h[p] > h[q] and not np.isnan(rsi[p]) and not np.isnan(rsi[q]) and rsi[p] < rsi[q]:
            sh[conf] = True
    return lg, sh


def sig_quiebre_estructura(o, h, l, c, w=3):
    n = len(c)
    lg = np.zeros(n, bool)
    sh = np.zeros(n, bool)
    ph_val = np.full(n, np.nan)
    pl_val = np.full(n, np.nan)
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
    lg = np.zeros(n, bool)
    sh = np.zeros(n, bool)
    tr = _rango_verdadero(h, l, c)
    for t in range(k + 1, n):
        b = t - 1
        if tr[b] == tr[b - k + 1:b + 1].min():  # la vela anterior fue la más quieta de k
            if h[t] > h[b]:
                lg[t] = True
            if l[t] < l[b]:
                sh[t] = True
    return lg, sh


def sig_rebote_caida(o, h, l, c, atr, N=10, K=3.0):
    n = len(c)
    lg = np.zeros(n, bool)
    sh = np.zeros(n, bool)
    for t in range(N, n):
        a = atr[t]
        if not a or np.isnan(a) or a <= 0:
            continue
        rango = h[t] - l[t]
        if rango <= 0:
            continue
        hi = h[t - N:t + 1].max()
        lo = l[t - N:t + 1].min()
        caida = (hi - l[t]) / a
        subida = (h[t] - lo) / a
        # rebote alcista: cayó fuerte, nuevo mínimo, y cierra en la parte alta de una vela verde
        if caida >= K and l[t] == lo and c[t] > o[t] and (c[t] - l[t]) >= 0.6 * rango:
            lg[t] = True
        # rebote bajista: subió fuerte, nuevo máximo, y cierra en la parte baja de una vela roja
        if subida >= K and h[t] == hi and c[t] < o[t] and (h[t] - c[t]) >= 0.6 * rango:
            sh[t] = True
    return lg, sh


IDEAS = {
    "divergencia_rsi": sig_divergencia_rsi,
    "quiebre_estructura": sig_quiebre_estructura,
    "expansion_volatilidad": sig_expansion_volatilidad,
    "rebote_caida": sig_rebote_caida,
}


# ------------------------- métricas combinadas -------------------------
def dd_net(serie):
    eq = pico = peor = 0.0
    for f in sorted(serie):
        eq += serie[f]
        pico = max(pico, eq)
        peor = max(peor, pico - eq)
    return peor * 100, eq * 100


def combinar_diarios(lista_diarios, scale):
    d = {}
    for dia in lista_diarios:
        for f, r in dia.items():
            d[f] = d.get(f, 0.0) + r * scale
    return d


def pf_y_falsas(retornos):
    pos = sum(r for r in retornos if r >= 0)
    neg = sum(r for r in retornos if r < 0)
    pf = pos / abs(neg) if neg < 0 else 999.0
    falsas = 100.0 * sum(1 for r in retornos if r < 0) / len(retornos) if retornos else 0.0
    return pf, falsas


# ------------------------- simulación del examen (igual que los otros estudios) -------------------------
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
    n = len(trades)
    paso = max(1, n // MAX_ARRANQUES)
    arr = 0
    for i in range(0, n, paso):
        estado, _ = correr_examen(trades, i, rp, base, meta, dia_lim, tot_lim, piso, freno_frac, cap_total)
        conteo[estado] += 1
        arr += 1
    return {"pct_aprueba": 100.0 * conteo["aprobado"] / arr,
            "pct_rompe": 100.0 * (conteo["roto_dia"] + conteo["roto_total"]) / arr}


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
        print("⚠️ No encontré el estado en vivo (estado_liga.json). Corré esto en el servidor. No invento datos.")
        return
    estado = json.load(open(ruta, encoding="utf-8"))
    bots = estado.get("bots", {})
    titulares_st = [b for b in bots.values() if b.get("rol") == "titular"]
    carpeta = carpeta_banco(cfg)

    print("🔬 ESTUDIO DE FÓRMULAS NUEVAS — ideas que el motor NO tiene · todo FUERA DE MUESTRA · SOLO LECTURA")
    print(f"Salida genérica fija para todas: stop 2 ATR / TP 4 ATR · riesgo base {base}% (escalado a {RIESGO}%)")
    print("Costos reales (comisión+slippage+funding). Comparado contra los 8 titulares.\n")

    # datos de los titulares + reconstrucción OOS (baseline)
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
            res = ev.correr(reg["estrategia"], desde=inicio)
            ops = res.operaciones
            tits.append({
                "id": reg["id"], "simbolo": simbolo, "tf": tf, "corte": corte, "inicio": inicio,
                "velas": velas, "ev": ev,
                "diarios": retornos_diarios(ops) if len(ops) else {},
                "trades": [(int(a), int(s_), float(r)) for a, s_, r in
                           zip(ops["entrada_ts"], ops["salida_ts"], ops["retorno"])] if len(ops) else [],
            })
        except Exception as e:  # noqa: BLE001
            print(f"  ✗ {b.get('id')} {b.get('simbolo')} {b.get('tf')}: no se pudo ({e})")
    if not tits:
        print("❌ No pude reconstruir titulares. Sin base.")
        return

    # baseline de titulares combinado
    tit_diarios = combinar_diarios([t["diarios"] for t in tits], RIESGO)
    tit_dd, tit_net = dd_net(tit_diarios)
    tit_trades_all = [tr for t in tits for tr in t["trades"]]
    tit_rets = [r for (_, _, r) in tit_trades_all]
    tit_pf, tit_falsas = pf_y_falsas(tit_rets)
    base_fondeo = evaluar_trades(tit_trades_all, RIESGO, base, meta, dia_lim, tot_lim, piso, freno_frac, cap_total)

    print("━━━ TITULARES ACTUALES (baseline, fuera de muestra) ━━━")
    print(f"  Oportunidades: {len(tit_trades_all)} · neto {tit_net:+.1f}% · PF {tit_pf:.2f} · "
          f"peor caída −{tit_dd:.1f}% · señales falsas {tit_falsas:.0f}%")
    if base_fondeo:
        print(f"  Fondeo (orientativo): {base_fondeo['pct_aprueba']:.0f}% aprueba / {base_fondeo['pct_rompe']:.0f}% rompe")
    print()

    # símbolos únicos donde probar las ideas nuevas (los de los titulares)
    unicos = {}
    for t in tits:
        unicos.setdefault((t["simbolo"], t["tf"]), t)

    resultados = []
    for nombre, fsig in IDEAS.items():
        diarios_list = []
        rets = []
        trades_all = []
        n_sym = 0
        for (simbolo, tf), t in unicos.items():
            try:
                velas, ev = t["velas"], t["ev"]
                inicio = t["inicio"]
                o = velas["open"].to_numpy(float)
                h = velas["high"].to_numpy(float)
                l = velas["low"].to_numpy(float)
                c = velas["close"].to_numpy(float)
                if nombre == "divergencia_rsi":
                    rsi = ev.ctx.ind("rsi", 14).to_numpy()
                    lg, sh = fsig(o, h, l, c, rsi)
                elif nombre == "rebote_caida":
                    lg, sh = fsig(o, h, l, c, ev.atr)
                else:
                    lg, sh = fsig(o, h, l, c)
                sub = velas.iloc[inicio:].reset_index(drop=True)
                fund = ev.funding[inicio:] if ev.funding is not None else None
                res = backtest(sub, lg[inicio:], sh[inicio:], SALIDA, ev.costos,
                               riesgo_pct=base, apalancamiento_max=ev.apal, funding=fund,
                               atr_serie=ev.atr[inicio:])
                ops = res.operaciones
                if len(ops):
                    diarios_list.append(retornos_diarios(ops))
                    rets.extend(float(r) for r in ops["retorno"])
                    trades_all.extend((int(a), int(s_), float(r)) for a, s_, r in
                                      zip(ops["entrada_ts"], ops["salida_ts"], ops["retorno"]))
                n_sym += 1
            except Exception as e:  # noqa: BLE001
                print(f"  ✗ {nombre} en {simbolo} {tf}: {e}")
        if not trades_all:
            print(f"  · {nombre}: no generó operaciones fuera de muestra.")
            continue
        diarios = combinar_diarios(diarios_list, RIESGO)
        dd, net = dd_net(diarios)
        pf, falsas = pf_y_falsas(rets)
        corr = abs(C.correlacion(diarios, tit_diarios))
        resultados.append({
            "nombre": nombre, "ops": len(trades_all), "net": net, "pf": pf, "dd": dd,
            "falsas": falsas, "corr": corr, "trades": trades_all, "symbols": n_sym,
        })

    # ---- ranking ----
    print("━━━ IDEAS NUEVAS (fuera de muestra, salida genérica) ━━━")
    resultados.sort(key=lambda r: (r["pf"] >= 1.1 and r["net"] > 0, r["net"]), reverse=True)
    for r in resultados:
        marca = "✅" if (r["pf"] >= 1.1 and r["net"] > 0) else "·"
        print(f"  {marca} {r['nombre']:22s}: {r['ops']:4d} oport · neto {r['net']:+.1f}% · PF {r['pf']:.2f} · "
              f"caída −{r['dd']:.1f}% · falsas {r['falsas']:.0f}% · corr titulares {r['corr']:.2f}")
    print()

    # ---- impacto en el fondeo (orientativo) del mejor candidato ----
    buenos = [r for r in resultados if r["pf"] >= 1.1 and r["net"] > 0]
    print("━━━ IMPACTO EN EL FONDEO (orientativo, salida genérica) ━━━")
    if not buenos:
        print("  Ninguna idea nueva muestra ventaja clara fuera de muestra con salida genérica.")
        print("  → El motor actual ya cubre lo que hace falta; no hay una fórmula nueva que agregue valor hoy.")
    else:
        mejor = buenos[0]
        combinado = tit_trades_all + mejor["trades"]
        con = evaluar_trades(combinado, RIESGO, base, meta, dia_lim, tot_lim, piso, freno_frac, cap_total)
        print(f"  Mejor idea: {mejor['nombre']} (corr {mejor['corr']:.2f} con titulares)")
        if base_fondeo and con:
            print(f"  Titulares solos:        {base_fondeo['pct_aprueba']:.0f}% aprueba / {base_fondeo['pct_rompe']:.0f}% rompe")
            print(f"  Titulares + idea nueva: {con['pct_aprueba']:.0f}% aprueba / {con['pct_rompe']:.0f}% rompe")
            da = con["pct_aprueba"] - base_fondeo["pct_aprueba"]
            dr = con["pct_rompe"] - base_fondeo["pct_rompe"]
            print(f"  Cambio: aprobación {da:+.0f} pts · rotura {dr:+.0f} pts")
            if dr > 1:
                print("  ⚠️ Sube la rotura: no conviene sumarla tal cual.")
            elif da <= 1:
                print("  → Mejora chica. No justifica tocar el motor todavía.")
            else:
                print("  → Mejora real sin subir rotura: vale la pena convertirla en estrategia y dejar que la fábrica la optimice.")
    print()

    print("━━━ LIMITACIONES ━━━")
    print("• Salida GENÉRICA fija (2/4 ATR): mide la señal cruda, no su techo. Una buena idea aquí, la fábrica la mejora.")
    print("• Una sola ventana fuera de muestra por símbolo: con pocas operaciones, PF/caída son ruidosos.")
    print("• El impacto en el fondeo es orientativo (mezcla salidas genéricas con las reales de los titulares).")
    print("• El motor YA tiene rebotes, rupturas, cambios de tendencia, volatilidad y clima: esto solo prueba lo que falta.")
    print("• Nada se aplicó. Es un estudio. Nada cambió en Nexaris.")


if __name__ == "__main__":
    main()
