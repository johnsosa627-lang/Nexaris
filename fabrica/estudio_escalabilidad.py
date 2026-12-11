"""ESTUDIO DE ESCALABILIDAD (SOLO LECTURA): ¿4 sistemas DISTINTOS y complementarios mejoran frente a 4 COPIAS iguales?

NO toca nada: no modifica el Nexaris actual, no cambia los 8 titulares ni el riesgo 0.30%, no conecta instancias,
no envía órdenes, no despliega. Es un estudio con el historial FUERA DE MUESTRA.

Responde la pregunta de fondo de la escalabilidad a 4 cuentas:
  - COPIAS: 4 cuentas corriendo los MISMOS 8 titulares. Las 4 curvas son idénticas → correlación 1.0 entre
    instancias → la caída de la cartera combinada es la MISMA que una sola (cero diversificación).
  - COMPLEMENTARIAS: 4 equipos de 8 DISTINTOS, especializados por clima (alcista / bajista / lateral / mixto),
    armados del banco de estrategias con evidencia OOS, respetando las reglas de la liga (≤2 por moneda,
    correlación interna < 0.5). Mide correlación ENTRE instancias y la caída combinada.

Para cada opción mide: por equipo (neto %, Profit Factor, drawdown, operaciones), correlación entre los 4,
y la CARTERA combinada (4 cuentas de igual tamaño): neto y peor caída. Todo neto de comisión/slippage/funding.

Si no hay suficientes estrategias con evidencia para llenar 4 equipos distintos (hacen falta 32), lo dice
claramente: ese es un límite de INVENTARIO de estrategias, no de hardware.

Uso en el servidor:
  curl -fsSL <raw-url>/fabrica/estudio_escalabilidad.py | docker exec -i $(docker ps -q -f name=orangutanjh_fabrica | head -1) python -
"""
import json
import os
import statistics
from datetime import datetime, timezone

import numpy as np

from fabrica.config import cargar_config
from fabrica.examen import carpeta_banco, _evaluador, _por_clima, retornos_diarios
from fabrica import cuenta as C

DIA_MS = 86_400_000
UMBRAL_OPS_OOS = 30     # mínimo de operaciones OOS para tomar en serio a una estrategia
RIESGO = 0.30           # riesgo por operación que usamos de verdad (no se cambia)
TAM_EQUIPO = 8          # tamaño de cada equipo (como el equipo real)
N_INSTANCIAS = 4        # objetivo a estudiar


def _fecha(ms):
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).strftime("%Y-%m-%d")


def _moneda(s):
    return (s or "/").split("/")[0]


# ------------------------- reconstrucción fuera de muestra (igual que el estudio de suplentes) -------------------------
_EV_CACHE = {}


def _evaluador_cache(cfg, simbolo, tf):
    clave = (simbolo, tf)
    if clave not in _EV_CACHE:
        _EV_CACHE[clave] = _evaluador(cfg, simbolo, tf)
    return _EV_CACHE[clave]


def perfil_oos(cfg, reg, estado_bot):
    simbolo, tf = reg["simbolo"], reg["tf"]
    corte = int(reg["corte_examen_ms"])
    velas, ev = _evaluador_cache(cfg, simbolo, tf)
    ts = velas["ts"].to_numpy()
    inicio = int(np.searchsorted(ts, corte, side="left"))
    res = ev.correr(reg["estrategia"], desde=inicio)
    ops = res.operaciones
    m = res.metricas
    n = len(ops)
    clima = _por_clima(cfg, ops) if n else {}
    diarios = retornos_diarios(ops) if n else {}
    trades = []
    if n:
        ent = ops["entrada_ts"].to_numpy()
        sal = ops["salida_ts"].to_numpy()
        ret = ops["retorno"].to_numpy()
        for i in range(n):
            trades.append((int(ent[i]), int(sal[i]), float(ret[i])))
    rs = [t["r"] for t in (estado_bot.get("trades") or [])] if estado_bot else []
    return {
        "id": reg["id"], "simbolo": simbolo, "tf": tf, "moneda": _moneda(simbolo),
        "rol": (estado_bot or {}).get("rol", "?"),
        "ops": int(m.get("operaciones", n)), "neto_pct": float(m.get("retorno_pct", 0.0)),
        "pf": float(m.get("profit_factor", 0.0)), "dd_pct": float(m.get("max_drawdown_pct", 0.0)),
        "clima": clima, "diarios": diarios, "trades": trades,
        "exploracion": (estado_bot or {}).get("nivel") == "exploracion",
        "pract_n": len(rs), "pract_prom": (sum(rs) / len(rs)) if rs else 0.0,
    }


