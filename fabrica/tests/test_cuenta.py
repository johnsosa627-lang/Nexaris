import numpy as np
import pytest

from fabrica import cuenta as C


def test_capital_nunca_sube_solo():
    assert C.capital_base(15, 40) == 15  # ganó, pero el riesgo se sigue calculando sobre 15
    assert C.capital_base(15, 12) == 12  # perdió: arriesga menos
    assert C.capital_base(15, -1) == 0


def test_tamano_y_minimos():
    # 1% de 15 = 0,15 USDT de riesgo; stop a 0,01 por unidad => 15 unidades; a 0,5 => 7,5 USDT
    q, motivo = C.tamano(0.15, 0.01, 0.5, 15, 3, lambda x: round(x, 1), 0.1, 5)
    assert q == pytest.approx(15) and motivo == ""
    # tope de apalancamiento: 3x de 15 = 45 USDT
    q, _ = C.tamano(0.15, 0.0001, 0.5, 15, 3)
    assert q * 0.5 == pytest.approx(45)
    q, motivo = C.tamano(0.15, 0.05, 0.5, 15, 3, None, 0.1, 5)  # 3 unidades = 1,5 USDT < 5
    assert q == 0 and "Binance exige" in motivo
    q, motivo = C.tamano(0.15, 1000, 60000, 15, 3, lambda x: round(x, 3), 0.001, 100)  # BTC con 15 USDT
    assert q == 0 and motivo
    q, motivo = C.tamano(0.15, 1.0, 100, 15, 3, None, 0.1, 500)
    assert q == 0 and "Binance exige al menos 500" in motivo


def test_riesgo_abierto():
    assert C.riesgo_abierto_permitido(0.30, 0.15, 15, 3)
    assert not C.riesgo_abierto_permitido(0.45, 0.15, 15, 3)


def test_frenos():
    assert C.freno_diario(-0.45, 0, 15, 3, 2)          # perdió 3% del día
    assert C.freno_diario(-0.10, 2, 15, 3, 2)          # 2 perdidas seguidas
    assert C.freno_diario(-0.10, 1, 15, 3, 2) is None
    assert C.freno_total(12.75, 15, 15) and not C.freno_total(12.8, 15, 15)


def test_estadistica():
    assert C.drawdown_pct([0.01, -0.02, -0.01, 0.05]) == pytest.approx(3.0)
    bt = np.random.default_rng(0).normal(0.003, 0.01, 500)
    assert abs(C.z_contra_backtest(bt[:50], bt)) < 2
    assert C.z_contra_backtest([-0.01] * 30, bt) < -5
    assert C.t_welch([0.02] * 15 + [0.01] * 15, [0.0] * 15 + [0.01] * 15) > 2
    assert C.t_welch([0.0, 0.0], [0.0, 0.0]) == 0


def test_correlacion():
    dias = [f"2024-01-{d:02d}" for d in range(1, 31)]
    rng = np.random.default_rng(1)
    a = dict(zip(dias, rng.normal(0, 1, 30)))
    assert C.correlacion(a, a) == pytest.approx(1)
    assert C.correlacion(a, {d: -v for d, v in a.items()}) == pytest.approx(-1)
    assert abs(C.correlacion(a, dict(zip(dias, rng.normal(0, 1, 30))))) < 0.5
    assert C.correlacion(a, {}) == 0


def test_racha_con_umbral_cero_es_igual_que_siempre():
    """umbral 0 (por defecto): cualquier pérdida suma, aunque sea de centavos; >= 0 reinicia."""
    racha = 0
    for r, esperado in [(-1.0, 1), (-0.007, 2), (0.0, 0), (-0.01, 1), (0.5, 0)]:
        racha = C.actualizar_racha(racha, r)
        assert racha == esperado


def test_racha_con_umbral_25pct_ignora_los_casi_empates():
    u = 0.25
    assert C.actualizar_racha(0, -0.007, u) == 0          # el caso del 16/12 (-0.11 USDT): no suma
    assert C.actualizar_racha(1, -0.007, u) == 1          # "ignora": tampoco borra la pérdida anterior
    assert C.actualizar_racha(1, -0.25, u) == 2           # justo el 25% del riesgo: sí cuenta
    assert C.actualizar_racha(1, -0.24, u) == 1
    assert C.actualizar_racha(1, 0.01, u) == 0            # ganar algo siempre reinicia
    assert C.actualizar_racha(1, -0.1, u, "reinicia") == 0  # la política permisiva la borra
    # pérdida, casi empate, pérdida: con "ignora" frena igual (2 pérdidas de verdad)
    racha = 0
    for r in (-1.0, -0.05, -1.0):
        racha = C.actualizar_racha(racha, r, u)
    assert racha == 2
    with pytest.raises(ValueError):
        C.actualizar_racha(0, -0.1, u, "otra")
    assert C.es_casi_empate(-0.1, u) and not C.es_casi_empate(-0.3, u) and not C.es_casi_empate(-0.1, 0)
