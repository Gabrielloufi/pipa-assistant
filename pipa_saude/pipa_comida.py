"""PIPA-52: how PiPA reads a food message and finds what each item is, without the model.

- parse(): a Brazilian Portuguese message ("80g brócolis\\n150g purê\\nAlmoço de ontem\\n\\nMinha janta foi um
  hambúrguer e uma porção de batata frita pequena") becomes groups by meal and day, each item with its
  name, amount, preparation and brand.
- Food / score(): whether a food from the catalogue, the TACO or the person's history is the same food as
  an item, and how good a fit it is. A food without every word the person said (or the word's English, for
  the USDA's names) is never offered (2026-12-15: "purê de batata" offered "Almôndega de patinho",
  "picanha" a "Farofa sabor picanha").
- parse_answer(): what an answer to the diary's list asks for ("sim", "3 é purê com manteiga", "tira o 2",
  "5 200 g", "e bacon à parte").

Pure logic, no I/O: pipa_saude makes the calls.
"""
from __future__ import annotations

import re
import unicodedata
from datetime import date, datetime, timedelta
from typing import Any

import pipa_lancar as L
import pipa_taco as T


def norm(text: Any) -> str:
    """Plain words in the singular, the way every comparison here sees a name."""
    return " ".join(L._singular(w) for w in L.words(text))


def flat(text: Any) -> str:
    """Lowercase ASCII with every non-letter as a space: 'home-prepared' -> 'home prepared'."""
    t = unicodedata.normalize("NFKD", str(text or "")).encode("ascii", "ignore").decode().lower()
    return " " + re.sub(r"[^a-z0-9]+", " ", t).strip() + " "


STOP = L.STOP | {"e", "ou", "sem", "tipo", "estilo", "pouco", "pouca", "bem", "mais"}

# ---------------------------------------------------------------- preparations

# The person's word -> a preparation code. Feminine and plural forms are folded before the lookup.
PREP_WORDS = {
    "cozido": "cozido", "cozinhado": "cozido", "fervido": "cozido", "vapor": "cozido", "ensopado": "cozido",
    "grelhado": "grelhado", "chapa": "grelhado", "brasa": "grelhado", "churrasco": "grelhado",
    "frito": "frito", "assado": "assado", "forno": "assado", "cru": "cru", "mexido": "mexido",
    "caseiro": "caseiro", "integral": "integral", "desnatado": "desnatado", "light": "light", "zero": "light",
    "refogado": "refogado", "empanado": "empanado", "milanesa": "empanado", "duplo": "duplo", "double": "duplo",
    "magro": "magro", "cozida": "cozido", "crua": "cru",
}
# How each preparation shows in a food's name: Portuguese (TACO, the person's own foods), English (USDA)
PREP_NAMES = {
    "cozido": (["cozido", "cozida", "cozidos", "cozidas", "vapor"], ["cooked", "boiled", "steamed", "stewed"]),
    "grelhado": (["grelhado", "grelhada"], ["grilled", "broiled"]),
    "frito": (["frito", "frita", "fritos", "fritas"], ["fried", "fries"]),
    "assado": (["assado", "assada"], ["baked", "roasted", "roast"]),
    "cru": (["cru", "crua", "crus", "cruas"], ["raw"]),
    "mexido": (["mexido", "mexidos"], ["scrambled"]),
    "caseiro": (["caseiro", "caseira"], ["home prepared", "homemade"]),
    "integral": (["integral"], ["whole wheat", "whole grain", "brown"]),
    "desnatado": (["desnatado", "desnatada"], ["skim", "nonfat", "fat free"]),
    "light": (["light"], ["light", "reduced fat", "low fat", "lowfat"]),
    "refogado": (["refogado", "refogada"], ["sauteed", "stir fried"]),
    "empanado": (["milanesa", "empanado", "empanada"], ["breaded"]),
    "duplo": (["duplo"], ["double"]),
    "magro": (["sem gordura"], ["lean only"]),
}
COOKED = {"cozido", "grelhado", "frito", "assado", "refogado", "empanado", "mexido"}
COOKING = COOKED | {"cru"}
QUALIFIERS = {"duplo", "integral", "desnatado", "light", "empanado"}    # another food, not another way of cooking
# Foods eaten raw as they are: no preference for a cooked version
RAW_OK = {"alface", "tomate", "pepino", "rucula", "agriao", "cebola", "banana", "maca", "laranja", "mamao", "manga",
          "uva", "morango", "abacaxi", "melancia", "melao", "abacate", "pera", "kiwi", "limao", "goiaba", "maracuja",
          "coco", "acai", "castanha", "amendoim", "nozes", "amendoa", "chia", "linhaca", "aveia", "granola", "mel",
          "leite", "iogurte", "queijo", "presunto", "requeijao", "manteiga", "azeite", "agua", "suco", "cafe", "cha",
          "whey", "inulina", "creatina", "chocolate", "pao", "biscoito", "bolacha", "cereal", "sorvete", "bolo",
          "cerveja", "vinho", "refrigerante", "pera", "ameixa", "tamara", "uva passa", "salame", "mortadela",
          "peito peru", "agua coco", "suco laranja"}


def prep_code(word: str) -> str | None:
    w = L._singular(word)
    if w in PREP_WORDS:
        return PREP_WORDS[w]
    if w.endswith("a") and w[:-1] + "o" in PREP_WORDS:
        return PREP_WORDS[w[:-1] + "o"]
    return None


# ---------------------------------------------------------------- Portuguese -> English

# A Portuguese word or phrase (plain, singular) -> what the USDA's English names have for it. Phrases are
# read before single words: "batata doce" is sweet potato, not "potato" + "sweet".
EN_RAW = {
    "batata": ["potato"], "pure": ["mashed", "puree"], "brocolis": ["broccoli"], "cenoura": ["carrot"],
    "arroz": ["rice"], "feijao": ["bean"], "lentilha": ["lentil"], "ervilha": ["pea"], "grao de bico": ["chickpea", "garbanzo"],
    "soja": ["soy"], "frango": ["chicken"], "galinha": ["chicken"], "peito": ["breast"], "coxa": ["drumstick", "leg"],
    "sobrecoxa": ["thigh"], "asa": ["wing"], "carne": ["beef", "meat"], "bovina": ["beef"], "boi": ["beef"],
    "porco": ["pork"], "suino": ["pork"], "suina": ["pork"], "ovo": ["egg"], "clara": ["egg white"], "gema": ["yolk"],
    "leite": ["milk"], "queijo": ["cheese"], "iogurte": ["yogurt"], "manteiga": ["butter"], "requeijao": ["cream cheese"],
    "creme de leite": ["cream"], "pao": ["bread", "bun", "roll"], "torrada": ["toast"], "biscoito": ["cookie", "cracker", "biscuit"],
    "bolacha": ["cookie", "cracker"], "macarrao": ["pasta", "spaghetti", "macaroni", "noodle"], "lasanha": ["lasagna"],
    "pizza": ["pizza"], "hamburguer": ["hamburger", "burger", "patty"], "cheeseburguer": ["cheeseburger"],
    "cheeseburger": ["cheeseburger"], "cheese burguer": ["cheeseburger"], "cheese burger": ["cheeseburger"],
    "x burguer": ["cheeseburger"], "x burger": ["cheeseburger"], "xburguer": ["cheeseburger"], "bacon": ["bacon"],
    "salsicha": ["frankfurter", "hot dog", "sausage"], "cachorro quente": ["hot dog"], "linguica": ["sausage"],
    "presunto": ["ham"], "peru": ["turkey"], "peito de peru": ["turkey breast"], "mortadela": ["bologna"],
    "salame": ["salami"], "peixe": ["fish"], "atum": ["tuna"], "salmao": ["salmon"], "tilapia": ["tilapia"],
    "camarao": ["shrimp"], "sardinha": ["sardine"], "bacalhau": ["cod"], "alface": ["lettuce"], "tomate": ["tomato"],
    "cebola": ["onion"], "alho": ["garlic"], "pepino": ["cucumber"], "abobrinha": ["zucchini", "squash"],
    "abobora": ["pumpkin", "squash"], "berinjela": ["eggplant"], "couve": ["kale", "collard"], "espinafre": ["spinach"],
    "repolho": ["cabbage"], "couve flor": ["cauliflower"], "vagem": ["green bean", "snap bean"], "milho": ["corn"],
    "beterraba": ["beet"], "chuchu": ["chayote"], "quiabo": ["okra"], "pimentao": ["pepper"], "cogumelo": ["mushroom"],
    "rucula": ["arugula"], "banana": ["banana"], "maca": ["apple"], "laranja": ["orange"], "mamao": ["papaya"],
    "manga": ["mango"], "uva": ["grape"], "morango": ["strawberry"], "abacaxi": ["pineapple"],
    "melancia": ["watermelon"], "melao": ["melon"], "abacate": ["avocado"], "pera": ["pear"], "kiwi": ["kiwi"],
    "limao": ["lemon", "lime"], "goiaba": ["guava"], "maracuja": ["passion"], "coco": ["coconut"], "acai": ["acai"],
    "aveia": ["oat"], "granola": ["granola"], "chia": ["chia"], "linhaca": ["flax"], "amendoim": ["peanut"],
    "castanha": ["nut", "cashew"], "castanha do para": ["brazil nut", "brazilnut"], "noz": ["walnut"],
    "amendoa": ["almond"], "mel": ["honey"], "acucar": ["sugar"], "chocolate": ["chocolate"],
    "sorvete": ["ice cream"], "bolo": ["cake"], "cafe": ["coffee"], "cha": ["tea"], "suco": ["juice"],
    "refrigerante": ["soda", "carbonated", "cola"], "cerveja": ["beer"], "vinho": ["wine"], "agua": ["water"],
    "agua de coco": ["coconut water"], "azeite": ["olive oil"], "oleo": ["oil"], "maionese": ["mayonnaise"],
    "ketchup": ["ketchup", "catsup"], "mostarda": ["mustard"], "molho": ["sauce", "gravy"], "mandioca": ["cassava"],
    "aipim": ["cassava"], "macaxeira": ["cassava"], "farinha": ["flour"], "tapioca": ["tapioca"],
    "cuscuz": ["couscous"], "polenta": ["polenta"], "inhame": ["taro"], "cara": ["yam"], "batata doce": ["sweet potato"],
    "sushi": ["sushi"], "temaki": ["sushi"], "estrogonofe": ["stroganoff"], "strogonoff": ["stroganoff"],
    "panqueca": ["pancake", "crepe"], "crepe": ["crepe"], "omelete": ["omelet"], "sanduiche": ["sandwich"],
    "wrap": ["wrap"], "batata frita": ["french fries"], "pure de batata": ["mashed potato", "potato mashed", "potatoes mashed"],
    "carne moida": ["ground beef"], "peito de frango": ["chicken breast"], "file de frango": ["chicken breast"],
    "file mignon": ["tenderloin"], "contra file": ["strip steak", "top loin"], "contrafile": ["strip steak", "top loin"],
    "picanha": ["top sirloin cap"], "alcatra": ["top sirloin"], "fraldinha": ["flank"], "maminha": ["tri tip"],
    "patinho": ["round"], "costela": ["rib"], "lombo": ["loin"], "acem": ["chuck"], "cupim": ["hump"],
    "pastel": ["pastry", "turnover"], "coxinha": ["croquette"], "pao de queijo": ["cheese bread"],
    "nugget": ["nugget"], "batata palha": ["potato sticks"], "pipoca": ["popcorn"], "granola": ["granola"],
    "cereal": ["cereal"], "waffle": ["waffle"], "donut": ["doughnut"], "rosquinha": ["doughnut"],
    "calabresa": ["pepperoni", "sausage"], "coca": ["cola"], "coca cola": ["cola"], "guarana": ["guarana"],
    "xburguer": ["cheeseburger"], "xburger": ["cheeseburger"], "xbacon": ["cheeseburger"], "xsalada": ["cheeseburger"],
    "xtudo": ["cheeseburger"], "xegg": ["cheeseburger"], "salada": ["salad"], "vinagrete": ["pico de gallo", "salsa"],
    "kibe": ["kibbe"], "quibe": ["kibbe"],
    "frango frito": ["chicken fried"], "carne de porco": ["pork"], "lombo de porco": ["pork loin"],
    "file de peixe": ["fish fillet"], "pao integral": ["whole wheat bread"], "pao de forma": ["white bread"],
}
def kn(text: Any) -> str:
    """A name as the lexicon keeps it: plain, singular, without stopwords ("água de coco" -> "agua coco")."""
    return " ".join(w for w in norm(text).split() if w not in STOP)


