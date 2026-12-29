"""EL MARTÍN FIERRO DE NEXARIS — estudio definitivo de decisión (SOLO LECTURA).

Un único estudio para decidir a fin de enero: CONTINUAR, REESTRUCTURAR o CERRAR. No agrega estrategias, no
toca el bot, no cambia el riesgo 0.30%, no cambia los 8 titulares ni la exposición máxima 3%. No opera, no
despliega. Reúne en un solo lugar lo que John pidió, con NÚMEROS REALES (los produce el servidor, donde están
las velas; en el sandbox no hay datos y el estudio lo dice en vez de inventar nada):

  1. Las 19 familias de disparadores de la fábrica, medidas contra los 8 titulares actuales.
  2. Rentabilidad NETA real: comisión + funding + slippage (los aplica el motor en cada operación).
  3. Profit Factor, drawdown, cantidad de operaciones y estabilidad (dos mitades del período reservado).
  4. Fuera de muestra (se elige en entrenamiento, se mide en lo reservado) y por clima (alcista/bajista/lateral).
  5. Correlación de cada familia con el equipo (para no duplicar exposición).
  6. CORRECCIÓN POR SOBREAJUSTE: Deflated Sharpe Ratio (Bailey & López de Prado, 2014). Ajusta el Sharpe por
     la CANTIDAD de combinaciones probadas, por el largo de la muestra y por la asimetría/colas de los retornos.
     Responde la pregunta central de John: ¿la fábrica encontró una ventaja real, o eligió una ganadora por
     azar después de probar miles de combinaciones?
  7. Qué titular conviene reemplazar —si hay evidencia suficiente—, reemplazo 1 a 1, siempre 8, misma exposición.

POR QUÉ ESTO Y NO OTRO ESTUDIO: la literatura sobre cripto (p. ej. "How Much Sharpe is Illusory?", 2024, 137
perpetuos de Binance 2020-2024) muestra que la evaluación ingenua infla el Sharpe ~3.6× y que, tras deflación,
casi ningún factor sobrevive. Por eso acá la vara es el Sharpe DEFLADO, no el Sharpe crudo.

HONESTIDAD sobre la cantidad de pruebas: este estudio hace una búsqueda aleatoria con un número EXPLÍCITO de
combinaciones por familia (así la corrección por sobreajuste es exacta). La fábrica en vivo prueba todavía MÁS
(genético sobre muchas generaciones), así que el "descuento" real por sobreajuste es al menos tan grande como
el de acá: es una cota conservadora, nunca optimista.

Uso (en el servidor, donde están las velas):
  docker exec $(docker ps -q -f name=orangutanjh_fabrica | head -1) \\
    sh -c 'PYTHONPATH="$PWD" python -m fabrica.estudio_martin_fierro'
  (tarda varios minutos; se puede acotar con FABRICA_MF_N y FABRICA_MF_FAMILIAS)
"""
import math
import os

import numpy as np

from fabrica.config import cargar_config
from fabrica import cuenta as C
from fabrica import estrategia as E
from fabrica import generador as G
# estudio_rentables (ER) trae la maquinaria YA PROBADA del examen de fondeo (no la reescribimos) y además
# parchea E.condicion con los gatillos nuevos EN MEMORIA; acá recorremos los 19 disparadores REALES, así que
# ese parche no afecta nada. integrar_candidata (IC) trae la reconstrucción de titulares y los reemplazos 1 a 1.
from fabrica import estudio_rentables as ER
from fabrica import estudio_integrar_candidata as IC

MARCA_RESUMEN = "RESUMEN:"

# Parámetros de la búsqueda (iguales en espíritu a la fábrica; acotables por entorno para el tiempo del VPS).
N_CANDIDATOS = int(os.getenv("FABRICA_MF_N", "60"))   # combinaciones por familia y por símbolo (búsqueda aleatoria)
MAX_FILTROS = 2
MIN_OPS_OOS = ER.MIN_OPS_OOS                            # 40: operaciones fuera de muestra para tomarlo en serio
DSR_OK = 0.95          # Sharpe deflado por encima de esto = ventaja real tras corregir por sobreajuste
PSR0_FRAGIL = 0.90     # prob. de Sharpe>0 sin corregir: por encima = hay señal, aunque no sobreviva la deflación
# Cantidad de combinaciones que la fábrica probó para elegir a los titulares (ESTIMACIÓN, configurable). Se usa
# solo para DEFLAR el Sharpe del equipo. Es grande a propósito: si el equipo sobrevive a esta deflación, es sólido.
N_PRUEBAS_FABRICA = int(os.getenv("FABRICA_MF_PRUEBAS_FABRICA", "100000"))

