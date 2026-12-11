import json
from datetime import timedelta

import httpx
import pytest

from ripe.config import Runtime
from ripe.intelligence import build_rollup, build_rollback
from ripe.intelligence.rollup import manifest_items
from ripe.models import AppRecord, Release, utcnow
from ripe.sources.collector import RateLimited
from ripe.service import Coordinator
from ripe.sources.collector import CachedHTTP, RegistryReader, SourceError, manifest_diff

SENSORS = 'Added new sensors, siren and shock switches, and trunk and locate buttons.'
TOKEN = 'Token storage moved to the config entry; reauthenticate after updating.'


def app(installed='2026.4.10', **kwargs):
    return AppRecord(id='drone', name='DroneMobile', source='docker', installed_version=installed,
                     latest_version='2026.7.2', upstream_repo='example/dronemobile', **kwargs)


def release(version, notes, rows=None, age=10, status='ok'):
    classification = None
    if rows is not None:
        classification = {'status': status, 'items': [
            {'id': n, 'category': c, 'text': t, 'evidence': notes, 'section': '', 'severity': 'none', 'notable': False}
            for n, (c, t) in enumerate(rows, 1)]}
    return Release(id=f'github:example/dronemobile:{version}', app_id='drone', version=version,
                   published_at=utcnow() - timedelta(days=age), notes=notes, classification=classification)


def pending():
    return [release('2026.6.4', SENSORS, [('feature', 'New sensors, switches and buttons')]),
            release('2026.6.5', TOKEN, [('migration', 'Reauthenticate after updating')]),
            release('2026.6.6', ''),
            release('2026.6.26', 'Docs only: HACS metadata.', [('docs', 'HACS metadata')]),
            release('2026.7.2', '')]


def test_rollup_groups_labels_and_cites_each_release():
    rollup = build_rollup(app(), '2026.4.10', '2026.7.2', pending())
    assert rollup['status'] == 'ok'
    assert rollup['groups']['action'] == [{'text': 'Reauthenticate after updating', 'source': 'release', 'release': '2026.6.5',
                                           'evidence': TOKEN, 'kind': 'migration'}]
    assert rollup['groups']['features'][0]['release'] == '2026.6.4'
    assert 'fixes' not in rollup['groups']  # docs-only lines are not shown
    assert rollup['headline'] == 'What you need to do: Reauthenticate after updating'
    assert rollup['no_notes'] == ['2026.6.6', '2026.7.2']


def test_repeated_change_cites_the_release_that_introduced_it():
    first = release('2026.5.0', 'Fix A', [('fix', 'Crash on start fixed')])
    again = release('2026.6.0', 'Fix A again', [('fix', 'crash on start fixed')])
    rollup = build_rollup(app(), '2026.4.10', '2026.6.0', [first, again])
    assert [(i['text'], i['release']) for i in rollup['groups']['fixes']] == [('Crash on start fixed', '2026.5.0')]


def test_nothing_notable_is_said_plainly():
    rollup = build_rollup(app(), '2026.4.10', '2026.7.2', [release('2026.7.2', 'Docs only.', [('docs', 'Docs')])])
    assert rollup['status'] == 'ok' and rollup['groups'] == {}
    assert rollup['headline'] == 'Nothing notable found since 2026.4.10.'


def test_image_and_manifest_facts_are_under_the_hood_without_a_model():
    image = [{'name': 'PHP', 'key': 'PHP_VERSION', 'installed': '8.2', 'latest': '8.3'}]
    manifest = [{'file': 'package.json', 'removed': ['"vite": "^5.1.0",'], 'added': ['"vite": "^6.0.1",', '"zod": "3.23.0"']}]
    rollup = build_rollup(app(), '2026.4.10', '2026.7.2', [], image_diff=image, manifest_diff=manifest)
    texts = [i['text'] for i in rollup['groups']['under_the_hood']]
    assert texts == ['PHP changes from 8.2 to 8.3 in the container image.', 'vite 5.1.0 → 6.0.1', 'zod 3.23.0 added']
    assert rollup['groups']['under_the_hood'][1]['evidence'] == 'package.json: added "vite": "^6.0.1",'


def test_manifest_pairs_python_and_go_pins():
    items = manifest_items([{'file': 'requirements.txt', 'removed': ['httpx==0.27.0'], 'added': ['httpx==0.28.1']},
                            {'file': 'go.mod', 'removed': ['github.com/a/b v1.2.0'], 'added': ['github.com/a/b v1.3.0']}])
    assert [i['text'] for i in items] == ['httpx 0.27.0 → 0.28.1', 'github.com/a/b v1.2.0 → v1.3.0']
    odd = manifest_items([{'file': 'pyproject.toml', 'removed': [], 'added': ['[tool.ruff]']}])
    assert odd[0]['text'] == 'pyproject.toml: 1 dependency line changed'


