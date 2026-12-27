"""The plain-English summary: what the model may say, and when it is shown."""
import json
import time
from datetime import timedelta

import pytest

import ripe.service as service
from ripe.config import Runtime
from ripe.intelligence import LLMUnavailable, build_rollup, classification_key, summary_items, summary_key
from ripe.intelligence.service import build_classification
from ripe.intelligence.notes import segment
from ripe.intelligence.summary import SummaryAnswer, clean_line, verify_summary
from ripe.models import AppRecord, Release, Settings, utcnow
from ripe.service import Coordinator

NOTES = "- feat: add dark mode by @dev in https://github.com/a/b/pull/12\n- fix(ui): crash on empty list (#34)\n- Set NEW_KEY to true before upgrading\n"
EMPTY = {'headline': '', 'todo': [], 'security': [], 'added': [], 'fixed': [], 'changed': []}


def app():
    return AppRecord(id='docker:x', name='x', source='docker', installed_version='1.0.0', latest_version='1.1.0', upstream_repo='a/b')


def release(categories=('feature', 'fix', 'migration')):
    r = Release(id='github:a/b:1', app_id='docker:x', version='1.1.0', published_at=utcnow() - timedelta(days=30), notes=NOTES)
    items = segment(NOTES)
    labels = {i.id: {'category': c, 'text': '', 'severity': 'none', 'notable': False} for i, c in zip(items, categories)}
    r.classification = {**build_classification(items, labels), 'model': 'm', 'provider': 'local'}
    return r


def items_for(r):
    return summary_items(build_rollup(app(), '1.0.0', '1.1.0', [r]), [r])


def answer(**sections):
    return SummaryAnswer.model_validate({**EMPTY, **sections})


@pytest.mark.parametrize('raw, clean', [
    ('6c8f16ed150f5bb6d480fba52c8db5344a036546 New: Dark mode', 'New: Dark mode'),
    ('fix: crash by @a-b in https://github.com/a/b/pull/1', 'fix: crash'),
    ('Fix crash ([#48](https://x.test/48)) ([d93aecb](https://x.test/c))', 'Fix crash'),
    ('**core:** See [the guide](https://x.test/g) (optional)', 'core: See the guide (optional)'),
])
def test_clean_line_drops_only_github_noise(raw, clean):
    assert clean_line(raw) == clean


def test_items_put_actions_first_and_leave_out_risks_that_do_not_apply():
    r = release()
    items = items_for(r)
    assert [i['kind'] for i in items] == ['action', 'feature', 'fix'] and [i['id'] for i in items] == [1, 2, 3]
    r.applicability = [{'kind': 'migration', 'index': 0, 'status': 'does_not_apply', 'verified': True}]
    assert [i['kind'] for i in items_for(r)] == ['feature', 'fix']
    r.applicability[0]['verified'] = False
    assert len(items_for(r)) == 3


def test_every_sentence_needs_a_matching_source_and_no_invented_details():
    items = items_for(release())
    result, dropped = verify_summary(answer(
        headline='Adds a dark mode.',
        todo=[{'text': 'Set `NEW_KEY` before updating.', 'ids': [1]}, {'text': 'Set OTHER_KEY first.', 'ids': [1]}],
        added=[{'text': 'There is a dark mode.', 'ids': [2]}, {'text': 'Unsourced.', 'ids': [99]}, {'text': 'Wrong kind.', 'ids': [3]}],
        fixed=[{'text': 'Loads 50 times faster.', 'ids': [3]}]), items)
    assert {k: [s['text'] for s in v] for k, v in result['sections'].items()} == {
        'todo': ['Set `NEW_KEY` before updating.'], 'added': ['There is a dark mode.']}
    assert result['sections']['added'][0]['sources'][0]['release'] == '1.1.0'
    assert sorted(dropped) == ['added:no_source', 'added:no_source', 'fixed:unsupported_detail', 'todo:unsupported_detail']


