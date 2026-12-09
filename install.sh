#!/bin/bash
# Installs PiPA: nanobot in its own Python environment, its settings and persona, the bridge
# for Home Assistant's voice, the model-call log, and four user services. Run it as your user, from a clone of
# this repository, on the machine next to Home Assistant (a Raspberry Pi running couchPie, for
# example). Safe to run again.
#
#   cp pipa.conf.example pipa.conf      # then fill it in
#   ./install.sh
#
# Settings come from pipa.conf here, or from the file in PIPA_CONF; the persona from SOUL.md
# here, or from the file in PIPA_SOUL; a first USER.md (who you are) from the file in
# PIPA_USER, if any. That's how a private repository can keep its own settings and persona
# on top of this one.
#
# Tokens go in ~/.config/pipa/secrets.env, created on the first run: HA_TOKEN for Home
# Assistant, TELEGRAM_TOKEN and TELEGRAM_ALLOW_FROM for Telegram. Run this again after
# adding them.
#
# One PiPA per person: PIPA_PROFILE=<name> installs another person's own PiPA next to the main
# one, sharing the Python environment, the plugins and the voice services, with everything
# else apart: config and data in ~/.nanobot-<name>/, secrets in
# ~/.config/pipa/secrets-<name>.env, links and model-call log in ~/.local/state/pipa-<name>/,
# and the services pipa-gateway@<name> and pipa-llm-log@<name>. PIPA_PROFILE_CONF is a file
# read after the settings, which must set that person's ports: PIPA_GATEWAY_PORT,
# PIPA_LLM_LOG_PORT, PIPA_LLM_LOG_PAGE_PORT (and PIPA_LOG_TAILNET_PORT to publish their
# log page). Home Assistant's voice keeps talking to the main PiPA.

set -euo pipefail

HERE=$(cd "$(dirname "$0")" && pwd)
CONF="${PIPA_CONF:-$HERE/pipa.conf}"
SOUL="${PIPA_SOUL:-$HERE/SOUL.md}"
NANOBOT_VERSION=0.4.1
VENV="$HOME/.local/share/pipa/venv"
SECRETS="$HOME/.config/pipa/secrets.env"
CONFIG="$HOME/.nanobot/config.json"
WORKSPACE="$HOME/.nanobot/workspace"
UNITS="$HOME/.config/systemd/user"
PROFILE="${PIPA_PROFILE:-}"
if [ -n "$PROFILE" ]; then
    if [[ ! "$PROFILE" =~ ^[a-z0-9-]+$ ]]; then
        echo "PIPA_PROFILE takes lowercase letters, digits and hyphens only." >&2
        exit 1
    fi
    SECRETS="$HOME/.config/pipa/secrets-$PROFILE.env"
    CONFIG="$HOME/.nanobot-$PROFILE/config.json"
    WORKSPACE="$HOME/.nanobot-$PROFILE/workspace"
    STATE_DIR="$HOME/.local/state/pipa-$PROFILE"
fi

if [ "$(id -u)" -eq 0 ]; then
    echo "Run this as the desktop user, not root." >&2
    exit 1
fi
if [ ! -f "$CONF" ]; then
    echo "No settings at $CONF: copy pipa.conf.example to pipa.conf and fill it in." >&2
    exit 1
fi
# shellcheck source=pipa.conf.example
source "$CONF"
if [ -n "$PROFILE" ]; then
    # shellcheck source=/dev/null
    source "${PIPA_PROFILE_CONF:?PIPA_PROFILE needs PIPA_PROFILE_CONF, with the ports of that person}"
    for var in PIPA_GATEWAY_PORT PIPA_LLM_LOG_PORT PIPA_LLM_LOG_PAGE_PORT; do
        [ -n "${!var:-}" ] || { echo "Set $var in $PIPA_PROFILE_CONF" >&2; exit 1; }
    done
    export PIPA_PROFILE="$PROFILE" PIPA_WORKSPACE="$WORKSPACE" PIPA_GATEWAY_PORT
