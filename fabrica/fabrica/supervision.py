"""Informe de INTELIGENCIA Y SUPERVISIÓN de NEXARIS — estrictamente READ-ONLY.

Solo LEE (estado en vivo + datos históricos) y arma un informe para decidir mejor. NO abre/cierra/modifica
operaciones, NO cambia estrategias, parámetros, filtros ni riesgo, NO instala ni activa nada. Es una corrida
y termina.

Cuida: (5) nada de información futura para DETECTAR (los rangos se miden con velas anteriores); las frecuencias
históricas sí miran las velas siguientes para ETIQUETAR el resultado, que es correcto para una estadística.
(6) muestra nº de operaciones/velas y período en cada estadística. (7) separa REAL / HISTÓRICO / ESTIMACIÓN.
(8) si faltan datos, lo dice; no inventa.

Uso en el servidor (manual):
    python -m fabrica.supervision
"""
import json
import logging
import os
from typing import Optional

import numpy as np
import pandas as pd

from . import indicadores as ind

log = logging.getLogger("fabrica")

RANGO_N = 20          # velas del rango para medir rupturas (Donchian)
FUTURO_M = 10         # velas siguientes para etiquetar si la ruptura fue real o falsa
TF_MERCADO = "4h"     # temporalidad para leer el mercado (igual que el clima)


def _estado(cfg) -> Optional[dict]:
    vivo = os.getenv("FABRICA_VIVO") or cfg["datos"].get("vivo") or ""
    ruta = os.path.join(vivo, "estado_liga.json") if vivo else ""
    if not ruta or not os.path.exists(ruta):
        return None
    return json.load(open(ruta, encoding="utf-8"))


def _velas(cfg, simbolo, tf):
    from .datos import cargar_velas
    return cargar_velas(cfg["datos"]["carpeta"], simbolo, tf)


def _precio_aprox(cfg, simbolo, tf="15m"):
    """Precio actual APROXIMADO: cierre de la última vela guardada (el bot tiene el exacto)."""
    v = _velas(cfg, simbolo, tf)
    if v.empty:
        v = _velas(cfg, simbolo, TF_MERCADO)
    return (float(v["close"].iloc[-1]), int(v["ts"].iloc[-1])) if not v.empty else (None, None)


# ------------------------------------------------------------------ 1) presión del mercado (BTC)
def presion_mercado(cfg) -> dict:
    """Estado ACTUAL del mercado (BTC 4h): clima, compresión de volatilidad y fuerza de tendencia. Descriptivo,
    sin mirar el futuro. NO predice dirección."""
    from .clima import clima_actual
    from .datos import SIMBOLO_LIDER
    v = _velas(cfg, SIMBOLO_LIDER, TF_MERCADO)
    if len(v) < 220:
        return {"error": "faltan velas de BTC 4h para medir la presión"}
    cc = cfg.get("clima") or {}
    sup, med, inf = ind.bollinger(v["close"], 20, 2.0)
    ancho = ((sup - inf) / v["close"]).to_numpy()
    ancho_hoy = ancho[-1]
    # percentil del ancho de hoy contra su propia historia (bajo = comprimido = suele preceder un movimiento)
    hist = ancho[~np.isnan(ancho)]
    pct_ancho = float((hist < ancho_hoy).mean() * 100) if len(hist) else float("nan")
    adx, _, _ = ind.adx(v["high"], v["low"], v["close"], 14)
    adx_hoy = float(adx.iloc[-1])
    # posición del precio dentro del rango de las últimas N velas (0 = piso, 100 = techo)
    alto = float(v["high"].iloc[-RANGO_N:].max()); bajo = float(v["low"].iloc[-RANGO_N:].min())
    pos = float((v["close"].iloc[-1] - bajo) / (alto - bajo) * 100) if alto > bajo else float("nan")
    return {
        "clima": clima_actual(v, int(v["ts"].iloc[-1]) + 1, cc.get("adx_min", 20), cc.get("ema", 200)),
        "ancho_bollinger_pct": pct_ancho, "adx": adx_hoy, "pos_en_rango": pos,
        "velas": int(len(v)), "desde": pd.Timestamp(int(v["ts"].iloc[0]), unit="ms").strftime("%Y-%m-%d"),
    }


