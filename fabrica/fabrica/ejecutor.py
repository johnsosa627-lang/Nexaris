"""Conexión con los exchanges de futuros USDT-M.

- Mercado: datos públicos (velas, precio, mínimos). Siempre de Binance (la cuenta principal), sin claves.
- EjecutorBinance: órdenes de los TITULARES en Demo Trading (testnet) o real. Margen aislado,
  stop-loss y take-profit puestos en el exchange (reduceOnly) y vigilados además por software.
- EjecutorBybit: lo mismo sobre Bybit, pensado para las cuentas de fondeo (ej. HyroTrader, que
  corre el bot en una subcuenta de Bybit). APAGADO por defecto: solo se usa si EXCHANGE=bybit.
  Como la API es casi idéntica (ccxt), hereda todo de EjecutorBinance y solo cambia lo mínimo.
"""
import logging
import time
from typing import Optional, Tuple

import pandas as pd

log = logging.getLogger("fabrica")


def _ccxt():
    import ccxt
    return ccxt


class Mercado:
    def __init__(self, cliente=None):
        self.cliente = cliente or _ccxt().binanceusdm({"enableRateLimit": True})
        self._cargado = False

    def _cargar(self):
        if not self._cargado:
            self.cliente.load_markets()
            self._cargado = True

    def velas(self, simbolo: str, tf: str, limite: int, ahora_ms: int) -> pd.DataFrame:
        from .datos import COLUMNAS, tf_ms
        crudo = self.cliente.fetch_ohlcv(simbolo, tf, limit=min(limite, 1500))
        df = pd.DataFrame(crudo, columns=COLUMNAS)
        df = df[df["ts"] + tf_ms(tf) <= ahora_ms]  # solo velas cerradas
        for c in COLUMNAS[1:]:
            df[c] = df[c].astype(float)
        return df.reset_index(drop=True)

    def precio(self, simbolo: str) -> float:
        t = self.cliente.fetch_ticker(simbolo)
        return float(t.get("last") or t.get("close"))

    def externos_vivo(self, simbolo: str, tf: str, velas: pd.DataFrame, ahora_ms: int, http_get=None) -> dict:
        """Funding, cierre de Bitcoin y Miedo y Codicia alineados con `velas` (los mismos datos que usó la fábrica)."""
        from .datos import SIMBOLO_LIDER, externos_para
        crudo = self.cliente.fetch_funding_rate_history(simbolo, limit=200)
        funding = pd.DataFrame([{"ts": int(x["timestamp"]), "tasa": float(x["fundingRate"])} for x in crudo],
                               columns=["ts", "tasa"])
        lider = velas if simbolo == SIMBOLO_LIDER else self.velas(SIMBOLO_LIDER, tf, len(velas), ahora_ms)
        return externos_para(velas["ts"].to_numpy(), tf, funding, lider, self._miedo_codicia(ahora_ms, http_get))

    def _miedo_codicia(self, ahora_ms: int, http_get=None) -> pd.DataFrame:
        guardado = getattr(self, "_fng", None)
        if guardado is not None and ahora_ms - guardado[0] < 3_600_000:
            return guardado[1]
        import requests
        r = (http_get or requests.get)("https://api.alternative.me/fng/?limit=30&format=json", timeout=15)
        r.raise_for_status()
        df = pd.DataFrame([{"ts": int(x["timestamp"]) * 1000, "valor": float(x["value"])} for x in r.json()["data"]],
                          columns=["ts", "valor"]).sort_values("ts").reset_index(drop=True)
        self._fng = (ahora_ms, df)
        return df

    def limites(self, simbolo: str) -> Tuple[Optional[float], Optional[float]]:
        self._cargar()
        lim = self.cliente.market(simbolo).get("limits", {})
        return (lim.get("amount") or {}).get("min"), (lim.get("cost") or {}).get("min")

    def ajustar(self, simbolo: str, cantidad: float) -> float:
        self._cargar()
        try:
            return float(self.cliente.amount_to_precision(simbolo, cantidad))
        except Exception:  # noqa: BLE001 - por debajo de la precisión mínima
            return 0.0