def test_unlabelled_span_is_unavailable_and_partial_span_is_noted():
    unknown = release('2026.6.4', SENSORS, [], status='unknown')
    unknown.classification['error'] = 'Local model is unavailable; no classification was inferred.'
    image = [{'name': 'PHP', 'key': 'PHP_VERSION', 'installed': '8.2', 'latest': '8.3'}]
    rollup = build_rollup(app(), '2026.4.10', '2026.6.4', [unknown], image_diff=image)
    assert rollup['status'] == 'unavailable' and 'unavailable' in rollup['error']
    assert rollup['groups']['under_the_hood'][0]['source'] == 'image'
    partial = build_rollup(app(), '2026.4.10', '2026.6.5', [release('2026.6.4', SENSORS), pending()[1]], total=4)
    assert partial['status'] == 'ok'
    assert 'Covers the newest 2 of 4' in partial['span_note'] and '1 release is not analysed yet (2026.6.4)' in partial['span_note']


def test_long_lists_are_capped_with_a_count():
    rows = [('under_the_hood', f'Bump package{n}') for n in range(20)]
    rollup = build_rollup(app(), '2026.4.10', '2026.6.4', [release('2026.6.4', 'deps', rows)])
    assert len(rollup['groups']['under_the_hood']) == 15 and rollup['more'] == {'under_the_hood': 5}


def test_legacy_classifications_still_render():
    legacy = Release(id='x', app_id='drone', version='2026.6.4', notes='Fixed sync.\nCVE-2026-1 fixed.',
                     classification={'status': 'ok', 'tags': ['bugfix'], 'tag_evidence': {'bugfix': 'Fixed sync.'},
                                     'security': [{'description': 'Advisory fixed', 'evidence': 'CVE-2026-1 fixed.'}]})
    rollup = build_rollup(app(), '2026.4.10', '2026.6.4', [legacy])
    assert rollup['groups']['security'][0]['text'] == 'Advisory fixed' and rollup['groups']['fixes'][0]['text'] == 'Fixed sync.'


def test_rollback_lists_what_older_versions_lack():
    window = [release('2026.4.8', 'a', [('fix', 'Old fix')]), release('2026.4.10', 'b', [('security', 'Token leak fixed')])]
    back = build_rollback('2026.4.10', window)
    assert back['groups']['security'][0]['release'] == '2026.4.10' and back['releases'] == ['2026.4.8', '2026.4.10']
    assert build_rollback('2026.4.10', [release('2026.4.10', 'b')]) is None


def runtime(tmp_path):
    return Runtime(config_dir=tmp_path, disable_scheduler=True, ha_token=None, github_token=None, gemini_key=None)




async def public_resolver(name, port):
    return ['93.184.216.34']


def registry_handler(installed_env, latest_env, hits):
    def config(env, labels=None):
        return {'config': {'Env': env, 'Labels': labels or {}}}
    def handler(request):
        hits.append(request.url.path)
        path = request.url.path
        if path.endswith('/manifests/latest'):
            return httpx.Response(200, json={'config': {'digest': 'sha256:' + 'b' * 64}}, headers={'docker-content-digest': 'sha256:latest'})
        if path.endswith('/manifests/sha256:' + 'a' * 64):
            return httpx.Response(200, json={'manifests': [
                {'digest': 'sha256:' + 'c' * 64, 'platform': {'os': 'linux', 'architecture': 'arm64'}},
                {'digest': 'sha256:' + 'd' * 64, 'platform': {'os': 'linux', 'architecture': 'amd64'}}]})
        if path.endswith('/manifests/sha256:' + 'd' * 64):
            return httpx.Response(200, json={'config': {'digest': 'sha256:' + 'e' * 64}})
        if path.endswith('/blobs/sha256:' + 'e' * 64):
            return httpx.Response(307, headers={'location': 'https://cdn.example-registry.test/blob'})
        if request.url.host == 'cdn.example-registry.test':
            assert 'authorization' not in request.headers
            return httpx.Response(200, json=config(installed_env))
        if path.endswith('/blobs/sha256:' + 'b' * 64):
            return httpx.Response(200, json=config(latest_env, {'org.opencontainers.image.base.name': 'docker.io/library/debian:bookworm'}))
        raise AssertionError(str(request.url))
    return handler