# ------------------------------------------------------------------ 2) rupturas: reales vs falsas (histórico)
def rupturas_historicas(cfg, simbolo, tf=TF_MERCADO) -> dict:
    """Frecuencia histórica de rupturas REALES vs FALSAS. Detección sin futuro (rango con velas anteriores);
    el resultado se etiqueta mirando las `FUTURO_M` velas siguientes (correcto para una estadística)."""
    v = _velas(cfg, simbolo, tf)
    if len(v) < RANGO_N + FUTURO_M + 50:
        return {"error": f"faltan velas de {simbolo} {tf}"}
    h, l, c = v["high"].to_numpy(), v["low"].to_numpy(), v["close"].to_numpy()
    techo = pd.Series(h).rolling(RANGO_N).max().shift(1).to_numpy()   # máx de las N ANTERIORES (sin futuro)
    piso = pd.Series(l).rolling(RANGO_N).min().shift(1).to_numpy()
    atr = ind.atr(v["high"], v["low"], v["close"], 14).to_numpy()
    reales = falsas = 0
    for i in range(RANGO_N, len(v) - FUTURO_M):
        if np.isnan(techo[i]) or np.isnan(atr[i]) or atr[i] <= 0:
            continue
        for nivel, signo in ((techo[i], 1), (piso[i], -1)):
            rompe = (c[i] > nivel and c[i - 1] <= techo[i - 1]) if signo == 1 else (c[i] < nivel and c[i - 1] >= piso[i - 1])
            if not rompe:
                continue
            # real: en las FUTURO_M velas llega a +1 ATR a favor ANTES de volver 0.5 ATR en contra del nivel
            exito = nivel + signo * atr[i]
            vuelta = nivel - signo * 0.5 * atr[i]
            resultado = None
            for j in range(i + 1, i + 1 + FUTURO_M):
                if (h[j] >= exito if signo == 1 else l[j] <= exito):
                    resultado = "real"; break
                if (l[j] <= vuelta if signo == 1 else h[j] >= vuelta):
                    resultado = "falsa"; break
            if resultado == "real":
                reales += 1
            elif resultado == "falsa":
                falsas += 1
    total = reales + falsas
    return {"reales": reales, "falsas": falsas, "total": total,
            "pct_reales": (100.0 * reales / total) if total else float("nan"),
            "velas": int(len(v)), "desde": pd.Timestamp(int(v["ts"].iloc[0]), unit="ms").strftime("%Y-%m-%d"),
            "definicion": f"ruptura del rango de {RANGO_N} velas; real = llega a +1 ATR antes de volver 0.5 ATR, en {FUTURO_M} velas"}


# ------------------------------------------------------------------ 4) exposición y correlación de lo abierto
def _retornos_diarios_velas(v) -> pd.Series:
    s = v.copy()
    s["dia"] = pd.to_datetime(s["ts"], unit="ms", utc=True).dt.strftime("%Y-%m-%d")
    cierre = s.groupby("dia")["close"].last()
    return cierre.pct_change().dropna()


def exposicion(cfg, estado) -> dict:
    titulares = [b for b in estado.get("bots", {}).values() if b.get("rol") == "titular"]
    abiertas = [b for b in titulares if b.get("posicion")]
    equity = float(estado.get("cuenta", {}).get("equity") or 0.0)
    riesgo_abierto = sum(float(b["posicion"].get("riesgo_usdt") or 0.0) for b in abiertas)
    largas = sum(1 for b in abiertas if b["posicion"].get("lado") == 1)
    cortas = sum(1 for b in abiertas if b["posicion"].get("lado") == -1)
    corr = None
    if len(abiertas) == 2:
        va = _velas(cfg, abiertas[0]["simbolo"], "1h"); vb = _velas(cfg, abiertas[1]["simbolo"], "1h")
        if not va.empty and not vb.empty:
            ra, rb = _retornos_diarios_velas(va), _retornos_diarios_velas(vb)
            junto = pd.concat([ra, rb], axis=1).dropna()
            if len(junto) >= 20:
                corr = float(junto.corr().iloc[0, 1])
    return {"abiertas": len(abiertas), "largas": largas, "cortas": cortas, "equity": equity,
            "riesgo_abierto_usdt": riesgo_abierto,
            "riesgo_abierto_pct": (100.0 * riesgo_abierto / equity) if equity else float("nan"),
            "correlacion": corr, "monedas": [b["simbolo"].split("/")[0] for b in abiertas]}


