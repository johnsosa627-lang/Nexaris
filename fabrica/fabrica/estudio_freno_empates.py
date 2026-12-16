"""ESTUDIO DEL FRENO DIARIO CON "CASI EMPATES" (SOLO LECTURA) — 16/12/2026.

Pregunta de John: el 16/12 el freno diario saltó con una operación de BTC que perdió 0,11 USDT (casi un
empate: el stop estaba en la entrada). ¿Conviene que esas operaciones no cuenten como "pérdida seguida"?

Este estudio NO cambia nada vivo: no opera, no despliega, no toca el config, ni el límite de 2 pérdidas
seguidas, ni el -3% diario, ni el riesgo 0,30%. Solo re-juega días de operaciones con distintas reglas y compara.

Reglas que compara (la cuenta de pérdidas seguidas; el límite sigue en 2 y el -3% diario sigue igual):
  - actual: cualquier pérdida cuenta, aunque sea de centavos.
  - umbral X% "ignora": cuenta solo si pierde X% o más de lo arriesgado; un casi empate no suma NI borra la racha.
  - umbral X% "reinicia": igual, pero el casi empate borra la racha como si fuera una ganada (más permisiva).

Qué mide para cada regla: cuántos días salta el freno, cuántas operaciones se toman, resultado total (en R =
veces lo arriesgado), peor día, pérdidas fuertes (-0,5R o peor) acumuladas en un mismo día, y la peor caída
seguida (en R). Y lo más importante: cuánto ganaron o perdieron las operaciones que SOLO se habrían tomado
con la regla nueva.

Fuentes de operaciones (se puede usar una o varias):
  --sintetico  Monte Carlo con una mezcla SUPUESTA de resultados (corre en cualquier lado; sirve para entender
               el mecanismo, NO para decidir con números reales).
  --vivo       operaciones.csv de la liga (titulares, por cuenta). OJO: en vivo, después de un freno no hubo
               más entradas, así que no se sabe qué habrían hecho las operaciones que no existieron; sirve para
               contar cuántos frenos causaron los casi empates.
  --backtest   re-corre el backtest de los titulares actuales (necesita los datos del servidor). Es la fuente
               sin ese hueco; no modela el tope de 3% de riesgo abierto simultáneo.

Uso en el servidor (solo lee; no reinicia nada; funciona aunque el PR no esté mergeado):
  curl -fsSL https://raw.githubusercontent.com/johnsosa627-lang/Nexaris/estudio-freno-empates-y-noticias-agrupadas/fabrica/fabrica/estudio_freno_empates.py | docker exec -i $(docker ps -q -f name=orangutanjh_fabrica | head -1) sh -c 'cat > /tmp/efe.py; PYTHONPATH="$PWD" python /tmp/efe.py --vivo --backtest > /tmp/efe.out 2>&1 < /dev/null & echo lanzado'
  (esperar ~5 min)  docker exec $(docker ps -q -f name=orangutanjh_fabrica | head -1) cat /tmp/efe.out
Uso local:
  python -m fabrica.estudio_freno_empates --sintetico
"""
import argparse
import csv
import json
import os
from typing import Dict, List, Optional, Sequence

import numpy as np

try:  # en el servidor actual (sin este PR) la función todavía no existe: se usa la copia de abajo
    from fabrica.cuenta import actualizar_racha
except ImportError:  # pragma: no cover - solo para correr el estudio antes de mergear
    def actualizar_racha(racha, r, umbral_R=0.0, politica="ignora"):
        if umbral_R <= 0:
            return racha + 1 if r < 0 else 0
        if r <= -umbral_R:
            return racha + 1
        if r > 0:
            return 0
        return racha if politica == "ignora" else 0

PERDIDA_FUERTE_R = 0.5   # para medir "acumular pérdidas": una pérdida de medio riesgo o más
UMBRALES = [0.10, 0.25, 0.50]
VENTANA_DIAS = 60        # tramo para medir caídas (parecido a lo que dura un examen de fondeo)
POLITICAS = ["ignora", "reinicia"]


def variantes(umbrales: Sequence[float] = UMBRALES, politicas: Sequence[str] = POLITICAS):
    v = [("actual", 0.0, "ignora")]
    for p in politicas:
        for u in umbrales:
            v.append((f"{int(round(u * 100))}% {p}", u, p))
    return v


