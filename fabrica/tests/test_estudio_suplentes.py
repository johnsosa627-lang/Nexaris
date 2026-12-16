"""Estudio de suplentes: corre de punta a punta, compara contra el equipo actual con validación walk-forward
y control de falsos positivos (FDR), reporta % de días positivos/negativos y NO toca nada vivo. Incluye los
tests de la auditoría: estadística, validez de equipos, guards, escala y caso COMPROBADO."""
import json

import numpy as np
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


def _bot(bid, rol, simbolo, est, tf="1h"):
    return {"id": bid, "rol": rol, "simbolo": simbolo, "tf": tf, "estrategia": est}


# ---------------------- métricas de reporte ----------------------
def test_dias_positivos_no_es_rentabilidad():
    """Muchos días verdes chicos y UN día rojo grande: % días positivos alto, pero NETO negativo."""
    dias = [("2021-01-01", 0.001)] * 9 + [("2021-01-10", -0.05)]
    pos, neg = ES._pct_dias(dias)
    assert pos == 90.0 and neg == 10.0
    assert ES._neto_pct(dias) < 0             # 90% días verdes pero neto NEGATIVO. No se deben confundir.


def test_pct_dias_vacio():
    assert ES._pct_dias([]) == (0.0, 0.0)


def test_dd_y_pf():
    dias = [("d1", 0.02), ("d2", -0.03), ("d3", 0.01)]
    assert ES._dd_pct(dias) > 0
    assert abs(ES._pf(pd.DataFrame({"r": [2.0, -1.0, 1.0, -1.0]})) - 1.5) < 1e-9
    assert ES._pf(pd.DataFrame({"r": [1.0, 2.0]})) == float("inf")
    assert ES._pf(pd.DataFrame({"r": []})) == 0.0


def test_diarios_r_agrupa_por_dia():
    trades = pd.DataFrame({"salida_ts": [0, 1000, 86_400_000], "r": [1.0, 0.5, -2.0]})
    d = ES._diarios_R(trades)
    assert len(d) == 2 and abs(d["1970-01-01"] - 1.5) < 1e-9 and abs(d["1970-01-02"] + 2.0) < 1e-9


# ---------------------- estadística (núcleo del control de falsos positivos) ----------------------
def test_t_sf_valores_conocidos():
    assert abs(ES._t_sf(0.0, 10) - 0.5) < 1e-9            # t=0 → media de la distribución
    assert abs(ES._t_sf(2.228, 10) - 0.025) < 1e-3        # valor crítico 2.5% de la t con 10 gl
    assert abs(ES._t_sf(3.0, 10) + ES._t_sf(-3.0, 10) - 1.0) < 1e-9   # simetría
    assert ES._t_sf(50.0, 10) < 1e-6                      # t enorme → cola ~0


def test_betainc_basico():
    for x in (0.1, 0.3, 0.7, 0.9):
        assert abs(ES._betainc(1.0, 1.0, x) - x) < 1e-9   # I_x(1,1) = x
    assert ES._betainc(2.0, 3.0, 0.0) == 0.0 and ES._betainc(2.0, 3.0, 1.0) == 1.0


def test_pvalor_una_cola():
    assert ES._pvalor_una_cola([1.0, 2.0, 1.5, 1.2, 0.8])[0] < 0.05   # claramente > 0 → p chico
    assert ES._pvalor_una_cola([-1.0, -2.0, -0.5, -1.5])[0] > 0.5     # claramente < 0 → p grande
    p, media = ES._pvalor_una_cola([3.0, 3.0, 3.0])                   # sin varianza y media > 0
    assert p == 0.0 and media == 3.0
    assert ES._pvalor_una_cola([1.0])[0] == 1.0                       # un solo tramo: sin poder


def test_bh_fdr():
    # Un p muy chico entre varios grandes: sobrevive. Al nivel q=0.05.
    pares = [("a", 0.001), ("b", 0.40), ("c", 0.60), ("d", 0.80), ("e", 0.90)]
    assert ES._bh_fdr(pares, 0.05) == {"a"}
    # Todos grandes: no sobrevive ninguno.
    assert ES._bh_fdr([("a", 0.2), ("b", 0.5), ("c", 0.9)], 0.05) == set()
    assert ES._bh_fdr([], 0.05) == set()


