"""Pruebas del lanzador del host (fabrica/lab_cron.sh): avisa ante fallos de LANZAMIENTO.

Usa un 'docker' y un 'curl' falsos en el PATH para simular cada escenario sin tocar nada real.
"""
import os
import subprocess
from pathlib import Path

RAIZ = Path(__file__).resolve().parents[1]      # .../fabrica
SCRIPT = RAIZ / "lab_cron.sh"


def _entorno(tmp_path, fake_cid="", exec_rc="0", con_credenciales=True):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    curl_log = tmp_path / "curl.log"
    # 'docker' falso: 'ps' imprime FAKE_CID; 'exec' sale con FAKE_EXEC_RC.
    (bindir / "docker").write_text(
        '#!/bin/sh\n'
        'case "$1" in\n'
        '  ps) printf "%s" "$FAKE_CID" ;;\n'
        '  exec) exit "$FAKE_EXEC_RC" ;;\n'
        'esac\n'
    )
    # 'curl' falso: registra que fue llamado (señal de que se intentó avisar).
    (bindir / "curl").write_text('#!/bin/sh\necho "$@" >> "$CURL_LOG"\n')
    for f in ("docker", "curl"):
        os.chmod(bindir / f, 0o755)

    env_file = tmp_path / "nexaris_lab.env"
    if con_credenciales:
        env_file.write_text("TELEGRAM_TOKEN=prueba:token\nTELEGRAM_CHAT_ID=999\n")

    env = dict(os.environ)
    env.update({
        "PATH": f"{bindir}:/usr/bin:/bin",
        "FAKE_CID": fake_cid,
        "FAKE_EXEC_RC": exec_rc,
        "CURL_LOG": str(curl_log),
        "NEXARIS_LAB_ENV": str(env_file),
        "NEXARIS_LAB_LOG": str(tmp_path / "lab.log"),
    })
    return env, curl_log


def _correr(env):
    return subprocess.run(["sh", str(SCRIPT)], env=env, capture_output=True, text=True)


def test_contenedor_caido_avisa(tmp_path):
    env, curl_log = _entorno(tmp_path, fake_cid="")  # ps no devuelve id
    r = _correr(env)
    assert r.returncode == 1
    assert curl_log.exists(), "debía avisar por Telegram"
    assert "no pudo arrancar" in curl_log.read_text()


def test_lanzamiento_ok_no_avisa(tmp_path):
    env, curl_log = _entorno(tmp_path, fake_cid="abc123", exec_rc="0")
    r = _correr(env)
    assert r.returncode == 0
    assert not curl_log.exists(), "no debía avisar si todo salió bien"


def test_lab_se_cayo_adentro_no_reavisa(tmp_path):
    env, curl_log = _entorno(tmp_path, fake_cid="abc123", exec_rc="3")
    r = _correr(env)
    assert r.returncode == 3
    assert not curl_log.exists(), "Lab ya avisó por su cuenta; el host no debe duplicar"


def test_fallo_de_lanzamiento_desde_docker_avisa(tmp_path):
    env, curl_log = _entorno(tmp_path, fake_cid="abc123", exec_rc="1")
    r = _correr(env)
    assert r.returncode == 1
    assert curl_log.exists()
    assert "falló al lanzarse desde Docker" in curl_log.read_text()


def test_sin_credenciales_no_expone_ni_crashea(tmp_path):
    env, curl_log = _entorno(tmp_path, fake_cid="", con_credenciales=False)
    r = _correr(env)
    assert r.returncode == 1            # contenedor caído igual reporta fallo
    assert not curl_log.exists()        # sin credenciales no se intenta avisar (no hay nada que exponer)
