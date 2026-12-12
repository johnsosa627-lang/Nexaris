"""Pruebas del lanzador del host (fabrica/lab_cron.sh).

Cubre: confirmación de Telegram (HTTP 200 + "ok":true), carga segura de credenciales
(root + 600/400), registro de fallos de envío, y flock (no corridas simultáneas).
Usa un 'docker' y un 'curl' falsos en el PATH; no toca nada real.
"""
import fcntl
import os
import subprocess
from pathlib import Path

RAIZ = Path(__file__).resolve().parents[1]      # .../fabrica
SCRIPT = RAIZ / "lab_cron.sh"


def _entorno(tmp_path, fake_cid="", exec_rc="0", con_credenciales=True,
             env_mode=0o600, env_owner_ok=True, http_code="200", tg_body='{"ok":true}'):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    curl_log = tmp_path / "curl.log"
    (bindir / "docker").write_text(
        '#!/bin/sh\n'
        'case "$1" in\n'
        '  ps) printf "%s" "$FAKE_CID" ;;\n'
        '  exec) exit "$FAKE_EXEC_RC" ;;\n'
        'esac\n'
    )
    # 'curl' falso: registra la llamada (y el texto) y emula la salida de -w '\\n%{http_code}'.
    (bindir / "curl").write_text(
        '#!/bin/sh\n'
        'echo "$*" >> "$CURL_LOG"\n'
        'printf "%s\\n%s" "$FAKE_TG_BODY" "$FAKE_HTTP_CODE"\n'
    )
    for f in ("docker", "curl"):
        os.chmod(bindir / f, 0o755)

    env_file = tmp_path / "nexaris_lab.env"
    if con_credenciales:
        env_file.write_text("TELEGRAM_TOKEN=prueba:token\nTELEGRAM_CHAT_ID=999\n")
        os.chmod(env_file, env_mode)

    uid = os.getuid()
    owner_uid = str(uid) if env_owner_ok else str(uid + 12345)
    env = dict(os.environ)
    env.update({
        "PATH": f"{bindir}:/usr/bin:/bin",
        "FAKE_CID": fake_cid,
        "FAKE_EXEC_RC": exec_rc,
        "FAKE_HTTP_CODE": http_code,
        "FAKE_TG_BODY": tg_body,
        "CURL_LOG": str(curl_log),
        "NEXARIS_LAB_ENV": str(env_file),
        "NEXARIS_LAB_LOG": str(tmp_path / "lab.log"),
        "NEXARIS_LAB_LOCK": str(tmp_path / "lab.lock"),
        "NEXARIS_LAB_OWNER_UID": owner_uid,
    })
    return env, curl_log


def _correr(env):
    return subprocess.run(["sh", str(SCRIPT)], env=env, capture_output=True, text=True)


def _log(env):
    p = Path(env["NEXARIS_LAB_LOG"])
    return p.read_text() if p.exists() else ""


# ---- Lanzamiento / códigos de salida -------------------------------------------------

def test_lanzamiento_ok_no_avisa(tmp_path):
    env, curl_log = _entorno(tmp_path, fake_cid="abc123", exec_rc="0")
    r = _correr(env)
    assert r.returncode == 0
    assert not curl_log.exists()


def test_lab_se_cayo_adentro_no_reavisa(tmp_path):
    env, curl_log = _entorno(tmp_path, fake_cid="abc123", exec_rc="3")
    r = _correr(env)
    assert r.returncode == 3
    assert not curl_log.exists()


def test_fallo_de_lanzamiento_desde_docker_avisa(tmp_path):
    env, curl_log = _entorno(tmp_path, fake_cid="abc123", exec_rc="1")
    r = _correr(env)
    assert r.returncode == 1
    assert curl_log.exists()
    assert "falló al lanzarse desde Docker" in curl_log.read_text()


def test_contenedor_caido_avisa(tmp_path):
    env, curl_log = _entorno(tmp_path, fake_cid="")
    r = _correr(env)
    assert r.returncode == 1
    assert curl_log.exists()
    assert "no pudo arrancar" in curl_log.read_text()


# ---- Punto 1: confirmación de Telegram -----------------------------------------------

def test_telegram_confirmado_200_ok_true(tmp_path):
    env, _ = _entorno(tmp_path, fake_cid="", http_code="200", tg_body='{"ok":true,"result":{}}')
    _correr(env)
    assert "enviado y confirmado por Telegram" in _log(env)


def test_telegram_rechaza_http_401(tmp_path):
    env, curl_log = _entorno(tmp_path, fake_cid="", http_code="401", tg_body='{"ok":false,"description":"Unauthorized"}')
    _correr(env)
    assert curl_log.exists()                       # se intentó
    assert "NO CONFIRMADO" in _log(env)
    assert "http=401" in _log(env)


def test_telegram_http200_pero_ok_false_no_confirma(tmp_path):
    env, _ = _entorno(tmp_path, fake_cid="", http_code="200", tg_body='{"ok":false,"description":"chat not found"}')
    _correr(env)
    assert "NO CONFIRMADO" in _log(env)


# ---- Punto 2: carga segura de credenciales -------------------------------------------

def test_credenciales_permisos_inseguros_no_carga(tmp_path):
    env, curl_log = _entorno(tmp_path, fake_cid="", env_mode=0o644)
    r = _correr(env)
    assert r.returncode == 1
    assert not curl_log.exists()                   # nunca se intentó avisar
    assert "INSEGURO" in _log(env)


def test_credenciales_dueno_incorrecto_no_carga(tmp_path):
    env, curl_log = _entorno(tmp_path, fake_cid="", env_owner_ok=False)
    r = _correr(env)
    assert r.returncode == 1
    assert not curl_log.exists()
    assert "INSEGURO" in _log(env)


def test_credenciales_600_se_carga_y_avisa(tmp_path):
    env, curl_log = _entorno(tmp_path, fake_cid="", env_mode=0o600)
    _correr(env)
    assert curl_log.exists()                       # permisos ok -> sí intenta avisar
    assert "enviado y confirmado" in _log(env)


def test_sin_credenciales_no_expone_ni_crashea(tmp_path):
    env, curl_log = _entorno(tmp_path, fake_cid="", con_credenciales=False)
    r = _correr(env)
    assert r.returncode == 1
    assert not curl_log.exists()
    assert "falta" in _log(env)


# ---- Punto 4: flock dentro del lanzador ----------------------------------------------

def test_flock_evita_ejecuciones_simultaneas(tmp_path):
    env, curl_log = _entorno(tmp_path, fake_cid="abc123", exec_rc="0")
    lock = Path(env["NEXARIS_LAB_LOCK"])
    with open(lock, "w") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)   # simula otra corrida viva
        r = _correr(env)
    assert r.returncode == 0                        # se omite limpio
    assert not curl_log.exists()                    # ni siquiera llega a Docker
    assert "se omite" in _log(env)
