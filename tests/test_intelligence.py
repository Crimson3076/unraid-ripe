import json
from unittest.mock import AsyncMock
import pytest
from ripe.models import AppRecord, Profile, Release, Settings
from ripe.intelligence import (classify_release, analyze_applicability, analyze_app_applicability, sanitize_profile,
                               public_payload, local_model_url)
from ripe.intelligence.evidence import AppliesBatch, LabelBatch, verify_applicability, verify_labels
from ripe.intelligence.notes import segment
from ripe.intelligence.evidence import has_evidence
from ripe.intelligence.service import LLMUnavailable, build_classification

NOTES = ('Removed filesystem.roms_folder. RomM refuses to start if this key is set.\n'
         'CORS now defaults to same-origin; configure allowed origins for browser clients on other origins.\n'
         'This is not a breaking change for other users; no migration is needed.\n'
         'Fixed a search bug.')
DEFAULT = {1: 'breaking', 2: 'breaking', 3: 'skip', 4: 'fix'}


def labels(categories=None, **overrides):
    """A valid label-v1 answer for NOTES (ids 1-4)."""
    categories = categories or DEFAULT
    texts = {1: 'Removed roms_folder can stop startup.', 2: 'Cross-origin browser clients need allowed origins.',
             3: '', 4: 'Search bug fixed.'}
    items = [{'id': i, 'category': c, 'text': texts.get(i, 'x'), 'severity': 'none', 'notable': False}
             for i, c in categories.items()]
    for item in items:
        item.update(overrides.get(item['id'], {}))
    return json.dumps({'items': items})


# Kept for other test modules that import it.
def classification(**_):
    return json.loads(labels())


def app(profile=None):
    return AppRecord(id='romm', name='RomM', source='docker', installed_version='5.2.0',
                     profile=profile or Profile(config={'filesystem': {'roms_folder': 'roms'}},
                         notes='No browser clients on other origins'))


def release(notes=NOTES):
    return Release(id='github:rommapp/romm:5.3.0', app_id='romm', version='5.3.0', notes=notes)


# --- preprocessing --------------------------------------------------------------------------------

def test_segment_keeps_exact_substrings_and_drops_noise():
    notes = ("## What's Changed\n### Breaking Changes\n"
             "* Removed `roms_folder`; RomM refuses to start if set by @dev in https://github.com/a/b/pull/12\n"
             "### Features\n* **Scanner**: multi-disc support (#1220)\n"
             "* chore(deps): bump vite from 5.1.0 to 5.1.4 by @dependabot[bot] in https://github.com/a/b/pull/1\n"
             "* ci: fix workflow\n* Fixes CVE-2025-12345 in uploads\n"
             "## New Contributors\n* @x made their first contribution in https://github.com/a/b/pull/3\n"
             "**Full Changelog**: https://github.com/a/b/compare/v1...v2\n```\nfoo: bar baz qux\n```\n")
    items = segment(notes)
    assert [i.text for i in items] == ['Removed `roms_folder`; RomM refuses to start if set',
                                       '**Scanner**: multi-disc support',
                                       'chore(deps): bump vite from 5.1.0 to 5.1.4', 'ci: fix workflow',
                                       'Fixes CVE-2025-12345 in uploads']
    assert all(i.text in notes for i in items)
    assert [i.auto for i in items] == [None, None, 'under_the_hood', 'skip', 'security']
    assert items[0].risky and not items[1].risky
    assert items[4].advisory == ['CVE-2025-12345']