def listo(p):
    if p["ops"] < UMBRAL_OPS_OOS:
        return False
    if p["exploracion"] and not (p["pract_n"] >= 5 and p["pract_prom"] > 0):
        return False
    if p["neto_pct"] <= 0:
        return False
    if p["pf"] < 1.1:
        return False
    return True


# ------------------------- métricas de equipo y de cartera -------------------------
def serie_equipo(team, scale):
    """Suma de los retornos diarios de los miembros, escalada al riesgo real."""
    d = {}
    for p in team:
        for f, r in p["diarios"].items():
            d[f] = d.get(f, 0.0) + r * scale
    return d


def dd_net(serie):
    """Peor caída (%) y neto final (%) de una serie de retornos diarios (equity aditivo, como el examen)."""
    eq = pico = peor = 0.0
    for f in sorted(serie):
        eq += serie[f]
        pico = max(pico, eq)
        peor = max(peor, pico - eq)
    return peor * 100, eq * 100


def pf_equipo(team):
    pos = neg = 0.0
    for p in team:
        for (_, _, r) in p["trades"]:
            if r >= 0:
                pos += r
            else:
                neg += r
    return pos / abs(neg) if neg < 0 else 999.0


def ops_equipo(team):
    return sum(len(p["trades"]) for p in team)


def serie_cartera(series_list):
    """Cartera de N cuentas de igual tamaño: promedio de los retornos de cada cuenta por día."""
    n = len(series_list)
    fechas = set()
    for s in series_list:
        fechas |= set(s)
    return {f: sum(s.get(f, 0.0) for s in series_list) / n for f in fechas}


def corr_media_entre(series_list):
    """Correlación promedio entre pares de instancias."""
    cs = []
    for i in range(len(series_list)):
        for j in range(i + 1, len(series_list)):
            cs.append(C.correlacion(series_list[i], series_list[j]))
    return (sum(cs) / len(cs)) if cs else 0.0


def mejor_clima(p):
    c = p["clima"]
    opts = [(c[k]["r"], k) for k in ("alcista", "bajista", "lateral") if c.get(k) and c[k].get("n", 0) > 0]
    return max(opts)[1] if opts else "mixto"


def construir_complementarios(pool, max_corr, max_moneda, tam):
    """4 equipos especializados por clima, del pool con evidencia. Sin solapar estrategias entre equipos."""
    pool = sorted(pool, key=lambda p: p["neto_pct"], reverse=True)
    equipos = {"alcista": [], "bajista": [], "lateral": [], "mixto": []}
    usados = set()

    def cabe(team, p):
        if len(team) >= tam:
            return False
        if sum(1 for q in team if q["moneda"] == p["moneda"]) >= max_moneda:
            return False
        for q in team:
            if abs(C.correlacion(p["diarios"], q["diarios"])) >= max_corr:
                return False
        return True

    # 1) cada estrategia a su mejor clima
    for p in pool:
        k = mejor_clima(p)
        if k != "mixto" and cabe(equipos[k], p):
            equipos[k].append(p)
            usados.add(p["id"])
    # 2) relleno del equipo mixto con lo que quede (por neto)
    for p in pool:
        if p["id"] in usados:
            continue
        if cabe(equipos["mixto"], p):
            equipos["mixto"].append(p)
            usados.add(p["id"])
    # 3) completar equipos cortos con lo que sobre, sin repetir estrategias
    for k in ("alcista", "bajista", "lateral", "mixto"):
        for p in pool:
            if len(equipos[k]) >= tam:
                break
            if p["id"] in usados:
                continue
            if cabe(equipos[k], p):
                equipos[k].append(p)
                usados.add(p["id"])
    return equipos, usados


