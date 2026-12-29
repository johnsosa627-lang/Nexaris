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


def test_estudio_decidido_en_defaults():
    assert "fabrica.estudio_decidido" in lab.ESTUDIOS_POR_DEFECTO


def test_extraer_resumen_decidido_saca_marca():
    salida = "titulo\nRESUMEN: equipo actual neto +2%\nRESUMEN: [POSIBLE] relajar clima: Δneto +0.5%\nnada"
    res = lab.extraer_resumen(salida)
    assert res == ["equipo actual neto +2%", "[POSIBLE] relajar clima: Δneto +0.5%"]


def test_informe_telegram_incluye_resumen_decidido():
    resultados = [{"estudio": "fabrica.estudio_decidido", "ok": True,
                   "salida": ("x\nRESUMEN: EQUIPO ACTUAL (fuera de muestra): neto +2%\n"
                              "RESUMEN: filtro climático: bloquea 1 fuente(s) rentables\n"
                              "RESUMEN: Se mantienen 8 titulares · riesgo 0.30% · exposición máx 3%. "
                              "Recomendación: NO tocar (ya está bien)")}]
    txt = lab.informe_telegram("2026-12-23", resultados)
    assert "diagnóstico" in txt
    assert "estudio_decidido" in txt
    assert "filtro climático" in txt
    assert "exposición máx 3%" in txt


def test_todos_los_estudios_en_defaults():
    for modulo in ("fabrica.estudio_decidido", "fabrica.estudio_integrar_candidata",
                   "fabrica.estudio_deslizamiento", "fabrica.estudio_confirmaciones",
                   "fabrica.estudio_rentables", "fabrica.estudio_mejoras_rentabilidad"):
        assert modulo in lab.ESTUDIOS_POR_DEFECTO


def test_martin_fierro_no_corre_por_defecto():
    """El Martín Fierro es pesado y para la decisión de enero: NO va en la rotación semanal por defecto."""
    assert "fabrica.estudio_martin_fierro" not in lab.ESTUDIOS_POR_DEFECTO
    assert lab.estudios_a_correr({}) == lab.ESTUDIOS_POR_DEFECTO


def test_estudios_extra_agrega_al_final():
    env = {"FABRICA_LAB_ESTUDIOS_EXTRA": "fabrica.estudio_martin_fierro"}
    out = lab.estudios_a_correr(env)
    assert out[:-1] == lab.ESTUDIOS_POR_DEFECTO
    assert out[-1] == "fabrica.estudio_martin_fierro"


def test_estudios_lista_reemplaza():
    env = {"FABRICA_LAB_ESTUDIOS": "fabrica.estudio_decidido , fabrica.estudio_rentables"}
    assert lab.estudios_a_correr(env) == ["fabrica.estudio_decidido", "fabrica.estudio_rentables"]


def test_estudios_lista_y_extra_se_combinan_sin_repetir():
    env = {"FABRICA_LAB_ESTUDIOS": "fabrica.estudio_decidido",
           "FABRICA_LAB_ESTUDIOS_EXTRA": "fabrica.estudio_decidido,fabrica.estudio_martin_fierro"}
    # el repetido no se duplica; se conserva el orden de aparición
    assert lab.estudios_a_correr(env) == ["fabrica.estudio_decidido", "fabrica.estudio_martin_fierro"]


def test_estudios_ignora_vacios_y_espacios():
    env = {"FABRICA_LAB_ESTUDIOS_EXTRA": " , fabrica.estudio_martin_fierro , "}
    out = lab.estudios_a_correr(env)
    assert out[-1] == "fabrica.estudio_martin_fierro"
    assert "" not in out
