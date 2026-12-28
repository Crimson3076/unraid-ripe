"""Release labelling and local applicability.

Notes are split into numbered items in code (notes.py). A model only assigns each item id a category and a
short restatement, so every claim it makes points at a real line of the notes. Everything shown later
(tags, security/breaking/migration lists, the "Since your version" rollup and the rollback view) is built
from those labels without further model calls.
"""
from __future__ import annotations
import hashlib
import json
import time
from collections.abc import Callable
from importlib.resources import files
from typing import Any

import httpx
from pydantic import ValidationError
from ripe.models import AppRecord, Release, Settings
from .evidence import (PRIORITY, RISK, TAG_FOR, AppliesBatch, CompactBatch, LabelBatch, conservative_applicability,
                       keyword_warnings, verify_applicability, verify_labels)
from .notes import Item, batches, segment
from .privacy import local_model_url, profile_text, redact_text, sanitize_profile, sanitize_value

PROMPT_VERSION = 'label-v1'
COMPACT_PROMPT_VERSION = 'label-compact-v1'
APPLICABILITY_PROMPT_VERSION = 'applicability-v2'
SUMMARY_PROMPT_VERSION = 'summary-v1'
PROMPTS = (PROMPT_VERSION, COMPACT_PROMPT_VERSION, APPLICABILITY_PROMPT_VERSION, SUMMARY_PROMPT_VERSION)
# Very long notes (Unraid OS docs, monthly Home Assistant releases): risky lines always go to the model,
# ordinary lines beyond this many are left unlabelled rather than costing many extra batches.
MAX_MODEL_ITEMS = 120
MAX_NOTES = 500_000
APPLICABILITY_BATCH = 40
# How often a line is asked when the answer cannot be verified.
ANSWER_TRIES = 3
CTX_MARGIN = 1024
MAX_NUM_CTX = 32768
LogCall = Callable[[dict[str, Any]], None]


class LLMUnavailable(RuntimeError):
    pass


class InvalidOutput(LLMUnavailable):
    pass


def _prompt(name: str) -> str:
    return files('ripe').joinpath('prompts', name + '.txt').read_text(encoding='utf-8')


def prompt_digest(name: str = APPLICABILITY_PROMPT_VERSION) -> str:
    """Content digest so editing a prompt invalidates cached model output."""
    if name not in PROMPTS:
        raise ValueError('Unknown prompt version')
    return hashlib.sha256(_prompt(name).encode()).hexdigest()


def label_prompt(settings: Settings) -> str:
    return PROMPT_VERSION if settings.label_rewrites else COMPACT_PROMPT_VERSION


def model_items(items: list[Item]) -> list[Item]:
    """Lines the model labels: every risky or unruled line, capped for very long notes (risky lines first)."""
    candidates = [i for i in items if i.auto is None]
    if len(candidates) <= MAX_MODEL_ITEMS:
        return candidates
    keep = {i.id for i in candidates if i.risky}
    for item in candidates:
        if len(keep) >= MAX_MODEL_ITEMS:
            break
        keep.add(item.id)
    return [i for i in candidates if i.id in keep]


def classification_key(release: Release, app: AppRecord, settings: Settings) -> str:
    """Only public labelling inputs; never invalidated by a profile edit."""
    prompt = label_prompt(settings)
    values = [app.upstream_repo or app.name, release.version, release.notes, prompt,
              _prompt(prompt), settings.ollama_url,
              settings.classification_provider, settings.local_model, settings.gemini_model,
              str(settings.second_opinion), str(release.id.startswith(('github:', 'unraid:')))]
    return hashlib.sha256('\0'.join(values).encode()).hexdigest()


def _audit(log_call: LogCall, **entry: Any) -> None:
    # Log prompt identity and sizes, never raw inputs or headers/keys.
    log_call(sanitize_value(entry, private=True))


def _estimate_tokens(text: str) -> int:
    # ASCII is about 3 chars/token (JSON is dense); other scripts are closer to 1 token/char.
    ascii_chars = len(text.encode('ascii', 'ignore'))
    return ascii_chars // 3 + (len(text) - ascii_chars)


