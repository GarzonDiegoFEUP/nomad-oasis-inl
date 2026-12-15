"""Disposable characterization of a possible recipe-step edit failure.

This uses synthetic archives and the installed NOMAD parser and normalizers;
it does not claim to reproduce any particular GUI request.
"""

import json
import socket
from copy import deepcopy
from io import StringIO
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import APIRouter, FastAPI
from fastapi.testclient import TestClient
from nomad.app.v1.routers import entries
from nomad.app.v1.routers.entries import ArchiveChange, _apply_archive_change_to_dict
from nomad.client.processing import normalize_all
from nomad.datamodel import EntryArchive, EntryMetadata
from nomad.datamodel.context import Context
from nomad.parsing.parser import ArchiveParser
from nomad_material_processing.solution.general import Solution
from nomad_inl_base.schema_packages.wet_deposition import (
    INLHotplateAnnealingStep,
    INLSpinCoating,
    INLSpinCoatingRecipe,
    INLSpinCoatingStep,
)


UPLOAD_ID = 'synthetic-upload'
RECIPE_ID = 'synthetic-recipe'
SOLUTION_ID = 'synthetic-solution'
ENTRY_ID = 'synthetic-spin-coating'
RECIPE_REFERENCE = f'../uploads/{UPLOAD_ID}/archive/{RECIPE_ID}#/data'
SOLUTION = [{'solution_volume': 0.075}]
STEP_NAMES = ['spin 1', 'bake 1', 'bake 2', 'spin 2', 'bake 3', 'bake 4']
STEP_TYPES = [
    INLSpinCoatingStep,
    INLHotplateAnnealingStep,
    INLHotplateAnnealingStep,
    INLSpinCoatingStep,
    INLHotplateAnnealingStep,
    INLHotplateAnnealingStep,
]


class MemoryContext(Context):
    """Resolve only the explicitly registered synthetic archive; never use I/O."""

    def __init__(self):
        super().__init__(installation_url='http://synthetic.invalid/api/v1')
        self.entries = {}
        self.loads = []

    @property
    def upload_id(self):
        return UPLOAD_ID

    def load_archive(self, entry_id, upload_id, installation_url):
        self.loads.append((entry_id, upload_id, installation_url))
        assert entry_id in (RECIPE_ID, SOLUTION_ID)
        assert (upload_id, installation_url) == (UPLOAD_ID, self.installation_url)
        return self.entries[entry_id]

    def load_raw_file(self, *args, **kwargs):
        raise AssertionError('raw-file access is forbidden')

    def raw_path_exists(self, path):
        raise AssertionError('raw-file access is forbidden')

    def raw_path(self):
        raise AssertionError('raw-file access is forbidden')

    def raw_file(self, *args, **kwargs):
        raise AssertionError('raw-file access is forbidden')

    def process_updated_raw_file(self, *args, **kwargs):
        raise AssertionError('raw-file processing is forbidden')


class RecordingLogger:
    def __init__(self, events=None, bound=None):
        self.events = events if events is not None else []
        self.bound = bound if bound is not None else {}

    def bind(self, **kwargs):
        return RecordingLogger(self.events, {**self.bound, **kwargs})

    def _record(self, level, event, **kwargs):
        self.events.append((level, event, {**self.bound, **kwargs}))

    def debug(self, event, **kwargs):
        self._record('debug', event, **kwargs)

    def info(self, event, **kwargs):
        self._record('info', event, **kwargs)

    def warning(self, event, **kwargs):
        self._record('warning', event, **kwargs)

    warn = warning

    def error(self, event, **kwargs):
        self._record('error', event, **kwargs)

    def exception(self, event, **kwargs):
        self._record('error', event, **kwargs)


