"""ESTUDIO (SOLO LECTURA): cómo acelerar la aprobación del desafío HyroTrader 5.000 USDT.

NO toca nada: no cambia titulares, config, riesgo, apalancamiento ni operaciones. No despliega.
Solo lee el banco de estrategias (historial) y la config, simula, e imprime una comparación.

Compara dos palancas, con las MISMAS reglas reales del examen (meta, pérdida diaria, drawdown total
trailing) y con el freno gradual del drawdown prendido, arrancando en CADA día posible (rolling):

  A) Subir el riesgo por operación: 0.30% vs 0.35% vs 0.40% (equipo actual de 8).
  B) Más oportunidades SIN subir riesgo: equipo de 8 vs 10 vs 12, todos a 0.30%.

Para cada escenario mide: % que PASA, % que ROMPE (perder la entrada), peor día, peor caída total, y
CUÁNTOS DÍAS tarda en llegar a la meta (mediana y promedio de los arranques que aprueban).

Además revisa la CONSISTENCIA / distribución de ganancias: qué parte del total vino del mejor día
(muchas prop firms piden que ningún día sea una tajada demasiado grande del total). El % exacto de
HyroTrader hay que confirmarlo; acá se muestran los datos para poder chequearlo.

Reutiliza el motor real del sistema (fabrica.probar_examen), no inventa reglas.

Uso en el servidor:
    curl -fsSL <raw-url>/fabrica/probar_aprobacion.py | docker exec -i $(docker ps -q -f name=orangutanjh_fabrica | head -1) python -
"""
import statistics

from fabrica.config import cargar_config
from fabrica.examen import banco
from fabrica.probar_examen import serie_combinada, _variedad
from fabrica.fondeo import taper


def simular_detalle(dias, meta_pct, dia_pct, total_pct, factor_base=1.0, taper_piso=1.0, desde=0):
    """Como fabrica.probar_examen.simular pero además cuenta los días hasta la meta y la tajada del mejor día.

    Devuelve (estado, info). info incluye: dias (hasta terminar), mejor_dia_share (% del total que aportó el
    mejor día, solo si aprobó), peor_dia, peor_total (fracciones positivas), equity.
    """
    equity = 0.0
    pico = 0.0
    meta = meta_pct / 100.0
    lim_total = total_pct / 100.0
    peor_dia = 0.0
    peor_total = 0.0
    rets = []
    n = 0
    for _, ret in dias[desde:]:
        factor = factor_base * taper(pico - equity, lim_total, taper_piso)
        r = ret * factor
        equity += r
        n += 1
        rets.append(r)
        if r < 0:
            peor_dia = max(peor_dia, -r)
        if -r >= dia_pct / 100.0:
            return "roto_dia", {"dias": n, "mejor_dia_share": 0.0, "peor_dia": max(peor_dia, -r),
                                "peor_total": peor_total, "equity": equity}
        pico = max(pico, equity)
        peor_total = max(peor_total, pico - equity)
        if (pico - equity) >= lim_total:
            return "roto_total", {"dias": n, "mejor_dia_share": 0.0, "peor_dia": peor_dia,
                                  "peor_total": pico - equity, "equity": equity}
        if equity >= meta:
            mejor = max(rets) if rets else 0.0
            share = (mejor / equity * 100.0) if equity > 0 else 0.0
            return "aprobado", {"dias": n, "mejor_dia_share": share, "peor_dia": peor_dia,
                                "peor_total": peor_total, "equity": equity}
    return "sin_terminar", {"dias": n, "mejor_dia_share": 0.0, "peor_dia": peor_dia,
                            "peor_total": peor_total, "equity": equity}


def evaluar(dias, meta, dia, total, factor_base, taper_piso):
    """Corre el examen arrancando en cada día y resume pasa/rompe, lo peor y el tiempo hasta la meta."""
    conteo = {"aprobado": 0, "roto_dia": 0, "roto_total": 0, "sin_terminar": 0}
    peor_dia = peor_total = 0.0
    dias_aprob = []
    shares = []
    arranques = max(1, len(dias))
    for i in range(arranques):
        estado, info = simular_detalle(dias, meta, dia, total, factor_base, taper_piso, desde=i)
        conteo[estado] += 1
        peor_dia = max(peor_dia, info["peor_dia"])
        peor_total = max(peor_total, info["peor_total"])
        if estado == "aprobado":
            dias_aprob.append(info["dias"])
            shares.append(info["mejor_dia_share"])
    pasa = conteo["aprobado"]
    rompe = conteo["roto_dia"] + conteo["roto_total"]
    return {
        "arranques": arranques,
        "pct_aprueba": 100.0 * pasa / arranques,
        "pct_rompe": 100.0 * rompe / arranques,
        "peor_dia_pct": peor_dia * 100,
        "peor_total_pct": peor_total * 100,
        "dias_mediana": (statistics.median(dias_aprob) if dias_aprob else None),
        "dias_promedio": (statistics.mean(dias_aprob) if dias_aprob else None),
        "share_mediana": (statistics.median(shares) if shares else None),
        "share_peor": (max(shares) if shares else None),
    }


def _fmt(res):
    dmed = f"{res['dias_mediana']:.0f}" if res["dias_mediana"] is not None else "—"
    dprom = f"{res['dias_promedio']:.0f}" if res["dias_promedio"] is not None else "—"
    return (f"{res['pct_aprueba']:4.0f}% pasa / {res['pct_rompe']:3.0f}% rompe  "
            f"(peor día −{res['peor_dia_pct']:.1f}% / peor total −{res['peor_total_pct']:.1f}%)  "
            f"· días a meta: mediana {dmed} / prom {dprom}")


