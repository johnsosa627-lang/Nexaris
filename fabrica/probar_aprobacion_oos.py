"""ESTUDIO FUERA DE MUESTRA (SOLO LECTURA): riesgo 0.30 / 0.35 / 0.40% con los 8 titulares reales.

NO toca nada: no cambia titulares, config, riesgo, apalancamiento ni operaciones. No despliega.

Qué hace, y cómo cumple cada condición pedida:
1) SOLO fuera de muestra: reconstruye las operaciones de cada titular corriendo el backtest `desde` el corte
   del examen (`corte_examen_ms`) — el mismo tramo reservado que usa el examen de ingreso. NO usa el tramo
   de selección (dentro de muestra).
2) No selecciona ni ajusta nada con estos resultados: toma los 8 titulares TAL CUAL están en vivo.
3) Simula el tope de 3% de exposición simultánea (riesgo_total_max_pct): junta las operaciones de los 8 en
   una línea de tiempo real (entrada_ts/salida_ts) y, si una nueva operación haría superar el 3% de riesgo
   abierto, NO se abre. Correlación: los titulares ya están filtrados a correlación<0.5 por la liga (no se
   agrega un castigo extra que el sistema real no aplica).
4) Costos incluidos: los retornos vienen del motor, que ya descuenta comisión (0.05%/lado), slippage
   (0.02%, 0.03% en stops) y funding (cada 8h, historia real).
5) Frenos reales: freno gradual del drawdown (taper, piso 0.25) + freno fuerte de examen (margen_freno 0.8:
   no abre nuevas si la caída desde el pico llega al 4.8%) + límite diario 4% + límite total 6% trailing.
6) Mide: % aprueba, % rompe, peor drawdown y días hasta la meta (mediana/promedio).
7) Informa cuántas pruebas (arranques) y las limitaciones estadísticas. Si los datos no alcanzan para una
   conclusión confiable, LO DICE.

Uso en el servidor:
  curl -fsSL <raw-url>/fabrica/probar_aprobacion_oos.py | docker exec -i $(docker ps -q -f name=orangutanjh_fabrica | head -1) python -
"""
import heapq
import json
import os
import statistics
from datetime import datetime, timezone

import numpy as np

from fabrica.config import cargar_config
from fabrica.examen import carpeta_banco, _evaluador
from fabrica.fondeo import taper

DIA_MS = 86_400_000
MAX_ARRANQUES = 800   # tope de arranques rolling, para no tardar de más; si hay más, se saltea parejo.


def _fecha(ms):
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).strftime("%Y-%m-%d")


def reconstruir_oos(cfg, titulares):
    """Para cada titular, re-corre el backtest SOLO en el tramo reservado (desde el corte del examen) y
    devuelve sus operaciones (entrada_ts, salida_ts, retorno neto al riesgo base). Informa qué pudo y qué no."""
    carpeta = carpeta_banco(cfg)
    trades = []         # (entrada_ts, salida_ts, retorno_base)
    detalle = []        # texto por titular
    reconstruidos = 0
    for b in titulares:
        tid = b.get("id")
        ruta = os.path.join(carpeta, f"{tid}.json")
        if not os.path.exists(ruta):
            detalle.append(f"  ✗ {tid} {b.get('simbolo')} {b.get('tf')}: sin ficha en el banco, no se pudo reconstruir")
            continue
        try:
            reg = json.load(open(ruta, encoding="utf-8"))
            simbolo, tf = reg["simbolo"], reg["tf"]
            corte = int(reg["corte_examen_ms"])
            velas, ev = _evaluador(cfg, simbolo, tf)
            ts = velas["ts"].to_numpy()
            inicio = int(np.searchsorted(ts, corte, side="left"))
            res = ev.correr(reg["estrategia"], desde=inicio)
            ops = res.operaciones
            n = len(ops)
            if n == 0:
                detalle.append(f"  • {tid} {simbolo} {tf}: 0 operaciones fuera de muestra")
                reconstruidos += 1
                continue
            ent = ops["entrada_ts"].to_numpy()
            sal = ops["salida_ts"].to_numpy()
            ret = ops["retorno"].to_numpy()
            for i in range(n):
                trades.append((int(ent[i]), int(sal[i]), float(ret[i])))
            span_d = (int(sal.max()) - int(ent.min())) / DIA_MS
            detalle.append(f"  • {tid} {simbolo} {tf}: {n} ops OOS · {span_d:.0f} días ({_fecha(int(ent.min()))}→{_fecha(int(sal.max()))})")
            reconstruidos += 1
        except Exception as e:  # noqa: BLE001
            detalle.append(f"  ✗ {tid} {b.get('simbolo')} {b.get('tf')}: error al reconstruir ({e})")
    trades.sort(key=lambda t: t[0])
    return trades, detalle, reconstruidos