def crear_cliente_privado(modo: str, api_key: str, secret: str, exchange: str = "binance"):
    """Cliente privado de ccxt. `exchange` por defecto es binance (no cambia nada de lo que ya anda)."""
    if (exchange or "binance").strip().lower() == "bybit":
        return crear_cliente_bybit(modo, api_key, secret)
    cliente = _ccxt().binanceusdm({"apiKey": api_key, "secret": secret, "enableRateLimit": True,
                                   "options": {"adjustForTimeDifference": True}})
    if modo == "testnet":
        cliente.enable_demo_trading(True)  # Binance reemplazó el testnet de futuros por "Demo Trading"
    return cliente


def crear_cliente_bybit(modo: str, api_key: str, secret: str):
    """Cliente de Bybit para futuros perpetuos USDT (categoría linear). Para cuentas de fondeo.

    `modo` 'testnet'/'demo' usa la cuenta Demo de Bybit (la que piden los exámenes de fondeo);
    'real' opera en vivo. Las claves nunca se guardan en el repo: llegan por variables de entorno.
    """
    cliente = _ccxt().bybit({"apiKey": api_key, "secret": secret, "enableRateLimit": True,
                             "options": {"defaultType": "swap", "adjustForTimeDifference": True}})
    if modo in ("testnet", "demo"):
        cliente.enable_demo_trading(True)
    return cliente


def _lado_orden(lado: int, cerrar: bool = False) -> str:
    compra = lado == 1
    if cerrar:
        compra = not compra
    return "buy" if compra else "sell"