FAMILIAS = [s.strip() for s in os.getenv("FABRICA_MF_FAMILIAS", ",".join(E.DISPARADORES)).split(",") if s.strip()]

_EULER = 0.5772156649015329


# ------------------------- matemática del Sharpe deflado (pura, testeable) -------------------------
def _phi(x: float) -> float:
    """Función de distribución acumulada normal estándar."""
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def _phi_inv(p: float) -> float:
    """Inversa de la normal estándar (algoritmo de Acklam). p en (0,1)."""
    if p <= 0.0:
        return -math.inf
    if p >= 1.0:
        return math.inf
    a = [-3.969683028665376e+01, 2.209460984245205e+02, -2.759285104469687e+02,
         1.383577518672690e+02, -3.066479806614716e+01, 2.506628277459239e+00]
    b = [-5.447609879822406e+01, 1.615858368580409e+02, -1.556989798598866e+02,
         6.680131188771972e+01, -1.328068155288572e+01]
    c = [-7.784894002430293e-03, -3.223964580411365e-01, -2.400758277161838e+00,
         -2.549732539343734e+00, 4.374664141464968e+00, 2.938163982698783e+00]
    d = [7.784695709041462e-03, 3.224671290700398e-01, 2.445134137142996e+00, 3.754408661907416e+00]
    plow, phigh = 0.02425, 1 - 0.02425
    if p < plow:
        q = math.sqrt(-2 * math.log(p))
        return (((((c[0] * q + c[1]) * q + c[2]) * q + c[3]) * q + c[4]) * q + c[5]) / \
               ((((d[0] * q + d[1]) * q + d[2]) * q + d[3]) * q + 1)
    if p <= phigh:
        q = p - 0.5
        r = q * q
        return (((((a[0] * r + a[1]) * r + a[2]) * r + a[3]) * r + a[4]) * r + a[5]) * q / \
               (((((b[0] * r + b[1]) * r + b[2]) * r + b[3]) * r + b[4]) * r + 1)
    q = math.sqrt(-2 * math.log(1 - p))
    return -(((((c[0] * q + c[1]) * q + c[2]) * q + c[3]) * q + c[4]) * q + c[5]) / \
            ((((d[0] * q + d[1]) * q + d[2]) * q + d[3]) * q + 1)


def _sharpe(rets) -> float:
    """Sharpe por operación (sin anualizar): media / desvío de los retornos por operación."""
    r = np.asarray(rets, dtype=float)
    if len(r) < 2:
        return 0.0
    s = r.std(ddof=1)
    return float(r.mean() / s) if s > 1e-12 else 0.0


def _skew_kurt(rets):
    """Asimetría (g3) y curtosis de Pearson (g4; 3 = normal) de los retornos por operación."""
    r = np.asarray(rets, dtype=float)
    n = len(r)
    if n < 4:
        return 0.0, 3.0
    s = r.std()  # poblacional
    if s == 0:
        return 0.0, 3.0
    m = r.mean()
    g3 = float(((r - m) ** 3).mean() / s ** 3)
    g4 = float(((r - m) ** 4).mean() / s ** 4)
    return g3, g4


def sr0_esperado(var_trials: float, n_trials: int) -> float:
    """Sharpe máximo ESPERADO por puro azar tras probar n_trials combinaciones (el 'piso' a superar).
    var_trials = varianza de los Sharpe de las combinaciones probadas. Fórmula de López de Prado."""
    if n_trials <= 1 or var_trials <= 0:
        return 0.0
    a = _phi_inv(1 - 1.0 / n_trials)
    b = _phi_inv(1 - 1.0 / (n_trials * math.e))
    return math.sqrt(var_trials) * ((1 - _EULER) * a + _EULER * b)


