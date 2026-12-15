"""PIPA-51: logging food and supplements by name, in a draft kept for each conversation.

2026-12-07 to 12-10, the 9B model handled ids, lists and confirmations itself: it lost lists between
messages, used ids that weren't foods, asked for the same yes up to 8 times and saved a photo meal
as one made-up dish. Here are the parts that need no network: what the person's words mean
(amounts, meals, answers), the draft file, the aliases learned for each name, and the reply in
pt-BR that the proxy (pipa-llm-log) sends as it is. pipa_saude does the openNutrition calls."""
from __future__ import annotations

import hashlib
import json
import os
import re
import time
import unicodedata
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

DRAFT_MAX_S = 6 * 3600          # a draft untouched this long is forgotten
UNDO_WINDOW_S = 3 * 3600        # 'desfaz' undoes the last batch saved this recently
REPEAT_WINDOW_S = 30 * 60       # the same item again this soon, not named in the message: a repeated call
READY = "RESPOSTA PRONTA"
OPEN = ("confirmar", "escolher", "refeicao", "gramas", "proposto")   # states that wait for the person's answer
CLOSED = ("desfeito", "removido", "repetido", "substituido", "descartado")   # states no answer is about

MEAL_ORDER = ["breakfast", "lunch", "snacks", "dinner"]
MEAL_PT = {"breakfast": "café da manhã", "lunch": "almoço", "dinner": "jantar", "snacks": "lanches",
           "drinks": "bebidas"}
# When each meal can be "now": outside it, a meal named is one that already passed and gets no time
WINDOWS = {"breakfast": (4 * 60, 11 * 60), "lunch": (10 * 60 + 30, 16 * 60), "dinner": (17 * 60, 24 * 60)}

STOP = {"a", "ao", "as", "com", "da", "das", "de", "do", "dos", "e", "em", "na", "no", "o", "os", "um", "uma",
        "uns", "umas", "meu", "minha", "pra", "para", "the", "of"}


def plain(text: Any) -> str:
    """Lowercase, without accents, the voice bridge's prefix or Telegram's [transcription: ...] wrapper,
    spaces collapsed."""
    text = re.sub(r"^\[transcription:\s*(.*?)\]\s*$", r"\1", str(text or "").strip(), flags=re.S)
    text = re.sub(r"^\(por voz;[^)]*\)\s*", "", text)
    text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode().lower()
    return re.sub(r"\s+", " ", text).strip()


def words(text: Any) -> list[str]:
    return re.findall(r"[a-z0-9%]+", plain(text))


def _singular(w: str) -> str:
    """A plain word's singular, roughly: paes -> pao, limoes -> limao, pasteis -> pastel, ovos -> ovo."""
    if len(w) >= 4 and w.endswith(("oes", "aes")):
        return w[:-3] + "ao"
    if len(w) > 4 and w.endswith(("ais", "eis")):
        return w[:-2] + "l"
    if len(w) > 3 and w.endswith("ns"):
        return w[:-2] + "m"
    if len(w) > 3 and w.endswith("s") and not w.endswith("ss"):
        return w[:-1]
    return w


def singular_name(name: Any) -> str:
    """The name to search the catalogue with, its words in the singular and accents kept ("pães de
    queijo" -> "pão de queijo"): a plural found nothing near ("pães" isn't "pão"). A word ending in an
    accented vowel and s is not a plural (francês, ananás)."""
    out = []
    for w in str(name or "").split():
        p = plain(w)
        if (len(p) > 3 and p.endswith("s") and not p.endswith("ss") and len(w) == len(p)
                and not re.search(r"[áéíóúâêô]s$", w.lower()) and p not in NOT_PLURAL):
            if p.endswith(("oes", "aes")):
                w = w[:-3] + "ão"
            elif p.endswith(("ais", "eis")) and len(p) > 4:
                w = w[:-2] + "l" if w[-3] in "aei" else w[:-3] + w[-3].translate(str.maketrans("áéí", "aei")) + "l"
            elif p.endswith("ns"):
                w = w[:-2] + "m"
            else:
                w = w[:-1]
        out.append(w)
    return " ".join(out)