# ------------------------------------------------------------------ simulación pura
def simular_dia(rs: Sequence[float], umbral_R: float, politica: str, max_seguidas: int = 2,
                limite_dia_R: Optional[float] = None) -> dict:
    """Juega un día de operaciones del equipo (en orden de cierre, en R). Al saltar el freno no entra ninguna
    más ese día (se omiten las siguientes). `limite_dia_R` = el -3% diario expresado en R (3% / riesgo%)."""
    racha, tomadas, motivo = 0, [], ""
    for r in rs:
        if motivo:
            break
        tomadas.append(float(r))
        racha = actualizar_racha(racha, float(r), umbral_R, politica)
        if racha >= max_seguidas:
            motivo = "seguidas"
        elif limite_dia_R is not None and -sum(tomadas) >= limite_dia_R:
            motivo = "perdida_dia"
    return {"tomadas": tomadas, "freno": motivo, "omitidas": len(rs) - len(tomadas)}


def _peor_caida(rs: Sequence[float]) -> float:
    if not len(rs):
        return 0.0
    curva = np.concatenate([[0.0], np.cumsum(rs)])
    return float((np.maximum.accumulate(curva) - curva).max())


def medir(dias: List[Sequence[float]], umbral_R: float, politica: str, max_seguidas: int = 2,
          limite_dia_R: Optional[float] = None, base: Optional[List[dict]] = None) -> dict:
    """Métricas de una regla sobre una lista de días. `base` = días jugados con la regla actual, para medir
    las operaciones que se agregan o se pierden."""
    jug = [simular_dia(d, umbral_R, politica, max_seguidas, limite_dia_R) for d in dias]
    todas = [r for j in jug for r in j["tomadas"]]
    por_dia = np.array([sum(j["tomadas"]) for j in jug]) if jug else np.array([0.0])
    fuertes = [sum(r <= -PERDIDA_FUERTE_R for r in j["tomadas"]) for j in jug] or [0]
    extra = []
    if base is not None:
        for j, b in zip(jug, base):
            n = len(b["tomadas"])
            extra.extend(j["tomadas"][n:])            # las que solo existen con esta regla
    n = max(1, len(jug))
    # caída típica en tramos de 60 días (como un examen): percentil 95 de la peor caída de cada tramo
    tramos = [[r for j in jug[i:i + VENTANA_DIAS] for r in j["tomadas"]] for i in range(0, len(jug), VENTANA_DIAS)]
    caidas = [_peor_caida(t) for t in tramos if t] or [0.0]
    return {
        "dias": len(jug),
        "dias_freno": sum(bool(j["freno"]) for j in jug),
        "dias_freno_seguidas": sum(j["freno"] == "seguidas" for j in jug),
        "pct_dias_freno": 100.0 * sum(bool(j["freno"]) for j in jug) / n,
        "operaciones": len(todas),
        "omitidas": sum(j["omitidas"] for j in jug),
        "total_R": float(sum(todas)),
        "R_por_dia": float(sum(todas)) / n,
        "peor_dia_R": float(por_dia.min()),
        "p5_dia_R": float(np.percentile(por_dia, 5)),
        "max_fuertes_dia": int(max(fuertes)),
        "dias_3_fuertes": int(sum(f >= 3 for f in fuertes)),
        "peor_caida_R": _peor_caida(todas),
        "caida60_p95_R": float(np.percentile(caidas, 95)),
        "extra_ops": len(extra),
        "extra_R": float(sum(extra)),
        "extra_R_prom": float(np.mean(extra)) if extra else 0.0,
    }


def comparar(dias: List[Sequence[float]], max_seguidas: int = 2, limite_dia_R: Optional[float] = None,
             umbrales: Sequence[float] = UMBRALES, politicas: Sequence[str] = POLITICAS) -> Dict[str, dict]:
    base = [simular_dia(d, 0.0, "ignora", max_seguidas, limite_dia_R) for d in dias]
    return {nombre: medir(dias, u, p, max_seguidas, limite_dia_R, base)
            for nombre, u, p in variantes(umbrales, politicas)}


