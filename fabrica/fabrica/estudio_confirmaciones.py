"""¿Los filtros de las estrategias están descartando operaciones que en realidad ganan? READ-ONLY: no toca
nada en vivo, no cambia parámetros, no opera. Es una corrida de análisis y termina.

Pregunta concreta (la de John): el bot entra solo cuando el disparador Y TODOS los filtros coinciden. ¿Y si
alcanzara con "dos señales fuertes" (el disparador + al menos un filtro), sin exigir que coincidan todos?
¿Opera más seguido? ¿Y esas operaciones de más SUMAN o RESTAN plata, ya con comisiones y deslizamiento?

Compara, en el examen de fondeo, tres formas de entrar (mismos titulares, mismo riesgo, mismos stops, mismos
límites de seguridad; solo cambia la regla de ENTRADA):
  • actual   — disparador Y todos los filtros (lo de hoy).
  • conf_2    — disparador + al menos 1 filtro (dos confirmaciones; relaja "todos los filtros" a "alguno").
  • conf_1    — solo el disparador (sin filtros).

Para cada una, DENTRO y FUERA de muestra (split temporal 70/30, el 30% final NO se usa para elegir nada):
operaciones, operaciones por día, rentabilidad NETA (con comisiones, deslizamiento y funding), drawdown,
% de exámenes que PASA, % que ROMPE un límite y profit factor. La decisión se mira FUERA de muestra: relajar
sirve solo si opera MÁS y la neta fuera de muestra NO empeora (y no sube el % que rompe).

Reutiliza exactamente el motor y los supuestos de `probar_mejoras` (mismos costos y misma simulación del
examen), así la comparación es justa. Lo único que cambia entre variantes es la regla de entrada.

Uso en el servidor:
    python -m fabrica.estudio_confirmaciones
"""
import logging
from typing import Optional

import pandas as pd

from .probar_mejoras import OOS_FRAC, _metricas, _serie_diaria, _trades_de_titular

log = logging.getLogger("fabrica")

VARIANTES = [
    ("actual", None),   # disparador Y todos los filtros (None = sin tocar la estrategia)
    ("conf_2", 2),      # disparador + al menos 1 filtro
    ("conf_1", 1),      # solo el disparador
]


def _bot_con_conf(bot: dict, conf: Optional[int]) -> dict:
    """Copia del titular con la regla de entrada relajada (`confirmaciones`). Si conf es None, sin cambios."""
    if not conf:
        return bot
    b = dict(bot)
    b["estrategia"] = {**bot["estrategia"], "confirmaciones": int(conf)}
    return b


def _n_filtros(bot: dict) -> int:
    reglas = (bot.get("estrategia") or {}).get("reglas") or []
    return max(0, len(reglas) - 1)


def _analisis_clima(cfg, titulares, riesgo_frac: float) -> Optional[dict]:
    """Mide el OTRO filtro conservador: el portón de clima (`no_gana_en_este_clima`), que FRENA a un bot en
    los climas donde su historia pierde. Pregunta honesta: las operaciones que ese portón bloquea FUERA de
    muestra, ¿ganan o pierden? Método espejo del portón: con el 70% de cada titular se marcan los climas
    con media R ≤ 0 (con suficientes operaciones); después se mira la R neta de las operaciones del 30% final
    que caen en esos climas 'malos'. Si es claramente positiva, el portón deja pasar ganancia (demasiado
    conservador); si es ≤ 0, está evitando pérdidas (hace su trabajo). No aplica el portón, solo lo mide."""
    from .clima import clima_en
    from .probar_mejoras import _clima_serie
    clima_data = _clima_serie(cfg)
    if clima_data is None:
        return None
    min_ops = int((cfg.get("clima") or {}).get("min_ops_pruebas", 20))
    bloq_ops = bloq_r = fuera_r = 0.0
    filas = []
    for b in titulares:
        t = _trades_de_titular(cfg, b)
        if t is None or not len(t):
            continue
        t = t.copy()
        t["clima"] = clima_en(t["entrada_ts"].to_numpy(), clima_data)
        t = t.dropna(subset=["clima"])
        if not len(t):
            continue
        corte = t["salida_ts"].quantile(1 - OOS_FRAC)
        dentro, fuera = t[t["salida_ts"] <= corte], t[t["salida_ts"] > corte]
        malos = {cl for cl, g in dentro.groupby("clima") if len(g) >= min_ops and g["r"].mean() <= 0}
        bloq = fuera[fuera["clima"].isin(malos)]
        bloq_ops += len(bloq)
        bloq_r += float(bloq["r"].sum())
        fuera_r += float(fuera["r"].sum())
        if malos:
            filas.append({"id": b.get("id", b.get("simbolo")), "simbolo": b.get("simbolo"),
                          "climas_malos": sorted(malos), "bloq_ops": int(len(bloq)),
                          "bloq_r": float(bloq["r"].sum())})
    return {"min_ops": min_ops, "bloqueadas_ops": int(bloq_ops), "bloqueadas_r": bloq_r,
            "bloqueadas_neto_pct": bloq_r * riesgo_frac * 100, "fuera_r_total": fuera_r, "por_titular": filas}


