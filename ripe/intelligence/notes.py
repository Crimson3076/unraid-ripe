"""Deterministic release-note preparation: split notes into numbered items before any model sees them.

Every item's ``evidence`` is a contiguous substring of the original notes (only a bullet marker and a
trailing contributor/PR attribution are trimmed), so a model that labels items by id can never produce
an unverifiable quote. Bot dependency bumps, CI/test/style commits and advisory IDs are recognised here,
without a model.
"""
from __future__ import annotations
import re
from dataclasses import dataclass, field

MAX_ITEMS = 300
MAX_ITEM_CHARS = 500

_HEADING = re.compile(r"^\s{0,3}#{1,6}\s+(.+?)\s*#*\s*$")
_BOLD_HEADING = re.compile(r"^\s*(?:\*\*|__)([^*_]{2,80}?)(?:\*\*|__)\s*:?\s*$")
_BULLET = re.compile(r"^\s*(?:[-*+•]|\d{1,3}[.)])\s+(?:\[[ xX]\]\s+)?")
_FENCE = re.compile(r"^\s*(?:```|~~~)")
_SKIP_SECTION = re.compile(r"\b(?:new contributors?|contributors|thanks|thank you|sponsors?|assets|checksums?)\b", re.I)
_NOISE = re.compile(
    r"^\s*(?:\*\*)?full changelog(?:\*\*)?\s*:|"         # **Full Changelog**: url
    r"^\s*https?://\S+\s*$|"                             # bare link
    r"^\s*!\[[^\]]*\]\([^)]*\)\s*$|"                     # image only
    r"^\s*<!--.*-->\s*$|^\s*</?\w+[^>]*>\s*$|"           # html comment / lone tag
    r"made (?:their|his|her) first contribution|"
    r"^\s*[-=|:\s]{3,}$",                                # table rule / hr
    re.I)
_ATTRIBUTION = re.compile(
    r"(?:\s+(?:by|from)\s+@[\w.-]+(?:\[bot\])?(?:\s*(?:,|and)\s*@[\w.-]+)*)?"
    r"(?:\s+in\s+(?:https?://\S+|#\d+))?"
    r"(?:\s*\((?:#\d+|\[#\d+\]\([^)]*\)|[0-9a-f]{7,40})\))?\s*$", re.I)
_BOT = re.compile(
    r"^(?:build|chore|fix)\((?:deps|deps-dev|dependencies)[^)]*\)\s*:|"
    r"^(?:Bump|Update|Upgrade)\s+[\w@./-]+\s+(?:from\s+\S+\s+)?to\s+\S+|"
    r"^Update (?:dependency|module|docker tag|image)\b|"
    r"^Lock file maintenance\b|\b(?:dependabot|renovate)(?:\[bot\])?\b",
    re.I)
_HOUSEKEEPING = re.compile(r"^(?:ci|test|tests|style|refactor|chore\(ci\)|chore\(release\)|release)(?:\([^)]*\))?!?\s*:", re.I)
_DOCS = re.compile(r"^docs?(?:\([^)]*\))?\s*:", re.I)
ADVISORY = re.compile(r"\bCVE-\d{4}-\d{4,}\b|\bGHSA(?:-[23456789cfghjmpqrvwx]{4}){3}\b", re.I)
_BREAKING_WORD = re.compile(r"\bbreaking\b", re.I)
_NEGATED = re.compile(r"\b(?:not|no|non|never|without|isn't|aren't|wasn't|nothing)\b[\w\s-]{0,12}$", re.I)
_BREAKING_SECTION = re.compile(r"\bbreaking\b|\bupgrade notes?\b|\bmigration\b|\bbefore (?:you )?(?:upgrad|updat)", re.I)
_CONVENTIONAL_BANG = re.compile(r"^\w+(?:\([^)]*\))?!:")


@dataclass
class Item:
    id: int
    text: str                 # contiguous substring of the notes; also the evidence quote
    section: str = ''
    auto: str | None = None   # category decided without a model
    advisory: list[str] = field(default_factory=list)

    @property
    def risky(self) -> bool:
        """Wording a model must not wave away: explicit breaking language or a breaking-changes section."""
        breaking = any(not _NEGATED.search(self.text[max(0, m.start() - 24):m.start()])
                       for m in _BREAKING_WORD.finditer(self.text))
        return bool(breaking or _CONVENTIONAL_BANG.match(self.text) or _BREAKING_SECTION.search(self.section))


def _clean(line: str) -> str:
    text = _BULLET.sub('', line, count=1).strip()
    trimmed = _ATTRIBUTION.sub('', text).strip()
    # Never trim a line down to nothing (e.g. a bare "(#123)").
    text = trimmed if len(trimmed) >= 3 else text
    text = text.strip(' |')
    return text[:MAX_ITEM_CHARS].rstrip()


def _auto_category(text: str, section: str) -> str | None:
    if _BOT.search(text):
        return 'under_the_hood'
    if _HOUSEKEEPING.match(text):
        return 'skip'
    if _DOCS.match(text) or re.fullmatch(r"\s*(?:docs?|documentation)\s*", section, re.I):
        return 'docs'
    if re.search(r"\bdependenc(?:y|ies)\b", section, re.I) and re.match(r"(?:Bump|Update|Upgrade)\b", text, re.I):
        return 'under_the_hood'
    return None


def segment(notes: str) -> list[Item]:
    """Split notes into labelled-later items. Order follows the notes; ids are 1-based and stable for the text."""
    items: list[Item] = []
    seen: set[str] = set()
    section = ''
    skipping = False
    fenced = False
    for raw in (notes or '').replace('\r\n', '\n').replace('\r', '\n').split('\n'):
        if _FENCE.match(raw):
            fenced = not fenced
            continue
        if fenced or not raw.strip():
            continue
        heading = _HEADING.match(raw) or _BOLD_HEADING.match(raw)
        if heading:
            section = heading.group(1).strip(' *_:')[:80]
            skipping = bool(_SKIP_SECTION.search(section)) and not _BREAKING_SECTION.search(section)
            continue
        is_bullet = bool(_BULLET.match(raw))
        if skipping and not is_bullet:
            skipping = False  # prose after a contributor list belongs to the release again
        if skipping or _NOISE.search(raw):
            continue
        text = _clean(raw)
        words = len(re.findall(r"[A-Za-z0-9]{2,}", text))
        if words < (2 if is_bullet else 3):
            continue
        key = ' '.join(text.casefold().split())
        if key in seen:
            continue
        seen.add(key)
        advisory = sorted({m.upper() for m in ADVISORY.findall(text)})
        auto = 'security' if advisory else _auto_category(text, section)
        items.append(Item(id=len(items) + 1, text=text, section=section, auto=auto, advisory=advisory))
    if len(items) > MAX_ITEMS:
        # Keep everything risky or advisory-bearing; trim ordinary lines from the end.
        keep = {i.id for i in items if i.advisory or i.risky}
        budget = MAX_ITEMS - len(keep)
        items = [i for i in items if i.id in keep or (budget := budget - 1) >= 0]
    return items


def batches(items: list[Item], max_items: int = 60, max_chars: int = 6000) -> list[list[Item]]:
    """Group the items a model must label into requests that fit a small context window."""
    groups: list[list[Item]] = []
    current: list[Item] = []
    size = 0
    for item in items:
        if current and (len(current) >= max_items or size + len(item.text) > max_chars):
            groups.append(current)
            current, size = [], 0
        current.append(item)
        size += len(item.text) + len(item.section)
    if current:
        groups.append(current)
    return groups
