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
    r"^\s*<\w+[^>]*\bhidden\b|"                          # hidden markup (Unraid release-note markers)
    r"made (?:their|his|her) first contribution|"
    r"^\s*[-=|:\s]{3,}$",                                # table rule / hr
    re.I)
_ATTRIBUTION = re.compile(
    r"(?:\s+(?:by|from)\s+@[\w.-]+(?:\[bot\])?(?:\s*(?:,|and)\s*@[\w.-]+)*)?"
    r"(?:\s+in\s+(?:https?://\S+|#\d+))?"
    r"(?:\s*\((?:#\d+|\[#\d+\]\([^)]*\)|[0-9a-f]{7,40})\))?\s*$", re.I)
# "**deps**: …", "deps(dev): …", "(deps) …": a dependency-scoped changelog line, whatever the verb.
_DEP_SCOPE = re.compile(r"^\W{0,4}(?:\*\*|__)?\s*(?:deps|deps-dev|dev-deps|dependencies|dependency updates?)\s*(?:\*\*|__)?\s*[:)\]]", re.I)
_SCOPE_PREFIX = re.compile(r"^(?:\*\*|__)[^*_]{1,30}(?:\*\*|__)\s*:\s*")
# Unraid OS notes list base packages as "openssh: version 10.2p1 (CVE-…)".
_PACKAGE_VERSION = re.compile(r"^(?:\[[\w.+-]{2,60}\]\([^)]*\)|[\w.+-]{2,40}):\s+version\s+\S+", re.I)
# A dependency/package line that says it is a security fix, even without an advisory ID.
_SECURITY_NOTE = re.compile(r"\[security\]|\bsecurity (?:fix|update|release|patch)", re.I)
_LINK_TEXT = re.compile(r"\[([^\]]*)\]\([^)]*\)")
_URL = re.compile(r"https?://\S+")
_BOT = re.compile(
    r"^(?:build|chore|fix)\((?:deps|deps-dev|dependencies)[^)]*\)\s*:|"
    r"^Bump\s+[\w@./-]+(?:\s|$)|"
    r"^(?:Update|Upgrade)\s+[\w@./-]+\s+(?:from\s+\S+\s+)?to\s+v?\d\S*|"
    r"^Update (?:dependency|module|docker tag|image)\b|"
    r"^Update\s+\S+\s+(?:docker\s+)?(?:digest|docker tag)\b|"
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
    children: list[str] = field(default_factory=list)  # a list introduced by this line ("The following APIs:")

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
    bare = _SCOPE_PREFIX.sub('', text)
    if _DEP_SCOPE.match(text) or _BOT.search(bare) or _PACKAGE_VERSION.match(text):
        # Renovate marks dependency updates that close an advisory with "[security]".
        return 'security' if _SECURITY_NOTE.search(text) else 'under_the_hood'
    if _HOUSEKEEPING.match(text):
        return 'skip'
    if _DOCS.match(text) or re.fullmatch(r"\s*(?:docs?|documentation)\s*", section, re.I):
        return 'docs'
    if re.search(r"\bdependenc(?:y|ies)\b", section, re.I) and re.match(r"(?:Bump|Update|Upgrade)\b", text, re.I):
        return 'under_the_hood'
    return None


def _join_wrapped(lines: list[str]) -> list[str]:
    """A bullet wrapped onto indented following lines (often just its "([#123](…))" PR link) is one line.
    Joined with a single space: evidence checks compare text with whitespace collapsed, so it still matches."""
    out: list[str] = []
    fenced = False
    for line in lines:
        if _FENCE.match(line):
            fenced = not fenced
            out.append(line)
            continue
        wrapped = (not fenced and out and line[:1] in (' ', '\t') and line.strip() and not _BULLET.match(line)
                   and not _HEADING.match(line) and _BULLET.match(out[-1]))
        if wrapped:
            out[-1] = out[-1].rstrip() + ' ' + line.strip()
        else:
            out.append(line)
    return out


@dataclass
class _Entry:
    text: str
    section: str
    bullet: bool
    indent: int


def _words(text: str) -> int:
    return len(re.findall(r"[A-Za-z]{2,}", _URL.sub('', _LINK_TEXT.sub(r'\1', text))))


# "This is GHSA-p5f5-3p5g-rfjw. We thank @x for reporting this security issue." credits the line above it.
_ATTRIBUTION_LINE = re.compile(r"^(?:this (?:is|was|fixes|addresses|resolves)\s+\[?|\[?)(?:CVE-\d{4}-\d+|GHSA-)", re.I)


def _lines(notes: str) -> list[_Entry]:
    entries: list[_Entry] = []
    section = ''
    skipping = False
    fenced = False
    for raw in _join_wrapped((notes or '').replace('\r\n', '\n').replace('\r', '\n').split('\n')):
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
        if not is_bullet and text.endswith(':') and _words(text) <= 3:
            section = text.strip(' *_:')[:80]  # "Fixed:" is a heading, not a change
            continue
        # Count words a reader sees: link targets and bare URLs do not make a line meaningful.
        if _words(text) < (2 if is_bullet else 3):
            continue
        entries.append(_Entry(text, section, is_bullet, len(raw) - len(raw.lstrip())))
    return entries


def _listy(children: list[_Entry]) -> bool:
    """Children that read as a list of names (APIs, flags, packages), not as separate changes."""
    short = sum(1 for c in children if c.text.startswith('`') or _words(c.text) <= 6)
    return len(children) >= 2 and short >= 0.6 * len(children)


def segment(notes: str) -> list[Item]:
    """Split notes into labelled-later items. Order follows the notes; ids are 1-based and stable for the text."""
    entries = _lines(notes)
    items: list[Item] = []
    seen: set[str] = set()
    index = 0
    while index < len(entries):
        entry = entries[index]
        index += 1
        advisory = sorted({m.upper() for m in ADVISORY.findall(entry.text)})
        if _ATTRIBUTION_LINE.match(entry.text) and items and advisory:
            # Credit for the change above: its advisory IDs belong to that line, which is now a security item.
            items[-1].advisory = sorted(set(items[-1].advisory) | set(advisory))
            items[-1].auto = 'security'
            continue
        children: list[_Entry] = []
        if entry.text.endswith(':') and _words(entry.text) >= 3:
            look = index
            while look < len(entries) and entries[look].bullet and entries[look].section == entry.section \
                    and (not entry.bullet or entries[look].indent > entry.indent):
                children.append(entries[look])
                look += 1
            if _listy(children):
                index = look
            else:
                children = []
        key = ' '.join(entry.text.casefold().split())
        if key in seen:
            continue
        seen.add(key)
        advisory = sorted(set(advisory) | {m.upper() for c in children for m in ADVISORY.findall(c.text)})
        auto = 'security' if advisory else _auto_category(entry.text, entry.section)
        items.append(Item(id=len(items) + 1, text=entry.text, section=entry.section, auto=auto, advisory=advisory,
                          children=[c.text for c in children]))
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
