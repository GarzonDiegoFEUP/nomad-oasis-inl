"""Exercise the build patch against NOMAD's real handler, without services or writes."""

import importlib.util
import json
import socket
import sys
import types
from copy import deepcopy
from importlib.metadata import version
from io import StringIO
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import APIRouter, FastAPI, HTTPException
from fastapi.testclient import TestClient
from nomad.app.v1.routers import entries as installed_entries
from nomad.datamodel import EntryArchive
from nomad.datamodel.context import Context
from nomad_inl_base.schema_packages.wet_deposition import (
    INLHotplateAnnealingStep,
    INLSpinCoating,
    INLSpinCoatingStep,
)


PATCH_PATH = Path(__file__).resolve().parents[1] / 'scripts/patch_nomad_archive_edit.py'
spec = importlib.util.spec_from_file_location('archive_edit_patch', PATCH_PATH)
patch = importlib.util.module_from_spec(spec)
spec.loader.exec_module(patch)


@pytest.fixture(scope='module')
def source():
    return Path(installed_entries.__file__).read_text(encoding='utf-8')


@pytest.fixture(scope='module')
def patched_entries(source):
    """Load the entire patched upstream module separately; do not edit site-packages."""
    name = 'nomad.app.v1.routers._isolated_patched_entries'
    module = types.ModuleType(name)
    module.__package__ = 'nomad.app.v1.routers'
    module.__file__ = installed_entries.__file__
    sys.modules[name] = module
    try:
        exec(compile(patch.patch_source(source, version('nomad-lab')), module.__file__, 'exec'), module.__dict__)
        yield module
    finally:
        sys.modules.pop(name, None)