EN = {kn(k): v for k, v in EN_RAW.items()}
# English words that are foods: "Fruit butter" is not butter, "Crab salad" not a salad (head-final names)
EN_FOODS = {w for v in EN_RAW.values() for t in v for w in t.split() if len(w) >= 3} - {
    "top", "cap", "whole", "white", "black", "red", "green", "sweet", "fresh", "dried", "plain", "mashed",
    "ground", "double", "large", "small", "medium", "lean", "fat", "cooked", "raw", "fried", "boiled", "grilled",
    "roasted", "baked", "steak", "with", "and", "the", "drink", "juice", "sauce", "powder", "mix", "style", "low",
    "free", "skim", "nonfat", "instant", "regular", "light", "brown", "yellow", "dark", "hot", "cold", "iced"} | {
    "fruit", "crab", "lobster", "tuna", "seafood", "chicken", "turkey", "egg", "ham", "apple", "cherry", "apricot",
    "almond", "cashew", "cocoa", "chocolate", "garlic", "herb", "onion", "macaroni", "pasta", "potato", "corn"}
PHRASES = sorted((k for k in EN if " " in k), key=lambda k: -len(k.split()))

# Ready-made portions and defaults, by the food's name (plain, singular). g: one unit or the usual portion;
# nome: how the reply says it; busca: English words for the USDA when its name is better than the TACO's;
# prep: the preparation to prefer when none was said; tamanhos: P/M/G portions.
PORTIONS_RAW = {
    "pure de batata": {"g": 150, "nome": "1 porção", "busca": "potatoes mashed home-prepared", "prep": "caseiro"},
    "pure": {"g": 150, "nome": "1 porção", "busca": "potatoes mashed home-prepared", "prep": "caseiro", "como": "pure de batata"},
    "batata frita": {"g": 100, "nome": "1 porção", "busca": "potato french fries",
                     "tamanhos": {"pequeno": 80, "medio": 115, "grande": 150}},
    "fritas": {"g": 100, "nome": "1 porção", "busca": "potato french fries", "como": "batata frita",
               "tamanhos": {"pequeno": 80, "medio": 115, "grande": 150}},
    "picanha": {"g": 150, "nome": "1 porção", "prep": "grelhado"},
    "contra file": {"g": 150, "nome": "1 bife", "prep": "grelhado"},
    "contrafile": {"g": 150, "nome": "1 bife", "prep": "grelhado", "como": "contra file"},
    "file mignon": {"g": 150, "nome": "1 bife", "prep": "grelhado"},
    "alcatra": {"g": 150, "nome": "1 bife", "prep": "grelhado"}, "maminha": {"g": 150, "nome": "1 porção", "prep": "grelhado"},
    "fraldinha": {"g": 150, "nome": "1 porção", "prep": "cozido"}, "patinho": {"g": 120, "nome": "1 bife", "prep": "grelhado"},
    "bife": {"g": 120, "nome": "1 bife", "prep": "grelhado", "como": "contra file"},
    "carne moida": {"g": 100, "nome": "1 porção", "prep": "cozido"},
    "frango": {"g": 120, "nome": "1 filé", "prep": "grelhado", "como": "peito de frango"},
    "peito de frango": {"g": 120, "nome": "1 filé", "prep": "grelhado"},
    "file de frango": {"g": 120, "nome": "1 filé", "prep": "grelhado", "como": "peito de frango"},
    "arroz": {"g": 150, "nome": "1 porção (4 colheres de sopa)", "prep": "cozido"},
    "arroz integral": {"g": 150, "nome": "1 porção", "prep": "cozido"},
    "feijao": {"g": 140, "nome": "1 concha", "prep": "cozido"}, "lentilha": {"g": 100, "nome": "1 concha", "prep": "cozido"},
    "brocolis": {"g": 80, "nome": "1 porção", "prep": "cozido"}, "cenoura": {"g": 60, "nome": "1 porção", "prep": "cozido"},
    "abobrinha": {"g": 80, "nome": "1 porção", "prep": "cozido"}, "couve flor": {"g": 80, "nome": "1 porção", "prep": "cozido"},
    "vagem": {"g": 60, "nome": "1 porção", "prep": "cozido"}, "batata": {"g": 150, "nome": "1 batata média", "prep": "cozido"},
    "batata doce": {"g": 150, "nome": "1 porção", "prep": "cozido"}, "mandioca": {"g": 150, "nome": "1 porção", "prep": "cozido"},
    "ovo": {"g": 50, "nome": "1 ovo", "prep": "cozido"}, "ovo mexido": {"g": 60, "nome": "1 ovo", "busca": "egg whole cooked scrambled"},
    "ovo frito": {"g": 50, "nome": "1 ovo"}, "omelete": {"g": 120, "nome": "1 omelete"},
    "pao frances": {"g": 50, "nome": "1 pão"}, "pao": {"g": 50, "nome": "1 pão", "como": "pao frances"},
    "pao de queijo": {"g": 25, "nome": "1 pão de queijo"}, "pao de forma": {"g": 25, "nome": "1 fatia"},
    "pao de hamburguer": {"g": 60, "nome": "1 pão"}, "torrada": {"g": 10, "nome": "1 torrada"},
    "tapioca": {"g": 100, "nome": "1 tapioca"}, "cuscuz": {"g": 150, "nome": "1 porção"},
    "banana": {"g": 80, "nome": "1 banana média"}, "banana prata": {"g": 70, "nome": "1 banana média"},
    "maca": {"g": 130, "nome": "1 maçã média"}, "laranja": {"g": 140, "nome": "1 laranja"},
    "mamao": {"g": 150, "nome": "1 fatia"}, "manga": {"g": 150, "nome": "1 porção"}, "pera": {"g": 130, "nome": "1 pera"},
    "morango": {"g": 12, "nome": "1 morango"}, "uva": {"g": 5, "nome": "1 uva"},
    "queijo": {"g": 20, "nome": "1 fatia"}, "queijo cheddar": {"g": 20, "nome": "1 fatia"}, "cheddar": {"g": 20, "nome": "1 fatia"},
    "presunto": {"g": 15, "nome": "1 fatia"}, "peito de peru": {"g": 15, "nome": "1 fatia"},
    "bacon": {"g": 8, "nome": "1 fatia", "prefere": "bacon ns as to type of meat"},
    "leite": {"g": 200, "nome": "1 copo", "kcal": (25, 100), "busca": "milk whole", "prefere": "milk whole"}, "iogurte": {"g": 170, "nome": "1 pote"}, "cafe": {"g": 50, "nome": "1 xícara"},
    "suco": {"g": 250, "nome": "1 copo"}, "suco de laranja": {"g": 250, "nome": "1 copo"},
    "agua de coco": {"g": 300, "nome": "1 copo"}, "refrigerante": {"g": 350, "nome": "1 lata"},
    "cerveja": {"g": 350, "nome": "1 lata"}, "vinho": {"g": 150, "nome": "1 taça"},
    "mel": {"g": 15, "nome": "1 colher de sopa"}, "azeite": {"g": 13, "nome": "1 colher de sopa"},
    "manteiga": {"g": 10, "nome": "1 ponta de faca"}, "requeijao": {"g": 15, "nome": "1 colher de sopa"},
    "aveia": {"g": 15, "nome": "1 colher de sopa"}, "granola": {"g": 40, "nome": "1 porção"}, "chia": {"g": 10, "nome": "1 colher de sopa"},
    "chocolate": {"g": 25, "nome": "1 quadradinho grande"},
    "cheeseburguer": {"g": 220, "nome": "1 sanduíche", "busca": "cheeseburger from fast food", "fast": True},
    "cheeseburger": {"g": 220, "nome": "1 sanduíche", "busca": "cheeseburger from fast food", "como": "cheeseburguer", "fast": True},
    "cheese burguer": {"g": 220, "nome": "1 sanduíche", "busca": "cheeseburger from fast food", "como": "cheeseburguer", "fast": True},
    "cheese burger": {"g": 220, "nome": "1 sanduíche", "busca": "cheeseburger from fast food", "como": "cheeseburguer", "fast": True},
    "x burguer": {"g": 220, "nome": "1 sanduíche", "busca": "cheeseburger from fast food", "como": "cheeseburguer", "fast": True},
    "x burger": {"g": 220, "nome": "1 sanduíche", "busca": "cheeseburger from fast food", "como": "cheeseburguer", "fast": True},
    "xburguer": {"g": 220, "nome": "1 sanduíche", "busca": "cheeseburger from fast food", "como": "cheeseburguer", "fast": True},
    "x salada": {"g": 250, "nome": "1 sanduíche", "busca": "cheeseburger with lettuce and tomato", "como": "cheeseburguer"},
    "x bacon": {"g": 240, "nome": "1 sanduíche", "busca": "cheeseburger from fast food", "como": "cheeseburguer", "com": ["bacon"], "fast": True},
    "x egg": {"g": 260, "nome": "1 sanduíche", "busca": "cheeseburger from fast food", "como": "cheeseburguer", "com": ["ovo"]},
    "x tudo": {"g": 330, "nome": "1 sanduíche", "busca": "cheeseburger from fast food", "como": "cheeseburguer",
               "com": ["bacon", "ovo", "presunto"]},
    "hamburguer": {"g": 90, "nome": "1 hambúrguer", "prep": "grelhado"},
    "cachorro quente": {"g": 150, "nome": "1 cachorro-quente", "busca": "hot dog on bun"},
    "hot dog": {"g": 150, "nome": "1 cachorro-quente", "busca": "hot dog on bun", "como": "cachorro quente"},
    "pizza": {"g": 110, "nome": "1 fatia", "busca": "pizza cheese regular crust"},
    "sushi": {"g": 30, "nome": "1 peça", "busca": "sushi"}, "temaki": {"g": 130, "nome": "1 temaki", "busca": "sushi roll"},
    "lasanha": {"g": 250, "nome": "1 porção", "busca": "lasagna with meat"},
    "estrogonofe": {"g": 200, "nome": "1 porção"}, "strogonoff": {"g": 200, "nome": "1 porção", "como": "estrogonofe"},
    "feijoada": {"g": 300, "nome": "1 concha grande"}, "coxinha": {"g": 80, "nome": "1 coxinha"},
    "pastel": {"g": 80, "nome": "1 pastel", "prep": "frito"}, "esfiha": {"g": 70, "nome": "1 esfiha"},
    "quibe": {"g": 80, "nome": "1 quibe", "prep": "frito"}, "empada": {"g": 60, "nome": "1 empada"},
    "acai": {"g": 300, "nome": "1 tigela (300 ml)", "prefere": "xarope de guarana"}, "sorvete": {"g": 60, "nome": "1 bola"},
    "bolo": {"g": 60, "nome": "1 fatia"}, "nugget": {"g": 18, "nome": "1 nugget", "busca": "chicken nuggets"},
    "salada": {"g": 80, "nome": "1 prato de salada", "busca": "lettuce salad",
               "prefere": "lettuce salad with assorted vegetables including tomatoes"},
    "alface": {"g": 20, "nome": "1 porção de folhas"}, "tomate": {"g": 40, "nome": "meio tomate"},
    "pepino": {"g": 40, "nome": "meio pepino"}, "rucula": {"g": 15, "nome": "1 porção de folhas"},
    "cebola": {"g": 20, "nome": "1 porção"}, "vinagrete": {"g": 40, "nome": "2 colheres de sopa"},
    "couve": {"g": 40, "nome": "1 porção", "prep": "refogado"}, "farofa": {"g": 30, "nome": "2 colheres de sopa"},
    "batata palha": {"g": 20, "nome": "1 porção"}, "coca": {"g": 350, "nome": "1 lata", "busca": "cola"},
    "coca cola": {"g": 350, "nome": "1 lata", "busca": "cola", "como": "coca"},
    "guarana": {"g": 350, "nome": "1 lata"}, "kibe": {"g": 80, "nome": "1 quibe", "prep": "frito", "como": "quibe"},
    "esfirra": {"g": 70, "nome": "1 esfiha", "como": "esfiha"},
    "xburguer": {"g": 220, "nome": "1 sanduíche", "busca": "cheeseburger from fast food", "fast": True},
    "xburger": {"g": 220, "nome": "1 sanduíche", "busca": "cheeseburger from fast food", "fast": True},
    "xsalada": {"g": 250, "nome": "1 sanduíche", "busca": "cheeseburger from fast food", "fast": True},
    "xbacon": {"g": 240, "nome": "1 sanduíche", "busca": "cheeseburger from fast food", "fast": True, "com": ["bacon"]},
    "xegg": {"g": 260, "nome": "1 sanduíche", "busca": "cheeseburger from fast food", "fast": True, "com": ["ovo"]},
    "xtudo": {"g": 330, "nome": "1 sanduíche", "busca": "cheeseburger from fast food", "fast": True,
              "com": ["bacon", "ovo", "presunto"]},
    "pizza calabresa": {"g": 110, "nome": "1 fatia", "busca": "pizza with pepperoni regular crust"},
}
PORTIONS = {kn(k): v for k, v in PORTIONS_RAW.items()}