NOT_PLURAL = {"lapis", "tenis", "onibus", "virus", "pires", "atlas", "simples", "mais", "menos", "tres", "seis",
              "cuscus", "chips", "nuggets", "corn flakes", "flakes", "oats", "nachos"}


def key(name: Any) -> str:
    """The name as aliases are kept: no accents, stopwords or plurals ("Feijões pretos" = "feijao preto")."""
    return " ".join(_singular(w) for w in words(name) if w not in STOP)


def mentions(said: str | None, name: str) -> bool:
    """Whether the person's message names this item: a word of 4+ letters, by its first 4 letters."""
    if said is None:
        return True
    heads = {w[:4] for w in words(said) if len(w) >= 4}
    return any(w[:4] in heads for w in words(name) if len(w) >= 4 and w not in STOP)


# ---------------------------------------------------------------- amounts

NUM_WORDS = [("um e meio", 1.5), ("uma e meia", 1.5), ("um terco", 1 / 3), ("um quarto", 0.25),
             ("metade", 0.5), ("meia", 0.5), ("meio", 0.5), ("uma", 1), ("um", 1), ("duas", 2), ("dois", 2),
             ("tres", 3), ("quatro", 4), ("cinco", 5), ("seis", 6)]
UNITS = [
    ("tbsp", r"colher(es)? (de )?sopa|colherada"),
    ("tsp", r"colher(es)? (de )?(cha|cafe|sobremesa)|colherzinha"),
    ("cup", r"xicaras?"),
    ("glass", r"copos?"),
    ("slice", r"fatias?"),
    ("can", r"latas?|latinhas?"),
    ("ladle", r"conchas?"),
    ("scoop", r"scoops?|dosador(es)?|doses?|medidas?"),
    ("unit", r"unidades?|\bun\b|gomos?|pedacos?|bifes?|files?|barras?|potes?|pacotes?|capsulas?|comprimidos?"),
]
# Grams of a household measure when the food has no portion of that name (an estimate, said in the reply)
HOUSEHOLD_G = {"tbsp": 15, "tsp": 5, "cup": 240, "glass": 200, "can": 350, "ladle": 100}
# How each measure is named in openNutrition's portions (USDA in English, labels in Portuguese)
SERVING_WORDS = {
    "tbsp": r"\btbsp\b|tablespoon|colher de sopa", "tsp": r"\btsp\b|teaspoon|colher de cha",
    "cup": r"\bcup\b|xicara", "glass": r"\bglass\b|copo", "slice": r"\bslice\b|fatia", "can": r"\bcan\b|lata",
    "ladle": r"ladle|concha", "scoop": r"scoop|dosador|\bdose|serving|porcao",
    "unit": r"\b(unidade|unit|link|medium|piece|each|item|fruit|egg|bar|stick|patty|steak|fillet|gomo|pedaco|"
            r"banana|slice|sandwich|bun|roll|cookie|biscoito)\b",
}


def parse_amount(text: Any) -> tuple[float | None, str | None, float | None]:
    """(count, measure, grams) from what the person said: '170 g' -> grams 170; 'metade' -> (0.5,
    'unit'); '1 colher de sopa' -> (1, 'tbsp'); '2 ovos' -> (2, 'unit'); nothing -> (None, None, None)."""
    t = plain(text)
    if not t:
        return None, None, None
    m = re.search(r"(\d+(?:[.,]\d+)?)\s*(kg|quilos?|g|gr|gramas?|ml|mililitros?|l|litros?)\b", t)
    if m:
        value = float(m[1].replace(",", "."))
        return None, None, value * (1000 if m[2] in ("kg", "quilo", "quilos", "l", "litro", "litros") else 1)
    count = None
    m = re.search(r"\b(\d+)\s*/\s*(\d+)\b", t)
    if m and int(m[2]):
        count = int(m[1]) / int(m[2])
    elif m := re.search(r"\b(\d+(?:[.,]\d+)?)\b", t):
        count = float(m[1].replace(",", "."))
        if re.search(r"\be (meia|meio)\b", t):
            count += 0.5
    else:
        for word, value in NUM_WORDS:
            if re.search(rf"\b{word}\b", t):
                count = value
                break
    unit = next((u for u, pattern in UNITS if re.search(pattern, t)), None)
    if count is None and unit:
        count = 1.0
    if count is not None and unit is None:
        unit = "unit"
    return count, unit, None


