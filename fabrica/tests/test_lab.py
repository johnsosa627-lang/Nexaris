"""Pruebas de Nexaris Lab: controles de seguridad y utilidades (sin correr estudios pesados)."""
import json
import os
import sys
from pathlib import Path

import pytest

from fabrica import lab


def test_nunca_puede_operar():
    assert lab.PUEDE_OPERAR is False


def test_entorno_seguro_borra_claves(monkeypatch):
    monkeypatch.setenv("BINANCE_API_KEY", "x")
    monkeypatch.setenv("BINANCE_API_SECRET", "y")
    monkeypatch.setenv("FONDEO_ACTIVO", "true")
    monkeypatch.setenv("EXCHANGE", "bybit")
    env = lab._entorno_seguro()
    assert "BINANCE_API_KEY" not in env
    assert "BINANCE_API_SECRET" not in env
    assert env["FONDEO_ACTIVO"] == "false"
    assert "EXCHANGE" not in env


def test_carpeta_lab_usa_variable(tmp_path, monkeypatch):
    destino = tmp_path / "laboratorio"
    monkeypatch.setenv("FABRICA_LAB", str(destino))
    assert lab.carpeta_lab() == str(destino)
    assert destino.exists()


def test_modo_seguro_rechaza_pisar_vivo(tmp_path, monkeypatch):
    vivo = tmp_path / "vivo"
    vivo.mkdir()
    monkeypatch.setenv("FABRICA_VIVO", str(vivo))
    with pytest.raises(RuntimeError):
        lab._verificar_modo_seguro({"datos": {}}, str(vivo))


def test_modo_seguro_acepta_carpeta_propia(tmp_path, monkeypatch):
    vivo = tmp_path / "vivo"; vivo.mkdir()
    lab_dir = tmp_path / "lab"; lab_dir.mkdir()
    monkeypatch.setenv("FABRICA_VIVO", str(vivo))
    assert lab._verificar_modo_seguro({"datos": {}}, str(lab_dir)) == str(vivo)


def test_extraer_recomendaciones():
    salida = ("algo\n  [COMPROBADO+SUMA   ] rebote_x : neto +5%\n"
              "✅ Á3 · breakeven: +1.0% neto\notra linea\n[AZAR/SOBREAJUSTE] nada")
    recos = lab.extraer_recomendaciones(salida)
    assert len(recos) == 2
    assert any("rebote_x" in r for r in recos)
    assert not any("AZAR" in r for r in recos)


def test_estudio_deslizamiento_en_defaults():
    assert "fabrica.estudio_deslizamiento" in lab.ESTUDIOS_POR_DEFECTO


def test_extraer_resumen():
    salida = ("bla bla\nRESUMEN: deslizamiento 0,020%→0,045% · re-examinadas 100\n"
              "  RESUMEN: aprueban 100 → 83; dejan de pasar 17 (17%)\notra linea sin marca")
    res = lab.extraer_resumen(salida)
    assert len(res) == 2
    assert res[0].startswith("deslizamiento")
    assert "dejan de pasar 17" in res[1]
    assert all(not r.startswith("RESUMEN:") for r in res)  # se saca el prefijo


def test_informe_telegram_incluye_diagnostico():
    resultados = [{"estudio": "fabrica.estudio_deslizamiento", "ok": True,
                   "salida": "RESUMEN: aprueban 100 → 83; dejan de pasar 17 (17%)\n"
                             "RESUMEN: subir el supuesto EXIGE MÁS (no es riesgo)."}]
    txt = lab.informe_telegram("2026-12-21", resultados)
    assert "📊 deslizamiento (diagnóstico" in txt
    assert "dejan de pasar 17" in txt
    assert "Ninguna mejora robusta" in txt  # sigue sin recomendaciones de cambio


def test_registrar_guarda_resumen(tmp_path):
    resultados = [{"estudio": "fabrica.estudio_deslizamiento", "ok": True,
                   "salida": "RESUMEN: aprueban 100 → 83; dejan de pasar 17 (17%)"}]
    lab.registrar(str(tmp_path), "2026-12-21", resultados)
    log = os.path.join(str(tmp_path), "experimentos.jsonl")
    fila = json.loads(open(log, encoding="utf-8").read().strip())
    assert fila["resumen"] and "dejan de pasar 17" in fila["resumen"][0]


def test_registrar_escribe_log_y_informe(tmp_path):
    resultados = [{"estudio": "estudio_rentables.py", "ok": True,
                   "salida": "━━━ EQUIPO ACTUAL ━━━\n  neto +82.5% · PF 1.32\n[COMPROBADO+SUMA] x : +5%"}]
    informe = lab.registrar(str(tmp_path), "2026-12-12", resultados)
    assert os.path.exists(informe)
    log = os.path.join(str(tmp_path), "experimentos.jsonl")
    assert os.path.exists(log)
    fila = json.loads(open(log, encoding="utf-8").read().strip())
    assert fila["estudio"] == "estudio_rentables.py"
    assert fila["recomendaciones"]
    assert "82.5" in fila["baseline"]


def test_informe_telegram_sin_recomendaciones():
    resultados = [{"estudio": "e.py", "ok": True, "salida": "━━━ EQUIPO ACTUAL ━━━\n  neto +80%\nnada util"}]
    txt = lab.informe_telegram("2026-12-12", resultados)
    assert "Ninguna mejora robusta" in txt
    assert "no operó ni tocó producción" in txt.lower() or "no operó" in txt


def test_avisar_fallo_manda_telegram(monkeypatch):
    enviados = []

    class FakeTG:
        def __init__(self, token, chat):
            self.activo = bool(token and chat)

        def enviar(self, texto):
            enviados.append(texto)

    monkeypatch.setattr(lab, "Telegram", FakeTG)
    monkeypatch.setenv("TELEGRAM_TOKEN", "123:abc")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "999")
    lab._avisar_fallo(RuntimeError("explotó"))
    assert enviados and "falló" in enviados[0].lower()
    assert "explotó" in enviados[0]


def test_avisar_fallo_nunca_levanta(monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("sin red")

    monkeypatch.setattr(lab, "Telegram", boom)
    monkeypatch.setenv("TELEGRAM_TOKEN", "123:abc")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "999")
    lab._avisar_fallo(RuntimeError("x"))  # no debe levantar


def test_main_se_ejecuta_una_sola_vez():
    """El bloque __main__ debe invocar main() EXACTAMENTE una vez (guarda contra doble ejecución)."""
    fuente = Path(lab.__file__).read_text(encoding="utf-8")
    marca = 'if __name__ == "__main__":'
    assert marca in fuente
    bloque = fuente[fuente.index(marca):]       # el guard __main__ y su cuerpo, hasta el final del archivo
    llamadas = []
    ns = {
        "__name__": "__main__",
        "main": lambda: llamadas.append(1),
        "_avisar_fallo": lambda e: None,
        "sys": sys,
    }
    exec(compile(bloque, lab.__file__, "exec"), ns)
    assert llamadas == [1]       # ni cero ni dos: exactamente una ejecución
