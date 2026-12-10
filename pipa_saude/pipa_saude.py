"""PiPA's health log for nanobot: body measurements and meals.

  medidas         a day's weigh-in and body composition: write it to a Google Sheet and to
                  openGym, see the last days, or remove a day (both, or one of them)
  refeicao_foto   what openNutrition's own photo analysis sees on a plate the person sent,
                  with catalogue matches; saves nothing
  diario          openNutrition's food diary: search the catalogue (and Open Food Facts' labels
                  when nothing in it has all the words), add foods (also the result of
                  refeicao_foto), see a day, remove entries
  ajuda_claude    only when refeicao_foto couldn't tell what a meal is (or the person said it
                  got it wrong), or two searches didn't find a food told in words: asks Claude,
                  through Anthropic's API, for the parts and grams of a photo or the name of a food,
                  with catalogue search terms; never calories, which the diary calculates

Each part loads only when it is configured, through the environment (secrets.env):

  Sheet       PIPA_SHEET_ID (and PIPA_SHEET_TAB, else the first tab), with the Google
              authorization of pipa-google-auth --sheets (GOOGLE_CLIENT_ID, ...SECRET,
              ...REFRESH_TOKEN). Columns are found by their header in row 1: DATA, PESO,
              GORDURA, IMC, MÚSCULO, TMB, GORDURA VISCERAL, IDADE CORPORAL, EQUIPAMENTO.
  openGym     PIPA_OPENGYM_URL and a scoped API token (Body weight: Change directly) in
              PIPA_OPENGYM_TOKEN, else in PIPA_OPENGYM_TOKEN_FILE (default
              ~/.config/pipa/opengym.token).
  openNutrition  PIPA_OPENNUTRITION_URL and a session in PIPA_OPENNUTRITION_SESSION_FILE
              (default ~/.config/pipa/opennutrition.session), made with pipa-opennutrition-login
              from a "sign in another device" code. openNutrition's tokens only read, so this is a
              full session: PiPA can add and remove diary entries. The photo analysis needs an AI
              provider set in openNutrition.
  Claude      ANTHROPIC_API_KEY. The photo leaves the house for Anthropic, so only for a photo
              refeicao_foto analysed in the last 30 minutes and couldn't make out; a food in words
              only after two diario searches in the last 30 minutes (they go along). At most
              PIPA_CLAUDE_MAX_PER_DAY calls a day (default 5); model PIPA_CLAUDE_MODEL (default
              claude-opus-5-5). Every call is logged, without the image, to claude-calls.jsonl in
              PIPA_STATE_DIR (default ~/.local/state/pipa).

openGym's weigh-ins follow its own format (frontend/src/lib/weigh-ins.js): a day holds its
readings in `ins`, `w` mirrors the day's first reading, `t` is the latest stamp. A write sends
back the whole scoped document over the revision it read, as openGym's API asks.
"""

import asyncio
import base64
import hashlib
import io
import json
import os
import random
import re
import string
import time
import unicodedata
import urllib.parse
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import httpx

from nanobot.agent.tools.base import Tool

GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
SHEETS = "https://sheets.googleapis.com/v4/spreadsheets"
GOOGLE_ENV = ("GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET", "GOOGLE_REFRESH_TOKEN")
SHEET_EPOCH = date(1899, 12, 30)
MAX_PHOTO_BYTES = 20 * 1024 * 1024
ANALYSIS_WAIT_S = 150
# nanobot names a file it saves from a chat by its type
IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp", ".heic", ".heif"}
AUDIO_SUFFIXES = {".ogg", ".oga", ".opus", ".mp3", ".m4a", ".wav", ".aac", ".flac", ".weba"}

# Claude, only as the fallback for a meal the local model can't make out (Gabriel, 2026-12-07)
CLAUDE_MODEL = "claude-opus-5-5"
CLAUDE_PRICES = {"claude-opus-5-5": (4.0, 20.0), "claude-sonnet-5-5": (2.0, 10.0)}  # US$ per million in/out
CLAUDE_WINDOW_S = 30 * 60      # how recent the local analysis of the photo must be
CLAUDE_IMAGE_SIDE = 1568       # longest side sent; larger only costs tokens
CLAUDE_SYSTEM = (
    "You help a home assistant in Brazil log meals in a nutrition diary. Its small local model could not "
    "tell what is in this meal photo; its analysis is below and may be wrong. Look at the photo and at what "
    "the person said, and describe the meal part by part (the rice, the beans, the protein, each side, "
    "sauces and toppings), with the grams you estimate for this portion and how each part was prepared "
    "(fried, breaded, grilled, roasted with oil, raw, cooked). For each part give a short search term in "
    "English for a USDA-style food catalogue, in the form it is eaten: 'rice white cooked', 'beans black "
    "cooked', 'chicken breast breaded fried', 'onions fried'. Never give calories or macros: the diary "
    "calculates them from the catalogue. If another image is an order or a menu, use it for the names and "
    "the size of the portion. Write what you are unsure of in incertezas and the questions that would "
    "settle it in perguntas; set identificado to false only if you can't tell what the meal is at all. "
    "Write in Brazilian Portuguese, except termo_busca.")
CLAUDE_SCHEMA = {
    "type": "object", "additionalProperties": False,
    "required": ["identificado", "prato", "partes", "incertezas", "perguntas"],
    "properties": {
        "identificado": {"type": "boolean"},
        "prato": {"type": "string"},
        "partes": {"type": "array", "items": {
            "type": "object", "additionalProperties": False,
            "required": ["nome", "termo_busca", "gramas", "preparo", "confianca"],
            "properties": {
                "nome": {"type": "string"}, "termo_busca": {"type": "string"}, "gramas": {"type": "number"},
                "preparo": {"type": "string"}, "confianca": {"type": "string", "enum": ["alta", "media", "baixa"]},
            }}},
        "incertezas": {"type": "array", "items": {"type": "string"}},
        "perguntas": {"type": "array", "items": {"type": "string"}},
    },
}
# A food told in words that the diary's searches didn't find (2026-12-07: "chocolate ao leite Milka"
# became "chocolate milk", the drink). Claude names the food and the terms; the tool searches them
CLAUDE_SYSTEM_TEXT = (
    "You help a home assistant in Brazil log what a person ate in a nutrition diary. Its catalogue holds USDA "
    "foods under English names ('Candies, milk chocolate'; 'Chocolate milk, whole' is the drink; 'Rice, white, "
    "long-grain, cooked') and packaged products from Open Food Facts under their brand and product name. Its "
    "small local model couldn't find the food the person described; the searches it tried and the first names "
    "they found are below. Say what the food is, and give termos_catalogo: one to three short English search "
    "terms for the generic food in the catalogue's style, the closest first ('candies milk chocolate'); and "
    "termo_rotulo: the brand and product as sold, to find its label in Open Food Facts ('Milka Alpine Milk'), or "
    "an empty string for a food without a brand. Never give calories, macros or weights: the diary takes them "
    "from the catalogue or the label, and the person says how much they ate. Write what you are unsure of in "
    "incertezas and the questions that would settle it in perguntas; set identificado to false only if you "
    "can't tell what the food is. Write in Brazilian Portuguese, except the search terms.")
CLAUDE_TEXT_SCHEMA = {
    "type": "object", "additionalProperties": False,
    "required": ["identificado", "alimento", "termos_catalogo", "termo_rotulo", "incertezas", "perguntas"],
    "properties": {
        "identificado": {"type": "boolean"},
        "alimento": {"type": "string"},
        "termos_catalogo": {"type": "array", "items": {"type": "string"}},
        "termo_rotulo": {"type": "string"},
        "incertezas": {"type": "array", "items": {"type": "string"}},
        "perguntas": {"type": "array", "items": {"type": "string"}},
    },
}

# Sheet columns: field -> how its header starts (upper case, no accents). Order matters:
# "GORDURA VISCERAL" before "GORDURA".
COLUMNS = [
    ("data", "DATA"), ("peso_kg", "PESO"), ("gordura_visceral", "GORDURA VISCERAL"),
    ("gordura_pct", "GORDURA"), ("imc", "IMC"), ("musculo_pct", "MUSCULO"), ("tmb_kcal", "TMB"),
    ("idade_corporal", "IDADE"), ("equipamento", "EQUIPAMENTO"),
]
FRACTIONS = {"gordura_pct", "musculo_pct"}  # the sheet keeps them as fractions shown as %
LABELS = {"peso_kg": "peso (kg)", "gordura_pct": "gordura (%)", "imc": "IMC", "musculo_pct": "músculo (%)",
          "tmb_kcal": "TMB (kcal)", "gordura_visceral": "gordura visceral", "idade_corporal": "idade corporal",
          "equipamento": "equipamento"}
VALUE_FIELDS = ["peso_kg", "gordura_pct", "imc", "musculo_pct", "tmb_kcal", "gordura_visceral", "idade_corporal",
                "equipamento"]

_google: dict[str, Any] = {"value": None, "expires": 0.0}
_google_lock = asyncio.Lock()
_opengym_lock = asyncio.Lock()


class HealthError(Exception):
    pass


def _norm(text: str) -> str:
    text = unicodedata.normalize("NFKD", str(text)).encode("ascii", "ignore").decode()
    return re.sub(r"\s+", " ", text).strip().upper()


def _num(value: Any) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def _fmt(value: Any) -> str:
    if isinstance(value, float):
        return f"{value:.3f}".rstrip("0").rstrip(".").replace(".", ",")
    return str(value)


# ---------------------------------------------------------------- Google Sheets

def sheet_ready() -> bool:
    return bool(os.environ.get("PIPA_SHEET_ID")) and all(os.environ.get(n) for n in GOOGLE_ENV)


async def _google_token(client: httpx.AsyncClient) -> str:
    async with _google_lock:
        if _google["value"] and time.time() < _google["expires"] - 60:
            return _google["value"]
        r = await client.post(GOOGLE_TOKEN_URL, data={
            "client_id": os.environ["GOOGLE_CLIENT_ID"], "client_secret": os.environ["GOOGLE_CLIENT_SECRET"],
            "refresh_token": os.environ["GOOGLE_REFRESH_TOKEN"], "grant_type": "refresh_token"})
        if r.status_code != 200:
            raise HealthError("the Google authorization failed; it may have to be made again with "
                              "pipa-google-auth --sheets")
        data = r.json()
        if "spreadsheets" not in data.get("scope", ""):
            raise HealthError("the Google authorization has no access to spreadsheets; make it again with "
                              "pipa-google-auth --sheets")
        _google.update(value=data["access_token"], expires=time.time() + data.get("expires_in", 3600))
        return _google["value"]


async def _sheets(method: str, path: str, *, params: dict | None = None, body: dict | None = None) -> dict:
    async with httpx.AsyncClient(timeout=30) as client:
        for attempt in (1, 2):
            token = await _google_token(client)
            r = await client.request(method, f"{SHEETS}/{os.environ['PIPA_SHEET_ID']}{path}", params=params,
                                     json=body, headers={"Authorization": f"Bearer {token}"})
            if r.status_code == 401 and attempt == 1:
                _google["value"] = None
                continue
            break
        if r.status_code >= 400:
            try:
                message = r.json()["error"]["message"]
            except (ValueError, KeyError, TypeError):
                message = r.text[:200]
            raise HealthError(f"Google Sheets answered {r.status_code}: {message}")
        return r.json() if r.content else {}


class Sheet:
    """The measurement tab: its id, title, columns (field -> index) and rows (without the header)."""

    def __init__(self, sheet_id: int, title: str, columns: dict[str, int], rows: list[list]):
        self.sheet_id, self.title, self.columns, self.rows = sheet_id, title, columns, rows

    @staticmethod
    def a1(index: int) -> str:
        letters = ""
        index += 1
        while index:
            index, rest = divmod(index - 1, 26)
            letters = chr(65 + rest) + letters
        return letters

    def ref(self, field: str, row: int) -> str:
        return f"'{self.title}'!{self.a1(self.columns[field])}{row}"

    def day_at(self, i: int) -> date | None:
        """The day in data row i (0-based, header excluded): a date cell, or text like 2026-12-07 or 07/12/2026."""
        row = self.rows[i]
        cell = row[self.columns["data"]] if len(row) > self.columns["data"] else None
        if isinstance(cell, (int, float)) and cell > 0:
            return SHEET_EPOCH + timedelta(days=int(cell))
        text = str(cell or "").strip()
        for fmt in ("%Y-%m-%d", "%d/%m/%Y"):
            try:
                return datetime.strptime(text, fmt).date()
            except ValueError:
                pass
        return None

    def row_of(self, day: date) -> int | None:
        """The sheet row number (1-based) holding that day, the last one if there are several."""
        found = None
        for i in range(len(self.rows)):
            if self.day_at(i) == day:
                found = i + 2
        return found

    def value(self, row: int, field: str) -> Any:
        values = self.rows[row - 2] if 0 <= row - 2 < len(self.rows) else []
        i = self.columns.get(field)
        return values[i] if i is not None and i < len(values) else ""


async def load_sheet() -> Sheet:
    meta = await _sheets("GET", "", params={"fields": "sheets.properties(sheetId,title)"})
    tabs = [s["properties"] for s in meta.get("sheets", [])]
    wanted = os.environ.get("PIPA_SHEET_TAB")
    tab = next((t for t in tabs if t["title"] == wanted), None) if wanted else (tabs[0] if tabs else None)
    if not tab:
        raise HealthError(f"the spreadsheet has no tab named {wanted!r}")
    rng = f"'{tab['title']}'!A1:Z"
    data = await _sheets("GET", f"/values/{urllib.parse.quote(rng, safe='')}", params={
        "valueRenderOption": "UNFORMATTED_VALUE", "dateTimeRenderOption": "SERIAL_NUMBER"})
    values = data.get("values", [])
    if not values:
        raise HealthError("the spreadsheet tab is empty: it needs its header in row 1")
    columns: dict[str, int] = {}
    for i, header in enumerate(values[0]):
        h = _norm(header)
        for field, start in COLUMNS:
            if field not in columns and h.startswith(start):
                columns[field] = i
                break
    if "data" not in columns:
        raise HealthError("no DATA column in row 1 of the spreadsheet")
    rows = values[1:]
    while rows and not any(str(c).strip() for c in rows[-1]):
        rows.pop()
    return Sheet(tab["sheetId"], tab["title"], columns, rows)


def sheet_value(field: str, value: Any) -> Any:
    if field in FRACTIONS:
        v = _num(value)
        return round(v / 100, 4) if v > 1 else v
    if field in ("tmb_kcal", "gordura_visceral", "idade_corporal"):
        v = _num(value)
        return int(v) if v == int(v) else v
    if field in ("peso_kg", "imc"):
        return round(_num(value), 2)
    return str(value)


def shown(field: str, value: Any) -> str:
    if value in ("", None):
        return "-"
    if field in FRACTIONS and isinstance(value, (int, float)) and value <= 1:
        return _fmt(round(value * 100, 1)) + "%"
    return _fmt(value)


async def sheet_write(day: date, values: dict[str, Any]) -> str:
    sheet = await load_sheet()
    missing = [LABELS[f] for f in values if f not in sheet.columns]
    row = sheet.row_of(day)
    before = {}
    if row is None:
        row = len(sheet.rows) + 2
        if row > 2:  # the new row looks like the one above it (dates, percentages)
            await _sheets("POST", ":batchUpdate", body={"requests": [{"copyPaste": {
                "source": {"sheetId": sheet.sheet_id, "startRowIndex": row - 2, "endRowIndex": row - 1},
                "destination": {"sheetId": sheet.sheet_id, "startRowIndex": row - 1, "endRowIndex": row},
                "pasteType": "PASTE_FORMAT"}}]})
        data = [{"range": sheet.ref("data", row), "values": [[day.isoformat()]]}]
        what = "new row"
    else:
        before = {f: sheet.value(row, f) for f in values if f in sheet.columns}
        data = []
        what = "row of that day, updated"
    data += [{"range": sheet.ref(f, row), "values": [[sheet_value(f, v)]]} for f, v in values.items()
             if f in sheet.columns]
    await _sheets("POST", "/values:batchUpdate", body={"valueInputOption": "USER_ENTERED", "data": data})
    changed = ", ".join(
        f"{LABELS[f]} {shown(f, before.get(f))} -> {shown(f, sheet_value(f, v))}" if before.get(f) not in ("", None)
        else f"{LABELS[f]} {shown(f, sheet_value(f, v))}" for f, v in values.items() if f in sheet.columns)
    note = f" (no column for: {', '.join(missing)})" if missing else ""
    return f"Spreadsheet, row {row} ({what}): {changed}{note}."


