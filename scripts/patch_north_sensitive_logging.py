#!/usr/bin/env python3
"""Remove credential-bearing logs from the standalone NORTH 2.0.1 hub.

Fail the build if upstream changes the expected logging sites. This patch does
not alter authentication, token forwarding, or authorization behavior.
"""

import ast
from pathlib import Path


def patch_source(source: str) -> str:
    tree = ast.parse(source)
    expected = {"auth_state_hook": 1, "_pre_spawn_hook": 1, "user_redirect_hook": 5}
    counts = dict.fromkeys(expected, 0)
    replacements = []

    for function in ast.walk(tree):
        if not isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if function.name not in expected:
            continue
        for node in ast.walk(function):
            if not isinstance(node, ast.Expr) or not isinstance(node.value, ast.Call):
                continue
            call = node.value
            if not isinstance(call.func, ast.Attribute) or call.func.attr != "info":
                continue
            expression = ast.get_source_segment(source, node) or ""
            # user_options may contain credentials, and redirect paths and query
            # parameters may themselves contain tokens. Do not log either.
            if function.name != "user_redirect_hook" and not (
                "access_token" in expression or "user_options" in expression
            ):
                continue
            counts[function.name] += 1
            replacements.append(node)

    if counts != expected:
        raise RuntimeError(f"Unexpected NORTH logging sites: {counts}; expected {expected}")

    lines = source.splitlines(keepends=True)
    for node in sorted(replacements, key=lambda item: (item.lineno, item.col_offset), reverse=True):
        assert node.end_lineno is not None and node.end_col_offset is not None
        start, end = node.lineno - 1, node.end_lineno - 1
        lines[start:end + 1] = [
            lines[start][:node.col_offset] + "pass  # Sensitive log removed" + lines[end][node.end_col_offset:]
        ]
    result = "".join(lines)
    compile(result, "jupyterhub_config.py", "exec")
    return result


if __name__ == "__main__":
    path = Path("/srv/jupyterhub/jupyterhub_config.py")
    path.write_text(patch_source(path.read_text(encoding="utf-8")), encoding="utf-8")
    print("Removed credential-bearing NORTH log statements")