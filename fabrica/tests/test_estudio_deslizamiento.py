"""Estudio de deslizamiento: solo lectura, re-examina el banco a 0,020% vs 0,045%. Tests de los ayudantes
puros (no necesitan velas ni banco)."""
from fabrica import estudio_deslizamiento as ed


CFG = {
    "costos": {"comision_pct": 0.05, "slippage_pct": 0.02, "usar_funding": True, "slippage_stop_pct": 0.03},
    "filtros": {"max_drawdown_pct": 20.0},
    "examen": {"min_operaciones": 10, "min_profit_factor": 1.1},
    "exploracion": {"examen": {"min_operaciones": 5, "min_profit_factor": 1.0}},
}


def _metricas(ops=30, retorno=5.0, pf=1.4, dd=10.0):
    return {"operaciones": ops, "retorno_pct": retorno, "profit_factor": pf, "max_drawdown_pct": dd}


def test_nuevo_exige_mas_que_base():
    assert ed.SLIP_NUEVO > ed.SLIP_BASE


def test_costos_solo_cambia_deslizamiento():
    base = ed._costos(CFG, ed.SLIP_BASE)
    nuevo = ed._costos(CFG, ed.SLIP_NUEVO)
    # comisión y stop no cambian; solo el deslizamiento por lado
    assert base.comision_pct == nuevo.comision_pct == 0.05
    assert base.slippage_stop_pct == nuevo.slippage_stop_pct == 0.03
    assert base.slippage_pct == 0.0002          # 0,020% -> fracción
    assert nuevo.slippage_pct == 0.00045        # 0,045% -> fracción
    assert nuevo.slippage_pct > base.slippage_pct


def test_pasa_cuando_cumple_todo():
    reg = {"simbolo": "BTC/USDT:USDT", "tf": "1h"}
    pasa, motivos = ed._pasa(CFG, reg, _metricas())
    assert pasa and motivos == []


def test_no_pasa_por_cada_motivo():
    reg = {"simbolo": "BTC/USDT:USDT", "tf": "1h"}
    assert not ed._pasa(CFG, reg, _metricas(ops=3))[0]          # pocas operaciones
    assert not ed._pasa(CFG, reg, _metricas(retorno=-1.0))[0]   # perdió plata
    assert not ed._pasa(CFG, reg, _metricas(pf=1.0))[0]         # profit factor bajo
    assert not ed._pasa(CFG, reg, _metricas(dd=25.0))[0]        # cayó más de lo previsto


def test_umbral_exploracion_es_mas_flojo():
    reg = {"simbolo": "BTC/USDT:USDT", "tf": "1h", "nivel": "exploracion"}
    # 6 operaciones y PF 1.05: reprueba en estricto (10/1.1) pero aprueba en exploración (5/1.0)
    m = _metricas(ops=6, pf=1.05)
    assert ed._pasa(CFG, reg, m)[0]
    assert not ed._pasa(CFG, {"simbolo": "BTC/USDT:USDT", "tf": "1h"}, m)[0]


def test_caida_prevista_usa_montecarlo_si_existe():
    reg = {"simbolo": "BTC/USDT:USDT", "tf": "1h", "montecarlo": {"drawdown_p95_pct": 30.0}}
    # dd 25 pasa el tope propio de la estrategia (30) aunque supere el genérico (20)
    assert ed._pasa(CFG, reg, _metricas(dd=25.0))[0]
    assert not ed._pasa(CFG, {"simbolo": "BTC/USDT:USDT", "tf": "1h"}, _metricas(dd=25.0))[0]
