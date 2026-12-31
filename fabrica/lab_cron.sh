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
#     (por defecto /etc/nexaris_lab.env) y SOLO si ese archivo es de root y 600/400. Si no cumple,
#     no lo carga (porque `.` ejecuta el archivo como shell: cargar uno escribible sería peligroso).
#   - Solo lectura y lanzamiento: no toca ningún componente operativo de Nexaris.
#
# Códigos de salida:
#   0 = Lab corrió ok, o una corrida previa seguía viva y se omitió (flock).
#   1 = fallo de LANZAMIENTO desde Docker (contenedor caído o Lab no pudo correr); se intentó avisar.
#   3 = Lab arrancó pero se cayó adentro; YA avisó por su cuenta (el host NO vuelve a avisar).
set -u

ENV_FILE="${NEXARIS_LAB_ENV:-/etc/nexaris_lab.env}"
LOG="${NEXARIS_LAB_LOG:-/var/log/nexaris_lab.log}"
# /run es de root y NO escribible por otros usuarios: evita archivos de bloqueo manipulados
# en /tmp o /run/lock (world-writable). El cron corre como root, así que puede crearlo.
LOCK="${NEXARIS_LAB_LOCK:-/run/nexaris_lab.lock}"
NOMBRE="${NEXARIS_LAB_CONTENEDOR:-orangutanjh_fabrica}"
DUENO_ESPERADO="${NEXARIS_LAB_OWNER_UID:-0}"   # 0 = root. Configurable solo para pruebas.

log() { echo "$(date -u '+%Y-%m-%d %H:%M:%S UTC') $1" >> "$LOG" 2>/dev/null; }

# --- Bloqueo OBLIGATORIO y a prueba de fallos ---
# Si no se puede GARANTIZAR una sola corrida, NO se ejecuta Lab (mejor no correr que correr doble).
if ! command -v flock >/dev/null 2>&1; then
    log "ERROR: flock no está instalado; no se puede evitar una corrida doble. Se aborta sin ejecutar Lab."
    exit 1
fi
# Probar en un subshell si el archivo de bloqueo se puede abrir (en dash, un exec que falla mata el shell;
# el subshell lo contiene y nos deja detectar el error sin abortar en seco).
if ! ( exec 9>>"$LOCK" ) 2>/dev/null; then
    log "ERROR: no se pudo abrir el archivo de bloqueo $LOCK. Se aborta sin ejecutar Lab."
    exit 1
fi
exec 9>>"$LOCK"
if ! flock -n 9; then
    log "otra corrida sigue viva; se omite esta ejecución (flock)."
    exit 0
fi

env_seguro() {
    # 0 solo si $ENV_FILE existe y es seguro para `.` (ejecutarlo como shell): de root (o el UID esperado)
    # y permisos 600/400. Cargar un archivo escribible por otros sería peligroso.
    [ -f "$ENV_FILE" ] || return 1
    owner=$(stat -c '%u' "$ENV_FILE" 2>/dev/null)
    mode=$(stat -c '%a' "$ENV_FILE" 2>/dev/null)
    if [ "$owner" != "$DUENO_ESPERADO" ] || { [ "$mode" != "600" ] && [ "$mode" != "400" ]; }; then
        log "INSEGURO: $ENV_FILE debe ser de root y 600/400 (actual: owner=$owner mode=$mode). No se carga."
        return 1
    fi
    return 0
}

cargar_credenciales() {
    # Carga TELEGRAM_* SOLO si el archivo es seguro.
    if [ ! -f "$ENV_FILE" ]; then
        log "no se pudo avisar: falta $ENV_FILE."
        return 1
    fi
    env_seguro || return 1
    . "$ENV_FILE"
    if [ -z "${TELEGRAM_TOKEN:-}" ] || [ -z "${TELEGRAM_CHAT_ID:-}" ]; then
        log "no se pudo avisar: faltan TELEGRAM_TOKEN/TELEGRAM_CHAT_ID en $ENV_FILE."
        return 1
    fi
    return 0
}

# Qué estudios correr se controla desde el mismo archivo seguro del host: FABRICA_LAB_ESTUDIOS (reemplaza la
# lista) o FABRICA_LAB_ESTUDIOS_EXTRA (agrega). Se leen en un subshell (no vuelcan todo el env a este script)
# y se pasan al contenedor con -e. Si el archivo no es seguro o no define nada, el Lab corre su lista por defecto.
leer_var_env() {  # $1 = nombre de variable; imprime su valor desde $ENV_FILE, o vacío
    env_seguro 2>/dev/null || return 0
    ( . "$ENV_FILE" >/dev/null 2>&1; eval "printf '%s' \"\${$1:-}\"" )
}

avisar() {
    cargar_credenciales || return 1
    # Confirma que Telegram ACEPTÓ el mensaje (HTTP 200 + "ok":true), no solo que curl terminó.
    resp=$(curl -s --max-time 20 -w '\n%{http_code}' \
        "https://api.telegram.org/bot${TELEGRAM_TOKEN}/sendMessage" \
        --data-urlencode "chat_id=${TELEGRAM_CHAT_ID}" \
        --data-urlencode "text=$1" 2>/dev/null)
    code=$(printf '%s' "$resp" | tail -n1)
    body=$(printf '%s' "$resp" | sed '$d')
    if [ "$code" = "200" ] && printf '%s' "$body" | grep -q '"ok":true'; then
        log "aviso enviado y confirmado por Telegram."
        return 0
    fi
    log "AVISO NO CONFIRMADO por Telegram (http=${code:-sin_respuesta}): ${body:-vacío}"
    return 1
}

CID=$(docker ps -q -f "name=${NOMBRE}" 2>/dev/null | head -1)
if [ -z "$CID" ]; then
    log "ERROR: contenedor ${NOMBRE} no disponible (caído o Docker no responde). Lab NO se ejecutó."
    avisar "⚠️ NEXARIS LAB no pudo arrancar: el contenedor ${NOMBRE} no está corriendo o Docker no responde. Lab NO se ejecutó esta semana. Revisá el VPS."
    exit 1
fi

# Pasar la configuración de estudios al contenedor (si el archivo seguro la define). Los valores son listas
# de módulos separadas por coma, sin espacios: se pasan tal cual con -e.
ESTUDIOS_ARGS=""
LISTA=$(leer_var_env FABRICA_LAB_ESTUDIOS)
EXTRA=$(leer_var_env FABRICA_LAB_ESTUDIOS_EXTRA)
[ -n "$LISTA" ] && ESTUDIOS_ARGS="$ESTUDIOS_ARGS -e FABRICA_LAB_ESTUDIOS=$LISTA"
[ -n "$EXTRA" ] && ESTUDIOS_ARGS="$ESTUDIOS_ARGS -e FABRICA_LAB_ESTUDIOS_EXTRA=$EXTRA"
[ -n "$ESTUDIOS_ARGS" ] && log "estudios desde $ENV_FILE:${LISTA:+ lista=$LISTA}${EXTRA:+ extra=$EXTRA}"

# shellcheck disable=SC2086  # ESTUDIOS_ARGS debe separarse en palabras (-e VAR=valor); los valores no tienen espacios
docker exec $ESTUDIOS_ARGS "$CID" nice -n 19 python -m fabrica.lab >> "$LOG" 2>&1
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
