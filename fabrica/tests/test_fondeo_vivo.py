"""Modo examen de fondeo en la Liga en vivo: el capital de arranque es el del desafío y el /estado
lo muestra como DESAFÍO DE FONDEO (no como 'práctica / Demo de Binance')."""
from fabrica.config import cargar_config
from fabrica.liga import Liga

from tests.test_vivo import MercadoFalso, registro


def cfg_fondeo(activo=True, capital=5000, capital_inicial=100):
    cfg = cargar_config()
    cfg["riesgo"]["capital_inicial"] = capital_inicial
    cfg.setdefault("fondeo", {}).update({"activo": activo, "empresa": "HyroTrader", "fase": "1 paso",
                                         "capital": capital, "meta_pct": 10.0, "perdida_dia_pct": 4.0,
                                         "perdida_total_pct": 6.0, "trailing": True, "riesgo_pct": 0.3})
    return cfg


def _liga(tmp_path, cfg, modo="testnet"):
    return Liga(cfg, str(tmp_path), MercadoFalso(), None, lambda m: None,
                reloj=lambda: 1_700_000_000.0, modo=modo)


def test_capital_de_arranque_es_el_del_examen(tmp_path):
    liga = _liga(tmp_path, cfg_fondeo(activo=True, capital=5000, capital_inicial=100))
    c = liga.e["cuenta"]
    # arranca en 5000 (el del desafío), no en capital_inicial (100)
    assert c["equity"] == c["pico"] == c["inicio_dia"] == 5000


def test_sin_examen_usa_capital_inicial(tmp_path):
    liga = _liga(tmp_path, cfg_fondeo(activo=False, capital=5000, capital_inicial=100))
    assert liga.e["cuenta"]["equity"] == 100


def test_estado_muestra_desafio_de_fondeo(tmp_path):
    liga = _liga(tmp_path, cfg_fondeo(activo=True, capital=5000))
    txt = liga.texto_estado()
    assert "DESAFÍO DE FONDEO" in txt and "HyroTrader" in txt and "5000" in txt
    assert "Demo de Binance" not in txt


def test_estado_sin_examen_no_dice_desafio(tmp_path):
    liga = _liga(tmp_path, cfg_fondeo(activo=False, capital_inicial=100))
    txt = liga.texto_estado()
    assert "DESAFÍO DE FONDEO" not in txt


def test_apalancamiento_por_defecto_no_cambia(tmp_path):
    # sin examen usa el de riesgo; con examen y apalancamiento=3 (default) también da 3: NO cambia nada
    base = _liga(tmp_path / "a", cfg_fondeo(activo=False))
    assert base.apalancamiento() == base.R["apalancamiento_max"]
    cfg = cfg_fondeo(activo=True)
    cfg["fondeo"]["apalancamiento"] = 3
    assert _liga(tmp_path / "b", cfg).apalancamiento() == 3


def test_apalancamiento_del_desafio_se_puede_fijar(tmp_path):
    # control nuevo: si John decide subirlo en modo examen, se usa ese (sin tocar el de Binance)
    cfg = cfg_fondeo(activo=True)
    cfg["fondeo"]["apalancamiento"] = 5
    assert _liga(tmp_path, cfg).apalancamiento() == 5


# ---------------- Protección: una experimental 🧪 no asciende a titular durante el desafío de fondeo ----------------
def _trades_practica(rs):
    """Operaciones de práctica (suplente) con resultado `r` en cada una."""
    return [{"r": r, "retorno": r / 100, "pnl_usdt": r, "fecha": "2023-11-14T00:00:00+00:00", "rol": "suplente"}
            for r in rs]


def test_exploracion_no_asciende_en_fondeo(tmp_path):
    """Con el desafío PRENDIDO, una 🧪 que ya gana practicando (5 ops, promedio +0.2R) NO sube a titular."""
    liga = _liga(tmp_path, cfg_fondeo(activo=True))
    liga.sincronizar_banco([{**registro(1), "nivel": "exploracion"}])
    bot = liga.e["bots"]["bot1"]
    bot["trades"] = _trades_practica([-1.0, -1.0, -1.0, 2.0, 2.0])  # fuera del desafío, esto le daría el lugar
    liga.completar_titulares()
    assert bot["rol"] == "suplente"  # el desafío la deja en práctica: no pasó los filtros estrictos


def test_estricta_si_asciende_en_fondeo(tmp_path):
    """La protección no bloquea de más: una ESTRICTA (pasó todos los filtros) SÍ sube a titular en el desafío."""
    liga = _liga(tmp_path, cfg_fondeo(activo=True))
    liga.sincronizar_banco([registro(1)])  # sin nivel => estricta
    liga.completar_titulares()
    assert liga.e["bots"]["bot1"]["rol"] == "titular"


def test_exploracion_asciende_sin_fondeo(tmp_path):
    """Fuera del desafío (fondeo APAGADO) el comportamiento no cambia: la 🧪 que gana practicando sube como antes."""
    liga = _liga(tmp_path, cfg_fondeo(activo=False))
    liga.sincronizar_banco([{**registro(1), "nivel": "exploracion"}])
    bot = liga.e["bots"]["bot1"]
    bot["trades"] = _trades_practica([-1.0, -1.0, -1.0, 2.0, 2.0])
    liga.completar_titulares()
    assert bot["rol"] == "titular"  # el único cambio es la puerta del fondeo