# What 'com X' adds to a sandwich or a dish when its catalogue food doesn't have X: (name said, grams)
ADDONS = {"bacon": ("bacon", 16), "ovo": ("ovo frito", 50), "queijo": ("queijo", 20), "cheddar": ("queijo cheddar", 20),
          "catupiry": ("requeijão", 20), "presunto": ("presunto", 15), "maionese": ("maionese", 12),
          "ketchup": ("ketchup", 12), "barbecue": ("molho barbecue", 15), "manteiga": ("manteiga", 5),
          "requeijao": ("requeijão", 15), "leite": ("leite", 60), "acucar": ("açúcar", 5), "mel": ("mel", 10)}
# 'com X' that is a side, not another food: stays in the item ("purê com pouca manteiga")
STYLE = {"molho", "sal", "oleo", "azeite", "gelo", "limao", "adocante", "tempero", "pimenta", "alho", "cebola",
         "salsinha", "cheiro", "oregano", "canela", "gergelim", "agua"}

# A store or app: the food is restaurant or fast food (USDA's "from fast food")
FAST = re.compile(r"\b(ifood|delivery|lanchonete|fast ?food|mc ?donald\w*|mcdonald\w*|burger king|bk|bob\w*|"
                  r"habib\w*|giraffas|madero|subway|outback|kfc|popeyes|spoleto|domino\w*|pizza hut|jeronimo|"
                  r"restaurante|rodizio|churrascaria|lanche de rua)\b")
BRANDS = {"dux", "growth", "piracanjuba", "nestle", "italac", "parmalat", "batavo", "danone", "vigor", "itambe",
          "seara", "sadia", "perdigao", "aurora", "wickbold", "pullman", "bauducco", "mcdonald", "mcdonalds",
          "burger king", "subway", "bobs", "habibs", "giraffas", "madero", "outback", "spoleto", "kfc", "popeyes",
          "integralmedica", "probiotica", "max titanium", "black skull", "essential", "milka", "lacta", "garoto",
          "nescau", "toddy", "yoki", "camil", "tio joao", "qualita", "swift", "friboi", "minuano", "forno de minas"}

# ---------------------------------------------------------------- reading a message

MEALS = [("breakfast", r"cafe da manha|cafe de manha|desjejum"), ("lunch", r"almoco|almocei|almocar"),
         ("dinner", r"jantar|janta|jantei"),
         ("snacks", r"lanche da manha|lanche da tarde|lanchinho|lanche|lanchei|pre ?treino|pos ?treino|ceia|merenda")]
MEAL_RE = re.compile(r"\b(" + "|".join(p for _, p in MEALS) + r")\b")
WEEKDAYS = ["segunda", "terca", "quarta", "quinta", "sexta", "sabado", "domingo"]
NUM = r"\d+(?:[.,]\d+)?"
NUMWORDS = {"um": 1, "uma": 1, "dois": 2, "duas": 2, "tres": 3, "quatro": 4, "cinco": 5, "seis": 6, "sete": 7,
            "oito": 8, "nove": 9, "dez": 10, "meio": 0.5, "meia": 0.5, "metade": 0.5}
NUMWORD_RE = r"um e meio|uma e meia|" + "|".join(sorted(NUMWORDS, key=len, reverse=True))
UNIT_RE = (r"kg|quilos?|gramas?|grs?|g|mg|ml|mls|litros?|l|colher(?:es)? de sopa|colher(?:es)? de cha|"
           r"colher(?:es)? de sobremesa|colher(?:es)?|xicaras?|copos?|latas?|long neck|garrafas?|conchas?|"
           r"escumadeiras?|fatias?|unidades?|un|pedacos?|bifes?|files?|porcoes?|porcao|scoops?|doses?|potes?|"
           r"pacotes?|tigelas?|pratos?|cumbucas?|pecas?|bolas?|taca?s?|xicara")
