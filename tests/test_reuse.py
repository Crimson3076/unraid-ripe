"""A check only asks the model about lines it has not answered for this setup yet."""
import json

import pytest

import ripe.intelligence.service as ai
import ripe.service as service
from ripe.config import Runtime
from ripe.intelligence import classification_key
from ripe.models import AppRecord, Profile, Release
from ripe.service import Coordinator, fingerprint


def app():
    return AppRecord(id='docker:x', source='docker', name='x', installed_version='1.0.0', latest_version='1.2.0',
                     upstream_repo='o/x', profile=Profile(notes='feature_a disabled'))


def release(version, *lines):
    notes = '\n'.join(f'- {line} from the configuration file, which older installations may still set' for line in lines)
    return Release(id=f'o/x:{version}', app_id='docker:x', version=version, notes=notes)


@pytest.fixture
def setup(tmp_path, monkeypatch):
    manager = Coordinator(Runtime(config_dir=tmp_path, disable_scheduler=True, ha_token=None, github_token=None, gemini_key=None))
    state = {'app': app(), 'releases': [release('1.1.0', 'Removed option A', 'Removed option B')], 'asked': [], 'summaries': 0,
             'labelled': 0, 'unproven': 'option B', 'down': False}

    async def collect(*args, **kwargs):
        return [state['app'].model_copy(deep=True)], [r.model_copy(deep=True) for r in state['releases']], []

    async def ready(*args):
        return True

    async def classify(r, current, settings, **kwargs):
        state['labelled'] += 1
        rows = [{'description': line[2:].split(' from the')[0], 'evidence': line[2:].split(' from the')[0]} for line in r.notes.splitlines()]
        items = [{'id': n, 'category': 'breaking', 'text': row['description'], 'evidence': row['evidence']} for n, row in enumerate(rows, 1)]
        return r.model_copy(update={'classification': {'status': 'ok', 'tags': ['breaking'], 'items': items, 'breaking': rows,
                                                       'tag_evidence': {}}, 'classification_key': classification_key(r, current, settings)})

    async def call_model(provider, model, prompt, payload, *args):
        if state['down']:
            raise ai.LLMUnavailable('down')
        state['asked'].append([i['change'] for i in payload['items']])
        return json.dumps({'items': [{'id': i['id'], 'status': 'does_not_apply', 'reason': 'Not used.',
                                      'profile_evidence': 'made up' if state['unproven'] in i['change'] else 'feature_a disabled'}
                                     for i in payload['items']]})

    async def summarise(current, items, settings, latest, **kwargs):
        state['summaries'] += 1
        return {'headline': 'h', 'sections': {}, 'unmentioned': 0, 'model': 'm'}

    monkeypatch.setattr(service, 'collect', collect)
    monkeypatch.setattr(service, 'classify_release', classify)
    monkeypatch.setattr(service, 'summarise', summarise)
    monkeypatch.setattr(ai, '_call_model', call_model)
    monkeypatch.setattr(manager, 'local_ready', ready)
    yield manager, state
    manager.close()


def verdicts(manager):
    return {r.version: [(a['status'], a['verified']) for a in r.applicability] for r in manager.store.releases('docker:x')}


@pytest.mark.asyncio
async def test_unchanged_app_stops_using_the_model(setup):
    manager, state = setup
    for _ in range(5):
        await manager.poll()
    # The provable line is asked once, the other one three times, and then it keeps the safe default.
    assert state['asked'] == [['Removed option A', 'Removed option B'], ['Removed option B'], ['Removed option B']]
    assert verdicts(manager) == {'1.1.0': [('does_not_apply', True), ('applies', False)]}
    assert state['labelled'] == 1 and state['summaries'] == 1
    progress = manager.progress.snapshot()
    assert progress['releases']['total'] == 0 and progress['unchanged'] == 1 and progress['summaries'] == 0


@pytest.mark.asyncio
async def test_new_release_only_asks_about_its_own_lines(setup):
    manager, state = setup
    state['unproven'] = 'nothing'
    await manager.poll()
    state['releases'].append(release('1.2.0', 'Removed option C'))
    await manager.poll()
    assert state['asked'] == [['Removed option A', 'Removed option B'], ['Removed option C']]
    progress = manager.progress.snapshot()
    assert progress['releases'] == {'done': 1, 'total': 1, 'skipped': 0} and progress['unchanged'] == 1


@pytest.mark.asyncio
async def test_changed_setup_asks_again(setup):
    manager, state = setup
    state['unproven'] = 'nothing'
    await manager.poll()
    state['app'].profile = Profile(notes='feature_a disabled, and now on the internet')
    await manager.poll()
    assert len(state['asked']) == 2 and state['asked'][0] == state['asked'][1]


@pytest.mark.asyncio
async def test_connection_failures_keep_saved_answers_and_do_not_use_up_tries(setup):
    manager, state = setup
    await manager.poll()
    state['down'] = True
    for _ in range(5):
        await manager.poll()
    assert verdicts(manager)['1.1.0'][0] == ('does_not_apply', True)
    state.update(down=False, unproven='nothing')
    await manager.poll()
    assert state['asked'][-1] == ['Removed option B']
    assert verdicts(manager)['1.1.0'] == [('does_not_apply', True)] * 2


@pytest.mark.asyncio
async def test_results_saved_by_the_previous_version_are_taken_over(setup):
    manager, state = setup
    state['unproven'] = 'nothing'
    await manager.poll()
    current = manager.store.releases('docker:x')
    settings, stored = manager.settings(), manager.store.app('docker:x')
    old = 'applicability:' + fingerprint([stored.profile.model_dump(exclude={'origin'}),
                                          sorted((r.id, r.classification_key or '') for r in current),
                                          settings.local_model, settings.ollama_url, ai.prompt_digest()])
    manager.store.set(old, {r.id: r.applicability for r in current})
    manager.store.set('applies:docker:x', None)
    await manager.poll()
    assert len(state['asked']) == 1 and verdicts(manager)['1.1.0'] == [('does_not_apply', True)] * 2