class EjecutorBinance:
    def __init__(self, cliente, apalancamiento: int = 3, comision_pct: float = 0.05,
                 tp_maker: bool = False):
        self.cliente = cliente
        self.apalancamiento = apalancamiento
        self.comision = comision_pct / 100
        # tp_maker=True: el take-profit se pone como orden LÍMITE post-only (maker, comisión más
        # baja) en vez de a mercado (taker). El stop y las entradas NO cambian. Apagado por defecto:
        # solo se prende desde config (costos.tp_maker) cuando John lo autoriza.
        self.tp_maker = tp_maker
        # Medición del TP maker: desglose de la ÚLTIMA salida (maker/taker, comisión real y ahorro). Lo lee
        # la liga para registrarlo. Queda en None hasta que haya un cierre leído del exchange.
        self.ultimo_desglose = None
        self._preparados = set()

    def preparar(self, simbolo: str):
        if simbolo in self._preparados:
            return
        if not self._preparados:
            self.cliente.load_markets()
            try:
                self.cliente.set_position_mode(False)  # una sola posición neta por moneda
            except Exception as e:  # noqa: BLE001
                log.info("Modo de posición: %s", e)
        try:
            self.cliente.set_margin_mode("isolated", simbolo)
        except Exception as e:  # noqa: BLE001 - "No need to change margin type" es normal
            log.info("Margen aislado %s: %s", simbolo, e)
        try:
            self.cliente.set_leverage(self.apalancamiento, simbolo)
        except Exception as e:  # noqa: BLE001
            # Bybit devuelve error 110043 "leverage not modified" si el apalancamiento ya estaba en ese
            # valor: NO es una falla (si no, se perdía la señal). Cualquier otro error sí se reporta.
            if "110043" in str(e) or "not modified" in str(e).lower():
                log.info("Apalancamiento %s ya estaba en %sx", simbolo, self.apalancamiento)
            else:
                raise
        self._preparados.add(simbolo)

    def saldo(self) -> float:
        b = self.cliente.fetch_balance()
        for a in (b.get("info") or {}).get("assets", []) or []:
            if a.get("asset") == "USDT" and a.get("walletBalance") is not None:
                return float(a["walletBalance"])
        return float((b.get("USDT") or {}).get("total") or 0.0)

    def precio(self, simbolo: str) -> float:
        t = self.cliente.fetch_ticker(simbolo)
        return float(t.get("last") or t.get("close"))

    def posicion(self, simbolo: str) -> Optional[dict]:
        for p in self.cliente.fetch_positions([simbolo]):
            if p.get("symbol") != simbolo:
                continue
            cantidad = abs(float(p.get("contracts") or 0))
            if cantidad > 0:
                lado = p.get("side")
                if lado not in ("long", "short"):
                    lado = "long" if float((p.get("info") or {}).get("positionAmt", 0)) > 0 else "short"
                return {"lado": 1 if lado == "long" else -1, "cantidad": cantidad, "entrada": float(p.get("entryPrice"))}
        return None

    def abrir(self, simbolo: str, lado: int, cantidad: float) -> Tuple[float, float]:
        self.preparar(simbolo)
        orden = self.cliente.create_order(simbolo, "market", _lado_orden(lado), cantidad)
        precio, ejecutada = orden.get("average"), orden.get("filled") or cantidad
        if not precio:
            time.sleep(1)
            pos = self.posicion(simbolo)
            precio, ejecutada = (pos["entrada"], pos["cantidad"]) if pos else (self.precio(simbolo), cantidad)
        return float(precio), float(ejecutada)

    def _precio_ok(self, simbolo, precio):
        try:
            return float(self.cliente.price_to_precision(simbolo, precio))
        except Exception:  # noqa: BLE001
            return precio

    def _orden_cierre(self, simbolo, lado, cantidad, tipo, precio, extra):
        """Una orden que SOLO puede reducir la posición (reduceOnly): nunca abre nada nuevo."""
        return self.cliente.create_order(simbolo, tipo, _lado_orden(lado, cerrar=True), cantidad, precio,
                                          {**extra, "reduceOnly": True})

    def _tp_mercado(self, simbolo, lado, cantidad, tp) -> Optional[str]:
        """Take-profit a MERCADO (taker): disparo por precio, como siempre. Devuelve el error o None."""
        try:
            self._orden_cierre(simbolo, lado, cantidad, "market", None,
                               {"takeProfitPrice": self._precio_ok(simbolo, tp)})
            return None
        except Exception as e:  # noqa: BLE001
            log.error("No se pudo poner el take-profit en %s: %s", simbolo, e)
            return f"take-profit: {e}"

    def _tp_maker(self, simbolo, lado, cantidad, tp) -> Optional[str]:
        """Take-profit como orden LÍMITE post-only (maker, reduceOnly): comisión más baja.

        Si el exchange la rechaza (el precio ya cruzó y post-only no puede ser maker, o cualquier
        otro motivo), NO deja la posición sin salida: cae al take-profit a mercado de siempre.
        El stop-loss ya quedó puesto aparte, así que la posición nunca queda sin protección.
        """
        try:
            self._orden_cierre(simbolo, lado, cantidad, "limit", self._precio_ok(simbolo, tp),
                               {"postOnly": True})
            return None
        except Exception as e:  # noqa: BLE001
            log.warning("Take-profit maker rechazado en %s (%s): vuelvo al take-profit a mercado.", simbolo, e)
            return self._tp_mercado(simbolo, lado, cantidad, tp)

    def proteger(self, simbolo: str, lado: int, cantidad: float, stop: float, tp: Optional[float]) -> list:
        """Pone stop-loss (y take-profit si hay) en el exchange. Devuelve la lista de errores.

        El stop-loss SIEMPRE se pone PRIMERO y por separado: aunque el take-profit falle, la
        posición nunca queda sin protección. Con tp_maker=True el take-profit es una orden límite
        post-only (maker); si no se puede, vuelve al take-profit a mercado.
        """
        errores = []
        try:
            self._orden_cierre(simbolo, lado, cantidad, "market", None,
                               {"stopLossPrice": self._precio_ok(simbolo, stop)})
        except Exception as e:  # noqa: BLE001
            log.error("No se pudo poner el stop-loss en %s: %s", simbolo, e)
            errores.append(f"stop-loss: {e}")
        if tp is not None:
            err = (self._tp_maker if self.tp_maker else self._tp_mercado)(simbolo, lado, cantidad, tp)
            if err:
                errores.append(err)
        return errores

    def cancelar_protecciones(self, simbolo: str):
        for params in ({"trigger": True}, {}):
            try:
                self.cliente.cancel_all_orders(simbolo, params)
            except Exception as e:  # noqa: BLE001
                log.info("Cancelar órdenes %s %s: %s", simbolo, params, e)

    def mover_stop(self, simbolo: str, lado: int, cantidad: float, stop: float, tp: Optional[float]) -> list:
        self.cancelar_protecciones(simbolo)
        return self.proteger(simbolo, lado, cantidad, stop, tp)

    def cerrar_parcial(self, simbolo: str, lado: int, cantidad: float) -> float:
        """Cierra `cantidad` de la posición a mercado (solo reduce). Devuelve el precio promedio."""
        orden = self.cliente.create_order(simbolo, "market", _lado_orden(lado, cerrar=True), cantidad, None,
                                          {"reduceOnly": True})
        return float(orden.get("average") or self.precio(simbolo))

    def cerrar(self, simbolo: str, pos: dict) -> Tuple[float, float]:
        actual = self.posicion(simbolo)
        precio_orden = None
        if actual:
            orden = self.cliente.create_order(simbolo, "market", _lado_orden(actual["lado"], cerrar=True),
                                              actual["cantidad"], None, {"reduceOnly": True})
            precio_orden = orden.get("average")
        self.cancelar_protecciones(simbolo)
        return self.resultado_cierre(simbolo, pos, precio_orden)

    @staticmethod
    def _realizado_de_trade(t: dict) -> float:
        """Ganancia/pérdida realizada de una operación (Binance la pone en info.realizedPnl)."""
        return float((t.get("info") or {}).get("realizedPnl", 0) or 0)

    @staticmethod
    def _fee_usdt(t: dict) -> float:
        fee = t.get("fee") or {}
        return float(fee.get("cost") or 0) if fee.get("currency") in (None, "USDT") else 0.0

    def _medir_salida(self, cierres: list):
        """Desglose de las ejecuciones de salida para medir el TP maker: cuántas fueron maker vs taker, la
        comisión real cobrada en la salida y cuánto habría costado todo a taker (el ahorro). Solo medición."""
        maker = sum(1 for t in cierres if (t.get("takerOrMaker") == "maker"))
        nocional = sum(float(t["price"]) * float(t["amount"]) for t in cierres)
        comision_salida = sum(self._fee_usdt(t) for t in cierres)
        equiv_taker = nocional * self.comision  # lo que costaría esa misma salida 100% a taker
        self.ultimo_desglose = {"fills": len(cierres), "fills_maker": maker, "fills_taker": len(cierres) - maker,
                                "nocional": nocional, "comision_salida": comision_salida,
                                "comision_taker_equiv": equiv_taker, "ahorro": equiv_taker - comision_salida}

    def resultado_cierre(self, simbolo: str, pos: dict, precio_estimado: Optional[float] = None) -> Tuple[float, float]:
        """Precio de salida y resultado en USDT, leídos de las operaciones reales del exchange."""
        self.cancelar_protecciones(simbolo)
        self.ultimo_desglose = None
        desde = int(pos.get("abierta_ts", 0)) - 5_000
        for intento in range(3):
            try:
                trades = self.cliente.fetch_my_trades(simbolo, since=desde)
            except Exception as e:  # noqa: BLE001
                log.warning("No se pudieron leer los trades de %s: %s", simbolo, e)
                break
            cierres = [t for t in trades if t.get("side") == _lado_orden(pos["lado"], cerrar=True)]
            if cierres:
                cantidad = sum(float(t["amount"]) for t in cierres)
                salida = sum(float(t["price"]) * float(t["amount"]) for t in cierres) / cantidad
                realizado = sum(self._realizado_de_trade(t) for t in cierres)
                comisiones = sum(self._fee_usdt(t) for t in trades)
                if self.tp_maker:
                    self._medir_salida(cierres)
                return salida, realizado - comisiones
            time.sleep(1 + intento)
        salida = float(precio_estimado or self.precio(simbolo))
        pnl = pos["lado"] * (salida - pos["entrada"]) * pos["cantidad"] - self.comision * (pos["entrada"] + salida) * pos["cantidad"]
        return salida, pnl + pos.get("realizado_usdt", 0.0)  # más lo cobrado en una salida parcial


class EjecutorBybit(EjecutorBinance):
    """Ejecutor para Bybit (cuentas de fondeo). APAGADO por defecto.

    Mismas órdenes que en Binance a través de ccxt; solo cambian dos detalles del exchange:
    - el saldo se lee del balance unificado (Bybit no trae `info.assets[].walletBalance`);
    - la ganancia realizada por operación viene en `info.execPnl`, no en `info.realizedPnl`.
    """

    def saldo(self) -> float:
        b = self.cliente.fetch_balance()
        return float((b.get("USDT") or {}).get("total") or 0.0)

    @staticmethod
    def _realizado_de_trade(t: dict) -> float:
        info = t.get("info") or {}
        valor = info.get("execPnl", info.get("realizedPnl"))
        return float(valor or 0)


EJECUTORES = {"binance": EjecutorBinance, "bybit": EjecutorBybit}


def ejecutor_para(exchange: str = "binance"):
    """Devuelve la clase de ejecutor según el exchange (binance por defecto)."""
    return EJECUTORES.get((exchange or "binance").strip().lower(), EjecutorBinance)