@pytest.fixture(autouse=True)
def block_network(monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError('network access is forbidden')

    monkeypatch.setattr(socket.socket, 'connect', forbidden)
    monkeypatch.setattr(socket.socket, 'connect_ex', forbidden)
    monkeypatch.setattr(socket, 'create_connection', forbidden)
    monkeypatch.setattr(socket, 'getaddrinfo', forbidden)
    monkeypatch.setattr(socket, 'gethostbyname', forbidden)


def parse_memory(raw, context, entry_id):
    archive = EntryArchive(
        m_context=context,
        metadata=EntryMetadata(
            upload_id=UPLOAD_ID, entry_id=entry_id, entry_name='synthetic.archive.json'
        ),
    )
    parser = ArchiveParser()
    parser.parse_file('synthetic.archive.json', StringIO(json.dumps(raw)), archive)
    parser.validate_definitions(archive)
    return archive


def synthetic_entries():
    recipe = INLSpinCoatingRecipe(
        steps=[
            INLSpinCoatingStep(name='spin 1', speed=1000),
            INLHotplateAnnealingStep(name='bake 1'),
            INLHotplateAnnealingStep(name='bake 2'),
            INLSpinCoatingStep(name='spin 2', speed=2000),
            INLHotplateAnnealingStep(name='bake 3'),
            INLHotplateAnnealingStep(name='bake 4'),
        ],
        creates_new_thin_film=False,
    )
    recipe_raw = {'data': recipe.m_to_dict(with_root_def=True)}
    entry_raw = {
        'data': {
            'm_def': INLSpinCoating.m_def.qualified_name(),
            'recipe': {'reference': RECIPE_REFERENCE},
            'apply_recipe': True,
            'creates_new_thin_film': False,
        }
    }
    context = MemoryContext()
    recipe_archive = parse_memory(recipe_raw, context, RECIPE_ID)
    context.entries[RECIPE_ID] = recipe_archive
    solution_raw = {'data': Solution(name='synthetic solution').m_to_dict(with_root_def=True)}
    context.entries[SOLUTION_ID] = parse_memory(solution_raw, context, SOLUTION_ID)
    return context, recipe_raw, entry_raw, recipe_archive


def edit_fourth_step(raw):
    _apply_archive_change_to_dict(
        raw,
        ArchiveChange(
            action='upsert', path='data/steps/3/solution', new_value=deepcopy(SOLUTION)
        ),
    )


def normalize(archive):
    logger = RecordingLogger()
    normalize_all(archive, logger=logger)
    return logger.events


def assert_tasks_match_steps(archive):
    assert [task.name for task in archive.workflow2.tasks] == STEP_NAMES
    assert all(
        task.section is step
        for task, step in zip(archive.workflow2.tasks, archive.data.steps, strict=True)
    )
    assert [task.section.m_path() for task in archive.workflow2.tasks] == [
        f'/data/steps/{index}' for index in range(6)
    ]


@pytest.mark.parametrize(
    'materialized', [False, True], ids=['missing-steps', 'materialized-control']
)
@pytest.mark.parametrize('indexed_add', [False, True], ids=['list-upsert', 'indexed-add'])
def test_post_entry_edit_persists_synthetic_raw_and_requests_processing(
    monkeypatch, tmp_path, materialized, indexed_add
):
    """Exercise NOMAD's actual HTTP edit route with no external services."""
    context, recipe_raw, raw, _ = synthetic_entries()
    archive = parse_memory(raw, context, ENTRY_ID)
    assert not [event for event in normalize(archive) if event[0] == 'error']
    assert 'steps' not in raw['data']
    assert [type(step) for step in archive.data.steps] == STEP_TYPES
    steps = deepcopy(archive.data.m_to_dict()['steps'])
    if materialized:
        raw['data']['steps'] = deepcopy(steps)
    initial_raw = deepcopy(raw)
    original_recipe = deepcopy(recipe_raw)

    user = SimpleNamespace(user_id='synthetic-user', is_admin=False)
    mainfile = 'synthetic-dir/synthetic.archive.json'
    searches = []
    process_calls = []

    def fake_search(**kwargs):
        searches.append(kwargs)
        return SimpleNamespace(
            pagination=SimpleNamespace(total=1),
            data=[{
                'mainfile': mainfile,
                'upload_id': UPLOAD_ID,
                'writers': [{'user_id': user.user_id}],
                'writer_groups': [],
                'published': False,
            }],
        )

    def fake_raw_file(path, mode):
        assert (path, mode) == (mainfile, 'rt')
        return StringIO(json.dumps(initial_raw))

    def fake_process(path, directory, *, reprocess_settings):
        # Capture the route's temporary file while it exists; no worker is run.
        temp_file = Path(path)
        assert temp_file.is_relative_to(tmp_path)
        assert temp_file.name == 'synthetic.archive.json'
        process_calls.append(
            (json.loads(temp_file.read_text()), directory, reprocess_settings)
        )
        return SimpleNamespace(entry_id=ENTRY_ID)

    def fake_get_upload(upload_id):
        assert upload_id == UPLOAD_ID
        return upload

    def fake_server_context(selected_upload):
        assert selected_upload is upload
        return context

    def forbidden_group_lookup(*args, **kwargs):
        raise AssertionError('group database lookup is forbidden')

    upload = SimpleNamespace(put_file_and_process_local=fake_process)
    monkeypatch.setattr(entries, 'perform_search', fake_search)
    monkeypatch.setattr(entries.Upload, 'get', fake_get_upload)
    monkeypatch.setattr(entries.MongoUserGroup, 'get_ids_by_user_id', forbidden_group_lookup)
    monkeypatch.setattr(context, 'raw_file', fake_raw_file)
    monkeypatch.setattr(entries, 'ServerContext', fake_server_context)
    monkeypatch.setattr(entries.config.fs, 'tmp', str(tmp_path))

    # Register only the actual route, not the production app or its startup hooks.
    route = next(
        route for route in entries.router.routes
        if route.path == '/{entry_id}/edit' and 'POST' in route.methods
    )
    app = FastAPI()
    isolated_router = APIRouter()
    isolated_router.routes.append(route)
    app.include_router(isolated_router, prefix='/api/v1/entries')
    assert len(route.dependant.dependencies) == 1
    app.dependency_overrides[route.dependant.dependencies[0].call] = lambda: user
    change = {
        'action': 'upsert',
        'path': 'data/steps/3/solution',
        'new_value': deepcopy(SOLUTION),
    }
    if indexed_add:
        changes = [
            {'action': 'upsert', 'path': 'data/steps/3/solution/0', 'new_value': {}},
            {
                'action': 'upsert',
                'path': 'data/steps/3/solution/0/solution',
                'new_value': '../upload/archive/synthetic-solution#/data',
            },
        ]
        expected_solution = [{'solution': '../upload/archive/synthetic-solution#/data'}]
    else:
        changes = [change]
        expected_solution = deepcopy(SOLUTION)
    with TestClient(app) as client:
        response = client.post(
            f'/api/v1/entries/{ENTRY_ID}/edit', json={'changes': changes}
        )

    assert response.status_code == 200, response.text
    assert response.json()['entry_id'] == ENTRY_ID
    assert [item['path'] for item in response.json()['changes']] == [
        item['path'] for item in changes
    ]
    assert len(searches) == 1
    assert searches[0]['query'] == {'entry_id': ENTRY_ID}
    assert searches[0]['user_id'] == user.user_id
    assert searches[0]['owner'] == entries.Owner.all_
    assert len(process_calls) == 1
    persisted_raw, directory, settings = process_calls[0]
    assert directory == 'synthetic-dir'
    assert settings.index_individual_entries is True
    assert settings.reprocess_existing_entries is True
    expected_raw = deepcopy(initial_raw)
    if materialized:
        expected_raw['data']['steps'][3]['solution'] = expected_solution
    else:
        expected_raw['data']['steps'] = [None, None, None, {'solution': expected_solution}]
    assert persisted_raw == expected_raw
    assert raw == initial_raw
    assert recipe_raw == original_recipe

    # This is a separate in-memory processing check, not a real worker run.
    processed = parse_memory(persisted_raw, context, ENTRY_ID)
    errors = [event for event in normalize(processed) if event[0] == 'error']
    if materialized:
        assert not errors
        assert [type(step) for step in processed.data.steps] == STEP_TYPES
        assert_tasks_match_steps(processed)
        processed.metadata.apply_archive_metadata(processed)
    else:
        assert len(errors) == 1
        assert isinstance(errors[0][2]['exc_info'], AttributeError)
        with pytest.raises(AttributeError, match="'NoneType' object has no attribute 'm_traverse'"):
            processed.metadata.apply_archive_metadata(processed)


def test_disposable_full_processing_reproduction_and_materialized_control():
    context, recipe_raw, raw, recipe_archive = synthetic_entries()
    original_recipe = deepcopy(recipe_raw)
    original_raw = deepcopy(raw)
    archive = parse_memory(raw, context, ENTRY_ID)
    events = normalize(archive)

    assert raw == original_raw
    assert 'steps' not in raw['data']
    assert not [event for event in events if event[0] == 'error']
    assert [type(step) for step in archive.data.steps] == STEP_TYPES
    assert [step.name for step in archive.data.steps] == STEP_NAMES
    assert [archive.data.steps[index].speed.magnitude for index in (0, 3)] == [
        1000.0,
        2000.0,
    ]
    assert archive.data.apply_recipe is False
    assert context.loads == [(RECIPE_ID, UPLOAD_ID, context.installation_url)]
    # Activity builds its workflow before the plugin applies the recipe.
    assert len(archive.workflow2.tasks) == 0
    list(archive.m_traverse())

    materialized_steps = deepcopy(archive.data.m_to_dict()['steps'])
    assert materialized_steps == original_recipe['data']['steps']
    # A second normalization of the same in-memory archive sees the copied steps.
    events = normalize(archive)
    assert not [event for event in events if event[0] == 'error']
    assert_tasks_match_steps(archive)
    assert archive.data.m_to_dict()['steps'] == materialized_steps

    sparse_raw = deepcopy(raw)
    edit_fourth_step(sparse_raw)
    assert sparse_raw['data']['steps'] == [None, None, None, {'solution': SOLUTION}]
    sparse = parse_memory(sparse_raw, context, ENTRY_ID)
    assert sparse.data.m_to_dict()['steps'] == sparse_raw['data']['steps']
    events = normalize(sparse)
    errors = [event for event in events if event[0] == 'error']
    assert len(errors) == 1
    assert errors[0][1] == 'could not normalize section'
    assert errors[0][2]['section'] == 'INLSpinCoating'
    assert isinstance(errors[0][2]['exc_info'], AttributeError)
    assert str(errors[0][2]['exc_info']) == "'NoneType' object has no attribute 'to_task'"
    assert len(sparse.data.steps) == 4
    assert sparse.data.steps[:3] == [None, None, None]
    assert sparse.data.m_to_dict()['steps'] == sparse_raw['data']['steps']
    assert sparse.data.apply_recipe is True
    assert len(sparse.workflow2.tasks) == 0
    # The interface returns and logs completion after the section error is caught.
    assert sum(
        event == 'ran normalizer' and details.get('normalizer') == 'NormalizerInterface'
        for _, event, details in events
    ) == 2
    with pytest.raises(AttributeError, match="'NoneType' object has no attribute 'm_traverse'"):
        list(sparse.m_traverse())
    with pytest.raises(AttributeError, match="'NoneType' object has no attribute 'm_traverse'"):
        sparse.metadata.apply_archive_metadata(sparse)

    control_raw = deepcopy(raw)
    control_raw['data']['steps'] = deepcopy(materialized_steps)
    edit_fourth_step(control_raw)
    expected_steps = deepcopy(materialized_steps)
    expected_steps[3]['solution'] = SOLUTION
    assert control_raw['data']['steps'] == expected_steps
    control = parse_memory(control_raw, context, ENTRY_ID)
    events = normalize(control)
    assert not [event for event in events if event[0] == 'error']
    assert [type(step) for step in control.data.steps] == STEP_TYPES
    assert control.data.m_to_dict()['steps'] == expected_steps
    assert control.data.apply_recipe is False
    assert_tasks_match_steps(control)
    list(control.m_traverse())
    control.metadata.apply_archive_metadata(control)
    assert 'data.steps.solution.solution_volume' in control.metadata.quantities
    assert control_raw['data']['steps'] == expected_steps
    assert raw == original_raw
    assert context.loads == [(RECIPE_ID, UPLOAD_ID, context.installation_url)]
    assert recipe_raw == original_recipe
    assert recipe_archive.data.m_to_dict(with_root_def=True) == original_recipe['data']