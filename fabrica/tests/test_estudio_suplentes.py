"""El estudio de suplentes corre de punta a punta (con datos sintéticos), compara contra el equipo actual,
reporta % de días positivos/negativos y NO toca nada vivo. También verifica la lógica honesta de que más
días verdes NO es lo mismo que más rentabilidad neta."""
import json

import pandas as pd

from fabrica import estudio_suplentes as ES
from fabrica.config import cargar_config
from tests.conftest import escribir_mercados

TENDENCIA = {"lado": "ambos", "reglas": [{"tipo": "ruptura_donchian", "n": 20}],
             "salidas": {"stop_tipo": "atr", "stop": 2.0, "tp_tipo": "atr", "tp": 4.0, "trailing": 0.0, "max_velas": 0}}
CRUCE = {"lado": "ambos", "reglas": [{"tipo": "cruce_medias", "media": "ema", "rapida": 20, "lenta": 50}],
         "salidas": {"stop_tipo": "atr", "stop": 2.0, "tp_tipo": "atr", "tp": 4.0, "trailing": 0.0, "max_velas": 0}}


def _cfg(tmp_path):
    cfg = cargar_config()
    cfg["datos"]["carpeta"] = str(tmp_path)
    cfg["datos"]["vivo"] = str(tmp_path)
    cfg.setdefault("fondeo", {}).update({"activo": True, "capital": 5000, "meta_pct": 10.0, "perdida_dia_pct": 4.0,
                                         "perdida_total_pct": 6.0, "taper_piso": 0.25, "riesgo_pct": 0.3})
    return cfg


# ---------------------- ayudantes (lógica honesta) ----------------------
def test_dias_positivos_no_es_rentabilidad():
    """Muchos días verdes chicos y UN día rojo grande: % días positivos alto, pero NETO negativo."""
    dias = [("2021-01-01", 0.001)] * 9 + [("2021-01-10", -0.05)]
    pos, neg = ES._pct_dias(dias)
    assert pos == 90.0 and neg == 10.0        # 90% de días positivos...
    assert ES._neto_pct(dias) < 0             # ...pero el neto es NEGATIVO. No se deben confundir.


def test_pct_dias_vacio():
    assert ES._pct_dias([]) == (0.0, 0.0)


def test_dd_y_pf():
    dias = [("d1", 0.02), ("d2", -0.03), ("d3", 0.01)]
    assert ES._dd_pct(dias) > 0                # hubo una caída desde el pico
    trades = pd.DataFrame({"r": [2.0, -1.0, 1.0, -1.0]})
    assert abs(ES._pf(trades) - 1.5) < 1e-9    # ganan 3 / pierden 2
    assert ES._pf(pd.DataFrame({"r": [1.0, 2.0]})) == float("inf")  # sin perdedoras
    assert ES._pf(pd.DataFrame({"r": []})) == 0.0


def test_diarios_r_agrupa_por_dia():
    trades = pd.DataFrame({"salida_ts": [0, 1000, 86_400_000], "r": [1.0, 0.5, -2.0]})
    d = ES._diarios_R(trades)
    assert len(d) == 2 and abs(d["1970-01-01"] - 1.5) < 1e-9 and abs(d["1970-01-02"] + 2.0) < 1e-9


# ---------------------- end to end ----------------------
def test_estudio_corre_y_reporta(tmp_path, monkeypatch, capsys):
    simbolos = ["BTC/USDT:USDT", "ETH/USDT:USDT", "SOL/USDT:USDT", "BNB/USDT:USDT"]
    escribir_mercados(str(tmp_path), simbolos, phi=0.3, n=6000, semilla=1)
    estado = {"bots": {
        "t1": {"id": "t1", "rol": "titular", "simbolo": "ETH/USDT:USDT", "tf": "1h", "estrategia": TENDENCIA},
        "t2": {"id": "t2", "rol": "titular", "simbolo": "SOL/USDT:USDT", "tf": "1h", "estrategia": CRUCE},
        "t3": {"id": "t3", "rol": "titular", "simbolo": "BNB/USDT:USDT", "tf": "1h", "estrategia": TENDENCIA},
        "s1": {"id": "s1", "rol": "suplente", "simbolo": "BTC/USDT:USDT", "tf": "1h", "estrategia": CRUCE},
        "s2": {"id": "s2", "rol": "suplente", "simbolo": "ETH/USDT:USDT", "tf": "1h", "estrategia": CRUCE},
    }}
    (tmp_path / "estado_liga.json").write_text(json.dumps(estado), encoding="utf-8")

    cfg = _cfg(tmp_path)
    monkeypatch.setattr(ES, "cargar_config", lambda: cfg)
    monkeypatch.delenv("FABRICA_VIVO", raising=False)
    monkeypatch.delenv("EXCHANGE", raising=False)

    ES.main()
    out = capsys.readouterr().out

    assert "SUPLENTES vs TITULARES" in out
    assert "EQUIPO ACTUAL" in out
    assert "días +" in out and "/ −" in out               # reporta días positivos y negativos
    assert "VEREDICTO" in out and "LÍMITES HONESTOS" in out
    assert "reemplazos" in out.lower()                     # dice cuántos probó (sesgo de selección)


def test_sin_suplentes_no_rompe(tmp_path, monkeypatch, capsys):
    escribir_mercados(str(tmp_path), ["ETH/USDT:USDT", "SOL/USDT:USDT"], phi=0.3, n=4000, semilla=2)
    estado = {"bots": {
        "t1": {"id": "t1", "rol": "titular", "simbolo": "ETH/USDT:USDT", "tf": "1h", "estrategia": TENDENCIA},
        "t2": {"id": "t2", "rol": "titular", "simbolo": "SOL/USDT:USDT", "tf": "1h", "estrategia": CRUCE},
    }}
    (tmp_path / "estado_liga.json").write_text(json.dumps(estado), encoding="utf-8")
    cfg = _cfg(tmp_path)
    monkeypatch.setattr(ES, "cargar_config", lambda: cfg)
    monkeypatch.delenv("FABRICA_VIVO", raising=False)

    ES.main()
    out = capsys.readouterr().out
    assert "No hay suplentes" in out


def test_sin_estado_avisa(tmp_path, monkeypatch, capsys):
    cfg = _cfg(tmp_path)                                   # carpeta vivo vacía, sin estado_liga.json
    monkeypatch.setattr(ES, "cargar_config", lambda: cfg)
    monkeypatch.delenv("FABRICA_VIVO", raising=False)
    ES.main()
    assert "No encontré el estado en vivo" in capsys.readouterr().out


# ---------------------- solo lectura ----------------------
def test_estudio_es_solo_lectura():
    """El estudio no importa el ejecutor ni ccxt, no usa claves y no manda órdenes."""
    import inspect
    src = inspect.getsource(ES)
    for prohibido in ("import ccxt", "ejecutor", "crear_orden", "api_key", "API_KEY", "create_order"):
        assert prohibido not in src, f"el estudio no debería contener '{prohibido}'"
