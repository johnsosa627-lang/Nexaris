"""Las 3 formas de elegir titulares del experimento del Área 4."""
import numpy as np

from fabrica import probar_seleccion as S


def _reg(idn, simbolo, serie):
    return {"id": idn, "simbolo": simbolo, "tf": "1h", "estrategia": {"x": 1}, "fitness": 1.0,
            "retornos_diarios": {f"2024-01-{d:02d}": float(serie[d - 1]) for d in range(1, len(serie) + 1)}}


def _datos():
    rng = np.random.default_rng(0)
    A = rng.normal(0, 0.01, 40)
    B = rng.normal(0, 0.01, 40)   # independiente de A
    # r0 ancla (A); r1 idéntica a r0 (corr 1.0); r2 independiente (corr ~0)
    return [_reg("0", "ETH/USDT:USDT", A), _reg("1", "SOL/USDT:USDT", A), _reg("2", "XRP/USDT:USDT", B)]


def test_actual_descarta_correlacionadas():
    elegidos = S.sel_actual(_datos(), max_corr=0.5, max_moneda=2)
    ids = [e["id"] for e in elegidos]
    assert "0" in ids and "2" in ids and "1" not in ids


def test_sin_control_no_mira_correlacion():
    elegidos = S.sel_sin_control(_datos(), max_moneda=2)
    assert len(elegidos) == 3                       # entran las 3 (no mira correlación)


def test_sin_control_respeta_maximo_por_moneda():
    rng = np.random.default_rng(1)
    regs = [_reg(str(i), "ETH/USDT:USDT", rng.normal(0, 0.01, 40)) for i in range(4)]
    assert len(S.sel_sin_control(regs, max_moneda=2)) == 2


def test_max_diversidad_prefiere_la_no_correlacionada():
    elegidos = S.sel_max_diversidad(_datos(), max_moneda=2)
    ids = [e["id"] for e in elegidos]
    # arranca con la 0; la siguiente elegida debe ser la 2 (corr ~0), antes que la 1 (corr 1.0)
    assert ids[0] == "0" and ids.index("2") < ids.index("1")