@pytest.mark.asyncio
async def test_registry_image_config_diff_without_pulling_layers():
    hits = []
    installed = ['PATH=/usr/bin', 'PHP_VERSION=8.2.12', 'NODE_VERSION=20.1.0', 'GITHUB_TOKEN_VERSION=zzz', 'DB_PASSWORD=hunter2', 'APP_VERSION=1.0']
    latest = ['PATH=/usr/bin', 'PHP_VERSION=8.3.4', 'NODE_VERSION=20.1.0', 'DB_PASSWORD=other', 'APP_VERSION=2.0']
    async with httpx.AsyncClient(transport=httpx.MockTransport(registry_handler(installed, latest, hits))) as client:
        reader = RegistryReader(client, min_interval=0)
        reader.resolve = public_resolver
        diff = await reader.image_diff(
            'ghcr.io/owner/app:latest', 'sha256:' + 'a' * 64, '2.0', ('1.0', '2.0'))
    assert {d['key'] for d in diff} == {'PHP_VERSION', 'org.opencontainers.image.base.name'}
    php = next(d for d in diff if d['key'] == 'PHP_VERSION')
    assert (php['name'], php['installed'], php['latest']) == ('PHP', '8.2.12', '8.3.4')
    assert 'hunter2' not in json.dumps(diff) and 'PASSWORD' not in json.dumps(diff)
    # Only manifests and the two config blobs are read, never a layer.
    assert all('/manifests/' in p or p.endswith(('/blobs/sha256:' + 'e' * 64, '/blobs/sha256:' + 'b' * 64, '/blob')) for p in hits)


@pytest.mark.asyncio
async def test_blob_redirect_to_private_or_http_host_is_refused():
    def handler(request):
        return httpx.Response(307, headers={'location': 'http://169.254.169.254/latest'})
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(SourceError, match='blob redirect'):
            await RegistryReader(client, min_interval=0).request('ghcr.io', 'owner/app', 'blobs/sha256:' + 'e' * 64)


@pytest.mark.asyncio
async def test_manifest_diff_keeps_only_dependency_manifest_changes():
    def handler(request):
        assert request.url.path.endswith('/compare/v1.0.0...v1.1.0')
        return httpx.Response(200, json={'files': [
            {'filename': 'composer.json', 'patch': '@@\n-    "php": ">=8.2",\n+    "php": ">=8.3",\n unchanged'},
            {'filename': 'src/main.py', 'patch': '+print("hi")'},
            {'filename': 'package-lock.json', 'patch': '+x'},
            {'filename': 'web/package.json', 'patch': '--- a\n+++ b\n+    "vite": "^6.0.0"'}]})
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        changes = await manifest_diff(CachedHTTP(client), 'owner/app', 'v1.0.0', 'v1.1.0')
    assert changes == [{'file': 'composer.json', 'removed': ['"php": ">=8.2",'], 'added': ['"php": ">=8.3",']},
                       {'file': 'web/package.json', 'removed': [], 'added': ['"vite": "^6.0.0"']}]


def blob_client(handler, resolver=public_resolver):
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    reader = RegistryReader(client, min_interval=0)
    reader.resolve = resolver
    return client, reader


@pytest.mark.asyncio
@pytest.mark.parametrize('address', ['127.0.0.1', '10.0.0.5', '169.254.169.254', '192.168.1.2', '::1', 'fd00::1'])
async def test_blob_redirect_to_hostname_resolving_privately_is_refused(address):
    hits = []
    def handler(request):
        hits.append(request.url.host)
        return httpx.Response(307, headers={'location': 'https://cdn.example.test/blob'})
    async def resolver(name, port):
        return ['93.184.216.34', address]
    client, reader = blob_client(handler, resolver)
    async with client:
        with pytest.raises(SourceError, match='blob redirect'):
            await reader.request('ghcr.io', 'owner/app', 'blobs/sha256:' + 'e' * 64)
    assert hits == ['ghcr.io']


@pytest.mark.asyncio
async def test_blob_redirect_that_does_not_resolve_is_refused():
    def handler(request):
        return httpx.Response(307, headers={'location': 'https://cdn.example.test/blob'})
    async def resolver(name, port):
        raise OSError('nxdomain')
    client, reader = blob_client(handler, resolver)
    async with client:
        with pytest.raises(SourceError, match='blob redirect'):
            await reader.request('ghcr.io', 'owner/app', 'blobs/sha256:' + 'e' * 64)


@pytest.mark.asyncio
async def test_config_blob_is_capped_at_one_megabyte():
    big = b'{"config": {"Labels": {"x": "' + b'a' * (1024 * 1024) + b'"}}}'
    def handler(request):
        if request.url.host == 'ghcr.io':
            return httpx.Response(307, headers={'location': 'https://cdn.example.test/blob'})
        return httpx.Response(200, content=big)
    client, reader = blob_client(handler)
    async with client:
        with pytest.raises(SourceError, match='too large'):
            await reader.request('ghcr.io', 'owner/app', 'blobs/sha256:' + 'e' * 64)
    ok_client, ok_reader = blob_client(lambda r: httpx.Response(200, json={'config': {}}))
    async with ok_client:
        assert (await ok_reader.request('ghcr.io', 'owner/app', 'blobs/sha256:' + 'e' * 64)).json() == {'config': {}}