async def sheet_recent(days: int, today: date) -> str:
    sheet = await load_sheet()
    first = today - timedelta(days=days)
    lines = []
    for i in range(len(sheet.rows)):
        d = sheet.day_at(i)
        if d and d >= first:
            parts = [f"{LABELS[f]} {shown(f, sheet.value(i + 2, f))}" for f in VALUE_FIELDS
                     if f in sheet.columns and sheet.value(i + 2, f) not in ("", None)]
            lines.append(f"- {d.isoformat()} (row {i + 2}): " + ", ".join(parts))
    return "Spreadsheet:\n" + ("\n".join(lines) if lines else "- nothing in that period")


async def sheet_remove(day: date) -> str:
    sheet = await load_sheet()
    row = sheet.row_of(day)
    if row is None:
        return f"Spreadsheet: no row for {day.isoformat()}."
    await _sheets("POST", ":batchUpdate", body={"requests": [{"deleteDimension": {"range": {
        "sheetId": sheet.sheet_id, "dimension": "ROWS", "startIndex": row - 1, "endIndex": row}}}]})
    return f"Spreadsheet: row {row} ({day.isoformat()}) removed."


# ---------------------------------------------------------------- openGym

def opengym_ready() -> bool:
    return bool(os.environ.get("PIPA_OPENGYM_URL")) and bool(_opengym_token())


def _opengym_token_file() -> Path:
    return Path(os.environ.get("PIPA_OPENGYM_TOKEN_FILE") or "~/.config/pipa/opengym.token").expanduser()


def _opengym_token() -> str:
    """PIPA_OPENGYM_TOKEN (secrets.env, where openGym's MCP in nanobot reads it too), else the file."""
    token = os.environ.get("PIPA_OPENGYM_TOKEN", "").strip()
    if token:
        return token
    path = _opengym_token_file()
    return path.read_text().strip() if path.is_file() else ""


async def _opengym(method: str, body: dict | None = None) -> tuple[int, dict]:
    token = _opengym_token()
    url = os.environ["PIPA_OPENGYM_URL"].rstrip("/") + "/api/token/data"
    async with httpx.AsyncClient(timeout=20) as client:
        r = await client.request(method, url, json=body, headers={"Authorization": f"Bearer {token}"})
    try:
        data = r.json()
    except ValueError:
        data = {}
    if r.status_code in (401, 403) and method == "GET":
        raise HealthError("openGym refused the token (expired or revoked?); make a new one in openGym, "
                          "Settings > Integrations > API tokens, with Body weight: Change directly")
    return r.status_code, data


def _clean_time(value: Any) -> str | None:
    m = re.match(r"^(\d{1,2}):(\d{2})", str(value or "").strip())
    if not m or int(m.group(1)) > 23 or int(m.group(2)) > 59:
        return None
    return f"{int(m.group(1)):02d}:{m.group(2)}"


def _readings(day: dict) -> list[dict]:
    if isinstance(day.get("ins"), list):
        return [r for r in day["ins"] if isinstance(r, dict) and _num(r.get("w")) > 0]
    if _num(day.get("w")) <= 0:
        return []
    return [{"id": "0", "at": None, "w": _num(day["w"]), "t": int(_num(day.get("t")))}]


def _by_time(r: dict) -> tuple:
    return (r.get("at") or "", _num(r.get("t")))


def _settle(day: dict, mode: str) -> None:
    gone = day.get("gone") if isinstance(day.get("gone"), dict) else {}
    ins = [r for r in day["ins"] if not (_num(gone.get(str(r.get("id")))) >= max(_num(r.get("t")), 1))]
    ins.sort(key=_by_time)
    day["ins"] = ins
    ws = [_num(r["w"]) for r in ins]
    day["w"] = ws[-1] if mode == "last" else round(sum(ws) / len(ws), 2) if mode == "avg" else ws[0]
    day["t"] = int(max([_num(day.get("t"))] + [_num(r.get("t")) for r in ins] + [_num(v) for v in gone.values()]))
    if all(r.get("src") for r in ins):
        day["src"] = ins[0]["src"]
    else:
        day.pop("src", None)


def add_weigh_in(state: dict, d: str, at: str | None, kg: float, now_ms: int) -> float:
    """openGym's addWeighIn (lib/weigh-ins.js) for one reading in kg; returns it in the profile's unit."""
    unit = state.get("unit") or "kg"
    w = round(kg * 2.2046226218 if unit == "lb" else kg, 1)
    mode = state.get("bwDaily") if state.get("bwDaily") in ("first", "avg", "last") else "first"
    tm = _clean_time(at)
    rid = "".join(random.choices(string.ascii_lowercase + string.digits, k=6)) + format(now_ms, "x")[-3:]
    reading = {"id": rid, "at": tm, "w": w, "t": now_ms}
    days = state.get("bodyweight") if isinstance(state.get("bodyweight"), list) else []
    state["bodyweight"] = days
    day = next((b for b in days if isinstance(b, dict) and b.get("d") == d), None)
    if day is None:
        days.append({"d": d, "w": w, "t": now_ms, "ins": [reading]})
    else:
        if not isinstance(day.get("ins"), list):
            day["ins"] = _readings(day)
            day.pop("src", None)
        same = next((r for r in day["ins"] if tm and not r.get("src") and _clean_time(r.get("at")) == tm), None)
        if same:
            same.update(w=w, t=now_ms)
        else:
            day["ins"].append(reading)
        if isinstance(day.get("gone"), dict):
            day["gone"].pop(rid, None)
        _settle(day, mode)
    days.sort(key=lambda b: str(b.get("d", "")))
    return w


async def opengym_change(change) -> Any:
    """Reads the scoped document, applies change(state), writes it over the revision read (twice on 409)."""
    async with _opengym_lock:
        for _ in range(3):
            code, data = await _opengym("GET")
            if code != 200:
                raise HealthError(f"openGym answered {code} reading the profile")
            state = data["state"]
            result = change(state)
            if result is False:  # nothing to change
                return result
            body = {"state": state, "baseRev": data["rev"]}
            if data.get("wid"):
                body["baseWid"] = data["wid"]
            code, reply = await _opengym("PUT", body)
            if code == 409:
                continue
            if code >= 400:
                raise HealthError(f"openGym refused the change ({code}: {reply.get('error') or reply})")
            return result
        raise HealthError("openGym's profile kept changing while writing; try again")


async def opengym_recent(days: int, today: date) -> str:
    code, data = await _opengym("GET")
    if code != 200:
        raise HealthError(f"openGym answered {code}")
    unit = data["state"].get("unit") or "kg"
    first = (today - timedelta(days=days)).isoformat()
    lines = []
    for b in data["state"].get("bodyweight") or []:
        if isinstance(b, dict) and str(b.get("d", "")) >= first:
            rs = ", ".join(f"{r.get('at') or 'sem hora'} {_fmt(_num(r['w']))}" for r in sorted(_readings(b), key=_by_time))
            lines.append(f"- {b['d']}: {_fmt(_num(b.get('w')))} {unit} (readings: {rs})")
    return "openGym:\n" + ("\n".join(lines) if lines else "- nothing in that period")


# ---------------------------------------------------------------- openNutrition

def nutrition_ready() -> bool:
    return bool(os.environ.get("PIPA_OPENNUTRITION_URL")) and _session_file().is_file()


def _session_file() -> Path:
    return Path(os.environ.get("PIPA_OPENNUTRITION_SESSION_FILE") or "~/.config/pipa/opennutrition.session").expanduser()


async def _on(method: str, path: str, *, params: dict | None = None, body: dict | None = None,
              files: dict | None = None, timeout: float = 30) -> Any:
    """openNutrition's API with the session cookie. No Origin header: its CSRF check lets
    non-browser clients through."""
    cookie = _session_file().read_text().strip()
    url = os.environ["PIPA_OPENNUTRITION_URL"].rstrip("/") + path
    async with httpx.AsyncClient(timeout=timeout) as client:
        r = await client.request(method, url, params=params, json=body, files=files,
                                 headers={"Cookie": f"on_session={cookie}"})
    if r.status_code == 401:
        raise HealthError("the openNutrition session ended; it needs a new 'sign in another device' code "
                          "(pipa-opennutrition-login)")
    try:
        data = r.json()
    except ValueError:
        data = {}
    if r.status_code >= 400:
        msg = None
        if isinstance(data, dict):
            err = data.get("error")
            msg = (err.get("message") if isinstance(err, dict) else err) or data.get("message")
        raise HealthError(f"openNutrition answered {r.status_code}: {msg or r.text[:200]}")
    return data


def _kcal(nutrients: Any) -> float | None:
    if isinstance(nutrients, dict) and isinstance(nutrients.get("energy"), (int, float)):
        return float(nutrients["energy"])
    return None


RAW = re.compile(r"\b(raw|dry|dried|uncooked|unprepared|flour|powder)\b", re.I)
# Only grains, legumes and pasta gain much water when cooked: a raw or dry one saved for a cooked
# one counts 2-3x the energy. A raw vegetable is fine, so it gets no mark (2026-12-07: the mark on
# zucchini made PiPA refuse it)
GRAIN = re.compile(r"\b(rice|beans?|lentils?|peas|chickpeas?|pasta|macaroni|spaghetti|noodles?|oats?|"
                   r"oatmeal|quinoa|barley|couscous|bulgur|flour|cornmeal|grits)\b", re.I)
UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")

# The model sees 8-character ids, not whole UUIDs: qwen3.5-9b miscopied one (a dropped "4"), and
# every retry of the same list then saved the items before it again (2026-12-07). Full ids the
# tools have shown, by their first 8 characters, plus what each entry was, for 'apagar'
_SEEN: dict[str, str] = {}
_ENTRY_TEXT: dict[str, str] = {}
# What each shown id is ('supplement', 'intake'; foods and diary entries are the default) and the
# supplements shown, by full id: 'adicionar' and 'apagar' pick the endpoint from it
_KIND: dict[str, str] = {}
_SUPP: dict[str, dict] = {}
# Foods and saved dishes (openNutrition recipes) shown, by full id, for 'calcular' and 'adicionar'
_FOODS: dict[str, dict] = {}
_RECIPES: dict[str, dict] = {}
# Shown by 'calcular': energy and the three macros, per item and in total
MACROS = [("energy", "kcal"), ("protein", "g protein"), ("carbohydrate", "g carbs"), ("fat", "g fat")]

DRINKS = "drinks"
# The person says the meal in Portuguese, and a snack has many names ("lanche da manhã", "pós-treino").
# Matched without accents, after the slot ids and names from openNutrition (2026-12-07)
MEAL_WORDS = [
    (re.compile(r"^(cafe da manha|cafe|desjejum|breakfast)$"), "breakfast"),
    (re.compile(r"^(almoco|lunch)$"), "lunch"),
    (re.compile(r"^(janta|jantar|dinner|supper)$"), "dinner"),
    (re.compile(r"^(lanches?|lanchinho|cafe da tarde|merenda|ceia|pre[ -]?treino|pos[ -]?treino|snacks?)\b"), "snacks"),
    (re.compile(r"^(bebidas?|drinks?)$"), DRINKS),
]
MEAL_PT = {"breakfast": "café da manhã", "lunch": "almoço", "dinner": "jantar", "snacks": "lanches", DRINKS: "bebidas"}
# Supplement nutrients worth showing, in the app's units
SUPP_SHOWN = [("energy", "kcal"), ("protein", "g protein"), ("carbohydrate", "g carbs"), ("fibre", "g fibre"),
              ("creatine", "g creatine"), ("caffeine", "mg caffeine")]
# A row of a nutrition table (Brazilian or English label), matched without accents, to openNutrition's
# nutrient code; the first that matches wins. Rows that match none (amino acids, extracts) are kept
# on the supplement as ingredients and add nothing to the totals.
LABEL_ROWS = [
    (r"valor energetico|^energia|^calorias|^energy|^calories", "energy"),
    (r"acucares adicion|added sugars", None),  # "adicionados" and "adicionais" (BT Nit)
    (r"^acucares|^sugars?\b|total sugars", "sugars"),
    (r"^carboidratos?|carbohydrate", "carbohydrate"),
    (r"proteinas?|^protein", "protein"),
    (r"gorduras? saturadas?|saturated", "saturated_fat"),
    (r"gorduras? trans|trans fat", "trans_fat"),
    (r"monoinsaturad|monounsaturated", "monounsaturated_fat"),
    (r"poli-?insaturad|polyunsaturated", "polyunsaturated_fat"),
    (r"^gorduras?( totais| total)?$|^total fat|^fat$|^lipidios", "fat"),
    (r"^fibras?|^fib(er|re)|dietary fib", "fibre"),
    (r"^amido|^starch", "starch"),
    (r"^sodio|^sodium", "sodium"),
    (r"^potassio|^potassium", "potassium"),
    (r"^calcio|^calcium", "calcium"),
    (r"^magnesio|^magnesium", "magnesium"),
    (r"^fosforo|^phosphorus", "phosphorus"),
    (r"^ferro|^iron", "iron"),
    (r"^zinco|^zinc", "zinc"),
    (r"^cobre|^copper", "copper"),
    (r"^manganes|^manganese", "manganese"),
    (r"^selenio|^selenium", "selenium"),
    (r"^iodo|^iodine", "iodine"),
    (r"^colesterol|^cholesterol", "cholesterol"),
    (r"^cafeina|^caffeine", "caffeine"),
    (r"^vitamina a\b|^vitamin a\b", "vitamin_a"),
    (r"tiamina|thiamin|vitamina b1\b|vitamin b1\b", "vitamin_b1"),
    (r"riboflavina|riboflavin|vitamina b2\b|vitamin b2\b", "vitamin_b2"),
    (r"niacina|niacin|vitamina b3\b|vitamin b3\b", "vitamin_b3"),
    (r"pantotenico|pantothenic|vitamina b5\b|vitamin b5\b", "vitamin_b5"),
    (r"vitamina b6\b|vitamin b6\b|piridoxina", "vitamin_b6"),
    (r"biotina|biotin|vitamina b7\b|vitamin b7\b", "vitamin_b7"),
    (r"folico|folato|folic|folate|vitamina b9\b|vitamin b9\b", "vitamin_b9"),
    (r"vitamina b12\b|vitamin b12\b|cobalamina", "vitamin_b12"),
    (r"^vitamina c\b|^vitamin c\b|acido ascorbico", "vitamin_c"),
    (r"^vitamina d\d?\b|^vitamin d\d?\b", "vitamin_d"),
    (r"^vitamina e\b|^vitamin e\b", "vitamin_e"),
    (r"^vitamina k\d?\b|^vitamin k\d?\b", "vitamin_k"),
]
SUPP_FORMS = [(r"softgel|gelatinosa", "softgel"), (r"capsula|capsule", "capsule"), (r"comprimido|tablet|pastilha", "tablet"),
              (r"liquid|liquido|gotas|shot", "liquid"), (r"goma|gummy|gummies|bala", "gummy"), (r"\bpo\b|powder", "powder")]
SUPP_CATEGORIES = [(r"creatin", "creatine"), (r"whey|proteina|protein|caseina|casein|albumina", "protein"),
                   (r"pre[ -]?treino|pre[ -]?workout", "preworkout"), (r"eletrolit|electrolyte|isotonic", "electrolyte"),
                   (r"multivitamin|polivitamin", "multivitamin"), (r"omega|oleo de peixe|fish oil", "omega3"),
                   (r"vitamina|vitamin", "vitamin"), (r"magnesio|magnesium|zinco|zinc|calcio|calcium|ferro|iron", "mineral")]
# Words that make a search look like a supplement: then 'buscar' says to create it from the label
# rather than use something else (2026-12-08: no BCAA in the catalogue, so the model logged a
# "Creatine Powder" in its place)
SUPP_WORDS = {"bcaa", "creatina", "creatine", "whey", "suplemento", "suplementos", "supplement", "glutamina",
              "glutamine", "alanina", "alanine", "cafeina", "caffeine", "capsula", "capsulas", "multivitaminico",
              "vitamina", "vitamin", "omega", "colageno", "collagen", "termogenico", "caseina", "casein",
              "albumina", "hipercalorico", "maltodextrina", "dextrose", "eletrolitos", "inulina", "pretreino",
              "pre-treino", "aminoacidos", "aminoacido", "leucina", "taurina", "arginina", "citrulina", "zma"}


def meal_id(said: Any, slots: list[dict]) -> str | None:
    """The slot id for what the person called the meal, or None."""
    text = _norm(said or "").lower()
    if not text:
        return None
    for s in slots:
        if text in (_norm(s["id"]).lower(), _norm(s.get("name") or "").lower()):
            return s["id"]
    ids = {s["id"] for s in slots} | {DRINKS}
    for pattern, slot in MEAL_WORDS:
        if pattern.search(text) and slot in ids:
            return slot
    return None


