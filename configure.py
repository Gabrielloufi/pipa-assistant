#!/usr/bin/python3 -I
"""Merges PiPA's settings into nanobot's config.json (~/.nanobot/config.json), keeping
everything else nanobot or its WebUI wrote there. Run by install.sh, with the secrets file's
variables in the environment.

Secrets stay out of config.json: it holds ${VAR} references, and systemd loads the values
from ~/.config/pipa/secrets.env. nanobot refuses to start when a referenced variable is
unset, so Home Assistant and Telegram are only added once their tokens are in that file.

  configure.py CONFIG_JSON LLM_URL MODEL [HA_URL]

PIPA_STT set (by install.sh, when pipa.conf has STT_URL) turns on voice-note transcription
through pipa-stt on 127.0.0.1:8904.

PIPA_PROFILE set (another person's PiPA): that person's workspace (PIPA_WORKSPACE) and gateway
port (PIPA_GATEWAY_PORT), and no WebUI websocket, so it doesn't collide with the main PiPA.
"""

import json
import os
import socket
import sys
from pathlib import Path
from urllib.parse import urlparse

config_path, llm_url, model = Path(sys.argv[1]), sys.argv[2], sys.argv[3]
ha_url = (sys.argv[4] if len(sys.argv) > 4 else "http://127.0.0.1:8123").rstrip("/")
# The model's context on the server (`c` in its models.ini preset). nanobot compacts the
# history before reaching it; a bigger number here than on the server gives errors instead.
context = int(os.environ.get("PIPA_CONTEXT", "16384"))
# nanobot blocks private addresses for MCP unless whitelisted: Home Assistant's own
ha_ip = socket.gethostbyname(urlparse(ha_url).hostname)

SETTINGS = {
    "agents": {"defaults": {
        "modelPreset": "casa",
        "botName": "PiPA",
        "botIcon": "🥧",
        # Most replies are spoken: short ones, and few tool rounds before answering
        "maxTokens": 1024,
        "maxToolIterations": 12,
    }},
    # An OpenAI-compatible server (llama.cpp's llama-server, for example), no key
    "providers": {"custom": {"apiBase": llm_url, "apiKey": "local"}},
    "modelPresets": {"casa": {
        "provider": "custom",
        "model": model,
        "contextWindowTokens": context,
        "maxTokens": 1024,
        "temperature": 0.3,
        # No thinking out loud before answering: it only adds seconds to every reply
        "extraBody": {"chat_template_kwargs": {"enable_thinking": False}},
    }},
    # The API that pipa-bridge (Home Assistant's voice) talks to: this Pi only
    "api": {"host": "127.0.0.1", "port": 8900, "timeout": 300.0, "apiKey": "${PIPA_API_KEY}"},
    "tools": {
        # Reachable from Telegram: no shell, and files only inside its workspace
        "exec": {"enable": False},
        "restrictToWorkspace": True,
        # nanobot's own web tools off: the pipa_web plugin registers them again, with a search that
        # tries other engines before giving up (nanobot skips a plugin named like a built-in tool)
        "web": {"enable": False},
        # nanobot blocks private addresses for MCP; Home Assistant's is allowed
        "ssrfWhitelist": [f"{ha_ip}/32"],
    },
}

# Home Assistant's MCP Server, Assist API only: its main URL (/api/mcp) can also serve admin
# tool sets (run any action, reload integrations, read logs), while /api/mcp/assist serves just
# the exposed entities and is the one set a non-admin user's token may use.
HOME_ASSISTANT = {"tools": {"mcpServers": {"homeassistant": {
    "type": "streamableHttp",
    "url": f"{ha_url}/api/mcp/assist",
    "headers": {"Authorization": "Bearer ${HA_TOKEN}"},
    "toolTimeout": 60,
}}}}


