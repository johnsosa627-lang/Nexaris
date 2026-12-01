"""La comparativa de mejoras corre de punta a punta (con datos sintéticos) y reporta las métricas por
variante, dentro y fuera de muestra, sin tocar nada en vivo."""
import json

from fabrica import probar_mejoras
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


def test_comparativa_corre_y_reporta(tmp_path):
    simbolos = ["BTC/USDT:USDT", "ETH/USDT:USDT", "SOL/USDT:USDT"]
    escribir_mercados(str(tmp_path), simbolos, phi=0.3, n=6000, semilla=1)
    estado = {"bots": {
        "t1": {"id": "t1", "rol": "titular", "simbolo": "ETH/USDT:USDT", "tf": "1h", "estrategia": TENDENCIA},
        "t2": {"id": "t2", "rol": "titular", "simbolo": "SOL/USDT:USDT", "tf": "1h", "estrategia": CRUCE},
        "s1": {"id": "s1", "rol": "suplente", "simbolo": "ETH/USDT:USDT", "tf": "1h", "estrategia": CRUCE},
    }}
    p = tmp_path / "estado_liga.json"
    p.write_text(json.dumps(estado), encoding="utf-8")
    cfg = _cfg(tmp_path)

    r = probar_mejoras.correr(cfg, estado_path=str(p))
    assert r["n_titulares"] == 2                         # solo los titulares, no el suplente
    assert set(r["variantes"]) >= {"actual", "freno_-0.5R", "duracion_48"}
    for v in r["variantes"].values():
        assert "dentro" in v and "fuera" in v
        for muestra in (v["dentro"], v["fuera"]):
            assert muestra["operaciones"] >= 0
            assert 0 <= muestra["pasa_pct"] <= 100 and 0 <= muestra["rompe_pct"] <= 100
    # hubo operaciones y el clima se etiquetó
    assert r["variantes"]["actual"]["dentro"]["operaciones"] > 0
    assert set(r["clima"]) <= {"alcista", "bajista", "lateral"}

    txt = probar_mejoras.texto(cfg, estado_path=str(p))
    assert "COMPARATIVA" in txt and "actual" in txt and "fuera de muestra" in txt


def test_freno_umbral_no_frena_por_rasguños(tmp_path):
    import pandas as pd
    # 3 operaciones el mismo día: dos "rasguños" (-0.1R) seguidos y una ganadora.
    trades = pd.DataFrame({
        "entrada_ts": [0, 1, 2], "salida_ts": [10, 20, 30], "velas": [1, 1, 1], "r": [-0.1, -0.1, 2.0]})
    # sistema actual: 2 pérdidas seguidas (aunque sean rasguños) → frena, la ganadora NO entra
    dia_actual = probar_mejoras._serie_diaria(trades, 0.003, freno_umbral_R=None)
    # con umbral -0.5R: los rasguños no cuentan → la ganadora SÍ entra
    dia_umbral = probar_mejoras._serie_diaria(trades, 0.003, freno_umbral_R=0.5)
    assert dia_umbral[0][1] > dia_actual[0][1]           # la variante con umbral suma la ganadora