# ------------------------------------------------------------------ fuentes
def dias_sinteticos(n_dias: int = 20000, ops_por_dia: float = 3.0, frac_empates: float = 0.20,
                    frac_dias_malos: float = 0.0, semilla: int = 7) -> List[List[float]]:
    """Mezcla SUPUESTA de resultados por operación (en R), pensada para estrategias con stop en la entrada:
    stop completo (-1R con algo de deslizamiento), casi empates (stop en la entrada: entre -0,15R y +0,05R por
    comisiones y deslizamiento), pérdidas parciales (salida por tiempo / stop móvil) y ganadas (+0,3R a +4R).
    Las proporciones son un supuesto, no datos del sistema. `frac_dias_malos`: parte de los días en que el
    mercado va en contra de todo el equipo (65% de stops completos): ahí es donde el freno debería ayudar.
    Ojo: si las operaciones son independientes y en promedio ganan, CUALQUIER freno resta ganancia; el freno
    se justifica solo si los días malos existen (las pérdidas vienen en racimos)."""
    rng = np.random.default_rng(semilla)

    def mezcla(stop, parcial, gana):
        p = np.array([stop, 0.0, parcial, gana]) / (stop + parcial + gana) * (1.0 - frac_empates)
        p[1] = frac_empates
        return p
    normal, malo = mezcla(0.42, 0.10, 0.48), mezcla(0.65, 0.10, 0.25)
    dias = []
    for _ in range(n_dias):
        k = rng.poisson(ops_por_dia)
        probs = malo if rng.random() < frac_dias_malos else normal
        tipo = rng.choice(4, size=k, p=probs)
        rs = np.empty(k)
        rs[tipo == 0] = -1.0 - np.abs(rng.normal(0, 0.05, (tipo == 0).sum()))
        rs[tipo == 1] = rng.uniform(-0.15, 0.05, (tipo == 1).sum())
        rs[tipo == 2] = rng.uniform(-0.85, -0.15, (tipo == 2).sum())
        rs[tipo == 3] = np.minimum(4.0, 0.3 + rng.exponential(1.2, (tipo == 3).sum()))
        dias.append(list(rs))
    return dias


def dias_de_csv(ruta: str) -> Dict[str, List[List[float]]]:
    """Operaciones reales de los titulares, separadas por cuenta (práctica / real) y por día UTC."""
    cuentas: Dict[str, Dict[str, list]] = {"practica": {}, "real": {}}
    with open(ruta, encoding="utf-8") as f:
        filas = [x for x in csv.DictReader(f) if x.get("rol") == "titular"]
    filas.sort(key=lambda x: x["fecha"])
    for x in filas:
        try:
            r = float(x["r"])
        except (TypeError, ValueError):
            continue
        signo = -abs(r) if float(x.get("pnl_usdt") or 0) < 0 else abs(r)
        cuenta = "real" if x.get("modo") == "real" else "practica"
        cuentas[cuenta].setdefault(x["fecha"][:10], []).append(signo)
    return {k: [v[d] for d in sorted(v)] for k, v in cuentas.items() if v}


def dias_de_backtest(cfg, estado_path: Optional[str] = None) -> List[List[float]]:
    """Re-corre el backtest de los titulares actuales y arma los días del equipo (por fecha de cierre)."""
    import pandas as pd
    from fabrica.probar_mejoras import _trades_de_titular
    vivo = os.getenv("FABRICA_VIVO") or cfg["datos"].get("vivo") or ""
    estado_path = estado_path or (os.path.join(vivo, "estado_liga.json") if vivo else "")
    if not estado_path or not os.path.exists(estado_path):
        return []
    e = json.load(open(estado_path, encoding="utf-8"))
    titulares = [b for b in e.get("bots", {}).values() if b.get("rol") == "titular"]
    partes = [_trades_de_titular(cfg, b) for b in titulares]
    partes = [p for p in partes if p is not None and len(p)]
    if not partes:
        return []
    t = pd.concat(partes, ignore_index=True).sort_values("salida_ts")
    t["dia"] = pd.to_datetime(t["salida_ts"], unit="ms", utc=True).dt.strftime("%Y-%m-%d")
    return [list(g["r"]) for _, g in t.groupby("dia")]


def limite_dia_en_R(cfg) -> float:
    """El -3% diario expresado en veces lo arriesgado, con el riesgo que usa hoy la cuenta principal."""
    R = cfg["riesgo"]
    f = cfg.get("fondeo") or {}
    riesgo = float(f.get("riesgo_pct", R["riesgo_por_operacion_pct"])) if f.get("activo") else float(R["riesgo_por_operacion_pct"])
    dia = float(R["perdida_max_dia_pct"])
    if f.get("activo"):
        dia = min(dia, float(f.get("perdida_dia_pct", 4.0)) * float(f.get("margen_freno", 0.8)))
    return dia / riesgo


