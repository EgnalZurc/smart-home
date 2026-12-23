#!/usr/bin/env bash
# Tailscale watchdog for the Raspberry Pi (production host).
#
# Detects the two failure modes that take every public URL down:
#   1. The tailscale daemon is not connected (e.g. node logged out / key expired).
#   2. The node is connected but the Funnel proxies are missing (Funnel config
#      is wiped on logout, so a re-login does NOT restore it automatically).
#
# When the node is connected but the Funnel is missing, the script re-applies the
# three Funnel rules automatically. On every state transition it sends a Telegram
# message (same bot/chat ids the smart-home services already use) so the outage
# is noticed immediately instead of when someone opens the dashboard.
#
# Usage:
#   tailscale-watchdog.sh [--dry-run]
#
# Cron (every 5 minutes):
#   */5 * * * * /home/pi/scripts/tailscale-watchdog.sh >> /var/log/tailscale-watchdog.log 2>&1
#
# Requirements:
#   - tailscale CLI on PATH (status works as any user, funnel needs sudo)
#   - passwordless sudo for `tailscale funnel` (NOPASSWD in sudoers)
#   - TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_IDS in the smart-home .env file
#
# Exit codes: 0 healthy (or recovered), 1 degraded (still down).

set -u

DRY_RUN=0
[ "${1:-}" = "--dry-run" ] && DRY_RUN=1

ENV_FILE="${WATCHDOG_ENV_FILE:-/home/pi/smart-home-prod/.env}"
STATE_FILE="${WATCHDOG_STATE_FILE:-/tmp/tailscale-watchdog.state}"
LOG_PREFIX="[tailscale-watchdog]"

# Funnel rules expected on this host (must match infrastructure/nginx/README.md).
FUNNEL_RULES=(
  "--https=443 https+insecure://localhost:8443"
  "--https=8443 https+insecure://localhost:8444"
  "--https=10000 http://localhost:2283"
)

log() { printf '%s %s %s\n' "$(date '+%Y-%m-%d %H:%M:%S')" "$LOG_PREFIX" "$*"; }

telegram_send() {
  local text="$1"
  [ "$DRY_RUN" -eq 1 ] && { log "DRY-RUN telegram: $text"; return 0; }
  [ -r "$ENV_FILE" ] || { log "WARN env file not readable, skipping Telegram: $ENV_FILE"; return 0; }
  local token chat_ids
  token=$(grep -E '^TELEGRAM_BOT_TOKEN=' "$ENV_FILE" | head -1 | cut -d= -f2- | tr -d '"'"'"'\r')
  chat_ids=$(grep -E '^TELEGRAM_CHAT_IDS=' "$ENV_FILE" | head -1 | cut -d= -f2- | tr -d '"'"'"'\r')
  [ -n "$token" ] || { log "WARN TELEGRAM_BOT_TOKEN missing, skipping Telegram"; return 0; }
  local chat
  IFS=',' read -ra chats <<< "$chat_ids"
  for chat in "${chats[@]}"; do
    chat="$(echo "$chat" | xargs)"
    [ -n "$chat" ] || continue
    curl -fsS -m 15 -o /dev/null \
      --data-urlencode "chat_id=${chat}" \
      --data-urlencode "text=${text}" \
      "https://api.telegram.org/bot${token}/sendMessage" \
      || log "WARN Telegram send failed for chat ${chat}"
  done
}

funnel_ok() {
  local status
  status=$(tailscale funnel status 2>/dev/null) || return 1
  # All three public endpoints must be present and Funnel-enabled.
  grep -q ':10000 (Funnel on)' <<< "$status" || return 1
  grep -q ':8443 (Funnel on)' <<< "$status" || return 1
  grep -qE '^https://[^:]+ \(Funnel on\)' <<< "$status" || return 1
  return 0
}

restore_funnel() {
  local rule rc=0
  for rule in "${FUNNEL_RULES[@]}"; do
    # shellcheck disable=SC2086 # rule is intentionally word-split
    if [ "$DRY_RUN" -eq 1 ]; then
      log "DRY-RUN: sudo tailscale funnel --bg $rule"
    else
      if ! sudo -n tailscale funnel --bg $rule >/dev/null 2>&1; then
        log "ERROR: failed to apply funnel rule: $rule"
        rc=1
      fi
    fi
  done
  return $rc
}

current_state() {
  local json backend
  json=$(tailscale status --json 2>/dev/null) || { echo "down"; return; }
  backend=$(python3 -c 'import json,sys; print(json.load(sys.stdin).get("BackendState",""))' <<< "$json" 2>/dev/null)
  if [ "$backend" != "Running" ]; then
    echo "down"
    return
  fi
  if funnel_ok; then
    echo "ok"
  else
    echo "funnel-missing"
  fi
}

prev_state=""
[ -r "$STATE_FILE" ] && prev_state=$(cat "$STATE_FILE" 2>/dev/null | tr -d '\r\n')

state=$(current_state)
rc=0

case "$state" in
  ok)
    if [ "$prev_state" != "ok" ]; then
      log "healthy (previous state: ${prev_state:-unknown})"
      [ -n "$prev_state" ] && telegram_send "✅ raspberrypi: Tailscale y Funnel restaurados (estado previo: ${prev_state})."
    fi
    ;;
  funnel-missing)
    log "node connected but Funnel config missing -> restoring"
    if restore_funnel && funnel_ok; then
      state="ok"
      log "Funnel restored"
      telegram_send "⚠️→✅ raspberrypi: Funnel de Tailscale se había perdido y se ha restaurado automáticamente."
    else
      rc=1
      log "ERROR: could not restore Funnel config"
      [ "$prev_state" != "funnel-missing" ] && telegram_send "🚨 raspberrypi: nodo Tailscale conectado pero el Funnel falta y no se pudo restaurar. Revisa: ssh pi@raspberrypi.local 'tailscale funnel status'."
    fi
    ;;
  *)
    rc=1
    log "tailscale BackendState is not Running (logged out / key expired?)"
    if [ "$prev_state" != "down" ]; then
      telegram_send "🚨 raspberrypi: Tailscale desconectado (nodo deslogueado o key caducada). Acceso público caído. Re-login: ssh pi@raspberrypi.local 'sudo tailscale up --accept-dns=false --accept-routes --advertise-exit-node'"
    fi
    ;;
esac

[ "$DRY_RUN" -eq 1 ] || printf '%s\n' "$state" > "$STATE_FILE" 2>/dev/null
exit $rc
