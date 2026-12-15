"""Characterize recipe-derived step edits without an Oasis or real uploads.

These tests reproduce a possible mechanism, not the original GUI request. They
must be updated when the edit and recipe persistence behavior is fixed.
"""

from copy import deepcopy

import pytest
from nomad.app.v1.routers.entries import ArchiveChange, _apply_archive_change_to_dict
from nomad.datamodel import EntryArchive
from nomad_inl_base.schema_packages.wet_deposition import (
    INLHotplateAnnealingStep,
    INLSpinCoating,
    INLSpinCoatingRecipe,
    INLSpinCoatingStep,
)


def _recipe_steps():
    recipe = INLSpinCoatingRecipe(
        steps=[
            INLSpinCoatingStep(speed=1000),
            INLHotplateAnnealingStep(),
            INLHotplateAnnealingStep(),
            INLSpinCoatingStep(speed=2000),
            INLHotplateAnnealingStep(),
            INLHotplateAnnealingStep(),
        ]
    )
    archive = EntryArchive()
    entry = INLSpinCoating()
    entry._apply_recipe(recipe, archive, None)
    return entry.m_to_dict()['steps']


def _solution_edit(raw):
    _apply_archive_change_to_dict(
        raw,
        ArchiveChange(
            action='upsert',
            path='data/steps/3/solution',
            new_value=[{'solution_volume': 0.075}],
        ),
    )


def test_missing_raw_steps_reproduce_sparse_edit():
    # Recipe steps may exist in the normalized archive while the raw file has
    # none. This is a characterization of the current backend behavior, not
    # an endorsement of allowing sparse subsection lists.
    raw = {'data': {'m_def': INLSpinCoating.m_def.qualified_name()}}
    _solution_edit(raw)

    assert raw['data']['steps'] == [
        None,
        None,
        None,
        {'solution': [{'solution_volume': 0.075}]},
    ]


def test_sparse_edit_is_repaired_by_fixed_recipe_application():
    raw = {'data': {'m_def': INLSpinCoating.m_def.qualified_name()}}
    _solution_edit(raw)
    archive = EntryArchive.m_from_dict(raw)
    recipe = INLSpinCoatingRecipe(
        steps=[
            INLSpinCoatingStep(speed=1000),
            INLHotplateAnnealingStep(),
            INLHotplateAnnealingStep(),
            INLSpinCoatingStep(speed=2000),
            INLHotplateAnnealingStep(),
            INLHotplateAnnealingStep(),
        ]
    )

    archive.data._apply_recipe(recipe, archive, None)
    assert len(archive.data.steps) == 6
    assert isinstance(archive.data.steps[3], INLSpinCoatingStep)
    assert archive.data.steps[3].speed.magnitude == 2000.0
    assert archive.data.steps[3].solution[0].solution_volume.magnitude == 0.075
    list(archive.m_traverse())


def test_edit_of_materialized_recipe_steps_preserves_steps_and_traversal():
    steps = _recipe_steps()
    raw = {
        'data': {
            'm_def': INLSpinCoating.m_def.qualified_name(),
            'steps': deepcopy(steps),
        }
    }
    _solution_edit(raw)

    edited = raw['data']['steps']
    assert len(edited) == len(steps) == 6
    assert edited[:3] == steps[:3]
    assert edited[4:] == steps[4:]
    assert edited[3]['m_def'] == steps[3]['m_def']
    assert edited[3]['speed'] == steps[3]['speed']
    assert edited[3]['solution'] == [{'solution_volume': 0.075}]

    archive = EntryArchive.m_from_dict(raw)
    assert len(archive.data.steps) == 6
    assert isinstance(archive.data.steps[3], INLSpinCoatingStep)
    list(archive.m_traverse())