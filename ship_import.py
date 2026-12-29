"""
Turns a pasted list or an uploaded fleet file into catalog ship names.

Pure logic with no Discord or database code, so it can be tested on its own:
    python -m unittest discover tests

    read_fleet_file()  file bytes -> pasted-style text or (name, qty) pairs
    ShipMatcher        "2x connie andromeda" -> 2, "Constellation Andromeda"
"""

import csv
import io
import json
import re
import unicodedata
from dataclasses import dataclass, field
from difflib import SequenceMatcher, get_close_matches

MAX_QTY = 999
MAX_ENTRIES = 300
MAX_FILE_BYTES = 1_000_000
MAX_CANDIDATES = 24         # a Discord dropdown holds 25; one slot is "skip"


class ImportProblem(ValueError):
    """The list or file can't be used. The message is safe to show to the member."""


@dataclass
class Entry:
    raw: str                                    # what the member wrote, without the quantity
    qty: int
    ship: str | None = None                     # catalog name, once known
    candidates: list[str] = field(default_factory=list)

    @property
    def valid_qty(self) -> bool:
        return 1 <= self.qty <= MAX_QTY


# ---------- Names ----------

# Nicknames that spelling correction can't work out.
WORD_ALIASES = {
    "cutty": "cutlass",
    "connie": "constellation",
    "conny": "constellation",
    "herc": "hercules",
    "tali": "retaliator",
    "cat": "caterpillar",
}
FULL_ALIASES = {
    "msr": "mercury star runner",
    "bmm": "merchantman",
    "890j": "890 jump",
}
# Words that appear in some official names but don't tell ships apart.
NOISE_WORDS = {"starlifter", "starfighter", "edition"}
MANUFACTURERS = [
    "aegis dynamics", "aegis", "anvil aerospace", "anvil", "aopoa", "argo astronautics",
    "argo", "banu", "consolidated outland", "crusader industries", "crusader",
    "drake interplanetary", "drake", "esperia", "gatac manufacture", "gatac",
    "greycat industrial", "greycat", "kruger intergalactic", "kruger", "misc", "mirai",
    "origin jumpworks", "origin", "roberts space industries", "rsi", "tumbril",
]


_ROMAN = ["", "i", "ii", "iii", "iv", "v"]


def normalize(name: str) -> str:
    """Lowercase, drop accents, turn punctuation into spaces."""
    text = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode().lower()
    text = re.sub(r"[^a-z0-9]+", " ", text).strip()
    return re.sub(r"\bmk ?([1-5])\b", lambda m: "mk " + _ROMAN[int(m.group(1))], text)


def _words(text: str) -> frozenset[str]:
    return frozenset(text.split()) - NOISE_WORDS


def _strip_manufacturer(norm: str) -> str:
    for maker in sorted(MANUFACTURERS, key=len, reverse=True):
        if norm.startswith(maker + " "):
            return norm[len(maker) + 1:]
    return norm


def same_ship_key(name: str) -> frozenset[str]:
    """Equal for two spellings of one ship: 'Hull D' / 'MISC Hull D', 'Spirit A1' / 'A1 Spirit'."""
    return _words(_strip_manufacturer(normalize(name)))


def plan_catalog_sync(
    existing: list[str], live: list[tuple[str, str]], aliases: dict[str, str]
) -> tuple[list[tuple[str, str]], dict[str, str]]:
    """
    Compare the catalog with the live ship list.
    Returns (ships to add, {existing name: live name} for the same ship under another name).
    """
    live_by_name: dict[str, tuple[str, str]] = {}
    for name, manufacturer in live:
        live_by_name.setdefault(name.lower(), (name, manufacturer))
    by_key: dict[frozenset[str], list[str]] = {}
    for name, _ in live_by_name.values():
        by_key.setdefault(same_ship_key(name), []).append(name)

    renames = {}
    for name in existing:
        matches = by_key.get(same_ship_key(name), [])
        if name.lower() not in live_by_name and len(matches) == 1:
            renames[name] = matches[0]

    known = {n.lower() for n in existing}
    known |= {old.lower() for old, new in aliases.items() if new.lower() in known}
    return [ship for key, ship in live_by_name.items() if key not in known], renames


# ---------- Quantities ----------