def meal_label(slot: str) -> str:
    return f"{slot} ({MEAL_PT[slot]})" if slot in MEAL_PT else slot


def _short(full: Any) -> str:
    full = str(full or "")
    _SEEN[full[:8].lower()] = full
    return full[:8]


def _resolve(ref: Any) -> str | None:
    """A full id from the 8 characters the model was shown (or a longer, even miscopied, version
    of them); a well-formed UUID the tools never showed is passed through."""
    text = str(ref or "").strip().strip("[]").strip().lower()
    if len(text) >= 8 and text[:8] in _SEEN:
        return _SEEN[text[:8]]
    return text if UUID.fullmatch(text) else None


def _food_line(f: dict) -> str:
    kcal = _kcal(f.get("nutrients"))
    basis = f.get("basisUnit") or "g"
    per = "100 g" if basis == "g" else "100 ml" if basis == "ml" else "serving"
    brand = f" ({f['brand']})" if f.get("brand") else ""
    energy = f", {round(kcal)} kcal/{per}" if kcal is not None else ""
    name = str(f.get("name") or "")
    raw = " [RAW/DRY]" if RAW.search(name) and GRAIN.search(name) else ""
    label = " [product label, Open Food Facts]" if f.get("source") == "off" else ""
    if f.get("id"):
        _FOODS[str(f["id"])] = f
    return f"[{_short(f.get('id'))}] {name}{brand}{energy}{_unit_kcal(f, kcal)}{raw}{label}"


def _unit_kcal(f: dict, kcal: float | None) -> str:
    """The catalogue's usual portion with its kcal, computed here: asked "how many calories in a
    pão francês", the model multiplied the kcal per 100 g by a weight it guessed (2026-12-08)."""
    # FNDDS portions come labelled with codes ("62014"): only a label in words says what the portion is
    servings = [s for s in f.get("servings") or [] if isinstance(s, dict) and s.get("unit") == "g"
                and _num(s.get("quantity")) > 0 and re.search(r"[a-zA-Z]", str(s.get("label") or ""))]
    if kcal is None or (f.get("basisUnit") or "g") != "g" or not servings:
        return ""
    s = next((s for s in servings if s.get("id") == f.get("defaultServingId")), servings[0])
    grams = _num(s["quantity"])
    return f"; {s['label']} = {_fmt(round(grams))} g, {round(kcal * grams / 100)} kcal"


def _recipe_weight(r: dict) -> float:
    n = r.get("nutrition") or {}
    return _num(n.get("weightG") or n.get("rawWeightG"))


def _recipe_line(r: dict) -> str:
    full = str(r.get("id") or "")
    _KIND[full], _RECIPES[full] = "recipe", r
    total = (r.get("nutrition") or {}).get("total") or {}
    grams = _recipe_weight(r)
    kcal = _kcal(total)
    size = f"{_fmt(round(grams))} g" if grams else "1 portion"
    return f"[{_short(full)}] saved dish {r.get('name')}: {size}" + (f", {round(kcal)} kcal" if kcal is not None else "")


async def _food(ref: str) -> dict:
    f = _FOODS.get(ref)
    if not f or not isinstance(f.get("nutrients"), dict):
        data = await _on("GET", f"/api/v1/foods/{ref}")
        f = data.get("food") if isinstance(data, dict) and "food" in data else data
        _FOODS[ref] = f
    return f


def _per_grams(f: dict, grams: float) -> dict[str, float] | None:
    """Nutrients in these grams of a food given per 100 g (or 100 ml, taken as grams); None for a
    food given per serving, which has no weight to scale."""
    if (f.get("basisUnit") or "g") not in ("g", "ml"):
        return None
    n = f.get("nutrients") or {}
    return {code: _num(n.get(code)) * grams / 100 for code, _ in MACROS if isinstance(n.get(code), (int, float))}


def _macros(n: dict[str, float]) -> str:
    return ", ".join(f"{_fmt(round(n[code]))} {label}" for code, label in MACROS if code in n)


# ---------------------------------------------------------------- finding a food

# openNutrition lists first the names that start with the first word searched and what the person
# already ate: for "milk chocolate" the chocolate milks came first and "Candies, milk chocolate" was
# 34th (2026-12-07). 'buscar' takes this many and puts the names that fit the words first
SEARCH_PAGE = 50
STOPWORDS = {"a", "ao", "as", "com", "da", "das", "de", "do", "dos", "e", "em", "na", "no", "o", "os",
             "and", "in", "of", "the", "with"}
# The day of each diary entry and supplement intake shown, by full id: 'apagar' checks it afterwards
_ENTRY_DAY: dict[str, str] = {}
# Records that openNutrition marks as wrong (an Open Food Facts label with 5600 kcal/100 g)
OFF_BAD_FLAGS = {"implausible", "energy_inconsistent"}
OFF_TRIES = 3
# What 'buscar' was asked lately, in which conversation, with the first names it found: ajuda_claude's
# text mode needs two in the same conversation (2026-12-08: searches from other chats let it ask
# Claude about "pão francês" without searching)
_SEARCHES: list[tuple[float, str, str, list[str]]] = []
# Saves and removals shown to the person and waiting for their answer, by conversation
_PENDING: dict[str, dict] = {}
CONFIRM_WINDOW_S = 30 * 60


# The same test as pipa-llm-log's is_yes: a message that starts by agreeing, without a correction
YES = re.compile(r"^(sim|s|pode|isso|ok|okay|confirmo|confirma|confirmado|salva|salve|salvar|registra|registre|"
                 r"lanca|lance|cria|crie|criar|beleza|blz|certo|correto|exato|perfeito|manda|bora|claro|positivo|"
                 r"yes|ta bom|ta certo|esta certo|tudo certo)\b")
NOT_YES = re.compile(r"\b(nao|nem|errad\w*|corrig\w*|troca\w*|muda\w*|tira\w*|faltou|falta|menos|mas|porem|espera|"
                     r"inclu\w*|coloca\w*|chama\w*|de novo|outra vez)\b")


def _person_said() -> str | None:
    """The person's own message in this turn; None in nanobot's own turns (reminders, memory)."""
    try:
        from nanobot.agent.tools.context import current_request_context
        ctx = current_request_context()
    except Exception:
        return None
    return None if ctx is None else ctx.original_user_text


def _is_yes(text: str | None) -> bool:
    if not text:
        return False
    text = re.sub(r"^\(por voz;[^)]*\)\s*", "", text.strip())
    text = re.sub(r"[!.?\s]+$", "", text.lower())
    if text in ("👍", "✅"):
        return True
    plain = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()
    return bool(YES.match(plain)) and not NOT_YES.search(plain)


def _turn() -> tuple[str, str]:
    """(conversation, message) being handled, from nanobot's request context; ("", "") outside it."""
    try:
        from nanobot.agent.tools.context import current_request_context
        ctx = current_request_context()
    except Exception:
        ctx = None
    if ctx is None:
        return "", ""
    return (str(ctx.session_key or f"{ctx.channel}:{ctx.chat_id}"),
            str(ctx.turn_id or ctx.message_id or ctx.original_user_text or ""))


def _confirmed(what: str, key: str) -> str:
    """'yes' when this exact change was shown in an earlier message of this conversation and the
    person's message since is a yes; 'again' when it was shown in this same message (they haven't
    answered yet); 'not-yes' when their newer message isn't a plain yes (it stays waiting); 'new'
    otherwise, and it is kept as the one waiting.

    2026-12-08: the 9B model saved 16 g of a strawberry Milka (the first search result) and a
    banana without asking, though SOUL.md says to save only after a yes. The rule is kept here.
    Later that day, asked to add the brand to a food's preview, it sent the same call again
    without it, and a repeat in a later message counted as the yes: it was created (PIPA-48)."""
    session, turn = _turn()
    slot = f"{what}:{session}"
    waiting = _PENDING.get(slot)
    if waiting and waiting["key"] == key and time.time() - waiting["at"] <= CONFIRM_WINDOW_S:
        if turn and waiting["turn"] != turn:
            said = _person_said()
            if not _is_yes(said):
                waiting["turn"] = turn
                waiting["said"] = (said or "").strip()[:160]
                return "not-yes"
            del _PENDING[slot]
            return "yes"
        return "again"
    _PENDING[slot] = {"key": key, "turn": turn, "at": time.time()}
    return "new"


NOT_ANSWERED = ("Still NOT saved: the person hasn't answered since you showed them this. Stop calling tools, "
                "show them the list and wait for their reply.")


def _waiting(answer: str, done: str = "saved") -> str:
    """What the model is told when it repeats a change that isn't confirmed."""
    if answer == "again":
        return NOT_ANSWERED.replace("saved", done)
    return (f"Still NOT {done}: the person's last message is not a plain yes to this preview. If they asked "
            f"for a change, make it and call again with the changed list or rotulo: that shows a new preview. "
            f"Otherwise answer them and wait for their yes. Don't tell them it was {done}.")


def _state_dir() -> Path:
    return Path(os.environ.get("PIPA_STATE_DIR") or "~/.local/state/pipa").expanduser()


def pending_file(session: str) -> Path:
    """Where the preview waiting for this conversation's answer is kept; pipa-llm-log reads it too."""
    return _state_dir() / "pendente" / (hashlib.sha1(session.encode()).hexdigest()[:16] + ".json")


# The first line of a preview, and of a result that ends the wait for an answer
PREVIEW_MARKS = ("NOT SAVED YET", "NOT REMOVED YET", "NOT CREATED YET")
DONE_MARKS = ("Saved to", "Supplements logged", "Nothing new saved", "Removed from", "Created supplement",
              "Created food")


def _remember_preview(args: dict | None, text: str) -> None:
    """Keeps the preview shown, with the exact arguments that would carry it out, for pipa-llm-log:
    when the person's next message is a yes, it shows the model this preview again and requires a
    tool call. 2026-12-08: after "Sim, isso." the model answered "já está registrada" without
    calling the tool; its history had been compacted away after a restart, so the request held
    only the system prompt and the "sim". A result that ends the wait removes the file."""
    session = _turn()[0]
    if not session:
        return
    path = pending_file(session)
    try:
        if args is None:
            path.unlink(missing_ok=True)
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"session": session, "tool": "diario", "args": args, "preview": text,
                                   "at": time.time()}, ensure_ascii=False))
        tmp.replace(path)
    except OSError:
        pass


def _words(text: Any) -> list[str]:
    return re.findall(r"[a-z0-9%]+", _norm(str(text or "")).lower())


def _has(word: str, words: list[str]) -> bool:
    return any(w in (word, word + "s", word + "es") or word == w + "s" for w in words)


def _match(term: str, f: dict) -> tuple[int, int, int, int]:
    """How well a name fits the words searched, higher first: it has all of them; one part of the name
    (between commas) is exactly them, the fewer other words the better ("Candies, milk chocolate");
    they come in that order inside one part ("SYMPHONY Milk Chocolate Bar", not "Chocolate milk")."""
    want = [w for w in _words(term) if w not in STOPWORDS] or _words(term)
    name = str(f.get("name") or "")
    words = _words(name) + _words(f.get("brand"))
    if not want or not all(_has(w, words) for w in want):
        return (0, 0, 0, 0)
    if len(want) == 1:
        return (1, 0, 0, 0)
    parts = [[w for w in _words(p) if w not in STOPWORDS] for p in name.split(",")]
    exact = any(p == want for p in parts)
    in_order = any(p[i:i + len(want)] == want for p in parts for i in range(len(p)))
    return (1, int(exact), -len(_words(name)) if exact else 0, int(in_order))


async def catalogue(term: str) -> tuple[list[dict], bool]:
    """The catalogue's foods for a term, the best fits first, and whether one has all the words."""
    found = await _on("GET", "/api/v1/foods", params={"q": term, "pageSize": SEARCH_PAGE})
    foods = found.get("items") or found.get("foods") or (found if isinstance(found, list) else [])
    foods = [f for f in foods if not OFF_BAD_FLAGS & set(f.get("qualityFlags") or [])]
    ranked = sorted(enumerate(foods), key=lambda t: (_match(term, t[1]), -t[0]), reverse=True)
    foods = [f for _, f in ranked]
    return foods, bool(foods) and _match(term, foods[0])[0] == 1


async def search_off(term: str) -> tuple[list[dict], str]:
    """Open Food Facts' packaged products for a term, through openNutrition, which keeps them in its
    catalogue: they get ids, and the app calculates from their label. Or what went wrong."""
    problem = ""
    for attempt in range(OFF_TRIES):
        try:
            data = await _on("POST", "/api/v1/foods/external-search", body={"provider": "off", "q": term[:120]},
                             timeout=45)
        except HealthError as e:
            problem = str(e)
            # Open Food Facts' search is often busy (503) for a moment; anything else won't pass by retrying
            if not re.search(r"answered 5\d\d", problem):
                break
            await asyncio.sleep(2 * (attempt + 1))
            continue
        except httpx.HTTPError as e:
            problem = f"couldn't reach openNutrition ({e.__class__.__name__})"
            break
        return [f for f in data.get("items") or [] if not OFF_BAD_FLAGS & set(f.get("qualityFlags") or [])], ""
    return [], problem


# When a meal was eaten or a dose taken, if the person said it (PIPA-50: whey at breakfast and again in
# the afternoon, and PiPA couldn't tell the second from a repeat). openNutrition keeps no time for a
# diary entry, so 'adicionar' writes it at the start of the entry's note ("às 15:30"); a supplement
# dose has a real takenAt.
_LOCAL_TZ = ["UTC"]
TIME_NOTE = re.compile(r"^\s*(?:as\s+)?(\d{1,2})[:h](\d{2})\b")


def parse_time(value: Any) -> tuple[str | None, str]:
    """'HH:MM' from the hora the model sent ('15:30', '15h30', '15h', '9'), or what's wrong. Not
    'agora': 2026-12-08, the first evening with hora, the model sent 'agora' for doses the person
    took at breakfast without saying a time, and as it became the minute of each call, every yes
    met a new preview and PiPA asked again and again."""
    text = _norm(str(value or "")).lower()
    if not text:
        return None, ""
    m = re.fullmatch(r"(?:as\s*)?(\d{1,2})(?:\s*[:h]\s*(\d{2})?)?\s*h?", text)
    if not m or int(m[1]) > 23 or int(m[2] or 0) > 59:
        return None, (f"hora '{value}' isn't a time the person said. Give it as HH:MM (24 h), e.g. 15:30, only "
                      "when they said when; otherwise leave hora out and send the same itens again.")
    return f"{int(m[1]):02d}:{int(m[2] or 0):02d}", ""


def _entry_time(e: dict) -> str | None:
    """The time 'adicionar' wrote in a diary entry's note, as HH:MM."""
    m = TIME_NOTE.match(_norm(e.get("note") or "").lower())
    return f"{int(m[1]):02d}:{m[2]}" if m else None


def _intake_time(i: dict) -> str | None:
    """When a dose was taken, as local HH:MM, if someone said it: 'adicionar' writes it in the notes
    too, or the app set a takenAt of its own. Otherwise openNutrition sets takenAt to the moment it
    was logged, within a millisecond of createdAt, which can be hours after it was taken."""
    m = TIME_NOTE.match(_norm(i.get("notes") or "").lower())
    if m:
        return f"{int(m[1]):02d}:{m[2]}"
    try:
        taken = datetime.fromisoformat(str(i.get("takenAt")).replace("Z", "+00:00"))
        created = datetime.fromisoformat(str(i.get("createdAt")).replace("Z", "+00:00"))
    except ValueError:
        return None
    if abs((taken - created).total_seconds()) < 1:
        return None
    return taken.astimezone(ZoneInfo(_LOCAL_TZ[0])).strftime("%H:%M")


def _taken_at(day: date, hhmm: str) -> str:
    """takenAt for a dose taken at HH:MM local on that day, with its UTC offset."""
    h, m = (int(x) for x in hhmm.split(":"))
    return datetime(day.year, day.month, day.day, h, m, tzinfo=ZoneInfo(_LOCAL_TZ[0])).isoformat()


def _at(hhmm: str | None) -> str:
    return f" at {hhmm}" if hhmm else ""


def _entry_line(e: dict) -> str:
    kcal = _kcal(e.get("nutrients"))
    amount = _fmt(_num(e.get("amount")))
    unit = e.get("unit") or ""
    unit = "porção" if unit.startswith("serving") else unit
    est = " (estimated)" if e.get("estimated") else ""
    text = (f"{e.get('name')} {amount} {unit}" + (f", {round(kcal)} kcal" if kcal is not None else "") + est
            + (f", at {_entry_time(e)}" if _entry_time(e) else ""))
    _ENTRY_TEXT[str(e.get("id"))] = text
    return f"[{_short(e.get('id'))}] {text}"