def local_num_ctx(prompt: str, user: str, settings: Settings) -> int:
    """The configured context, doubled only when this request would not fit (prompt + input + output + margin).
    Doubling keeps the number of distinct sizes small, so Ollama rarely reloads the model."""
    needed = _estimate_tokens(prompt) + _estimate_tokens(user) + settings.local_max_output + CTX_MARGIN
    size = settings.local_context
    while size < needed and size < MAX_NUM_CTX:
        size *= 2
    return size


async def _call_model(provider: str, model: str, prompt: str, payload: dict,
                      settings: Settings, key: str | None, schema: dict | None = None) -> str:
    user = json.dumps(payload, ensure_ascii=False)
    if provider == 'local':
        url = local_model_url(settings.ollama_url)
        async with httpx.AsyncClient(timeout=300, trust_env=False, follow_redirects=False) as client:
            response = await client.post(url + '/api/chat', json={
                'model': model, 'stream': False, 'think': False,
                # A JSON schema constrains decoding, so a small model cannot drift out of shape.
                'format': schema or 'json',
                'keep_alive': settings.local_keep_alive,
                'messages': [{'role': 'system', 'content': prompt}, {'role': 'user', 'content': user}],
                'options': {'temperature': 0, 'num_ctx': local_num_ctx(prompt, user, settings),
                            'num_predict': settings.local_max_output},
            })
        if response.status_code != 200:
            raise LLMUnavailable(f'Local model HTTP {response.status_code}')
        try:
            content = response.json()['message']['content']
        except (KeyError, ValueError, TypeError):
            raise LLMUnavailable('Local model response shape invalid') from None
    elif provider == 'gemini':
        if not key:
            raise LLMUnavailable('Gemini key is not configured')
        import re
        if not re.fullmatch(r'[A-Za-z0-9._-]{1,100}', model):
            raise LLMUnavailable('Gemini model name invalid')
        # key is in a header, never URL/query or logging; the payload holds public release text only.
        async with httpx.AsyncClient(timeout=90, trust_env=True, follow_redirects=False) as client:
            response = await client.post(
                f'https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent',
                headers={'x-goog-api-key': key},
                json={'systemInstruction': {'parts': [{'text': prompt}]},
                      'contents': [{'role': 'user', 'parts': [{'text': user}]}],
                      'generationConfig': {'temperature': 0, 'responseMimeType': 'application/json',
                                           'maxOutputTokens': 8192}},
            )
        if response.status_code != 200:
            raise LLMUnavailable(f'Gemini HTTP {response.status_code}')
        try:
            content = ''.join(part.get('text', '') for part in response.json()['candidates'][0]['content']['parts'])
        except (KeyError, IndexError, ValueError, TypeError):
            raise LLMUnavailable('Gemini response shape invalid') from None
    else:
        raise LLMUnavailable('Unknown model provider')
    if not isinstance(content, str) or len(content) > 160_000:
        raise LLMUnavailable('Model output is empty, invalid or too large')
    return content