_LIST_MARKER = re.compile(r"^\s*(?:[-*•–]\s*|\d+[.)]\s+)")
_QTY_PATTERNS = [
    # (pattern, quantity group, name group)
    (re.compile(r"^(\d{1,9})\s*[x×]\s+(.+)$", re.I), 1, 2),             # 2x Carrack, 2 x Carrack
    (re.compile(r"^(\d{1,9})[x×](?=[a-z])(.+)$", re.I), 1, 2),          # 2xCarrack
    (re.compile(r"^[x×]([02-9]|\d{2,9})\s+(.+)$", re.I), 1, 2),         # x2 Carrack (not "X1 Force")
    (re.compile(r"^(.+?)\s*\(\s*[x×]?\s*(\d{1,9})\s*[x×]?\s*\)$", re.I), 2, 1),  # Carrack (2)
    (re.compile(r"^(.+?)[\s:–-]+[x×]\s*(\d{1,9})$", re.I), 2, 1),       # Carrack x2
    (re.compile(r"^(\d{1,2})\s+(.+)$"), 1, 2),                          # 2 Carrack (not "890 Jump")
    (re.compile(r"^(.+?)(?<!\bmk)[\s:–-]+(\d{1,2})$", re.I), 2, 1),     # Carrack 2, Carrack: 2
]


class ShipMatcher:
    def __init__(self, catalog: list[str], aliases: dict[str, str] | None = None):
        self.catalog = list(catalog)
        self._compact: dict[str, str] = {}
        self._word_sets: list[tuple[str, frozenset[str]]] = []
        vocabulary: set[str] = set()
        for name in self.catalog:
            norm = normalize(name)
            self._compact.setdefault(norm.replace(" ", ""), name)
            words = _words(norm)
            self._word_sets.append((name, words))
            vocabulary |= words
        for old, name in (aliases or {}).items():
            self._compact.setdefault(normalize(old).replace(" ", ""), name)
        # Short words and model numbers ("MAX", "C2") must be exact: one letter
        # off is usually a different ship, not a typo.
        self._typo_words = sorted(w for w in vocabulary if len(w) >= 4 and w.isalpha())
        self._vocabulary = vocabulary

    def _exact(self, text: str) -> str | None:
        return self._compact.get(normalize(text).replace(" ", ""))

    def split_quantity(self, token: str) -> tuple[str, int]:
        """'2x Carrack' -> ('Carrack', 2). Names that merely look like quantities are kept whole."""
        token = " ".join(_LIST_MARKER.sub("", token).split())
        if self._exact(token):
            return token, 1
        for pattern, qty_group, name_group in _QTY_PATTERNS:
            match = pattern.match(token)
            if match:
                return match.group(name_group).strip(" :-–"), int(match.group(qty_group))
        return token, 1

    def parse_text(self, text: str) -> list[tuple[str, int]]:
        pairs = []
        for token in re.split(r"[\n\r,;]+", text):
            name, qty = self.split_quantity(token)
            if normalize(name):
                pairs.append((name, qty))
        return pairs

    def _fix_word(self, word: str) -> str:
        word = WORD_ALIASES.get(word, word)
        if word in self._vocabulary or len(word) < 4 or not word.isalpha():
            return word
        close = get_close_matches(word, self._typo_words, n=1, cutoff=0.82)
        return close[0] if close else word

    def match(self, raw: str) -> tuple[str | None, list[str]]:
        """Returns (ship, []) when confident, otherwise (None, closest candidates)."""
        exact = self._exact(raw)
        if exact:
            return exact, []

        norm = _strip_manufacturer(normalize(raw))
        norm = FULL_ALIASES.get(norm, norm)
        exact = self._compact.get(norm.replace(" ", ""))
        if exact:
            return exact, []

        fixed = " ".join(self._fix_word(w) for w in norm.split() if w not in NOISE_WORDS)
        exact = self._compact.get(fixed.replace(" ", ""))
        if exact:
            return exact, []

        # Every word appears in the ship's name: "andromeda", "c2 hercules".
        words = _words(fixed)
        containing = [(n, w) for n, w in self._word_sets if words and words <= w]
        for name, name_words in containing:
            # Unique, or the base model that every other hit is a variant of.
            if all(name_words <= other for _, other in containing):
                return name, []

        return None, self._candidates(fixed, words, [n for n, _ in containing])

    def _candidates(self, fixed: str, words: frozenset[str], containing: list[str]) -> list[str]:
        compact = fixed.replace(" ", "")
        long_words = {w for w in words if len(w) >= 4}
        scored = []
        for name, name_words in self._word_sets:
            score = SequenceMatcher(None, compact, normalize(name).replace(" ", "")).ratio()
            if name in containing:
                score += 2
            elif long_words & name_words:
                score += 1
            if score >= 0.65:
                scored.append((-score, name))
        return [name for _, name in sorted(scored)[:MAX_CANDIDATES]]

    def build_entries(self, pairs: list[tuple[str, int]]) -> list[Entry]:
        if not pairs:
            raise ImportProblem("I couldn't find any ship names in that.")
        merged: dict[str, Entry] = {}
        for raw, qty in pairs:
            raw = " ".join(re.sub(r"[,;]", " ", raw).split())[:100]
            key = normalize(raw)
            if not key:
                continue
            # Keep a bad quantity separate so it can't hide inside a valid total.
            if not 1 <= qty <= MAX_QTY:
                key += f"|bad{len(merged)}"
            if key in merged:
                merged[key].qty += qty
            else:
                merged[key] = Entry(raw, qty)
            if len(merged) > MAX_ENTRIES:
                raise ImportProblem(
                    f"That list has more than {MAX_ENTRIES} different ships. Split it into smaller lists."
                )
        entries = list(merged.values())
        if not entries:
            raise ImportProblem("I couldn't find any ship names in that.")
        for entry in entries:
            entry.ship, entry.candidates = self.match(entry.raw)
        return entries