# ------------------------------------------------------------------ 5) foto de riesgo de cada posición abierta
def posiciones(cfg, estado) -> list:
    out = []
    for b in estado.get("bots", {}).values():
        p = b.get("posicion")
        if not (b.get("rol") == "titular" and p):
            continue
        precio, ts = _precio_aprox(cfg, b["simbolo"])
        lado = p.get("lado", 1)
        entrada = float(p.get("entrada") or 0.0)
        riesgo = float(p.get("riesgo_usdt") or 0.0)
        stop = float(p.get("stop") or 0.0)
        flot = ((precio - entrada) * float(p.get("cantidad") or 0.0) * lado) if precio else None
        dist_stop = (abs(precio - stop) / precio * 100) if (precio and stop) else None
        out.append({"id": b["id"], "moneda": b["simbolo"].split("/")[0], "tf": b["tf"],
                    "lado": "LONG" if lado == 1 else "SHORT", "entrada": entrada, "precio_aprox": precio,
                    "stop": stop, "riesgo_usdt": riesgo, "flotante_usdt": flot, "dist_stop_pct": dist_stop})
    return out


# ------------------------------------------------------------------ 3) titulares uno por uno + 6) vivo vs bt
def titulares(cfg, estado) -> list:
    from .estrategia import describir
    from . import cuenta as C
    out = []
    for b in estado.get("bots", {}).values():
        if b.get("rol") != "titular":
            continue
        trades = b.get("trades") or []
        rs = [float(t["r"]) for t in trades]
        rbt = [float(x) for x in (b.get("r_backtest") or [])]
        z = C.z_contra_backtest([t.get("retorno", t["r"]) for t in trades], [x * (float((cfg.get("fondeo") or {}).get("riesgo_pct") or 1) / 100) for x in rbt]) if rs and rbt else 0.0
        out.append({
            "id": b["id"], "mercado": f"{b['simbolo'].split('/')[0]} {b['tf']}",
            "desc": describir(b["estrategia"]).split("\n")[0][:90],
            "por_clima": {k: {"n": vv["n"], "r": round(vv["r"], 3)} for k, vv in (b.get("por_clima") or {}).items()},
            "vivo_ops": len(rs), "vivo_ganadas": sum(1 for r in rs if r > 0),
            "vivo_r_prom": round(sum(rs) / len(rs), 3) if rs else None,
            "bt_r_prom": round(sum(rbt) / len(rbt), 3) if rbt else None,
            "bt_ops": len(rbt), "z_vivo_vs_bt": round(z, 2),
        })
    return out


# ------------------------------------------------------------------ escenarios (histórico por clima)
def escenarios(cfg, estado) -> dict:
    climas = {"lateral": "sigue lateral", "alcista": "rompe al alza", "bajista": "rompe a la baja"}
    res = {}
    tits = [b for b in estado.get("bots", {}).values() if b.get("rol") == "titular"]
    for clima, _ in climas.items():
        ganan, pierden, sin_datos, r_tot, n_tot = [], [], [], 0.0, 0
        for b in tits:
            pc = (b.get("por_clima") or {}).get(clima)
            m = b["simbolo"].split("/")[0]
            if not pc or pc.get("n", 0) < 10:
                sin_datos.append(m)
            elif pc["r"] > 0:
                ganan.append((m, pc["r"], pc["n"])); r_tot += pc["r"] * pc["n"]; n_tot += pc["n"]
            else:
                pierden.append((m, pc["r"], pc["n"])); r_tot += pc["r"] * pc["n"]; n_tot += pc["n"]
        res[clima] = {"ganan": ganan, "pierden": pierden, "sin_datos": sin_datos,
                      "r_prom_ponderado": round(r_tot / n_tot, 3) if n_tot else None, "n": n_tot}
    return res