def test_real_changelog_shapes_from_the_live_log_are_handled_without_a_model():
    # ha-mcp: bold scopes and PR links wrapped onto the next line; Unraid OS: "pkg: version x" lines.
    notes = ("- **deps-dev**: Bump fast-uri from 3.1.7 to 3.1.9 in /site\n  ([#2817](https://github.com/a/b/pull/2817))\n"
             "- **deps**: Update uv\n  ([#2885](https://github.com/a/b/pull/2885))\n"
             "- **deps**: Update dependency fastmcp-slim to v4.1.2 [security]\n  ([#2818](https://github.com/a/b/pull/2818))\n"
             "- **tools**: Add merge support for nested keys\n  ([#2801](https://github.com/a/b/pull/2801))\n"
             "- openssh: version 10.2p1 (CVE-2026-1111)\n- libffi: version 3.5.2\n"
             "- Upgrade guide below must be followed carefully before you start\n")
    items = segment(notes)
    assert [(i.auto, i.text) for i in items] == [
        ('under_the_hood', '**deps-dev**: Bump fast-uri from 3.1.7 to 3.1.9 in /site'),
        ('under_the_hood', '**deps**: Update uv'),
        ('security', '**deps**: Update dependency fastmcp-slim to v4.1.2 [security]'),
        (None, '**tools**: Add merge support for nested keys'),
        ('security', 'openssh: version 10.2p1 (CVE-2026-1111)'),
        ('under_the_hood', 'libffi: version 3.5.2'),
        (None, 'Upgrade guide below must be followed carefully before you start')]
    assert all(has_evidence(i.text, notes) for i in items)  # no wrapped link became its own line


def test_unraid_package_lines_from_the_live_spot_check():
    notes = ('## Updated packages (59)\n'
             '- libarchive: version 3.8.10 -> 3.8.11 (security fix noted; no CVE IDs listed)\n'
             '- [dynamix.unraid.net](<http://dynamix.unraid.net>): version 4.37.11-2 -> 4.37.12\n'
             '- lz4: version 1.10.0-3 -> 1.11.1\n'
             '<span hidden data-unraid-release-notes="5fc91b7c" data-x="1"></span>\n')
    assert [(i.auto, i.text.split(':')[0]) for i in segment(notes)] == [
        ('security', 'libarchive'), ('under_the_hood', '[dynamix.unraid.net](<http'), ('under_the_hood', 'lz4')]


def test_negated_breaking_wording_is_not_risky():
    items = segment('This is not a breaking change.\nThis is a breaking change for plugins.\nfeat!: drop Python 3.9 support')
    assert [i.risky for i in items] == [False, True, True]


# --- labelling ------------------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_labels_become_evidence_backed_classification(monkeypatch):
    from ripe.intelligence import service
    call = AsyncMock(return_value=labels())
    monkeypatch.setattr(service, '_call_model', call)
    logs = []
    result = (await classify_release(release(), app(), Settings(label_rewrites=True), log_call=logs.append)).classification
    assert result['status'] == 'ok' and result['tags'] == ['breaking', 'bugfix']
    assert [b['evidence'] for b in result['breaking']] == NOTES.split('\n')[:2]
    assert result['summary'] == 'Removed roms_folder can stop startup.'
    assert result['summary_evidence'] in NOTES
    assert result['keyword_warnings'] == []  # "not a breaking change" is negated, "must"/"required" never warn
    assert logs[0]['prompt_version'] == 'label-v1' and logs[0]['evidence_passed']
    # A JSON schema constrains local decoding.
    assert call.call_args.args[6]['properties']['items']['type'] == 'array'


@pytest.mark.asyncio
async def test_model_never_sees_rule_labelled_lines_and_all_rule_notes_skip_the_model(monkeypatch):
    from ripe.intelligence import service
    call = AsyncMock(return_value=json.dumps({'items': []}))
    monkeypatch.setattr(service, '_call_model', call)
    notes = '* Bump axios from 1.6.0 to 1.7.2\n* ci: run tests on arm64\n* Fixes CVE-2026-1111 in the login form'
    result = (await classify_release(release(notes), app(), Settings(label_rewrites=True))).classification
    assert call.await_count == 0
    assert result['tags'] == ['security'] and result['security'][0]['evidence'] == 'Fixes CVE-2026-1111 in the login form'
    assert result['provider'] == 'rules'


