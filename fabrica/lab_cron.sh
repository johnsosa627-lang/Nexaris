#!/bin/sh
# NEXARIS LAB — lanzador del cron semanal (corre en el HOST del VPS, no en la imagen Docker).
#
# Por qué existe:
#   Lab tiene su propio aviso interno (_avisar_fallo) para cuando se cae ESTANDO adentro del
#   contenedor. Pero si el lanzamiento falla ANTES de que Lab arranque —el contenedor está
#   caído, detenido, o Docker no responde— ese aviso interno nunca corre. Este lanzador cubre
#   ese hueco desde el host, sin depender de que Lab haya arrancado.
#
# Seguridad:
#   - NO contiene claves. Lee TELEGRAM_TOKEN / TELEGRAM_CHAT_ID de un archivo protegido del host
#     (por defecto /etc/nexaris_lab.env, chmod 600, FUERA del repositorio público) y solo al
#     momento de avisar.
#   - Solo lectura y lanzamiento: no toca ningún componente operativo de Nexaris.
#
# Códigos de salida:
#   0 = Lab corrió ok.
#   1 = fallo de LANZAMIENTO desde Docker (contenedor caído o Lab no pudo correr); YA se avisó desde el host.
#   3 = Lab arrancó pero se cayó adentro; YA avisó por su cuenta (el host NO vuelve a avisar).
set -u

ENV_FILE="${NEXARIS_LAB_ENV:-/etc/nexaris_lab.env}"
LOG="${NEXARIS_LAB_LOG:-/var/log/nexaris_lab.log}"
NOMBRE="${NEXARIS_LAB_CONTENEDOR:-orangutanjh_fabrica}"

log() { echo "$(date -u '+%Y-%m-%d %H:%M:%S UTC') $1" >> "$LOG" 2>/dev/null; }

avisar() {
    # Lee las credenciales del archivo protegido del host SOLO al momento de avisar.
    [ -f "$ENV_FILE" ] && . "$ENV_FILE"
    if [ -n "${TELEGRAM_TOKEN:-}" ] && [ -n "${TELEGRAM_CHAT_ID:-}" ]; then
        curl -s --max-time 20 "https://api.telegram.org/bot${TELEGRAM_TOKEN}/sendMessage" \
            --data-urlencode "chat_id=${TELEGRAM_CHAT_ID}" \
            --data-urlencode "text=$1" >/dev/null 2>&1
    else
        log "no se pudo avisar: falta $ENV_FILE o las variables TELEGRAM_*"
    fi
}

CID=$(docker ps -q -f "name=${NOMBRE}" 2>/dev/null | head -1)
if [ -z "$CID" ]; then
    log "ERROR: contenedor ${NOMBRE} no disponible (caído o Docker no responde). Lab NO se ejecutó."
    avisar "⚠️ NEXARIS LAB no pudo arrancar: el contenedor ${NOMBRE} no está corriendo o Docker no responde. Lab NO se ejecutó esta semana. Revisá el VPS."
    exit 1
fi

docker exec "$CID" nice -n 19 python -m fabrica.lab >> "$LOG" 2>&1
RC=$?

if [ "$RC" -eq 0 ]; then
    exit 0
elif [ "$RC" -eq 3 ]; then
    log "Lab se cayó adentro del contenedor y ya avisó por Telegram (código 3)."
    exit 3
else
    log "ERROR: el lanzamiento desde Docker devolvió código ${RC} (el contenedor estaba pero Lab no pudo correr)."
    avisar "⚠️ NEXARIS LAB falló al lanzarse desde Docker (código ${RC}): el contenedor estaba pero Lab no pudo ejecutarse. Revisá el log del laboratorio en el VPS."
    exit 1
fi
