import pytest

from fabrica.ejecutor import EjecutorBinance, EjecutorBybit, Mercado, ejecutor_para
from tests.conftest import H, T0


class CcxtFalso:
    def __init__(self):
        self.ordenes, self.config = [], []
        self.trades = []
        self.posiciones = [{"symbol": "XRP/USDT:USDT", "contracts": 30, "side": "short", "entryPrice": 0.5, "info": {}}]

    def load_markets(self): return {}
    def market(self, s): return {"limits": {"amount": {"min": 0.1}, "cost": {"min": 5}}}
    def amount_to_precision(self, s, q): return f"{int(q * 10) / 10}"
    def price_to_precision(self, s, p): return f"{p:.4f}"
    def set_position_mode(self, *a): self.config.append("one-way")
    def set_margin_mode(self, m, s): self.config.append(m)
    def set_leverage(self, n, s): self.config.append(n)
    def fetch_positions(self, s): return self.posiciones
    def fetch_ticker(self, s): return {"last": 0.49}
    def cancel_all_orders(self, s, params=None): self.ordenes.append(("cancelar", params))
    def fetch_my_trades(self, s, since=None): return self.trades

    def fetch_ohlcv(self, s, tf, limit):
        return [[T0 + i * H, 1, 2, 0.5, 1.5, 10] for i in range(5)]

    def create_order(self, s, tipo, lado, q, precio=None, params=None):
        self.ordenes.append((tipo, lado, q, params or {}))
        return {"average": 0.5, "filled": q}


def test_mercado():
    m = Mercado(CcxtFalso())
    v = m.velas("XRP/USDT:USDT", "1h", 1000, T0 + 4 * H + 60_000)  # la vela 4 todavía no cerró
    assert len(v) == 4
    assert m.limites("XRP/USDT:USDT") == (0.1, 5) and m.ajustar("XRP/USDT:USDT", 12.37) == 12.3


def test_ejecutor_abre_protege_y_cierra():
    cli = CcxtFalso()
    ej = EjecutorBinance(cli, 3)
    precio, q = ej.abrir("XRP/USDT:USDT", -1, 30)
    assert cli.config == ["one-way", "isolated", 3]
    assert cli.ordenes[0] == ("market", "sell", 30, {}) and precio == 0.5
    assert ej.posicion("XRP/USDT:USDT") == {"lado": -1, "cantidad": 30.0, "entrada": 0.5}
    assert ej.proteger("XRP/USDT:USDT", -1, 30, 0.51, 0.48) == []
    assert cli.ordenes[1] == ("market", "buy", 30, {"stopLossPrice": 0.51, "reduceOnly": True})
    assert cli.ordenes[2] == ("market", "buy", 30, {"takeProfitPrice": 0.48, "reduceOnly": True})
    cli.trades = [{"side": "sell", "amount": 30, "price": 0.5, "fee": {"cost": 0.0075, "currency": "USDT"}, "info": {}},
                  {"side": "buy", "amount": 30, "price": 0.48, "fee": {"cost": 0.0072, "currency": "USDT"},
                   "info": {"realizedPnl": "0.6"}}]
    salida, pnl = ej.cerrar("XRP/USDT:USDT", {"lado": -1, "entrada": 0.5, "cantidad": 30, "abierta_ts": 0})
    assert ("market", "buy", 30.0, {"reduceOnly": True}) in cli.ordenes
    assert salida == pytest.approx(0.48) and pnl == pytest.approx(0.6 - 0.0147)


class CcxtTP(CcxtFalso):
    """Cliente falso que registra el PRECIO de cada orden y puede rechazar algunos tipos,
    para probar el take-profit maker (límite post-only) y sus respaldos."""

    def __init__(self, rechazar=()):
        super().__init__()
        self.rechazar = set(rechazar)  # 'limit' y/o 'tp_mercado'

    def create_order(self, s, tipo, lado, q, precio=None, params=None):
        params = params or {}
        if tipo == "limit" and "limit" in self.rechazar:
            raise Exception("post-only rechazado (el precio ya cruzó)")
        if tipo == "market" and "takeProfitPrice" in params and "tp_mercado" in self.rechazar:
            raise Exception("take-profit a mercado rechazado")
        self.ordenes.append((tipo, lado, q, precio, params))
        return {"average": 0.5, "filled": q}