def correr_examen(trades, start_i, rp, base, meta, dia_lim, tot_lim, piso, freno_frac, cap_total):
    """Simula UN examen arrancando en la operación `start_i`, con línea de tiempo real y tope de 3% simultáneo.

    Devuelve (estado, dias, peor_total). estado en {aprobado, roto_dia, roto_total, sin_terminar}.
    """
    factor_r = rp / base if base else 1.0
    equity = 0.0
    pico = 0.0
    peor_total = 0.0
    abiertas = []                 # heap de (salida_ts, aporte_equity) de las operaciones tomadas
    start_ms = trades[start_i][0]
    dia_actual = None
    equity_inicio_dia = 0.0

    def realizar(salida_ts, aporte):
        nonlocal equity, pico, peor_total, dia_actual, equity_inicio_dia
        d = _fecha(salida_ts)
        if d != dia_actual:
            dia_actual = d
            equity_inicio_dia = equity            # referencia del límite diario = equity al empezar el día
        equity += aporte
        # límite diario (pérdida intradía desde el inicio del día)
        if (equity - equity_inicio_dia) <= -dia_lim:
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
        # 1) cerrar todo lo que vence antes de esta apertura
        while abiertas and abiertas[0][0] <= t_open:
            s_ts, aporte = heapq.heappop(abiertas)
            estado = realizar(s_ts, aporte)
            if estado:
                return estado, (s_ts - start_ms) / DIA_MS, peor_total
        # 2) decidir si se abre (frenos + tope 3%)
        caida = pico - equity
        if caida >= freno_frac * tot_lim:         # freno fuerte de examen: no abrir nuevas
            continue
        if (len(abiertas) + 1) * rp > cap_total:  # tope de 3% de riesgo abierto a la vez
            continue
        taper_f = taper(caida, tot_lim, piso)     # freno gradual: achica tamaño según la caída
        aporte = ret * factor_r * taper_f
        heapq.heappush(abiertas, (t_close, aporte))
    # 3) cerrar lo que quede abierto
    while abiertas:
        s_ts, aporte = heapq.heappop(abiertas)
        estado = realizar(s_ts, aporte)
        if estado:
            return estado, (s_ts - start_ms) / DIA_MS, peor_total
    return "sin_terminar", None, peor_total


def evaluar(trades, rp, base, meta, dia_lim, tot_lim, piso, freno_frac, cap_total):
    conteo = {"aprobado": 0, "roto_dia": 0, "roto_total": 0, "sin_terminar": 0}
    peor = 0.0
    dias_ok = []
    n = len(trades)
    paso = max(1, n // MAX_ARRANQUES)             # saltea parejo si hay demasiados arranques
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
        "arranques": arranques, "paso": paso, "conteo": conteo,
        "pct_aprueba": 100.0 * pasa / arranques if arranques else 0.0,
        "pct_rompe": 100.0 * rompe / arranques if arranques else 0.0,
        "pct_sin_terminar": 100.0 * conteo["sin_terminar"] / arranques if arranques else 0.0,
        "peor_total_pct": peor * 100,
        "dias_mediana": statistics.median(dias_ok) if dias_ok else None,
        "dias_promedio": statistics.mean(dias_ok) if dias_ok else None,
        "n_aprueban": pasa,
    }