# A catalogue portion named by one English word, said in Portuguese in the reply ("2 × unidade de 20 g")
PT_PORTION = {"unit": "unidade", "each": "unidade", "item": "unidade", "piece": "pedaço", "link": "gomo",
              "slice": "fatia", "cup": "xícara", "tbsp": "colher de sopa", "tablespoon": "colher de sopa",
              "tsp": "colher de chá", "teaspoon": "colher de chá", "glass": "copo", "can": "lata", "bar": "barra",
              "stick": "barra", "egg": "ovo", "fruit": "fruta", "patty": "hambúrguer", "steak": "bife",
              "fillet": "filé", "bun": "pão", "roll": "pão", "cookie": "biscoito", "sandwich": "sanduíche",
              "small": "pequena", "medium": "média", "large": "grande", "serving": "porção", "scoop": "scoop"}


def portion_name(label: Any, one: bool = False) -> str:
    """'1 unit' -> '1 unidade', 'links' -> 'gomos'; a longer label stays as the catalogue has it.
    one=True: a single unit's name, without the count ('3 links' -> 'gomo', '1 cup, chopped' ->
    'cup, chopped')."""
    text = str(label or "").strip()
    if one:
        text = re.sub(r"^\d+(?:[.,]\d+)?\s+", "", text)
        w = text.lower()
        for base in (w, w[:-1] if w.endswith("s") else "", w[:-2] if w.endswith("es") else ""):
            if base in PT_PORTION:
                return PT_PORTION[base]
        return text
    m = re.fullmatch(r"(\d+(?:[.,]\d+)?\s+)?([A-Za-z]+)", text)
    if not m:
        return text
    w = m[2].lower()
    for base, plural in ((w, False), (w[:-1], True), (w[:-2], True)):
        if base in PT_PORTION and (not plural or w.endswith("s")):
            word = PT_PORTION[base]
            if plural:
                word = word[:-2] + "ães" if word.endswith("ão") else word if word.endswith("s") else word + "s"
            return (m[1] or "") + word
    return text


def per_unit(serving: dict) -> float:
    """Grams of one of a portion's units: "3 links" of 60 g is 20 g a link."""
    grams = float(serving.get("quantity") or 0)
    m = re.match(r"\s*(\d+(?:[.,]\d+)?)", str(serving.get("label") or ""))
    n = float(m[1].replace(",", ".")) if m else 1.0
    return grams / n if n > 0 else grams


def worded(serving: dict) -> bool:
    """A portion with a name in words ("1 link"), not a weight ("50.0g") nor an FNDDS code ("64744")."""
    label = plain(serving.get("label"))
    return (serving.get("unit") == "g" and float(serving.get("quantity") or 0) > 0
            and bool(re.search(r"[a-z]{2,}", label)) and not re.fullmatch(r"[\d.,]+\s*(g|ml|oz)", label))


def serving_for(servings: list[dict], unit: str | None) -> dict | None:
    """The food's portion for a measure ('tbsp', 'unit'...), or its usual one for 'unit'/None."""
    named = [s for s in servings or [] if isinstance(s, dict) and worded(s)]
    if unit and unit in SERVING_WORDS:
        hit = next((s for s in named if re.search(SERVING_WORDS[unit], plain(s.get("label")))), None)
        if hit:
            return hit
    if unit in (None, "unit", "scoop"):
        return next((s for s in named if not re.search(r"\b(cup|tbsp|tsp|oz|lb|xicara|colher)\b",
                                                         plain(s.get("label")))), None)
    return None