def _stops(ordenes):
    return [o for o in ordenes if "stopLossPrice" in o[-1]]


def test_tp_maker_pone_limite_post_only_y_el_stop_a_mercado():
    """Con tp_maker: el stop sigue a mercado (disparo) y el take-profit es una orden LÍMITE
    post-only reduceOnly al precio objetivo. Exactamente dos órdenes: ni de menos ni duplicadas."""
    cli = CcxtTP()
    ej = EjecutorBinance(cli, 3, tp_maker=True)
    assert ej.proteger("XRP/USDT:USDT", -1, 30, 0.51, 0.48) == []
    assert cli.ordenes[0] == ("market", "buy", 30, None, {"stopLossPrice": 0.51, "reduceOnly": True})
    assert cli.ordenes[1] == ("limit", "buy", 30, 0.48, {"postOnly": True, "reduceOnly": True})
    assert len(cli.ordenes) == 2


def test_sin_tp_maker_el_take_profit_sigue_a_mercado():
    """Sin tp_maker (por defecto) el comportamiento es idéntico al de siempre: todo a mercado."""
    cli = CcxtTP()
    ej = EjecutorBinance(cli, 3)
    assert ej.proteger("XRP/USDT:USDT", -1, 30, 0.51, 0.48) == []
    assert cli.ordenes[0] == ("market", "buy", 30, None, {"stopLossPrice": 0.51, "reduceOnly": True})
    assert cli.ordenes[1] == ("market", "buy", 30, None, {"takeProfitPrice": 0.48, "reduceOnly": True})
    assert len(cli.ordenes) == 2


def test_tp_maker_si_rechazan_el_limite_cae_a_mercado():
    """Si el exchange rechaza el límite post-only, el take-profit vuelve a mercado y la posición
    nunca queda sin salida. El stop queda puesto UNA sola vez (no se duplica al reintentar)."""
    cli = CcxtTP(rechazar=["limit"])
    ej = EjecutorBinance(cli, 3, tp_maker=True)
    assert ej.proteger("XRP/USDT:USDT", -1, 30, 0.51, 0.48) == []
    assert len(_stops(cli.ordenes)) == 1
    tp = [o for o in cli.ordenes if "takeProfitPrice" in o[-1]]
    assert len(tp) == 1 and tp[0][0] == "market" and tp[0][-1]["takeProfitPrice"] == 0.48
    # no quedó ninguna orden límite viva (la rechazada no se registró)
    assert not [o for o in cli.ordenes if o[0] == "limit"]


def test_tp_maker_si_todo_falla_igual_queda_el_stop():
    """Peor caso: ni el límite ni el respaldo a mercado entran. Igual el stop queda puesto
    (la posición NO queda sin protección) y se reporta solo el error del take-profit."""
    cli = CcxtTP(rechazar=["limit", "tp_mercado"])
    ej = EjecutorBinance(cli, 3, tp_maker=True)
    errores = ej.proteger("XRP/USDT:USDT", -1, 30, 0.51, 0.48)
    assert len(errores) == 1 and errores[0].startswith("take-profit:")
    assert len(_stops(cli.ordenes)) == 1  # el stop entró igual


def test_tp_maker_cerrar_cancela_el_limite_y_no_deja_nada_abierto():
    """Al cerrar (por tiempo/señal/stop software), se cancelan TODAS las órdenes: la límite del
    take-profit no queda viva ni duplica el cierre."""
    cli = CcxtTP()
    ej = EjecutorBinance(cli, 3, tp_maker=True)
    ej.proteger("XRP/USDT:USDT", -1, 30, 0.51, 0.48)
    cli.trades = [{"side": "sell", "amount": 30, "price": 0.5, "fee": {"cost": 0.0075, "currency": "USDT"}, "info": {}},
                  {"side": "buy", "amount": 30, "price": 0.48, "fee": {"cost": 0.0072, "currency": "USDT"},
                   "info": {"realizedPnl": "0.6"}}]
    ej.cerrar("XRP/USDT:USDT", {"lado": -1, "entrada": 0.5, "cantidad": 30, "abierta_ts": 0})
    assert ("cancelar", {"trigger": True}) in cli.ordenes and ("cancelar", {}) in cli.ordenes