async def _structured(provider: str, model: str, prompt_name: str, payload: dict,
                      schema: type, settings: Settings, key: str | None,
                      log_call: LogCall, release_id: str, chunk_index: int,
                      verifier: Callable) -> tuple[Any, list[str]]:
    prompt = _prompt(prompt_name)
    json_schema = schema.model_json_schema()
    for attempt in range(2):
        started = time.monotonic()
        output = ''
        entry = {'model': model, 'provider': provider, 'prompt_version': prompt_name,
                 'release_id': release_id, 'input_size': len(prompt) + len(json.dumps(payload)),
                 'retry': attempt, 'chunk_index': chunk_index}
        try:
            output = await _call_model(provider, model, prompt, payload, settings, key, json_schema)
            parsed = schema.model_validate_json(output)
            # Secret material is removed before it can be stored, even if a model emits a token-looking string.
            parsed = schema.model_validate(sanitize_value(parsed.model_dump()))
            result, dropped = verifier(parsed)
        except (ValidationError, json.JSONDecodeError) as exc:
            _audit(log_call, **entry, output=redact_text(output, secrets=(key or '',)),
                   duration_ms=round((time.monotonic() - started) * 1000),
                   evidence_passed=False, outcome='invalid_json', error=type(exc).__name__)
            if attempt == 0:
                prompt += '\nYour previous response failed strict JSON/schema validation. Return ONLY the complete requested JSON shape, with no extra fields.'
                continue
            raise InvalidOutput('Model returned invalid structured JSON twice') from None
        except (httpx.HTTPError, LLMUnavailable, ValueError) as exc:
            _audit(log_call, **entry, output='',
                   duration_ms=round((time.monotonic() - started) * 1000),
                   evidence_passed=False, outcome='unavailable', error=type(exc).__name__)
            raise LLMUnavailable(str(exc) if isinstance(exc, LLMUnavailable) else type(exc).__name__) from None
        _audit(log_call, **entry, output=redact_text(output, secrets=(key or '',)),
               duration_ms=round((time.monotonic() - started) * 1000),
               evidence_passed=not dropped, evidence_dropped=dropped, outcome='ok')
        return result, dropped
    raise LLMUnavailable('Structured output unavailable')


# ---------------------------------------------------------------------------------------------------------
# Labelling

def _with_list(item: Item) -> str:
    """A line that introduces a list is judged with a preview of the list it introduces."""
    if not item.children:
        return item.text
    preview = '; '.join(c[:80] for c in item.children[:5])
    more = f' (+{len(item.children) - 5} more)' if len(item.children) > 5 else ''
    return f'{item.text} {preview}{more}'


def _rule_label(item: Item) -> dict:
    return {'id': item.id, 'category': item.auto, 'text': '' if item.auto == 'skip' else item.text,
            'severity': 'none', 'notable': False}


async def _label_with(provider: str, items: list[Item], app: AppRecord, release: Release, settings: Settings,
                      gemini_key: str | None, log_call: LogCall) -> tuple[str, dict[int, dict], int]:
    """Labels for every model-labelled item. A batch whose JSON stays invalid leaves its items unlabelled;
    a connection failure raises."""
    model = settings.local_model if provider == 'local' else settings.gemini_model
    name = redact_text((app.upstream_repo or app.name).rsplit('/', 1)[-1], private=True)
    labels: dict[int, dict] = {}
    failed = 0
    groups = batches(model_items(items))
    prompt, schema = (PROMPT_VERSION, LabelBatch) if settings.label_rewrites else (COMPACT_PROMPT_VERSION, CompactBatch)
    for index, group in enumerate(groups):
        # Only public release text, the public app name and version: the same allowlist for both providers.
        payload = {'app': name, 'version': redact_text(release.version, private=True),
                   'items': [{'id': i.id, 'section': redact_text(i.section, private=True),
                              'text': redact_text(_with_list(i), private=True)} for i in group]}
        try:
            part, _ = await _structured(provider, model, prompt, payload, schema, settings, gemini_key,
                                        log_call, release.id, index,
                                        lambda parsed, ids={i.id for i in group}: verify_labels(parsed, ids))
            labels.update(part)
        except InvalidOutput:
            failed += 1
            if failed == len(groups):
                raise
    return model, labels, failed


def _merge_labels(first: dict[int, dict], second: dict[int, dict]) -> tuple[dict[int, dict], bool]:
    """Union of two providers: the riskier category wins per item. Disagreement means they differ on a risk."""
    merged = dict(first)
    disagreement = False
    for item_id, label in second.items():
        mine = merged.get(item_id)
        if mine is None:
            merged[item_id] = label
            continue
        if mine['category'] != label['category'] and (mine['category'] in RISK or label['category'] in RISK):
            disagreement = True
        if PRIORITY[label['category']] > PRIORITY[mine['category']]:
            merged[item_id] = label
    return merged, disagreement