def fmt(value: Any) -> str:
    """A number the Brazilian way: 43,5 and 170."""
    v = float(value or 0)
    text = f"{v:.1f}".rstrip("0").rstrip(".") if abs(v - round(v)) > 0.05 else str(int(round(v)))
    return text.replace(".", ",")


# ---------------------------------------------------------------- meals, days and times

MEAL_PATTERNS = [
    (r"cafe da tarde|lanches?|lanchinho|merenda|ceia|pre[ -]?treino|pos[ -]?treino|snacks?", "snacks"),
    (r"cafe( da manha)?|desjejum|breakfast", "breakfast"),
    (r"almoc[oa]|lunch", "lunch"),
    (r"janta(r)?|dinner", "dinner"),
    (r"bebidas?", "drinks"),
]


def meal_in(text: Any) -> str | None:
    """The meal a message names, wherever it is ("foi no almoço" -> lunch)."""
    t = plain(text)
    for pattern, slot in MEAL_PATTERNS:
        if re.search(rf"\b({pattern})\b", t):
            return slot
    return None


def meal_day(slot: str | None, now: datetime, given: bool) -> date:
    """Today, but before 04:00 a breakfast, lunch or dinner without a date is yesterday's."""
    if not given and now.hour < 4 and slot in ("breakfast", "lunch", "dinner"):
        return now.date() - timedelta(days=1)
    return now.date()


def time_for(slot: str | None, now: datetime, day: date) -> str | None:
    """The message's time, for an item of today eaten now: not for another day, nor for a meal
    that already passed (rule 8, Gabriel 2026-12-09)."""
    if day != now.date():
        return None
    lo, hi = WINDOWS.get(slot or "", (0, 24 * 60))
    minute = now.hour * 60 + now.minute
    return now.strftime("%H:%M") if lo <= minute < hi else None


def day_label(day: str | date, today: date) -> str:
    d = date.fromisoformat(day) if isinstance(day, str) else day
    if d == today:
        return "hoje"
    if d == today - timedelta(days=1):
        return "ontem"
    return d.strftime("%d/%m")


# ---------------------------------------------------------------- answers

YES = re.compile(r"^(sim|s|pode|isso|ok|okay|confirmo|confirma|confirmado|salva|salve|salvar|registra|registre|"
                 r"lanca|lance|beleza|blz|certo|correto|exato|perfeito|manda|bora|claro|positivo|yes|ta bom|"
                 r"ta certo|esta certo|tudo certo)\b")  # the same words as pipa-llm-log's YES
NOT_YES = re.compile(r"\b(nao|nem|errad\w*|corrig\w*|troca\w*|muda\w*|tira\w*|faltou|falta|menos|mas|porem|espera)\b")
SAVE_NOW = re.compile(r"\b(pode (salvar|lancar|registrar|adicionar)|(e|depois) (salva|lanca|registra)|"
                      r"salva (tudo|isso|ai)|lanca (tudo|isso|ai))\b")
UNDO = re.compile(r"^(desfaz|desfazer|desfaca|cancela|cancelar|apaga|apagar)( (isso|tudo|o ultimo|a ultima|"
                  r"o que (voce )?(salvou|lancou)|esse lancamento))?$")
UNDO_ANY = re.compile(r"\b(desfa\w+|cancel\w*|apag\w*|remov\w*|tir\w+|exclu\w*|delet\w*|troc\w*|substitu\w*)\b")
MEAL_ONLY = re.compile(r"^((foi|era|e|eh) )?((no|na|de|do|da|pro|pra) )?(cafe( da (manha|tarde))?|almoco|janta(r)?|"
                       r"lanches?|lanche da (manha|tarde)|ceia|pre[ -]?treino|pos[ -]?treino)$")
NUMBERS_ONLY = re.compile(r"^(opcao |a |o |numero )?\d{1,2}((\s*(,|e|/|\s)\s*)\d{1,2})*$")


def is_yes(text: Any) -> bool:
    t = re.sub(r"[!.?\s]+$", "", plain(text))
    if t in ("👍", "✅"):
        return True
    return bool(YES.match(t)) and not NOT_YES.search(t)