def test_tp_maker_sin_tp_solo_pone_el_stop():
    """Si la estrategia no tiene take-profit, solo se pone el stop (ni límite ni nada de más)."""
    cli = CcxtTP()
    ej = EjecutorBinance(cli, 3, tp_maker=True)
    assert ej.proteger("XRP/USDT:USDT", -1, 30, 0.51, None) == []
    assert len(cli.ordenes) == 1 and "stopLossPrice" in cli.ordenes[0][-1]


def test_resultado_cierre_suma_llenados_parciales_del_tp():
    """El TP maker puede llenarse en varios pedazos (parciales). resultado_cierre lee el registro
    real del exchange y SUMA todos los cierres: la contabilidad final queda completa y correcta
    aunque haya habido llenados parciales (caso nuevo que no existía con el TP a mercado)."""
    cli = CcxtTP()
    ej = EjecutorBinance(cli, 3, tp_maker=True)
    # corto 30: dos compras parciales (10 + 20) que cierran la posición en dos pedazos
    cli.trades = [
        {"side": "sell", "amount": 30, "price": 0.50, "fee": {"cost": 0.0075, "currency": "USDT"}, "info": {}},
        {"side": "buy", "amount": 10, "price": 0.48, "fee": {"cost": 0.0024, "currency": "USDT"},
         "info": {"realizedPnl": "0.2"}},
        {"side": "buy", "amount": 20, "price": 0.48, "fee": {"cost": 0.0048, "currency": "USDT"},
         "info": {"realizedPnl": "0.4"}},
    ]
    salida, pnl = ej.resultado_cierre("XRP/USDT:USDT", {"lado": -1, "entrada": 0.5, "cantidad": 30, "abierta_ts": 0})
    assert salida == pytest.approx(0.48)
    assert pnl == pytest.approx(0.6 - (0.0075 + 0.0024 + 0.0048))


def test_medir_salida_desglosa_maker_vs_taker():
    """Con tp_maker, resultado_cierre deja en ultimo_desglose cuántos cierres fueron maker vs taker,
    la comisión real de salida y cuánto habría costado todo a taker (el ahorro). Solo medición: no
    cambia el precio ni el resultado que devuelve."""
    cli = CcxtFalso()
    ej = EjecutorBinance(cli, 3, comision_pct=0.05, tp_maker=True)  # self.comision = 0.0005
    # cierre de un short en dos pedazos: uno maker (comisión chica) y uno taker
    cli.trades = [
        {"side": "sell", "amount": 30, "price": 0.50, "fee": {"cost": 0.0075, "currency": "USDT"}, "info": {}},
        {"side": "buy", "amount": 10, "price": 0.48, "takerOrMaker": "maker",
         "fee": {"cost": 0.00096, "currency": "USDT"}, "info": {"realizedPnl": "0.2"}},
        {"side": "buy", "amount": 20, "price": 0.48, "takerOrMaker": "taker",
         "fee": {"cost": 0.0048, "currency": "USDT"}, "info": {"realizedPnl": "0.4"}},
    ]
    ej.resultado_cierre("XRP/USDT:USDT", {"lado": -1, "entrada": 0.5, "cantidad": 30, "abierta_ts": 0})
    d = ej.ultimo_desglose
    assert d["fills"] == 2 and d["fills_maker"] == 1 and d["fills_taker"] == 1
    nocional = 0.48 * 10 + 0.48 * 20
    assert d["nocional"] == pytest.approx(nocional)
    assert d["comision_salida"] == pytest.approx(0.00096 + 0.0048)
    assert d["comision_taker_equiv"] == pytest.approx(nocional * 0.0005)
    assert d["ahorro"] == pytest.approx(nocional * 0.0005 - (0.00096 + 0.0048))


def test_sin_tp_maker_no_mide_desglose():
    """Sin tp_maker, resultado_cierre NO arma ningún desglose: ultimo_desglose queda en None."""
    cli = CcxtFalso()
    ej = EjecutorBinance(cli, 3)
    cli.trades = [{"side": "sell", "amount": 30, "price": 0.5, "fee": {"cost": 0.0075, "currency": "USDT"}, "info": {}},
                  {"side": "buy", "amount": 30, "price": 0.48, "takerOrMaker": "maker",
                   "fee": {"cost": 0.0072, "currency": "USDT"}, "info": {"realizedPnl": "0.6"}}]
    ej.resultado_cierre("XRP/USDT:USDT", {"lado": -1, "entrada": 0.5, "cantidad": 30, "abierta_ts": 0})
    assert ej.ultimo_desglose is None


