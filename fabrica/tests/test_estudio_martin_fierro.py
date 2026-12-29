"""Pruebas del estudio Martín Fierro: la matemática del Sharpe deflado y la regla de decisión (puras, sin velas)."""
import math

import numpy as np

from fabrica import estrategia as E
from fabrica import estudio_martin_fierro as MF


# ------------------------- normal estándar -------------------------
def test_phi_valores_conocidos():
    assert abs(MF._phi(0.0) - 0.5) < 1e-9
    assert abs(MF._phi(1.959963985) - 0.975) < 1e-4


def test_phi_inv_valores_conocidos():
    assert abs(MF._phi_inv(0.975) - 1.959963985) < 1e-4
    assert abs(MF._phi_inv(0.5)) < 1e-6


def test_phi_inv_es_inversa_de_phi():
    for x in (-2.0, -0.5, 0.3, 1.5):
        assert abs(MF._phi_inv(MF._phi(x)) - x) < 1e-3


# ------------------------- Sharpe / momentos -------------------------
def test_sharpe_desvio_cero_es_cero():
    assert MF._sharpe([0.1, 0.1, 0.1]) == 0.0
    assert MF._sharpe([1.0]) == 0.0


def test_sharpe_conocido():
    r = [1.0, -1.0, 1.0, -1.0, 1.0, -1.0]
    # media 0 → Sharpe 0
    assert abs(MF._sharpe(r)) < 1e-9
    r2 = [0.02, 0.01, 0.03, 0.00, 0.02]
    esperado = np.mean(r2) / np.std(r2, ddof=1)
    assert abs(MF._sharpe(r2) - esperado) < 1e-9


def test_skew_kurt_normal_aprox():
    rng = np.random.default_rng(1)
    r = rng.normal(0, 1, 5000)
    g3, g4 = MF._skew_kurt(r)
    assert abs(g3) < 0.2
    assert abs(g4 - 3.0) < 0.3   # curtosis de Pearson ~3 para normal


# ------------------------- deflación -------------------------
def test_sr0_crece_con_pruebas_y_varianza():
    # más combinaciones probadas ⇒ mayor Sharpe esperable por azar
    assert MF.sr0_esperado(0.25, 1000) > MF.sr0_esperado(0.25, 10)
    # más dispersión entre pruebas ⇒ mayor piso de azar
    assert MF.sr0_esperado(1.0, 100) > MF.sr0_esperado(0.1, 100)
    # sin varianza o sin pruebas ⇒ 0
    assert MF.sr0_esperado(0.0, 1000) == 0.0
    assert MF.sr0_esperado(0.25, 1) == 0.0


def test_dsr_castiga_probar_muchas_combinaciones():
    # mismo Sharpe y muestra: con MUCHAS pruebas el Sharpe deflado cae (corrige el sobreajuste)
    alto = MF.dsr(0.30, 0.04, 20, T=200, g3=0.0, g4=3.0)
    bajo = MF.dsr(0.30, 0.04, 100000, T=200, g3=0.0, g4=3.0)
    assert alto > bajo
    assert 0.0 <= bajo <= alto <= 1.0


def test_psr_crece_con_el_sharpe():
    a = MF.psr(0.10, 0.0, 200, 0.0, 3.0)
    b = MF.psr(0.40, 0.0, 200, 0.0, 3.0)
    assert b > a
    assert 0.0 <= a <= b <= 1.0


# ------------------------- generación por familia -------------------------
def test_candidata_fija_el_disparador_en_cada_familia():
    rng = np.random.default_rng(0)
    for tipo in E.DISPARADORES:
        est = MF.candidata_de_familia(rng, tipo)
        assert est["reglas"][0]["tipo"] == tipo
        # los filtros extra (si hay) son filtros reales, no disparadores
        for regla in est["reglas"][1:]:
            assert regla["tipo"] in E.FILTROS


# ------------------------- clima -------------------------
def test_regimen_sin_clima_devuelve_vacio():
    trades = [(0, 100, 1.0), (200, 300, -0.5)]
    assert MF.regimen_de_trades(trades, None) == {}
    assert MF.regimen_de_trades([], "x") == {}


# ------------------------- veredicto -------------------------
def test_veredicto_continuar_si_equipo_sobrevive_deflacion():
    equipo = {"net_oos": 8.0, "dsr": 0.98, "psr0": 0.99}
    assert MF.decidir(equipo, [])["veredicto"] == "CONTINUAR"


