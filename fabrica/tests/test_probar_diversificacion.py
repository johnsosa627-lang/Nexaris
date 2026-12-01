"""La selección no-correlacionada y el tope de riesgo abierto del experimento del Área 1."""
import numpy as np
import pandas as pd

from fabrica import probar_diversificacion as D
from fabrica.config import cargar_config


def _reg(idn, simbolo, serie):
    return {"id": idn, "simbolo": simbolo, "tf": "1h", "estrategia": {"x": 1}, "fitness": 1.0,
            "retornos_diarios": {f"2024-01-{d:02d}": float(serie[d - 1]) for d in range(1, len(serie) + 1)}}


def test_seleccion_descarta_correlacionadas():
    rng = np.random.default_rng(0)
    A = rng.normal(0, 0.01, 30)
    B = rng.normal(0, 0.01, 30)   # independiente de A
    cfg = cargar_config()
    regs = [_reg("1", "ETH/USDT:USDT", A), _reg("2", "SOL/USDT:USDT", A), _reg("3", "XRP/USDT:USDT", B)]
    elegidos = D.seleccionar(cfg, regs, 3)
    ids = [e["id"] for e in elegidos]
    assert "1" in ids and "3" in ids and "2" not in ids   # la 2 (idéntica a la 1) se descarta por correlación


def test_seleccion_respeta_maximo_por_moneda():
    rng = np.random.default_rng(1)
    cfg = cargar_config()
    regs = [_reg(str(i), "ETH/USDT:USDT", rng.normal(0, 0.01, 30)) for i in range(4)]   # 4 no correlacionadas, misma moneda
    elegidos = D.seleccionar(cfg, regs, 4)
    assert len(elegidos) == cfg["liga"]["max_titulares_por_moneda"]   # tope de 2 por moneda


def test_tope_de_riesgo_abierto_rechaza_el_exceso():
    # riesgo 0.3% por op, tope 3% → máximo 10 abiertas a la vez. 12 abiertas al mismo tiempo → 2 rechazadas.
    trades = pd.DataFrame({"entrada_ts": [0] * 12, "salida_ts": [100] * 12,
                           "r": [1.0] * 12, "velas": [1] * 12})
    aceptadas, rechazadas = D.aplicar_tope(trades, riesgo_frac=0.003, max_pct=3.0)
    assert len(aceptadas) == 10 and rechazadas == 2


def test_tope_no_rechaza_si_no_se_solapan():
    # operaciones que NO se solapan en el tiempo: ninguna rechazada aunque sean muchas
    trades = pd.DataFrame({"entrada_ts": [i * 10 for i in range(12)], "salida_ts": [i * 10 + 5 for i in range(12)],
                           "r": [1.0] * 12, "velas": [1] * 12})
    aceptadas, rechazadas = D.aplicar_tope(trades, riesgo_frac=0.003, max_pct=3.0)
    assert len(aceptadas) == 12 and rechazadas == 0