def _supp_nutrients(s: dict) -> dict[str, float]:
    """Nutrients in one serving, as the app counts them (a nutrient declared twice: the larger)."""
    best: dict[str, float] = {}
    for i in s.get("ingredients") or []:
        code, amount = i.get("nutrientCode"), i.get("elementalAmount")
        if code and isinstance(amount, (int, float)):
            best[code] = max(best.get(code, 0.0), float(amount))
    return best


def _serving(s: dict) -> str:
    text = f"{_fmt(_num(s.get('servingQuantity')))} {s.get('servingUnit') or 'serving'}"
    grams = _num(s.get("servingWeightG"))
    return text + (f" = {_fmt(grams)} g" if grams and s.get("servingUnit") != "g" else "")


def _supp_line(s: dict) -> str:
    full = str(s.get("id") or "")
    _KIND[full], _SUPP[full] = "supplement", s
    n = _supp_nutrients(s)
    per = ", ".join(f"{_fmt(round(n[code], 1))} {label}" for code, label in SUPP_SHOWN if code in n)
    facts = (f": {per} per serving" if per else ": only vitamins or minerals, no energy or macros" if n
             else ": no nutrition facts yet, so it adds nothing to the totals")
    brand = f" ({s['brand']})" if s.get("brand") else ""
    return f"[{_short(full)}] supplement {s.get('name')}{brand}, 1 serving = {_serving(s)}{facts}"


def _intake_line(i: dict) -> str:
    snap = i.get("snapshot") or {}
    servings = _num(i.get("servings"))
    grams = _num(snap.get("servingWeightG"))
    if grams:
        amount = f"{_fmt(round(servings * grams, 1))} g ({_fmt(servings)} serving{'' if servings == 1 else 's'})"
    else:
        amount = f"{_fmt(servings)} × {_fmt(_num(snap.get('servingQuantity')))} {snap.get('servingUnit') or 'serving'}"
    kcal = _kcal(i.get("nutrients"))
    text = f"{snap.get('name')} {amount}" + (f", {round(kcal)} kcal" if kcal else "")
    if _intake_time(i):
        text += f", at {_intake_time(i)}"
    if i.get("countsTowardTotals") is False:
        text += " (not counted in the totals)"
    full = str(i.get("id"))
    _ENTRY_TEXT[full], _KIND[full] = text, "intake"
    return f"[{_short(full)}] {text}"


def _fresh(row: dict, minutes: int) -> bool:
    try:
        created = datetime.fromisoformat(str(row.get("createdAt")).replace("Z", "+00:00"))
    except ValueError:
        return False
    return created >= datetime.now(timezone.utc) - timedelta(minutes=minutes)


def _repeats(when: str | None, at: str | None, row: dict, minutes: int) -> bool:
    """Whether a new item at time `at` would repeat a saved one with the same food and amount. Both
    with a time: only at the same time; one at another time is another serving (PIPA-50). Otherwise
    when it was saved in the last minutes: sending the same list again, after an error or a retry,
    must not save it twice."""
    if when and at:
        return when == at
    return _fresh(row, minutes)


def _recent_twins(entries: list[dict], slot: str, at: str | None = None,
                  minutes: int = 20) -> set[tuple[str, float]]:
    """(food, grams) already saved to this meal that a new one at `at` would repeat."""
    twins = set()
    for e in entries:
        if e.get("mealSlot") == slot and _repeats(_entry_time(e), at, e, minutes):
            amount = round(_num(e.get("amount")), 1)
            for key in (e.get("foodId"), e.get("recipeId"), f"name:{_norm(e.get('name') or '')}"):
                if key:
                    twins.add((str(key), amount))
    return twins


def _recent_doses(intakes: list[dict], at: str | None = None, minutes: int = 20) -> set[tuple[str, float]]:
    """(supplement, servings) logged already that a new dose at `at` would repeat, the same way."""
    return {(str(i["supplementId"]), round(_num(i.get("servings")), 3)) for i in intakes
            if i.get("supplementId") and _repeats(_intake_time(i), at, i, minutes)}


GENERIC_WORDS = STOPWORDS | {"sem", "zero", "light", "diet", "integral", "natural", "tipo", "sabor",
                             "original", "tradicional", "fresh", "raw", "cru", "crua", "cozido", "cozida"}


def _head(name: Any) -> str:
    """The first meaningful word of a name ("whey" in "Whey Protein 80%" and in "Whey Growth"), singular."""
    for w in _words(name):
        if len(w) >= 3 and w not in GENERIC_WORDS and not w[0].isdigit():
            return w[:-1] if len(w) > 4 and w.endswith("s") else w
    return ""


def _media_dir() -> Path:
    try:
        from nanobot.config.paths import get_media_dir
        return Path(get_media_dir()).resolve()
    except Exception:
        return (Path.home() / ".nanobot" / "media").resolve()


def _photo(raw: str) -> Path | str:
    raw = raw.strip().removeprefix("[image:").removesuffix("]").strip()
    try:
        path = Path(raw).expanduser().resolve(strict=True)
    except (OSError, RuntimeError):
        return f"There's no file at {raw}. Use the path from the message's [image: ...] exactly."
    if not path.is_relative_to(_media_dir()):
        return "Only images the person sent in this chat can be used (nanobot's media folder)."
    # 2026-12-07: PiPA sent a voice message's .ogg here, and openNutrition answered 415
    if path.suffix.lower() in AUDIO_SUFFIXES:
        return ("That is a voice message, not a photo: what it says is already in the message as "
                "[transcription: ...]. Work from that text; there is no photo to analyse.")
    if path.suffix.lower() not in IMAGE_SUFFIXES:
        return "That isn't a photo (jpg, png, webp, heic): only photos can be analysed."
    if not path.is_file() or path.stat().st_size > MAX_PHOTO_BYTES:
        return "That isn't an image file of up to 20 MB."
    return path


async def analyse_photo(path: Path) -> dict:
    data = await _on("POST", "/api/v1/ai/analyze", files={"photo": (path.name, path.read_bytes(), "image/jpeg")},
                     timeout=ANALYSIS_WAIT_S)
    analysis = data.get("analysis") or {}
    deadline = time.time() + ANALYSIS_WAIT_S
    while analysis.get("status") == "pending" and time.time() < deadline:
        await asyncio.sleep(3)
        analysis = (await _on("GET", f"/api/v1/ai/analyses/{analysis['id']}")).get("analysis") or analysis
    return analysis


def describe_analysis(a: dict) -> str:
    status = a.get("status")
    if status == "pending":
        return f"The analysis {a.get('id')} is still running; ask again in a minute."
    if status != "done":
        return f"The analysis failed: {a.get('error') or status}."
    result = a.get("result") or {}
    if not result.get("isFood"):
        return "openNutrition says the photo shows no food."
    lines = [f"Analysis [{_short(a.get('id'))}] (model {a.get('model')}). Foods it sees, each with catalogue "
             "matches (id in brackets; the first is the best guess):"]
    for i, c in enumerate(result.get("candidates") or [], 1):
        grams = c.get("estimatedGrams")
        name = c.get("label") or c.get("name")
        portion = f", {c['portionDescription']}" if c.get("portionDescription") else ""
        lines.append(f"{i}. {name} ({c.get('name')}): ~{_fmt(grams) if grams else '?'} g{portion}, "
                     f"confidence {c.get('confidence')}")
        matches = c.get("matches") or []
        if matches:
            for m in matches[:3]:
                lines.append(f"   - {_food_line(m)}")
        else:
            lines.append("   - nothing in the catalogue: search with diario(acao='buscar') or leave it out")
    if result.get("uncertainties"):
        lines.append("Uncertain: " + "; ".join(result["uncertainties"]))
    lines.append("Nothing is saved yet. Show the person the foods and grams, fix what they correct, and "
                 "only after they agree save with diario(acao='adicionar', analise_id=..., itens=[...]), all foods in "
                 "one call, with the 8-character ids in brackets. Never save a RAW/DRY item (a dry grain, legume or "
                 "pasta) for a cooked one: it counts 2-3x the energy; search for the cooked one "
                 "(diario(acao='buscar'), e.g. 'rice brown cooked').")
    return "\n".join(lines)


# ---------------------------------------------------------------- Claude, the fallback

# Photos refeicao_foto analysed, by path: when, whether the local model struggled, and what it said
_ANALYSED: dict[str, dict] = {}


def _struggled(a: dict) -> bool:
    """The local analysis failed, saw no food, or wasn't sure of a part or found nothing for it."""
    result = a.get("result") or {}
    candidates = result.get("candidates") or []
    if a.get("status") != "done" or not result.get("isFood") or not candidates:
        return True
    return any(c.get("confidence") == "low" or not c.get("matches") for c in candidates)


def claude_ready() -> bool:
    return bool(os.environ.get("ANTHROPIC_API_KEY"))


def _claude_log() -> Path:
    return _state_dir() / "claude-calls.jsonl"


def claude_calls_on(day: date) -> int:
    try:
        lines = _claude_log().read_text().splitlines()
    except OSError:
        return 0
    return sum(1 for line in lines if f'"day": "{day.isoformat()}"' in line)


def _image_block(path: Path) -> dict:
    from PIL import Image  # nanobot depends on Pillow

    with Image.open(path) as im:
        im = im.convert("RGB")
        im.thumbnail((CLAUDE_IMAGE_SIDE, CLAUDE_IMAGE_SIDE))
        buf = io.BytesIO()
        im.save(buf, "JPEG", quality=85)
    return {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg",
                                        "data": base64.standard_b64encode(buf.getvalue()).decode()}}


async def ask_claude(images: list[Path], text: str, why: str, *, system: str = CLAUDE_SYSTEM,
                     schema: dict = CLAUDE_SCHEMA, effort: str = "medium") -> tuple[dict | None, str, dict]:
    """Claude's answer as the schema asks: (the answer, or None with the reason in the text; a log row)."""
    import anthropic  # nanobot depends on it

    model = os.environ.get("PIPA_CLAUDE_MODEL") or CLAUDE_MODEL
    row: dict[str, Any] = {"model": model, "why": why[:300], "images": len(images)}
    client = anthropic.AsyncAnthropic(timeout=120.0, max_retries=1)
    try:
        response = await client.beta.messages.create(
            model=model, max_tokens=16000, system=system,
            betas=["server-side-fallback-2026-07-01"], fallbacks="default",
            output_config={"effort": effort, "format": {"type": "json_schema", "schema": schema}},
            messages=[{"role": "user", "content": [_image_block(p) for p in images] + [{"type": "text", "text": text}]}])
    except anthropic.AuthenticationError:
        return None, "Anthropic refused the API key (ANTHROPIC_API_KEY).", {**row, "error": "auth"}
    except anthropic.RateLimitError:
        return None, "Anthropic's rate limit; try again in a few minutes.", {**row, "error": "rate_limit"}
    except anthropic.APIStatusError as e:
        return None, f"Anthropic answered {e.status_code}: {e.message[:200]}", {**row, "error": e.status_code}
    except anthropic.APITimeoutError:
        return None, "Claude took longer than 2 minutes.", {**row, "error": "timeout"}
    except anthropic.APIConnectionError:
        return None, "Couldn't reach Anthropic's API.", {**row, "error": "connection"}
    usage = response.usage
    row.update(served_by=response.model, stop=response.stop_reason, input_tokens=usage.input_tokens,
               output_tokens=usage.output_tokens, request_id=getattr(response, "_request_id", None))
    price = CLAUDE_PRICES.get(response.model) or CLAUDE_PRICES.get(model)
    if price:
        row["usd"] = round((usage.input_tokens * price[0] + usage.output_tokens * price[1]) / 1e6, 4)
    if response.stop_reason == "refusal":
        return None, "Claude declined to answer.", row
    if response.stop_reason == "max_tokens":
        return None, "Claude's answer was cut off.", row
    try:
        answer = json.loads(next(b.text for b in response.content if b.type == "text"))
    except (StopIteration, ValueError):
        return None, "Claude's answer wasn't readable.", {**row, "error": "parse"}
    return answer, "", row


def describe_claude(answer: dict, model: str) -> str:
    if not answer.get("identificado") or not answer.get("partes"):
        lines = [f"Claude ({model}) couldn't tell what the meal is either."]
    else:
        lines = [f"Claude ({model}) sees: {answer.get('prato')}. Parts, with a catalogue search term each "
                 "(Claude gives no calories):"]
        for i, p in enumerate(answer["partes"], 1):
            lines.append(f"{i}. {p.get('nome')}: ~{_fmt(round(_num(p.get('gramas'))))} g, {p.get('preparo')}, "
                         f"confidence {p.get('confianca')}; search '{p.get('termo_busca')}'")
    if answer.get("incertezas"):
        lines.append("Uncertain: " + "; ".join(answer["incertezas"]))
    if answer.get("perguntas"):
        lines.append("Ask the person: " + " / ".join(answer["perguntas"]))
    lines.append("Tell the person you asked Claude. Next: diario(acao='buscar') with each term, "
                 "diario(acao='calcular') with the ids and grams, show the total, and save only after their yes.")
    return "\n".join(lines)


async def find_with_claude(answer: dict) -> list[str]:
    """The diary's search for the terms Claude gave: the catalogue for each generic term, and the
    product's label (the catalogue first, then Open Food Facts)."""
    lines = []
    for term in [t for t in answer.get("termos_catalogo") or [] if str(t).strip()][:3]:
        foods, _ = await catalogue(term)
        lines += [f"Catalogue, '{term}':"] + ([f"- {_food_line(f)}" for f in foods[:3]] or ["- nothing"])
    label = str(answer.get("termo_rotulo") or "").strip()
    if label:
        foods, every = await catalogue(label)
        problem = ""
        if not every:
            foods, problem = await search_off(label)
        lines.append(f"Product label, '{label}':")
        lines += [f"- {_food_line(f)}" for f in foods[:4]] or [
            f"- Open Food Facts didn't answer ({problem})" if problem else "- not in Open Food Facts"]
    return lines


def describe_claude_text(answer: dict, model: str, found: list[str]) -> str:
    if not answer.get("identificado"):
        lines = [f"Claude ({model}) couldn't tell what this food is either."]
    else:
        lines = [f"Claude ({model}) says it is: {answer.get('alimento')} (Claude gives no calories). The diary "
                 "found, for the terms it gave:"] + found
    if answer.get("incertezas"):
        lines.append("Uncertain: " + "; ".join(answer["incertezas"]))
    if answer.get("perguntas"):
        lines.append("Ask the person: " + " / ".join(answer["perguntas"]))
    lines.append("Tell the person you asked Claude. Propose the item that is what they ate (the label of the brand "
                 "they named before a generic food), with its kcal for their grams (diario(acao='calcular')), and "
                 "save only after their yes. If none fits, say so: they can scan the barcode in openNutrition's app.")
    return "\n".join(lines)


async def meal_slots() -> list[dict]:
    me = await _on("GET", "/api/v1/me")
    user = me.get("user") if isinstance(me, dict) and "user" in me else me
    slots = ((user or {}).get("settings") or {}).get("mealSlots") or []
    return [s for s in slots if isinstance(s, dict) and s.get("id")]


# ---------------------------------------------------------------- tools

class _HealthTool(Tool):
    def __init__(self, timezone: str = "UTC"):
        self._timezone = timezone
        _LOCAL_TZ[0] = timezone

    @classmethod
    def create(cls, ctx: Any) -> "_HealthTool":
        return cls(getattr(ctx, "timezone", None) or "UTC")

    def now(self) -> datetime:
        return datetime.now(ZoneInfo(self._timezone))

    def day(self, value: str | None) -> date:
        if not value:
            return self.now().date()
        try:
            return date.fromisoformat(str(value).strip()[:10])
        except ValueError:
            raise HealthError(f"'{value}' isn't a date: use YYYY-MM-DD")