def correr(cfg, estado_path: Optional[str] = None) -> dict:
    """Métricas de cada variante (dentro/fuera de muestra) y cuántos titulares pueden cambiar (2+ filtros)."""
    import json
    import os
    from .examen import banco

    titulares = []
    vivo = os.getenv("FABRICA_VIVO") or cfg["datos"].get("vivo") or ""
    estado_path = estado_path or (os.path.join(vivo, "estado_liga.json") if vivo else "")
    if estado_path and os.path.exists(estado_path):
        e = json.load(open(estado_path, encoding="utf-8"))
        titulares = [b for b in e.get("bots", {}).values() if b.get("rol") == "titular"]
    if not titulares:
        from .probar_examen import _variedad
        n = int((cfg.get("liga") or {}).get("max_titulares", 8))
        titulares = _variedad([r for r in banco(cfg) if r.get("estrategia")], n)

    f = cfg.get("fondeo") or {}
    meta = float(f.get("meta_pct", 10))
    dia_pct = float(f.get("perdida_dia_pct", 4))
    total_pct = float(f.get("perdida_total_pct", 6))
    taper_piso = float(f.get("taper_piso", 0.25))
    riesgo = float(f.get("riesgo_pct") or cfg["riesgo"]["riesgo_por_operacion_pct"])
    riesgo_frac = riesgo / 100.0

    def equipo(conf):
        partes = [_trades_de_titular(cfg, _bot_con_conf(b, conf)) for b in titulares]
        partes = [p for p in partes if p is not None and len(p)]
        if not partes:
            return pd.DataFrame(columns=["entrada_ts", "salida_ts", "r", "velas"])
        return pd.concat(partes, ignore_index=True)

    def dividir(trades):
        if trades is None or len(trades) == 0:
            return trades, trades
        corte = trades["salida_ts"].quantile(1 - OOS_FRAC)
        return trades[trades["salida_ts"] <= corte], trades[trades["salida_ts"] > corte]

    def medir(trades):
        dias = _serie_diaria(trades, riesgo_frac, None)  # freno diario actual (cuenta cualquier pérdida)
        m = _metricas(trades, dias, meta, dia_pct, total_pct, taper_piso)
        n_dias = max(1, len({pd.to_datetime(ts, unit="ms", utc=True).strftime("%Y-%m-%d")
                             for ts in (trades["salida_ts"] if trades is not None and len(trades) else [])}))
        m["ops_por_dia"] = m["operaciones"] / n_dias
        return m

    resultado = {
        "n_titulares": len(titulares),
        "titulares_con_2_filtros": sum(1 for b in titulares if _n_filtros(b) >= 2),
        "filtros_por_titular": sorted(_n_filtros(b) for b in titulares),
        "variantes": {},
        "por_titular": {},
    }
    for nombre, conf in VARIANTES:
        trades = equipo(conf)
        dentro, fuera = dividir(trades)
        resultado["variantes"][nombre] = {"dentro": medir(dentro), "fuera": medir(fuera)}

    resultado["clima"] = _analisis_clima(cfg, titulares, riesgo_frac)

    # Desglose por titular: cuántas operaciones agrega relajar y su R neta total (todo el historial).
    for b in titulares:
        fila = {"simbolo": b.get("simbolo"), "tf": b.get("tf"), "filtros": _n_filtros(b)}
        for nombre, conf in VARIANTES:
            t = _trades_de_titular(cfg, _bot_con_conf(b, conf))
            fila[nombre] = {"ops": 0 if t is None else int(len(t)),
                            "r_total": 0.0 if t is None or not len(t) else float(t["r"].sum())}
        resultado["por_titular"][b.get("id", b.get("simbolo", "?"))] = fila
    return resultado


