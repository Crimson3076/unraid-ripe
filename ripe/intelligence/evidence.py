"""Strict model schemas, and the checks that turn model labels into evidence-backed classifications."""
from __future__ import annotations
import re
from typing import Literal
from pydantic import BaseModel, ConfigDict, Field

Category = Literal['breaking', 'migration', 'security', 'deprecation', 'feature', 'fix',
                   'performance', 'under_the_hood', 'docs', 'skip']
Severity = Literal['none', 'low', 'medium', 'high', 'critical']
RISK = ('breaking', 'migration', 'security')
# Higher wins when two providers label the same item differently: never lose a risk.
PRIORITY = {c: n for n, c in enumerate(('skip', 'docs', 'under_the_hood', 'performance', 'fix', 'feature',
                                        'deprecation', 'migration', 'breaking', 'security'))}
TAG_FOR = {'fix': 'bugfix', 'security': 'security', 'breaking': 'breaking', 'migration': 'migration',
           'deprecation': 'deprecation', 'performance': 'performance'}


class Strict(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)


class LabelItem(Strict):
    id: int
    category: Category
    text: str
    severity: Severity
    notable: bool


class LabelBatch(Strict):
    items: list[LabelItem]


class CompactLabel(Strict):
    """Faster form: the shown text is the original line, so the model writes only the category."""
    id: int
    category: Category
    severity: Severity = 'none'
    notable: bool = False


class CompactBatch(Strict):
    items: list[CompactLabel]


class AppliesItem(Strict):
    id: int = Field(ge=0)
    status: Literal['applies', 'might_apply', 'does_not_apply']
    reason: str
    profile_evidence: str


class AppliesBatch(Strict):
    items: list[AppliesItem]


def normalise(text: str) -> str:
    return ' '.join(str(text or '').casefold().split())


def has_evidence(quote: str, source: str) -> bool:
    return bool(normalise(quote)) and normalise(quote) in normalise(source)


def verify_labels(batch: LabelBatch | CompactBatch, allowed: set[int]) -> tuple[dict[int, dict], list[str]]:
    """Keep the first label per known id. Unknown ids and repeats are dropped and reported."""
    labels: dict[int, dict] = {}
    dropped: list[str] = []
    for item in batch.items:
        if item.id not in allowed:
            dropped.append(f'unknown_id:{item.id}')
        elif item.id in labels:
            dropped.append(f'duplicate_id:{item.id}')
        else:
            labels[item.id] = {'text': '', **item.model_dump()}
    dropped += [f'missing_id:{i}' for i in sorted(allowed - set(labels))]
    return labels, dropped


def keyword_warnings(items: list[dict]) -> list[dict]:
    """Only lines with explicit breaking wording (or under a breaking/upgrade heading) that ended up labelled
    as something harmless, or not labelled at all. Ordinary words like "must" or "required" never warn."""
    warnings = []
    for item in items:
        if item.get('risky') and item.get('category') not in ('breaking', 'migration', 'deprecation', 'security'):
            term = 'breaking' if re.search(r'\bbreaking\b', item['evidence'], re.I) else (item.get('section') or 'upgrade notes')
            state = 'was not labelled' if item.get('category') is None else f"was labelled {item['category'].replace('_', ' ')}"
            warnings.append({'term': term, 'quote': item['evidence'],
                             'message': f'A line that reads like a breaking change {state}; worth a look'})
    return warnings


def conservative_applicability(classification: dict | None) -> list[dict]:
    return [{'kind': kind, 'index': i, 'status': 'applies', 'reason': '',
             'evidence': '', 'profile_evidence': '', 'verified': False}
            for kind in RISK
            for i, _ in enumerate((classification or {}).get(kind, []))]


def verify_applicability(batch: AppliesBatch, refs: dict[int, tuple[str, str, int, str]],
                         profile: str) -> tuple[dict[tuple[str, str, int], dict], list[str]]:
    """refs maps a request id to (release_id, kind, index, release evidence). Exclusions need a real profile quote;
    a repeated id fails closed to "applies"."""
    output: dict[tuple[str, str, int], dict] = {}
    dropped: list[str] = []
    seen: set[int] = set()
    for item in batch.items:
        if item.id not in refs:
            dropped.append(f'unknown_id:{item.id}')
            continue
        release_id, kind, index, quote = refs[item.id]
        key = (release_id, kind, index)
        if item.id in seen:
            output.pop(key, None)
            dropped.append(f'duplicate_id:{item.id}')
            continue
        seen.add(item.id)
        quoted = has_evidence(item.profile_evidence, profile)
        if item.status != 'applies' and not quoted:
            dropped.append(f'profile_evidence:{item.id}')
            continue
        output[key] = {'kind': kind, 'index': index, 'status': item.status, 'reason': ' '.join(item.reason.split())[:400],
                       'evidence': quote, 'profile_evidence': item.profile_evidence if quoted else '', 'verified': True}
    return output, dropped