def test_advisory_wins_over_model_and_unknown_or_repeated_ids_are_dropped():
    items = segment('Fixed CVE-2026-1234 in parser\nTweaked a label colour')
    batch = LabelBatch.model_validate({'items': [
        {'id': 1, 'category': 'fix', 'text': 'Parser fix', 'severity': 'none', 'notable': False},
        {'id': 2, 'category': 'fix', 'text': 'Label tweak', 'severity': 'none', 'notable': False},
        {'id': 2, 'category': 'security', 'text': 'x', 'severity': 'high', 'notable': False},
        {'id': 9, 'category': 'security', 'text': 'invented', 'severity': 'critical', 'notable': False}]})
    found, dropped = verify_labels(batch, {1, 2})
    assert dropped == ['duplicate_id:2', 'unknown_id:9']
    result = build_classification(items, found)
    assert [s['evidence'] for s in result['security']] == ['Fixed CVE-2026-1234 in parser']
    assert result['tags'] == ['security', 'bugfix']


def test_breaking_line_labelled_harmless_warns_but_must_and_required_do_not():
    items = segment('### Breaking changes\n* The API path moved to /v2\n### Fixes\n* You must restart after login fixes; required for SSO')
    result = build_classification(items, {1: {'category': 'fix', 'text': 'API moved', 'severity': 'none', 'notable': False},
                                          2: {'category': 'fix', 'text': 'Login fix', 'severity': 'none', 'notable': False}})
    assert [w['quote'] for w in result['keyword_warnings']] == ['The API path moved to /v2']


@pytest.mark.asyncio
async def test_invalid_json_retries_once_then_unknown_and_logs(monkeypatch):
    from ripe.intelligence import service
    call = AsyncMock(return_value='not JSON')
    monkeypatch.setattr(service, '_call_model', call)
    logs = []
    result = await classify_release(release(), app(), Settings(label_rewrites=True), log_call=logs.append)
    assert call.await_count == 2
    assert result.classification['status'] == 'unknown'
    assert [x['retry'] for x in logs] == [0, 1]
    assert all(x['outcome'] == 'invalid_json' for x in logs)


@pytest.mark.asyncio
async def test_one_bad_batch_leaves_only_its_lines_unlabelled(monkeypatch):
    from ripe.intelligence import service, notes as notes_mod
    monkeypatch.setattr(service, 'batches', lambda items: [[i] for i in items if i.auto is None])
    call = AsyncMock(side_effect=['bad', 'bad', json.dumps({'items': [{'id': 2, 'category': 'fix', 'text': 'Search fixed', 'severity': 'none', 'notable': False}]})])
    monkeypatch.setattr(service, '_call_model', call)
    result = (await classify_release(release('Removed the legacy importer entirely\nFixed a search bug here'), app(), Settings(label_rewrites=True))).classification
    assert result['status'] == 'ok' and result['unlabelled'] == 1 and result['confidence'] == 'low'
    assert 'unlabelled' in result['provider_errors'][-1]


@pytest.mark.asyncio
async def test_gemini_rate_limit_falls_back_local_and_sends_only_public_items(monkeypatch):
    from ripe.intelligence import service
    payloads = []
    async def fake(provider, model, prompt, payload, settings, key, schema=None):
        payloads.append((provider, payload))
        if provider == 'gemini':
            raise LLMUnavailable('Gemini HTTP 429')
        return labels()
    monkeypatch.setattr(service, '_call_model', fake)
    result = await classify_release(release(), app(), Settings(label_rewrites=True, classification_provider='gemini'), gemini_key='x' * 20)
    assert result.classification['provider'] == 'local'
    assert result.classification['provider_errors'] == ['gemini: Gemini HTTP 429']
    assert [x[0] for x in payloads] == ['gemini', 'local']
    assert all(set(x[1]) == {'app', 'version', 'items'} for x in payloads)
    assert all('roms_folder": "roms' not in json.dumps(x[1]) and 'No browser clients' not in json.dumps(x[1]) for x in payloads)