# A unit's canonical name and grams (None: the food's own portion decides)
UNITS = {"kg": ("g", 1000), "quilo": ("g", 1000), "grama": ("g", 1), "gr": ("g", 1), "g": ("g", 1),
         "mg": ("g", 0.001), "ml": ("ml", 1), "litro": ("ml", 1000), "l": ("ml", 1000),
         "colher de sopa": ("tbsp", 15), "colher de cha": ("tsp", 5), "colher de sobremesa": ("dsp", 10),
         "colher": ("tbsp", 15), "xicara": ("cup", 240), "copo": ("glass", 200), "lata": ("can", 350),
         "long neck": ("can", 355), "garrafa": ("bottle", 600), "concha": ("ladle", 100),
         "escumadeira": ("ladle", 90), "fatia": ("slice", None), "unidade": ("unit", None), "un": ("unit", None),
         "pedaco": ("piece", None), "bife": ("unit", None), "file": ("unit", None), "porcao": ("portion", None),
         "scoop": ("scoop", 30), "dose": ("dose", None), "pote": ("unit", None), "pacote": ("unit", None),
         "tigela": ("portion", None), "prato": ("plate", 350), "cumbuca": ("portion", None), "peca": ("unit", None),
         "bola": ("unit", None), "taca": ("glass", 150)}
SIZE_PT = {"pequeno": "pequena", "medio": "média", "grande": "grande"}
SIZES = {"pequeno": "pequeno", "pequena": "pequeno", "medio": "medio", "media": "medio", "grande": "grande",
         "gigante": "grande", "mini": "pequeno"}

# Words that only carry the request ("Pipa, adicione ao ... de hoje ... por favor")
FILLER = re.compile(
    r"\b(pipa|pipe|oi|ola|bom dia|boa tarde|boa noite|por favor|pfv|pf|obrigad\w|valeu|pra mim|para mim|"
    r"adicion\w*|acrescent\w*|lanc[ae]\w*|registr\w*|anot\w*|inclu\w*|inclusao|coloc\w*|bot[ae]\w*|"
    r"faca a|faz a|faz o|pode|consegue|quero|vamos|vou|comi|comemos|comeu|tomei|tomamos|bebi|belisquei|"
    r"acabei de|acabo de|hoje|ontem|anteontem|agora|tambem|ainda|depois|antes|isso|aqui|ai|esse|essa|este|esta|"
    r"foi|foram|era|eram|teve|tive|tinha|meu|minha|meus|minhas|o|a|os|as|no|na|nos|nas|ao|aos|pro|pra|"
    r"do|da|dos|das|de|em|que|eu|voce|vc|registro|diario|refeicao|refeicoes|comida|tudo|so|apenas|"
    r"total|seguinte|seguintes|item|itens|dia|alimentos?|alimentacao|marca|feito|feita|uns|umas|cerca|"
    r"aproximadamente|mais ou menos|tipo assim|la|ja|seja|sim|ok)\b")
NEGATION = re.compile(r"\b(nao|nunca|nem|errad\w*|esqueci|corrig\w*|na verdade)\b")
ITEM_SPLIT = re.compile(r"\s*(?:(?<!\d),|,(?!\d)|;|\+|\be\b|\balem de\b|\bmais\b|\bjunto com\b|\bjunto de\b|"
                        r"\s-\s|\n)\s*")
QTY_RE = re.compile(rf"(?:(?<![\w.,])({NUM})|\b({NUMWORD_RE})\b)\s*(?:x(?![a-z])\s*)?(?:(?:de\s+)?({UNIT_RE})\b)?", re.I)
MASS_AT = re.compile(rf"(?<![\w.,]){NUM}\s*(?:g|gr|grs|gramas?|kg|quilos?|ml|l|litros?)\b")


def _split_amounts(piece: str) -> list[str]:
    """'80g brocolis 28g cenoura 150g pure' (a list without commas, as a voice message comes): one piece
    per amount. The amount comes before the food when no food word comes before the first amount;
    otherwise after it ('brocolis 80g cenoura 28g'). One amount is one item: '1 iogurte de 160g'.
    (2026-12-15: the four foods of a lunch became one item and were saved as broccoli.)"""
    found = list(MASS_AT.finditer(piece))
    if len(found) < 2:
        return [piece]
    before = [w for w in FILLER.sub(" ", " " + piece[:found[0].start()] + " ").split()
              if len(w) > 2 and w not in STOP and not LOG_VERB.fullmatch(w)]
    cuts = [m.end() for m in found[:-1]] if before else [m.start() for m in found[1:]]
    out, last = [], 0
    for c in cuts:
        out.append(piece[last:c])
        last = c
    out.append(piece[last:])
    return [p for p in out if p.strip()]


def _day_in(t: str, today: date) -> date | None:
    if re.search(r"\banteontem\b", t):
        return today - timedelta(days=2)
    if re.search(r"\bontem\b", t):
        return today - timedelta(days=1)
    m = re.search(r"\b(?:dia\s+)?(\d{1,2})/(\d{1,2})(?:/(\d{2,4}))?\b", t) or re.search(r"\bdia (\d{1,2})\b", t)
    if m:
        try:
            month = int(m.group(2)) if m.lastindex and m.lastindex >= 2 and m.group(2) else today.month
            d = date(today.year, month, int(m.group(1)))
            return d if d <= today else date(today.year - 1, month, int(m.group(1)))
        except ValueError:
            return None
    for k, w in enumerate(WEEKDAYS):
        if re.search(rf"\b{w}(?: feira)?\b", t) and not re.search(r"\bhoje\b", t):
            back = (today.weekday() - k) % 7
            return today - timedelta(days=back or 7)
    if re.search(r"\bhoje\b", t):
        return today
    return None


def _meal_in(t: str) -> str | None:
    found = [(m.start(), slot) for slot, p in MEALS for m in re.finditer(rf"\b({p})\b", t)]
    return min(found)[1] if found else None


def default_day(slot: str | None, now: datetime) -> date:
    """The day of a meal told without one: today, unless that meal hasn't started yet today, so it was
    yesterday's (2026-12-15, 07:31: "minha janta foi um hambúrguer" was last night's dinner)."""
    start = {"breakfast": 4, "lunch": 10.5, "dinner": 17}.get(slot or "")
    hour = now.hour + now.minute / 60
    if slot in ("breakfast", "lunch", "dinner") and hour < 4:
        return now.date() - timedelta(days=1)
    if start is not None and hour < start and slot != "breakfast":
        return now.date() - timedelta(days=1)
    return now.date()


def _clean(text: str) -> str:
    text = re.sub(r"^\[transcription:\s*(.*?)\]\s*", r"\1\n", str(text or "").strip(), flags=re.S)
    text = re.sub(r"\[Reply to bot:.*?\]\s*", "", text, flags=re.S)
    text = re.sub(r"\[(?:Attachment|image|voice|file):[^\]]*\]", "", text)
    text = re.sub(r"^\(por voz;[^)]*\)\s*", "", text)
    return text.strip()


# Words around a name that aren't part of it ("tomar um leite desnatado vide foto anexa")
NOISE_WORDS = {
    "vide", "foto", "fotos", "anexa", "anexo", "anexado", "imagem", "print", "chamado", "chamada", "consumi",
    "novamente", "outra", "outro", "havia", "primeiro", "primeira", "segundo", "segunda", "junto", "acho",
    "pronto", "mantenha", "usa", "use", "tabela", "nutricional", "nutricionais", "convencional", "generico",
    "generica", "normal", "comum", "mesmo", "mesma", "deles", "dela", "dele", "delas", "quanto", "quantidade",
    "tem", "nesse", "nessa", "neste", "nesta", "opcao", "fiz", "faz", "feito", "feita", "tarde", "manha", "noite",
    "cedo", "madrugada", "organico", "organica", "tamanho", "aproximadamente", "umas", "uns", "cerca", "mais",
    "menos", "pouco", "pouca", "muito", "muita", "bem", "tipo", "suplementos", "porcao", "porcoes", "unidade",
    "unidades", "gramas", "grama", "nome", "marca", "produto", "item", "itens", "lista", "registro", "inteiro",
    "inteira", "dose", "doses", "scoop", "scoops", "copo", "copos", "prato", "pratos", "dentro", "fora", "casa",
    "rua", "pedido", "pedi", "suplemento", "chamado", "dia", "semente", "sementes", "fruta", "frutas", "delivery", "loja", "lanchonete", "restaurante", "ifood", "pequeno", "pequena",
    "medio", "media", "grande", "so", "apenas", "tambem", "ai", "la", "aqui", "agora",
}
VERBISH = re.compile(r"(?:ar|er|ir|ei|ou|eu|iu|ndo|amos|emos|imos|aram|eram|iram)$")