def test_possible_steps_the_summary_skips_are_counted():
    result, _ = verify_summary(answer(added=[{'text': 'Dark mode.', 'ids': [2]}]), items_for(release()))
    assert result['unmentioned'] == 1


def make(tmp_path, monkeypatch, reply):
    manager = Coordinator(Runtime(config_dir=tmp_path, disable_scheduler=True, ha_token=None, github_token=None, gemini_key=None))
    r = release()
    r.classification_key = classification_key(r, app(), manager.settings())
    manager.store.save_app(app())
    manager.store.save_release(r)
    calls = []

    async def collect(*args, **kwargs):
        return [app()], [r.model_copy(update={'classification': None, 'classification_key': None})], []

    async def ready(*args):
        return True

    async def applies(current, releases, settings, **kwargs):
        return {x.id: [] for x in releases}

    async def summarise(current, items, settings, latest, **kwargs):
        calls.append(items)
        if isinstance(reply, Exception):
            raise reply
        return reply

    monkeypatch.setattr(service, 'collect', collect)
    monkeypatch.setattr(service, 'analyze_app_applicability', applies)
    monkeypatch.setattr(service, 'summarise', summarise)
    monkeypatch.setattr(manager, 'local_ready', ready)
    return manager, calls


@pytest.mark.asyncio
async def test_check_writes_one_summary_and_shows_it_until_the_changes_differ(tmp_path, monkeypatch):
    source = {'release': '1.1.0', 'evidence': 'Set NEW_KEY to true before upgrading'}
    summary = {'headline': 'Adds a dark mode.', 'sections': {'todo': [{'text': 'Set NEW_KEY.', 'sources': [source]}]}, 'unmentioned': 0, 'model': 'm'}
    manager, calls = make(tmp_path, monkeypatch, summary)
    try:
        await manager.poll()
        await manager.poll()
        assert len(calls) == 1
        card = manager.dashboard()['apps'][0]
        assert card['rollup'] == {'headline': 'Adds a dark mode.', 'steps': 1}
        assert manager.view('docker:x').rollup['plain'] == summary
        changed = manager.store.releases('docker:x')[0]
        changed.classification = release(('fix', 'fix', 'fix')).classification
        manager.store.save_release(changed)
        view = manager.view('docker:x')
        assert 'plain' not in view.rollup and view.rollup['headline'].startswith('Fixes:')
    finally:
        manager.close()


@pytest.mark.asyncio
async def test_unavailable_model_is_retried_a_few_times_and_the_labelled_list_stays(tmp_path, monkeypatch):
    manager, calls = make(tmp_path, monkeypatch, LLMUnavailable('down'))
    try:
        for expected in (1, 1, 1, 0):
            await manager.poll()
            assert manager.store.get('analysis_backlog') == expected
        assert len(calls) == 4 and manager.view('docker:x').rollup['groups']['action']
    finally:
        manager.close()


@pytest.mark.asyncio
async def test_an_answer_with_nothing_verifiable_is_not_asked_again(tmp_path, monkeypatch):
    manager, calls = make(tmp_path, monkeypatch, None)
    try:
        await manager.poll()
        await manager.poll()
        assert len(calls) == 1 and 'plain' not in manager.view('docker:x').rollup
    finally:
        manager.close()


def test_key_follows_model_and_content():
    items = items_for(release())
    base = summary_key(app(), items, Settings(local_model='a'))
    assert base == summary_key(app(), items, Settings(local_model='a'))
    assert base != summary_key(app(), items, Settings(local_model='b')) and base != summary_key(app(), items[:1], Settings(local_model='a'))
    assert json.dumps(items)


@pytest.mark.parametrize('text', ['(' + ' ' * 50_000 + 'x', '(' * 50_000, '(#1,' * 12_000 + 'x', ' ' * 50_000 + 'x', 'by @' * 12_000])
def test_clean_line_stays_fast_on_hostile_release_notes(text):
    started = time.perf_counter()
    clean_line(text)
    assert time.perf_counter() - started < 2
