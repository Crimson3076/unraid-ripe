""""Since your version" and "If you need to roll back", assembled from per-release labels with no model call.

Each bullet cites the release line it came from (or a registry/manifest fact), so the view is exactly as
trustworthy as the labels, and it is always current: it is rebuilt from stored releases on every request.
"""
from __future__ import annotations
import re
from typing import Any

from ripe.models import AppRecord, Release
from .evidence import normalise

GROUPS = ('action', 'security', 'features', 'fixes', 'under_the_hood')
LABELS = {'action': 'What you need to do', 'security': 'Security', 'features': 'New features',
          'fixes': 'Fixes', 'under_the_hood': 'Under the hood'}
GROUP_OF = {'breaking': 'action', 'migration': 'action', 'deprecation': 'action', 'security': 'security',
            'feature': 'features', 'fix': 'fixes', 'performance': 'fixes', 'under_the_hood': 'under_the_hood'}
LIMITS = {'fixes': 40, 'under_the_hood': 15}
MANIFEST_SHOWN = 5
SOURCE = 'labels-v1'
Groups = dict[str, list[dict]]
_COMMIT = re.compile(r'[0-9a-f]{40}|[0-9a-f]{64}')
# The version must start with a digit: "type": "module" and "test": "jest" are not dependencies.
_PIN = re.compile(r'^\s*"?(@?[\w.\-/]+)"?\s*(?:[:=]=?|[<>~^!]=?|@)\s*"?[\^~>=<v]*(\d[\w.\-+]*)"?,?\s*$')
_GO_PIN = re.compile(r'^\s*([\w.\-]+\.[\w.\-/]+)\s+(v\d[\w.\-+]*)(?:\s*//.*)?$')


def _pin(line: str):
    return _PIN.match(line) or _GO_PIN.match(line)


def image_items(diff: list[dict] | None) -> list[dict]:
    """Deterministic facts: the registry-reported image config differences."""
    items = []
    for change in diff or []:
        before, after = change.get('installed'), change.get('latest')
        if before and after:
            if _COMMIT.fullmatch(str(before)) and _COMMIT.fullmatch(str(after)):
                continue  # two build ids say nothing to a reader
            text = f"{change['name']} changes from {before} to {after} in the container image."
        elif after:
            text = f"{change['name']} {after} is newly set in the container image."
        else:
            text = f"{change['name']} (was {before}) is no longer set in the container image."
        items.append({'text': text, 'source': 'image', 'release': '',
                      'evidence': f"{change['key']}: {before or '(unset)'} → {after or '(unset)'}"})
    return items


def manifest_items(diff: list[dict] | None) -> list[dict]:
    """Dependency pins that changed between the installed and latest tag, paired by package name."""
    items = []
    for change in diff or []:
        removed = {m.group(1): (m.group(2), line) for line in change.get('removed', []) if (m := _pin(line))}
        added = {m.group(1): (m.group(2), line) for line in change.get('added', []) if (m := _pin(line))}
        before = len(items)
        for name, (version, line) in added.items():
            if name in removed and removed[name][0] != version:
                text = f'{name} {removed[name][0]} → {version}'
            elif name not in removed:
                text = f'{name} {version} added'
            else:
                continue
            items.append({'text': text, 'source': 'manifest', 'release': '', 'evidence': f"{change['file']}: added {line}"})
        for name, (version, line) in removed.items():
            if name not in added:
                items.append({'text': f'{name} {version} removed', 'source': 'manifest', 'release': '',
                              'evidence': f"{change['file']}: removed {line}"})
        lines = [('added', l) for l in change.get('added', [])] + [('removed', l) for l in change.get('removed', [])]
        if len(items) == before and lines:
            # Nothing parsed as a version pin: still say the file changed, citing its first changed line.
            items.append({'text': f"{change['file']}: {len(lines)} dependency line{'s' if len(lines) != 1 else ''} changed",
                          'source': 'manifest', 'release': '', 'evidence': f"{change['file']}: {lines[0][0]} {lines[0][1]}"})
    return items


def release_items(release: Release) -> list[dict]:
    """Labelled lines of one release. Older stored classifications (and demo fixtures) only have the lists."""
    c = release.classification or {}
    if 'items' in c:
        return [r for r in c['items'] if r.get('category') in GROUP_OF]
    rows = []
    for kind, category in (('security', 'security'), ('breaking', 'breaking'), ('migration', 'migration'),
                           ('big_features', 'feature')):
        rows += [{'category': category, 'text': i.get('description') or i.get('evidence', ''), 'evidence': i.get('evidence', '')}
                 for i in c.get(kind, []) if i.get('evidence')]
    for tag, category in (('bugfix', 'fix'), ('performance', 'performance')):
        if quote := (c.get('tag_evidence') or {}).get(tag):
            rows.append({'category': category, 'text': quote, 'evidence': quote})
    return rows