# ---------------------- validez de equipos (valido) ----------------------
def test_valido_tope_por_moneda():
    id2sim = {"a": "BTC/USDT:USDT", "b": "BTC/USDT:USDT", "c": "BTC/USDT:USDT"}
    # series poco correlacionadas entre sí (distinta periodicidad) para aislar el tope POR MONEDA
    diarios = {
        "a": {"2021-01-%02d" % d: (0.02 if d % 2 == 0 else -0.01) for d in range(1, 25)},
        "b": {"2021-01-%02d" % d: (0.02 if d % 3 == 0 else -0.01) for d in range(1, 25)},
        "c": {"2021-01-%02d" % d: (0.02 if d % 5 == 0 else -0.01) for d in range(1, 25)},
    }
    assert ES._valido(["a", "b", "c"], id2sim, diarios, max_moneda=2, max_corr=0.99) is False  # 3 de la misma moneda
    assert ES._valido(["a", "b"], id2sim, diarios, max_moneda=2, max_corr=0.99) is True


def test_valido_tope_correlacion():
    serie = {"2021-01-%02d" % d: (0.02 if d % 3 == 0 else -0.01) for d in range(1, 30)}
    id2sim = {"a": "BTC/USDT:USDT", "b": "ETH/USDT:USDT"}
    diarios = {"a": serie, "b": dict(serie)}                          # idénticas → correlación 1
    assert ES._valido(["a", "b"], id2sim, diarios, max_moneda=2, max_corr=0.5) is False
    diarios_b = {"2021-01-%02d" % d: (-0.02 if d % 2 == 0 else 0.03) for d in range(1, 30)}
    assert ES._valido(["a", "b"], id2sim, {"a": serie, "b": diarios_b}, max_moneda=2, max_corr=0.99) is True


# ---------------------- tramos walk-forward ----------------------
def test_bordes_y_netos_por_tramo():
    dias = [(f"2021-01-{d:02d}", 0.01) for d in range(1, 13)]         # 12 días
    bordes = ES._bordes_tramos(dias, 4)
    assert len(bordes) == 4 and bordes[-1] == ES.FIN
    netos = ES._netos_por_tramo(dias, bordes)
    assert len(netos) == 4 and abs(sum(netos) - 12.0) < 1e-9          # 12 días × 0.01 × 100 = 12%


# ---------------------- end to end ----------------------
def test_estudio_corre_y_reporta(tmp_path, monkeypatch, capsys):
    simbolos = ["BTC/USDT:USDT", "ETH/USDT:USDT", "SOL/USDT:USDT", "BNB/USDT:USDT"]
    escribir_mercados(str(tmp_path), simbolos, phi=0.3, n=8000, semilla=1)
    estado = {"bots": {
        "t1": _bot("t1", "titular", "ETH/USDT:USDT", TENDENCIA),
        "t2": _bot("t2", "titular", "SOL/USDT:USDT", CRUCE),
        "t3": _bot("t3", "titular", "BNB/USDT:USDT", TENDENCIA),
        "s1": _bot("s1", "suplente", "BTC/USDT:USDT", CRUCE),
        "s2": _bot("s2", "suplente", "ETH/USDT:USDT", CRUCE),
    }}
    (tmp_path / "estado_liga.json").write_text(json.dumps(estado), encoding="utf-8")
    cfg = _cfg(tmp_path)
    monkeypatch.setattr(ES, "cargar_config", lambda: cfg)
    monkeypatch.delenv("FABRICA_VIVO", raising=False)

    ES.main()
    out = capsys.readouterr().out
    assert "SUPLENTES vs TITULARES" in out
    assert "EQUIPO ACTUAL" in out
    assert "días +" in out and "/ −" in out
    assert "VEREDICTO" in out and "LÍMITES HONESTOS" in out
    assert "walk-forward" in out and "FDR" in out        # validación y corrección presentes


def test_escala_mas_combinaciones(tmp_path, monkeypatch, capsys):
    """Escala: 4 titulares × 8 suplentes = 32 combinaciones. Corre sin romper y aplica FDR sobre todas."""
    simbolos = ["BTC/USDT:USDT", "ETH/USDT:USDT", "SOL/USDT:USDT", "BNB/USDT:USDT",
                "XRP/USDT:USDT", "ADA/USDT:USDT", "LINK/USDT:USDT", "DOT/USDT:USDT"]
    escribir_mercados(str(tmp_path), simbolos, phi=0.3, n=7000, semilla=5)
    bots = {}
    for i, s in enumerate(simbolos[:4]):
        bots[f"t{i}"] = _bot(f"t{i}", "titular", s, TENDENCIA if i % 2 else CRUCE)
    for i, s in enumerate(simbolos):
        bots[f"s{i}"] = _bot(f"s{i}", "suplente", s, CRUCE if i % 2 else TENDENCIA)
    (tmp_path / "estado_liga.json").write_text(json.dumps({"bots": bots}), encoding="utf-8")
    cfg = _cfg(tmp_path)
    monkeypatch.setattr(ES, "cargar_config", lambda: cfg)
    monkeypatch.delenv("FABRICA_VIVO", raising=False)

    ES.main()
    out = capsys.readouterr().out
    assert "combinaciones" in out and "FDR sobre" in out
    assert "VEREDICTO" in out