def psr(sr: float, sr_ref: float, T: int, g3: float, g4: float) -> float:
    """Probabilistic Sharpe Ratio: prob. de que el Sharpe verdadero supere sr_ref, dado el tamaño de muestra T
    y la forma (asimetría/curtosis) de los retornos."""
    if T < 2:
        return 0.0
    denom = 1.0 - g3 * sr + (g4 - 1.0) / 4.0 * sr * sr
    denom = math.sqrt(denom) if denom > 1e-12 else 1e-6
    return _phi((sr - sr_ref) * math.sqrt(T - 1) / denom)


def dsr(sr_oos: float, var_trials: float, n_trials: int, T: int, g3: float, g4: float) -> float:
    """Deflated Sharpe Ratio: PSR tomando como referencia el Sharpe que saldría por azar de n_trials pruebas.
    > DSR_OK ⇒ la ventaja es real tras corregir por sobreajuste; cerca de 0 ⇒ indistinguible del azar."""
    return psr(sr_oos, sr0_esperado(var_trials, n_trials), T, g3, g4)


# ------------------------- generación por familia -------------------------
def candidata_de_familia(rng, tipo: str, max_filtros: int = MAX_FILTROS) -> dict:
    """Una estrategia aleatoria con el disparador FIJADO a `tipo` (más 0..max_filtros filtros reales)."""
    reglas = [E.condicion_aleatoria(rng, tipo)]
    nf = int(rng.integers(0, max_filtros + 1))
    for tf in rng.choice(E.FILTROS, nf, replace=False):
        reglas.append(E.condicion_aleatoria(rng, str(tf)))
    return {"lado": E._elegir(rng, ["ambos", "ambos", "long", "short"]), "reglas": reglas,
            "salidas": E.salidas_aleatorias(rng)}


def _trades_de_ops(ops):
    return [(int(a), int(s), float(r)) for a, s, r in
            zip(ops["entrada_ts"], ops["salida_ts"], ops["retorno"])] if len(ops) else []


def buscar_familia(tits, tipo: str):
    """Para una familia: en cada símbolo de los titulares prueba N_CANDIDATOS combinaciones (elige en
    ENTRENAMIENTO por fitness de la fábrica), y se queda con la MEJOR colocación. Mide esa mejor FUERA DE
    MUESTRA. Junta los Sharpe de TODAS las combinaciones probadas (para deflar). Devuelve dict o None."""
    unicos = {}
    for t in tits:
        unicos.setdefault((t["simbolo"], t["tf"]), t)
    sharpes_is = []     # Sharpe en entrenamiento de cada combinación probada (pool de selección)
    n_trials = 0
    mejor = None        # (fitness, est, simbolo, tf, inicio, ev)
    for (simbolo, tf), t in unicos.items():
        ev, inicio = t["ev"], t["inicio"]
        rng = np.random.default_rng(abs(hash((tipo, simbolo, tf))) % (2 ** 32))
        for _ in range(N_CANDIDATOS):
            est = candidata_de_familia(rng, tipo)
            try:
                res = ev.correr(est, hasta=inicio)
                m = res.metricas
                ops_is = res.operaciones
            except Exception:  # noqa: BLE001 - una estrategia rota no frena el estudio
                continue
            n_trials += 1
            if len(ops_is) >= 2:
                sharpes_is.append(_sharpe(ops_is["retorno"]))
            if m["operaciones"] < ER.MIN_ACEPTA_IS or m["retorno_pct"] <= 0:
                continue
            fit = G.fitness(m, est, ER.MIN_OPS_IS)
            if mejor is None or fit > mejor[0]:
                mejor = (fit, est, simbolo, tf, inicio, ev)
    if mejor is None or n_trials == 0:
        return {"tipo": tipo, "n_trials": n_trials, "viable": False,
                "var_trials": float(np.var(sharpes_is)) if len(sharpes_is) > 1 else 0.0}

    _, est, simbolo, tf, inicio, ev = mejor
    ops = ev.correr(est, desde=inicio).operaciones
    trades = _trades_de_ops(ops)
    rets = [r for (_, _, r) in trades]
    diarios = __import__("fabrica.examen", fromlist=["retornos_diarios"]).retornos_diarios(ops) if len(ops) else {}
    var_trials = float(np.var(sharpes_is)) if len(sharpes_is) > 1 else 0.0
    dd, net = ER.dd_net(ER.combinar([diarios], ER.RIESGO))
    sr = _sharpe(rets)
    g3, g4 = _skew_kurt(rets)
    # estabilidad: positivo en las dos mitades (por tiempo de salida)
    orden = sorted(trades, key=lambda x: x[1])
    mitad = len(orden) // 2
    net1 = sum(r for (_, _, r) in orden[:mitad]) * ER.RIESGO * 100
    net2 = sum(r for (_, _, r) in orden[mitad:]) * ER.RIESGO * 100
    return {
        "tipo": tipo, "viable": len(trades) > 0, "simbolo": simbolo, "tf": tf,
        "moneda": IC._moneda(simbolo), "est": est, "trades": trades, "diarios": diarios,
        "ops": len(trades), "net": net, "dd": dd, "pf": ER.pf_de(rets),
        "sharpe": sr, "net1": net1, "net2": net2,
        "n_trials": n_trials, "var_trials": var_trials,
        "dsr": dsr(sr, var_trials, n_trials, len(rets), g3, g4),
        "psr0": psr(sr, 0.0, len(rets), g3, g4),
    }