def texto(cfg) -> str:
    estado = _estado(cfg)
    L = ["🧠 INFORME DE INTELIGENCIA — NEXARIS (READ-ONLY, no toca nada en vivo)",
         f"Fecha del análisis: {pd.Timestamp.utcnow().strftime('%Y-%m-%d %H:%M UTC')}"]
    if estado is None:
        return "\n".join(L + ["", "⚠️ No encontré el estado en vivo (FABRICA_VIVO). No invento datos."])

    # --- A) REAL: foto de la cuenta y las posiciones
    f = cfg.get("fondeo") or {}
    cta = estado.get("cuenta", {})
    eq, pico = float(cta.get("equity") or 0), float(cta.get("pico") or 0)
    dd = (pico - eq) / pico * 100 if pico else 0
    L += ["", "━━━ 📊 REAL — cuenta y riesgo (ahora) ━━━",
          f"Equity: {eq:.2f} USDT · pico {pico:.2f} · drawdown desde el pico: {dd:.2f}%"]
    exp = exposicion(cfg, estado)
    L.append(f"Riesgo abierto: {exp['riesgo_abierto_usdt']:.2f} USDT ({exp['riesgo_abierto_pct']:.2f}% del equity) · "
             f"{exp['largas']} largas / {exp['cortas']} cortas")
    if exp["correlacion"] is not None:
        sesgo = "misma dirección (apuesta concentrada)" if exp["largas"] == 0 or exp["cortas"] == 0 else "direcciones mixtas"
        L.append(f"Las 2 abiertas ({', '.join(exp['monedas'])}): {sesgo} · correlación entre esas monedas: {exp['correlacion']:+.2f} "
                 f"({'alta → exposición concentrada' if abs(exp['correlacion']) >= 0.6 else 'moderada/baja'})")
    for p in posiciones(cfg, estado):
        flot = f"{p['flotante_usdt']:+.2f} USDT" if p["flotante_usdt"] is not None else "s/d"
        ds = f"{p['dist_stop_pct']:.2f}%" if p["dist_stop_pct"] is not None else "s/d"
        L.append(f"  • {p['id']} {p['moneda']} {p['tf']} {p['lado']}: entrada {p['entrada']:.6g} · precio≈{p['precio_aprox']:.6g} · "
                 f"flotante {flot} (ESTIMACIÓN) · stop a {ds} · arriesga {p['riesgo_usdt']:.2f}")
    L.append("Funding: lo cobra el exchange y ya está incluido en los costes del backtest; no se trackea por posición en el estado.")

    # --- B) estado del mercado (presión) + rupturas históricas
    L += ["", "━━━ 🧭 MERCADO — presión actual (descriptivo, NO predice dirección) ━━━"]
    pm = presion_mercado(cfg)
    if "error" in pm:
        L.append(f"⚠️ {pm['error']}")
    else:
        comp = "comprimido (suele preceder un movimiento)" if pm["ancho_bollinger_pct"] < 25 else \
               "expandido (ya hay movimiento)" if pm["ancho_bollinger_pct"] > 75 else "normal"
        tend = "sin tendencia (lateral)" if pm["adx"] < 20 else "tendencia en formación/fuerte"
        L.append(f"Clima BTC 4h: {pm['clima']} · volatilidad: {comp} (ancho de Bollinger en percentil {pm['ancho_bollinger_pct']:.0f}) · "
                 f"ADX {pm['adx']:.0f} → {tend}")
        L.append(f"Precio dentro del rango de {RANGO_N} velas: {pm['pos_en_rango']:.0f}% (0=piso, 100=techo)")
        L.append(f"[muestra: {pm['velas']} velas desde {pm['desde']}]")
    L += ["", "━━━ 🎯 HISTÓRICO — ¿las rupturas suelen ser reales o falsas? ━━━"]
    from .datos import SIMBOLO_LIDER
    rh = rupturas_historicas(cfg, SIMBOLO_LIDER, TF_MERCADO)
    if "error" in rh:
        L.append(f"⚠️ {rh['error']}")
    else:
        L.append(f"BTC {TF_MERCADO}: de {rh['total']} rupturas, {rh['pct_reales']:.0f}% fueron REALES "
                 f"({rh['reales']} reales / {rh['falsas']} falsas).")
        L.append(f"  Definición: {rh['definicion']}")
        L.append(f"  [muestra: {rh['total']} rupturas · {rh['velas']} velas desde {rh['desde']}]")

    # --- C) escenarios (histórico por clima)
    L += ["", "━━━ 🔮 3 ESCENARIOS — comportamiento HISTÓRICO de los titulares por clima ━━━",
          "(NO es una predicción de qué va a pasar; es cómo rindieron nuestras estrategias en cada clima.)"]
    nombres = {"lateral": "SIGUE LATERAL", "alcista": "ROMPE AL ALZA", "bajista": "ROMPE A LA BAJA"}
    esc = escenarios(cfg, estado)
    for clima, e in esc.items():
        r = f"{e['r_prom_ponderado']:+.3f}R promedio" if e["r_prom_ponderado"] is not None else "sin datos suficientes"
        L.append(f"• {nombres[clima]}: {len(e['ganan'])} titulares ganan / {len(e['pierden'])} pierden en este clima → {r}")
        if e["pierden"]:
            L.append(f"    el filtro frenaría: {', '.join(m for m, _, _ in e['pierden'])}")
        if e["sin_datos"]:
            L.append(f"    sin datos suficientes (≥10 ops): {', '.join(e['sin_datos'])}")
        if e["n"]:
            L.append(f"    [muestra: {e['n']} operaciones de backtest en este clima]")

    # --- D) los 8 titulares, uno por uno
    L += ["", "━━━ 🤖 LOS TITULARES, UNO POR UNO (real vivo vs backtest) ━━━"]
    for t in titulares(cfg, estado):
        clima_txt = " · ".join(f"{k}:{v['r']:+.2f}R({v['n']})" for k, v in t["por_clima"].items()) or "s/d"
        vivo = f"{t['vivo_ops']} ops, {t['vivo_ganadas']} ganadas, {t['vivo_r_prom']:+.3f}R" if t["vivo_ops"] else "sin operaciones en vivo todavía"
        L.append(f"• {t['id']} ({t['mercado']}): {t['desc']}")
        L.append(f"    por clima: {clima_txt}")
        L.append(f"    vivo: {vivo} · backtest: {t['bt_r_prom']}R ({t['bt_ops']} ops)"
                 + (f" · desvío vivo vs bt: z={t['z_vivo_vs_bt']}" if t["vivo_ops"] >= 5 else " · (muestra chica, sin conclusión)"))

    L += ["", "━━━ 📝 CONCLUSIONES ━━━"]
    L += _conclusiones(pm, rh, exp, esc)
    L.append("")
    L.append("Separación: 📊 REAL = estado ahora · 🎯/🔮 HISTÓRICO = datos pasados · ESTIMACIÓN = aproximado.")
    L.append("Esto NO predice el futuro ni es una orden de operar. Es un tablero para decidir mejor. READ-ONLY.")
    return "\n".join(L)