# ------------------------------------------------------------------ informe
def tabla(titulo: str, res: Dict[str, dict], aviso: str = "") -> str:
    L = [f"== {titulo} ==", aviso] if aviso else [f"== {titulo} =="]
    a = res["actual"]
    L.append(f"Días: {a['dias']}. Operaciones posibles: {a['operaciones'] + a['omitidas']}.")
    L.append("regla          | días freno | ops   | total R  | R/día  | peor día | p5 día | caída R | caída 60d p95 | máx fuertes/día | días 3+ fuertes | ops extra | R extra (prom)")
    for nombre, m in res.items():
        L.append(f"{nombre:<14} | {m['pct_dias_freno']:9.1f}% | {m['operaciones']:5d} | {m['total_R']:+8.1f} | "
                 f"{m['R_por_dia']:+6.3f} | {m['peor_dia_R']:+8.2f} | {m['p5_dia_R']:+6.2f} | {m['peor_caida_R']:7.1f} | {m['caida60_p95_R']:13.1f} | "
                 f"{m['max_fuertes_dia']:15d} | {m['dias_3_fuertes']:15d} | {m['extra_ops']:9d} | "
                 f"{m['extra_R']:+.1f} ({m['extra_R_prom']:+.3f})")
    return "\n".join(L)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--sintetico", action="store_true")
    ap.add_argument("--vivo", action="store_true")
    ap.add_argument("--backtest", action="store_true")
    ap.add_argument("--csv", default="")
    ap.add_argument("--json", default="", help="guardar los resultados en este archivo")
    a = ap.parse_args(argv)
    from fabrica.config import cargar_config
    cfg = cargar_config()
    seguidas = int(cfg["riesgo"]["perdidas_seguidas_max_dia"])
    lim = limite_dia_en_R(cfg)
    salida, bloques = {}, []
    bloques.append(f"🔬 Estudio del freno diario con casi empates (solo lectura). Límite de pérdidas seguidas: "
                   f"{seguidas} (no se cambia). Freno por pérdida del día: {lim:.1f} R.")
    if not (a.sintetico or a.vivo or a.backtest):
        a.sintetico = True
    if a.sintetico:
        for ops, emp, malos in ((3.0, 0.20, 0.0), (3.0, 0.35, 0.0), (6.0, 0.20, 0.0), (3.0, 0.20, 0.15)):
            res = comparar(dias_sinteticos(ops_por_dia=ops, frac_empates=emp, frac_dias_malos=malos), seguidas, lim)
            nombre = f"SINTÉTICO {ops:g} ops/día, {emp:.0%} casi empates, {malos:.0%} días malos"
            salida[nombre] = res
            bloques.append(tabla(nombre, res, "Supuesto, no datos reales: sirve para ver el mecanismo."))
    if a.vivo:
        vivo = os.getenv("FABRICA_VIVO") or cfg["datos"].get("vivo") or ""
        ruta = a.csv or os.path.join(vivo, "operaciones.csv")
        if os.path.exists(ruta):
            for cuenta, dias in dias_de_csv(ruta).items():
                res = comparar(dias, seguidas, lim)
                salida[f"VIVO {cuenta}"] = res
                bloques.append(tabla(f"VIVO cuenta {cuenta}", res,
                                     "Después de cada freno real no hubo más entradas: 'ops extra' queda corto."))
        else:
            bloques.append(f"VIVO: no encontré {ruta}.")
    if a.backtest:
        dias = dias_de_backtest(cfg)
        if dias:
            res = comparar(dias, seguidas, lim)
            salida["BACKTEST titulares"] = res
            bloques.append(tabla("BACKTEST titulares actuales", res,
                                 "Historial completo; no modela el tope de 3% de riesgo abierto."))
        else:
            bloques.append("BACKTEST: no encontré titulares o datos.")
    texto = "\n\n".join(bloques)
    print(texto)
    if a.json:
        with open(a.json, "w", encoding="utf-8") as f:
            json.dump(salida, f, ensure_ascii=False, indent=1)
    return salida


if __name__ == "__main__":
    main()