def already_owned_lines(totals: dict[str, int], owned: dict[str, int]) -> list[str]:
    """One line per listed ship the member already has, showing what adding would do."""
    return [
        f"{name}: you have {owned[name]}, adding makes {owned[name] + qty}"
        for name, qty in totals.items() if owned.get(name)
    ]


# ---------- Files ----------

_NAME_KEYS = ["name", "ship", "shipname", "model", "modelname", "vehicle", "defaulttext"]
_QTY_KEYS = ["quantity", "qty", "count", "amount", "owned"]
_LIST_KEYS = ["ships", "vehicles", "fleet", "hangar", "items", "data"]


def _key(text) -> str:
    return re.sub(r"[^a-z]", "", str(text or "").lower())


def _to_qty(value) -> int:
    if value is None or str(value).strip() == "":
        return 1
    match = re.fullmatch(r"\s*[x×]?\s*(-?\d{1,9})(?:\.0+)?\s*[x×]?\s*", str(value), re.I)
    return int(match.group(1)) if match else 0      # 0 shows up as an invalid quantity


def _from_record(record: dict) -> tuple[str, int] | None:
    fields = {_key(k): v for k, v in record.items()}
    name = next((fields[k] for k in _NAME_KEYS if isinstance(fields.get(k), str) and fields[k].strip()), None)
    if name is None:
        return None
    return name.strip(), _to_qty(next((fields[k] for k in _QTY_KEYS if k in fields), None))


def _from_json(data) -> list[tuple[str, int]]:
    # StarJump Fleet Viewer: one canvas item per ship, mixed with text labels.
    if isinstance(data, dict) and isinstance(data.get("canvasItems"), list):
        pairs = []
        for item in data["canvasItems"]:
            if not isinstance(item, dict) or item.get("itemType") != "SHIP":
                continue
            name = item.get("defaultText") or str(item.get("shipSlug") or "").replace("-", " ")
            if isinstance(name, str) and name.strip():
                pairs.append((name.strip(), 1))
        return pairs

    if isinstance(data, dict):
        fields = {_key(k): v for k, v in data.items()}
        data = next((fields[k] for k in _LIST_KEYS if isinstance(fields.get(k), list)), None)
    if not isinstance(data, list):
        raise ImportProblem("I can read that JSON file, but I can't find a list of ships in it.")
    pairs = []
    for item in data:
        if isinstance(item, str) and item.strip():
            pairs.append((item.strip(), 1))
        elif isinstance(item, dict):
            pair = _from_record(item)
            if pair:
                pairs.append(pair)
    return pairs


def _from_csv(text: str) -> list[tuple[str, int]] | None:
    """Rows from a CSV/TSV with a recognizable header, or None if it isn't one."""
    lines = text.splitlines()
    header = lines[0] if lines else ""
    delimiter = max(",;\t", key=header.count)
    if not any(_key(cell) in _NAME_KEYS for cell in header.split(delimiter)):
        return None
    reader = csv.DictReader(io.StringIO(text), delimiter=delimiter)
    pairs = []
    for row in reader:
        row.pop(None, None)
        pair = _from_record(row)
        if pair:
            pairs.append(pair)
    return pairs


def read_fleet_file(data: bytes, matcher: ShipMatcher) -> list[tuple[str, int]]:
    """Read a JSON, CSV or plain-text ship list."""
    if len(data) > MAX_FILE_BYTES:
        raise ImportProblem("That file is too big. The limit is 1 MB.")
    try:
        text = data.decode("utf-16" if data[:2] in (b"\xff\xfe", b"\xfe\xff") else "utf-8-sig")
    except UnicodeDecodeError:
        text = None
    if text is None or "\0" in text:
        raise ImportProblem("I can't read that file. Upload a JSON, CSV or plain-text file.")
    text = text.strip()

    if text[:1] in ("{", "["):
        try:
            pairs = _from_json(json.loads(text))
        except ImportProblem:
            raise
        except (ValueError, RecursionError):
            raise ImportProblem("That looks like a JSON file, but it's damaged or incomplete.") from None
    else:
        try:
            pairs = _from_csv(text)
        except csv.Error:
            raise ImportProblem("That CSV file is damaged or incomplete.") from None
        if pairs is None:
            pairs = matcher.parse_text(text)
    if not pairs:
        raise ImportProblem("I couldn't find any ships in that file.")
    return pairs