def texto(cfg, estado_path: Optional[str] = None) -> str:
    r = correr(cfg, estado_path)
    L = ["🔬 ESTUDIO — ¿los filtros descartan operaciones que ganan? (análisis, no toca nada en vivo)",
         f"Titulares: {r['n_titulares']} · con 2+ filtros (los únicos que pueden cambiar): "
         f"{r['titulares_con_2_filtros']} · filtros por titular: {r['filtros_por_titular']}",
         "Split temporal 70% dentro / 30% fuera de muestra. Neta ya incluye comisiones, deslizamiento y funding.",
         "Mismos titulares, riesgo, stops y límites de seguridad; SOLO cambia la regla de entrada.", ""]
    L.append("Variante → [DENTRO] ops · ops/día · neto · DD · PF · pasa/rompe || [FUERA] ops · ops/día · neto · DD · pasa/rompe")
    for nombre, _ in VARIANTES:
        v = r["variantes"][nombre]
        d, fu = v["dentro"], v["fuera"]
        etiqueta = {"actual": "actual (disparador Y todos los filtros)",
                    "conf_2": "conf_2 (disparador + al menos 1 filtro)",
                    "conf_1": "conf_1 (solo el disparador)"}[nombre]
        L.append(f"• {etiqueta}:")
        L.append(f"    DENTRO: {d['operaciones']} ops ({d['ops_por_dia']:.2f}/día) · neto {d['neto_pct']:+.1f}% · "
                 f"DD {d['dd_max_pct']:.1f}% · PF {d['profit_factor']:.2f} · {d['pasa_pct']:.0f}% pasa / {d['rompe_pct']:.0f}% rompe")
        L.append(f"    FUERA:  {fu['operaciones']} ops ({fu['ops_por_dia']:.2f}/día) · neto {fu['neto_pct']:+.1f}% · "
                 f"DD {fu['dd_max_pct']:.1f}% · PF {fu['profit_factor']:.2f} · {fu['pasa_pct']:.0f}% pasa / {fu['rompe_pct']:.0f}% rompe")
    L.append("")
    L.append("Por titular (todo el historial) — ops y R neta total en cada variante:")
    for bid, fila in r["por_titular"].items():
        if fila["filtros"] < 2:
            continue  # los de 0-1 filtros no cambian; se omiten para no ensuciar
        L.append(f"  {bid} {fila['simbolo']} {fila['tf']} ({fila['filtros']} filtros): "
                 f"actual {fila['actual']['ops']}ops/{fila['actual']['r_total']:+.1f}R · "
                 f"conf_2 {fila['conf_2']['ops']}ops/{fila['conf_2']['r_total']:+.1f}R · "
                 f"conf_1 {fila['conf_1']['ops']}ops/{fila['conf_1']['r_total']:+.1f}R")
    if r["titulares_con_2_filtros"] == 0:
        L.append("  (Ningún titular tiene 2+ filtros: relajar 'todos los filtros' no cambiaría NADA hoy.)")
    cl = r.get("clima")
    if cl is not None:
        L.append("")
        L.append("Portón de clima (el otro filtro conservador: no operar donde la historia pierde) — ¿qué bloquearía FUERA de muestra?")
        L.append(f"  Operaciones bloqueadas: {cl['bloqueadas_ops']} · R neta de ESAS operaciones: {cl['bloqueadas_r']:+.1f}R "
                 f"(≈ {cl['bloqueadas_neto_pct']:+.2f}% del capital al 0,30%).")
        if cl["bloqueadas_r"] > 0.5:
            L.append("  → Signo de que el portón de clima está dejando pasar GANANCIA (quizá demasiado conservador). Mirar con cuidado.")
        elif cl["bloqueadas_r"] < -0.5:
            L.append("  → El portón de clima está evitando PÉRDIDAS fuera de muestra: hace su trabajo, conviene mantenerlo.")
        else:
            L.append("  → Impacto chico: el portón de clima casi no mueve el resultado fuera de muestra.")
        for f in cl["por_titular"]:
            L.append(f"    {f['id']} {f['simbolo']}: climas {f['climas_malos']} → {f['bloq_ops']} ops / {f['bloq_r']:+.1f}R fuera de muestra")
    # RESUMEN para el Telegram del Lab (líneas marcadas; el resto queda en el informe del laboratorio).
    va = r["variantes"]
    fa, f2, f1 = va["actual"]["fuera"], va["conf_2"]["fuera"], va["conf_1"]["fuera"]

    MIN_OPS_VEREDICTO = 20  # con menos operaciones fuera de muestra, no alcanza para un veredicto confiable

    def conviene(v):
        return (v["operaciones"] > fa["operaciones"] and v["neto_pct"] >= fa["neto_pct"] - 0.3
                and v["rompe_pct"] <= fa["rompe_pct"] + 0.5)

    def veredicto(v, si: str, no: str) -> str:
        if fa["operaciones"] < MIN_OPS_VEREDICTO:
            return f"pocos datos fuera de muestra ({fa['operaciones']} ops) para un veredicto confiable"
        return si if conviene(v) else no

    L.append("")
    L.append(f"RESUMEN: FUERA de muestra — actual {fa['operaciones']}ops neto {fa['neto_pct']:+.1f}% rompe {fa['rompe_pct']:.0f}%")
    L.append(f"RESUMEN: FUERA — conf_2 (disparador+1 filtro) {f2['operaciones']}ops neto {f2['neto_pct']:+.1f}% rompe {f2['rompe_pct']:.0f}%")
    L.append(f"RESUMEN: FUERA — conf_1 (solo disparador) {f1['operaciones']}ops neto {f1['neto_pct']:+.1f}% rompe {f1['rompe_pct']:.0f}%")
    if r["titulares_con_2_filtros"] == 0:
        L.append("RESUMEN: ningún titular tiene 2+ filtros → 'dos señales' (conf_2) hoy no cambiaría nada")
    else:
        L.append(f"RESUMEN: veredicto conf_2 → {veredicto(f2, 'CONVIENE relajar (más ops y neta no empeora, sin romper más)', 'NO conviene (los filtros están sumando)')}")
    L.append(f"RESUMEN: veredicto conf_1 → {veredicto(f1, 'CONVIENE soltar filtros', 'NO conviene soltar todos los filtros')}")
    if cl is not None:
        if cl["bloqueadas_r"] > 0.5:
            vcl = f"deja pasar ganancia ({cl['bloqueadas_r']:+.1f}R) → mirar"
        elif cl["bloqueadas_r"] < -0.5:
            vcl = f"evita pérdidas ({cl['bloqueadas_r']:+.1f}R) → mantener"
        else:
            vcl = f"impacto chico ({cl['bloqueadas_r']:+.1f}R)"
        L.append(f"RESUMEN: portón de clima fuera de muestra → {vcl}")
    L.append("RESUMEN: (backtest fuera de muestra, no garantiza el futuro; la decisión la toma John)")

    L.append("")
    L.append("CÓMO LEERLO: relajar sirve SOLO si conf_2/conf_1 opera MÁS y la NETA FUERA de muestra no empeora")
    L.append("y el % que ROMPE fuera de muestra no sube. Si opera más pero la neta fuera cae o rompe más, los")
    L.append("filtros están haciendo su trabajo y NO conviene relajar. (Datos pasados; no garantiza el futuro.)")
    return "\n".join(L)


def main():
    from .config import cargar_config
    print(texto(cargar_config()))


if __name__ == "__main__":
    main()