def _quantity(piece: str) -> tuple[dict, str]:
    """The amount in a piece of text and the text without it. Grams or ml said win over a count
    ("1 iogurte desnatado de 160g" is 160 g; "uma banana prata média de 70g", 70 g)."""
    t = re.sub(r"\b\d+(?:[.,]\d+)?\s*%", " ", piece)          # "whey 80%": part of the name, not an amount
    # "1 bife" is the food; "1 bife de contra-filé" counts the food after it (2026-12-15: "e 1 bife" was lost)
    t = re.sub(rf"(?<![\w.,])((?:{NUM}|{NUMWORD_RE}))\s+(bifes?|files?)\b(?!\s+de\b)", r"\1 un \2", t)
    out: dict[str, Any] = {}
    found = []
    for q in QTY_RE.finditer(t):
        number, word, unit = q.group(1), q.group(2), q.group(3)
        if number and not unit and re.match(r"[a-wyz]|x[a-z]", t[q.end(1):]):      # "7up", "b12"; "2x arroz" counts
            continue
        if word and not unit and not re.match(r"\s*(?:de\s+)?[a-z]", t[q.end(2):]):
            continue
        u = None
        if unit:
            ul = re.sub(r"\s+", " ", unit.lower())
            u = next((k for k in UNITS if re.fullmatch(re.escape(k) + r"(?:e?s)?", ul)), None)
            if u is None:
                u = next((k for k in UNITS if ul.startswith(k.split()[0]) and " " not in k), None)
        if number:
            value = float(number.replace(",", "."))
        else:
            value = 1.5 if " e " in word else NUMWORDS.get(word, 1)
        found.append((q, value, u))
    mass = [f for f in found if f[2] and UNITS[f[2]][0] in ("g", "ml")]
    chosen = mass[0] if mass else (found[0] if found else None)
    if chosen:
        q, value, u = chosen
        if u:
            canon, grams = UNITS[u]
            out["qtd"], out["unidade"] = value, canon
            if canon in ("g", "ml"):
                out["gramas"] = value * grams
            elif grams:
                out["gramas_unidade"] = grams
        else:
            out["qtd"], out["unidade"] = value, "unit"
        drop = [chosen[0]]
        # a count before the name when the grams come later: "1 iogurte ... de 160g"
        if mass and found and found[0] is not chosen and not found[0][2] and found[0][0].start() < q.start():
            drop.append(found[0][0])
        for d in sorted(drop, key=lambda m: -m.start()):
            t = t[:d.start()] + " " + t[d.end():]
    if not mass and (m := re.search(r"\b(latinha|lata|long neck|garrafa)\b", t)):    # "uma coca lata"
        u = "lata" if m.group(1) == "latinha" else m.group(1)
        out["qtd"] = out.get("qtd") or 1.0
        out["unidade"], out["gramas_unidade"] = UNITS[u]
        t = t[:m.start()] + " " + t[m.end():]
    elif re.search(r"\b(metade|meia|meio)\b", t):
        m = re.search(r"\b(metade|meia|meio)\b(?:\s+de)?(?:\s+(?:um|uma))?\b", t)
        out["qtd"], out["unidade"] = 0.5, "unit"
        t = t[:m.start()] + " " + t[m.end():]
    s = re.search(r"\b(" + "|".join(SIZES) + r")\b", t)
    if s:
        out["tamanho"] = SIZES[s.group(1)]
        t = t[:s.start()] + " " + t[s.end():]
    return out, re.sub(r"\s+", " ", t).strip()


def _trim(words: list[str], vocab: set[str]) -> list[str]:
    """The words of a name without what surrounds it: verbs, 'vide foto anexa', articles."""
    def outside(w: str) -> bool:
        if w in vocab or prep_code(w) or re.fullmatch(r"\d+", w):
            return False
        return w in NOISE_WORDS or w in STOP or bool(VERBISH.search(w) and len(w) > 4) or len(w) == 1

    while words and outside(words[0]):
        words = words[1:]
    while words and (outside(words[-1]) or re.fullmatch(r"\d+", words[-1]) and len(words) == 1):
        words = words[:-1]
    deduped = []
    for w in words:     # "brocolis brocolis cozidos"
        if not deduped or L._singular(deduped[-1]) != L._singular(w):
            deduped.append(w)
    return deduped


def _item(piece: str, original: str, vocab: set[str], lenient: bool = False) -> dict | None:
    """One item from a piece of a clause, or None when nothing in it is food."""
    amount, rest = _quantity(piece)
    com, sem = [], []
    for m in re.finditer(r"\bsem (\w+(?: de \w+)?)", rest):
        sem.append(m.group(1))
    rest = re.sub(r"\bsem \w+(?: de \w+)?", " ", rest)
    for m in re.finditer(r"\b(?:com|c/) (?:pouc[oa] |muit[oa] |bastante )?(\w+(?: de \w+)?)", rest):
        com.append(m.group(1))
    rest = re.sub(r"\b(?:com|c/) (?:pouc[oa] |muit[oa] |bastante )?\w+(?: de \w+)?", " ", rest)
    rest = re.sub(r"\bem po\b|\bem pedacos\b|\bsabor natural\b|\bao ponto\b|\bmal passad[oa]\b", " ", rest)
    rest = re.sub(r"\b(mc|mequi|mec)\b(?!\s*donald)", " mcdonalds ", rest)    # "do mc", "do méqui"
    brand = None
    for b in sorted(BRANDS, key=len, reverse=True):
        if re.search(rf"\b{b}\b", rest):
            brand = b
            rest = re.sub(rf"\b(?:da|do|de|marca)?\s*{b}( suplementos?| alimentos?)?\b", " ", rest)
            break
    fast = bool(FAST.search(rest))
    rest = FAST.sub(" ", rest)
    rest = FILLER.sub(" ", " " + rest + " ")
    words = _trim(re.findall(r"[a-z0-9]+", rest), vocab)
    preps = sorted({prep_code(w) for w in words[1:] if prep_code(w)} | {"duplo" for w in words[:1] if prep_code(w) == "duplo"})
    name = " ".join(words)
    name = re.sub(r"^(?:de|da|do|e)\s+|\s+(?:de|da|do|e)$", "", name).strip()
    if not name or not re.search(r"[a-z]{2,}", name):
        return None
    food = [w for w in kn(name).split() if w in vocab] + [p for p in PHRASES if f" {p} " in f" {kn(name)} "]
    if not food and not amount.get("gramas") and not amount.get("gramas_unidade") and not (lenient and len(name.split()) <= 3):
        return None
    if len(name.split()) > 5 and len(food) < 2:     # a sentence, not a food
        return None
    com = [norm(c) for c in com if norm(c) not in ("pouca manteiga", "pouco oleo", "sal", "pouco sal")]
    return {"nome": name, **amount, "preps": preps, "com": com, "sem": [norm(x) for x in sem], "marca": brand,
            "fast": fast, "texto": original.strip()}


def vocabulary(extra: set[str] | None = None) -> set[str]:
    """Words that are food: the TACO's, the lexicon's and the person's own names."""
    if not _VOCAB:
        v: set[str] = set()
        for f in T.FOODS:
            v.update(w for w in norm(f[2]).split() if len(w) > 2)
        for k in list(EN) + list(PORTIONS):
            v.add(k)
            v.update(w for w in k.split() if len(w) > 2)
        v.update({"whey", "creatina", "inulina", "bcaa", "bt", "nit"})
        v -= {"com", "sem", "tipo", "carne", "inteiro", "cozido", "cru", "frito", "assado", "grelhado", "pre",
              "molho", "seco", "doce", "sal", "agua", "folha", "polpa", "suco"} - set(EN) - set(PORTIONS)
        _VOCAB.update(v)
    return _VOCAB | (extra or set())


_VOCAB: set[str] = set()


CORRECTING = re.compile(r"\b(na verdade|na real|alias|quer dizer|digo|nao foi (um |uma |o |a )?\w+,? (foi|era)|"
                        r"nao era (um |uma |o |a )?\w+,? (foi|era))\b")


def _shown(name: str, original: str) -> str:
    """The name with the person's accents back: 'brocolis' -> 'brócolis', 'pure' -> 'purê'."""
    back = {}
    for w in re.findall(r"[^\W\d_]+", str(original or "").lower()):
        back.setdefault(L.plain(w), w)
    return " ".join(back.get(w, w) for w in name.split())


def parse(text: str, now: datetime, vocab_extra: set[str] | None = None, answer: bool = False) -> dict:
    """The groups of a food message: [{refeicao, dia, itens: [...]}], plus what wasn't food ('resto')
    and the day said for the whole message. answer=True reads an answer to the diary's list: "a janta
    na verdade foi um X" is about X, not something to leave out."""
    vocab = vocabulary(vocab_extra)
    raw = _clean(text)
    today = now.date()
    paragraphs = [p for p in re.split(r"\n\s*\n", raw) if p.strip()]
    whole = L.plain(raw)
    day_all = _day_in(whole, today)
    clauses: list[dict] = []
    for pi, par in enumerate(paragraphs):
        for line in par.splitlines():
            for sentence in re.split(r"(?<!\d)[.!?;]+(?!\d)|\s*•\s*", line):
                if not sentence.strip():
                    continue
                t = L.plain(sentence)
                clauses.append({"par": pi, "t": t, "orig": sentence, "meal": _meal_in(t), "day": _day_in(t, today)})
    groups: list[dict] = []
    rest: list[str] = []
    pending: list[tuple[int, dict]] = []
    meal_now: dict[int, str | None] = {}
    items_by_clause: list[tuple[dict, list[dict]]] = []
    for c in clauses:
        t = c["t"]
        if answer:
            t = YES_TAIL.sub(" ", CORRECTING.sub(" ", t))    # "o quiabo foi cozido, o resto certo"
        if "?" in c["orig"] or NEGATION.search(t):
            rest.append(c["orig"].strip())
            items_by_clause.append((c, []))
            continue
        body = MEAL_RE.sub(" ", t)
        body = re.sub(r"\b(anteontem|ontem|hoje|dia \d{1,2}(?:/\d{1,2})?|\d{1,2}/\d{1,2}|"
                      + "|".join(WEEKDAYS) + r")(?: feira)?\b", " ", body)
        # "200 ml de água de coco com 20 g de inulina": 'com' starts another item when an amount follows
        body = re.sub(rf"\b(?:com|c/) (?=(?:{NUM}|{NUMWORD_RE})\b)", " , ", body)
        body = re.sub(r"\bx[\s-]?(burguer|burger|bacon|salada|tudo|egg|frango|calabresa|picanha)\b", r"x\1", body)
        body = re.sub(r"\bsalada (?:de |com )?(?=(alface|tomate|pepino|rucula|agriao|repolho|cenoura|folhas?)\b)", " ", body)

        def side(m: re.Match) -> str:
            w = L._singular(m.group(1))
            if w in ADDONS or w in STYLE or w not in vocab:
                return m.group(0)
            return " , " + m.group(1)
        body = re.sub(r"\b(?:com|c/) (?!pouc|muit|bastante)(\w+)", side, body)
        found = []
        for piece in (q for part in ITEM_SPLIT.split(body) if part for q in _split_amounts(part)):
            if piece and piece.strip():
                it = _item(piece.strip(), piece, vocab, lenient=bool(c["meal"] or LOG_VERB.search(t)))
                if it:
                    it["exibir"] = _shown(it["nome"], c["orig"])
                    found.append(it)
                elif len(FILLER.sub(" ", " " + piece + " ").split()) > 1:
                    rest.append(piece.strip())
        items_by_clause.append((c, found))
    # meals: a clause's own; or the meal of a clause around it in the same paragraph (a list with
    # "Almoço de ontem" under it); or the only meal of the message
    meals_all = [c["meal"] for c, _ in items_by_clause if c["meal"]]
    only = meals_all[0] if len(set(meals_all)) == 1 else None
    for i, (c, found) in enumerate(items_by_clause):
        if not found:
            continue
        meal = c["meal"]
        if not meal:
            before = [x["meal"] for x, _ in items_by_clause[:i] if x["par"] == c["par"] and x["meal"]]
            after = [x["meal"] for x, _ in items_by_clause[i + 1:] if x["par"] == c["par"] and x["meal"]]
            meal = before[-1] if before else (after[0] if after else only)
        day = c["day"]
        if not day:
            same = [x["day"] for x, _ in items_by_clause if x["par"] == c["par"] and x["day"]]
            day = same[0] if same else day_all
        key = (meal, day)
        g = next((g for g in groups if (g["refeicao"], g["dia"]) == key), None)
        if not g:
            g = {"refeicao": meal, "dia": day, "itens": []}
            groups.append(g)
        g["itens"].extend(found)
    return {"grupos": groups, "resto": rest, "dia": day_all}


