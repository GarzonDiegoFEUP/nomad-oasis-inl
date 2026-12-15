#!/usr/bin/env python3
"""Reject sparse indexed subsection upserts in the NOMAD 2.0.1 edit API.

Temporary distribution workaround: only the exact reviewed upstream source is
accepted. The same guard also recognizes its own exact patched output.
"""

from hashlib import sha256
from importlib.metadata import distribution


VERSION = '2.0.1'
SOURCE_SHA256 = '9532a3a31cbbae47e87378e0e0fda2efa984c2885b308e17048944f023c6aa2d'

NESTED_OLD = """            # Navigate into the repeated sub-section list in the raw dict.
            sub_list: list = current_data.setdefault(property_name, [])
            if len(sub_list) <= sub_section_index:
"""
NESTED_NEW = """            # Navigate into the repeated sub-section list in the raw dict.
            # A nested edit must not fabricate a missing subsection: the GUI may
            # be editing a normalized step that is absent from the raw archive.
            raw_subsections = current_data.get(property_name, [])
            if create_missing and (
                sub_section_index >= len(raw_subsections)
                or raw_subsections[sub_section_index] is None
            ):
                raise HTTPException(
                    status.HTTP_400_BAD_REQUEST,
                    detail=f'Invalid archive change path "{path}". Subsection index {sub_section_index} is missing from raw data; create the subsection before editing its fields.',
                )
            sub_list: list = current_data.setdefault(property_name, [])
            if len(sub_list) <= sub_section_index:
"""

TERMINAL_OLD = """    if item_index is not None:
        sub_list = parent_data.setdefault(definition.name, [])
        if len(sub_list) <= item_index:
"""
TERMINAL_NEW = """    if item_index is not None:
        # Indexed quantities retain their existing padding behavior.
        if isinstance(definition, metainfo.SubSection) and item_index > len(
            parent_data.get(definition.name, [])
        ):
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST,
                detail=f'Invalid archive change path "{change.path}". Subsection index {item_index} would create a gap.',
            )
        sub_list = parent_data.setdefault(definition.name, [])
        if len(sub_list) <= item_index:
"""

REPLACEMENTS = ((NESTED_OLD, NESTED_NEW), (TERMINAL_OLD, TERMINAL_NEW))


def patch_source(source: str, version: str) -> str:
    if version != VERSION:
        raise RuntimeError(f'Unsupported nomad-lab version {version!r}; expected {VERSION}')

    def digest(text: str) -> str:
        return sha256(text.encode('utf-8')).hexdigest()

    if digest(source) == SOURCE_SHA256:
        result = source
        for old, new in REPLACEMENTS:
            if result.count(old) != 1 or new in result:
                raise RuntimeError('Unexpected archive edit source; patch needs review')
            result = result.replace(old, new, 1)
        compile(result, 'entries.py', 'exec')
        return result

    # Reverse all exact changes before accepting an already-patched source.
    original = source
    for old, new in REPLACEMENTS:
        if original.count(new) != 1:
            raise RuntimeError('Unexpected archive edit source; patch needs review')
        original = original.replace(new, old, 1)
    if digest(original) != SOURCE_SHA256:
        raise RuntimeError('Unexpected archive edit source; patch needs review')
    return source


def main() -> None:
    package = distribution('nomad-lab')
    path = package.locate_file('nomad/app/v1/routers/entries.py')
    source = path.read_text(encoding='utf-8')
    patched = patch_source(source, package.version)
    if patched != source:
        path.write_text(patched, encoding='utf-8')
        print(f'Patched {path}')
    else:
        print(f'Patch already applied: {path}')


if __name__ == '__main__':
    main()