fi
LLM_URL="${LLM_URL:?set LLM_URL in $CONF}"
MODEL="${PIPA_MODEL:?set PIPA_MODEL in $CONF}"
HA_URL="${HA_URL:-http://127.0.0.1:8123}"
# PIPA_VISION=1 when PIPA_MODEL can see images (a llama-server preset with its mmproj); with 0,
# pipa-llm-log turns pictures into a note pointing to imagem_texto (OCR)
PIPA_VISION="${PIPA_VISION:-0}"
# PIPA_LLM_HIDE_TOOLS: tools (comma-separated names or patterns) pipa-llm-log keeps from the model,
# e.g. mcp_homeassistant_assist_satellite_HassBroadcast
export PIPA_CONTEXT="${PIPA_CONTEXT:-16384}"
# Voice notes: a Wyoming speech-to-text server (Whisper on a PC, for example); empty = off
STT_URL="${STT_URL:-}"
export PIPA_STT="${STT_URL:+1}"
# PiPA's spoken answers outside Home Assistant (the couchPie phone remote): a Wyoming
# text-to-speech server and its voice; empty = off
TTS_URL="${TTS_URL:-}"
TTS_VOICE="${TTS_VOICE:-}"
# nanobot reaches the LLM through pipa-llm-log, which records each call for its page;
# PIPA_LLM_LOG=0 in the settings connects it straight to the server instead
PIPA_LLM_LOG_PORT="${PIPA_LLM_LOG_PORT:-8902}"
PIPA_LLM_LOG_PAGE_PORT="${PIPA_LLM_LOG_PAGE_PORT:-8903}"
if [ "${PIPA_LLM_LOG:-1}" != 0 ]; then NANOBOT_LLM=http://127.0.0.1:$PIPA_LLM_LOG_PORT/v1; else NANOBOT_LLM=$LLM_URL; fi
[ -f "$SOUL" ] || { echo "No persona at $SOUL" >&2; exit 1; }
NOTES=()

echo "== nanobot $NANOBOT_VERSION"
if [ "$("$VENV/bin/nanobot" --version 2>/dev/null | grep -o '[0-9.]*$')" != "$NANOBOT_VERSION" ]; then
    python3 -m venv "$VENV"
    "$VENV/bin/pip" install -q --upgrade pip
    "$VENV/bin/pip" install -q "nanobot-ai==$NANOBOT_VERSION"
fi
"$VENV/bin/nanobot" --version
# PiPA's nanobot plugins: the time on every turn (nanobot doesn't give it), Google
# Calendar (its tools load only once its authorization is in the secrets), the link
# catalog, the TV remote (its tools load only where couchPie's kiosk is installed),
# OCR for images people send (loads only where tesseract is installed), and the health
# log: weigh-ins to a spreadsheet and openGym, meals to openNutrition (each part loads only
# once configured, see README.md), and the web search and fetch, with a search that tries other
# engines before giving up (configure.py turns nanobot's own off)
for plugin in pipa_clock pipa_calendar pipa_links pipa_tv pipa_ocr pipa_saude pipa_web; do
    "$VENV/bin/pip" install -q --no-deps --force-reinstall "$HERE/$plugin"
done
# pipa-stt talks Wyoming to the speech-to-text server
"$VENV/bin/pip" install -q wyoming

echo "== Secrets ($SECRETS)"
if [ ! -f "$SECRETS" ]; then
    mkdir -p "$(dirname "$SECRETS")"
    install -m 600 /dev/null "$SECRETS"
    cat > "$SECRETS" << EOF