def says_save(text: Any) -> bool:
    """'corrija e depois pode salvar': a change and the yes in one message (rule 13)."""
    return bool(SAVE_NOW.search(plain(text)))


def answer_kind(text: Any) -> str | None:
    """'undo', 'answer' (a yes, numbers or just a meal) or None: what pipa-llm-log sends straight to
    diario(acao='responder') when a question is open. Kept in step with its copy there."""
    t = re.sub(r"[!.?\s]+$", "", plain(text))
    if UNDO.match(t):
        return "undo"
    if is_yes(t) or NUMBERS_ONLY.match(t) or MEAL_ONLY.match(t):
        return "answer"
    return None


def numbers(text: Any) -> list[int]:
    """The numbers in an answer, in order, without amounts ('2 e 1' -> [2, 1]; '40 g' -> [])."""
    t = re.sub(r"\d+(?:[.,]\d+)?\s*(kg|g|gr|gramas?|ml)\b", " ", plain(text))
    return [int(n) for n in re.findall(r"\b\d{1,2}\b", t)]


# ---------------------------------------------------------------- files

def state_dir() -> Path:
    return Path(os.environ.get("PIPA_STATE_DIR") or "~/.local/state/pipa").expanduser()


def draft_path(session: str) -> Path:
    """Where this conversation's draft is kept; pipa-llm-log reads it too."""
    return state_dir() / "rascunho" / (hashlib.sha1(session.encode()).hexdigest()[:16] + ".json")


def new_draft(session: str) -> dict:
    return {"session": session, "updated": time.time(), "itens": [], "lotes": [], "aberta": False}


def load(session: str) -> dict:
    try:
        d = json.loads(draft_path(session).read_text())
    except (OSError, ValueError):
        return new_draft(session)
    if time.time() - float(d.get("updated") or 0) > DRAFT_MAX_S:
        return new_draft(session)
    return d


def save(draft: dict) -> None:
    draft["updated"] = time.time()
    draft["aberta"] = any(i.get("estado") in OPEN for i in draft.get("itens") or [])
    path = draft_path(draft["session"])
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(draft, ensure_ascii=False))
        tmp.replace(path)
    except OSError:
        pass


def next_number(draft: dict) -> int:
    """The next item's number in the list the person sees: from 1 again once nothing is open and
    nothing was saved for a while ("tira o 2" still means the saved item 2 while it can be undone)."""
    now = time.time()
    live = [int(i.get("n") or 0) for i in draft.get("itens") or [] if i.get("estado") in OPEN + ("pronto", "rotulo")
            or (i.get("estado") == "salvo" and now - float(i.get("salvo_em") or 0) < UNDO_WINDOW_S)]
    return max(live + [0]) + 1


def newest_first(items: list[dict]) -> list[dict]:
    """Open questions in the order they are asked and answered: the latest message's first (a "1"
    answers the newest question), then older ones, each batch in the person's order."""
    def when(i: dict) -> float:
        try:
            return datetime.fromisoformat(str(i.get("msg_time"))).timestamp()
        except ValueError:
            return 0.0
    return [i for _, i in sorted(enumerate(items), key=lambda t: (-when(t[1]), t[0]))]


def aliases_path() -> Path:
    return state_dir() / "apelidos.json"


def aliases() -> dict[str, dict]:
    """What each name the person uses means: {key: {tipo, id, nome, lanche?, porcao?}}. Seeded from
    their diary, and every option they pick is added."""
    try:
        data = json.loads(aliases_path().read_text())
    except (OSError, ValueError):
        return {}
    # keys written by hand ("farofa de ovo") are read as key() makes them ("farofa ovo")
    return {key(k): v for k, v in data.items() if isinstance(v, dict)} if isinstance(data, dict) else {}


def learn(name: str, ref: dict, tipo: str) -> None:
    k = key(name)
    if not k or not ref.get("id"):
        return
    data = aliases()
    old = data.get(k) or {}
    data[k] = {**{x: old[x] for x in ("lanche", "porcao") if x in old},
               "tipo": tipo, "id": ref["id"], "nome": ref.get("name") or name, "aprendido": date.today().isoformat()}
    path = aliases_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1, sort_keys=True))
        tmp.replace(path)
    except OSError:
        pass