@pytest.mark.asyncio
async def test_cached_release_makes_no_new_model_call(monkeypatch):
    from ripe.intelligence import service
    call = AsyncMock(return_value=labels())
    monkeypatch.setattr(service, '_call_model', call)
    first = await classify_release(release(), app(), Settings(label_rewrites=True))
    second = await classify_release(first, app(), Settings(label_rewrites=True))
    assert second is first and call.await_count == 1


@pytest.mark.asyncio
async def test_second_opinion_disagreement_keeps_the_riskier_label(monkeypatch):
    from ripe.intelligence import service
    calm = labels({1: 'fix', 2: 'fix', 3: 'skip', 4: 'fix'})
    monkeypatch.setattr(service, '_call_model', AsyncMock(side_effect=[calm, labels()]))
    result = await classify_release(release(), app(), Settings(label_rewrites=True, second_opinion=True), gemini_key='secret-key')
    assert result.model_disagreement
    assert len(result.classification['breaking']) == 2
    assert len(result.classification['provenance']) == 2


@pytest.mark.asyncio
async def test_home_assistant_notes_never_go_to_gemini_even_with_public_looking_url(monkeypatch):
    from ripe.intelligence import service
    call = AsyncMock(return_value=labels())
    monkeypatch.setattr(service, '_call_model', call)
    r = release().model_copy(update={'id': 'ha:update.private_app:5.3.0', 'source_url': 'https://github.com/public/repo'})
    result = await classify_release(r, app(), Settings(label_rewrites=True, classification_provider='gemini', second_opinion=True), gemini_key='not-used')
    assert call.await_count == 1 and call.call_args.args[0] == 'local'
    assert result.classification['provider'] == 'local'
    assert 'local-source' in result.classification['provider_errors'][0]


@pytest.mark.asyncio
async def test_unknown_classification_can_retry_after_endpoint_recovers(monkeypatch):
    from ripe.intelligence import service
    call = AsyncMock(side_effect=[LLMUnavailable('Local model HTTP 503'), labels()])
    monkeypatch.setattr(service, '_call_model', call)
    first = await classify_release(release(), app(), Settings(label_rewrites=True))
    assert first.classification['status'] == 'unknown'
    second = await classify_release(first, app(), Settings(label_rewrites=True))
    assert second.classification['status'] == 'ok' and call.await_count == 2


@pytest.mark.asyncio
async def test_unconfigured_gemini_is_skipped_without_call_records(monkeypatch):
    from ripe.intelligence import service
    providers = []
    async def fake(provider, model, prompt, payload, settings, key, schema=None):
        providers.append(provider)
        return labels()
    monkeypatch.setattr(service, '_call_model', fake)
    for settings in (Settings(label_rewrites=True, second_opinion=True), Settings(label_rewrites=True, classification_provider='gemini')):
        providers.clear()
        logs = []
        result = await classify_release(release(), app(), settings, log_call=logs.append)
        assert providers == ['local'] and {x['provider'] for x in logs} == {'local'}
        assert result.classification['status'] == 'ok' and not result.model_disagreement
        assert len(result.classification['provenance']) == 1


@pytest.mark.asyncio
async def test_local_call_uses_small_context_keep_alive_and_schema(monkeypatch):
    from ripe.intelligence import service
    sent = {}
    class Response:
        status_code = 200
        def json(self):
            return {'message': {'content': labels()}}
    class Client:
        def __init__(self, **kwargs): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *args): return False
        async def post(self, url, json):
            sent.update(json)
            return Response()
    monkeypatch.setattr(service.httpx, 'AsyncClient', Client)
    settings = Settings(label_rewrites=True, ollama_url='http://10.0.0.5:11434', local_context=16384, local_keep_alive='0')
    await classify_release(release(), app(), settings)
    assert sent['options']['num_ctx'] == 16384 and sent['keep_alive'] == '0'
    assert isinstance(sent['format'], dict) and sent['format']['additionalProperties'] is False