# ------------------------- clima (regímenes) -------------------------
def regimen_de_trades(trades, clima_serie) -> dict:
    """{clima: {'n', 'r_total', 'r_prom'}} de una lista de trades (t_open, t_close, r), por el clima al entrar."""
    if not trades or clima_serie is None or len(clima_serie) == 0:
        return {}
    from fabrica.clima import clima_en, CLIMAS
    ent = np.array([a for (a, _, _) in trades], dtype="int64")
    r = np.array([x for (_, _, x) in trades], dtype=float)
    climas = clima_en(ent, clima_serie)
    out = {}
    for c in CLIMAS:
        m = climas == c
        if m.any():
            out[c] = {"n": int(m.sum()), "r_total": float(r[m].sum()), "r_prom": float(r[m].mean())}
    return out


# ------------------------- veredicto (puro, testeable) -------------------------
def decidir(equipo: dict, familias: list) -> dict:
    """Regla de decisión a partir de los NÚMEROS REALES. Devuelve {veredicto, motivos}.

      CONTINUAR    — el equipo muestra ventaja real fuera de muestra que SOBREVIVE a la deflación (DSR≥DSR_OK),
                     o alguna familia sobreviviente mejora el equipo sin subir exposición.
      REESTRUCTURAR— hay señal positiva fuera de muestra, pero la composición actual no está probada: el equipo
                     es positivo pero frágil (no sobrevive la deflación), o una familia supera a un titular.
      CERRAR       — nada positivo sobrevive: ni el equipo ni ninguna familia muestran ventaja distinguible del
                     azar tras corregir por las miles de combinaciones probadas.
    """
    equipo_real = equipo.get("net_oos", 0) > 0 and equipo.get("dsr", 0) >= DSR_OK
    equipo_fragil = equipo.get("net_oos", 0) > 0 and equipo.get("psr0", 0) >= PSR0_FRAGIL
    familia_gana = any(f.get("reemplaza") and f.get("dsr", 0) >= DSR_OK for f in familias)
    familia_sobrevive = any(f.get("dsr", 0) >= DSR_OK for f in familias)

    motivos = []
    if equipo_real:
        motivos.append(f"El equipo es positivo fuera de muestra (neto {equipo['net_oos']:+.1f}%) y su Sharpe "
                       f"SOBREVIVE a la deflación (DSR {equipo['dsr']:.2f} ≥ {DSR_OK}).")
    if familia_gana:
        motivos.append("Hay una familia que, corrigiendo por sobreajuste, mejora el equipo reemplazando a un titular.")

    if equipo_real or familia_gana:
        ver = "CONTINUAR"
    elif equipo_fragil or familia_sobrevive:
        ver = "REESTRUCTURAR"
        if equipo_fragil and not equipo_real:
            motivos.append(f"El equipo es positivo fuera de muestra (neto {equipo['net_oos']:+.1f}%) pero NO "
                           f"sobrevive la deflación (DSR {equipo['dsr']:.2f} < {DSR_OK}): señal frágil, no probada.")
        if familia_sobrevive and not familia_gana:
            motivos.append("Alguna familia sobrevive la deflación pero no mejora al equipo tal cual: conviene "
                           "revisar la composición, no necesariamente sumar.")
    else:
        ver = "CERRAR"
        motivos.append(f"Ni el equipo (neto fuera de muestra {equipo.get('net_oos', 0):+.1f}%, DSR "
                       f"{equipo.get('dsr', 0):.2f}) ni ninguna familia muestran ventaja que sobreviva a corregir "
                       "por las miles de combinaciones probadas. El resultado es indistinguible del azar.")
    return {"veredicto": ver, "motivos": motivos}


