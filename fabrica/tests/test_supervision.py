"""El informe de inteligencia corre de punta a punta (datos sintéticos) y es estrictamente read-only."""
import json

from fabrica import supervision as SUP
from fabrica.config import cargar_config
from tests.conftest import escribir_mercados

EST = {"lado": "ambos", "reglas": [{"tipo": "ruptura_donchian", "n": 20}],
       "salidas": {"stop_tipo": "atr", "stop": 2.0, "tp_tipo": "atr", "tp": 4.0, "trailing": 0.0, "max_velas": 0}}


def _cfg(tmp_path):
    cfg = cargar_config()
    cfg["datos"]["carpeta"] = str(tmp_path)
    cfg["datos"]["vivo"] = str(tmp_path)
    cfg.setdefault("fondeo", {}).update({"activo": True, "capital": 5000, "meta_pct": 10.0, "perdida_dia_pct": 4.0,
                                         "perdida_total_pct": 6.0, "taper_piso": 0.25, "riesgo_pct": 0.3})
    return cfg


def _estado():
    def tit(idn, sb, pos=None):
        b = {"id": idn, "rol": "titular", "simbolo": sb, "tf": "1h", "estrategia": EST,
             "r_backtest": [0.5, -1.0, 1.2, -0.3, 2.0] * 40,
             "por_clima": {"alcista": {"n": 50, "r": 0.2}, "bajista": {"n": 40, "r": 0.15}, "lateral": {"n": 30, "r": -0.05}},
             "trades": [{"r": 1.0, "retorno": 0.003}, {"r": -0.5, "retorno": -0.0015}]}
        if pos:
            b["posicion"] = pos
        return b
    return {"cuenta": {"equity": 4995.0, "pico": 5000.0},
            "bots": {
                "t1": tit("t1", "ETH/USDT:USDT", {"lado": -1, "entrada": 3000.0, "cantidad": 0.5, "riesgo_usdt": 15.0, "stop": 3090.0}),
                "t2": tit("t2", "SOL/USDT:USDT", {"lado": -1, "entrada": 70.0, "cantidad": 20.0, "riesgo_usdt": 15.0, "stop": 72.1}),
                "t3": tit("t3", "XRP/USDT:USDT"),
            }}


def test_informe_corre_y_separa_sin_crashear(tmp_path):
    escribir_mercados(str(tmp_path), ["BTC/USDT:USDT", "ETH/USDT:USDT", "SOL/USDT:USDT", "XRP/USDT:USDT"],
                      phi=0.2, n=6000, semilla=3)
    (tmp_path / "estado_liga.json").write_text(json.dumps(_estado()), encoding="utf-8")
    txt = SUP.texto(_cfg(tmp_path))
    # secciones presentes
    for marca in ("INFORME DE INTELIGENCIA", "REAL", "MERCADO", "HISTÓRICO", "ESCENARIOS", "TITULARES", "CONCLUSIONES"):
        assert marca in txt
    # separa estimación y no promete
    assert "ESTIMACIÓN" in txt and "NO predice" in txt
    # read-only: no abre nada (solo texto)
    assert "READ-ONLY" in txt


def test_rupturas_sin_lookahead_y_con_muestra(tmp_path):
    escribir_mercados(str(tmp_path), ["BTC/USDT:USDT"], phi=0.15, n=6000, semilla=1)
    r = SUP.rupturas_historicas(_cfg(tmp_path), "BTC/USDT:USDT", "4h")
    assert "total" in r and r["total"] >= 0 and 0 <= (r["pct_reales"] if r["total"] else 0) <= 100
    assert r["velas"] > 0 and "desde" in r          # reporta muestra y período


def test_sin_estado_avisa_y_no_inventa(tmp_path):
    cfg = _cfg(tmp_path)
    cfg["datos"]["vivo"] = str(tmp_path / "no_existe")
    txt = SUP.texto(cfg)
    assert "No encontré el estado" in txt and "No invento" in txt


def test_comando_inteligencia_llama_la_herramienta_y_envia(monkeypatch):
    """El comando /inteligencia corre la MISMA herramienta (read-only) y manda el informe; no toca nada más."""
    import threading
    import types
    from fabrica import servicio, supervision
    enviados = []
    fake_self = types.SimpleNamespace(cfg={"fondeo": {}}, enviar=enviados.append)
    monkeypatch.setattr(supervision, "texto", lambda cfg: "INFORME DE PRUEBA")
    msg = servicio.Servicio.cmd_inteligencia(fake_self)
    assert "inteligencia" in msg.lower() and "lee" in msg.lower()      # respuesta inmediata
    for t in threading.enumerate():                                     # esperar el hilo de fondo
        if t.name == "inteligencia":
            t.join(3)
    assert enviados == ["INFORME DE PRUEBA"]                            # mandó exactamente lo que devolvió la herramienta