# ---------------------------------------------------------------- is it the same food?

def _phrases(name: str) -> list[str]:
    """The item's words, with the known phrases ("agua de coco", "batata doce") kept as one."""
    n = " " + kn(name) + " "
    found = []
    for p in PHRASES:
        if f" {p} " in n:
            found.append(p)
            n = n.replace(f" {p} ", " ")
    return found + [w for w in n.split() if w not in STOP and not prep_code(w)]


def content(name: str) -> list[str]:
    return [w for w in _phrases(name) if w]


def _en_has(stem: str, fl: str) -> bool:
    s = " " + stem + " "
    if s in fl:
        return True
    words = stem.split()
    last = words[-1]
    for form in (last + "s", last + "es", last[:-1] + "ies" if last.endswith("y") else None):
        if form and " " + " ".join(words[:-1] + [form]) + " " in fl.replace("  ", " "):
            return True
    return False


def covers(word: str, cand_name: str) -> bool:
    """Whether a food's name has this word of the item, in Portuguese or the USDA's English."""
    fl = flat(cand_name)
    # "Couve-flor" is one word: not "couve"; "contra-filé" is found squashed below
    nn = " " + norm(re.sub(r"(?<=\w)-(?=\w)", "", str(cand_name or ""))) + " "
    if f" {word} " in nn:
        return True
    squashed = nn.replace(" ", "")
    if len(word.replace(" ", "")) >= 6 and word.replace(" ", "") in squashed:
        return True  # contrafile ~ "contra-filé"
    if " " in word and all(f" {w} " in nn for w in word.split() if w not in STOP):
        return True
    return any(_en_has(e, fl) for e in EN.get(word, []))


_BEEF = {"picanha", "contrafile", "contra file", "alcatra", "maminha", "patinho", "fraldinha", "file mignon",
         "costela", "acem", "cupim", "bife", "carne", "carne moida", "musculo", "lagarto", "coxao", "hamburguer"}
_PORK = {"porco", "suino", "suina", "lombo", "carre", "costela", "pernil", "bacon", "linguica", "presunto",
         "carne porco", "lombo porco"}
_FISH = {"peixe", "tilapia", "salmao", "atum", "sardinha", "bacalhau", "merluza", "pescada", "file peixe"}
_DRINKS = {"suco", "refrigerante", "coca", "guarana", "cafe", "cha", "cerveja", "vinho", "agua", "agua coco",
           "suco laranja", "leite", "achocolatado"}
_SWEETS = {"chocolate", "bala", "bombom", "brigadeiro", "doce", "pirulito", "chiclete"}
# A head that names a kind, not the food ("Beef, steak, strip"): fine only for an item of that kind
GENERIC_HEADS = {"carne": _BEEF | _PORK, "beef": _BEEF, "pork": _PORK, "fish": _FISH, "beverages": _DRINKS,
                 "beverage": _DRINKS, "alcoholic beverage": _DRINKS, "candies": _SWEETS, "nuts": {"agua coco", "castanha",
                 "amendoa", "noz", "castanha para", "coco"}, "fast foods": {"xburguer", "cheeseburguer", "batata frita"}}
NOISE = {"coracao", "figado", "moela", "miudo", "miudos", "dorso", "pescoco", "pe", "heart", "liver", "giblets",
         "gizzard", "neck", "back", "peel", "casca", "extrato", "suco", "juice", "polpa", "doce", "geleia", "conserva", "enlatado",
         "desidratado", "po", "flour", "farinha", "cozida com sal", "pudding", "soup", "sopa", "babyfood",
         "school", "baby", "infant", "toddler", "dry", "dehydrated", "imitation", "sprouted",
         "immature", "glutinous", "mix", "canned", "frozen", "prepared from", "from granules", "concentrate",
         "industrializada", "industrializado", "instantaneo", "instant", "powder", "flakes", "dried",
         "from restaurant", "from school", "salgado", "salgada", "salted", "chips", "replacement", "substitute",
         "anhydrous", "meatless", "leaves", "shoots", "tops", "folhas", "broto", "slider", "mini", "cabra", "goat",
         "bufala", "buffalo", "ovelha", "sheep", "tahitian"}
FAST_WORDS = ("from fast food", "fast food", "mcdonald", "burger king", "wendy", "denny", "applebee", "friday",
              "restaurant")
COMPOSITE = re.compile(r"\s(?:\+|com|with|e|and|&)\s|\+")


def score(item: dict, cand: dict) -> float | None:
    """How good a food is for an item, or None when it isn't that food. cand: {name, source ('taco',
    'usda', 'off', 'user'), kcal100, brand}."""
    name = str(cand.get("name") or "")
    want = content(item.get("nome_busca") or item["nome"])
    if not want:
        return None
    if not all(covers(w, name + " " + str(cand.get("brand") or "")) for w in want):
        return None
    kcal = cand.get("kcal100")
    if kcal is None or (kcal <= 0 and not any(w in ("agua", "cafe", "cha", "creatina", "agua de coco") for w in want)):
        return None
    fl = flat(name)
    src = cand.get("source")
    said = " ".join(want)
    s = {"hist": 5.0, "taco": 3.0, "user": 3.5, "usda": 2.0, "off": -2.0}.get(src or "", 0.0)
    if src == "hist" and int(cand.get("count") or 0) >= 2:
        s += 0.5
    if src == "hist" and cand.get("origem") == "off" and not item.get("marca"):
        unsaid = [w for w in flat(name).split() if len(w) > 2 and not w.isdigit() and w not in STOP
                  and not any(covers(x, w) for x in want)]
        if unsaid:    # "Alpine Milk" (a chocolate) is not "leite" (2026-12-15)
            s -= 4.0
    band = (PORTIONS.get(kn(item.get("nome_busca") or item["nome"])) or {}).get("kcal")
    if band and kcal is not None and not band[0] <= kcal <= band[1]:
        s -= 4.0
    brand_said = item.get("marca")
    if src == "off" and not brand_said:
        s -= 2.0
    if brand_said:
        if brand_said.replace(" ", "") in flat(name + " " + str(cand.get("brand") or "")).replace(" ", ""):
            s += 4.0
        else:
            s -= 1.5
    # the first part of the name is the food itself, not a side in another dish
    head = re.split(r",|\(|\s-\s", name)[0]
    fh = flat(head)
    parts = {x for w in want for x in [w] + w.split() if len(x) >= 3 and x not in STOP}
    head_ok = (any(covers(x, head) for x in parts) or bool(set(want) & GENERIC_HEADS.get(fh.strip(), set()))
               or any(len(e) >= 4 and _en_has(e, fh) for w in want for t in EN.get(w, []) for e in t.split()))
    if head_ok and src == "usda":    # the first part of the name, read head-last
        hw = fh.split()
        mine = {e for w in want for t in EN.get(w, [w]) for e in t.split()} | set(want)
        at = next((k for k, w in enumerate(hw) if any(w == m or w.rstrip("s") == m for m in mine)), None)
        if at and any(w in EN_FOODS for w in hw[:at]):
            head_ok = False
    cand["_cabeca"] = head_ok
    if not head_ok:
        if src in ("off", "user"):
            return None
        s -= 2.5
    if COMPOSITE.search(flat(head)) and not any(f" {w} " in " " + said + " " for w in ("com", "e")) and len(want) < 2:
        s -= 2.0
    # preparation: what was said, or cooked for what is eaten cooked
    preps = set(item.get("preps") or [])
    default = (PORTIONS.get(kn(item.get("nome_busca") or item["nome"])) or PORTIONS.get(core_name(item)) or {}).get("prep")
    if default and not preps & COOKING:
        preps |= {default}
    has = {code for code, (pt, en) in PREP_NAMES.items()
           if any(f" {w} " in fl for w in pt) or any(f" {w} " in fl for w in en)}
    for q in (has - preps) & QUALIFIERS:
        if q == "integral" and any(w in ("leite", "iogurte", "milk", "yogurt") for w in want):
            continue    # whole milk is the plain milk
        s -= 3.0
    p_ = PORTIONS.get(kn(item.get("nome_busca") or item["nome"])) or {}
    pref = f" {flat(p_['prefere']).strip()} " if p_.get("prefere") else None
    if pref and (fl.startswith(pref) or (cand["_cabeca"] and pref in fl)):
        # the lexicon's choice for the plain word ("salada"): at the start of the name, or in a name that
        # is the food ("Chocolate milk, whole" has "milk whole" in it and is not milk)
        s += 4.0 + (0.0 if cand["_cabeca"] else 2.5)
        cand["_cabeca"] = True
    for p in preps:
        if p in has:
            s += 2.0
        elif p in COOKED and "cru" in has:
            s -= 4.0
        elif p == "refogado" and "cozido" in has:    # sautéed: nearest to boiled, far from deep-fried
            s += 1.0
        elif p in ("refogado", "cozido", "assado", "grelhado") and "frito" in has:
            s -= 2.0
        elif p in COOKED and has & COOKED:
            s -= 0.7
    raw_fine = any(w in RAW_OK for w in want) or "cru" in preps
    if not preps and "cru" in has and not raw_fine:
        s -= 3.0
    if not preps and raw_fine and "cru" in has:
        s += 1.0
    if " sem gordura " in fl and "magro" not in preps:
        s -= 0.3
    if not preps and not raw_fine and has & COOKED:
        s += 0.8
    for n in NOISE:
        if f" {n} " in fl and n not in said:
            s -= 1.5
    fast = (item.get("fast") or bool(brand_said and FAST.search(brand_said))
            or bool((PORTIONS.get(kn(item.get("nome_busca") or item["nome"])) or {}).get("fast")))
    is_fast = (any(w in fl for w in FAST_WORDS) or bool(re.search(r"[A-Z]{3,}'?S?,", name))
               or bool(src in ("usda", "hist") and re.search(r"\b(?!NFS\b|NS\b)[A-Z]{3,}\b", name)))
    if is_fast and not fast:
        s -= 1.5
    if fast and "from fast food" in fl:
        s += 1.5
    if " nfs " in fl or " ns as to " in fl:
        s += 0.4
    for w in item.get("com") or []:
        if covers(w, name):
            s += 1.0
    for w in item.get("sem") or []:
        if covers(w, name):
            s -= 2.0
    # fewer words that weren't said: the plain food, not a variety of it
    plain_words = {"carne", "bovina", "bovino", "gordura", "com", "sem", "and", "with", "the", "for"}
    extra = [w for w in fl.split() if len(w) > 2 and w not in plain_words and not prep_code(w)
             and not any(w in en for code in preps for en in PREP_NAMES.get(code, ([], []))[1])
             and not any(covers(x, w) for x in want)]
    s -= 0.12 * min(len(extra), 12)
    return round(s, 3)


