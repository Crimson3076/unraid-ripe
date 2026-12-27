"""A short plain-English summary of everything since the installed version: one local call per app.

The labelled lines stay the source of truth. The model only rewords them, and every sentence must point at the
lines it came from; sentences that do not, or that contain a number or setting those lines lack, are dropped.
"""
from __future__ import annotations
import hashlib
import json
import re
from functools import lru_cache
from typing import Any

from pydantic import BaseModel, ConfigDict

from ripe.models import AppRecord, Release, Settings
from .evidence import RISK, normalise
from .privacy import redact_text
from .service import LogCall, SUMMARY_PROMPT_VERSION, _structured, prompt_digest

SECTIONS = ('todo', 'security', 'added', 'fixed', 'changed')
SECTION_LIMITS = {'todo': 6}
KINDS = {'action': 'action', 'security': 'security', 'features': 'feature', 'fixes': 'fix'}
# Lines sent to the model per group. The rest stay in the full list below the summary.
INPUT_LIMITS = {'action': 40, 'security': 25, 'features': 40, 'fixes': 40}
# Which kinds of line may back a sentence in each section. An "action" line can turn out to need no action.
ALLOWED = {'todo': {'action', 'security'}, 'security': {'security', 'action'}, 'added': {'feature', 'action'},
           'fixed': {'fix', 'action'}, 'changed': {'action', 'feature', 'fix'}}
MAX_TEXT = 400

_HASH = re.compile(r'\b[0-9a-f]{40}\b:?\s*')
_LINK = re.compile(r'!?\[([^\]]{0,300})\]\([^)\s]{0,500}\)')
_URL = re.compile(r'<?https?://[^\s>)]{1,500}>?')
# These three run on text whose whitespace is already collapsed, so a single optional space is enough.
_CREDIT = re.compile(r' ?\(?(?:thanks |by )@[\w\-\[\]]{1,60}(?: in\b)?\)?', re.I)
_BRACKETS = re.compile(r' ?[\[(]([^\[\]()]{0,300})[\])]')
_REF = re.compile(r'(?:PR ?)?#?[0-9a-f]{0,40}')
# Anything a reader could act on literally: numbers, versions, SETTING_NAMES, `code`, paths.
_LITERAL = re.compile(r'`[^`]+`|\b[\w.\-/]*\d[\w.\-/]*|\b[A-Z][A-Z0-9]*_[A-Z0-9_]+\b')


class Sentence(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    text: str
    ids: list[int]


class SummaryAnswer(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    headline: str
    todo: list[Sentence]
    security: list[Sentence]
    added: list[Sentence]
    fixed: list[Sentence]
    changed: list[Sentence]


def _drop_refs(match: re.Match) -> str:
    """Remove brackets that hold only pull request numbers or commit hashes."""
    parts = match.group(1).split(',')
    return '' if all(_REF.fullmatch(part.strip()) for part in parts) else match.group(0)


@lru_cache(maxsize=20_000)
def clean_line(text: str) -> str:
    """A changelog line without the parts that only matter on GitHub."""
    text = _HASH.sub('', ' '.join(str(text or '').split()))
    text = _URL.sub('', _LINK.sub(r'\1', text))
    text = _BRACKETS.sub(_drop_refs, ' '.join(_CREDIT.sub('', text).split()))
    return ' '.join(text.replace('**', '').split())


def _excluded(releases: list[Release]) -> set[tuple[str, str]]:
    """(version, line) of risks the local check showed do not apply to this installation."""
    found = set()
    for release in releases:
        lists = release.classification or {}
        for entry in release.applicability or []:
            rows = lists.get(entry.get('kind'), []) if entry.get('kind') in RISK else []
            if entry.get('verified') and entry.get('status') == 'does_not_apply' and entry.get('index', -1) < len(rows):
                found.add((release.version, normalise(rows[entry['index']].get('evidence', ''))))
    return found


def summary_items(rollup: dict | None, releases: list[Release]) -> list[dict]:
    """The numbered lines the summary is written from, most important group first."""
    skip = _excluded(releases)
    items = []
    for group, kind in KINDS.items():
        rows = [r for r in ((rollup or {}).get('groups') or {}).get(group, [])
                if r.get('source') == 'release' and (r['release'], normalise(r['evidence'])) not in skip]
        for row in rows[:INPUT_LIMITS[group]]:
            if text := clean_line(row['text']):
                items.append({'id': len(items) + 1, 'kind': kind, 'text': text[:MAX_TEXT],
                              'release': row['release'], 'evidence': row['evidence']})
    return items


def summary_key(app: AppRecord, items: list[dict], settings: Settings) -> str:
    values = [app.name, app.installed_version or '', settings.ollama_url, settings.local_model,
              prompt_digest(SUMMARY_PROMPT_VERSION), json.dumps([[i['kind'], i['text']] for i in items], ensure_ascii=False)]
    return hashlib.sha256('\0'.join(values).encode()).hexdigest()


def _literals_ok(text: str, source: str) -> bool:
    known = source.casefold()
    return all(m.group(0).strip('`').rstrip('.').casefold() in known for m in _LITERAL.finditer(text))


def verify_summary(answer: SummaryAnswer, items: list[dict], context: str = '') -> tuple[dict, list[str]]:
    by_id = {i['id']: i for i in items}
    dropped: list[str] = []
    sections: dict[str, list[dict]] = {}
    used: set[int] = set()
    for section in SECTIONS:
        kept = []
        for sentence in getattr(answer, section):
            text = ' '.join(sentence.text.split())
            ids = [i for i in dict.fromkeys(sentence.ids) if i in by_id and by_id[i]['kind'] in ALLOWED[section]]
            if not text or not ids:
                dropped.append(f'{section}:no_source')
            elif not _literals_ok(text, ' '.join([context, *(by_id[i]['text'] for i in ids)])):
                dropped.append(f'{section}:unsupported_detail')
            elif len(kept) >= SECTION_LIMITS.get(section, 4):
                dropped.append(f'{section}:over_limit')
            else:
                used.update(ids)
                kept.append({'text': text[:300], 'sources': [{'release': by_id[i]['release'], 'evidence': by_id[i]['evidence']} for i in ids]})
        if kept:
            sections[section] = kept
    headline = ' '.join(answer.headline.split())[:240]
    if not _literals_ok(headline, ' '.join([context, *(i['text'] for i in items)])):
        dropped.append('headline:unsupported_detail')
        headline = ''
    # Never let the short version hide a possible step: say how many such lines it does not mention.
    missed = sum(1 for i in items if i['kind'] == 'action' and i['id'] not in used)
    return {'headline': headline, 'sections': sections, 'unmentioned': missed}, dropped


async def summarise(app: AppRecord, items: list[dict], settings: Settings, latest: str | None, *,
                    log_call: LogCall = lambda _: None) -> dict[str, Any] | None:
    """Raises LLMUnavailable when the model cannot answer. None means it answered but nothing could be verified."""
    name = redact_text(app.name, private=True)
    payload = {'app': name, 'from': redact_text(app.installed_version or 'unknown', private=True), 'to': redact_text(latest or '', private=True),
               'items': [{'id': i['id'], 'kind': i['kind'], 'text': redact_text(i['text'], private=True)} for i in items]}
    context = f'{app.name} {app.installed_version or ""} {latest or ""}'
    result, _ = await _structured('local', settings.local_model, SUMMARY_PROMPT_VERSION, payload, SummaryAnswer, settings, None,
                                  log_call, 'app:' + app.id, 0, lambda parsed: verify_summary(parsed, items, context))
    return {**result, 'model': settings.local_model} if result['sections'] else None