def build_classification(items: list[Item], labels: dict[int, dict]) -> dict:
    """The stored classification: per-item labels plus the lists ripeness, notifications and the UI read."""
    rows = []
    for item in items:
        label = labels.get(item.id) if item.auto is None else _rule_label(item)
        category = (label or {}).get('category')
        if item.advisory:
            # An advisory ID is a security item whatever the model said.
            category = 'security'
        text = ' '.join(str((label or {}).get('text') or '').split())[:200] or item.text
        row = {'id': item.id, 'category': category, 'text': text, 'evidence': item.text, 'section': item.section,
               'severity': (label or {}).get('severity', 'none'), 'notable': bool((label or {}).get('notable')),
               'source': 'rule' if item.auto else 'model', 'risky': item.risky}
        if item.advisory:
            row['advisory'] = item.advisory
        if item.children:
            row['listed'] = len(item.children)
        rows.append(row)
    labelled = [r for r in rows if r['category'] is not None]
    pick = lambda *cats: [r for r in labelled if r['category'] in cats]
    security = [{'description': r['text'], 'severity': r['severity'] if r['severity'] in ('low', 'medium', 'high', 'critical') else None,
                 'requires': '', 'evidence': r['evidence']} for r in pick('security')]
    for item in security:
        if item['severity'] is None:
            item.pop('severity')
    result = {
        'status': 'ok', 'items': rows,
        'security': security,
        'breaking': [{'description': r['text'], 'action_needed': '', 'evidence': r['evidence']} for r in pick('breaking')],
        'migration': [{'description': r['text'], 'steps': [], 'evidence': r['evidence']} for r in pick('migration')],
        'big_features': [{'description': r['text'], 'evidence': r['evidence']} for r in labelled if r['category'] == 'feature' and r['notable']],
        'keyword_hits_addressed': [], 'keyword_warnings': keyword_warnings(rows),
    }
    tags: dict[str, str] = {}
    for row in labelled:
        tag = TAG_FOR.get(row['category']) or ('big_feature' if row['category'] == 'feature' and row['notable'] else None)
        if tag and tag not in tags:
            tags[tag] = row['evidence']
    meaningful = [r for r in labelled if r['category'] != 'skip']
    if meaningful and all(r['category'] == 'docs' for r in meaningful):
        tags['docs_only'] = meaningful[0]['evidence']
    result['tags'], result['tag_evidence'] = list(tags), tags
    order = ('breaking', 'migration', 'security', 'deprecation', 'feature', 'fix', 'performance')
    top = sorted((r for r in labelled if r['category'] in order),
                 key=lambda r: (order.index(r['category']), not r['notable'], r['id']))
    result['summary'] = top[0]['text'] if top else ''
    result['summary_evidence'] = top[0]['evidence'] if top else ''
    unlabelled = len(rows) - len(labelled)
    result['unlabelled'] = unlabelled
    result['confidence'] = 'high' if not unlabelled else ('medium' if unlabelled * 4 < len(rows) else 'low')
    return result


def _unknown(reason: str, items: list[Item] | None = None) -> dict:
    """No model answer. Rule-labelled lines (dependency bumps, advisories) are kept for the rollup."""
    rows = build_classification(items or [], {})['items'] if items else []
    return {'status': 'unknown', 'items': rows, 'summary': '', 'summary_evidence': '', 'tags': [],
            'tag_evidence': {}, 'security': [], 'breaking': [], 'migration': [], 'big_features': [],
            'keyword_hits_addressed': [], 'keyword_warnings': [], 'confidence': 'low', 'error': reason,
            'provenance': []}