def test_num_ctx_stays_at_the_setting_and_doubles_only_when_needed():
    from ripe.intelligence.service import local_num_ctx
    settings = Settings(label_rewrites=True, local_context=8192, local_max_output=4096)
    assert local_num_ctx('p' * 900, 'x' * 6000, settings) == 8192
    assert local_num_ctx('p' * 900, 'é' * 6000, settings) == 16384   # dense non-Latin text
    assert local_num_ctx('p', 'x' * 400_000, settings) == 32768        # capped
    assert local_num_ctx('p', 'x', Settings(label_rewrites=True, local_context=65536)) == 65536


@pytest.mark.asyncio
async def test_compact_labels_are_the_default_and_show_the_original_line(monkeypatch):
    from ripe.intelligence import service
    answer = json.dumps({'items': [{'id': 1, 'category': 'breaking'}, {'id': 2, 'category': 'breaking'},
                                   {'id': 3, 'category': 'skip'}, {'id': 4, 'category': 'fix'}]})
    call = AsyncMock(return_value=answer)
    monkeypatch.setattr(service, '_call_model', call)
    logs = []
    result = (await classify_release(release(), app(), Settings(), log_call=logs.append)).classification
    assert logs[0]['prompt_version'] == 'label-compact-v1'
    assert call.call_args.args[6]['$defs']['CompactLabel']['required'] == ['id', 'category']
    assert [b['description'] for b in result['breaking']] == NOTES.split('\n')[:2]  # the line itself, no rewrite
    assert result['tags'] == ['breaking', 'bugfix']


def test_very_long_notes_send_risky_lines_and_a_capped_number_of_others():
    from ripe.intelligence.service import MAX_MODEL_ITEMS, model_items
    notes = '\n'.join(f'* Fixed issue number {n} in the importer' for n in range(400)) + '\n### Breaking changes\n* The API path moved to v2'
    chosen = model_items(segment(notes))
    assert len(chosen) == MAX_MODEL_ITEMS and chosen[-1].text == 'The API path moved to v2'


# --- applicability --------------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_romm_removal_applies_and_cors_does_not_in_one_call(monkeypatch):
    from ripe.intelligence import service
    answer = json.dumps({'items': [
        {'id': 1, 'status': 'applies', 'reason': "Won't start until roms_folder is removed.", 'profile_evidence': '"roms_folder": "roms"'},
        {'id': 2, 'status': 'does_not_apply', 'reason': 'There are no cross-origin browser clients.',
         'profile_evidence': 'No browser clients on other origins'}]})
    call = AsyncMock(side_effect=[labels(), answer])
    monkeypatch.setattr(service, '_call_model', call)
    logs = []
    classified = await classify_release(release(), app(), Settings(label_rewrites=True), log_call=logs.append)
    analyzed = await analyze_applicability(classified, app(), Settings(label_rewrites=True), log_call=logs.append)
    assert [a['status'] for a in analyzed.applicability] == ['applies', 'does_not_apply']
    assert all(a['verified'] and a['evidence'] in NOTES for a in analyzed.applicability)
    assert logs[1]['prompt_version'] == 'applicability-v2' and call.call_args_list[1].args[0] == 'local'