class MeasurementsTool(_HealthTool):
    @classmethod
    def enabled(cls, ctx: Any) -> bool:
        return sheet_ready() or opengym_ready()

    @property
    def name(self) -> str:
        return "medidas"

    @property
    def description(self) -> str:
        return ("The person's weigh-ins and body composition (from their scale, often a photo of its screen). "
                "acao='registrar' writes a day's values to their spreadsheet and the weight to openGym: give only "
                "the values you have; values of the same day go to the same row (a scale shows one value per "
                "screen, so several photos fill one day). acao='ver' lists the last days. acao='apagar' removes a "
                "day (onde: 'ambos', 'planilha' or 'opengym'), to undo a mistake. Before 'registrar' or 'apagar', "
                "tell the person exactly what will be written or removed and wait for their yes. Read a scale's "
                "digits by looking at the photo, never with OCR. Ignore a scale's history line (e.g. '7 days "
                "120.7'): it is an old value.")

    @property
    def parameters(self) -> dict[str, Any]:
        num = {"type": "number"}
        return {"type": "object", "properties": {
            "acao": {"type": "string", "enum": ["registrar", "ver", "apagar"]},
            "data": {"type": "string", "description": "YYYY-MM-DD; default today"},
            "hora": {"type": "string", "description": "HH:MM of the weigh-in; default now"},
            "peso_kg": {**num, "description": "body weight in kg"},
            "gordura_pct": {**num, "description": "body fat, in % (e.g. 33.8)"},
            "imc": {**num, "description": "BMI"},
            "musculo_pct": {**num, "description": "skeletal muscle, in % (e.g. 31.0)"},
            "tmb_kcal": {**num, "description": "resting metabolism (RM), kcal"},
            "gordura_visceral": {**num, "description": "visceral fat level"},
            "idade_corporal": {**num, "description": "body age, years"},
            "equipamento": {"type": "string", "description": "default 'Balança' (the home scale)"},
            "dias": {"type": "integer", "description": "for 'ver': how many days back, default 14"},
            "onde": {"type": "string", "enum": ["ambos", "planilha", "opengym"], "description": "for 'apagar'"},
        }, "required": ["acao"]}

    async def execute(self, acao: str, data: str | None = None, hora: str | None = None, dias: int = 14,
                      onde: str = "ambos", equipamento: str | None = None, **values: Any) -> str:
        try:
            day = self.day(data)
            if acao == "ver":
                parts = []
                if sheet_ready():
                    parts.append(await sheet_recent(max(1, min(int(dias or 14), 400)), self.now().date()))
                if opengym_ready():
                    parts.append(await opengym_recent(max(1, min(int(dias or 14), 400)), self.now().date()))
                return "\n\n".join(parts)
            if acao == "apagar":
                out = []
                if onde in ("ambos", "planilha") and sheet_ready():
                    out.append(await sheet_remove(day))
                if onde in ("ambos", "opengym") and opengym_ready():
                    d = day.isoformat()

                    def drop(state: dict) -> bool:
                        days = state.get("bodyweight") or []
                        state["bodyweight"] = [b for b in days if not (isinstance(b, dict) and b.get("d") == d)]
                        return len(state["bodyweight"]) != len(days)

                    gone = await opengym_change(drop)
                    out.append(f"openGym: the weigh-ins of {d} {'removed' if gone else 'were not there'}.")
                return "\n".join(out) or "Nothing configured to remove from."
            if acao != "registrar":
                return "acao must be 'registrar', 'ver' or 'apagar'."
            given = {f: values[f] for f in VALUE_FIELDS if f != "equipamento" and values.get(f) not in (None, "")}
            if not given:
                return "No value given: pass at least one of peso_kg, gordura_pct, imc, musculo_pct, ..."
            if "peso_kg" in given and not (20 <= _num(given["peso_kg"]) <= 400):
                return f"{given['peso_kg']} kg doesn't look like a body weight; check the photo."
            out = []
            if sheet_ready():
                row = dict(given)
                row["equipamento"] = equipamento or "Balança"
                out.append(await sheet_write(day, row))
            if opengym_ready() and "peso_kg" in given:
                at = _clean_time(hora) or (self.now().strftime("%H:%M") if day == self.now().date() else None)
                now_ms = int(time.time() * 1000)
                w = await opengym_change(lambda s: add_weigh_in(s, day.isoformat(), at, _num(given["peso_kg"]), now_ms))
                out.append(f"openGym: weigh-in {_fmt(w)} on {day.isoformat()}" + (f" at {at}" if at else "")
                           + " (openNutrition imports it from openGym).")
            return "\n".join(out)
        except HealthError as e:
            return f"Couldn't do it: {e}."
        except httpx.HTTPError as e:
            return f"Couldn't reach the service: {e.__class__.__name__}."


class MealPhotoTool(_HealthTool):
    @classmethod
    def enabled(cls, ctx: Any) -> bool:
        return nutrition_ready()

    @property
    def name(self) -> str:
        return "refeicao_foto"

    @property
    def description(self) -> str:
        return ("Sends a photo of food the person sent to openNutrition's meal analysis, which names the foods, "
                "estimates grams and matches them to its food catalogue. Use it when they want to log a meal from a "
                "photo. It saves nothing: show them the result and save with diario(acao='adicionar') once they "
                "agree. Pass the path exactly as the message shows it in [image: <path>]. Takes up to a minute.")

    @property
    def parameters(self) -> dict[str, Any]:
        return {"type": "object", "properties": {
            "caminho": {"type": "string", "description": "The image's path from the message's [image: <path>]"},
        }, "required": ["caminho"]}

    async def execute(self, caminho: str, **kwargs: Any) -> str:
        path = _photo(caminho)
        if isinstance(path, str):
            return path
        try:
            analysis = await analyse_photo(path)
        except (HealthError, httpx.HTTPError) as e:
            text = (f"Couldn't analyse it: {e}." if isinstance(e, HealthError)
                    else f"Couldn't reach openNutrition: {e.__class__.__name__}.")
            _ANALYSED[str(path)] = {"at": time.time(), "struggled": True, "text": text}
            return text + (" If it still fails, ajuda_claude can look at the photo." if claude_ready() else "")
        text = describe_analysis(analysis)
        struggled = _struggled(analysis)
        _ANALYSED[str(path)] = {"at": time.time(), "struggled": struggled, "text": text}
        if struggled and claude_ready():
            text += ("\nThe local model wasn't sure of this meal: if the person can't settle it, ajuda_claude can "
                     "look at the photo.")
        return text


async def supplements_for(termo: str) -> list[dict]:
    """Supplements for a search: the whole term, then each of its words when nothing has them all
    (2026-12-08: 'BCAA-10-1-1' found nothing). The person's own come first, then those sharing more
    of the words."""
    found: dict[str, dict] = {}
    for s in (await _on("GET", "/api/v1/supplements", params={"q": termo, "pageSize": 5})).get("items") or []:
        found[str(s.get("id"))] = s
    if not any(_match(termo, s)[0] for s in found.values()):
        for w in dict.fromkeys(w for w in _words(termo) if len(w) >= 3 and not w.isdigit() and w not in STOPWORDS):
            for s in (await _on("GET", "/api/v1/supplements", params={"q": w, "pageSize": 5})).get("items") or []:
                found.setdefault(str(s.get("id")), s)
    want = set(_words(termo))

    def rank(s: dict) -> tuple[bool, int]:
        return bool(s.get("ownerId")), len(want & set(_words(s.get("name")) + _words(s.get("brand"))))

    return sorted(found.values(), key=rank, reverse=True)[:6]


def _label_row(row: Any) -> tuple[dict | None, str]:
    """One row of a nutrition table as an openNutrition ingredient, or None and why not."""
    if not isinstance(row, dict):
        return None, f"{row!r} isn't a row (give nome, quantidade, unidade)"
    name = str(row.get("nome") or "").strip()
    unit = str(row.get("unidade") or "").strip().lower().replace("μg", "mcg").replace("µg", "mcg")
    try:
        amount = float(row.get("quantidade"))
    except (TypeError, ValueError):
        return None, f"{name or row!r}: no number"
    if not name or amount < 0:
        return None, f"{name or row!r}: needs a name and a number"
    key = _norm(re.sub(r"\(.*?\)", " ", name)).lower().strip()
    key_full = _norm(name).lower()
    code = next((c for pattern, c in LABEL_ROWS if re.search(pattern, key) or re.search(pattern, key_full)), "")
    if code == "energy":
        if unit in ("kj",):
            return None, f"{name}: give the kcal number of the label, not kJ"
        unit = "kcal"
    elif code and unit not in ("g", "mg", "mcg"):
        return None, f"{name}: the unit must be g, mg or mcg (it was {unit or 'empty'})"
    if code:
        return {"name": name, "amount": amount, "unit": unit, "amountBasis": "nutrient", "nutrientCode": code}, ""
    return {"name": name, "amount": amount, "unit": unit or None, "amountBasis": "ingredient"}, ""


def supplement_body(rotulo: Any) -> tuple[dict | None, str]:
    """The openNutrition supplement for a label the model transcribed, or None and what is wrong."""
    if not isinstance(rotulo, dict):
        return None, "Give rotulo: {nome, marca, forma, porcao_quantidade, porcao_unidade, linhas: [...]}."
    name = str(rotulo.get("nome") or "").strip()[:200]
    quantity, unit = _num(rotulo.get("porcao_quantidade")), str(rotulo.get("porcao_unidade") or "").strip()
    rows = rotulo.get("linhas") or []
    problems = [p for p, ok in ((["nome"], name), (["porcao_quantidade"], quantity > 0), (["porcao_unidade"], unit),
                                (["linhas"], isinstance(rows, list) and rows)) if not ok]
    if problems:
        return None, "Missing in rotulo: " + ", ".join(p[0] for p in problems) + "."
    ingredients, bad = [], []
    for row in rows:
        ing, why = _label_row(row)
        if ing:
            ingredients.append(ing)
        else:
            bad.append(why)
    if bad:
        return None, "Fix these rows of rotulo.linhas: " + "; ".join(bad) + "."
    if not any(i.get("nutrientCode") == "energy" for i in ingredients):
        return None, ("No energy row: copy the label's 'Valor energético' in kcal (0 if the label says it has none). "
                      "If the photo doesn't show it, ask the person.")
    unit_key = _norm(unit).lower()
    grams = _num(rotulo.get("porcao_gramas")) or (quantity if unit_key in ("g", "gramas", "grama") else 0)
    text = _norm(f"{name} {rotulo.get('brand') or rotulo.get('marca') or ''}").lower()
    form_said = _norm(str(rotulo.get("forma") or "")).lower()
    form = next((f for pattern, f in SUPP_FORMS if re.search(pattern, form_said or unit_key)), None)
    form = form or ("powder" if grams and unit_key in ("g", "gramas", "scoop", "dosador", "dosadores") else "other")
    category = next((c for pattern, c in SUPP_CATEGORIES if re.search(pattern, text)), "other")
    body = {"name": name, "brand": (str(rotulo.get("marca") or "").strip()[:120] or None), "category": category,
            "form": form, "servingQuantity": quantity, "servingUnit": "g" if unit_key in ("g", "gramas", "grama")
            else unit[:20], "servingWeightG": grams or None, "ingredients": ingredients}
    per = _num(rotulo.get("porcoes_por_embalagem"))
    if per > 0:
        body["servingsPerContainer"] = per
    return body, ""


# What openNutrition keeps of a food (what its own "new food" form sends), per 100 g or 100 ml, in the
# unit it stores; a label's other rows (calcium, polyols...) are shown in the preview and not stored
FOOD_KEPT = {"energy": "kcal", "protein": "g", "carbohydrate": "g", "sugars": "g", "fat": "g",
             "saturated_fat": "g", "fibre": "g", "sodium": "mg"}
FOOD_SHOWN = [("energy", "kcal"), ("protein", "g protein"), ("carbohydrate", "g carbs"), ("sugars", "g sugars"),
              ("fat", "g fat"), ("saturated_fat", "g saturated fat"), ("fibre", "g fibre"), ("sodium", "mg sodium")]
_IN_GRAMS = {"g": 1.0, "mg": 0.001, "mcg": 0.000001}
_G_OR_ML = ("g", "grama", "gramas", "ml", "mililitro", "mililitros")


def food_body(rotulo: Any) -> tuple[dict | None, str, list[str]]:
    """The openNutrition food for a label the model transcribed, or None and what is wrong; also the
    label's rows openNutrition doesn't keep (2026-12-08: a yogurt and a granola Gabriel eats often)."""
    if not isinstance(rotulo, dict):
        return None, ("Give rotulo: {nome, marca, porcao_nome, porcao_quantidade, porcao_unidade, porcao_gramas, "
                      "valores_por, linhas: [...]}."), []
    name = str(rotulo.get("nome") or "").strip()[:200]
    unit = _norm(str(rotulo.get("porcao_unidade") or "")).lower().strip()
    quantity = _num(rotulo.get("porcao_quantidade"))
    basis = "ml" if unit in ("ml", "mililitro", "mililitros") else "g"
    weight = _num(rotulo.get("porcao_gramas")) or (quantity if unit in _G_OR_ML else 0)
    # 2026-12-08: with a yes/no "por_100" the 9B model left it out and per-100 g values were divided by
    # the serving; naming the column is a choice it has to make
    column = _norm(str(rotulo.get("valores_por") or "")).lower().replace(" ", "")
    per_100 = column in ("100g", "100ml", "100") or rotulo.get("por_100") is True
    rows = rotulo.get("linhas") or []
    missing = [k for k, ok in (("nome", name), ("linhas", isinstance(rows, list) and rows),
                               ("porcao_gramas (what one serving weighs on the label)", weight > 0)) if not ok]
    if missing:
        return None, "Missing in rotulo: " + ", ".join(missing) + ".", []
    if not per_100 and column not in ("porcao", "porcoes", "serving"):
        return None, ("Say which column of the label linhas come from: valores_por='100 g' (the 100 g or 100 ml "
                      "column) or 'porção' (one serving). Brazilian labels print both; copy the 100 g one."), []
    nutrients: dict[str, float] = {}
    other, bad = [], []
    for row in rows:
        ing, why = _label_row(row)
        if not ing:
            bad.append(why)
            continue
        code = ing.get("nutrientCode")
        if code not in FOOD_KEPT:
            other.append(f"{ing['name']} {_fmt(ing['amount'])} {ing.get('unit') or ''}".strip())
            continue
        if code in nutrients:  # the first row for it, as printed
            continue
        amount, got = ing["amount"], ing.get("unit") or ""
        if code == "energy":
            value = amount
        elif got in _IN_GRAMS:
            value = amount * _IN_GRAMS[got] * (1000 if code == "sodium" else 1)
        else:
            bad.append(f"{ing['name']}: the unit must be g, mg or mcg")
            continue
        nutrients[code] = value if per_100 else value * 100 / weight
    if bad:
        return None, "Fix these rows of rotulo.linhas: " + "; ".join(bad) + ".", []
    if "energy" not in nutrients:
        return None, ("No energy row: copy the label's 'Valor energético' in kcal. If the photo doesn't show it, "
                      "ask the person."), []
    serving = (str(rotulo.get("porcao_nome") or "").strip()[:60]
               or f"{_fmt(quantity or weight)} {str(rotulo.get('porcao_unidade') or basis).strip()}")
    body = {"name": name, "brand": str(rotulo.get("marca") or "").strip()[:120] or None, "barcode": None,
            "basisUnit": basis, "nutrients": {k: round(v, 4) for k, v in nutrients.items()},
            "servings": [{"label": serving, "quantity": weight, "unit": basis}], "packageQuantity": None}
    other.insert(0, f"read from the label's {'100 ' + basis if per_100 else 'serving (' + _fmt(weight) + ' ' + basis + ')'} column")
    return body, "", other


