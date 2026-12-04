"""El estudio de ampliación (familias de reversión) corre de punta a punta, read-only, con datos sintéticos."""
import json

from fabrica import probar_ampliacion as A
from fabrica.config import cargar_config
from tests.conftest import escribir_mercados

TENDENCIA = {"lado": "ambos", "reglas": [{"tipo": "ruptura_donchian", "n": 20}],
             "salidas": {"stop_tipo": "atr", "stop": 2.0, "tp_tipo": "atr", "tp": 4.0, "trailing": 0.0, "max_velas": 0}}


def _cfg(tmp_path):
    cfg = cargar_config()
    cfg["datos"]["carpeta"] = str(tmp_path)
    cfg["datos"]["vivo"] = str(tmp_path)
    cfg["datos"]["simbolos"] = ["BTC/USDT:USDT", "ETH/USDT:USDT", "SOL/USDT:USDT"]   # universo chico para el test
    cfg.setdefault("fondeo", {}).update({"activo": True, "capital": 5000, "meta_pct": 10.0, "perdida_dia_pct": 4.0,
                                         "perdida_total_pct": 6.0, "taper_piso": 0.25, "riesgo_pct": 0.3})
    return cfg


def test_estudio_corre_y_compara(tmp_path):
    escribir_mercados(str(tmp_path), ["BTC/USDT:USDT", "ETH/USDT:USDT", "SOL/USDT:USDT"], phi=0.0, n=6000, semilla=2)
    estado = {"bots": {"t1": {"id": "t1", "rol": "titular", "simbolo": "ETH/USDT:USDT", "tf": "1h", "estrategia": TENDENCIA},
                       "t2": {"id": "t2", "rol": "titular", "simbolo": "SOL/USDT:USDT", "tf": "1h", "estrategia": TENDENCIA}}}
    (tmp_path / "estado_liga.json").write_text(json.dumps(estado), encoding="utf-8")
    cfg = _cfg(tmp_path)

    r = A.correr(cfg)
    assert r["base"] is not None
    assert set(r["familias"]) == {"rebote_soporte", "rechazo_resistencia", "reversion_lateral"}
    for nombre, f in r["familias"].items():
        if "error" in f:
            continue
        assert "fuera" in f and "correlacion_con_titulares" in f and "combinado" in f
        assert "pct_perdedoras" in f and "peor_op_R" in f          # qué pasa si fallan
        assert 0 <= f["fuera"]["rompe_pct"] <= 100

    txt = A.texto(cfg)
    for marca in ("AMPLIACIÓN", "NEXARIS ACTUAL", "REBOTE SOPORTE", "correlación con los titulares", "si fallan", "COMBINADO", "LECTURA"):
        assert marca in txt
    assert "no toca nada" in txt and "sin optimizar" in txt