@pytest.mark.asyncio
async def test_applicability_batches_all_releases_of_an_app_into_one_call(monkeypatch):
    from ripe.intelligence import service
    first = release().model_copy(update={'classification': {'status': 'ok', 'breaking': [{'description': 'a', 'evidence': 'A'}], 'security': [], 'migration': []}})
    second = release().model_copy(update={'id': 'github:rommapp/romm:5.4.0', 'version': '5.4.0',
        'classification': {'status': 'ok', 'security': [{'description': 'b', 'evidence': 'B'}], 'breaking': [], 'migration': []}})
    call = AsyncMock(return_value=json.dumps({'items': [{'id': 1, 'status': 'applies', 'reason': 'x', 'profile_evidence': ''},
                                                        {'id': 2, 'status': 'applies', 'reason': 'y', 'profile_evidence': ''}]}))
    monkeypatch.setattr(service, '_call_model', call)
    result = await analyze_app_applicability(app(), [first, second], Settings(label_rewrites=True))
    assert call.await_count == 1
    assert result[first.id][0]['kind'] == 'breaking' and result[second.id][0]['kind'] == 'security'


def test_exclusion_without_real_profile_quote_or_repeated_ids_fail_closed():
    refs = {1: ('r', 'breaking', 0, 'quote'), 2: ('r', 'security', 0, 'other')}
    batch = AppliesBatch.model_validate({'items': [
        {'id': 1, 'status': 'does_not_apply', 'reason': 'Safe.', 'profile_evidence': 'invented key'},
        {'id': 2, 'status': 'does_not_apply', 'reason': 'Safe.', 'profile_evidence': 'roms'},
        {'id': 2, 'status': 'does_not_apply', 'reason': 'Safe.', 'profile_evidence': 'roms'},
        {'id': 7, 'status': 'does_not_apply', 'reason': 'Safe.', 'profile_evidence': 'roms'}]})
    result, dropped = verify_applicability(batch, refs, '{"roms_folder": "roms"}')
    assert result == {}
    assert dropped == ['profile_evidence:1', 'duplicate_id:2', 'unknown_id:7']


@pytest.mark.asyncio
async def test_missing_local_model_is_conservative(monkeypatch):
    from ripe.intelligence import service
    import httpx
    monkeypatch.setattr(service, '_call_model', AsyncMock(side_effect=httpx.ConnectError('offline')))
    r = release().model_copy(update={'classification': {'status': 'ok', 'breaking': [{'description': 'a', 'evidence': 'A'}]}})
    analyzed = await analyze_applicability(r, app(), Settings(label_rewrites=True))
    assert analyzed.applicability == [{'kind': 'breaking', 'index': 0, 'status': 'applies', 'reason': '', 'evidence': '',
                                       'profile_evidence': '', 'verified': False}]


# --- privacy (unchanged behaviour) ----------------------------------------------------------------

def test_profile_secrets_and_private_addresses_removed_but_relevant_keys_kept(monkeypatch):
    monkeypatch.setenv('HA_TOKEN', 'this-is-a-long-secret-token')
    p = sanitize_profile(Profile(config={'filesystem': {'roms_folder':'roms'},
        'password':'dont-store-me', 'apiKey':'api-secret', 'accessToken':'access-secret', 'nested':{'token':'private','enabled':False},
        'key':'abcd', 'url':'http://test-host.local:1234/test', 'path':'/mnt/user/romm',
        'description':'token=this-is-a-long-secret-token', 'host':'10.20.30.40'},
        notes='No browser clients on other origins'))
    text = p.model_dump_json()
    for forbidden in ('dont-store-me','api-secret','access-secret','private"','abcd','test-host','10.20.30.40','/mnt/user','this-is-a-long-secret-token'):
        assert forbidden not in text
    assert p.config['filesystem']['roms_folder'] == 'roms'
    assert p.config['nested']['enabled'] is False


def test_cloud_payload_is_explicit_allowlist_and_redacts_network_paths_env():
    result = public_payload('RomM @ test-host.local 10.20.30.40', '5.3.0',
        'Public change. /mnt/user/appdata/config.yml HA_TOKEN=very-secret https://private.home/path')
    assert set(result) == {'app','version','public_release_notes'}
    text = json.dumps(result)
    for forbidden in ('test-host','10.20.30.40','/mnt/user','HA_TOKEN','very-secret','private.home'):
        assert forbidden not in text