class DiaryTool(_HealthTool):
    @classmethod
    def enabled(cls, ctx: Any) -> bool:
        return nutrition_ready()

    @property
    def name(self) -> str:
        return "diario"

    @property
    def description(self) -> str:
        return ("The person's food diary in openNutrition: foods, saved dishes and supplements. acao='buscar' searches "
                "the catalogue (English names work best for foods: 'rice white cooked', 'chicken breast breaded "
                "fried', 'candies milk chocolate' for a chocolate bar), the dishes saved before and the supplements "
                "(also by Portuguese name: 'creatina', 'whey'); for a packaged product put the brand in termo "
                "('Milka ao leite'): when nothing in the catalogue has all the words it searches Open Food Facts, "
                "whose products come with their label's values. "
                "acao='calcular' adds up itens (alimento_id + gramas) per item and in total, saving nothing: use it "
                "for a dish that isn't in the catalogue (a restaurant or delivery meal), built from its parts. "
                "acao='adicionar' saves, all in one call: itens with alimento_id (the 8-character id in brackets, from "
                "a search or from refeicao_foto) and gramas, or porcoes for a supplement or a saved dish; analise_id "
                "when they come from refeicao_foto; prato (a name) to save the foods as one dish, marked as an "
                "estimate, that 'buscar' finds next time. The first 'adicionar' only shows what would be saved, with "
                "the app's kcal: show it to the person and wait; it saves when called again with the same list after "
                "their yes, in their next message. If it answers that nothing was saved, fix the item it names and "
                "send the list again; if it says some were saved, never send those again. One date per call: doses taken "
                "on two days are two calls. The preview also shows what is already in that meal and that day: "
                "compare before saving. After saving, the tool reads the diary again and says whether every item "
                "is there; repeat that check to the person. When the person says the time they ate or took it ('às "
                "15h', 'no café às 7'), give hora: it is saved with each item, and the same food at "
                "another time is another serving, kept apart from the first. If the preview shows the same or a "
                "similar item on that day already and the person says they had it again, ask what time each was "
                "and send hora. acao='ver' shows a day's entries and supplements with their ids, and the times "
                "given. acao='apagar' removes them by id, also only after the person's yes to exactly that. "
                "Never log a different product in place of the one the person named, not even as a placeholder. "
                "acao='criar_suplemento' adds a supplement that isn't in openNutrition, from its label: the numbers "
                "of the nutrition table in the photo the person sent, or that they typed, per serving; never from "
                "memory or the web. It shows a preview first and creates it after their yes. "
                "acao='criar_alimento' does the same for a packaged food that isn't in the catalogue nor in Open Food "
                "Facts (a yogurt, a granola): rotulo with the label's rows, its serving, and valores_por: the "
                "column you copied ('100 g' or 'porção').")

    @property
    def parameters(self) -> dict[str, Any]:
        return {"type": "object", "properties": {
            "acao": {"type": "string", "enum": ["buscar", "calcular", "adicionar", "ver", "apagar", "criar_suplemento",
                                                   "criar_alimento"]},
            "termo": {"type": "string", "description": "for 'buscar'"},
            "data": {"type": "string", "description": "YYYY-MM-DD; default today"},
            "refeicao": {"type": "string", "description": "the meal, as the person says it or its id: café da manhã "
                         "(breakfast), almoço (lunch), janta/jantar (dinner), any lanche (snacks: lanche da manhã, da "
                         "tarde, pré/pós-treino), bebidas (drinks). Not needed when only supplements are added"},
            "itens": {"type": "array", "description": "for 'calcular' and 'adicionar'", "items": {"type": "object", "properties": {
                "alimento_id": {"type": "string"}, "gramas": {"type": "number"},
                "porcoes": {"type": "number", "description": "for a supplement or a saved dish: servings, instead of gramas"},
                "repetir": {"type": "boolean", "description": "for 'adicionar': true only when the preview said this "
                            "item is already in the meal and the person said they really had another one"}},
                "required": ["alimento_id"]}},
            "analise_id": {"type": "string", "description": "for 'adicionar', when the foods come from refeicao_foto"},
            "prato": {"type": "string", "description": "for 'adicionar': save the foods as one dish with this name "
                      "(e.g. 'PF médio Cumbuca, frango crocante'); the same name again updates that dish"},
            "nota": {"type": "string", "description": "for 'adicionar' with prato: where the estimate came from"},
            "hora": {"type": "string", "description": "for 'adicionar': when it was eaten or taken, HH:MM in "
                     "local time (24 h), only when the person said the time; leave it out when they didn't"},
            "ids": {"type": "array", "items": {"type": "string"}, "description": "for 'apagar': ids from 'ver'"},
            "rotulo": {"type": "object", "description": "for 'criar_suplemento' and 'criar_alimento': the product's "
                       "label exactly as printed (photo) or typed by the person, per serving", "properties": {
                "nome": {"type": "string", "description": "product name, e.g. 'BCAA 10:1:1'"},
                "marca": {"type": "string"},
                "forma": {"type": "string", "description": "pó, cápsula, comprimido, softgel, líquido or goma"},
                "porcao_quantidade": {"type": "number", "description": "the serving as the label says it: 5 (g), 2 (cápsulas)"},
                "porcao_unidade": {"type": "string", "description": "g, ml, cápsulas, comprimidos, scoop..."},
                "porcao_gramas": {"type": "number", "description": "weight of one serving in grams, when the label gives it"},
                "porcoes_por_embalagem": {"type": "number"},
                "porcao_nome": {"type": "string", "description": "for 'criar_alimento': the serving's household "
                                "measure as printed, e.g. '1 unidade', '1/2 xícara de chá'"},
                "valores_por": {"type": "string", "enum": ["100 g", "porção"], "description": "for 'criar_alimento', "
                                "required there: the label column linhas were copied from. Brazilian labels print "
                                "both; prefer '100 g'"},
                "linhas": {"type": "array", "description": "every row of the nutrition table, with its number and "
                           "unit as printed (kcal, g, mg, mcg); a nutrient the label says it doesn't have is 0",
                           "items": {"type": "object", "properties": {
                               "nome": {"type": "string"}, "quantidade": {"type": "number"}, "unidade": {"type": "string"}},
                               "required": ["nome", "quantidade", "unidade"]}}},
                "required": ["nome", "porcao_quantidade", "porcao_unidade", "linhas"]},
        }, "required": ["acao"]}

    async def execute(self, acao: str, termo: str | None = None, data: str | None = None,
                      refeicao: str | None = None, itens: list | None = None, analise_id: str | None = None,
                      ids: list | None = None, prato: str | None = None, nota: str | None = None,
                      rotulo: dict | None = None, hora: str | None = None, **kwargs: Any) -> str:
        args = {k: v for k, v in {"acao": acao, "data": data, "refeicao": refeicao, "itens": itens,
                                  "analise_id": analise_id, "ids": ids, "prato": prato, "nota": nota,
                                  "hora": hora, "rotulo": rotulo}.items() if v not in (None, "", [])}
        result = await self.run(acao, termo, data, refeicao, itens, analise_id, ids, prato, nota, rotulo, hora)
        if result.startswith(PREVIEW_MARKS):
            _remember_preview(args, result)
        elif result.startswith(DONE_MARKS):
            _remember_preview(None, result)
        return result

    async def run(self, acao: str, termo: str | None, data: str | None, refeicao: str | None, itens: list | None,
                  analise_id: str | None, ids: list | None, prato: str | None, nota: str | None,
                  rotulo: dict | None, hora: str | None = None) -> str:
        try:
            if acao == "buscar":
                return await self.search(termo)
            if acao == "calcular":
                return await self.estimate(itens)
            if acao == "criar_suplemento":
                return await self.create_supplement(rotulo)
            if acao == "criar_alimento":
                return await self.create_food(rotulo)
            day = self.day(data)
            if acao == "ver":
                return self.show(day, await _on("GET", f"/api/v1/diary/{day.isoformat()}"))
            if acao == "apagar":
                return await self.remove(ids)
            if acao != "adicionar":
                return ("acao must be 'buscar', 'calcular', 'adicionar', 'ver', 'apagar', 'criar_suplemento' or "
                        "'criar_alimento'.")
            at, problem = parse_time(hora)
            if problem:
                return "Nothing saved: " + problem
            return await self.add(day, refeicao, itens, analise_id, (prato or "").strip()[:120], nota, at)
        except HealthError as e:
            return f"Couldn't do it: {e}."
        except httpx.HTTPError as e:
            return f"Couldn't reach openNutrition: {e.__class__.__name__}."

    async def search(self, termo: str | None) -> str:
        if not termo:
            return "Give termo to search for."
        foods, every = await catalogue(termo)
        supps = await supplements_for(termo)
        supp_found = any(_match(termo, s)[0] for s in supps)
        supp_like = any(w in SUPP_WORDS for w in _words(termo))
        words = [w for w in _norm(termo).split() if len(w) > 2]
        dishes = [r for r in (await _on("GET", "/api/v1/recipes")).get("items") or []
                  if words and all(w in _norm(r.get("name") or "") for w in words)]
        # Nothing has all the words (a brand, a packaged product): its label may be in Open Food Facts
        labels, problem = [], ""
        if not every and not dishes and not supp_found:
            labels, problem = await search_off(termo)
        _SEARCHES.append((time.time(), _turn()[0], termo, [str(f.get("name")) for f in (labels or foods)[:3]]))
        del _SEARCHES[:-20]
        lines = []
        if dishes:
            lines += ["Saved dishes:"] + [f"- {_recipe_line(r)}" for r in dishes[:5]]
        if foods:
            lines += [f"Catalogue, '{termo}':"] + [f"- {_food_line(f)}" for f in foods[:8]]
        if labels:
            lines += [f"Packaged products in Open Food Facts, '{termo}' (their label's values):"]
            lines += [f"- {_food_line(f)}" for f in labels[:8]]
        if supps:
            lines += ["Supplements:"] + [f"- {_supp_line(s)}" for s in supps[:5]]
        if problem:
            lines.append(f"Open Food Facts didn't answer ({problem}); it is often busy for a minute: search again.")
        if not lines:
            lines.append(f"Nothing in the food catalogue, Open Food Facts, the saved dishes or the supplements for "
                         f"'{termo}'.")
        if supp_like and not supp_found:
            lines.append(f"No supplement in openNutrition is '{termo}'" + (" (the ones above only share a word)"
                         if supps else "") + ". Never log another supplement or a food in its place, not even as a "
                         "placeholder. Ask the person for the label (a photo of the nutrition table, or its numbers) "
                         "and create it with diario(acao='criar_suplemento', rotulo=...); then log what they took.")
        elif not every and not dishes and not labels:
            lines.append("None of these has all the words searched. Try the catalogue's English name (a chocolate bar "
                         "is 'candies milk chocolate'; 'chocolate milk' is the drink), the brand and the product, or "
                         "fewer words. If you'd use something similar, tell the person which and wait for their yes."
                         + (" After two searches, ajuda_claude with produto can find the right terms."
                            if claude_ready() else ""))
        if foods or labels or dishes:
            # 2026-12-08: asked about one pão francês, the model multiplied 272 kcal/100 g by a weight
            lines.append("These are per 100 g. For the kcal of an amount (one unit, a portion), call "
                         "diario(acao='calcular') with the grams and repeat its numbers; never multiply yourself.")
        return "\n".join(lines)

    @staticmethod
    async def estimate(itens: list | None) -> str:
        if not itens:
            return "Give itens: [{alimento_id, gramas}, ...]."
        lines, total, weight, bad, gaps = [], {}, 0.0, [], []
        for n, it in enumerate(itens, 1):
            it = it if isinstance(it, dict) else {"alimento_id": it}
            ref, grams = _resolve(it.get("alimento_id")), _num(it.get("gramas"))
            if not ref or grams <= 0 or _KIND.get(ref) == "supplement":
                bad.append(f"item {n} ({it.get('alimento_id')}: needs a food or dish id and gramas)")
                continue
            if _KIND.get(ref) == "recipe":
                r = _RECIPES[ref]
                w, tot = _recipe_weight(r), (r.get("nutrition") or {}).get("total") or {}
                part = {c: _num(tot[c]) * grams / w for c, _ in MACROS if isinstance(tot.get(c), (int, float))} if w else None
                name = r.get("name")
            else:
                f = await _food(ref)
                part, name = _per_grams(f, grams), f.get("name")
            if part is None:
                bad.append(f"item {n} ({name}: given per serving, not per 100 g; search for another)")
                continue
            if "energy" not in part:
                gaps.append(str(name))
            for c, v in part.items():
                total[c] = total.get(c, 0.0) + v
            weight += grams
            lines.append(f"- [{ref[:8]}] {name}, {_fmt(round(grams))} g: {_macros(part)}")
        if bad:
            return "Can't add these up: " + "; ".join(bad) + "."
        lines.insert(0, "Estimate from the catalogue (nothing saved):")
        lines.append(f"Total, {_fmt(round(weight))} g: {_macros(total)}")
        if gaps:
            lines.append("No energy data for: " + ", ".join(gaps) + "; the total is missing them.")
        lines.append("The grams are the guess: tell the person the parts, the grams, the total and what is uncertain "
                     "(oil in fried food, the size of the portion). Save only after their yes, with "
                     "diario(acao='adicionar', prato='<short name>', refeicao=..., itens=<the same list>).")
        return "\n".join(lines)

    @staticmethod
    def show(day: date, d: dict) -> str:
        for e in [e for m in d.get("meals") or [] for e in m.get("entries") or []] \
                + ((d.get("drinks") or {}).get("entries") or []) + (d.get("supplementIntakes") or []):
            _ENTRY_DAY[str(e.get("id"))] = day.isoformat()
        lines = [f"Diary of {day.isoformat()}:"]
        for meal in d.get("meals") or []:
            entries = meal.get("entries") or []
            if entries:
                lines.append(f"{meal.get('name')} - {meal_label(str(meal.get('id')))}:")
                lines += [f"  - {_entry_line(e)}" for e in entries]
        drinks = (d.get("drinks") or {}).get("entries") or []
        if drinks:
            lines.append(f"Drinks - {meal_label(DRINKS)}:")
            lines += [f"  - {_entry_line(e)}" for e in drinks]
        intakes = d.get("supplementIntakes") or []
        if intakes:
            lines.append("Supplements:")
            lines += [f"  - {_intake_line(i)}" for i in intakes]
        totals = d.get("totals") or {}
        combined = ((totals.get("combined") or totals.get("food") or {}).get("totals")) or {}
        if len(lines) > 1 and isinstance(combined.get("energy"), (int, float)):
            protein = combined.get("protein")
            lines.append(f"Total: {round(combined['energy'])} kcal"
                         + (f", {round(protein)} g protein" if isinstance(protein, (int, float)) else "")
                         + (" (foods and supplements)" if intakes else ""))
        return "\n".join(lines) if len(lines) > 1 else f"Nothing in the diary on {day.isoformat()}."

    @staticmethod
    async def remove(ids: list | None) -> str:
        if not ids:
            return "Give the ids to remove (from diario(acao='ver'))."
        full = [_resolve(i) for i in ids]
        unknown = [str(i) for i, f in zip(ids, full) if not f]
        if unknown:
            return (f"Nothing removed: {', '.join(unknown)} isn't an id from diario(acao='ver'). "
                    "Look at the day again and use the ids in brackets.")
        answer = _confirmed("apagar", json.dumps(sorted(set(full))))
        if answer in ("again", "not-yes"):
            return _waiting(answer, "removed")
        if answer == "new":
            return ("NOT REMOVED YET. Ask the person if they want exactly these removed:\n"
                    + "\n".join(f"- [{ref[:8]}] {_ENTRY_TEXT.get(ref, '')}"
                                + (f" ({_ENTRY_DAY[ref]})" if ref in _ENTRY_DAY else "") for ref in dict.fromkeys(full))
                    + "\nRemove only when they say yes in their next message: then call diario(acao='apagar') "
                    "again with the same ids.")
        removed = []
        for ref in dict.fromkeys(full):
            path = "/api/v1/intakes/" if _KIND.get(ref) == "intake" else "/api/v1/diary/entries/"
            await _on("DELETE", path + ref)
            removed.append(_ENTRY_TEXT.get(ref, ref[:8]))
        lines = ["Removed from the diary:"] + [f"- {r}" for r in removed]
        # read the days again: what was removed must be gone
        still, unknown = [], [ref for ref in full if ref not in _ENTRY_DAY]
        for day in sorted({_ENTRY_DAY[ref] for ref in full if ref in _ENTRY_DAY}):
            try:
                d = await _on("GET", f"/api/v1/diary/{day}")
            except (HealthError, httpx.HTTPError) as e:
                lines.append(f"CHECK FAILED: couldn't read {day} again ({e}); tell the person to look in the app.")
                continue
            there = {str(e.get("id")) for m in d.get("meals") or [] for e in m.get("entries") or []}
            there |= {str(e.get("id")) for e in (d.get("drinks") or {}).get("entries") or []}
            there |= {str(i.get("id")) for i in d.get("supplementIntakes") or []}
            still += [ref for ref in full if _ENTRY_DAY.get(ref) == day and ref in there]
        if still:
            lines.append("CHECK FAILED, tell the person: still in the diary after removing: "
                         + ", ".join(_ENTRY_TEXT.get(r, r[:8]) for r in still) + ".")
        elif len(unknown) < len(full):
            lines.append("Checked: read the day again and they are gone.")
        return "\n".join(lines)

    @staticmethod
    async def preview(day: date, slot: str | None, foods: list[dict], doses: list[dict], prato: str,
                      skip: set[int] = frozenset(), again: set[int] = frozenset(), seen: dict | None = None,
                      here: list | None = None, intakes: list | None = None, at: str | None = None) -> str:
        """What 'adicionar' would save, with the app's numbers, for the person to agree to. skip and
        again are the item numbers (from 0, foods then doses; with prato, 0 is the whole dish)
        already in that meal from the last minutes: skipped, or saved once more because the
        person said they had another."""
        where = f"{day.isoformat()}" + (f", {meal_label(slot)}" if slot else "") + (f", at {at}" if at else "")
        lines = [f"NOT SAVED YET. Show the person exactly this and ask if it is right ({where}"
                 + (f", as the dish '{prato}'" if prato else "") + "):"]

        def mark(n: int) -> str:
            if n in skip:
                return (" <- ALREADY IN THIS MEAL (" + (f"at {at}" if at else "saved in the last minutes")
                        + "): will NOT be saved again")
            if n in again:
                return " <- already in this meal: will be saved once more, as they said they had another"
            if seen and n in seen:
                return f" <- {seen[n]}"
            return ""

        if foods:
            shown = await DiaryTool.estimate([{"alimento_id": f.get("foodId") or f.get("recipeId"),
                                               "gramas": f["amount"]} for f in foods])
            left = list(enumerate(foods))
            for l in shown.splitlines()[1:]:
                if l.startswith("The grams are the guess"):
                    continue
                hit = next((i for i in left if l.startswith(f"- [{_short(i[1].get('foodId') or i[1].get('recipeId'))}]")),
                           None)
                if hit and not prato:
                    left.remove(hit)
                    l += mark(hit[0])
                lines.append(l)
            if prato and mark(0):
                lines.append(f"The dish '{prato}' with this weight{mark(0)}")
        for n, d in enumerate(doses, len(foods)):
            s = _SUPP.get(d["supplementId"]) or {}
            lines.append(f"- [{d['supplementId'][:8]}] {s.get('name')}: {_fmt(d['servings'])} serving(s)" + mark(n))
        # What is there already, so the person (and the model) can tell a repeat before saving (2026-12-08)
        if slot:
            lines.append(f"Already in {meal_label(slot)} on {day.isoformat()}:" + ("" if here else " nothing yet"))
            lines += [f"  - {_entry_line(e)}" for e in here or []]
        if doses:
            lines.append(f"Supplements already logged on {day.isoformat()}:" + ("" if intakes else " none yet"))
            lines += [f"  - {_intake_line(i)}" for i in intakes or []]
        if seen or here or (doses and intakes):
            lines.append("Compare with what is already there: if an item looks logged already, say so and ask. "
                         + ("Items already there at another time are other servings: they stay, and these are "
                            "added." if at else "If the person had it again, ask what time each was and call "
                            "again with hora: then both are kept, each with its time."))
        if skip:
            lines.append("Tell them which items are already in this meal and won't be saved twice. If they really had "
                         "another one, call adicionar with repetir=true on that item: that shows a new preview.")
        lines.append("Save only when they say yes in their next message: then call diario(acao='adicionar') again "
                     "with exactly the same data, refeicao, itens" + (" and prato" if prato else "") + ". If they "
                     "change anything, call it with the new list: that shows a new preview. Until the tool "
                     "answers 'Saved to', nothing is in the diary: never say it is saved.")
        return "\n".join(lines)

    @staticmethod
    async def save_dish(name: str, foods: list[dict]) -> dict:
        """The foods as one openNutrition recipe (it calculates the nutrients); a dish of the same
        name is updated rather than saved twice."""
        body = {"name": name, "servings": 1, "notes": "Estimated by PiPA",
                "ingredients": [{"foodId": f["foodId"], "amount": f["amount"], "unit": "g"} for f in foods]}
        same = [r for r in (await _on("GET", "/api/v1/recipes")).get("items") or []
                if _norm(r.get("name") or "") == _norm(name)]
        if same:
            saved = await _on("PUT", f"/api/v1/recipes/{same[0]['id']}", body=body)
        else:
            saved = await _on("POST", "/api/v1/recipes", body=body)
        recipe = saved.get("recipe") if isinstance(saved, dict) and "recipe" in saved else saved
        if not recipe.get("nutrition"):
            recipe = (await _on("GET", f"/api/v1/recipes/{recipe['id']}")).get("recipe") or recipe
        _recipe_line(recipe)
        return recipe

    @staticmethod
    async def add(day: date, refeicao: str | None, itens: list | None, analise_id: str | None,
                  prato: str = "", nota: str | None = None, at: str | None = None) -> str:
        if not itens:
            return "Give itens: [{alimento_id, gramas}, ...]."
        # Check the whole list before saving any of it
        foods, doses, bad = [], [], []
        food_again, dose_again = [], []      # repetir, per food and per dose
        for n, it in enumerate(itens, 1):
            it = it if isinstance(it, dict) else {"alimento_id": it}
            again = it.get("repetir") is True or str(it.get("repetir")).lower() == "true"
            ref = _resolve(it.get("alimento_id"))
            if ref and _KIND.get(ref) == "supplement":
                s = _SUPP[ref]
                servings = _num(it.get("porcoes"))
                if servings <= 0 and _num(it.get("gramas")) > 0 and _num(s.get("servingWeightG")) > 0:
                    servings = _num(it["gramas"]) / _num(s["servingWeightG"])
                if not 0 < servings <= 50:
                    bad.append(f"item {n} ({s.get('name')}: give porcoes, the number of servings; 1 serving = "
                               f"{_serving(s)})")
                    continue
                doses.append({"supplementId": ref, "servings": round(servings, 3)})
                dose_again.append(again)
                continue
            if ref and _KIND.get(ref) == "recipe":
                r = _RECIPES[ref]
                grams = _num(it.get("gramas")) or _num(it.get("porcoes")) * _recipe_weight(r)
                if prato or grams <= 0:
                    bad.append(f"item {n} ({r.get('name')}: " + ("a saved dish can't go inside another dish"
                               if prato else "give gramas, or porcoes of the whole dish") + ")")
                    continue
                foods.append({"recipeId": ref, "amount": round(grams, 1), "unit": "g"})
                food_again.append(again)
                continue
            grams = _num(it.get("gramas"))
            if not ref or grams <= 0:
                bad.append(f"item {n} ({it.get('alimento_id')})")
                continue
            foods.append({"foodId": ref, "amount": round(grams, 1), "unit": "g"})
            food_again.append(again)
        if bad:
            return ("Nothing saved. Not an id from a search or from refeicao_foto, or no amount: "
                    + "; ".join(bad) + ". Use the 8-character ids in brackets and send the whole list again. "
                    "An id from an earlier conversation may be forgotten (PiPA restarted): search it again "
                    "with diario(acao='buscar') to get a valid one.")
        if prato and not foods:
            return ("Nothing saved: supplements don't go in a prato. Leave prato out." if doses
                    else "Nothing saved: prato needs the dish's foods in itens, with gramas.")
        # 2026-12-08: the model passed prato='almoço' for 16 g of chocolate, which would have saved
        # a dish called "almoço"
        if prato and (len(foods) < 2 or meal_id(prato, await meal_slots())):
            return ("Nothing saved: prato is the name of a dish made of several foods (a restaurant meal, a "
                    "recipe), not of a meal or a single food. Leave prato out and send the same itens again.")
        slot = None
        if foods:
            slots = await meal_slots()
            slot = meal_id(refeicao, slots)
            if not slot:
                names = ", ".join(meal_label(s["id"]) for s in slots) or "breakfast, lunch, dinner, snacks"
                return f"Nothing saved: say which meal. refeicao must be one of {names}, or {meal_label(DRINKS)}."
        analysis = _resolve(analise_id) if analise_id else None
        if analise_id and not analysis:
            return f"Nothing saved: {analise_id} isn't an analysis id from refeicao_foto."

        key = json.dumps({"day": day.isoformat(), "slot": slot, "prato": _norm(prato), "analysis": analysis, "at": at,
                          "foods": sorted((f.get("foodId") or f.get("recipeId"), f["amount"], a)
                                          for f, a in zip(foods, food_again)),
                          "doses": sorted((d["supplementId"], d["servings"], a) for d, a in zip(doses, dose_again))})
        answer = _confirmed("adicionar", key)
        if answer in ("again", "not-yes"):
            return _waiting(answer)

        # Already in this meal from the last minutes, or at the same time: a retry after an error or a
        # timeout must not save it twice, but a second burger the person really had must go in
        # (2026-12-08, the rule dropped it silently). The preview says which, and repetir=true saves it
        # once more. With a time on both, the same food at another time is simply another serving.
        existing = await _on("GET", f"/api/v1/diary/{day.isoformat()}")
        rows = [e for m in existing.get("meals") or [] for e in m.get("entries") or []]
        rows += (existing.get("drinks") or {}).get("entries") or []
        intakes = existing.get("supplementIntakes") or []
        twins = _recent_twins(rows, slot, at) if slot else set()
        taken = _recent_doses(intakes, at)
        if prato:
            weight = round(sum(f["amount"] for f in foods), 1)
            dup = {0} if (f"name:{_norm(prato)}", weight) in twins else set()
            wanted = {0} if any(food_again) else set()
        else:
            dup = {n for n, f in enumerate(foods) if (f.get("foodId") or f.get("recipeId"), f["amount"]) in twins}
            wanted = {n for n, a in enumerate(food_again) if a}
        dup |= {n for n, d in enumerate(doses, len(foods)) if (d["supplementId"], d["servings"]) in taken}
        wanted |= {n for n, a in enumerate(dose_again, len(foods)) if a}
        if answer == "new":
            def entry_where(e: dict) -> str:
                return (f"{meal_label(str(e.get('mealSlot')))} {_fmt(_num(e.get('amount')))} {e.get('unit') or 'g'}"
                        + _at(_entry_time(e)))

            def dose_where(i: dict) -> str:
                return f"{_fmt(_num(i.get('servings')))} serving(s)" + _at(_intake_time(i))

            def similar(name: str, own: str) -> str:
                """The day's other items with the same first word, foods and supplements alike (PIPA-50:
                the morning whey was a supplement dose, the afternoon one a food, and the preview
                showed nothing)."""
                head = _head(name)
                if not head:
                    return ""
                hits = [f"{e.get('name')} ({entry_where(e)})" for e in rows
                        if own not in (e.get("foodId"), e.get("recipeId")) and _head(e.get("name")) == head]
                hits += [f"{(i.get('snapshot') or {}).get('name')} (supplement, {dose_where(i)})" for i in intakes
                         if i.get("supplementId") != own and _head((i.get("snapshot") or {}).get("name")) == head]
                return ", ".join(hits)

            seen: dict[int, str] = {}
            if prato:
                same = ", ".join(entry_where(e) for e in rows if _norm(e.get("name") or "") == _norm(prato))
                seen[0] = f"also on this day already: {same}" if same else ""
            else:
                for n, f in enumerate(foods):
                    ref = f.get("foodId") or f.get("recipeId")
                    same = ", ".join(entry_where(e) for e in rows if ref in (e.get("foodId"), e.get("recipeId")))
                    try:
                        name = (_RECIPES.get(ref) or await _food(ref) or {}).get("name") or ""
                    except (HealthError, httpx.HTTPError, AttributeError):
                        name = ""
                    like = similar(name, ref)
                    seen[n] = "; ".join(t for t in (same and f"also on this day already: {same}",
                                                     like and f"a similar item is on this day: {like}") if t)
            for n, d in enumerate(doses, len(foods)):
                same = ", ".join(dose_where(i) for i in intakes if i.get("supplementId") == d["supplementId"])
                like = similar((_SUPP.get(d["supplementId"]) or {}).get("name") or "", d["supplementId"])
                seen[n] = "; ".join(t for t in (same and f"also on this day already: {same}",
                                                 like and f"a similar item is on this day: {like}") if t)
            seen = {n: w for n, w in seen.items() if w}
            here = [e for e in rows if slot and e.get("mealSlot") == slot]
            return await DiaryTool.preview(day, slot, foods, doses, prato, skip=dup - wanted, again=dup & wanted,
                                           seen=seen, here=here, intakes=intakes, at=at)

        drop = dup - wanted
        fresh_doses = [d for n, d in enumerate(doses, len(foods)) if n not in drop]
        fresh_foods = ([] if 0 in drop else foods) if prato else [f for n, f in enumerate(foods) if n not in drop]
        skipped = len(drop)

        entries, logged, failed, asked = [], [], None, []
        when = f"às {at}" if at else None    # the entry's note: openNutrition has no time for it
        if fresh_foods and prato:
            dish = await DiaryTool.save_dish(prato, fresh_foods)
            weight = _recipe_weight(dish) or round(sum(f["amount"] for f in fresh_foods), 1)
            e = await _on("POST", "/api/v1/diary/entries", body={
                "date": day.isoformat(), "mealSlot": slot, "sourceKind": "recipe", "recipeId": dish["id"],
                "amount": round(weight, 1), "unit": "g", "estimated": True, "aiAnalysisId": analysis,
                "note": "; ".join(t for t in (when, (nota or "").strip()) if t)[:500] or None})
            entries.append(e.get("entry") if isinstance(e, dict) and "entry" in e else e)
            asked = [round(weight, 1)]
        elif fresh_foods and analysis and all(it.get("foodId") for it in fresh_foods):
            saved = await _on("POST", f"/api/v1/ai/analyses/{analysis}/confirm",
                              body={"date": day.isoformat(), "mealSlot": slot, "items": fresh_foods})
            entries = (saved.get("entries") if isinstance(saved, dict) else saved) or []
            asked = [it["amount"] for it in fresh_foods] if len(entries) == len(fresh_foods) else [None] * len(entries)
            if when:    # the confirmation takes no note: each entry gets it afterwards
                for k, e in enumerate(entries):
                    try:
                        r = await _on("PATCH", f"/api/v1/diary/entries/{e['id']}", body={"note": when})
                        entries[k] = r.get("entry") if isinstance(r, dict) and "entry" in r else r
                    except (HealthError, KeyError, TypeError):
                        pass    # check_saved reports the missing time
        else:
            for it in fresh_foods:
                kind = "recipe" if it.get("recipeId") else "search"
                try:
                    e = await _on("POST", "/api/v1/diary/entries", body={
                        "date": day.isoformat(), "mealSlot": slot, "sourceKind": kind, **it, "note": when})
                except HealthError as err:
                    failed = f"{(it.get('foodId') or it.get('recipeId'))[:8]} ({err})"
                    break
                entries.append(e.get("entry") if isinstance(e, dict) and "entry" in e else e)
            asked = [it["amount"] for it in fresh_foods][:len(entries)]
        if not failed:
            for d in fresh_doses:
                try:
                    r = await _on("POST", "/api/v1/intakes", body={"date": day.isoformat(), **d, **(
                        {"takenAt": _taken_at(day, at), "notes": when} if at else {})})
                except HealthError as err:
                    failed = f"{d['supplementId'][:8]} ({err})"
                    break
                logged.append(r.get("intake") if isinstance(r, dict) and "intake" in r else r)

        lines = []
        if entries:
            lines.append(f"Saved to {meal_label(slot)} on {day.isoformat()}:")
            lines += [f"- {_entry_line(e)}" for e in entries if isinstance(e, dict)]
            if prato:
                lines.append(f"The dish '{prato}' is saved too: diario(acao='buscar', termo=...) finds it next time.")
        if logged:
            lines.append(f"Supplements logged on {day.isoformat()}:")
            lines += [f"- {_intake_line(i)}" for i in logged if isinstance(i, dict)]
        if not lines:
            lines.append("Nothing new saved.")
        if skipped:
            lines.append(f"{skipped} item(s) were already saved " + (f"at {at}" if at else "in the last minutes")
                         + ", so they were not saved again. "
                         "If the person really had another one, call adicionar with that item and repetir=true.")
        if failed:
            lines.append(f"Stopped at {failed}. The items above ARE saved: never send them again; fix only "
                         "the failed one and the ones after it.")
        if entries or logged:
            lines += await DiaryTool.check_saved(day, slot, list(zip(entries, asked + [None] * len(entries))),
                                                 [(i, d["servings"]) for i, d in zip(logged, fresh_doses)], at)
        return "\n".join(lines)

    @staticmethod
    async def check_saved(day: date, slot: str | None, entries: list[tuple[Any, Any]],
                          logged: list[tuple[Any, Any]], at: str | None = None) -> list[str]:
        """Reads the day again and checks each saved item: there, in that meal, with that amount. The
        check Gabriel asked for on 2026-12-08, so a wrong save is caught by the tool, not by him."""
        try:
            d = await _on("GET", f"/api/v1/diary/{day.isoformat()}")
        except (HealthError, httpx.HTTPError) as e:
            return [f"CHECK FAILED: couldn't read {day.isoformat()} again ({e}); tell the person to look in the app."]
        rows = {str(e.get("id")): e for m in d.get("meals") or [] for e in m.get("entries") or []}
        rows.update({str(e.get("id")): e for e in (d.get("drinks") or {}).get("entries") or []})
        taken = {str(i.get("id")): i for i in d.get("supplementIntakes") or []}
        for key in list(rows) + list(taken):
            _ENTRY_DAY[key] = day.isoformat()
        problems = []
        for e, amount in entries:
            if not isinstance(e, dict):
                continue
            back, name = rows.get(str(e.get("id"))), e.get("name") or str(e.get("id"))[:8]
            if not back:
                problems.append(f"{name} is not in the diary of {day.isoformat()}")
            elif slot and slot != DRINKS and back.get("mealSlot") and back.get("mealSlot") != slot:
                problems.append(f"{name} is in {meal_label(str(back.get('mealSlot')))}, not {meal_label(slot)}")
            elif amount is not None and abs(_num(back.get("amount")) - _num(amount)) > 0.05:
                problems.append(f"{name} has {_fmt(_num(back.get('amount')))} {back.get('unit') or ''}, not {_fmt(amount)}")
            elif at and _entry_time(back) != at:
                problems.append(f"{name} is saved without the time {at}")
        for i, servings in logged:
            if not isinstance(i, dict):
                continue
            back = taken.get(str(i.get("id")))
            name = (i.get("snapshot") or {}).get("name") or str(i.get("id"))[:8]
            if not back:
                problems.append(f"{name} is not among the supplements of {day.isoformat()}")
            elif abs(_num(back.get("servings")) - _num(servings)) > 0.001:
                problems.append(f"{name} has {_fmt(_num(back.get('servings')))} servings, not {_fmt(servings)}")
            elif at and _intake_time(back) != at:
                problems.append(f"{name} is saved as taken at {_intake_time(back) or 'the time it was logged'}, not {at}")
        n = len(entries) + len(logged)
        out = (["CHECK FAILED, tell the person exactly this: " + "; ".join(problems) + "."] if problems else
               [f"Checked: read {day.isoformat()} again and the {n} saved item(s) are there as asked."])
        if entries and slot:
            out.append(f"{meal_label(slot)} on {day.isoformat()} now has:")
            out += [f"  - {_entry_line(e)}" for e in rows.values() if e.get("mealSlot") == slot]
        if logged:
            out.append(f"Supplements on {day.isoformat()} now:")
            out += [f"  - {_intake_line(i)}" for i in taken.values()]
        totals = d.get("totals") or {}
        combined = ((totals.get("combined") or totals.get("food") or {}).get("totals")) or {}
        if isinstance(combined.get("energy"), (int, float)):
            out.append(f"Day total: {round(combined['energy'])} kcal.")
        return out

    @staticmethod
    async def create_supplement(rotulo: Any) -> str:
        """A supplement that isn't in openNutrition, from its label (2026-12-08: no BCAA, so the model
        logged someone else's 'Creatine Powder' in its place). Only after the person's yes."""
        body, problem = supplement_body(rotulo)
        if not body:
            return "Nothing created. " + problem
        same = [s for s in await supplements_for(body["name"]) if s.get("ownerId")
                and _norm(s.get("name") or "") == _norm(body["name"])
                and (not body["brand"] or not s.get("brand") or _norm(s["brand"]) == _norm(body["brand"]))]
        if same:
            return ("Nothing created: the person already has this supplement:\n- " + _supp_line(same[0])
                    + "\nLog what they took with diario(acao='adicionar', itens=[{alimento_id, gramas or porcoes}]).")
        answer = _confirmed("suplemento", json.dumps(body, sort_keys=True, ensure_ascii=False))
        if answer in ("again", "not-yes"):
            return _waiting(answer, "created")

        def row(i: dict) -> str:
            return f"{i['name']} {_fmt(i['amount'])} {i.get('unit') or ''}".strip()

        counted = [row(i) for i in body["ingredients"] if i.get("nutrientCode")]
        other = [row(i) for i in body["ingredients"] if not i.get("nutrientCode")]
        serving = f"{_fmt(body['servingQuantity'])} {body['servingUnit']}" + (
            f" = {_fmt(body['servingWeightG'])} g" if body.get("servingWeightG") and body["servingUnit"] != "g" else "")
        if answer == "new":
            return ("NOT CREATED YET. Show the person this and ask if it matches their label:\n"
                    f"- Supplement: {body['name']}" + (f" ({body['brand']})" if body["brand"] else "")
                    + f", {body['form']}, 1 serving = {serving}"
                    + (f", {_fmt(body['servingsPerContainer'])} servings per container"
                       if body.get("servingsPerContainer") else "") + "\n"
                    + "- Counted in the day's totals, per serving: " + "; ".join(counted) + "\n"
                    + ("- Only recorded, not counted in the totals: " + "; ".join(other) + "\n" if other else "")
                    + "Create it only when they say yes in their next message: then call "
                    "diario(acao='criar_suplemento') again with exactly the same rotulo. This logs nothing in the "
                    "diary: after it is created, log what they took with diario(acao='adicionar') (its own preview).")
        saved = await _on("POST", "/api/v1/supplements", body=body)
        made = saved.get("supplement") if isinstance(saved, dict) and "supplement" in saved else saved
        try:
            back = await _on("GET", f"/api/v1/supplements/{made['id']}")
            back = back.get("supplement") if isinstance(back, dict) and "supplement" in back else back
        except (HealthError, httpx.HTTPError):
            back = None
        lines = ["Created supplement in openNutrition:", f"- {_supp_line(back or made)}"]
        sent = {i["nutrientCode"]: i["amount"] for i in body["ingredients"] if i.get("nutrientCode")}
        got = _supp_nutrients(back or {})
        if back is None:
            lines.append("CHECK FAILED: couldn't read it back from openNutrition; tell the person to look in the app.")
        elif set(sent) - set(got) or abs(got.get("energy", -1) - sent["energy"]) > 0.05:
            lines.append("CHECK FAILED, tell the person: openNutrition didn't keep "
                         + ", ".join(sorted(set(sent) - set(got)) or ["the energy"]) + " as on the label.")
        else:
            lines.append(f"Checked: read it back and openNutrition counts {_fmt(got['energy'])} kcal per serving and "
                         f"the {len(sent)} nutrient(s) of the label.")
        lines.append(f"Now log what they took: diario(acao='adicionar', itens=[{{alimento_id: '{str(made['id'])[:8]}', "
                     "gramas or porcoes}], data=...), one call per day; it shows its own preview.")
        return "\n".join(lines)

    @staticmethod
    async def create_food(rotulo: Any) -> str:
        """A packaged food that isn't in openNutrition, from its label (2026-12-08: Gabriel's yogurt and
        granola), through the same POST /api/v1/foods as the app's "new food" form. Only after the
        person's yes, like everything else that changes their data."""
        body, problem, other = food_body(rotulo)
        if not body:
            return "Nothing created. " + problem
        found = await _on("GET", "/api/v1/foods", params={"q": body["name"], "pageSize": SEARCH_PAGE})
        found = found.get("items") or found.get("foods") or [] if isinstance(found, dict) else found
        same = [f for f in found if (f.get("createdBy") or f.get("source") == "user")
                and _norm(f.get("name") or "") == _norm(body["name"])]
        if same:
            return ("Nothing created: the person already has this food:\n- " + _food_line(same[0])
                    + "\nLog what they ate with diario(acao='adicionar', itens=[{alimento_id, gramas}]).")
        answer = _confirmed("alimento", json.dumps(body, sort_keys=True, ensure_ascii=False))
        if answer in ("again", "not-yes"):
            return _waiting(answer, "created")
        n, basis, serving = body["nutrients"], body["basisUnit"], body["servings"][0]

        def facts(scale: float) -> str:
            return ", ".join(f"{_fmt(round(n[c] * scale, 1))} {label}" for c, label in FOOD_SHOWN if c in n)

        if answer == "new":
            grams = f"{_fmt(serving['quantity'])} {basis}"
            column, other = other[0], other[1:]
            return ("NOT CREATED YET. Show the person this and ask if it matches their label:\n"
                    f"- Food: {body['name']}" + (f" ({body['brand']})" if body["brand"] else "") + "\n"
                    f"- The values were {column}; if that is the wrong column, call again with valores_por changed\n"
                    f"- Per 100 {basis}: {facts(1)}\n"
                    f"- 1 serving = {serving['label'] if serving['label'] == grams else serving['label'] + ' = ' + grams}: "
                    f"{facts(serving['quantity'] / 100)}\n"
                    + ("- Not stored by openNutrition (shown here only): " + "; ".join(other) + "\n" if other else "")
                    + "Create it only when they say yes in their next message: then call "
                    "diario(acao='criar_alimento') again with exactly the same rotulo. This logs nothing in the "
                    "diary: after it is created, log what they ate with diario(acao='adicionar') (its own preview).")
        saved = await _on("POST", "/api/v1/foods", body=body)
        made = saved.get("food") if isinstance(saved, dict) and "food" in saved else saved
        try:
            back = await _on("GET", f"/api/v1/foods/{made['id']}")
            back = back.get("food") if isinstance(back, dict) and "food" in back else back
        except (HealthError, httpx.HTTPError):
            back = None
        lines = ["Created food in openNutrition:", f"- {_food_line(back or made)}"]
        got = (back or {}).get("nutrients") or {}
        off = [c for c, v in n.items() if not isinstance(got.get(c), (int, float)) or abs(got[c] - v) > max(0.05, v * 0.01)]
        if back is None:
            lines.append("CHECK FAILED: couldn't read it back from openNutrition; tell the person to look in the app.")
        elif off:
            lines.append("CHECK FAILED, tell the person: openNutrition didn't keep " + ", ".join(off)
                         + " as on the label.")
        else:
            lines.append(f"Checked: read it back and openNutrition keeps {_fmt(round(got['energy'], 1))} kcal per "
                         f"100 {basis} and the {len(n)} value(s) of the label.")
        lines.append(f"Now log what they ate: diario(acao='adicionar', itens=[{{alimento_id: '{str(made['id'])[:8]}', "
                     f"gramas}}], refeicao=..., data=...); 1 serving ({serving['label']}) = "
                     f"{_fmt(serving['quantity'])} {basis}. It shows its own preview.")
        return "\n".join(lines)