# ------------------------- principal -------------------------
def main():
    cfg = cargar_config()
    max_corr = float((cfg.get("liga") or {}).get("max_correlacion", 0.5))
    max_moneda = int((cfg.get("liga") or {}).get("max_titulares_por_moneda", 2))

    vivo = os.getenv("FABRICA_VIVO") or (cfg.get("datos") or {}).get("vivo") or ""
    ruta = os.path.join(vivo, "estado_liga.json") if vivo else ""
    if not ruta or not os.path.exists(ruta):
        print("⚠️ No encontré el estado en vivo (estado_liga.json). Corré esto en el servidor. No invento datos.")
        return
    estado = json.load(open(ruta, encoding="utf-8"))
    bots = estado.get("bots", {})
    carpeta = carpeta_banco(cfg)

    print("🔬 ESTUDIO DE ESCALABILIDAD — ¿4 sistemas complementarios vs 4 copias iguales? · SOLO LECTURA, no toca nada")
    print(f"Riesgo por operación (fijo): {RIESGO}% · equipos de {TAM_EQUIPO} · instancias objetivo: {N_INSTANCIAS}")
    print("Todo FUERA DE MUESTRA, neto de comisión/slippage/funding.\n")

    # perfilar todos los bots vivos (titulares + suplentes)
    perfiles = []
    for b in bots.values():
        ruta_b = os.path.join(carpeta, f"{b.get('id')}.json")
        if not os.path.exists(ruta_b):
            continue
        try:
            reg = json.load(open(ruta_b, encoding="utf-8"))
            perfiles.append(perfil_oos(cfg, reg, b))
        except Exception as e:  # noqa: BLE001
            print(f"  ✗ {b.get('id')} {b.get('simbolo')} {b.get('tf')}: no se pudo reconstruir ({e})")
    if not perfiles:
        print("❌ No pude reconstruir ninguna estrategia. Sin base.")
        return

    titulares = [p for p in perfiles if p["rol"] == "titular"]
    if len(titulares) < TAM_EQUIPO:
        print(f"⚠️ Reconstruí {len(titulares)} titulares (esperaba {TAM_EQUIPO}). Sigo con los que hay.")
    pool = [p for p in perfiles if listo(p)]
    pool_ids = {p["id"] for p in pool}
    # los titulares entran al pool aunque tengan pocas ops (son los que ya operan)
    for t in titulares:
        if t["id"] not in pool_ids:
            pool.append(t)
            pool_ids.add(t["id"])

    necesarias = N_INSTANCIAS * TAM_EQUIPO
    print(f"━━━ INVENTARIO DE ESTRATEGIAS ━━━")
    print(f"  Con evidencia OOS suficiente (≥{UMBRAL_OPS_OOS} ops, neto>0, PF≥1.1): {len(pool)}")
    print(f"  Para 4 equipos DISTINTOS de {TAM_EQUIPO} sin repetir hacen falta: {necesarias}")
    if len(pool) < necesarias:
        print(f"  ⚠️ Faltan {necesarias - len(pool)}. No alcanza para 4 equipos totalmente distintos y fuertes.")
    else:
        print(f"  ✓ Alcanza el número para 4 equipos distintos.")
    print()

    scale = RIESGO  # base de riesgo = 1.0 → factor = 0.30

    # ---- OPCIÓN A: 4 COPIAS de los titulares ----
    s_tit = serie_equipo(titulares, scale)
    dd_tit, net_tit = dd_net(s_tit)
    pf_tit = pf_equipo(titulares)
    # 4 copias idénticas → correlación 1.0, cartera = una sola instancia
    print("━━━ OPCIÓN A — 4 COPIAS de los 8 titulares (lo que escalar 'tal cual' significa) ━━━")
    print(f"  Cada cuenta (idéntica): neto {net_tit:+.1f}% · PF {pf_tit:.2f} · peor caída −{dd_tit:.1f}% · {ops_equipo(titulares)} ops")
    print(f"  Correlación entre las 4 instancias: 1.00 (son la misma estrategia)")
    print(f"  CARTERA combinada (4 cuentas): neto {net_tit:+.1f}% · peor caída −{dd_tit:.1f}%")
    print(f"  → Diversificación: NINGUNA. Si el sistema tiene un mal mes, las 4 cuentas caen juntas.\n")

    # ---- OPCIÓN B: 4 equipos COMPLEMENTARIOS ----
    equipos, usados = construir_complementarios(pool, max_corr, max_moneda, TAM_EQUIPO)
    print("━━━ OPCIÓN B — 4 equipos DISTINTOS, especializados por clima ━━━")
    series_b = []
    etiquetas = []
    algun_corto = False
    for k in ("alcista", "bajista", "lateral", "mixto"):
        eq = equipos[k]
        if not eq:
            print(f"  [{k}] vacío (no quedaron estrategias con evidencia para este equipo).")
            continue
        s = serie_equipo(eq, scale)
        dd, net = dd_net(s)
        series_b.append(s)
        etiquetas.append(k)
        corto = " ⚠️ CORTO" if len(eq) < TAM_EQUIPO else ""
        if len(eq) < TAM_EQUIPO:
            algun_corto = True
        monedas = ",".join(sorted({p["moneda"] for p in eq}))
        print(f"  [{k:8s}] {len(eq)}/{TAM_EQUIPO}{corto} · neto {net:+.1f}% · PF {pf_equipo(eq):.2f} · "
              f"peor caída −{dd:.1f}% · {ops_equipo(eq)} ops · monedas: {monedas}")
    print(f"  Estrategias distintas usadas en total: {len(usados)} de {len(pool)} disponibles")

    if len(series_b) >= 2:
        corr_b = corr_media_entre(series_b)
        s_cart_b = serie_cartera(series_b)
        dd_cart_b, net_cart_b = dd_net(s_cart_b)
        print(f"  Correlación PROMEDIO entre instancias: {corr_b:.2f}")
        print(f"  CARTERA combinada ({len(series_b)} cuentas): neto {net_cart_b:+.1f}% · peor caída −{dd_cart_b:.1f}%\n")
    else:
        print("  No hay equipos suficientes para medir correlación/cartera.\n")
        corr_b = None
        dd_cart_b = net_cart_b = None

    # ---- COMPARACIÓN ----
    print("━━━ COMPARACIÓN (lo que importa para decidir) ━━━")
    print(f"  {'':22s}{'4 COPIAS':>14s}{'4 COMPLEMENT.':>16s}")
    print(f"  {'Correlación entre inst.':22s}{'1.00':>14s}{(f'{corr_b:.2f}' if corr_b is not None else '—'):>16s}")
    print(f"  {'Caída combinada':22s}{f'-{dd_tit:.1f}%':>14s}{(f'-{dd_cart_b:.1f}%' if dd_cart_b is not None else '—'):>16s}")
    print(f"  {'Neto combinado':22s}{f'+{net_tit:.1f}%':>14s}{(f'{net_cart_b:+.1f}%' if net_cart_b is not None else '—'):>16s}")
    print()
    if dd_cart_b is not None:
        alivio = dd_tit - dd_cart_b
        print("━━━ VEREDICTO (honesto) ━━━")
        if corr_b is not None and corr_b < 0.6 and alivio > 0.3:
            print(f"  • Los 4 equipos complementarios bajan la correlación (1.00 → {corr_b:.2f}) y la caída combinada")
            print(f"    de la cartera (−{dd_tit:.1f}% → −{dd_cart_b:.1f}%, alivio {alivio:.1f} pts). SÍ diversifica.")
        else:
            print(f"  • La diversificación es CHICA (correlación {corr_b:.2f}, alivio de caída {alivio:.1f} pts).")
        print(f"  • El riesgo POR CUENTA no sube: cada instancia sigue a {RIESGO}%, 8 titulares, tope 3% simultáneo.")
        if algun_corto or len(usados) < necesarias:
            print(f"  • LÍMITE REAL: no hay inventario para 4 equipos fuertes y distintos ({len(usados)}/{necesarias} estrategias).")
            print(f"    Equipos cortos = más débiles. El cuello de botella es la cantidad de estrategias con evidencia,")
            print(f"    NO el hardware del VPS. Escalar a 4 cuentas distintas exige antes fabricar más estrategias buenas.")
        print()

    print("━━━ LIMITACIONES ━━━")
    print("• Fuera de muestra, pero ventanas por estrategia cortas: PF/drawdown con pocas ops son ruidosos.")
    print("• La 'cartera' asume 4 cuentas de igual tamaño y reglas de riesgo por cuenta (no un riesgo global único).")
    print("• La especialización por clima usa el clima pasado; el clima futuro puede repartirse distinto.")
    print("• Esto NO mide RAM/CPU reales de 4 instancias (eso exige cargar el VPS). Es la parte de ESTRATEGIA.")
    print("• Nada de esto se aplicó. Es un estudio. Nada cambió en Nexaris.")


if __name__ == "__main__":
    main()
