"""Every monkeypatch on an action module must target the namespace its callers use.

``saidwhen.actions.scanner`` re-exports names that live in its sibling modules
(``extraction``, ``ledger``, ``delivery``, ``plan_changes``, ``text``); tests
import them as ``action_scanner``, ``action_extraction``, and so on. Patching
a re-exported alias is silent and dead when the live call resolves the name
from another module's globals. This test parses every
``monkeypatch.setattr(<module>, "<name>", ...)`` in the suite and requires
that the patched module's own code references ``<name>`` as a global.
"""

from __future__ import annotations

import ast
import importlib
import re
import sys
import types
from pathlib import Path

import pytest

TESTS = Path(__file__).resolve().parent
# The name each test module binds an action module to, and the module itself.
ACTION_MODULES = {
    "action_backlog": "saidwhen.actions.backlog",
    "action_scanner": "saidwhen.actions.scanner",
    "action_extraction": "saidwhen.actions.extraction",
    "action_ledger": "saidwhen.actions.ledger",
    "action_delivery": "saidwhen.actions.delivery",
    "action_duplicates": "saidwhen.actions.duplicates",
    "action_plan_changes": "saidwhen.actions.plan_changes",
    "action_text": "saidwhen.actions.text",
}
_PATCH = re.compile(
    r"monkeypatch\.setattr\(\s*(?P<module>action_[a-z_]+)\s*,\s*[\"'](?P<name>[A-Za-z_][A-Za-z_0-9]*)[\"']",
    re.MULTILINE,
)


def _patch_targets() -> list[tuple[str, str, str]]:
    return [
        (path.name, match.group("module"), match.group("name"))
        for path in sorted(TESTS.glob("test_*.py"))
        for match in _PATCH.finditer(path.read_text(encoding="utf-8"))
    ]


def _global_names(module: types.ModuleType) -> set[str]:
    """Names any code object in ``module`` (including nested ones) loads as globals."""
    source = Path(module.__file__ or "").read_text(encoding="utf-8")
    tree = ast.parse(source)
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
            found.add(node.id)
        elif isinstance(node, ast.Attribute):
            found.add(ast.unparse(node).split(".", 1)[0])
    return found


@pytest.mark.parametrize(
    ("test_file", "module_name", "name"),
    _patch_targets(),
    ids=str,
)
def test_patch_target_is_resolved_by_the_patched_module(test_file, module_name, name):
    module = importlib.import_module(ACTION_MODULES[module_name])
    assert hasattr(module, name), f"{test_file}: {module_name}.{name} does not exist"
    owner = getattr(getattr(module, name), "__module__", module_name)
    # A re-exported alias is a dead patch target unless this module's own
    # code loads the name; a locally defined name is referenced by definition
    # only if something here calls or reads it.
    assert name in _global_names(module), (
        f"{test_file} patches {module_name}.{name}, but no code in {module_name} "
        f"references it; patch {owner} instead"
    )


def test_every_action_module_is_imported_by_scanner():
    importlib.import_module(ACTION_MODULES["action_scanner"])
    assert all(module in sys.modules for module in ACTION_MODULES.values())