# ------------------------- orquestación -------------------------
def correr(cfg) -> dict:
    tits = IC._reconstruir_titulares(cfg)
    if tits is None:
        return {"error": "sin_estado"}
    if not tits:
        return {"error": "sin_titulares"}

    from fabrica.examen import retornos_diarios  # noqa: F401 (usado indirectamente en buscar_familia)
    from fabrica.probar_mejoras import _clima_serie
    clima_serie = _clima_serie(cfg)
    p = IC._params_fondeo(cfg)
    max_por_moneda = int((cfg.get("liga") or {}).get("max_titulares_por_moneda", 2))

    # ---- Equipo actual (baseline), fuera de muestra ya que los titulares se reconstruyen DESDE el corte de examen.
    base_trades = [tr for t in tits for tr in t["trades"]]
    base_rets = [r for (_, _, r) in base_trades]
    base_diarios = ER.combinar([t["diarios"] for t in tits], ER.RIESGO)
    base_dd, base_net = ER.dd_net(base_diarios)
    base_f = IC._fondeo(base_trades, p)
    base_sr = _sharpe(base_rets)
    bg3, bg4 = _skew_kurt(base_rets)
    # para deflar el equipo usamos como "varianza de pruebas" una proxy del mismo generador (se completa abajo)
    equipo = {
        "n": len(tits), "ops": len(base_trades), "net_oos": base_net, "dd": base_dd, "pf": ER.pf_de(base_rets),
        "sharpe": base_sr, "pasa": base_f["pct_aprueba"], "rompe": base_f["pct_rompe"],
        "psr0": psr(base_sr, 0.0, len(base_rets), bg3, bg4),
        "regimen": regimen_de_trades(base_trades, clima_serie),
        "g3": bg3, "g4": bg4,
    }

    # ---- Las 19 familias.
    familias = []
    var_pool = []
    for tipo in FAMILIAS:
        try:
            r = buscar_familia(tits, tipo)
        except Exception as e:  # noqa: BLE001
            print(f"  ✗ familia {tipo}: {e}")
            continue
        if r.get("var_trials"):
            var_pool.append(r["var_trials"])
        if not r.get("viable"):
            familias.append({"tipo": tipo, "viable": False})
            continue
        r["corr"] = abs(C.correlacion(r["diarios"], base_diarios))
        r["regimen"] = regimen_de_trades(r["trades"], clima_serie)
        # ¿a qué titular reemplazaría? (1 a 1, siempre 8, misma exposición). Solo informativo si sobrevive deflación.
        swaps = IC._armar_swaps(tits, r["trades"], r["moneda"], base_net, base_dd, base_f, p, max_por_moneda)
        mejor, validos = IC._elegir_mejor(swaps)
        r["mejor_swap"] = mejor
        r["sin_swap_valido"] = not validos
        # mejora el equipo = sobrevive deflación + baja correlación + el reemplazo sube aprobación sin subir rotura
        r["reemplaza"] = bool(r["dsr"] >= DSR_OK and r["corr"] < ER.MAX_CORR
                              and mejor["d_pasa"] > 0 and mejor["d_rompe"] <= 0)
        familias.append(r)

    # Deflación del equipo: varianza de pruebas = mediana de las varianzas observadas en las familias (mismo
    # generador). Es una estimación honesta; N_PRUEBAS_FABRICA es grande a propósito (vara exigente).
    var_equipo = float(np.median(var_pool)) if var_pool else 0.0
    equipo["var_trials"] = var_equipo
    equipo["n_trials_asumido"] = N_PRUEBAS_FABRICA
    equipo["dsr"] = dsr(base_sr, var_equipo, N_PRUEBAS_FABRICA, len(base_rets), bg3, bg4)

    veredicto = decidir(equipo, [f for f in familias if f.get("viable")])
    return {
        "controles": {"riesgo_pct": ER.RIESGO, "exp_max_pct": p["cap_total"], "titulares": len(tits)},
        "equipo": equipo, "familias": familias, "veredicto": veredicto,
        "n_candidatos": N_CANDIDATOS,
    }