@pytest.mark.parametrize('url', ['http://10.20.30.40:11434','http://ollama:11434','http://localhost:11434','http://127.0.0.1:11434'])
def test_local_endpoint_allowed(url):
    assert local_model_url(url) == url


@pytest.mark.parametrize('url', ['https://cloud.example.com','http://user:pass@10.20.30.40','http://169.254.169.254','file:///tmp/model'])
def test_public_or_credentialed_endpoint_for_profiles_rejected(url):
    with pytest.raises(ValueError):
        local_model_url(url)


def test_free_text_camel_case_credentials_and_connection_strings_are_redacted():
    from ripe.intelligence.privacy import redact_text
    for text, secret in [('auth_token=abcdefg','abcdefg'), ('accessToken=abc123','abc123'),
                         ('apiKey: foo','foo'), ('redis://user:secret@server:6379','secret'),
                         ('{"apiKey": "abc123"}', 'abc123'), ('Bearer abcdefg', 'abcdefg')]:
        assert secret not in redact_text(text, private=True)


@pytest.mark.parametrize('name', ['passwordHash','tokenValue','secretValue','clientCredential',
    'dbPasswordHash','custom_token_value','accessKeyValue','apiKeyValue','privateKeyFile',
    'signingKey','encryption_key','publicKey','credentialsJson','AUTHORIZATION_HEADER'])
def test_sensitive_key_names_are_removed_even_with_prefixes_and_suffixes(name):
    from ripe.intelligence.privacy import sanitize_value
    value = {'filesystem':{'roms_folder':'roms'}, 'keyboard':'us', 'monkey':'keep',
             'nested':[{name:'sensitive-value','enabled':True}]}
    sanitized = sanitize_value(value)
    assert sanitized['filesystem']['roms_folder'] == 'roms'
    assert sanitized['keyboard'] == 'us' and sanitized['monkey'] == 'keep'
    assert sanitized['nested'] == [{'enabled':True}]
    assert 'sensitive-value' not in json.dumps(sanitized)


def test_prompt_digest_tracks_actual_prompt_content(monkeypatch):
    from ripe.intelligence import service, prompt_digest
    first = prompt_digest('applicability-v2')
    original = service._prompt
    monkeypatch.setattr(service, '_prompt', lambda name: original(name) + '\nEdited instructions.')
    assert prompt_digest('applicability-v2') != first and len(first) == 64
    with pytest.raises(ValueError):
        prompt_digest('../../secret')


ADGUARD_NOTES = '''### Removed
- The following deprecated HTTP APIs:
  - `GET /control/blocked_services/list`
  - `GET /control/blocked_services/services`
  - `POST /control/stats_config`
### Security
- AdGuard Home is now more resistant to JIGGLE attacks.

  This is GHSA-p5f5-3p5g-rfjw. We thank @Nora-Qiu for reporting this security issue.
- QUIC connections are now protected from unbounded reads.
Fixed:
- Panic on binding to a busy port (#8656).
Bug fixes in this release include:
- The theme selected in the new web interface not being saved after a reload.
- DHCP server persisting uncommitted leases with zero expiry.
'''


def test_segment_folds_lists_and_credits_into_their_parent():
    from ripe.intelligence.notes import segment
    items = segment(ADGUARD_NOTES)
    texts = [i.text for i in items]
    assert texts[0] == 'The following deprecated HTTP APIs:' and len(items[0].children) == 3
    assert not any(t.startswith('`GET') or t.startswith('This is GHSA') for t in texts)
    jiggle = next(i for i in items if 'JIGGLE' in i.text)
    assert jiggle.advisory == ['GHSA-P5F5-3P5G-RFJW'] and jiggle.auto == 'security'
    assert 'Fixed:' not in texts and items[texts.index('Panic on binding to a busy port (#8656).')].section == 'Fixed'
    # Full sentences after an intro line stay separate items.
    assert 'DHCP server persisting uncommitted leases with zero expiry.' in texts