# PiPA's secrets, read by its services. Only you can read this file.
# The key between Home Assistant's bridge and nanobot's API (both on this Pi)
PIPA_API_KEY=$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')
# Home Assistant: your profile > Security > Long-lived access tokens
HA_TOKEN=
# Telegram: the bot's token from @BotFather, and your numeric user ID (from @userinfobot)
TELEGRAM_TOKEN=
TELEGRAM_ALLOW_FROM=
# Google Calendar: the three lines pipa-google-auth writes (see README.md)
GOOGLE_CLIENT_ID=
GOOGLE_CLIENT_SECRET=
GOOGLE_REFRESH_TOKEN=
# Who may open the model-call page on the tailnet: Tailscale logins, comma separated
# (empty: anyone on the tailnet)
PIPA_LLM_LOG_VIEWERS=
EOF
fi
set -a
# shellcheck source=/dev/null
source "$SECRETS"
set +a
[ -n "${HA_TOKEN:-}" ] || NOTES+=("No HA_TOKEN in $SECRETS yet: PiPA can't see or control the house.")
[ -n "${TELEGRAM_TOKEN:-}" ] || NOTES+=("No TELEGRAM_TOKEN in $SECRETS yet: no Telegram.")
[ -n "${GOOGLE_REFRESH_TOKEN:-}" ] || NOTES+=("No Google Calendar yet (optional): see README.md, Google Calendar.")
command -v tesseract > /dev/null || NOTES+=("No tesseract (optional): PiPA can't read text in images. sudo apt install tesseract-ocr tesseract-ocr-por")

echo "== Settings ($CONFIG)"
[ -f "$CONFIG" ] || "$VENV/bin/nanobot" onboard --config "$CONFIG" --workspace "$WORKSPACE" < /dev/null > /dev/null
"$VENV/bin/python" -I "$HERE/configure.py" "$CONFIG" "$NANOBOT_LLM" "$MODEL" "$HA_URL"
# The persona: replaces nanobot's default, and earlier versions of ours while their first
# line is still there; once you delete that line, your edits are left alone
if [ ! -f "$WORKSPACE/SOUL.md" ] || grep -q -e "I am nanobot" -e "install.sh keeps this file" "$WORKSPACE/SOUL.md"; then
    install -m 644 "$SOUL" "$WORKSPACE/SOUL.md"
fi
# Who the person is: PIPA_USER is a starting USER.md, copied only over nanobot's blank
# template, since PiPA keeps adding to this file as it learns
if [ -n "${PIPA_USER:-}" ] && { [ ! -f "$WORKSPACE/USER.md" ] || grep -q "(your name)" "$WORKSPACE/USER.md"; }; then
    install -m 644 "$PIPA_USER" "$WORKSPACE/USER.md"
fi

echo "== Services"
install -D -m 755 "$HERE/pipa-bridge" "$HOME/.local/bin/pipa-bridge"
install -D -m 755 "$HERE/pipa-llm-log" "$HOME/.local/bin/pipa-llm-log"
install -D -m 755 "$HERE/pipa-google-auth" "$HOME/.local/bin/pipa-google-auth"
install -D -m 755 "$HERE/pipa-opennutrition-login" "$HOME/.local/bin/pipa-opennutrition-login"
install -D -m 755 "$HERE/pipa-stt" "$HOME/.local/bin/pipa-stt"
if [ -n "$PROFILE" ]; then
    # Only this person's gateway and log; the voice services and the bridge are the main PiPA's
    printf "PIPA_LLM_UPSTREAM=%s\nPIPA_LLM_LOG_PORT=%s\nPIPA_LLM_LOG_PAGE_PORT=%s\nPIPA_STATE_DIR=%s\nPIPA_LLM_LOG_VIEWERS=%s\nPIPA_LLM_IMAGES=%s\n" \
        "$LLM_URL" "$PIPA_LLM_LOG_PORT" "$PIPA_LLM_LOG_PAGE_PORT" "$STATE_DIR" "${PIPA_LLM_LOG_VIEWERS:-}" "$PIPA_VISION" \
        > "$HOME/.config/pipa/llm-log-$PROFILE.env"
    printf "PIPA_LLM_HIDE_TOOLS=%s\n" "${PIPA_LLM_HIDE_TOOLS:-}" >> "$HOME/.config/pipa/llm-log-$PROFILE.env"
    mkdir -p "$UNITS"
    for unit in pipa-llm-log@ pipa-gateway@; do
        install -m 644 "$HERE/systemd/$unit.service" "$UNITS/$unit.service"
    done
    UNIT_LIST="pipa-llm-log@$PROFILE pipa-gateway@$PROFILE"
