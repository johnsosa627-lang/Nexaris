"""El estudio de días +/−, costos y defensa corre de punta a punta con datos sintéticos, reporta las tres
secciones y NO escribe nada ni toca lo vivo."""
import json

import pandas as pd

from fabrica import estudio_dias_costos as ed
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


# ---------------- helpers puros ----------------
def test_pct_dias_cuenta_verdes_y_rojos():
    dias = [("d1", 0.02), ("d2", -0.01), ("d3", 0.0), ("d4", -0.03)]
    pos, neg = ed._pct_dias(dias)
    assert round(pos, 1) == 25.0 and round(neg, 1) == 50.0   # 1 verde, 2 rojos de 4


def test_pct_dias_vacio_no_rompe():
    assert ed._pct_dias([]) == (0.0, 0.0)


def test_neto_pct_suma_en_porciento():
    assert round(ed._neto_pct([("d1", 0.01), ("d2", -0.005)]), 1) == 0.5


def test_n_neg_cuenta_solo_negativos():
    assert ed._n_neg([("a", 0.1), ("b", -0.1), ("c", -0.2), ("d", 0.0)]) == 2


def test_enriquecer_agrega_bloque_y_dia():
    # entrada a las 10:00 UTC (bloque europa=1), salida mismo día
    t = pd.DataFrame({"entrada_ts": [10 * 3600 * 1000], "salida_ts": [11 * 3600 * 1000],
                      "r": [1.0], "velas": [1], "motivo": ["tp"]})
    out = ed._enriquecer(t, None)
    assert int(out["bloque"].iloc[0]) == 1
    assert out["dia"].iloc[0] == "1970-01-01"
    assert out["clima"].iloc[0] is None   # sin serie de clima


def test_caracterizar_separa_dias_verdes_de_rojos():
    # dos días: uno ganador (r suma +), uno perdedor (r suma −)
    t = pd.DataFrame({
        "entrada_ts": [0, 1, 100, 101],
        "salida_ts": [10, 20, 30, 40],
        "r": [1.0, 0.5, -1.0, -0.8], "velas": [2, 2, 3, 3],
        "bloque": [1, 1, 2, 2], "clima": [None, None, None, None],
        "dia": ["2024-01-01", "2024-01-01", "2024-01-02", "2024-01-02"]})
    car = ed._caracterizar(t, 0.003)
    assert car["pos"]["dias"] == 1 and car["neg"]["dias"] == 1
    assert car["pos"]["winrate"] == 100.0        # el día verde ganó sus dos ops
    assert car["neg"]["winrate"] == 0.0


def test_caracterizar_sin_trades_devuelve_none():
    assert ed._caracterizar(pd.DataFrame(), 0.003) is None


# ---------------- de punta a punta ----------------
def test_estudio_corre_y_reporta(tmp_path, capsys):
    simbolos = ["BTC/USDT:USDT", "ETH/USDT:USDT", "SOL/USDT:USDT"]
    escribir_mercados(str(tmp_path), simbolos, phi=0.3, n=6000, semilla=1)
    estado = {"bots": {
        "t1": {"id": "t1", "rol": "titular", "simbolo": "ETH/USDT:USDT", "tf": "1h", "estrategia": TENDENCIA},
        "t2": {"id": "t2", "rol": "titular", "simbolo": "SOL/USDT:USDT", "tf": "1h", "estrategia": CRUCE},
    }}
    p = tmp_path / "estado_liga.json"
    p.write_text(json.dumps(estado), encoding="utf-8")

    ed.main(cfg=_cfg(tmp_path), estado_path=str(p))
    out = capsys.readouterr().out
    assert "BLOQUE A" in out and "BLOQUE B" in out and "BLOQUE C" in out
    assert "RESUMEN ORDENADO POR IMPACTO" in out
    assert "LÍMITES HONESTOS" in out
    assert "NETO real" in out          # la última capa de costos se midió


def test_sin_titulares_no_rompe(tmp_path, capsys):
    estado = {"bots": {"s1": {"id": "s1", "rol": "suplente", "simbolo": "ETH/USDT:USDT",
                              "tf": "1h", "estrategia": CRUCE}}}
    p = tmp_path / "estado_liga.json"
    p.write_text(json.dumps(estado), encoding="utf-8")
    ed.main(cfg=_cfg(tmp_path), estado_path=str(p))
    out = capsys.readouterr().out
    assert "No hay titulares" in out


def test_estado_inexistente_avisa(tmp_path, capsys):
    ed.main(cfg=_cfg(tmp_path), estado_path=str(tmp_path / "no_existe.json"))
    out = capsys.readouterr().out
    assert "No encontré el estado" in out
