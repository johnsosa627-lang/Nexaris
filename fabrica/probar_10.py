"""ESTUDIO DE 10 TITULARES SIN DOBLE DOGE (solo lectura).

Parte del equipo REAL en vivo (8 titulares) y arma la mejor combinación de 10 priorizando diversificación
entre monedas y baja correlación, con un tope DURO de 1 sola estrategia DOGE en todo el equipo. Compara,
FUERA de muestra (último 30% por fecha de cierre), tres equipos con los MISMOS parámetros de riesgo, stops y
tope del 3% de riesgo abierto:
  A) 8 titulares actuales (el equipo en vivo)
  B) 12 titulares (los 8 + hasta 4 del banco, reglas de la liga: corr<0.5, ≤2/moneda)   ← para referencia
  C) 10 titulares diversificados (los 8 + hasta 2, corr<0.5, ≤2/moneda y ≤1 DOGE, prefiere monedas nuevas)

Mide, FUERA de muestra, para cada equipo:
  - neto total y por semana (media, mediana, peor semana, % de semanas en verde)
  - drawdown máximo, profit factor, % que PASA el examen de fondeo, % que ROMPE un límite, nº de ops
  - correlación entre titulares (media y máxima |corr| de pares)
  - exposición direccional: % LONG vs SHORT, máximo de posiciones simultáneas en la misma dirección y el
    mayor desbalance direccional abierto a la vez (en % de riesgo)

Costes reales: comisiones, slippage y funding (del motor). NO toca estado, config, titulares ni exchange.

Uso en el servidor:
    curl -fsSL <raw-url>/fabrica/probar_10.py | docker exec -i $(docker ps -q -f name=orangutanjh_fabrica | head -1) python -
"""
import json
import os
import statistics as st

import pandas as pd

from fabrica.config import cargar_config
from fabrica import cuenta as C
from fabrica.examen import banco, retornos_diarios
from fabrica.probar_diversificacion import aplicar_tope
from fabrica.probar_mejoras import OOS_FRAC, _metricas, _serie_diaria, _trades_de_titular


def _moneda(simbolo):
    return simbolo.split("/")[0]


def _semanal(dias):
    if not dias:
        return {"semanas": 0, "media_pct": 0.0, "mediana_pct": 0.0, "peor_pct": 0.0, "pos_pct": 0.0}
    porsem = {}
    for f, r in dias:
        iso = pd.Timestamp(f).isocalendar()
        porsem[f"{iso.year}-S{iso.week:02d}"] = porsem.get(f"{iso.year}-S{iso.week:02d}", 0.0) + r
    vals = [v * 100 for v in porsem.values()]
    return {"semanas": len(vals), "media_pct": st.mean(vals), "mediana_pct": st.median(vals),
            "peor_pct": min(vals), "pos_pct": 100.0 * sum(1 for v in vals if v > 0) / len(vals)}


def _correl(equipo):
    """Media y máxima |correlación| entre los retornos diarios de los pares del equipo."""
    ms = [e for e in equipo if e.get("retornos_diarios")]
    vals = []
    for i in range(len(ms)):
        for j in range(i + 1, len(ms)):
            c = C.correlacion(ms[i]["retornos_diarios"], ms[j]["retornos_diarios"])
            if c is not None and c == c:  # descarta NaN
                vals.append(abs(c))
    if not vals:
        return {"media": 0.0, "max": 0.0, "pares": 0}
    return {"media": st.mean(vals), "max": max(vals), "pares": len(vals)}


def _direccional(fuera, riesgo_frac):
    """Exposición direccional sobre las operaciones aceptadas FUERA de muestra."""
    if fuera is None or len(fuera) == 0:
        return {"pct_long": 0.0, "max_long": 0, "max_short": 0, "desbalance_max_pct": 0.0, "desbalance_medio_pct": 0.0}
    ev = []
    for row in fuera.itertuples(index=False):
        s = 1 if row.lado == "LONG" else -1
        ev.append((int(row.entrada_ts), s, 1))
        ev.append((int(row.salida_ts), s, -1))
    ev.sort(key=lambda x: (x[0], x[2]))  # en el mismo ts, primero cierres (-1) y después aperturas (1)
    nl = ns = 0
    max_l = max_s = max_desb = 0
    area = 0.0
    total_t = 0
    prev = None
    for ts, s, d in ev:
        if prev is not None and (nl + ns) > 0:
            dt = ts - prev
            area += abs(nl - ns) * dt
            total_t += dt
        if d == 1:
            nl += 1 if s == 1 else 0
            ns += 1 if s == -1 else 0
        else:
            nl -= 1 if s == 1 else 0
            ns -= 1 if s == -1 else 0
        max_l, max_s, max_desb = max(max_l, nl), max(max_s, ns), max(max_desb, abs(nl - ns))
        prev = ts
    pct_long = 100.0 * sum(1 for x in fuera["lado"] if x == "LONG") / len(fuera)
    desb_medio = (area / total_t) if total_t > 0 else 0.0
    return {"pct_long": pct_long, "max_long": max_l, "max_short": max_s,
            "desbalance_max_pct": max_desb * riesgo_frac * 100,
            "desbalance_medio_pct": desb_medio * riesgo_frac * 100}


