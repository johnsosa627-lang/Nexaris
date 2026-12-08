"""Informe semanal de Telegram (extensión del `texto_semana` existente) y alerta preventiva de drawdown.
Opción A: comisión ESTIMADA (0,05%/lado), sin registrar funding."""
from fabrica.servicio import ALERTA_DD_PCT, decidir_alerta_dd
from tests.test_vivo import cfg_prueba, liga_papel, registro


def _preparar(tmp_path):
    """Liga con 2 titulares y cuenta con pico > equity, para probar el informe."""
    liga, mensajes, t = liga_papel(tmp_path, cfg_prueba(max_titulares=2))
    liga.sincronizar_banco([registro(1, "AAA/USDT:USDT", fitness=9), registro(2, "BBB/USDT:USDT", fitness=8)])
    liga.completar_titulares()
    return liga, mensajes, t


def _trade(fecha, pnl, r, cantidad=1.0, entrada=100.0, salida=110.0, rol="titular"):
    return {"fecha": fecha, "rol": rol, "modo": "testnet", "lado": 1, "entrada": entrada,
            "salida": salida, "cantidad": cantidad, "r": r, "retorno": r * 0.003, "pnl_usdt": pnl, "motivo": "tp"}


def test_informe_tiene_los_cuatro_indicadores_y_aclaraciones(tmp_path):
    liga, _, _ = _preparar(tmp_path)
    b1, b2 = liga.e["bots"]["bot1"], liga.e["bots"]["bot2"]
    # Dentro de la ventana de 7 días (ahora = 2023-11-14) y uno viejo que NO debe contar.
    b1["trades"] = [_trade("2023-11-10T10:00:00", +5.0, +1.0), _trade("2023-11-12T10:00:00", -2.0, -1.0)]
    b2["trades"] = [_trade("2023-11-13T10:00:00", +1.0, +1.0)]
    b1["trades"].append(_trade("2023-11-01T10:00:00", +999.0, +9.0))  # fuera de la ventana: se ignora
    liga.e["cuenta"]["pico"] = 100.0
    liga.e["cuenta"]["equity"] = 96.0  # caída 4%

    texto = liga.texto_semana()
    # 1) neto de la semana = 5 - 2 + 1 = 4 (el +999 viejo queda afuera), con aclaración
    assert "+4.00 USDT" in texto
    assert "ya con comisiones descontadas; NO incluye funding" in texto
    # 2) resultado por titular en USDT
    assert "bot1 (titular, AAA 1h): 2 operaciones, 1 ganadas, +0.0R · +3.00 USDT" in texto   # 5 - 2
    assert "+1.00 USDT" in texto  # bot2
    # 3) drawdown
    assert "Drawdown (caída desde el máximo): 4.0%" in texto
    # 4) comisión estimada e identificada como estimación
    assert "Comisiones ESTIMADAS pagadas:" in texto and "estimación 0,05%/lado; el funding no se mide" in texto


def test_comision_estimada_coincide_con_la_formula(tmp_path):
    liga, _, _ = _preparar(tmp_path)
    liga.e["bots"]["bot1"]["trades"] = [_trade("2023-11-12T10:00:00", +1.0, +1.0, cantidad=2.0, entrada=100.0, salida=120.0)]
    liga.e["bots"]["bot2"]["trades"] = []
    # comisión = 0,05% * cantidad * (entrada + salida) = 0.0005 * 2 * 220 = 0.22
    assert "~0.22 USDT" in liga.texto_semana()


def test_comision_no_cuenta_operaciones_de_suplente(tmp_path):
    """Las comisiones estimadas deben contar SOLO las operaciones del período con rol titular, igual que el
    neto. Una operación hecha cuando el bot era suplente (práctica) NO debe sumar comisión."""
    liga, _, _ = _preparar(tmp_path)
    b1 = liga.e["bots"]["bot1"]
    b1["trades"] = [
        _trade("2023-11-12T10:00:00", +1.0, +1.0, cantidad=2.0, entrada=100.0, salida=120.0),            # titular → 0.22
        _trade("2023-11-12T11:00:00", +9.0, +3.0, cantidad=10.0, entrada=100.0, salida=120.0, rol="suplente"),  # práctica → NO cuenta (sería 1.10)
    ]
    liga.e["bots"]["bot2"]["trades"] = []
    texto = liga.texto_semana()
    assert "~0.22 USDT" in texto       # solo la del titular
    assert "~1.32 USDT" not in texto   # no suma la de suplente (0.22 + 1.10)


def test_operaciones_viejas_no_cuentan(tmp_path):
    liga, _, _ = _preparar(tmp_path)
    liga.e["bots"]["bot1"]["trades"] = [_trade("2023-10-01T10:00:00", +50.0, +5.0)]  # hace más de un mes
    liga.e["bots"]["bot2"]["trades"] = []
    texto = liga.texto_semana()
    assert "+0.00 USDT (ya con comisiones" in texto      # nada esta semana
    assert "~0.00 USDT" in texto                          # sin comisiones estimadas


def test_caida_desde_pico(tmp_path):
    liga, _, _ = _preparar(tmp_path)
    liga.e["cuenta"]["pico"] = 200.0
    liga.e["cuenta"]["equity"] = 190.0
    assert abs(liga.caida_desde_pico_pct() - 5.0) < 1e-9
    liga.e["cuenta"]["equity"] = 200.0  # en su máximo: sin caída
    assert liga.caida_desde_pico_pct() == 0.0


def test_alerta_preventiva_avisa_una_vez_por_episodio():
    assert decidir_alerta_dd(ALERTA_DD_PCT - 0.1, False) == (False, False)   # no cruza: no avisa
    assert decidir_alerta_dd(ALERTA_DD_PCT + 0.5, False) == (True, True)     # cruza: avisa y queda activa
    assert decidir_alerta_dd(ALERTA_DD_PCT + 1.0, True) == (False, True)     # sigue arriba: no repite
    assert decidir_alerta_dd(ALERTA_DD_PCT - 0.5, True) == (False, False)    # se recupera: apaga el candado
    assert decidir_alerta_dd(ALERTA_DD_PCT + 0.2, False) == (True, True)     # cae de nuevo: vuelve a avisar


def test_umbral_alerta_llega_antes_del_limite_mas_restrictivo():
    """El aviso (4%) tiene que llegar antes del auto-freno de Nexaris (4,8%) y del límite del desafío (6%)."""
    assert ALERTA_DD_PCT < 4.8 < 6.0