def _conclusiones(pm, rh, exp, esc) -> list:
    c = []
    if "error" not in pm:
        if pm["ancho_bollinger_pct"] < 25 and pm["adx"] < 20:
            c.append("• El mercado está LATERAL y COMPRIMIDO: históricamente suele preceder un movimiento, pero NO se sabe la dirección.")
        elif pm["adx"] >= 25:
            c.append(f"• Hay TENDENCIA (ADX {pm['adx']:.0f}): el clima es {pm['clima']}; los titulares de ese clima son los que mandan.")
        else:
            c.append(f"• Mercado sin señales fuertes de cambio (clima {pm['clima']}).")
    if "error" not in rh and not np.isnan(rh["pct_reales"]):
        c.append(f"• En BTC, solo el {rh['pct_reales']:.0f}% de las rupturas fueron reales → conviene desconfiar de las rupturas (el sistema ya usa stops y confirmación).")
    if exp.get("correlacion") is not None and abs(exp["correlacion"]) >= 0.6 and (exp["largas"] == 0 or exp["cortas"] == 0):
        c.append(f"• OJO: las 2 posiciones abiertas están en la MISMA dirección y en monedas correlacionadas ({exp['correlacion']:+.2f}) → exposición concentrada. Riesgo abierto {exp['riesgo_abierto_pct']:.1f}% (tope 3%).")
    elif exp.get("abiertas"):
        c.append(f"• Exposición abierta {exp['riesgo_abierto_pct']:.1f}% del equity (tope 3%), {exp['largas']} largas / {exp['cortas']} cortas: dentro de lo normal.")
    mejor = max(esc.items(), key=lambda kv: kv[1]["r_prom_ponderado"] if kv[1]["r_prom_ponderado"] is not None else -9)
    peor = min(esc.items(), key=lambda kv: kv[1]["r_prom_ponderado"] if kv[1]["r_prom_ponderado"] is not None else 9)
    if mejor[1]["r_prom_ponderado"] is not None:
        c.append(f"• Históricamente, los titulares rinden MEJOR si el mercado va '{mejor[0]}' ({mejor[1]['r_prom_ponderado']:+.3f}R) y peor en '{peor[0]}' ({peor[1]['r_prom_ponderado']:+.3f}R).")
    return c or ["• Sin conclusiones automáticas (faltan datos)."]


def main():
    from .config import cargar_config
    print(texto(cargar_config()))


if __name__ == "__main__":
    main()
