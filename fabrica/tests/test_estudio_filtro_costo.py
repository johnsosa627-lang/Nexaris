import pandas as pd

from fabrica.config import cargar_config
from fabrica import estudio_filtro_costo as E


def _trades(n=200):
    """Operaciones sintéticas: 1 de cada 4 tiene nocional al tope (3x) y PIERDE; el resto nocional bajo y gana.
    Así el filtro de costo (sacar las de nocional alto) debería mejorar la neta dentro y fuera de muestra."""
    base = 1_700_000_000_000
    filas = []
    for i in range(n):
        capada = i % 4 == 0
        filas.append({"entrada_ts": base + (i - 1) * 3_600_000, "salida_ts": base + i * 3_600_000,
                      "retorno": -0.02 if capada else 0.01, "r": -1.0 if capada else 0.5,
                      "apalancamiento": 3.0 if capada else 0.6})
    return pd.DataFrame(filas)


def test_aplicar_saca_solo_nocional_alto():
    df = _trades()
    assert E._aplicar(df, None) is df                       # sin tope: no toca nada
    filtrado = E._aplicar(df, 3.0)
    assert len(filtrado) == 150 and (filtrado["apalancamiento"] < 3.0).all()


def test_metricas_neto_y_pf():
    m = E._metricas(_trades())
    assert m["operaciones"] == 200
    # 50 pierden 0.02 y 150 ganan 0.01 => neto = 150*0.01 - 50*0.02 = 0.5 (en %)
    assert round(m["neto_pct"], 6) == round((150 * 0.01 - 50 * 0.02) * 100, 6)


def test_dividir_70_30():
    d, f = E._dividir(_trades())
    assert len(d) == 140 and len(f) == 60


def test_correr_elige_filtro_cuando_mejora_fuera_de_muestra(monkeypatch):
    cfg = cargar_config()
    cfg["fondeo"]["activo"] = True  # riesgo 0,30%: hace que las operaciones tope sean dominadas por el costo
    monkeypatch.setattr(E, "_titulares", lambda c, p=None: [{"id": "x"}])
    monkeypatch.setattr(E, "_equipo_trades", lambda c, t: _trades())
    r = E.correr(cfg)
    assert r["elegido"] is not None
    base = r["barrido"]["actual (sin filtro)"]["fuera"]["neto_pct"]
    eleg = r["barrido"][r["elegido"]]["fuera"]["neto_pct"]
    assert eleg > base                      # mejora fuera de muestra
    assert r["dominadas"] > 0               # hay operaciones que cuestan más de lo que arriesgan


def test_correr_no_inventa_filtro_si_no_ayuda(monkeypatch):
    df = _trades()
    df["retorno"] = 0.01            # todas ganan lo mismo
    df["apalancamiento"] = 0.6      # ninguna con nocional alto: no hay nada que filtrar
    cfg = cargar_config()
    monkeypatch.setattr(E, "_titulares", lambda c, p=None: [{"id": "x"}])
    monkeypatch.setattr(E, "_equipo_trades", lambda c, t: df)
    r = E.correr(cfg)
    assert r["elegido"] is None     # honesto: si no mejora dentro de muestra, no propone filtro


def test_texto_corre_y_reporta(monkeypatch):
    cfg = cargar_config()
    monkeypatch.setattr(E, "_titulares", lambda c, p=None: [{"id": "x"}])
    monkeypatch.setattr(E, "_equipo_trades", lambda c, t: _trades())
    s = E.texto(cfg)
    assert "FILTRO DE COSTO" in s and "LÍMITES HONESTOS" in s and "Nada se aplicó" in s


def test_sin_operaciones_no_rompe(monkeypatch):
    cfg = cargar_config()
    monkeypatch.setattr(E, "_titulares", lambda c, p=None: [])
    monkeypatch.setattr(E, "_equipo_trades", lambda c, t: pd.DataFrame(
        columns=["entrada_ts", "salida_ts", "retorno", "r", "apalancamiento"]))
    r = E.correr(cfg)
    assert r["operaciones_total"] == 0 and r["elegido"] is None
