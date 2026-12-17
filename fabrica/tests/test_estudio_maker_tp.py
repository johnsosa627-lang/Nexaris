"""El medidor de take-profit maker vs taker corre de punta a punta, mide solo las salidas por TP y NO escribe
nada ni toca lo vivo."""
import json

import pandas as pd

from fabrica import estudio_maker_tp as mk
from fabrica.config import cargar_config
from tests.conftest import escribir_mercados

TENDENCIA = {"lado": "ambos", "reglas": [{"tipo": "ruptura_donchian", "n": 20}],
             "salidas": {"stop_tipo": "atr", "stop": 2.0, "tp_tipo": "atr", "tp": 4.0, "trailing": 0.0, "max_velas": 0}}
CRUCE = {"lado": "ambos", "reglas": [{"tipo": "cruce_medias", "media": "ema", "rapida": 20, "lenta": 50}],
         "salidas": {"stop_tipo": "atr", "stop": 2.0, "tp_tipo": "atr", "tp": 4.0, "trailing": 0.0, "max_velas": 0}}


def _cfg(tmp_path):
    cfg = cargar_config()
    cfg["datos"]["carpeta"] = str(tmp_path)
    cfg.setdefault("fondeo", {}).update({"activo": True, "capital": 5000, "meta_pct": 10.0, "perdida_dia_pct": 4.0,
                                         "perdida_total_pct": 6.0, "taper_piso": 0.25, "riesgo_pct": 0.3})
    return cfg


def test_ahorro_tp_solo_cuenta_take_profit():
    t = pd.DataFrame({
        "motivo": ["take-profit", "stop-loss", "take-profit"],
        "apalancamiento": [2.0, 3.0, 1.0],
        "precio_entrada": [100.0, 100.0, 50.0],
        "precio_salida": [110.0, 90.0, 50.0]})
    ahorro, n = mk._ahorro_tp(t)
    # solo las 2 de take-profit: 2.0*0.00035*1.1 + 1.0*0.00035*1.0
    esperado = 2.0 * (mk.TAKER - mk.MAKER) * 1.1 + 1.0 * (mk.TAKER - mk.MAKER) * 1.0
    assert n == 2
    assert abs(ahorro - esperado) < 1e-9


def test_ahorro_tp_sin_tp_es_cero():
    t = pd.DataFrame({"motivo": ["stop-loss", "señal de salida"], "apalancamiento": [2.0, 1.0],
                      "precio_entrada": [100.0, 100.0], "precio_salida": [90.0, 101.0]})
    assert mk._ahorro_tp(t) == (0.0, 0)


def test_ahorro_tp_vacio_no_rompe():
    assert mk._ahorro_tp(pd.DataFrame(columns=["motivo", "apalancamiento", "precio_entrada", "precio_salida"])) == (0.0, 0)


def test_bruto_neto_suma_retornos():
    t = pd.DataFrame({"retorno": [0.01, -0.005, 0.02]})
    assert abs(mk._bruto_neto(t) - 0.025) < 1e-12


def test_sensibilidad_escala_con_la_tasa_de_llenado():
    # no asume 100%: a menor tasa de llenado maker, menor ahorro (lineal, sin penalizar los no llenados)
    tabla = mk._sensibilidad(10.0, tasas=(1.0, 0.8, 0.5))
    assert tabla[0] == (1.0, 10.0)
    assert tabla[1] == (0.8, 8.0)
    assert tabla[2] == (0.5, 5.0)


def test_estudio_corre_y_reporta(tmp_path, capsys):
    simbolos = ["BTC/USDT:USDT", "ETH/USDT:USDT", "SOL/USDT:USDT"]
    escribir_mercados(str(tmp_path), simbolos, phi=0.3, n=6000, semilla=1)
    estado = {"bots": {
        "t1": {"id": "t1", "rol": "titular", "simbolo": "ETH/USDT:USDT", "tf": "1h", "estrategia": TENDENCIA},
        "t2": {"id": "t2", "rol": "titular", "simbolo": "SOL/USDT:USDT", "tf": "1h", "estrategia": CRUCE},
    }}
    p = tmp_path / "estado_liga.json"
    p.write_text(json.dumps(estado), encoding="utf-8")

    mk.main(cfg=_cfg(tmp_path), estado_path=str(p))
    out = capsys.readouterr().out
    assert "TAKE-PROFIT MAKER vs TAKER" in out
    assert "FUERA de muestra" in out
    assert "LÍMITES HONESTOS" in out
    assert "ahorro" in out


def test_sin_titulares_no_rompe(tmp_path, capsys):
    estado = {"bots": {"s1": {"id": "s1", "rol": "suplente", "simbolo": "ETH/USDT:USDT",
                             "tf": "1h", "estrategia": CRUCE}}}
    p = tmp_path / "estado_liga.json"
    p.write_text(json.dumps(estado), encoding="utf-8")
    mk.main(cfg=_cfg(tmp_path), estado_path=str(p))
    assert "No hay titulares" in capsys.readouterr().out
