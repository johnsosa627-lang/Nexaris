"""Tests de la lógica pura de estudio_integrar_candidata (no necesita velas: trabaja sobre trades)."""
import numpy as np

from fabrica import estudio_integrar_candidata as EIC


DIA = 86_400_000


def _cfg():
    return {
        "riesgo": {"riesgo_por_operacion_pct": 1.0, "riesgo_total_max_pct": 3.0},
        "fondeo": {"meta_pct": 10, "perdida_dia_pct": 4, "perdida_total_pct": 6,
                   "taper_piso": 0.25, "margen_freno": 0.8},
        "liga": {"max_titulares_por_moneda": 2},
    }


def test_moneda_base():
    assert EIC._moneda("BTC/USDT") == "BTC"
    assert EIC._moneda("ETHUSDT") == "ETH"
    assert EIC._moneda("sol/usdc") == "SOL"
    assert EIC._moneda("XRPBUSD") == "XRP"


def test_diarios_agrupa_por_dia_de_salida():
    # dos trades que cierran el mismo día se suman; otro día aparte
    trades = [(0, 1 * DIA + 1000, 0.5), (0, 1 * DIA + 2000, -0.2), (0, 3 * DIA, 1.0)]
    d = EIC._diarios_de(trades)
    assert len(d) == 2
    assert abs(sum(d.values()) - (0.5 - 0.2 + 1.0)) < 1e-9


def test_params_fondeo_no_sube_riesgo():
    p = EIC._params_fondeo(_cfg())
    # el tope de exposición total es EXACTAMENTE riesgo_total_max_pct (no lo cambia el estudio)
    assert p["cap_total"] == 3.0
    assert p["meta"] == 0.10 and p["dia_lim"] == 0.04 and p["tot_lim"] == 0.06


def test_elegir_mejor_prefiere_valido_y_mas_aprueba():
    swaps = [
        {"saca_simbolo": "A", "pasa": 90.0, "rompe": 5.0, "net": 1.0, "valido_moneda": False},
        {"saca_simbolo": "B", "pasa": 70.0, "rompe": 5.0, "net": 1.0, "valido_moneda": True},
        {"saca_simbolo": "C", "pasa": 80.0, "rompe": 5.0, "net": 1.0, "valido_moneda": True},
    ]
    mejor, validos = EIC._elegir_mejor(swaps)
    assert len(validos) == 2
    assert mejor["saca_simbolo"] == "C"  # entre los válidos, el que más aprueba (no el inválido con 90)


def test_elegir_mejor_desempata_por_rotura_y_neto():
    swaps = [
        {"saca_simbolo": "A", "pasa": 80.0, "rompe": 10.0, "net": 5.0, "valido_moneda": True},
        {"saca_simbolo": "B", "pasa": 80.0, "rompe": 3.0, "net": 1.0, "valido_moneda": True},
    ]
    mejor, _ = EIC._elegir_mejor(swaps)
    assert mejor["saca_simbolo"] == "B"  # igual aprobación → la que menos rompe


def test_elegir_mejor_sin_validos_cae_a_todos():
    swaps = [{"saca_simbolo": "A", "pasa": 50.0, "rompe": 1.0, "net": 0.0, "valido_moneda": False}]
    mejor, validos = EIC._elegir_mejor(swaps)
    assert validos == [] and mejor["saca_simbolo"] == "A"


def _titular(id_, simbolo, moneda, trades):
    return {"id": id_, "simbolo": simbolo, "moneda": moneda, "trades": trades}


def test_armar_swaps_un_swap_por_titular_y_limite_moneda():
    p = EIC._params_fondeo(_cfg())
    # equipo: 2 en BTC, 1 en ETH. Candidata en BTC → sacar el de ETH deja 3 BTC → inválido.
    def serie(n, r):
        return [(i * DIA, i * DIA + 1000, r) for i in range(1, n + 1)]
    tits = [
        _titular("b1", "BTC/USDT", "BTC", serie(5, 0.3)),
        _titular("b2", "BTC/USDT", "BTC", serie(5, 0.2)),
        _titular("e1", "ETH/USDT", "ETH", serie(5, 0.1)),
    ]
    cand_trades = serie(5, 0.4)
    base_trades = [tr for t in tits for tr in t["trades"]]
    base_f = EIC._fondeo(base_trades, p)
    base_net, base_dd = EIC._neto_dd(base_trades)
    swaps = EIC._armar_swaps(tits, cand_trades, "BTC", base_net, base_dd, base_f, p, 2)
    assert len(swaps) == 3
    porsim = {s["saca_id"]: s for s in [dict(sw, saca_id=t["id"]) for sw, t in zip(swaps, tits)]}
    # sacar un BTC → quedan 1 BTC + candidata BTC = 2 BTC → válido
    assert swaps[0]["valido_moneda"] is True
    assert swaps[1]["valido_moneda"] is True
    # sacar el ETH → quedan 2 BTC + candidata BTC = 3 BTC → inválido
    assert swaps[2]["valido_moneda"] is False
    # los deltas son relativos a la base
    for s in swaps:
        assert abs(s["d_net"] - (s["net"] - base_net)) < 1e-9


def test_neto_dd_signo():
    # todo ganador → neto positivo, caída chica; todo perdedor → neto negativo
    gan = [(i * DIA, i * DIA + 1, 0.5) for i in range(1, 11)]
    per = [(i * DIA, i * DIA + 1, -0.5) for i in range(1, 11)]
    ng, _ = EIC._neto_dd(gan)
    nps, _ = EIC._neto_dd(per)
    assert ng > 0 and nps < 0