# ------------------------- informe -------------------------
def texto(cfg) -> str:
    r = correr(cfg)
    if r.get("error") == "sin_estado":
        return ("🥇 MARTÍN FIERRO — no encontré el estado en vivo (estado_liga.json).\n"
                "Esto corre en el SERVIDOR, donde están las velas. En el sandbox no hay datos: no invento números.")
    if r.get("error") == "sin_titulares":
        return "🥇 MARTÍN FIERRO — no pude reconstruir los titulares del estado en vivo."

    eq, ctr = r["equipo"], r["controles"]
    familias = [f for f in r["familias"] if f.get("viable")]
    no_viables = [f["tipo"] for f in r["familias"] if not f.get("viable")]
    L = ["🥇 EL MARTÍN FIERRO DE NEXARIS — estudio definitivo de decisión (SOLO LECTURA, no toca nada en vivo)",
         f"{ctr['titulares']} titulares · riesgo {ctr['riesgo_pct']:.2f}% · exposición máx {ctr['exp_max_pct']:.0f}% "
         f"(sin cambios) · {r['n_candidatos']} combinaciones por familia y símbolo",
         "Vara: Sharpe DEFLADO (corregido por la cantidad de combinaciones probadas), no el Sharpe crudo.", ""]

    L.append("━━━ EQUIPO ACTUAL (fuera de muestra) ━━━")
    L.append(f"  {eq['ops']} oport · neto {eq['net_oos']:+.1f}% · PF {eq['pf']:.2f} · caída −{eq['dd']:.1f}% · "
             f"fondeo {eq['pasa']:.0f}% aprueba / {eq['rompe']:.0f}% rompe")
    L.append(f"  Sharpe {eq['sharpe']:.3f} · prob. Sharpe>0 sin corregir {eq['psr0']:.2f} · "
             f"Sharpe DEFLADO (asumiendo {eq['n_trials_asumido']:,} pruebas de la fábrica) DSR {eq['dsr']:.2f}")
    if eq["regimen"]:
        clima_txt = " · ".join(f"{c}: {d['n']}op R{d['r_total']:+.1f}" for c, d in eq["regimen"].items())
        L.append(f"  Por clima: {clima_txt}")
    L.append("")

    # Tabla de familias, ordenada por DSR (sobrevive a la deflación primero), luego por neto.
    familias.sort(key=lambda f: (f["dsr"], f["net"]), reverse=True)
    L.append("━━━ LAS 19 FAMILIAS vs EL EQUIPO (fuera de muestra · corregido por sobreajuste) ━━━")
    L.append("  familia: neto · PF · DD · ops · Sharpe · DSR(deflado) · corr equipo · mitades")
    for f in familias:
        marca = "✓ sobrevive" if f["dsr"] >= DSR_OK else ("~ señal" if f["psr0"] >= PSR0_FRAGIL else "✗ azar")
        L.append(f"  [{marca:11s}] {f['tipo']:20s} ({f['simbolo']}/{f['tf']}): neto {f['net']:+.1f}% · "
                 f"PF {f['pf']:.2f} · DD −{f['dd']:.1f}% · {f['ops']}op · Sh {f['sharpe']:.2f} · "
                 f"DSR {f['dsr']:.2f} · corr {f['corr']:.2f} · 1ª {f['net1']:+.1f}/2ª {f['net2']:+.1f}")
    if no_viables:
        L.append(f"  (sin combinación viable en los símbolos de los titulares: {', '.join(no_viables)})")
    L.append("")

    # Reemplazos: solo los que sobreviven la deflación y mejorarían el equipo.
    ganadoras = [f for f in familias if f.get("reemplaza")]
    L.append("━━━ ¿CONVIENE REEMPLAZAR A ALGÚN TITULAR? (1 a 1 · siempre 8 · misma exposición) ━━━")
    if ganadoras:
        for f in ganadoras:
            m = f["mejor_swap"]
            L.append(f"  ✅ {f['tipo']} en {f['simbolo']}/{f['tf']} reemplazaría a {m['saca_simbolo']}: "
                     f"aprueba {m['d_pasa']:+.1f}pts · rotura {m['d_rompe']:+.1f}pts · neto {m['d_net']:+.1f}pts "
                     f"(DSR {f['dsr']:.2f}, corr {f['corr']:.2f}).")
        L.append("  Son candidatas con evidencia que sobrevive al sobreajuste. La decisión final es de John.")
    else:
        L.append("  Ninguna familia supera a un titular con evidencia que sobreviva al sobreajuste. "
                 "Hoy, el equipo actual gana: no hay reemplazo justificado.")
    L.append("")

    v = r["veredicto"]
    L.append("━━━ VEREDICTO SUGERIDO (de los números reales; la decisión del Martín Fierro es de John) ━━━")
    L.append(f"  → {v['veredicto']}")
    for mot in v["motivos"]:
        L.append(f"    · {mot}")
    L.append("")
    L.append("━━━ LÍMITES HONESTOS ━━━")
    L.append(f"• Búsqueda aleatoria de {r['n_candidatos']} por familia/símbolo: la fábrica real prueba MÁS, así que "
             "el descuento por sobreajuste real es al menos tan grande (cota conservadora).")
    L.append("• Una sola ventana fuera de muestra no es el futuro; el DSR corrige por pruebas y por forma, no adivina.")
    L.append("• La deflación del equipo asume una cantidad de pruebas de la fábrica (configurable): es una vara exigente.")
    L.append("• Nada se aplicó: ni motor, ni titulares, ni riesgo, ni exposición. Solo lectura.")

    # ---- RESUMEN para Telegram (lo reenvía el Nexaris Lab) ----
    L.append("")
    L.append(f"{MARCA_RESUMEN} VEREDICTO SUGERIDO: {v['veredicto']}")
    L.append(f"{MARCA_RESUMEN} EQUIPO ACTUAL (fuera de muestra): neto {eq['net_oos']:+.1f}% · PF {eq['pf']:.2f} · "
             f"caída −{eq['dd']:.1f}% · Sharpe {eq['sharpe']:.2f} · DSR {eq['dsr']:.2f}")
    sob = [f for f in familias if f["dsr"] >= DSR_OK]
    L.append(f"{MARCA_RESUMEN} familias que SOBREVIVEN la deflación: {len(sob)}/{len(familias)}"
             + (": " + ", ".join(f"{f['tipo']}(DSR {f['dsr']:.2f})" for f in sob[:4]) if sob else ""))
    for f in familias[:4]:
        L.append(f"{MARCA_RESUMEN}   · {f['tipo']}: neto {f['net']:+.1f}% · DSR {f['dsr']:.2f} · corr {f['corr']:.2f}")
    if ganadoras:
        g = ganadoras[0]
        L.append(f"{MARCA_RESUMEN} reemplazo justificado: {g['tipo']} → saca {g['mejor_swap']['saca_simbolo']} "
                 f"(aprueba {g['mejor_swap']['d_pasa']:+.1f}pts)")
    else:
        L.append(f"{MARCA_RESUMEN} reemplazo justificado: NINGUNO (el equipo actual gana)")
    L.append(f"{MARCA_RESUMEN} Se mantienen {ctr['titulares']} titulares · riesgo {ctr['riesgo_pct']:.2f}% · "
             f"exposición máx {ctr['exp_max_pct']:.0f}% (sin cambios).")
    return "\n".join(L)


def main():
    print(texto(cargar_config()))


if __name__ == "__main__":
    main()
