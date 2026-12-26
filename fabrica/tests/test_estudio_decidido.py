"""Tests de la lógica pura de estudio_decidido (no necesita velas: trabaja sobre operaciones y estrategias)."""
import numpy as np
import pandas as pd

from fabrica import estudio_decidido as ED

DIA = 86_400_000


def _cfg():
    return {
        "riesgo": {"riesgo_por_operacion_pct": 1.0, "riesgo_total_max_pct": 3.0, "apalancamiento_max": 3},
        "fondeo": {"meta_pct": 10, "perdida_dia_pct": 4, "perdida_total_pct": 6,
                   "taper_piso": 0.25, "riesgo_pct": 0.3},
        "clima": {"activo": True, "min_ops_pruebas": 20},
    }


def test_params_mantiene_riesgo_y_exposicion():
    p = ED._params(_cfg())
    assert p["riesgo"] == 0.3 and p["riesgo_frac"] == 0.003
    assert p["max_abierto"] == 3.0
    assert p["clima_activo"] is True and p["min_ops_pruebas"] == 20


def test_un_filtro_sacable_detecta_confirmacion():
    est = {"reglas": [{"tipo": "cruce_medias"}, {"tipo": "adx_filtro", "op": ">", "nivel": 20}]}
    assert ED._un_filtro_sacable(est) == 1
    # sin filtros de confirmación (solo disparador)
    assert ED._un_filtro_sacable({"reglas": [{"tipo": "cruce_medias"}]}) == -1
    # la regla 0 nunca se saca aunque fuese un filtro
    assert ED._un_filtro_sacable({"reglas": [{"tipo": "tendencia"}]}) == -1


def test_sin_un_filtro_saca_confirmacion_y_conserva_disparador():
    est = {"lado": "ambos",
           "reglas": [{"tipo": "ruptura_donchian", "n": 20}, {"tipo": "volumen_filtro", "mult": 1.5}],
           "salidas": {"stop_tipo": "atr"}}
    relax, quitado = ED._sin_un_filtro(est)
    assert quitado["tipo"] == "volumen_filtro"
    assert [c["tipo"] for c in relax["reglas"]] == ["ruptura_donchian"]
    assert relax["salidas"] == est["salidas"] and relax["lado"] == "ambos"
    # original intacto
    assert len(est["reglas"]) == 2


def test_sin_un_filtro_sin_confirmacion_devuelve_none():
    relax, quitado = ED._sin_un_filtro({"reglas": [{"tipo": "cruce_medias"}]})
    assert relax is None and quitado is None


def test_climas_bloqueados_solo_perdedores_con_muestra():
    por_clima = {"alcista": {"n": 25, "r": -0.1}, "bajista": {"n": 30, "r": 0.2},
                 "lateral": {"n": 10, "r": -0.5}}  # lateral: muy pocas ops → no se bloquea
    assert ED._climas_bloqueados(por_clima, 20) == {"alcista"}
    assert ED._climas_bloqueados({}, 20) == set()


def test_gated_saca_climas_bloqueados():
    ops = pd.DataFrame({"entrada_ts": [1, 2, 3], "salida_ts": [10, 20, 30], "r": [1.0, -1.0, 0.5],
                        "clima": ["alcista", "bajista", "alcista"]})
    g = ED._gated(ops, {"alcista"})
    assert list(g["clima"]) == ["bajista"]
    # sin climas bloqueados, no toca nada
    assert len(ED._gated(ops, set())) == 3


def _serie(n, r, offset=0):
    return pd.DataFrame({"entrada_ts": [(i + offset) * DIA for i in range(1, n + 1)],
                         "salida_ts": [(i + offset) * DIA + 1000 for i in range(1, n + 1)],
                         "r": [r] * n, "velas": [5] * n, "motivo": ["tp"] * n})


def test_medir_vacio_es_none():
    p = ED._params(_cfg())
    assert ED.medir(None, p) is None
    assert ED.medir(_serie(0, 1.0), p) is None


def test_medir_signo_neto():
    p = ED._params(_cfg())
    mg = ED.medir(_serie(30, 0.5), p)
    mp = ED.medir(_serie(30, -0.5), p)
    assert mg["neto_pct"] > 0 and mp["neto_pct"] < 0
    assert mg["operaciones"] > 0


def test_juntar_concatena_y_conserva_columnas():
    a = _serie(3, 0.2); a["clima"] = "alcista"
    b = _serie(2, -0.1); b["clima"] = "bajista"
    j = ED._juntar([a, b])
    assert len(j) == 5 and "clima" in j.columns
    assert len(ED._juntar([None, _serie(0, 1.0)])) == 0