# ---------------------------------------------------------------- the reply

def _amount(i: dict) -> str:
    if i.get("tipo") == "suplemento" and not i.get("gramas"):
        n = float(i.get("porcoes") or 1)
        return f"{fmt(n)} dose{'s' if n != 1 else ''}"
    return f"{fmt(i['gramas'])} g" if i.get("gramas") else ""


def short(name: Any, n: int = 48) -> str:
    """A food's name for the reply: TACO's "Carne, bovina, picanha, com gordura, grelhada" is "picanha,
    com gordura, grelhada"."""
    text = re.sub(r"^(Carne, bovina|Carne, suína|Carne, ovina), ", "", str(name or "").strip())
    return text if len(text) <= n else text[:n - 1].rstrip(" ,") + "…"


def _food(i: dict) -> str:
    ref = i.get("ref") or {}
    if not ref.get("name") or i.get("tipo") == "suplemento":
        return ""
    tag = " (TACO)" if ref.get("taco") or ref.get("brand") == "TACO" else ""
    return f" → {short(ref['name'])}{tag}"


def _line(i: dict, number: bool = False) -> str:
    amount = _amount(i)
    kcal = i.get("kcal")
    text = f"{i['nome']}" + (f" {amount}" if amount else "") + (_food(i) if i.get("parse") else "")
    if kcal is not None and round(float(kcal)) > 0:
        text += f" — {fmt(round(float(kcal)))} kcal"
    if i.get("usada"):
        text += f" ({i['usada']})"
    return (f"{i['n']}) " if number else "• ") + text


def _where(i: dict, today: date) -> str:
    day = day_label(i["day"], today)
    at = f", {i['at']}" if i.get("at") else ""
    if i.get("tipo") == "suplemento":
        return f"Suplementos de {day}{at}"
    return f"{MEAL_PT.get(i.get('slot') or '', i.get('slot') or '?').capitalize()} de {day}{at}"