def _mejor(filas):
    """Mejor = primero el que MENOS rompe, después el que MÁS pasa, después el que MENOS días tarda.
    Para un examen pago, no perder la entrada importa más que llegar rápido."""
    def clave(fr):
        r = fr[1]
        dias = r["dias_mediana"] if r["dias_mediana"] is not None else 1e9
        return (round(r["pct_rompe"], 1), -round(r["pct_aprueba"], 1), dias)
    return min(filas, key=clave)


def main():
    cfg = cargar_config()
    f = cfg.get("fondeo") or {}
    meta = float(f.get("meta_pct", 10.0))
    dia = float(f.get("perdida_dia_pct", 4.0))
    total = float(f.get("perdida_total_pct", 6.0))
    piso = float(f.get("taper_piso", 0.25))
    empresa, fase = f.get("empresa", "HyroTrader"), f.get("fase", "1 paso")
    base = float((cfg.get("riesgo") or {}).get("riesgo_por_operacion_pct", 1.0))
    n_actual = int((cfg.get("liga") or {}).get("max_titulares", 8))

    registros = [r for r in banco(cfg) if r.get("retornos_diarios")]
    if not registros:
        print("🎓 No hay estrategias en el banco con historial para probar todavía.")
        return

    print(f"🎓 ESTUDIO DE APROBACIÓN — {empresa} ({fase}) · SOLO LECTURA, no cambia nada")
    print(f"Reglas: ganar {meta:.0f}%, sin perder {dia:.0f}%/día ni {total:.0f}% total (trailing). "
          f"Freno gradual del drawdown 🛡️ prendido (piso {piso}).")
    print(f"Riesgo por operación normal (base): {base:.1f}%. Equipo actual: {n_actual} titulares.")
    print(f"Historial del banco: {len(registros)} estrategias con retornos diarios.")
    print("(Aproximación honesta: suma retornos diarios del equipo; no modela el tope de 3% abierto a la vez.)")
    print()

    # ---- PALANCA A: subir el riesgo (equipo actual de n_actual) ----
    equipo_actual = _variedad(registros, n_actual)
    dias_actual = serie_combinada(equipo_actual)
    print(f"── PALANCA A · subir el riesgo (equipo de {n_actual}, {len(dias_actual)} días de historial) ──")
    filas_riesgo = []
    for rp in (0.30, 0.35, 0.40):
        res = evaluar(dias_actual, meta, dia, total, factor_base=rp / base, taper_piso=piso)
        filas_riesgo.append((f"riesgo {rp:.2f}%", res))
        print(f"• {rp:.2f}%  →  {_fmt(res)}")
    print()

    # ---- PALANCA B: más oportunidades SIN subir el riesgo (riesgo fijo 0.30%) ----
    print("── PALANCA B · más oportunidades SIN subir riesgo (todos a 0.30%) ──")
    filas_equipo = []
    for n in (8, 10, 12):
        equipo = _variedad(registros, n)
        dias_n = serie_combinada(equipo)
        res = evaluar(dias_n, meta, dia, total, factor_base=0.30 / base, taper_piso=piso)
        filas_equipo.append((f"equipo {n} @ 0.30%", res))
        print(f"• {n:2d} titulares ({len(dias_n)} días)  →  {_fmt(res)}")
    print()

    # ---- CONSISTENCIA / distribución de ganancias ----
    print("── CONSISTENCIA / distribución de ganancias ──")
    print("Cuánto aportó el MEJOR día al total, en los arranques que aprueban (equipo actual, 0.30%):")
    res_cons = evaluar(dias_actual, meta, dia, total, factor_base=0.30 / base, taper_piso=piso)
    if res_cons["share_mediana"] is not None:
        print(f"• mejor día = {res_cons['share_mediana']:.0f}% del total (mediana) · "
              f"{res_cons['share_peor']:.0f}% en el peor caso.")
        print("  Cuanto más bajo, mejor (más repartido). El tope exacto de HyroTrader hay que CONFIRMARLO; "
              "con este dato se puede chequear si lo cumpliríamos.")
    else:
        print("• No hay arranques que aprueben para medir la distribución.")
    print("Nota: el REPARTO 80/20 (o el que sea) de HyroTrader es sobre las GANANCIAS ya fondeado; "
          "no cambia la probabilidad de aprobar, solo cuánto cobrás después.")
    print()

    # ---- RECOMENDACIÓN basada en evidencia ----
    print("── RECOMENDACIÓN (evidencia, no promesas) ──")
    mejor_riesgo = _mejor(filas_riesgo)
    mejor_equipo = _mejor(filas_equipo)
    print(f"Mejor por riesgo:  {mejor_riesgo[0]}  →  {_fmt(mejor_riesgo[1])}")
    print(f"Mejor por equipo:  {mejor_equipo[0]}  →  {_fmt(mejor_equipo[1])}")
    todas = filas_riesgo + filas_equipo
    ganador = _mejor(todas)
    print(f"\n👉 Mejor escenario global (menos rompe → más pasa → menos tarda): {ganador[0]}")
    print(f"   {_fmt(ganador[1])}")
    r = ganador[1]
    if r["pct_rompe"] == 0:
        print("   NUNCA rompe en el historial. Es el camino más seguro para no perder la entrada.")
    elif r["pct_rompe"] <= 10:
        print(f"   Rompe poco ({r['pct_rompe']:.0f}%), pero conviene pensarlo: romper = perder la evaluación.")
    else:
        print(f"   Rompe bastante ({r['pct_rompe']:.0f}%). NO conviene: el riesgo de perder la entrada es alto.")
    print("\n(Datos pasados; no garantizan el futuro. Nada de esto se aplicó: es solo un estudio.)")


if __name__ == "__main__":
    main()