@pytest.fixture(autouse=True)
def block_network(monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError('network access is forbidden')

    for name in ('connect', 'connect_ex'):
        monkeypatch.setattr(socket.socket, name, forbidden)
    for name in ('create_connection', 'getaddrinfo', 'gethostbyname'):
        monkeypatch.setattr(socket, name, forbidden)


def raw_with_steps(steps=None):
    raw = {'data': {'m_def': INLSpinCoating.m_def.qualified_name()}}
    if steps is not None:
        raw['data']['steps'] = deepcopy(steps)
    return raw


def spin(name='spin'):
    return INLSpinCoatingStep(name=name, speed=1000).m_to_dict(with_root_def=True)


def bake(name='bake'):
    return INLHotplateAnnealingStep(name=name).m_to_dict(with_root_def=True)


def apply(module, raw, path, value=None, action='upsert'):
    module._apply_archive_change_to_dict(
        raw, module.ArchiveChange(action=action, path=path, new_value=value)
    )


def test_source_and_version_guards_are_exact_and_idempotent(source):
    patched = patch.patch_source(source, version('nomad-lab'))
    assert patched != source
    assert patch.patch_source(patched, version('nomad-lab')) == patched
    for changed_source, changed_version in [
        (source, '2.0.2'), (source + '\n# drift\n', '2.0.1'),
        (patched + '\n# drift\n', '2.0.1'),
        (patched.replace(patch.NESTED_NEW, patch.NESTED_OLD), '2.0.1'),
    ]:
        with pytest.raises(RuntimeError):
            patch.patch_source(changed_source, changed_version)


def test_main_only_writes_verified_disposable_target(source, monkeypatch, tmp_path):
    target = tmp_path / 'entries.py'
    target.write_text(source, encoding='utf-8')
    package = SimpleNamespace(version='2.0.1', locate_file=lambda _: target)
    monkeypatch.setattr(patch, 'distribution', lambda _: package)
    patch.main()
    patched = target.read_text(encoding='utf-8')
    assert patched == patch.patch_source(source, '2.0.1')
    patch.main()
    assert target.read_text(encoding='utf-8') == patched

    for bad_source, bad_version in [(source, '2.0.2'), (patched + '\n# drift\n', '2.0.1')]:
        target.write_text(bad_source, encoding='utf-8')
        package.version = bad_version
        with pytest.raises(RuntimeError):
            patch.main()
        assert target.read_text(encoding='utf-8') == bad_source


@pytest.mark.parametrize('path,value', [
    ('data/steps/3/solution', [{'solution_volume': 0.075}]),
    ('data/steps/3', {'name': 'new'}),
    ('data/steps/1/solution/2/solution_volume', 0.075),
    ('data/steps/1/solution/2', {'solution_volume': 0.075}),
])
@pytest.mark.parametrize('steps', [None, [spin(), bake()]])
def test_subsection_gaps_rejected(patched_entries, path, value, steps):
    raw = raw_with_steps(steps)
    with pytest.raises(HTTPException) as exc:
        apply(patched_entries, raw, path, value)
    assert exc.value.status_code == 400
    assert ('would create a gap' in exc.value.detail
            or 'missing from raw data' in exc.value.detail)


@pytest.mark.parametrize('path,value,expected', [
    ('data/steps/0', {'name': 'first'}, [{'name': 'first'}]),
])
def test_append_first_subsection(patched_entries, path, value, expected):
    raw = raw_with_steps()
    apply(patched_entries, raw, path, value)
    assert raw['data']['steps'] == expected


def test_append_and_edit_existing_polymorphic_steps_preserves_data(patched_entries):
    original = [spin(), bake()]
    raw = raw_with_steps(original)
    apply(patched_entries, raw, 'data/steps/0/solution/0', {'solution_volume': 0.075})
    apply(patched_entries, raw, 'data/steps/1/temperature', 373)
    apply(patched_entries, raw, 'data/steps/2', spin('third'))
    apply(patched_entries, raw, 'data/steps/3', {})
    apply(patched_entries, raw, 'data/steps/3/name', 'fourth')
    steps = raw['data']['steps']
    assert steps[0] == {**original[0], 'solution': [{'solution_volume': 0.075}]}
    assert steps[1] == {**original[1], 'temperature': 373}
    assert steps[2] == spin('third')
    assert steps[3] == {'name': 'fourth'}
    archive = EntryArchive.m_from_dict(raw)
    assert isinstance(archive.data.steps[0], INLSpinCoatingStep)
    assert isinstance(archive.data.steps[1], INLHotplateAnnealingStep)
    assert isinstance(archive.data.steps[2], INLSpinCoatingStep)
    list(archive.m_traverse())


@pytest.mark.parametrize('path,value,action', [
    ('data/tags/3', 'later', 'upsert'),
    ('data/tags/0', 'edited', 'upsert'),
    ('data/tags/1', None, 'remove'),
    ('data/steps/1', None, 'remove'),
    ('data/steps/0/name', None, 'remove'),
    ('data/steps/8', None, 'remove'),
])
def test_remove_and_indexed_quantity_match_upstream(patched_entries, path, value, action):
    before = raw_with_steps([spin(), bake()])
    before['data']['tags'] = ['a', 'b']
    results = []
    for module in (installed_entries, patched_entries):
        raw = deepcopy(before)
        try:
            apply(module, raw, path, value, action)
            results.append(('ok', raw))
        except HTTPException as exc:
            results.append((exc.status_code, exc.detail, raw))
    assert results[0] == results[1]


@pytest.fixture
def route_client(patched_entries, monkeypatch, tmp_path):
    user = SimpleNamespace(user_id='synthetic-user', is_admin=False)
    state = SimpleNamespace(raw=raw_with_steps(), process_calls=[], tmp_path=tmp_path)
    mainfile = 'synthetic-dir/synthetic.archive.json'

    def fake_search(**kwargs):
        return SimpleNamespace(pagination=SimpleNamespace(total=1), data=[{
            'mainfile': mainfile, 'upload_id': 'synthetic-upload',
            'writers': [{'user_id': user.user_id}], 'writer_groups': [], 'published': False,
        }])

    def raw_file(path, mode):
        assert (path, mode) == (mainfile, 'rt')
        return StringIO(json.dumps(state.raw))

    class MemoryContext(Context):
        def __init__(self):
            super().__init__(installation_url='http://synthetic.invalid/api/v1')

        def raw_file(self, path, mode):
            return raw_file(path, mode)

    def process(path, directory, *, reprocess_settings):
        assert Path(path).is_relative_to(tmp_path)
        state.process_calls.append((json.loads(Path(path).read_text()), directory))
        return SimpleNamespace(entry_id='synthetic-entry')

    upload = SimpleNamespace(put_file_and_process_local=process)
    monkeypatch.setattr(patched_entries, 'perform_search', fake_search)
    monkeypatch.setattr(patched_entries.Upload, 'get', lambda upload_id: upload)
    monkeypatch.setattr(patched_entries.MongoUserGroup, 'get_ids_by_user_id', lambda _: pytest.fail('unexpected group lookup'))
    monkeypatch.setattr(patched_entries, 'ServerContext', lambda selected: MemoryContext())
    monkeypatch.setattr(patched_entries.config.fs, 'tmp', str(tmp_path))

    route = next(route for route in patched_entries.router.routes
                 if route.path == '/{entry_id}/edit' and 'POST' in route.methods)
    app = FastAPI()
    router = APIRouter()
    router.routes.append(route)
    app.include_router(router, prefix='/api/v1/entries')
    app.dependency_overrides[route.dependant.dependencies[0].call] = lambda: user
    with TestClient(app) as client:
        yield client, state


@pytest.mark.parametrize('path,value', [
    ('data/steps/3/solution', [{'solution_volume': 0.075}]),
    ('data/steps/3', {'name': 'new'}),
    ('data/steps/0/solution/2/solution_volume', 0.075),
    ('data/steps/0/solution/2', {'solution_volume': 0.075}),
])
def test_route_rejects_batch_before_persistence(route_client, path, value):
    client, state = route_client
    before = deepcopy(state.raw)
    changes = [
        {'action': 'upsert', 'path': 'data/steps/0', 'new_value': spin()},
        {'action': 'upsert', 'path': path, 'new_value': value},
    ]
    response = client.post('/api/v1/entries/synthetic-entry/edit', json={'changes': changes})
    assert response.status_code == 400, response.text
    assert ('would create a gap' in response.json()['detail']
            or 'missing from raw data' in response.json()['detail'])
    assert state.process_calls == []
    assert state.raw == before
    assert list(state.tmp_path.iterdir()) == []


def test_route_rejects_original_missing_steps_request(route_client):
    client, state = route_client
    before = deepcopy(state.raw)
    response = client.post('/api/v1/entries/synthetic-entry/edit', json={'changes': [{
        'action': 'upsert', 'path': 'data/steps/3/solution',
        'new_value': [{'solution_volume': 0.075}],
    }]})
    assert response.status_code == 400, response.text
    assert 'missing from raw data' in response.json()['detail']
    assert state.raw == before
    assert state.process_calls == []
    assert list(state.tmp_path.iterdir()) == []


def test_route_rejects_nested_first_step_when_raw_steps_are_missing(route_client):
    client, state = route_client
    before = deepcopy(state.raw)
    response = client.post('/api/v1/entries/synthetic-entry/edit', json={'changes': [{
        'action': 'upsert', 'path': 'data/steps/0/solution/0',
        'new_value': {'solution_volume': 0.075},
    }]})
    assert response.status_code == 400, response.text
    assert 'missing from raw data' in response.json()['detail']
    assert state.raw == before
    assert state.process_calls == []


def test_route_rejects_nested_edit_into_existing_null(route_client):
    client, state = route_client
    state.raw = raw_with_steps([None, spin('second')])
    before = deepcopy(state.raw)
    response = client.post('/api/v1/entries/synthetic-entry/edit', json={'changes': [{
        'action': 'upsert', 'path': 'data/steps/0/solution/0', 'new_value': {},
    }]})
    assert response.status_code == 400, response.text
    assert 'missing from raw data' in response.json()['detail']
    assert state.raw == before
    assert state.process_calls == []


def test_route_valid_batch_persists_all_changes(route_client):
    client, state = route_client
    changes = [
        {'action': 'upsert', 'path': 'data/steps/0', 'new_value': spin()},
        {'action': 'upsert', 'path': 'data/steps/1', 'new_value': bake()},
        {'action': 'upsert', 'path': 'data/steps/0/solution/0', 'new_value': {'solution_volume': 0.075}},
        {'action': 'upsert', 'path': 'data/steps/1/temperature', 'new_value': 373},
    ]
    response = client.post('/api/v1/entries/synthetic-entry/edit', json={'changes': changes})
    assert response.status_code == 200, response.text
    assert len(state.process_calls) == 1
    persisted, directory = state.process_calls[0]
    assert directory == 'synthetic-dir'
    assert persisted['data']['steps'] == [
        {**spin(), 'solution': [{'solution_volume': 0.075}]},
        {**bake(), 'temperature': 373},
    ]
    assert state.raw == raw_with_steps()