def test_fee_usdt_ignora_comision_en_otra_moneda():
    """La comisión solo se cuenta si viene en USDT (o sin moneda). Una comisión en BNB no se suma
    como si fuera USDT: se descarta para no ensuciar la medición."""
    assert EjecutorBinance._fee_usdt({"fee": {"cost": 0.01, "currency": "USDT"}}) == pytest.approx(0.01)
    assert EjecutorBinance._fee_usdt({"fee": {"cost": 0.01, "currency": "BNB"}}) == 0.0
    assert EjecutorBinance._fee_usdt({"fee": {"cost": 0.01}}) == pytest.approx(0.01)
    assert EjecutorBinance._fee_usdt({}) == 0.0


def test_ejecutor_para_elige_clase():
    assert ejecutor_para("binance") is EjecutorBinance
    assert ejecutor_para("bybit") is EjecutorBybit


def test_apalancamiento_ya_puesto_no_rompe_la_orden():
    """Bybit devuelve error 110043 'leverage not modified' si el apalancamiento ya estaba en ese valor.
    No es una falla: la orden igual se tiene que abrir (si no, se pierde la señal)."""
    class CliLeverage(CcxtFalso):
        def set_leverage(self, n, s):
            raise Exception('bybit {"retCode":110043,"retMsg":"leverage not modified"}')
    cli = CliLeverage()
    precio, q = EjecutorBybit(cli, 3).abrir("XRP/USDT:USDT", -1, 30)
    assert precio == 0.5 and q == 30
    assert cli.ordenes[0] == ("market", "sell", 30, {})


def test_otro_error_de_apalancamiento_si_se_reporta():
    """Un error real de apalancamiento (no el benigno 110043) sí debe cortar la orden."""
    class CliLeverage(CcxtFalso):
        def set_leverage(self, n, s):
            raise Exception("permiso denegado")
    with pytest.raises(Exception, match="permiso denegado"):
        EjecutorBybit(CliLeverage(), 3).abrir("XRP/USDT:USDT", -1, 30)
    assert ejecutor_para(None) is EjecutorBinance        # por defecto, binance
    assert ejecutor_para("otro") is EjecutorBinance      # desconocido -> binance


def test_bybit_lee_saldo_unificado():
    class CliBybit(CcxtFalso):
        def fetch_balance(self):  # Bybit no trae info.assets, sí el total unificado
            return {"USDT": {"total": 237.5}}
    ej = EjecutorBybit(CliBybit(), 3)
    assert ej.saldo() == pytest.approx(237.5)


def test_bybit_cierra_leyendo_execpnl():
    cli = CcxtFalso()
    ej = EjecutorBybit(cli, 3)
    # Bybit pone la ganancia realizada en info.execPnl (no en realizedPnl)
    cli.trades = [{"side": "sell", "amount": 30, "price": 0.5, "fee": {"cost": 0.0075, "currency": "USDT"}, "info": {}},
                  {"side": "buy", "amount": 30, "price": 0.48, "fee": {"cost": 0.0072, "currency": "USDT"},
                   "info": {"execPnl": "0.6"}}]
    salida, pnl = ej.cerrar("XRP/USDT:USDT", {"lado": -1, "entrada": 0.5, "cantidad": 30, "abierta_ts": 0})
    assert salida == pytest.approx(0.48) and pnl == pytest.approx(0.6 - 0.0147)


def test_externos_vivo():
    import json
    import pandas as pd
    cli = CcxtFalso()
    cli.fetch_funding_rate_history = lambda s, limit: [{"timestamp": T0, "fundingRate": 0.0003}]

    class R:
        def raise_for_status(self): pass
        def json(self): return {"data": [{"timestamp": str((T0 - 86_400_000) // 1000), "value": "12"}]}
    m = Mercado(cli)
    velas = m.velas("XRP/USDT:USDT", "1h", 1000, T0 + 10 * H)
    ext = m.externos_vivo("XRP/USDT:USDT", "1h", velas, T0 + 10 * H, http_get=lambda url, timeout: R())
    assert ext["funding"][-1] == pytest.approx(0.03) and ext["fng"][-1] == 12 and len(ext["btc"]) == len(velas)