def test_veredicto_continuar_si_una_familia_gana():
    equipo = {"net_oos": 1.0, "dsr": 0.40, "psr0": 0.60}
    familias = [{"reemplaza": True, "dsr": 0.97}]
    assert MF.decidir(equipo, familias)["veredicto"] == "CONTINUAR"


def test_veredicto_reestructurar_si_equipo_positivo_pero_fragil():
    equipo = {"net_oos": 5.0, "dsr": 0.50, "psr0": 0.93}
    out = MF.decidir(equipo, [{"reemplaza": False, "dsr": 0.10}])
    assert out["veredicto"] == "REESTRUCTURAR"


def test_veredicto_cerrar_si_nada_sobrevive():
    equipo = {"net_oos": -2.0, "dsr": 0.10, "psr0": 0.30}
    familias = [{"reemplaza": False, "dsr": 0.20}, {"reemplaza": False, "dsr": 0.55}]
    assert MF.decidir(equipo, familias)["veredicto"] == "CERRAR"


# ------------------------- armado del informe (sin velas, con datos representativos) -------------------------
def _resultado_demo(con_ganadora, veredicto="CONTINUAR"):
    fam_gana = {
        "tipo": "ruptura_donchian", "viable": True, "simbolo": "BTC/USDT", "tf": "4h", "moneda": "BTC",
        "ops": 120, "net": 14.0, "dd": 6.0, "pf": 1.4, "sharpe": 0.31, "net1": 7.0, "net2": 6.5,
        "dsr": 0.97, "psr0": 0.99, "corr": 0.2,
        "mejor_swap": {"saca_simbolo": "DOT/USDT", "d_pasa": 5.0, "d_rompe": -1.0, "d_net": 3.0},
        "sin_swap_valido": False, "reemplaza": con_ganadora,
    }
    fam_flaca = {
        "tipo": "rsi_cruce", "viable": True, "simbolo": "ETH/USDT", "tf": "1h", "moneda": "ETH",
        "ops": 60, "net": 2.0, "dd": 9.0, "pf": 1.05, "sharpe": 0.08, "net1": 1.0, "net2": 1.0,
        "dsr": 0.40, "psr0": 0.80, "corr": 0.6,
        "mejor_swap": {"saca_simbolo": "ETH/USDT", "d_pasa": -2.0, "d_rompe": 1.0, "d_net": -1.0},
        "sin_swap_valido": False, "reemplaza": False,
    }
    no_viable = {"tipo": "cruce_vwap", "viable": False}
    return {
        "controles": {"riesgo_pct": 0.30, "exp_max_pct": 3.0, "titulares": 8},
        "equipo": {"n": 8, "ops": 300, "net_oos": 9.0, "dd": 5.0, "pf": 1.3, "sharpe": 0.25,
                   "pasa": 40.0, "rompe": 10.0, "psr0": 0.98, "dsr": 0.96, "n_trials_asumido": 100000,
                   "regimen": {"alcista": {"n": 100, "r_total": 12.0}, "lateral": {"n": 80, "r_total": -3.0}}},
        "familias": [fam_gana, fam_flaca, no_viable],
        "veredicto": {"veredicto": veredicto, "motivos": ["motivo de prueba"]},
        "n_candidatos": 60,
    }


def test_texto_render_completo_con_ganadora(monkeypatch):
    monkeypatch.setattr(MF, "correr", lambda cfg: _resultado_demo(True, "CONTINUAR"))
    out = MF.texto(cfg=None)
    assert "EL MARTÍN FIERRO DE NEXARIS" in out
    assert "EQUIPO ACTUAL" in out
    assert "LAS 19 FAMILIAS" in out
    assert "ruptura_donchian" in out and "reemplazaría a DOT/USDT" in out
    assert "cruce_vwap" in out            # familia no viable, listada aparte
    assert "VEREDICTO SUGERIDO: CONTINUAR" in out
    # bloque RESUMEN presente y con las líneas clave para Telegram
    assert out.count(MF.MARCA_RESUMEN) >= 5
    assert "exposición máx 3%" in out


def test_texto_render_sin_ganadora_no_promete(monkeypatch):
    monkeypatch.setattr(MF, "correr", lambda cfg: _resultado_demo(False, "REESTRUCTURAR"))
    out = MF.texto(cfg=None)
    assert "no hay reemplazo justificado" in out.lower()
    assert "VEREDICTO SUGERIDO: REESTRUCTURAR" in out


def test_texto_sin_estado_no_inventa(monkeypatch):
    monkeypatch.setattr(MF, "correr", lambda cfg: {"error": "sin_estado"})
    out = MF.texto(cfg=None)
    assert "no invento" in out.lower() or "no hay datos" in out.lower()
