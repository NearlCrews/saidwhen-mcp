"""The bundled agent skill must stay loadable and match the MCP tool surface."""

from __future__ import annotations

import asyncio
import json
import re

from saidwhen import mcp_server
from saidwhen.store import message_types
from tests._helpers import ROOT

SKILL = ROOT / "skills" / "apple" / "saidwhen" / "SKILL.md"
# Some hosts expose MCP tools as ``<server>__<tool>``, and model providers cap
# the full name.
PREFIXED_TOOL_NAME_MAX = 64
SERVER_NAME = "saidwhen"


def _frontmatter() -> tuple[dict[str, str], str]:
    text = SKILL.read_text(encoding="utf-8")
    match = re.match(r"\A---\n(.*?)\n---\n(.*)\Z", text, re.DOTALL)
    assert match, "SKILL.md must start with a YAML frontmatter block"
    fields: dict[str, str] = {}
    for line in match.group(1).splitlines():
        key, sep, value = line.partition(":")
        assert sep, f"frontmatter lines must be single-line key: value pairs: {line!r}"
        fields[key.strip()] = value.strip()
    return fields, match.group(2)


def _registered_tools() -> set[str]:
    return {tool.name for tool in asyncio.run(mcp_server.mcp.list_tools())}


def test_skill_frontmatter_is_valid_and_carries_the_host_hint():
    fields, _body = _frontmatter()
    assert fields["name"] == SKILL.parent.name == SERVER_NAME
    assert re.fullmatch(r"[a-z0-9-]+", fields["name"])
    # Hosts show the description in every prompt; keep it one short line.
    assert 0 < len(fields["description"]) < 160
    # Optional, host-namespaced gating hint; other hosts ignore it.
    metadata = json.loads(fields["metadata"])["openclaw"]
    assert metadata["os"] == ["darwin"]
    assert metadata["requires"]["config"] == [f"mcp.servers.{SERVER_NAME}"]


def test_skill_documents_every_current_tool_and_no_unknown_tool():
    _fields, body = _frontmatter()
    registered = _registered_tools()
    mentioned = set(re.findall(r"`([a-z_]+)`", body))
    assert registered <= mentioned
    for name in re.findall(r"saidwhen__([a-z_]+)", body):
        assert name in registered


def test_prefixed_tool_names_fit_provider_limit():
    for name in _registered_tools():
        assert len(f"{SERVER_NAME}__{name}") <= PREFIXED_TOOL_NAME_MAX


def test_skill_field_and_code_literals_exist_in_the_server():
    _fields, body = _frontmatter()
    source = "\n".join(
        (ROOT / "src" / "saidwhen" / name).read_text(encoding="utf-8")
        for name in ("mcp_server.py", "search.py", "store/contacts.py")
    )
    literals = set(re.findall(r"`([a-z]+(?:_[a-z]+)+)`", body)) - _registered_tools()
    literals -= {SERVER_NAME}
    assert literals, "expected the skill to name result fields and error codes"
    for literal in sorted(literals):
        assert re.search(rf"\b{literal}\b", source), f"{literal} is not produced by the server"


def test_skill_attachment_markers_match_sync_markers():
    _fields, body = _frontmatter()
    markers = set(re.findall(r"`(\[[a-z]+\])`", body))
    produced = {
        message_types.attachment_marker(mime)
        for mime in ("image/jpeg", "video/mp4", "audio/mpeg", "")
    }
    assert markers
    assert markers <= produced


def test_documented_include_list_matches_registered_tools():
    text = (ROOT / "README.md").read_text(encoding="utf-8")
    match = re.search(r"--include '([^']+)'", text)
    assert match, "README.md is missing the example --include list"
    assert set(match.group(1).split(",")) == _registered_tools()