else
    printf "PIPA_LLM_UPSTREAM=%s\nPIPA_LLM_LOG_VIEWERS=%s\nPIPA_LLM_IMAGES=%s\nPIPA_LLM_HIDE_TOOLS=%s\n" \
        "$LLM_URL" "${PIPA_LLM_LOG_VIEWERS:-}" "$PIPA_VISION" "${PIPA_LLM_HIDE_TOOLS:-}" > "$HOME/.config/pipa/llm-log.env"
    printf "PIPA_STT_WYOMING=%s\nPIPA_TTS_WYOMING=%s\nPIPA_TTS_VOICE=%s\n" "$STT_URL" "$TTS_URL" "$TTS_VOICE" \
        > "$HOME/.config/pipa/stt.env"
    UNIT_LIST="pipa-llm-log pipa-api pipa-gateway pipa-bridge"
    if [ -n "$STT_URL" ]; then
        UNIT_LIST="pipa-stt $UNIT_LIST"
    else
        systemctl --user disable --now pipa-stt > /dev/null 2>&1 || true
        NOTES+=("No STT_URL in $CONF: voice notes aren't transcribed.")
    fi
    mkdir -p "$UNITS"
    # The per-person templates too, so a later PIPA_PROFILE install finds them current
    for unit in pipa-llm-log pipa-api pipa-gateway pipa-bridge pipa-stt pipa-llm-log@ pipa-gateway@; do
        install -m 644 "$HERE/systemd/$unit.service" "$UNITS/$unit.service"
    done
fi
# User services; lingering starts them at boot, whether or not the desktop logs in
sudo loginctl enable-linger "$USER"
systemctl --user daemon-reload
for unit in $UNIT_LIST; do
    systemctl --user enable "$unit" > /dev/null 2>&1
    systemctl --user restart "$unit"
done
sleep 5
systemctl --user --no-pager --plain list-units 'pipa-*' | head -9
# The page of model calls, for your tailnet only (not Funnel), with the Pi's HTTPS certificate
LOG_TAILNET_PORT=8444
[ -n "$PROFILE" ] && LOG_TAILNET_PORT="${PIPA_LOG_TAILNET_PORT:-}"
if [ -z "$LOG_TAILNET_PORT" ]; then
    NOTES+=("Model calls: http://127.0.0.1:$PIPA_LLM_LOG_PAGE_PORT/ on this Pi (set PIPA_LOG_TAILNET_PORT to publish it).")
elif command -v tailscale > /dev/null && sudo tailscale serve --bg --https="$LOG_TAILNET_PORT" "http://127.0.0.1:$PIPA_LLM_LOG_PAGE_PORT" > /dev/null; then
    host=$(tailscale status --json | python3 -I -c 'import json, sys; print(json.load(sys.stdin)["Self"]["DNSName"].rstrip("."))')
    NOTES+=("Model calls, for checking what PiPA did: https://$host:$LOG_TAILNET_PORT/")
else
    NOTES+=("Model calls: http://127.0.0.1:$PIPA_LLM_LOG_PAGE_PORT/ on this Pi (not on the tailnet: set up Tailscale with HTTPS).")
fi

echo "== Done"
[ -n "$PROFILE" ] || NOTES+=("In Home Assistant, add the llama.cpp integration at http://127.0.0.1:8901/v1 and make it the voice assistant's conversation agent (see README.md).")
printf '* %s\n' "${NOTES[@]}"