class ClaudeHelpTool(_HealthTool):
    """The fallback Gabriel asked for (2026-12-07): Claude only when PiPA can't tell what a meal is."""

    @classmethod
    def enabled(cls, ctx: Any) -> bool:
        return claude_ready() and nutrition_ready()

    @property
    def name(self) -> str:
        return "ajuda_claude"

    @property
    def description(self) -> str:
        return ("Asks Claude (Anthropic's model, outside the house) for help identifying food, a few times a day; "
                "only food, never other questions, even when the person says 'pergunta pro Claude'. "
                "A photo (caminho): only after refeicao_foto on it failed, wasn't sure, or the person said it got the "
                "meal wrong; it answers with the parts, grams and catalogue search terms. A food told in words "
                "(produto, e.g. 'chocolate ao leite Milka'): only after two diario searches didn't find it; it "
                "answers with what the food is and searches the catalogue and the product's label itself. Never for "
                "a food already found, and never calories: search, calculate and confirm with the person as usual.")

    @property
    def parameters(self) -> dict[str, Any]:
        return {"type": "object", "properties": {
            "caminho": {"type": "string", "description": "for a photo: its path from [image: <path>], the one "
                        "refeicao_foto analysed"},
            "produto": {"type": "string", "description": "for a food told in words: what the person said they ate, "
                        "brand included, in their words"},
            "motivo": {"type": "string", "description": "why the local analysis or the searches aren't enough"},
            "contexto": {"type": "string", "description": "what else the person said about it (place, size, "
                         "parts), in their words"},
            "outras_fotos": {"type": "array", "items": {"type": "string"}, "description": "with caminho: up to 2 "
                             "more images from the message, e.g. the order or the menu"},
            "pessoa_disse_errado": {"type": "boolean", "description": "true when the person said refeicao_foto "
                                    "got the meal wrong"},
        }, "required": ["motivo"]}

    async def execute(self, motivo: str, caminho: str | None = None, produto: str | None = None,
                      contexto: str | None = None, outras_fotos: list | None = None,
                      pessoa_disse_errado: bool = False, **kwargs: Any) -> str:
        if caminho:
            return await self.photo(caminho, motivo, contexto, outras_fotos, pessoa_disse_errado)
        if produto and produto.strip():
            return await self.product(produto.strip(), motivo, contexto)
        return ("Not sent: ajuda_claude only identifies food: give caminho (a photo refeicao_foto analysed) or "
                "produto (a food told in words that diario searches didn't find). For anything else, even when the "
                "person says 'pergunta pro Claude', answer it yourself, and tell them you didn't ask Claude and why.")

    def _limit_reached(self) -> str:
        limit = int(os.environ.get("PIPA_CLAUDE_MAX_PER_DAY") or 5)
        if claude_calls_on(self.now().date()) >= limit:
            return (f"Not sent: the {limit} Claude calls of today are used. Ask the person what it is, or go on "
                    "with what the local tools found.")
        return ""

    def _log(self, row: dict, answer: dict | None) -> dict:
        row = {"day": self.now().date().isoformat(), "time": self.now().isoformat(timespec="seconds"), **row}
        log = _claude_log()
        log.parent.mkdir(parents=True, exist_ok=True)
        with log.open("a") as f:
            f.write(json.dumps({**row, "answer": answer}, ensure_ascii=False) + "\n")
        return row

    async def photo(self, caminho: str, motivo: str, contexto: str | None, outras_fotos: list | None,
                    pessoa_disse_errado: bool) -> str:
        path = _photo(caminho)
        if isinstance(path, str):
            return path
        seen = _ANALYSED.get(str(path))
        if not seen or time.time() - seen["at"] > CLAUDE_WINDOW_S:
            return ("Not sent: run refeicao_foto on this photo first. Claude is only for a meal the local "
                    "analysis couldn't make out.")
        if not seen["struggled"] and not pessoa_disse_errado:
            return ("Not sent: refeicao_foto identified this meal with confidence, and pessoa_disse_errado wasn't "
                    "true. If the person said the list is wrong, call again with pessoa_disse_errado=true. "
                    "Otherwise show the person its list; ask "
                    "Claude only if they say it is wrong.")
        if limit := self._limit_reached():
            return limit
        images = [path]
        for raw in (outras_fotos or [])[:2]:
            extra = _photo(str(raw))
            if isinstance(extra, str):
                return f"Not sent: {extra}"
            if extra not in images:
                images.append(extra)
        text = (f"What the person said: {(contexto or '').strip() or '(nothing)'}\nWhy the local model needs help: "
                f"{motivo.strip()}\nThe local model's analysis:\n{seen['text'][:3000]}")
        answer, problem, row = await ask_claude(images, text, motivo.strip())
        row = self._log({"mode": "foto", **row}, answer)
        if answer is None:
            return f"Claude couldn't help: {problem} Ask the person what the meal is."
        return describe_claude(answer, row.get("served_by") or row["model"])

    async def product(self, produto: str, motivo: str, contexto: str | None) -> str:
        session = _turn()[0]
        tried = [(term, names) for at, chat, term, names in _SEARCHES
                 if chat == session and time.time() - at <= CLAUDE_WINDOW_S]
        if len(tried) < 2:
            return ("Not sent: search with diario(acao='buscar') first, twice with different words (the catalogue's "
                    "English name, the brand and the product). Claude is only for a food those searches can't find. "
                    "If the person asked for Claude and the searches answer it, tell them you didn't need to ask "
                    "Claude and why.")
        if limit := self._limit_reached():
            return limit
        searches = "\n".join(f"- '{term}': " + ("; ".join(names) or "nothing") for term, names in tried[-6:])
        text = (f"What the person ate, in their words: {produto}\nMore of what they said: "
                f"{(contexto or '').strip() or '(nothing)'}\nWhy the local model needs help: {motivo.strip()}\n"
                f"Searches it tried, with the first names each found:\n{searches}")
        answer, problem, row = await ask_claude([], text, motivo.strip(), system=CLAUDE_SYSTEM_TEXT,
                                                schema=CLAUDE_TEXT_SCHEMA, effort="low")
        row = self._log({"mode": "produto", **row}, answer)
        if answer is None:
            return f"Claude couldn't help: {problem} Ask the person what exactly it is (brand, product)."
        try:
            found = await find_with_claude(answer) if answer.get("identificado") else []
        except (HealthError, httpx.HTTPError) as e:
            terms = [*(answer.get("termos_catalogo") or []), answer.get("termo_rotulo") or ""]
            found = [f"(The diary's search failed: {e}. Search these with diario(acao='buscar'): "
                     + ", ".join(f"'{t}'" for t in terms if t) + ")"]
        return describe_claude_text(answer, row.get("served_by") or row["model"], found)
