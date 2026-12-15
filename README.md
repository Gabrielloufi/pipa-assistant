# PiPA

The Pi Personal Assistant: one assistant behind Home Assistant's voice and Telegram, running
entirely on your own machines. Simple home commands stay with Home Assistant; everything else
goes to PiPA, an agent ([nanobot](https://github.com/HKUDS/nanobot)) that remembers, sets
reminders, answers questions and, with a token, controls the house through Home Assistant.
Its language model is a server on your network, so nothing leaves the house.

It was built for [couchPie](https://github.com/Gabrielloufi/couchpie), a Raspberry Pi TV box
that also runs Home Assistant, but it only needs:

- a Linux machine next to Home Assistant, with Python 3.11 or newer and systemd (a Raspberry Pi
  5 is enough: the language model runs elsewhere);
- an OpenAI-compatible language model server, such as llama.cpp's `llama-server` on a PC with a
  GPU, with a model that handles tool calls (tested with Gemma 4 12B and Qwen3.5 9B);
- optionally, Home Assistant 2026.8 or newer, and a Telegram bot.

```
phone / satellite ─> Home Assistant's assistant: speech to text ─> conversation ─> text to speech
                       conversation: a known home command ─> Home Assistant itself, no LLM
                                     anything else ─> pipa-bridge (:8901)
                                                        ─> nanobot API (:8900) ─> pipa-llm-log (:8902) ─> the LLM server
                                                                             └─> Home Assistant MCP
Telegram ─> nanobot gateway ─┘
```

| File | Installed to | Purpose |
|---|---|---|
| `install.sh` | run it | Installs or updates everything below. Safe to run again. |
| `pipa.conf.example` | copy to `pipa.conf` | The LLM server, the model, and Home Assistant's address. |
| `configure.py` | run by `install.sh` | Merges PiPA's settings into nanobot's `~/.nanobot/config.json`. |
| `SOUL.md` | `~/.nanobot/workspace/SOUL.md` | The persona: Brazilian Portuguese, short spoken answers, how to use its tools. |
| `pipa-bridge` | `~/.local/bin/pipa-bridge` | Home Assistant's OpenAI-style requests to nanobot's API, and back. |
| `pipa-llm-log` | `~/.local/bin/pipa-llm-log` | Passes nanobot's calls to the LLM server and records them, for a page that shows what PiPA asked and what the model answered. |
| `pipa_clock/` | nanobot's environment | A nanobot plugin: gives the model the current time and the channel on every turn. |
| `pipa_calendar/` | nanobot's environment | A nanobot plugin: reads your Google Calendar and adds events to it, once authorized. |
| `pipa_links/` | nanobot's environment | A nanobot plugin: reads a link you send, summarizes and tags it, and finds it again later. |
| `pipa_tv/` | nanobot's environment | A nanobot plugin: works a [couchPie](https://github.com/Gabrielloufi/couchpie) TV box on the same machine (puts a Netflix title on, opens an app, turns the TV on or off). Loads only where couchPie's `kiosk` is installed. |
| `pipa-stt` | `~/.local/bin/pipa-stt` | PiPA's speech: OpenAI-style speech-to-text (voice notes) and text-to-speech endpoints in front of your own Wyoming servers (Whisper, a voice). |
| `pipa_ocr/` | nanobot's environment | A nanobot plugin: reads the printed text in images people send (Tesseract). Loads only where `tesseract` is installed. |
| `pipa_web/` | nanobot's environment | A nanobot plugin: nanobot's web search and page reader, with a search that tries other engines before giving up (`configure.py` turns nanobot's own off). |
| `pipa_saude/` | nanobot's environment | A nanobot plugin: weigh-ins and body composition to a Google Sheet and [openGym](https://opengym.ch), meals to [openNutrition](https://opennutrition.ch)'s diary. Each part loads once configured. |
| `pipa-google-auth` | `~/.local/bin/pipa-google-auth` | Authorizes PiPA to use your Google Calendar (and, with `--sheets`, Google Sheets), once, from a computer with a browser. |
| `pipa-opennutrition-login` | `~/.local/bin/pipa-opennutrition-login` | Signs PiPA in to openNutrition with a "sign in on another device" code, once. |
| `systemd/pipa-*.service` | `~/.config/systemd/user/` | nanobot's API, nanobot's gateway, the bridge and the call log, as user services. |
| | `~/.local/share/pipa/venv` | nanobot 0.4.1. |
| | `~/.config/pipa/secrets.env` | Tokens, readable only by you. Created by the first run. |

## Install

On the machine next to Home Assistant:

```bash
git clone https://github.com/Gabrielloufi/pipa-assistant.git
cd pipa-assistant
cp pipa.conf.example pipa.conf      # the LLM server's address and the model's name
./install.sh
```

It installs nanobot in its own environment, points it at your model, installs the persona,
and starts the four services. Without tokens, PiPA already answers questions and remembers
conversations.

### Your own settings and persona

`install.sh` reads its settings from the file in `PIPA_CONF` and the persona from the file in
`PIPA_SOUL` when they're set. To keep your own in a private repository, put a `pipa.conf` and
a `SOUL.md` there, with a small script that runs this repository's installer:

```bash
PIPA_CONF="$HERE/pipa.conf" PIPA_SOUL="$HERE/SOUL.md" PIPA_USER="$HERE/USER.md" exec ../pipa-assistant/install.sh
```

`PIPA_USER` is optional: a first `USER.md` (your name, timezone, language), copied only over
nanobot's blank template, since PiPA keeps adding to that file.

The installed persona is replaced on every run while its first line (the comment) is there.
Delete that line in `~/.nanobot/workspace/SOUL.md` to keep edits made there.

### Home control and Telegram

Put the tokens in `~/.config/pipa/secrets.env` (`nano ~/.config/pipa/secrets.env`), then run
`./install.sh` again:

- `HA_TOKEN`: in Home Assistant, your profile → Security → **Long-lived access tokens** →
  Create. Also add the **Model Context Protocol Server** integration (Settings → Devices &
  services → Add integration), with Assist (device control). PiPA then sees and controls the
  devices you expose to voice assistants.
- **After exposing a new script, restart PiPA:** `systemctl --user restart pipa-gateway
  pipa-api`.
  - Each exposed script is a tool of its own, and nanobot reads Home Assistant's list of tools
    only when it starts.
  - Until the restart it doesn't see the new script, and a small model may pick a similar one
    instead (another room's).
  - Newly exposed devices need no restart, because the general tools find them by name.
- `TELEGRAM_TOKEN` and `TELEGRAM_ALLOW_FROM`: create a bot with @BotFather; your numeric
  Telegram user ID comes from @userinfobot. Only that ID can talk to the bot.

### One PiPA per person

Another person can have their own PiPA on the same Pi: their own Telegram bot, memory, reminders,
calendar and links, with the same model, plugins and voice services.

```sh
PIPA_PROFILE=ana PIPA_PROFILE_CONF=ana.conf PIPA_USER=ana-USER.md ./install.sh
```

`ana.conf` is read after `pipa.conf` and sets that PiPA's ports, which must not repeat the main
one's (gateway 18790, log 8902/8903, page 8444):

```sh
PIPA_GATEWAY_PORT=18791
PIPA_LLM_LOG_PORT=8912
PIPA_LLM_LOG_PAGE_PORT=8913
PIPA_LOG_TAILNET_PORT=8448     # optional: publish their model-call page on the tailnet
```

| Main PiPA | `PIPA_PROFILE=ana` |
|---|---|
| `~/.nanobot/` (config, sessions, reminders, workspace) | `~/.nanobot-ana/` (nanobot keeps its data next to the config it's given) |
| `~/.config/pipa/secrets.env` | `~/.config/pipa/secrets-ana.env` |
| `~/.local/state/pipa/` (links, model-call log) | `~/.local/state/pipa-ana/` (`PIPA_STATE_DIR`) |
| `pipa-gateway`, `pipa-llm-log`, `pipa-api`, `pipa-bridge`, `pipa-stt` | `pipa-gateway@ana`, `pipa-llm-log@ana` |

Home Assistant's voice, the bridge and pipa-stt stay the main PiPA's; the other PiPA uses
pipa-stt for voice notes too. Its WebUI websocket is off, so the ports don't collide.

**Who sees a model-call page.** `tailscale serve` says who opens it, and
`PIPA_LLM_LOG_VIEWERS` in the secrets file (Tailscale logins, comma separated) lets only them in.
Empty means anyone on the tailnet; requests from the Pi itself are always let in.

### Google Calendar

PiPA can read your Google Calendar and add events to it, through two tools:
`calendar_events` (the events in a period) and `calendar_add_event` (one event, no guests).

- **What PiPA can't do:** edit or delete events, or invite anyone. Google would e-mail the
  guests in your name.
- **Other people's invites:** events organized by someone else reach the model without their
  description, since anyone can send you an invite with text meant for the model.

The authorization is your own Google Cloud app. It's free and takes a few minutes, once.

1. At [console.cloud.google.com](https://console.cloud.google.com), create a project.
2. In **APIs & Services > Library**, enable the **Google Calendar API**.
3. In **Google Auth Platform**, set it up:
   - app name, your e-mail, audience **External**;
   - in **Data access**, add the scope `https://www.googleapis.com/auth/calendar.events.owned`
     (events on calendars you own, nothing else);
   - in **Audience**, **Publish app**. While it is "Testing", Google expires the
     authorization every 7 days. It doesn't need Google's verification for your own use.
4. In **Clients**, create one of type **Desktop app** and download its JSON.
5. On a computer with a browser, with that JSON and a clone of this repository:
   ```bash
   ./pipa-google-auth client_secret_XXXX.json google.env
   ```
   Open the link it prints, choose your account, and allow access. Google warns that the app
   isn't verified: it's yours, so choose Advanced > continue.
6. Add the three lines of `google.env` to `~/.config/pipa/secrets.env` on the Pi, delete
   `google.env`, and run `./install.sh` again.

To revoke the access, go to your Google account > Security > third-party apps and services.

**Google Sheets (optional).** For PiPA to add rows to a spreadsheet (a weight log, say): enable
the **Google Sheets API** in the same project, add the scope
`https://www.googleapis.com/auth/spreadsheets` in **Data access**, and authorize again with
`./pipa-google-auth client_secret_XXXX.json google.env --sheets`. That scope covers all your
spreadsheets, since Google has no narrower one for a sheet that already exists; PiPA only
writes to the one in its config. The new refresh token replaces the old one in `secrets.env`.

### Voice notes

nanobot transcribes Telegram voice notes by sending them to an OpenAI-style
`/audio/transcriptions` endpoint, a cloud service by default. With `STT_URL` in `pipa.conf`
pointing at a Wyoming speech-to-text server (for example wyoming-faster-whisper on a PC with
a GPU, the one Home Assistant's voice uses), the installer starts `pipa-stt` on
127.0.0.1:8904 and points nanobot at it.

- It converts the audio with ffmpeg and asks your server for the text. Nothing runs on the Pi
  itself.
- Measured with Whisper large-v3-turbo on an RTX 4070 SUPER: 0.6–0.7 s for a 7 s voice note,
  about 5 s while the model loads.
- If the server is off, the message arrives without a transcription, and PiPA says it couldn't
  hear it.

### Hiding tools from the model

`PIPA_LLM_HIDE_TOOLS` in the settings (comma-separated tool names or patterns) makes pipa-llm-log
drop those tools from every call. A small model can misuse a tool it doesn't need. With Home
Assistant's `HassBroadcast` (it appears once a voice satellite exists), qwen3.5-9b "announced"
that it would check the temperature, twelve times over, then made up a number.
`mcp_homeassistant_assist_satellite_HassBroadcast` is a good first entry.

### Images

A photo or a screenshot sent in a chat reaches the model as "[image: <path>]" plus the picture.
- **OCR, on the Pi (pipa_ocr):** `imagem_texto(caminho)` reads the text in that image with
  Tesseract (`sudo apt install tesseract-ocr tesseract-ocr-por`). It reads only files in the
  nanobot instance's media folder. It works with any model, and covers receipts, documents,
  screenshots and signs.
- **A model without vision** (`PIPA_VISION=0`, the default): pipa-llm-log replaces each picture
  with a note pointing to `imagem_texto`. Without that, llama-server answers 500 ("image input is
  not supported") and the turn fails.
- **A model with vision** (`PIPA_VISION=1`): a llama-server preset with its `mmproj`, e.g.
  `qwen3.5-9b-visao`. The model sees the picture itself and still uses `imagem_texto` for exact
  numbers and codes. It costs about +0.9 GB of VRAM; keep the context at 16k (see Speed).

### Weigh-ins and meals

The `pipa_saude` plugin gives PiPA three tools. Each part loads only when it is configured in
`secrets.env`; restart PiPA after a change (`systemctl --user restart pipa-gateway pipa-api`).

- **`medidas`**: a day's weight and body composition (body fat, BMI, muscle, resting
  metabolism, visceral fat, body age), usually read from a photo of the scale. It writes the
  day's row in a Google Sheet (several photos of the same day fill the same row) and the weight
  to openGym. It also lists the last days and removes a day, to undo a mistake.
  - Sheet: `PIPA_SHEET_ID` (from the sheet's address) and, optionally, `PIPA_SHEET_TAB`. Row 1
    holds the headers DATA, PESO, GORDURA, IMC, MÚSCULO, TMB, GORDURA VISCERAL, IDADE CORPORAL,
    EQUIPAMENTO (in any order; others are left alone). Needs `pipa-google-auth --sheets`.
  - openGym: `PIPA_OPENGYM_URL` (e.g. `http://127.0.0.1:8180`) and a token from openGym's
    Settings > Integrations > API tokens with Body weight at Change directly, as
    `PIPA_OPENGYM_TOKEN` in `secrets.env` (or in `~/.config/pipa/opengym.token`,
    `PIPA_OPENGYM_TOKEN_FILE`). openNutrition imports weigh-ins from openGym when the two are
    linked.
- **Workouts** (openGym's own MCP server, not a plugin): with `PIPA_OPENGYM_URL` and
  `PIPA_OPENGYM_TOKEN` in `secrets.env`, `install.sh` adds openGym's MCP to nanobot. Turn it on
  in openGym first (`COMPOSE_PROFILES=mcp` and `MCP=on` in its `.env`) and give the token
  Workouts and Plans & routines at Change directly. PiPA gets 8 of its 16 tools (see
  `OPENGYM_TOOLS` in `configure.py`): read routines, the week's plan and past sessions, find an
  exercise, change a routine, log a session. All 16 would add ~9.3k tokens to every request.
- **`refeicao_foto`**: sends a meal photo to openNutrition's own photo analysis, which names
  the foods, estimates grams and matches them to its catalogue. It saves nothing: the foods
  become a numbered list to check, one line per food (see [Logging food](#logging-food)).
- **`diario`**: openNutrition's food diary. `lancar` logs what the person said they ate or took,
  by name and amount (see [Logging food](#logging-food)); `responder`, `corrigir` and `desfazer`
  answer, change and undo it. The older actions remain: search the catalogue and the
  supplements, add foods by id, see a day, remove entries. The meal can be named the way people
  say it in Portuguese: "lanche da manhã" is snacks, "janta" is dinner.
  - A restaurant dish saved earlier as an openNutrition recipe (`adicionar` with `prato`) is
    found by `buscar`. A photo of a plate, or a dish named with a meal word or a date, is never
    saved as one dish: those are separate items. PiPA's own web search (`pipa_web`) helps when a
    chain publishes its nutrition or portion sizes.
  - `buscar` takes openNutrition's first 50 results and puts first the names that fit the words
    (`milk chocolate` lists "Candies, milk chocolate" before the chocolate milks). When nothing
    in the catalogue has all the words, as with a brand, it asks Open Food Facts through
    openNutrition, which keeps those products in its catalogue with their label's values, and
    tries again when Open Food Facts is busy.
  - A supplement that isn't in openNutrition is created from its label (`criar_suplemento`):
    PiPA copies each row of the nutrition table, per serving, from the photo the person sent or
    the numbers they typed. Energy, macros, sodium, vitamins and minerals count in the day's
    totals; other rows (amino acids, extracts) are kept on the supplement without counting.
    `buscar` also tries each word of the name, puts the person's own supplements first, and
    says to create the missing one from its label rather than log another in its place.
  - A packaged food that is neither in the catalogue nor in Open Food Facts (a yogurt, a granola)
    is created the same way (`criar_alimento`): the label's rows, its serving, and which column
    they were copied from (`valores_por`: the 100 g one, or the serving's). openNutrition keeps
    energy, macros, fibre and sodium per 100 g; the preview also shows the rows it doesn't keep.
  - Saves, removals and new supplements or foods are shown first and done only in a later
    message, when that message is a yes ("sim", "pode", "isso", 👍, without "mas", "troca",
    "inclui"...): the same change sent again after a correction stays waiting. The preview also lists what is already in that meal and that day,
    and marks the same food or supplement logged earlier that day, and items with the same first
    word in their name, foods and supplements alike (a whey logged as a supplement in the
    morning, a whey food in the afternoon). After saving or removing, the tool reads the day
    again and says whether each item is there (or gone) as asked, or "CHECK FAILED" with what
    is wrong.
  - `adicionar` takes the time it was eaten or taken (`hora`: "15:30", "15h"), only when the
    person says it; "agora" is refused, since the model sent it for doses taken hours earlier.
    openNutrition keeps no time for a diary entry, so it goes at the start of the entry's note
    ("às 15:30"); a supplement dose gets it as its `takenAt` and in its notes. `ver`, the preview and
    the check show it. The same food in the same meal at another time is another serving and is
    saved without asking twice; at the same time, it is a repeat and is not saved again. Without
    a time, a twin saved in the last 20 minutes counts as a repeat, as before (`repetir=true`
    saves it anyway).
  - `PIPA_OPENNUTRITION_URL` (e.g. `http://127.0.0.1:8320`) and a session made with
    `pipa-opennutrition-login CODE`, the code from openNutrition's "sign in on another device".
    openNutrition's API tokens only read, so this is a full session of your account.
  - The photo analysis needs an AI provider in openNutrition. A local llama.cpp server works
    as `AI_PROVIDER=openai-compatible` with `OPENAI_COMPAT_BASE_URL=http://<pc>:8080/v1` and a
    vision model; turn its thinking off (`reasoning = off` in its preset), or a photo takes
    half a minute longer.
- **`ajuda_claude`** (optional, the one exception to local models): when `refeicao_foto` can't
  make out a meal (it failed, saw no food, wasn't sure of a part or found nothing for it) or
  the person says it got the meal wrong, PiPA can send that photo, and up to two more such as
  the order, to Claude through Anthropic's API. Claude answers with the parts, grams and
  catalogue search terms, never calories; PiPA then searches, calculates and asks as usual.
  For a food told in words that two `diario` searches didn't find (`produto`), only the text
  goes: what the person said and the searches tried. Claude names the food, a catalogue term
  and the product's brand and name, and the tool runs those searches itself.
  - `ANTHROPIC_API_KEY` in `secrets.env` turns it on; without it the tool doesn't exist.
  - Only for a photo `refeicao_foto` analysed in the last 30 minutes, or after two searches in
    the last 30 minutes, at most
    `PIPA_CLAUDE_MAX_PER_DAY` calls a day (default 5), with `PIPA_CLAUDE_MODEL` (default
    `claude-opus-5-5`, with Anthropic's server-side fallback on a refusal).
  - Every call is logged, without the image, to `~/.local/state/pipa/claude-calls.jsonl`:
    tokens, estimated cost in US$ and Claude's answer.

PiPA asks before it writes or removes anything (SOUL.md says so, and the tool descriptions too).

### Talking to PiPA from the phone

The [couchPie](https://github.com/Gabrielloufi/couchpie) phone remote has a PiPA button.
1. The phone records, and the remote sends the audio to `pipa-stt` for the text.
2. The remote asks PiPA through `pipa-bridge`, as Home Assistant's voice does. Each phone has
   its own session.
3. It reads the answer aloud with `pipa-stt`'s `/v1/audio/speech`. That endpoint is a Wyoming
   text-to-speech server: set `TTS_URL` in `pipa.conf`, and `TTS_VOICE` for its voice. The
   voice can be the one Home Assistant's voice uses, such as F5-TTS or Piper on the PC.

Without `TTS_URL`, the phone shows the answer and speaks it with its own voice.
- Leave `STT_URL` empty to keep voice notes off.

### Links

Send PiPA a link, alone or with a comment, and it goes into a catalog: a title, a summary of 2
or 3 sentences in Portuguese, a kind (article, news, video, repository, documentation, tool,
PDF, post) and 1 to 4 tags. Ask later for "os links sobre python" or "os vídeos que eu salvei"
and it finds them, by tag, by words (accents don't matter) or by kind.

- `link_add` reads the page on the Pi itself, not through nanobot's default cloud reader
  (Jina): web pages through readability, PDFs through pypdf, the first 12,000 characters.
- A separate call to the model writes the summary and picks the tags, reusing the ones in
  use. The page's text never enters the conversation, whose context is small, and links are
  stripped from the summary.
- Addresses inside the house or the tailnet are refused, at every redirect.
- Sending the same link again updates it. Tracking parameters (`utm_*`, `fbclid`...) are
  dropped first.

The catalog is `~/.local/state/pipa/links.sqlite3`, shown as a table on the model-call page's
**Links salvos** (`/links`), with tags and search.

## In Home Assistant

1. Settings → Devices & services → Add integration → **llama.cpp**: URL
   `http://127.0.0.1:8901/v1` (the bridge, on the machine PiPA runs on), no API key. The model
   is `pipa`.
2. In its conversation agent: **Control Home Assistant** off (PiPA controls the house through
   MCP instead), no instructions needed (they're in `SOUL.md`).
3. Settings → Voice assistants → your assistant → **Conversation agent**: the new one, with
   **Prefer handling commands locally** on.

Speech to text and text to speech are Home Assistant's own choice: any Wyoming services (for
example Whisper on a PC with a GPU, and Piper on the Pi as the fallback voice).

## How the bridge works

Home Assistant sends the whole conversation on every turn; nanobot's API takes one user
message and keeps the history itself. The bridge:

- sends only the newest message;
- adds "(por voz; agora é domingo, 8 de novembro de 2026, 19:00)", so PiPA answers briefly
  and knows the date (models otherwise guess one);
- uses Home Assistant's conversation ID as nanobot's session, so follow-ups keep context;
- strips markdown and emojis, which the voice would read aloud;
- answers Home Assistant's setup check itself.

## What PiPA asked the model

nanobot doesn't show what it sends to the model or which tools the model called, and a reply
can say "agendei" without any reminder behind it. `pipa-llm-log` sits between nanobot and the
LLM server, passes everything through unchanged (streaming too), and keeps a log with the
channel (Telegram, voz), your message, the tools offered, what the model called with which
arguments, its reply, tokens and time. A reply that claims an action without a tool call is
flagged in red.

The page gathers the calls of one conversation into a block, until a pause of 15 minutes, and
each of your messages shows the tool calls it led to and the final reply. Blocks are coloured
by who started them:
- **you:** Telegram, or Home Assistant's voice;
- **a test:** conversations named `teste-…` or `bench-…`, or nanobot run from a terminal;
- **PiPA on its own:** Dream, conversation summaries, reminders firing.

Checkboxes hide any of the three. `pipa_clock` puts the channel and the conversation in each
message's runtime context, which is how the log tells them apart.

The page is at `http://127.0.0.1:8903/` on the Pi, and the installer also serves it on your
tailnet at `https://<pi>.<tailnet>.ts.net:8444/`; `/api/calls?limit=N` gives the same as JSON.
The log, `~/.local/state/pipa/llm-calls.jsonl`, holds your conversations: it stays on the Pi
and is kept under 20 MB. `PIPA_LLM_LOG=0` in `pipa.conf` turns it off.

## Stopping PiPA: "pare"

Send just **pare** on Telegram, or say it by voice, and PiPA pauses. Every call it
makes to the model gets a fixed reply from `pipa-llm-log` instead, so no tool runs: nothing
in the house, no reminder, no link. A task that was running stops at its next step.

- **despausar** ends the pause. These are plain words on purpose: nanobot's Telegram channel
  silently drops any `/command` it doesn't know.
- The pause is a file, `~/.local/state/pipa/pausada`, so it survives restarts, and the
  model-call page shows it.
- nanobot's own **`/stop`** cancels the running task at once, without pausing.

## Leaving the GPU alone: `gpu-liberada`

llama-server loads a model for any request that names it, and nanobot calls the model on its
own too: it compacts an idle conversation (also right after a restart) and runs Dream every two
hours, with four tries each. So unloading the model while you play a game lasts only until
the next try.

While the file `~/.local/state/pipa/gpu-liberada` exists (`PIPA_GPU_HOLD` moves it),
`pipa-llm-log` sends nothing to the LLM server:
- a chat or voice message gets a fixed reply saying how to bring PiPA back;
- nanobot's own work gets a 503 at once, so it gives up in seconds (compaction keeps the raw
  messages instead of a summary, and Dream tries again later).

Gabe Link Hub creates the file on "Limpar PiPA" and removes it on "Carregar PiPA" (the stack's
`"hold"`). **despausar** removes it too. Every person's PiPA reads the same file, since they
share the GPU, and the model-call page shows it.

## Logging food

A message telling what the person ate never goes through the model. `pipa-llm-log` recognises
it and calls `diario(acao="lancar", texto=<the message as written>)` itself; `pipa_saude` reads
the text, finds each food and writes the reply. The goal (PIPA-52) is two messages at most: the
person's, and one answer to a single question.

- **Reading the message** (`pipa_comida.parse`): meals and days, also told beside a list
  ("80g brócolis / 28g cenoura / Almoço de ontem") or once for the whole message; a dinner told
  in the morning is last night's. Items split on lines, commas, "e", "+", "além de", and "com"
  when another food or an amount follows ("estrogonofe com arroz", "água de coco com 20 g de
  inulina"); "com bacon", "com queijo", "com manteiga" stay with the dish. Amounts: grams and
  ml (they win over a count: "1 iogurte de 160g"), number words, spoons, ladles, slices, "metade",
  sizes ("porção pequena"). Preparations (cozido, grelhado, frito, caseiro, integral, duplo...)
  and brands are kept apart from the name.
- **Finding each item** (`pipa_saude._resolve_item`), in this order:
  1. the person's aliases (`apelidos.json`), also written another way ("contra filé" is
     "contrafilé", "creatina dux" is "creatina", but "arroz integral" is not "arroz");
  2. their diary of the last 45 days, matched in Portuguese or in the catalogue's English
     ("purê" finds "Potatoes, mashed, home-prepared" they logged before);
  3. the TACO table (`pipa_taco`, 597 Brazilian foods), created in openNutrition with brand
     "TACO" the first time one is saved;
  4. openNutrition's catalogue, searched with the Portuguese name and with the USDA's English
     (`pipa_comida.EN`, ~250 words: "picanha" is "top sirloin cap"), and Open Food Facts only
     for a brand the person said;
  5. Claude (when configured, within `PIPA_CLAUDE_MAX_PER_DAY`), for a name nothing above
     knows: it gives catalogue terms, kept in `claude-nomes.json` so a name costs one call.
- **Only foods that are the item:** a candidate needs every word of the name, in Portuguese or
  in English, and the food must be the first part of its name ("Almôndega de patinho com purê"
  is not purê; "Couve, manteiga" is not butter). Then a score: the person's history, their own
  foods, TACO, the USDA, Open Food Facts last; the preparation said or usual for that food
  (meat, grains, beans and vegetables cooked; fruit and salad raw); fewer words not said;
  penalties for baby food, dry mixes, organs, juices and pulps not said, restaurant brands not
  said, and a double or whole-grain one not said.
- **Where it goes:** a supplement with at least 1 g of protein, carbs, fat or fibre per serving
  is logged as a food in the meal named, or in snacks; one with only micronutrients goes to the
  day's supplements. A food with no meal named is shown with the others and the meal is asked
  once; the answer saves them.
- **Amounts:** grams as said; a portion learned for that name; what the person usually eats of
  it (their history), when they said no amount or one unit; the portion table
  (`pipa_comida.PORTIONS`: "1 concha" of beans is 140 g, a small portion of fries 80 g) or the
  catalogue's serving for a count. The reply says how the grams were found.
- **What is saved at once:** what the person logged before. A first time is proposed with its
  default and, when close, one or two alternatives ("4b"); one answer settles everything: "sim",
  "4b", "4 é fraldinha", "4 150 g", "tira o 4", a meal, a description ("o purê era caseiro com
  manteiga"), a correction of a saved item ("a janta na verdade foi um double cheese burguer com
  bacon"), new foods. What the answer doesn't change is saved with it, unless it says to wait
  ("espera", "não salva"). What was chosen becomes an alias. Repeats are always separate
  entries; only the same message processed twice is skipped. The time is the message's, unless
  they said another.
- **The draft:** each conversation's list lives in `rascunho/` in the state directory for 6
  hours. `corrigir` changes only the items it names (`numero`, new grams, meal or name, or
  `remover`, only for an item the person's message names), `desfazer` removes the last batch
  saved (3 hours), and nothing else deletes entries. A photo opens the same draft, with every food on its own line.
- **The reply:** the tool's result starts with `RESPOSTA PRONTA` and holds the pt-BR text between
  `<<<` and `>>>`. `pipa-llm-log` sends that text to the person as it is, without another model
  call; when the model also called other tools or the person asked something else, its answer
  goes after the text, and a model answer that rewrote the diary's list is replaced by it.
- **Without the model** (`pipa_comida.route`, which `pipa-llm-log` loads from nanobot's venv): a
  message telling food (a verb like "comi" or "adiciona", a meal, or a list with amounts) goes to
  `lancar`; while the draft is open, or for a while after a save, an answer or a correction in any
  words goes to `responder`, with the person's text; "desfaz" goes to `desfazer`. A photo, a
  question, or another request (create a food from a label, read or clean a day, shopping,
  exercise...) reaches the model as before, with a note when a question of the diary is open.
- **The TACO table:** Tabela Brasileira de Composição de Alimentos, 4ª edição, NEPA/UNICAMP
  (2011), which may be reproduced citing the source; `pipa_taco.py` was generated from the CSVs
  of [raulfdm/taco-api](https://github.com/raulfdm/taco-api) (MIT).
- **Loops:** the same failing call twice gets `PARE` from the tool, and `pipa-llm-log` takes the
  tools out of the next request, so the model explains and asks instead of trying a 12th time.

## A yes to a preview

`diario` keeps the preview it is waiting on in `~/.local/state/pipa/pendente/` (one file per
conversation, with the exact arguments that carry it out). When the person's next message is a
plain yes ("sim", "pode", "isso"; not "sim, mas troca..."), `pipa-llm-log` appends that preview
and its arguments to the message and asks the model for a tool call (`tool_choice: required`),
so it can't answer "salvei" without saving, even when nanobot compacted the conversation and the
model no longer sees the preview. Any other answer sets the file aside, and the model is told
the preview wasn't saved; when its answer only shows that same preview again (every item with
its amount, no list line of its own) and asks, the file comes back, so a yes after a question
("é outra porção, não a de manhã") still saves. It expires after 30 minutes.

When a turn's final answer asks about a diary preview without its amounts, or without what the
preview marks (already on that day, a similar item, a repeat), `pipa-llm-log` adds the tool's
preview lines to the end of the answer, in Portuguese, so the person sees what they are saying
yes to. A list to confirm that the model wrote itself, with no tool preview in the turn, is asked
again with a tool call required.

## Tool schemas from Home Assistant

Home Assistant describes some numbers as an `allOf` of two types (a fan's percentage is
"integer" and "number from 0 to 100"). llama.cpp turns that into a grammar that only allows
`{}`, so the model could never set a fan's speed. `pipa-llm-log` merges such `allOf`s into one
type before the request reaches the server.

## The time, and the first message after a restart

nanobot 0.4.1 knows your timezone but never tells the model the time, so the model guessed it
("me lembra daqui a 1 minuto" became a job every minute, or none). The `pipa_clock` plugin adds
the current time and the channel to every message, in the runtime context nanobot appends at
the end, so the prompt the server has cached doesn't change. It also loads nanobot's tokenizer
at start-up: nanobot otherwise loads it on the first request and meanwhile overestimates that
request about fourfold, refusing it with a 16k context.

## Speed

Measured on 2026-11-08, with Gemma 4 12B on an RTX 4070 SUPER (12 GB):

| | |
|---|---|
| A follow-up, the model loaded | about 3 s |
| A new conversation | a few seconds more: nanobot's first prompt is about 5,000–6,000 tokens, but the server reuses its cached start |
| The model not loaded | +8 s to load it |

**Give the model its VRAM.** With the model plus Whisper plus F5-TTS on the same 12 GB card, a
32k-token context with the vision module didn't fit: Windows moved part of the model into
system RAM, and the same first prompt took 70 s. Leaving vision out and using a 16k context
fixed it. Image models held in VRAM (ComfyUI) have the same effect.

A model on the Raspberry Pi's own CPU isn't fast enough for voice: a 4B model would take
minutes on that 5,000-token first prompt.

## Everyday commands

```bash
systemctl --user status pipa-api pipa-gateway pipa-bridge pipa-llm-log
journalctl --user -u pipa-bridge -f            # one line per voice turn, with its time
journalctl --user -u pipa-api -u pipa-gateway  # nanobot
journalctl _SYSTEMD_USER_UNIT=pipa-gateway.service   # the same, where the user journal isn't kept
~/.local/share/pipa/venv/bin/nanobot agent -m "Oi!"   # talk to it in the terminal
```

PiPA's memory, sessions and persona are in `~/.nanobot/workspace`.

## Security

PiPA is reachable from Telegram, so nanobot's shell tool is off and its file tools stay
inside its workspace. Its API and the bridge listen on 127.0.0.1 only, with a key between
them. Home Assistant's token only reaches the entities exposed to voice assistants. The
model-call page shows your conversations: it listens on 127.0.0.1, and the installer
publishes it only to your tailnet.

Chats with a Telegram bot are not end-to-end encrypted: Telegram stores them on its servers.
Keep sensitive matters out of them, and give your Telegram account a two-step verification
password, since whoever logs into it can give PiPA orders. nanobot also has a Signal channel
(through signal-cli), which is end-to-end encrypted.

## License

Apache License 2.0, see [LICENSE](LICENSE).