@pytest.mark.asyncio
async def test_manifest_diff_drops_lines_that_may_carry_credentials():
    def handler(request):
        return httpx.Response(200, json={'files': [
            {'filename': 'requirements.txt', 'patch': '+--index-url https://user:pass@pkgs.example.com/simple\n'
             '+git+ssh://deploy:hunter2@host/repo.git\n+private @ user:pw@host\n+flask==3.0.0'},
            {'filename': 'package.json', 'patch': '+    "@types/node": "^22.0.0"'}]})
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        changes = await manifest_diff(CachedHTTP(client), 'owner/app', 'v1', 'v2')
    dumped = json.dumps(changes)
    assert 'pass' not in dumped and 'hunter2' not in dumped and 'user:pw' not in dumped
    assert changes[0]['added'] == ['flask==3.0.0']
    assert changes[1]['added'] == ['"@types/node": "^22.0.0"']


def test_latest_only_image_gets_a_rollup_from_its_digest(tmp_path):
    manager = Coordinator(runtime(tmp_path))
    record = AppRecord(id='docker:img', name='img', source='docker', image='ghcr.io/o/img:latest', installed_digest='sha256:' + 'a' * 64,
                       latest_digest='sha256:' + 'b' * 64, update_available=True, latest_only=True,
                       detected={'image_diff': [{'name': 'PHP', 'key': 'PHP_VERSION', 'installed': '8.2', 'latest': '8.3'}]})
    manager.store.save_app(record)
    try:
        rollup = manager.view('docker:img').rollup
        assert rollup and rollup['status'] == 'ok' and rollup['installed'] == 'sha256:' + 'a' * 64
        assert rollup['groups']['under_the_hood'][0]['text'].startswith('PHP changes from 8.2 to 8.3')
    finally:
        manager.close()


@pytest.mark.asyncio
async def test_direct_config_blob_without_redirect_is_capped_while_streaming():
    big = b'{"config": {"Labels": {"x": "' + b'a' * (1024 * 1024) + b'"}}}'
    client, reader = blob_client(lambda r: httpx.Response(200, content=big))
    async with client:
        with pytest.raises(SourceError, match='too large'):
            await reader.request('ghcr.io', 'owner/app', 'blobs/sha256:' + 'e' * 64)


@pytest.mark.asyncio
async def test_blob_hop_rate_limit_and_error_statuses():
    def redirecting(final):
        return lambda r: httpx.Response(307, headers={'location': 'https://cdn.example.test/blob'}) if r.url.host == 'ghcr.io' else final(r)
    client, reader = blob_client(redirecting(lambda r: httpx.Response(429, headers={'retry-after': '7'})))
    async with client:
        with pytest.raises(RateLimited):
            await reader.request('ghcr.io', 'owner/app', 'blobs/sha256:' + 'e' * 64)
    for status, headers in ((503, {}), (302, {'location': 'https://other.example.test/x'})):
        client, reader = blob_client(redirecting(lambda r, s=status, h=headers: httpx.Response(s, headers=h)))
        async with client:
            with pytest.raises(SourceError):
                await reader.request('ghcr.io', 'owner/app', 'blobs/sha256:' + 'e' * 64)


@pytest.mark.asyncio
async def test_compressed_blob_is_decoded_once():
    import gzip
    body = json.dumps({'config': {'Labels': {'a': 'b'}}}).encode()
    zipped = gzip.compress(body)
    direct = lambda r: httpx.Response(200, headers={'content-encoding': 'gzip'}, content=zipped)
    hop = lambda r: httpx.Response(307, headers={'location': 'https://cdn.example.test/blob'}) if r.url.host == 'ghcr.io' else direct(r)
    for handler in (direct, hop):
        client, reader = blob_client(handler)
        async with client:
            response = await reader.request('ghcr.io', 'owner/app', 'blobs/sha256:' + 'e' * 64)
            assert response.json() == {'config': {'Labels': {'a': 'b'}}}


def test_manifest_items_ignore_non_version_values():
    diff = [{'file': 'package.json', 'removed': ['"test": "mocha",'], 'added': ['"type": "module",', '"test": "jest",', '"react": "^19.1.0",']}]
    assert [i['text'] for i in manifest_items(diff)] == ['react 19.1.0 added']