async def classify_release(release: Release, app: AppRecord, settings: Settings, *,
                           gemini_key: str | None = None, log_call: LogCall = lambda _: None) -> Release:
    """Label one release. The caller persists the result per key so other apps reuse it."""
    cache_key = classification_key(release, app, settings)
    if (release.classification is not None and release.classification.get('status') == 'ok'
            and release.classification_key == cache_key):
        return release
    if not release.notes.strip() or len(release.notes) > MAX_NOTES:
        reason = 'Release notes unavailable' if not release.notes.strip() else 'Release notes exceed safe processing limit'
        return release.model_copy(update={'classification': _unknown(reason), 'classification_key': cache_key})
    items = segment(release.notes)
    # HA-provided notes can be authored locally. Only records from our public upstream fetchers may reach Gemini.
    public_notes = release.id.startswith(('github:', 'unraid:'))
    primary = settings.classification_provider if public_notes else 'local'
    requested = [primary]
    if settings.second_opinion and public_notes:
        requested.append('gemini' if primary == 'local' else 'local')
    failures: list[str] = []
    if not public_notes and (settings.classification_provider == 'gemini' or settings.second_opinion):
        failures.append('gemini: local-source notes are restricted to the local model')
    if 'gemini' in requested and not gemini_key:
        requested = [p for p in requested if p != 'gemini'] or ['local']
    if not any(i.auto is None for i in items):
        # Nothing needs judgement (empty, all dependency bumps, all CI noise): no model call at all.
        result = build_classification(items, {})
        result.update(provider='rules', model='none', prompt_version=label_prompt(settings), provenance=[], provider_errors=[])
        return release.model_copy(update={'classification': result, 'classification_key': cache_key,
                                          'model_disagreement': False})
    answers: list[tuple[str, str, dict[int, dict], int]] = []
    for provider in requested:
        if any(a[0] == provider for a in answers):
            continue
        try:
            answers.append((provider, *await _label_with(provider, items, app, release, settings, gemini_key, log_call)))
        except LLMUnavailable as exc:
            failures.append(f'{provider}: {redact_text(str(exc), secrets=(gemini_key or "",))}')
            # Gemini errors or rate limits fall back to local, whether or not a second opinion was requested.
            if provider == 'gemini' and not any(a[0] == 'local' for a in answers):
                try:
                    answers.append(('local', *await _label_with('local', items, app, release, settings, None, log_call)))
                except LLMUnavailable as local_exc:
                    failures.append('local: ' + redact_text(str(local_exc)))
    if not answers:
        return release.model_copy(update={'classification': _unknown('; '.join(failures) or 'Model unavailable', items),
                                          'classification_key': cache_key, 'model_disagreement': False})
    labels, disagreement = answers[0][2], False
    for other in answers[1:]:
        labels, differs = _merge_labels(labels, other[2])
        disagreement = disagreement or differs
    result = build_classification(items, labels)
    provenance = [{'provider': p, 'model': m, 'tags': build_classification(items, l)['tags']} for p, m, l, _ in answers]
    failed = sum(a[3] for a in answers)
    if failed:
        failures.append(f'{failed} batch(es) returned invalid output; those lines are unlabelled')
    result.update(provider=answers[0][0], model=answers[0][1], prompt_version=label_prompt(settings),
                  provenance=provenance, provider_errors=failures, item_count=len(items))
    return release.model_copy(update={'classification': result, 'classification_key': cache_key,
                                      'model_disagreement': disagreement})


# ---------------------------------------------------------------------------------------------------------
# Applicability: one local call per app, over every risk item in its pending releases

def applicability_refs(releases: list[Release]) -> list[tuple[str, str, int, dict, str]]:
    refs = []
    for release in releases:
        classification = release.classification or {}
        if classification.get('status') == 'unknown':
            continue
        for kind in RISK:
            for index, item in enumerate(classification.get(kind, [])):
                refs.append((release.id, kind, index, item, release.version))
    return refs


def _line_key(ref: tuple[str, str, int, dict, str]) -> str:
    _, kind, _, item, version = ref
    text = str(item.get('description') or item.get('evidence') or '')
    return hashlib.sha256('\0'.join((kind, version, text)).encode()).hexdigest()


def _settled(answer: dict | None) -> bool:
    return bool(answer) and (bool(answer.get('verified')) or answer.get('tries', 0) >= ANSWER_TRIES)


def open_questions(releases: list[Release], answers: dict[str, dict]) -> list[tuple[str, str, int, dict, str]]:
    """The risk lines that still need the model; everything else reuses its saved answer."""
    return [ref for ref in applicability_refs(releases) if not _settled(answers.get(_line_key(ref)))]