def _labelled(release: Release) -> bool:
    c = release.classification or {}
    return c.get('status') == 'ok' or bool(c.get('items'))


def collect_groups(releases: list[Release]) -> tuple[Groups, dict[str, int]]:
    """Oldest first, so a change repeated in later notes cites the release that introduced it."""
    groups: Groups = {g: [] for g in GROUPS}
    seen: dict[str, set[str]] = {g: set() for g in GROUPS}
    more = {g: 0 for g in GROUPS}
    for release in releases:
        for row in release_items(release):
            group = GROUP_OF[row['category']]
            key = normalise(row['text'])
            if not key or key in seen[group]:
                continue
            seen[group].add(key)
            if len(groups[group]) >= LIMITS.get(group, 10_000):
                more[group] += 1
                continue
            item = {'text': row['text'], 'source': 'release', 'release': release.version, 'evidence': row['evidence']}
            if row.get('listed'):
                item['listed'] = row['listed']
            if row['category'] in ('deprecation', 'migration', 'breaking'):
                item['kind'] = row['category']
            groups[group].append(item)
    return groups, more


def headline(groups: Groups, installed: str | None, missing: int) -> str:
    """One line: the first thing to do (with how many more), else the most important group's first item."""
    for group in GROUPS:
        items = groups.get(group) or []
        if items and group == 'under_the_hood':
            return 'Behind-the-scenes updates only. Nothing you should notice.'
        if items:
            extra = f' (+{len(items) - 1} more)' if len(items) > 1 else ''
            return f"{LABELS[group]}: {items[0]['text']}{extra}"
    if missing:
        return f"Nothing notable found since {installed}; {missing} {'release has' if missing == 1 else 'releases have'} no notes."
    return f'Nothing notable found since {installed}.'


def _provenance(releases: list[Release]) -> dict[str, Any]:
    for release in releases:
        c = release.classification or {}
        if c.get('status') == 'ok' and c.get('model') not in (None, 'none'):
            return {'provider': c.get('provider'), 'model': c.get('model'), 'prompt_version': c.get('prompt_version')}
    return {'prompt_version': SOURCE}


def build_rollup(app: AppRecord, installed: str | None, latest: str | None, pending: list[Release], *,
                 image_diff: list[dict] | None = None, manifest_diff: list[dict] | None = None,
                 total: int | None = None) -> dict | None:
    """The "Since your version" card. pending is oldest first; total is the span size before the analysis cap."""
    if not installed or not (pending or image_diff):
        return None
    with_notes = [r for r in pending if r.notes.strip()]
    if app.section == 'firmware' and not with_notes:
        return None
    no_notes = [r.version for r in pending if not r.notes.strip()]
    groups, more = collect_groups(pending)
    manifest = manifest_items(manifest_diff)
    facts = image_items(image_diff) + manifest[:MANIFEST_SHOWN]
    groups['under_the_hood'] = facts + groups['under_the_hood']
    if len(manifest) > MANIFEST_SHOWN:
        more['under_the_hood'] = more.get('under_the_hood', 0) + len(manifest) - MANIFEST_SHOWN
    labelled = [r for r in with_notes if _labelled(r)]
    unlabelled = [r for r in with_notes if not _labelled(r)]
    result: dict[str, Any] = {'installed': installed, 'latest': latest, 'releases': [r.version for r in pending],
                              'no_notes': no_notes, **_provenance(labelled)}
    shown = {g: items for g, items in groups.items() if items}
    if with_notes and not labelled:
        errors = [(r.classification or {}).get('error') for r in unlabelled]
        result.update(status='unavailable', error=next((e for e in errors if e), 'not analysed yet'),
                      groups=shown, headline=headline(shown, installed, len(no_notes)) if shown else '')
        return result
    result.update(status='ok', groups=shown, headline=headline(shown, installed, len(no_notes)),
                  more={g: n for g, n in more.items() if n})
    notes = []
    if total and total > len(pending):
        notes.append(f'Covers the newest {len(pending)} of {total} releases; {total - len(pending)} older not analysed.')
    if unlabelled:
        notes.append(f"{len(unlabelled)} {'release is' if len(unlabelled) == 1 else 'releases are'} not analysed yet "
                     f"({', '.join(r.version for r in unlabelled[:5])}{'…' if len(unlabelled) > 5 else ''}).")
    if notes:
        result['span_note'] = ' '.join(notes)
    return result


def build_rollback(installed: str | None, window: list[Release]) -> dict | None:
    """What going back below the installed version would lose, from the newest few releases at or below it."""
    labelled = [r for r in window if _labelled(r)]
    if not installed or not labelled:
        return None
    groups, more = collect_groups(labelled)
    shown = {g: items for g, items in groups.items() if items}
    if not shown:
        return None
    return {'status': 'ok', 'installed': installed, 'latest': installed, 'releases': [r.version for r in window],
            'groups': shown, 'more': {g: n for g, n in more.items() if n}, **_provenance(labelled)}