def rank(item: dict, cands: list[dict]) -> list[tuple[float, dict]]:
    scored = [(sc, c) for c in cands if (sc := score(item, c)) is not None]
    seen, out = set(), []
    for sc, c in sorted(scored, key=lambda t: -t[0]):
        k = (flat(c.get("name")), round(c.get("kcal100") or 0))
        if k in seen:
            continue
        seen.add(k)
        out.append((sc, c))
    return out


def core_name(item: dict) -> str:
    """The name without the ways of cooking: 'frango grelhado' -> 'frango'."""
    return " ".join(w for w in kn(item.get("nome_busca") or item["nome"]).split() if not prep_code(w))


def searched(item: dict) -> dict:
    """The item with the name to search for: 'frango grelhado' is searched as 'peito de frango' grelhado
    (PORTIONS' 'como'), 'kibe' as 'quibe'."""
    p = PORTIONS.get(kn(item["nome"])) or PORTIONS.get(core_name(item)) or {}
    if p.get("como") and not item.get("nome_busca"):
        return {**item, "nome_busca": p["como"]}
    return item


def taco_candidates(item: dict) -> list[dict]:
    want = content(item.get("nome_busca") or item["nome"])
    out = []
    for fid, cat, name, kcal, prot, fat, carb, fib, sod in T.FOODS:
        if kcal is None:
            continue
        if all(covers(w, name) for w in want if not EN.get(w) or True):
            out.append({"id": f"taco:{fid}", "name": name, "source": "taco", "kcal100": kcal, "brand": None,
                        "taco": (fid, cat, name, kcal, prot, fat, carb, fib, sod)})
    return out


def usda_query(item: dict) -> str | None:
    """English words for the USDA's search: the lexicon's, or each word's translation and the preparation."""
    key = kn(item.get("nome_busca") or item["nome"])
    p = PORTIONS.get(key) or PORTIONS.get(core_name(item)) or {}
    if p.get("busca"):
        q = p["busca"]
        if "duplo" in (item.get("preps") or []) and "double" not in q:
            q = "double " + q
        return q
    words = []
    for w in content(key):
        en = EN.get(w)
        if not en:
            return None
        words.append(en[0])
    for code in item.get("preps") or ([p["prep"]] if p.get("prep") else []):
        en = ["cooked"] if code == "refogado" else PREP_NAMES.get(code, ([], []))[1]    # no "sauteed okra"
        if en:
            words.append(en[0])
    return " ".join(words) or None


def portion(item: dict, cand: dict | None = None) -> tuple[float | None, str]:
    """Grams for an item told without grams, and how the reply says where they came from."""
    key = kn(item.get("nome_busca") or item["nome"])
    p = (PORTIONS.get(key) or PORTIONS.get(core_name(item)) or PORTIONS.get(kn(item["nome"]))
         or next((PORTIONS[w] for w in content(key) if w in PORTIONS), None) or {})
    qtd = item.get("qtd")
    unit = item.get("unidade")
    size = item.get("tamanho")
    if item.get("gramas"):
        return float(item["gramas"]), ""
    if item.get("gramas_unidade"):
        return round((qtd or 1) * item["gramas_unidade"], 1), f"{L.fmt(qtd or 1)} {unit_name(unit, qtd)}"
    base = None
    if size and p.get("tamanhos"):
        g = p["tamanhos"].get(size)
        if g:
            n = qtd if qtd is not None and unit != "portion" else 1
            return round(n * g, 1), f"porção {SIZE_PT[size]} = {L.fmt(g)} g" + (f", × {L.fmt(n)}" if n != 1 else "")
    elif p.get("g"):
        base = (p["g"], p.get("nome") or "1 porção")
    elif cand and cand.get("servings"):
        sv = next((s for s in cand["servings"] if L.worded(s)), None)
        if sv:
            base = (L.per_unit(sv), "1 " + L.portion_name(sv.get("label"), one=True))
    if not base or not base[0]:
        return None, ""
    g, said = base
    n = qtd if qtd is not None else 1
    if size and not p.get("tamanhos"):
        g = g * {"pequeno": 0.75, "medio": 1.0, "grande": 1.35}[size]
        said = f"{said} {size}"
    grams = round(n * g, 1)
    if qtd is None:
        return grams, f"porção padrão: {said} = {L.fmt(g)} g"
    if n == 1:
        return grams, f"{said} = {L.fmt(g)} g"
    if n == 0.5:
        return grams, f"metade de {re.sub(r'^1 ', '', said)} de {L.fmt(g)} g"
    return grams, f"{L.fmt(n)} × {re.sub(r'^1 ', '', said)} de {L.fmt(g)} g"


def unit_name(unit: str | None, qtd: Any) -> str:
    many = (qtd or 1) != 1
    return {"tbsp": "colheres de sopa" if many else "colher de sopa", "tsp": "colheres de chá" if many else "colher de chá",
            "dsp": "colheres de sobremesa" if many else "colher de sobremesa", "cup": "xícaras" if many else "xícara",
            "glass": "copos" if many else "copo", "can": "latas" if many else "lata", "bottle": "garrafas" if many else "garrafa",
            "ladle": "conchas" if many else "concha", "scoop": "scoops" if many else "scoop",
            "plate": "pratos" if many else "prato"}.get(unit or "", "porção")


# ---------------------------------------------------------------- answers to the list

YES_TAIL = re.compile(r"\b(pode (salvar|lancar|registrar|mandar)|salva|lanca|manda ver|confirmo|tudo certo|"
                      r"(?:o )?resto (?:(?:ta|esta|tudo|todo|eh|e) )?(?:certo|ok|beleza|bom|pode \w+)|"
                      r"(?:os |as )?outr[oa]s (?:(?:estao|tao|sao) )?(?:cert[oa]s|ok)|o resto pode)\b")
HOLD = re.compile(r"\b(espera|aguarda|nao salva|nao lanca|ainda nao|calma)\b")


def parse_answer(text: str, numbers_open: list[int]) -> dict:
    """What an answer to the list asks: {'sim', 'esperar', 'refeicao', 'mudancas': [{n, nome?, gramas?,
    remover?, alt?}], 'novos': text left for new items}."""
    raw = _clean(text)
    t = L.plain(raw)
    out: dict[str, Any] = {"sim": L.is_yes(t) or bool(YES_TAIL.search(t)), "esperar": bool(HOLD.search(t)),
                           "refeicao": None, "mudancas": [], "novos": "", "dia": None, "remover_nomes": []}
    lines = [l.strip() for l in re.split(r"\n|;|(?<=[a-z])\.\s", raw) if l.strip()]
    rest = []
    for line in lines:
        lt = L.plain(line).strip(" .!")
        m = re.match(rf"^(?:o |a |item |numero )?(\d{{1,2}})\s*([a-c])?\b\s*(?:[:=\-]|e|eh|foi|era|sao|foram|vira|troca por|na verdade (?:e|foi))?\s*(.*)$", lt)
        rm = re.match(r"^(?:tira|tire|remove|remova|sem|apaga|apague|exclui|exclua|nao foi|nao teve)\s+(?:o |a |item )?(\d{1,2})\b", lt)
        if rm:
            out["mudancas"].append({"n": int(rm.group(1)), "remover": True})
            continue
        rn = re.search(r"\b(?:tira|tire|remove|remova|apaga|apague|exclui|exclua|nao precisa (?:lancar|colocar|por|botar)|"
                       r"nao (?:comi|tomei|bebi|teve|era pra (?:lancar|ter))|lancou (?:duas vezes|2 ?x|repetid\w*)|"
                       r"duplicou)\s+(?:o |a |os |as |de novo )?([a-z][a-z ]{2,40}?)(?:\s+(?:2 ?x|duas vezes|de novo|repetid\w*))?$", lt)
        if rn:
            out["remover_nomes"].append(rn.group(1).strip())
            continue
        if m and int(m.group(1)) <= 40 and (numbers_open == [] or int(m.group(1)) in numbers_open or True):
            n, alt, what = int(m.group(1)), m.group(2), m.group(3).strip()
            ch: dict[str, Any] = {"n": n}
            if alt:
                ch["alt"] = alt
            gm = re.search(rf"({NUM})\s*(g|gr|gramas?|ml)\b", what)
            if gm:
                ch["gramas"] = float(gm.group(1).replace(",", "."))
                what = (what[:gm.start()] + what[gm.end():]).strip()
            what = re.sub(r"^(?:de|com|tem|teve)\s+", "", what).strip(" ,.")
            what = YES_TAIL.sub(" ", what).strip(" ,.")
            if what and not re.fullmatch(r"(sim|ok|isso|certo|esse|essa|mesmo)", what):
                if re.fullmatch(r"\d{1,2}", what):
                    ch["opcao"] = int(what)
                elif what in ("nenhum", "nenhuma", "nada"):
                    ch["nenhum"] = True
                else:
                    ch["nome"] = what
            if len(ch) > 1 or alt:
                out["mudancas"].append(ch)
                continue
            if re.fullmatch(r"\d{1,2}", lt):
                out["mudancas"].append({"n": n, "opcao_solta": True})
                continue
        rest.append(line)
    meal = _meal_in(t)
    if meal and not out["mudancas"]:
        out["refeicao"] = meal
    leftover = "\n".join(rest)    # lines kept: a list sent again is still a list (2026-12-15)
    lp = L.plain(leftover)
    if leftover and not (L.is_yes(lp) and len(lp.split()) <= 4):
        out["novos"] = leftover
    out["dia"] = _day_in(t, date.today()) if re.search(r"\b(ontem|anteontem|hoje|\d{1,2}/\d{1,2})\b", t) else None
    return out