def known_applicability(releases: list[Release], answers: dict[str, dict]) -> dict[str, list[dict]]:
    """release id -> applicability list from saved answers. Lines without a verified answer stay "applies"."""
    output = {r.id: conservative_applicability(r.classification) for r in releases}
    found = {}
    for ref in applicability_refs(releases):
        answer = answers.get(_line_key(ref)) or {}
        if answer.get('verified'):
            found[ref[:3]] = {'kind': ref[1], 'index': ref[2], 'status': answer['status'], 'reason': answer['reason'],
                              'evidence': ref[3].get('evidence', ''), 'profile_evidence': answer['profile_evidence'],
                              'verified': True}
    for release_id, entries in output.items():
        entries[:] = [found.get((release_id, e['kind'], e['index']), e) for e in entries]
    return output


def adopt_answers(releases: list[Release], saved: dict[str, list[dict]]) -> dict[str, dict]:
    """Per-line answers from a saved whole-app result, so an upgrade does not ask everything again."""
    entries = {(rid, e.get('kind'), e.get('index')): e for rid, rows in saved.items() for e in rows if e.get('verified')}
    return {_line_key(ref): _answer(entries[ref[:3]]) for ref in applicability_refs(releases) if ref[:3] in entries}


def keep_current(releases: list[Release], answers: dict[str, dict]) -> dict[str, dict]:
    current = {_line_key(ref) for ref in applicability_refs(releases)}
    return {key: answer for key, answer in answers.items() if key in current}


def _answer(entry: dict) -> dict:
    return {k: entry.get(k, '') for k in ('status', 'reason', 'profile_evidence')} | {'verified': True}


async def analyze_app_applicability(app: AppRecord, releases: list[Release], settings: Settings, *,
                                    log_call: LogCall = lambda _: None,
                                    answers: dict[str, dict] | None = None) -> dict[str, list[dict]]:
    """release id -> applicability list. Anything unanswered or unverifiable stays "applies" (unverified).

    answers holds earlier answers per line for the same profile and model. Only open lines are sent, and it is updated
    in place. A line whose answer cannot be verified is asked ANSWER_TRIES times, then keeps the safe default."""
    answers = {} if answers is None else answers
    refs = open_questions(releases, answers)
    text = profile_text(sanitize_profile(app.profile))
    for start in range(0, len(refs), APPLICABILITY_BATCH):
        group = refs[start:start + APPLICABILITY_BATCH]
        ids = {n: (rid, kind, index, item.get('evidence', '')) for n, (rid, kind, index, item, _) in enumerate(group, start + 1)}
        payload = {'app': redact_text(app.name, private=True), 'profile_json': text,
                   'items': [{'id': n, 'kind': kind, 'version': redact_text(version, private=True),
                              'change': redact_text(str(item.get('description') or item.get('evidence') or ''), private=True)}
                             for n, (_, kind, _, item, version) in enumerate(group, start + 1)]}
        try:
            part, _ = await _structured('local', settings.local_model, APPLICABILITY_PROMPT_VERSION, payload,
                                        AppliesBatch, settings, None, log_call, 'app:' + app.id, start // APPLICABILITY_BATCH,
                                        lambda parsed, refs=ids: verify_applicability(parsed, refs, text))
        except InvalidOutput:
            part = {}
        except LLMUnavailable:
            continue  # no answer at all, so it does not count as a try
        for ref in group:
            line = _line_key(ref)
            found = part.get(ref[:3])
            answers[line] = _answer(found) if found else {'tries': (answers.get(line) or {}).get('tries', 0) + 1}
    return known_applicability(releases, answers)


async def analyze_applicability(release: Release, app: AppRecord, settings: Settings, *,
                                log_call: LogCall = lambda _: None) -> Release:
    """Single-release form of analyze_app_applicability."""
    result = await analyze_app_applicability(app, [release], settings, log_call=log_call)
    return release.model_copy(update={'applicability': result[release.id]})