def main():
    cfg = cargar_config()
    f = cfg.get("fondeo") or {}
    meta = float(f.get("meta_pct", 10))
    dia_pct = float(f.get("perdida_dia_pct", 4))
    total_pct = float(f.get("perdida_total_pct", 6))
    taper_piso = float(f.get("taper_piso", 0.25))
    riesgo = float(f.get("riesgo_pct") or cfg["riesgo"]["riesgo_por_operacion_pct"])
    riesgo_frac = riesgo / 100.0
    max_abierto = float(cfg["riesgo"]["riesgo_total_max_pct"])
    L = cfg.get("liga") or {}
    max_corr = float(L.get("max_correlacion", 0.5))
    max_moneda = int(L.get("max_titulares_por_moneda", 2))
    MAX_DOGE = 1  # tope duro: una sola estrategia DOGE en todo el equipo

    vivo = os.getenv("FABRICA_VIVO") or cfg["datos"].get("vivo") or ""
    ruta = os.path.join(vivo, "estado_liga.json") if vivo else ""
    if not ruta or not os.path.exists(ruta):
        print("⚠️ No encontré el estado en vivo (estado_liga.json). No invento datos. Corré esto en el servidor.")
        return
    estado = json.load(open(ruta, encoding="utf-8"))
    titulares = [b for b in estado.get("bots", {}).values() if b.get("rol") == "titular"]
    if not titulares:
        print("⚠️ El estado no tiene titulares. No hay nada que medir.")
        return
    regs = [r for r in banco(cfg) if r.get("estrategia")]
    by_id = {r["id"]: r for r in regs}

    def meta_de(reg):
        return {"id": reg.get("id", "x"), "simbolo": reg["simbolo"], "tf": reg["tf"], "estrategia": reg["estrategia"]}

    def rd_de(b):
        rd = b.get("retornos_diarios") or (by_id.get(b.get("id"), {}) or {}).get("retornos_diarios")
        if not rd:
            t = _trades_de_titular(cfg, meta_de(b))
            rd = retornos_diarios(t) if t is not None and len(t) else {}
        return rd

    base = [{"id": b["id"], "simbolo": b["simbolo"], "tf": b["tf"], "estrategia": b["estrategia"],
             "retornos_diarios": rd_de(b)} for b in titulares]

    def ids(equipo):
        return {e["id"] for e in equipo}

    def cuenta_moneda(equipo, coin):
        return sum(1 for e in equipo if _moneda(e["simbolo"]) == coin)

    # B) 12 titulares: mismas reglas que la liga (greedy por ranking, ≤2/moneda, corr<0.5). Igual al estudio previo.
    def agregar_liga(objetivo):
        equipo, nuevos = list(base), []
        for r in regs:
            if len(equipo) >= objetivo:
                break
            if r["id"] in ids(equipo):
                continue
            if cuenta_moneda(equipo, _moneda(r["simbolo"])) >= max_moneda:
                continue
            rd = r.get("retornos_diarios")
            if not rd or any(abs(C.correlacion(rd, e.get("retornos_diarios") or {})) >= max_corr for e in equipo):
                continue
            equipo.append({**r, "retornos_diarios": rd}); nuevos.append(r)
        return equipo, nuevos

    # C) 10 diversificados: prioriza la moneda MENOS representada (diversidad), ≤2/moneda, ≤1 DOGE, corr<0.5.
    def agregar_diversificado(objetivo):
        equipo, nuevos = list(base), []
        while len(equipo) < objetivo:
            candidatos = []
            for pos, r in enumerate(regs):
                if r["id"] in ids(equipo):
                    continue
                coin = _moneda(r["simbolo"])
                tope = MAX_DOGE if coin == "DOGE" else max_moneda
                cur = cuenta_moneda(equipo, coin)
                if cur >= tope:
                    continue
                rd = r.get("retornos_diarios")
                if not rd or any(abs(C.correlacion(rd, e.get("retornos_diarios") or {})) >= max_corr for e in equipo):
                    continue
                candidatos.append((cur, pos, r))  # cur bajo = moneda nueva (más diversidad); pos bajo = mejor ranking
            if not candidatos:
                break
            candidatos.sort(key=lambda x: (x[0], x[1]))
            _, _, mejor = candidatos[0]
            equipo.append({**mejor, "retornos_diarios": mejor["retornos_diarios"]}); nuevos.append(mejor)
        return equipo, nuevos

    equipos = {"A) 8 actuales": (base, [])}
    e12, n12 = agregar_liga(12)
    e10, n10 = agregar_diversificado(10)
    equipos["C) 10 diversificados"] = (e10, n10)
    equipos["B) 12 titulares"] = (e12, n12)

    def medir(miembros):
        partes = [_trades_de_titular(cfg, meta_de(m)) for m in miembros]
        partes = [p for p in partes if p is not None and len(p)]
        if not partes:
            return None
        crudas = pd.concat(partes, ignore_index=True)
        aceptadas, rech = aplicar_tope(crudas, riesgo_frac, max_abierto)
        corte = aceptadas["salida_ts"].quantile(1 - OOS_FRAC)
        fuera = aceptadas[aceptadas["salida_ts"] > corte]
        dias = _serie_diaria(fuera, riesgo_frac)
        m = _metricas(fuera, dias, meta, dia_pct, total_pct, taper_piso)
        return {"rech": rech, "crudas": int(len(crudas)), "m": m, "sem": _semanal(dias),
                "dir": _direccional(fuera, riesgo_frac), "corr": _correl(miembros)}

    def monedas_txt(equipo):
        c = {}
        for e in equipo:
            c[_moneda(e["simbolo"])] = c.get(_moneda(e["simbolo"]), 0) + 1
        return ", ".join(f"{k}×{v}" if v > 1 else k for k, v in sorted(c.items(), key=lambda x: -x[1]))

    print("🔬 ESTUDIO DE 10 TITULARES SIN DOBLE DOGE — diversificación y baja correlación (solo lectura)")
    print(f"Equipo en vivo: {len(base)} · banco: {len(regs)} · split 70/30 · tope 3%, stops y riesgo SIN cambios")
    print("Costes reales: comisiones + slippage + funding. FUERA = fuera de muestra (lo que vale).\n")

    orden = ["A) 8 actuales", "C) 10 diversificados", "B) 12 titulares"]
    for nombre in orden:
        miembros, nuevos = equipos[nombre]
        r = medir(miembros)
        if r is None:
            print(f"{nombre}: sin datos suficientes.\n"); continue
        m, s, d, co = r["m"], r["sem"], r["dir"], r["corr"]
        print(f"{nombre}  ({len(miembros)} titulares · monedas: {monedas_txt(miembros)})")
        if nuevos:
            print(f"   agregados: " + ", ".join(f"{n['id']} {_moneda(n['simbolo'])} {n['tf']}" for n in nuevos))
        print(f"   FUERA · neto {m['neto_pct']:+.1f}% · DD {m['dd_max_pct']:.1f}% · "
              f"{m['pasa_pct']:.0f}% pasa / {m['rompe_pct']:.0f}% rompe · PF {m['profit_factor']:.2f} · "
              f"{m['operaciones']} ops (tope 3% rechazó {r['rech']} de {r['crudas']})")
        print(f"   semana · media {s['media_pct']:+.2f}% · mediana {s['mediana_pct']:+.2f}% · "
              f"peor {s['peor_pct']:+.2f}% · {s['pos_pct']:.0f}% en verde ({s['semanas']} sem)")
        print(f"   correlación · media {co['media']:.2f} · máx {co['max']:.2f} ({co['pares']} pares)")
        print(f"   dirección · {d['pct_long']:.0f}% LONG / {100 - d['pct_long']:.0f}% SHORT · "
              f"máx simultáneas {d['max_long']}L/{d['max_short']}S · "
              f"desbalance máx {d['desbalance_max_pct']:.1f}% (medio {d['desbalance_medio_pct']:.2f}%) de riesgo\n")

    print("━━━ CÓMO LEERLO ━━━")
    print("C) vale la pena si, contra A): sube media semanal, no empeora la peor semana, DD y % rompe no suben,")
    print("y la correlación/desbalance direccional NO empeoran. Comparalo también con B) para ver si 10 alcanza")
    print("casi lo mismo que 12 con menos concentración.")
    print("Aviso honesto: los agregados se eligen mirando su historial (sesgo de selección), así que su magnitud")
    print("va OPTIMISTA; el historial en vivo es corto. Datos pasados no garantizan el futuro.")


if __name__ == "__main__":
    main()