# openGym's MCP (its optional mcp container, docs/MCP_REMOTE.md there), with the same ogt_ token
# pipa_saude uses; the token needs Workouts and Plans & routines at Change directly. Only the tools
# for reading routines, the week and past sessions, finding an exercise, changing a routine and
# logging a session: all 16 are ~9.3k tokens of definitions, these 8 are ~5.6k
OPENGYM_TOOLS = ["list_routines", "get_routine", "get_week_plan", "list_workouts", "get_workout",
                 "search_exercises", "update_routine", "log_workout"]


def opengym(url):
    return {"tools": {"mcpServers": {"opengym": {
        "type": "streamableHttp",
        "url": url.rstrip("/") + "/mcp",
        "headers": {"Authorization": "Bearer ${PIPA_OPENGYM_TOKEN}"},
        "toolTimeout": 60,
        "enabledTools": OPENGYM_TOOLS,
    }}}}


def telegram(allow_from):
    return {"channels": {"telegram": {
        "enabled": True,
        "token": "${TELEGRAM_TOKEN}",
        # Only these Telegram user IDs; empty means new users must be approved by pairing
        "allowFrom": [u.strip() for u in allow_from.split(",") if u.strip()],
    }}}


def merge(base, extra):
    for key, value in extra.items():
        if isinstance(value, dict) and isinstance(base.get(key), dict):
            merge(base[key], value)
        else:
            base[key] = value
    return base


# Voice notes from chat apps: through pipa-stt, which asks your own Whisper; otherwise off,
# because nanobot's default transcription (Groq) is a cloud service
LOCAL_STT = {
    "transcription": {"enabled": True, "provider": "openai", "language": "pt"},
    # nanobot's OpenAI-style transcription client, pointed at pipa-stt (it wants a key; any will do)
    "providers": {"openai": {"apiBase": "http://127.0.0.1:8904/v1", "apiKey": "local"}},
}

config = json.loads(config_path.read_text())
merge(config, SETTINGS)
if os.environ.get("PIPA_STT"):
    merge(config, LOCAL_STT)
else:
    config["transcription"] = {"enabled": False}
if os.environ.get("HA_TOKEN"):
    merge(config, HOME_ASSISTANT)
else:
    config.get("tools", {}).get("mcpServers", {}).pop("homeassistant", None)
opengym_url = os.environ.get("PIPA_OPENGYM_URL", "")
if opengym_url and os.environ.get("PIPA_OPENGYM_TOKEN"):
    merge(config, opengym(opengym_url))
    # nanobot blocks private addresses for MCP: openGym's too
    whitelist = config["tools"].setdefault("ssrfWhitelist", [])
    opengym_ip = f"{socket.gethostbyname(urlparse(opengym_url).hostname)}/32"
    if opengym_ip not in whitelist:
        whitelist.append(opengym_ip)
else:
    config.get("tools", {}).get("mcpServers", {}).pop("opengym", None)
if os.environ.get("PIPA_PROFILE"):
    merge(config, {
        "agents": {"defaults": {"workspace": os.environ["PIPA_WORKSPACE"]}},
        "gateway": {"port": int(os.environ["PIPA_GATEWAY_PORT"])},
        # One WebUI is enough (the main PiPA's): its websocket port would collide
        "channels": {"websocket": {"enabled": False}},
    })
if os.environ.get("TELEGRAM_TOKEN"):
    merge(config, telegram(os.environ.get("TELEGRAM_ALLOW_FROM", "")))
else:
    config.get("channels", {}).get("telegram", {})["enabled"] = False

backup = config_path.with_suffix(".json.before-pipa")
if not backup.exists():
    backup.write_text(config_path.read_text())
config_path.write_text(json.dumps(config, indent=2, ensure_ascii=False) + "\n")
print("nanobot config:", "Home Assistant" if os.environ.get("HA_TOKEN") else "no Home Assistant yet",
      "|", "Telegram" if os.environ.get("TELEGRAM_TOKEN") else "no Telegram yet",
      "|", "voice notes via pipa-stt" if os.environ.get("PIPA_STT") else "no voice notes",
      "|", "openGym workouts" if "opengym" in config.get("tools", {}).get("mcpServers", {}) else "no openGym workouts")