def test_comprobado_aparece_con_suplente_dominante(tmp_path, monkeypatch, capsys):
    """Un suplente claramente superior y consistente en el tiempo debe poder quedar COMPROBADO (con pocas
    comparaciones, la corrección FDR lo deja pasar)."""
    # 'tramos' fuertes y uniformemente positivos → p chico; _bh_fdr con familia chica lo deja pasar.
    assert ES._pvalor_una_cola([2.0, 2.5, 1.8, 2.2, 2.1, 1.9])[0] < 0.001
    sobreviven = ES._bh_fdr([(("t1", "s1"), 0.0005), (("t2", "s1"), 0.30), (("t1", "s2"), 0.45)], 0.05)
    assert ("t1", "s1") in sobreviven                     # el dominante sobrevive la corrección


def test_sin_suplentes_no_rompe(tmp_path, monkeypatch, capsys):
    escribir_mercados(str(tmp_path), ["ETH/USDT:USDT", "SOL/USDT:USDT"], phi=0.3, n=4000, semilla=2)
    estado = {"bots": {"t1": _bot("t1", "titular", "ETH/USDT:USDT", TENDENCIA),
                       "t2": _bot("t2", "titular", "SOL/USDT:USDT", CRUCE)}}
    (tmp_path / "estado_liga.json").write_text(json.dumps(estado), encoding="utf-8")
    cfg = _cfg(tmp_path)
    monkeypatch.setattr(ES, "cargar_config", lambda: cfg)
    monkeypatch.delenv("FABRICA_VIVO", raising=False)
    ES.main()
    assert "No hay suplentes" in capsys.readouterr().out


def test_sin_estado_avisa(tmp_path, monkeypatch, capsys):
    cfg = _cfg(tmp_path)
    monkeypatch.setattr(ES, "cargar_config", lambda: cfg)
    monkeypatch.delenv("FABRICA_VIVO", raising=False)
    ES.main()
    assert "No encontré el estado en vivo" in capsys.readouterr().out


# ---------------------- guards: suplentes sin estrategia o sin datos ----------------------
def test_suplente_sin_estrategia_no_rompe(tmp_path, monkeypatch, capsys):
    escribir_mercados(str(tmp_path), ["ETH/USDT:USDT", "SOL/USDT:USDT", "BNB/USDT:USDT"], phi=0.3, n=6000, semilla=7)
    estado = {"bots": {
        "t1": _bot("t1", "titular", "ETH/USDT:USDT", TENDENCIA),
        "t2": _bot("t2", "titular", "SOL/USDT:USDT", CRUCE),
        "t3": _bot("t3", "titular", "BNB/USDT:USDT", TENDENCIA),
        "sx": {"id": "sx", "rol": "suplente", "simbolo": "ETH/USDT:USDT", "tf": "1h"},       # SIN estrategia
        "sy": {"id": "sy", "rol": "suplente", "simbolo": "ZZZ/USDT:USDT", "tf": "1h", "estrategia": CRUCE},  # sin datos
        "sz": _bot("sz", "suplente", "BNB/USDT:USDT", CRUCE),                                # bueno
    }}
    (tmp_path / "estado_liga.json").write_text(json.dumps(estado), encoding="utf-8")
    cfg = _cfg(tmp_path)
    monkeypatch.setattr(ES, "cargar_config", lambda: cfg)
    monkeypatch.delenv("FABRICA_VIVO", raising=False)

    ES.main()                                            # NO debe tirar excepción
    out = capsys.readouterr().out
    assert "Bots salteados al reconstruir" in out
    assert "sin estrategia" in out


# ---------------------- solo lectura ----------------------
def test_estudio_es_solo_lectura():
    import inspect
    src = inspect.getsource(ES)
    for prohibido in ("import ccxt", "ejecutor", "crear_orden", "api_key", "API_KEY", "create_order"):
        assert prohibido not in src, f"el estudio no debería contener '{prohibido}'"
