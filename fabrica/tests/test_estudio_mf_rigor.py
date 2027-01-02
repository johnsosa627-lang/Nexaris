"""Pruebas del frente E (rigor): walk-forward purgado, PBO (CSCV) y la vara DSR/PBO. Matemática pura."""
import math

import numpy as np
import pytest

from fabrica import estudio_mf_rigor as R


# ------------------------- sharpe_columnas -------------------------
def test_sharpe_columnas_forma_y_signo():
    rng = np.random.default_rng(0)
    M = rng.normal(0, 1, (200, 4))
    M[:, 0] += 0.5  # columna 0 con media claramente positiva
    sr = R.sharpe_columnas(M)
    assert sr.shape == (4,)
    assert sr[0] == max(sr)  # la de mayor media tiene el mayor Sharpe


def test_sharpe_columnas_desvio_cero_es_cero():
    M = np.ones((10, 2))  # sin variación
    assert list(R.sharpe_columnas(M)) == [0.0, 0.0]


def test_sharpe_columnas_pocos_datos():
    assert list(R.sharpe_columnas(np.array([[1.0, 2.0]]))) == [0.0, 0.0]


# ------------------------- pbo_cscv -------------------------
def test_pbo_estrategia_dominante_es_cero():
    """Si una estrategia es la mejor en TODOS los bloques, elegirla nunca falla fuera de muestra → PBO 0."""
    T, N = 240, 6
    base = np.random.default_rng(1).normal(0, 0.01, (T, N))
    base[:, 0] += 0.02  # la 0 domina en todo momento
    out = R.pbo_cscv(base, S=10)
    assert out["suficiente"]
    assert out["pbo"] == 0.0
    assert out["n_comb"] == math.comb(10, 5)


def test_pbo_ruido_cerca_de_medio():
    """Puro ruido: 'la mejor' IS es azar OOS → PBO cerca de 0.5."""
    M = np.random.default_rng(7).normal(0, 1, (360, 20))
    out = R.pbo_cscv(M, S=12)
    assert out["suficiente"]
    assert 0.3 <= out["pbo"] <= 0.7


def test_pbo_necesita_mas_de_una_estrategia():
    out = R.pbo_cscv(np.random.default_rng(0).normal(0, 1, (100, 1)), S=8)
    assert out["suficiente"] is False
    assert "más de una" in out["motivo"]


def test_pbo_datos_insuficientes_lo_dice():
    out = R.pbo_cscv(np.random.default_rng(0).normal(0, 1, (10, 5)), S=12)
    assert out["suficiente"] is False
    assert "insuficientes" in out["motivo"]


def test_pbo_rechaza_s_impar():
    with pytest.raises(ValueError):
        R.pbo_cscv(np.zeros((100, 3)), S=7)


# ------------------------- ventanas_walkforward -------------------------
def test_walkforward_ordenado_y_disjunto():
    vent = R.ventanas_walkforward(1000, n_bloques=5, embargo_frac=0.0)
    assert len(vent) == 4
    fin_anterior = 0
    for (tr, te) in vent:
        assert tr[0] == 0 and tr[1] <= te[0]      # entrenamiento siempre antes del examen
        assert te[0] >= fin_anterior              # exámenes ordenados y sin solaparse
        fin_anterior = te[1]
    assert vent[-1][1][1] == 1000                 # el último examen llega al final


def test_walkforward_embargo_separa():
    vent = R.ventanas_walkforward(1000, n_bloques=5, embargo_frac=0.05)
    emb = int(round(0.05 * 1000))
    for (tr, te) in vent:
        assert te[0] - tr[1] == emb               # hay exactamente el hueco de embargo


def test_walkforward_pocos_datos_vacio():
    assert R.ventanas_walkforward(5, n_bloques=5) == []


def test_walkforward_rechaza_un_bloque():
    with pytest.raises(ValueError):
        R.ventanas_walkforward(1000, n_bloques=1)


# ------------------------- aprueba_rigor (la vara) -------------------------
def test_vara_aprueba_solo_con_ambas():
    assert R.aprueba_rigor(0.95, 0.10)["aprueba"] is True
    assert R.aprueba_rigor(0.95, 0.30)["aprueba"] is False   # PBO alto
    assert R.aprueba_rigor(0.80, 0.10)["aprueba"] is False   # DSR bajo


def test_vara_pbo_nan_no_aprueba():
    r = R.aprueba_rigor(0.99, float("nan"))
    assert r["aprueba"] is False
    assert any("No se pudo medir el PBO" in m for m in r["motivos"])