def _fmt(res):
    dmed = f"{res['dias_mediana']:.0f}" if res["dias_mediana"] is not None else "—"
    dprom = f"{res['dias_promedio']:.0f}" if res["dias_promedio"] is not None else "—"
    return (f"{res['pct_aprueba']:4.0f}% pasa / {res['pct_rompe']:3.0f}% rompe / {res['pct_sin_terminar']:3.0f}% sin terminar  "
            f"· peor caída −{res['peor_total_pct']:.1f}%  · días a meta: mediana {dmed} / prom {dprom}  "
            f"(aprueban {res['n_aprueban']}/{res['arranques']})")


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

    vivo = os.getenv("FABRICA_VIVO") or (cfg.get("datos") or {}).get("vivo") or ""
    ruta = os.path.join(vivo, "estado_liga.json") if vivo else ""
    if not ruta or not os.path.exists(ruta):
        print("⚠️ No encontré el estado en vivo (estado_liga.json). Corré esto en el servidor. No invento datos.")
        return
    estado = json.load(open(ruta, encoding="utf-8"))
    titulares = [b for b in estado.get("bots", {}).values() if b.get("rol") == "titular"]

    print("🎓 ESTUDIO FUERA DE MUESTRA — riesgo 0.30 / 0.35 / 0.40% con los 8 titulares reales · SOLO LECTURA")
    print(f"Reglas: ganar {meta*100:.0f}%, sin perder {dia_lim*100:.0f}%/día ni {tot_lim*100:.0f}% total (trailing).")
    print(f"Frenos reales: taper (piso {piso}) + freno de examen (no abre con caída ≥ {freno_frac*tot_lim*100:.1f}%) "
          f"+ tope {cap_total:.0f}% de riesgo abierto a la vez.")
    print(f"Riesgo base del backtest: {base:.2f}%. Titulares en vivo: {len(titulares)}.")
    print()
    print("Reconstruyendo el tramo FUERA DE MUESTRA de cada titular (desde el corte del examen)...")
    trades, detalle, reconstruidos = reconstruir_oos(cfg, titulares)
    for linea in detalle:
        print(linea)
    print()

    if not trades:
        print("❌ No se pudo reconstruir ninguna operación fuera de muestra. Sin datos para concluir.")
        return

    ent_min = min(t[0] for t in trades)
    sal_max = max(t[1] for t in trades)
    span_dias = (sal_max - ent_min) / DIA_MS
    print(f"Datos fuera de muestra combinados: {len(trades)} operaciones · {span_dias:.0f} días "
          f"({_fecha(ent_min)} → {_fecha(sal_max)}) · {reconstruidos}/{len(titulares)} titulares reconstruidos.")
    print()

    print("── RESULTADOS FUERA DE MUESTRA (arranque rolling en cada operación) ──")
    filas = []
    for rp in (0.30, 0.35, 0.40):
        res = evaluar(trades, rp, base, meta, dia_lim, tot_lim, piso, freno_frac, cap_total)
        filas.append((rp, res))
        print(f"• {rp:.2f}%  →  {_fmt(res)}")
    print()

    # ---- Confiabilidad estadística ----
    arranques = filas[0][1]["arranques"]
    paso = filas[0][1]["paso"]
    max_aprueban = max(r["n_aprueban"] for _, r in filas)
    print("── CONFIABILIDAD / LIMITACIONES ──")
    print(f"• Arranques probados: {arranques} (saltando de a {paso} operaciones).")
    print("• Los arranques se SOLAPAN (comparten operaciones), así que NO son pruebas independientes: "
          "los porcentajes son orientativos, no probabilidades exactas.")
    print(f"• Ventana fuera de muestra: {span_dias:.0f} días en total. Para llegar a +10% hacen falta ~40-60 días, "
          "así que muchos arranques tardíos quedan 'sin terminar' por falta de días, no por fallar.")
    print("• No se modela el reemplazo de titulares ni los cambios de equipo que harían la liga en ese período.")
    print()

    # ---- Veredicto honesto ----
    print("── RECOMENDACIÓN (solo evidencia fuera de muestra) ──")
    datos_flojos = (span_dias < 90) or (max_aprueban < 20)
    if datos_flojos:
        print("⚠️ DATOS INSUFICIENTES PARA UNA CONCLUSIÓN CONFIABLE.")
        print(f"   La ventana fuera de muestra es corta ({span_dias:.0f} días) y/o hay muy pocos arranques que "
              f"aprueban (máximo {max_aprueban}). Con esto NO se puede afirmar que 0.35% o 0.40% sean seguros.")
        print("   Recomendación honesta: NO cambiar el riesgo todavía. Lo prudente es seguir en 0.30% (lo ya "
              "elegido y probado) y juntar más historial fuera de muestra antes de decidir.")
    else:
        # Mejor = menos rompe → más pasa → menos tarda (nunca 'la que más gana').
        def clave(fr):
            r = fr[1]
            d = r["dias_mediana"] if r["dias_mediana"] is not None else 1e9
            return (round(r["pct_rompe"], 1), -round(r["pct_aprueba"], 1), d)
        rp_mejor, res_mejor = min(filas, key=clave)
        print(f"Mejor fuera de muestra (menos rompe → más pasa → menos tarda): riesgo {rp_mejor:.2f}%")
        print(f"   {_fmt(res_mejor)}")
        if res_mejor["pct_rompe"] == 0 and abs(rp_mejor - 0.30) < 0.001:
            print("   Coincide con lo que ya tenés puesto (0.30%): no hay motivo fuera de muestra para subirlo.")
        elif res_mejor["pct_rompe"] == 0:
            print(f"   Fuera de muestra, {rp_mejor:.2f}% no rompe y mejora el tiempo. Sería un cambio defendible, "
                  "pero decidilo con la regla de consistencia de HyroTrader confirmada.")
        else:
            print("   Ningún nivel queda limpio sin romper: no conviene subir el riesgo.")
    print("\n(Datos pasados fuera de muestra; no garantizan el futuro. Nada de esto se aplicó: es solo un estudio.)")


if __name__ == "__main__":
    main()