def render(draft: dict, lote: int | None, today: date, head: str = "", extra: list[str] | None = None) -> str:
    """What the person reads: what this batch saved, by meal; a photo list waiting for a yes; then each
    open question once, numbered (rule: one question for all items missing the meal)."""
    items = draft.get("itens") or []
    out = [head] if head else []
    saved = [i for i in items if i.get("estado") == "salvo" and lote is not None and i.get("lote") == lote]
    if saved:
        groups: dict[str, list[dict]] = {}
        for i in saved:
            groups.setdefault(_where(i, today), []).append(i)
        for where, rows in groups.items():
            out.append(f"Salvei — {where}:")
            out += [_line(i, number=True) for i in rows]
    repeated = [i for i in items if i.get("estado") == "repetido" and i.get("lote_pedido") == lote]
    for i in repeated:
        out.append(f"Não lancei de novo: {i['nome']} {_amount(i)} já foi salvo há pouco. Se comeu outro, me diga.")
    photo = [i for i in items if i.get("estado") == "confirmar"]
    if photo:
        where = photo[0]
        meal = MEAL_PT.get(where.get("slot") or "")
        out.append("Vi na foto (estimativa):" if not saved else "Da foto, ainda não salvei:")
        out += [_line(i, number=True) + ("" if i.get("ref") else " (não achei no catálogo)") for i in photo]
        out.append("Corrija pelo número (ex.: \"1 é contrafilé 170 g\", \"tira o 3\") ou diga \"sim\" para lançar"
                   + (f" no {meal} de {day_label(where['day'], today)}." if meal else ", e em qual refeição foi."))
    proposed = [i for i in items if i.get("estado") == "proposto"]
    if proposed:
        groups = {}
        for i in proposed:
            groups.setdefault(_where(i, today) if i.get("slot") or i.get("tipo") == "suplemento" else "", []).append(i)
        for where, rows in groups.items():
            out.append(f"Primeira vez — {where[0].lower() + where[1:]}:" if where else "Primeira vez:")
            for i in rows:
                out.append(_line(i, number=True))
                for k, o in enumerate(i.get("opcoes") or [], 1):
                    kcal = (f" — {fmt(round(o['kcal100'] * i['gramas'] / 100))} kcal" if o.get("kcal100") is not None
                            and i.get("gramas") else "")
                    out.append(f"   {i['n']}{'bc'[k - 1]}) {short(o.get('name'))}" + kcal)
    asks = []
    no_meal = [i for i in items if i.get("estado") == "refeicao"]
    if no_meal and any(i.get("parse") for i in no_meal):    # what each one is, then one question (rule 2)
        out.append("Entendi:")
        for i in no_meal:
            out.append(_line(i, number=True) + (" (primeira vez)" if i.get("novo") else ""))
            for k, o in enumerate(i.get("opcoes") or [], 1):
                out.append(f"   {i['n']}{'bc'[k - 1]}) {short(o.get('name'))}")
        asks.append("• Em qual refeição foi isso? Café da manhã, almoço, lanche ou jantar?")
    elif no_meal:
        names = ", ".join(f"{i['nome']} {_amount(i)}".strip() for i in no_meal)
        asks.append(f"• Em qual refeição foi {names}? Café da manhã, almoço, lanche ou jantar?"
                    if len(no_meal) < 4 else "• Em qual refeição foi isso? Café da manhã, almoço, lanche ou jantar?")
    choose = newest_first([i for i in items if i.get("estado") == "escolher"])
    for i in choose:
        opts = "\n".join(f"   {k}) {o['name'][:70]}" + (f", {o['brand'][:30]}" if o.get("brand") else "")
                          + (f" ({fmt(round(o['kcal100']))} kcal/100 g)" if o.get("kcal100") is not None else "")
                          for k, o in enumerate(i.get("opcoes") or [], 1))
        asks.append(f"• {i['nome']} {_amount(i)}".rstrip() + f" — primeira vez, qual é?\n{opts}")
    for i in items:
        if i.get("estado") == "gramas":
            asks.append(f"• Quantos gramas de {i['nome']}?")
        elif i.get("estado") == "rotulo" and not i.get("avisado"):
            asks.append(f"• {i['n']}) {i['nome']}: {i.get('motivo') or 'não achei no catálogo nem no Open Food Facts'}. "
                        f"Diga o que é com outras palavras (\"{i['n']} é …\") ou mande a foto da tabela nutricional.")
            i["avisado"] = True
    if asks:
        out.append("Falta:" if (saved or photo or proposed or no_meal) else "Antes de lançar:")
        out += asks
        if len(choose) > 1:
            out.append("Responda com os números na ordem (ex.: \"2 e 1\").")
        if choose:
            out.append("Se não for nenhum, diga o nome com a marca ou mande a foto do rótulo.")
    out += extra or []
    if proposed or no_meal:
        n = (proposed or no_meal)[0]["n"]
        alt = next((i for i in proposed if i.get("opcoes")), None)
        examples = ([f"\"{alt['n']}b\""] if alt else []) + [f"\"{n} é …\"", f"\"{n} 150 g\"", f"\"tira o {n}\""]
        out.append(("Diga \"sim\" para lançar" if not no_meal else "Responda a refeição")
                   + ", ou corrija numa mensagem só (" + ", ".join(examples) + "). "
                   "O que você não corrigir eu lanço com a sua resposta.")
    elif saved:
        out.append("Se algo estiver errado, diga \"desfaz\" ou corrija pelo número.")
    return "\n".join(t for t in out if t)


def ready(text: str, note: str = "") -> str:
    """A tool result whose text the proxy sends to the person as it is."""
    return (f"{READY} (pipa-llm-log sends this text to the person as it is; don't repeat or summarize it):\n"
            f"<<<\n{text}\n>>>" + (f"\n{note}" if note else ""))


def ready_text(result: str) -> str | None:
    m = re.search(r"<<<\n(.*?)\n>>>", result or "", re.S)
    return m[1] if result.startswith(READY) and m else None