# ---------------------------------------------------------------- choosing

CONFIDENT = 3.0      # a default this good is proposed alone; below it, with its alternatives


def decide(ranked: list[tuple[float, dict]]) -> dict:
    """The default and what else to show: {'escolha', 'alternativas', 'confiante'}. An alternative is
    shown only when it is nearly as good and its calories differ (two names for the same thing
    aren't a question)."""
    if not ranked:
        return {"escolha": None, "alternativas": [], "confiante": False}
    top_s, top = ranked[0]
    alts = []
    for s, c in ranked[1:]:
        if s < top_s - 1.5 or len(alts) == 2:
            break
        if c.get("_cabeca") is False:    # "Couve, manteiga" is not butter
            continue
        k1, k2 = top.get("kcal100") or 0, c.get("kcal100") or 0
        if max(k1, k2) and abs(k1 - k2) / max(k1, k2) > 0.15:
            alts.append(c)
    confident = top_s >= CONFIDENT and not (alts and top_s - ranked[1][0] < 0.5)
    return {"escolha": top, "alternativas": alts, "confiante": confident, "score": top_s}


def addons(item: dict, chosen_name: str) -> list[dict]:
    """'com bacon' that the chosen food doesn't have: separate items with their usual grams."""
    out = []
    for w in item.get("com") or []:
        base = w.split()[0]
        if base in ADDONS and not covers(base, chosen_name):
            name, grams = ADDONS[base]
            out.append({"nome": name, "gramas": float(grams), "qtd": None, "unidade": "g", "preps": [], "com": [],
                        "sem": [], "marca": None, "fast": item.get("fast"), "adicional_de": item["nome"],
                        "texto": f"com {w}"})
    p = PORTIONS.get(kn(item.get("nome_busca") or item["nome"])) or {}
    for w in p.get("com") or []:
        if w in ADDONS and not covers(w, chosen_name) and w not in (item.get("com") or []):
            name, grams = ADDONS[w]
            out.append({"nome": name, "gramas": float(grams), "qtd": None, "unidade": "g", "preps": [], "com": [],
                        "sem": [], "marca": None, "fast": item.get("fast"), "adicional_de": item["nome"],
                        "texto": f"com {w}"})
    return out


def similar(a: str, b: str) -> bool:
    """Two names for the same thing in a correction ("hambúrguer" and "double cheese burguer"): a word in
    common, or English words where one has the other ('burger' in 'cheeseburger')."""
    wa, wb = set(content(a)), set(content(b))
    if wa & wb:
        return True
    ea = {e for w in wa for e in EN.get(w, [w])}
    eb = {e for w in wb for e in EN.get(w, [w])}
    return any(x in y or y in x for x in ea for y in eb if len(x) >= 4 and len(y) >= 4)


# ---------------------------------------------------------------- what the proxy sends straight to the diary

LOG_VERB = re.compile(r"\b(comi|comemos|tomei|tomamos|bebi|belisquei|almocei|jantei|lanchei|adicion\w*|acrescent\w*|"
                      r"lanc[ae]\w*|registr\w*|anot\w*|inclu\w*|coloc\w*|bot[ae]\w*|foi|foram|teve)\b")
OTHER_INTENT = re.compile(
    r"\b(cri[ae]\w*|tabela\w*|rotulo|leia|ler|limp[ae]\w*|veja|ver|mostr\w*|quant[oa]s?|quais|qual|resumo|"
    r"total|treino|bicicleta|corrida|peso|pesagem|opengym|planilha|lembr\w*|apag\w*|remov\w*|exclu\w*|delet\w*|"
    r"desfa\w*|cancel\w*|duplicad\w*|internet|pesquis\w*|procur\w*|busc\w*|claude|calcul\w*|caloria\w*|kcal|"
    r"macros?|meta|nao vejo|onde|aonde|por que|porque|receita\w*|compr\w*|mercado|feira livre|encomend\w*|"
    r"cozinh\w*|prepar\w*|descongel\w*|geladeira|freezer|estoque|sobrou|sobra|lista|preco|custa|custou|"
    r"pagar|paguei|pedido|entrega|chegou|vou comer|vamos comer|quero comer|posso comer|devo comer|sugest\w*|"
    r"ideia|cardapio|dieta|plano|jejum|lembrete|alarme|timer|luz|tv|musica)\b")
CORRECTION = re.compile(r"\b(na verdade|errad\w*|corrig\w*|troc\w*|mud\w*|nao foi|nao era|era um\w*|era o|era a|"
                        r"faltou|esqueci|tira|tire|sem o|sem a|na real|alias|quer dizer|digo)\b")
ANSWER_START = re.compile(r"^\s*(\d{1,2}\s*[a-c]?\b|o \d|a \d|item \d|tira\b|tire\b|remove\b|sim\b|nao\b)")


MEAL_IS = re.compile(r"\b(e|eh|sao|foi|foram|era|eram|vai|vao|fica|ficam|vai pro|vai pra|vao pro|vao pra|no|na|pro|pra)\s+"
                     r"(o |a |no |na |pro |pra )?(cafe da manha|cafe|almoco|janta|jantar|lanches?|lanche da \w+)\b")


# an answer about an item by its number: "2 é picanha", "2b", "2 150 g", "o 2", "tira o 2" (not "80g brócolis")
ITEM_REF = re.compile(r"^\s*(?:(?:o |a |item )?\d{1,2}(?:\s*[a-c]\b|\s+(?:e|eh|foi|era|sao)\b|\s*[=:-]|\s+\d|\s*$)"
                      r"|(?:tira|tire|remove|remova|apaga)\b)")


def route(text: str, draft_open: bool, recent_saved: bool, now: datetime | None = None,
          open_names: list[str] | None = None) -> str | None:
    """'lancar', 'responder' or None (the model answers): what to do with a message without asking the
    model. A photo, a question, or any other request goes to the model. open_names: the items the
    draft's question is about; a message about them answers it."""
    raw = _clean(text)
    if not raw or re.search(r"\[(?:image|Image|photo)[:\]]|\.(jpe?g|png|webp)\b", str(text)):
        return None
    t = L.plain(raw)
    if "?" in raw or OTHER_INTENT.search(t):
        return None
    # "1 iogurte de 160g e 40g de granola" starts with a count, not with item 1 of the list: a number
    # followed by a food that isn't the open item it would name
    lead = re.match(r"^\s*\d{1,2}\s+([a-z]{2,}.*)$", t)
    counted = bool(lead) and not re.match(r"(e|eh|foi|era|sao|tira|nao|sim)\b", lead.group(1)) \
        and not any(similar(lead.group(1), n) for n in open_names or [])
    if draft_open and ((ANSWER_START.search(t) and not counted) or L.answer_kind(t) or CORRECTION.search(t)):
        return "responder"
    if recent_saved and (CORRECTION.search(t) or (ITEM_REF.match(t) and not counted
                                                   and not re.fullmatch(r"\s*\d{1,2}\s*", t))):
        return "responder"    # "2 é picanha" after everything was saved (2026-12-15: it went to the model)
    p = parse(raw, now or datetime.now())
    items = [i for g in p["grupos"] for i in g["itens"]]
    if not items:
        return None
    named = [i for i in items if content(i["nome"]) and any(w in vocabulary() or w in EN for w in content(i["nome"]))]
    amounts = [i for i in items if i.get("gramas") or i.get("qtd") is not None]
    if CORRECTION.search(t) or NEGATION.search(t):
        return "responder" if (draft_open or recent_saved) else None
    if draft_open:
        # a list of foods, each with its amount, is the meal told (again): logged anew, and what the
        # draft still asked about those foods is replaced (2026-12-15: the lunch sent again was read as
        # one answer and became one item)
        if len(items) >= 2 and len(amounts) == len(items):
            return "lancar"
        about_open = any(similar(i["nome"], n) for i in items for n in open_names or [])
        if about_open or not amounts or MEAL_IS.search(t) or not LOG_VERB.search(t) and not _meal_in(t):
            return "responder"
    if named and (LOG_VERB.search(t) or _meal_in(t) or len(amounts) >= 2 or (amounts and len(t.split()) <= 6)):
        return "lancar"
    return None
