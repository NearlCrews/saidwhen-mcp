"""Documentation/configuration consistency regressions."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

from tests._helpers import ROOT

CURRENT_DOCS = (
    ROOT / "README.md",
    ROOT / "AGENTS.md",
    ROOT / "CHANGELOG.md",
    ROOT / "CODE_OF_CONDUCT.md",
    ROOT / "CONTRIBUTING.md",
    ROOT / "SECURITY.md",
    ROOT / "SUPPORT.md",
    ROOT / ".github" / "PULL_REQUEST_TEMPLATE.md",
    ROOT / "skills" / "apple" / "saidwhen" / "SKILL.md",
    ROOT / "skills" / "apple" / "saidwhen" / "references" / "conversation-analysis.md",
    ROOT / "docs" / "architecture.md",
    ROOT / "docs" / "host-setup.md",
    ROOT / "docs" / "operations.md",
    ROOT / "docs" / "verification.md",
    ROOT / "docs" / "llm-safety.md",
    ROOT / "docs" / "search.md",
    ROOT / "docs" / "actions.md",
    ROOT / "docs" / "google.md",
)
HISTORICAL_DOCS = tuple((ROOT / "docs" / "decisions").rglob("*.md"))


_FENCE = re.compile(r"(?ms)^[ \t]*```.*?^[ \t]*```[ \t]*$")
_INLINE_LINK = re.compile(r"(?<!!)\[[^\]]+\]\(\s*([^)\s]+)[^)]*\)")
_REFERENCE_LINK = re.compile(r"(?m)^\[[^\]]+\]:[ \t]*(\S+)")
_HEADING = re.compile(r"(?m)^#{1,6}[ \t]+(.+?)[ \t]*$")


def _prose(path: Path) -> str:
    """Return a document without its fenced code blocks, which hold no links or headings."""
    return _FENCE.sub("", path.read_text(encoding="utf-8"))


def _heading_anchors(path: Path) -> set[str]:
    """Return the anchors GitHub generates for a document's headings.

    A heading becomes its text in lower case with punctuation dropped and
    each space turned into a hyphen; a repeated heading gets ``-1``, ``-2``.
    """
    anchors: set[str] = set()
    seen: dict[str, int] = {}
    for heading in _HEADING.findall(_prose(path)):
        text = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", heading)
        slug = re.sub(r"[^\w\- ]", "", text.lower()).replace(" ", "-")
        repeats = seen.get(slug, 0)
        seen[slug] = repeats + 1
        anchors.add(f"{slug}-{repeats}" if repeats else slug)
    return anchors


def _broken_links(path: Path) -> list[str]:
    """Return the local link targets of ``path`` whose file or heading does not exist."""
    prose = _prose(path)
    broken: list[str] = []
    for raw_target in (*_INLINE_LINK.findall(prose), *_REFERENCE_LINK.findall(prose)):
        if "://" in raw_target or raw_target.startswith("mailto:"):
            continue
        target, _, anchor = raw_target.partition("#")
        linked = (path.parent / target).resolve() if target else path
        checks_heading = bool(anchor) and linked.suffix == ".md"
        if not linked.exists() or (checks_heading and anchor not in _heading_anchors(linked)):
            broken.append(raw_target)
    return broken


def test_local_markdown_links_resolve():
    broken = [
        (str(path.relative_to(ROOT)), target)
        for path in (*CURRENT_DOCS, *HISTORICAL_DOCS)
        for target in _broken_links(path)
    ]

    assert broken == []


def test_link_check_reports_a_missing_file_and_a_missing_heading(tmp_path):
    target = tmp_path / "target.md"
    target.write_text(
        "# Guide\n\n## Full Disk Access: the `sync` job\n\n## Notes\n\n## Notes\n\n"
        "```text\n## Not a heading\n```\n",
        encoding="utf-8",
    )
    source = tmp_path / "source.md"
    source.write_text(
        "[ok](target.md) [ok](target.md#full-disk-access-the-sync-job) "
        "[ok](target.md#notes-1) [ok](#local) [web](https://example.com/#x)\n"
        "[gone](missing.md) [bad](target.md#not-a-heading) [bad](#absent)\n"
        "[ref]: target.md#guide\n[badref]: target.md#nowhere\n\n## Local\n",
        encoding="utf-8",
    )

    assert _broken_links(source) == [
        "missing.md",
        "target.md#not-a-heading",
        "#absent",
        "target.md#nowhere",
    ]


def test_all_tracked_markdown_files_are_classified():
    git = shutil.which("git")
    if git is None or not (ROOT / ".git").exists():
        return
    tracked = subprocess.run(
        [git, "ls-files", "*.md"],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
        timeout=10,
    ).stdout.splitlines()
    classified = {path.relative_to(ROOT).as_posix() for path in (*CURRENT_DOCS, *HISTORICAL_DOCS)}
    assert set(tracked) == classified


def test_public_config_variables_are_present_in_env_example():
    source = (ROOT / "src" / "saidwhen" / "config.py").read_text(encoding="utf-8")
    google_source = (ROOT / "src" / "saidwhen" / "integrations" / "google_api.py").read_text(
        encoding="utf-8"
    )
    pattern = re.compile(
        r"(?:os\.getenv|os\.environ\.get|_parse_bool|_parse_int|_parse_float|"
        r"_int_in_range|_float_in_range|_env_text|_bounded_env_text|_model_id|_region_code|_choice|"
        r"_optional_secret)"
        r'\(\s*"([A-Z][A-Z0-9_]+)"'
    )
    # Test-only/system settings are intentionally not advertised as
    # user-tunable configuration; OPENROUTER_API_KEY is read only to warn
    # that it is ignored.
    internal = {"HOME", "IMSG_SCHEDULED_RUN", "IMSG_SKIP_DOTENV", "OPENROUTER_API_KEY", "TZ"}
    public_variables = (
        set(pattern.findall(source)) | set(pattern.findall(google_source))
    ) - internal

    example = (ROOT / ".env.example").read_text(encoding="utf-8")
    documented = set(
        re.findall(
            r"(?m)^[# ]*([A-Z][A-Z0-9_]+)=",
            example,
        )
    )
    active = dict(re.findall(r"(?m)^([A-Z][A-Z0-9_]+)=(.*)$", example))

    assert public_variables == documented
    assert active == {
        "IMSG_ENABLE_SEMANTIC_INDEX": "0",
        "IMSG_SHOW_MESSAGE_CONTENT": "0",
        "IMSG_ACTIONS_ENABLED": "0",
    }


def _env_example_defaults() -> dict[str, str]:
    """Return the commented settings that ``.env.example`` presents as defaults."""
    defaults: dict[str, str] = {}
    is_example = False
    for line in (ROOT / ".env.example").read_text(encoding="utf-8").splitlines():
        setting = re.fullmatch(r"# ([A-Z][A-Z0-9_]+)=(.*)", line)
        if setting is None:
            is_example = line.endswith("Example:")
        elif not is_example:
            defaults[setting[1]] = setting[2]
    return defaults


def _config_values(settings: dict[str, str]) -> dict[str, str]:
    """Return every public constant of a fresh ``config`` import under ``settings``."""
    script = (
        "import json; from saidwhen import config;"
        "print(json.dumps({name: repr(value) for name, value in vars(config).items()"
        " if name.isupper() and not name.startswith('_')}))"
    )
    result = subprocess.run(
        [sys.executable, "-c", script],
        env={
            "HOME": "/nonexistent-test-home",
            "PYTHONPATH": str(ROOT / "src"),
            "IMSG_SKIP_DOTENV": "1",
            # Set-valued constants print in the same order in both processes.
            "PYTHONHASHSEED": "0",
            "TZ": "UTC",
            **settings,
        },
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    assert result.stderr == ""
    return json.loads(result.stdout)


def test_env_example_shows_the_built_in_defaults():
    defaults = _env_example_defaults()
    assert "IMSG_DATA_DIR" in defaults
    assert "IMSG_CALENDAR_ID" not in defaults

    assert _config_values(defaults) == _config_values({})


def test_historical_docs_do_not_offer_obsolete_executable_guidance():
    combined = "\n".join(path.read_text(encoding="utf-8") for path in HISTORICAL_DOCS)

    assert "Historical" in combined
    assert "gog calendar create" not in combined
    assert "gpt-4o-mini" not in combined
    assert "Dry-run scanner over the last 24h of real messages" not in combined
    assert "action_scanner.py:" not in combined


_COMMAND = r"saidwhen-(?:sync|search|mcp|actions|google)"
_INLINE_CODE = re.compile(r"`([^`]+)`")
# A command line that starts with a project command in any form but ``.venv/bin/<command>``.
_BARE_COMMAND = re.compile(rf"^(?!\.venv/bin/{_COMMAND}(?:\s|$))(?:\S*/)?{_COMMAND}(?=\s|$)")
# A module run as a script, alone or as the argument of an MCP host entry.
_SCRIPT_INVOCATION = re.compile(
    r"\bpython3?\s+\S*\b(?:sync|search|mcp_server|action_scanner|scanner|google_api)\.py\b"
    r"|(?:--arg\s+|\"args\":\s*\[\s*\")\S*\.py\b"
)
_HOST_COMMAND = re.compile(r"(?:\"command\":\s*\"|--command\s+)([^\"\s]+)")
_HOST_COMMAND_PATH = re.compile(rf"/\.venv/bin/{_COMMAND}$")


def _misstated_commands(text: str) -> list[str]:
    """Return the command lines of ``text`` that do not run an installed project command.

    A command line is a line of a fenced block or an inline code span. It
    is reported when it starts with a ``saidwhen-*`` command not written as
    ``.venv/bin/saidwhen-…``, runs a module as a script, or gives an MCP host
    a command other than the virtual environment's ``saidwhen-*`` command.
    """
    fenced = [line.strip() for block in _FENCE.findall(text) for line in block.splitlines()]
    inline = [" ".join(span.split()) for span in _INLINE_CODE.findall(_FENCE.sub("", text))]
    return [
        line
        for line in (*fenced, *inline)
        if _BARE_COMMAND.search(line)
        or _SCRIPT_INVOCATION.search(line)
        or any(not _HOST_COMMAND_PATH.search(path) for path in _HOST_COMMAND.findall(line))
    ]


def test_readme_runs_project_commands_from_the_virtualenv():
    readme = (ROOT / "README.md").read_text(encoding="utf-8")

    assert _misstated_commands(readme) == []
    assert ".venv/bin/saidwhen-sync" in readme
    assert "/.venv/bin/saidwhen-mcp" in readme


def test_current_docs_do_not_run_modules_as_scripts():
    stale = [
        (str(path.relative_to(ROOT)), match.group(0))
        for path in CURRENT_DOCS
        for match in _SCRIPT_INVOCATION.finditer(path.read_text(encoding="utf-8"))
    ]

    assert stale == []


def test_command_check_reports_bare_commands_and_script_invocations():
    accepted = (
        "Run `.venv/bin/saidwhen-sync --full`; the log is `saidwhen-sync.log`.\n"
        "The LaunchAgent label is `local.saidwhen-sync`.\n"
        "It installs the `saidwhen-*` commands, and `./setup.sh` prints the entry.\n"
        "```bash\n"
        "cd saidwhen-mcp\n"
        ".venv/bin/saidwhen-search --stats\n"
        "  .venv/bin/saidwhen-google login --service all\n"
        ".venv/bin/python -m pytest\n"
        "host mcp add saidwhen --command /SOME/PATH/saidwhen-mcp/.venv/bin/saidwhen-mcp\n"
        '"command": "/SOME/PATH/saidwhen-mcp/.venv/bin/saidwhen-mcp",\n'
        "```\n"
    )
    rejected = [
        "saidwhen-sync --full",
        "bin/saidwhen-search --stats",
        "saidwhen-mcp",
        ".venv/bin/python sync.py",
        "python3 src/saidwhen/actions/scanner.py --live",
        "--command /SOME/PATH/.venv/bin/python",
        "--arg /SOME/PATH/mcp_server.py",
        '"command": "saidwhen-mcp",',
        '"args": ["/SOME/PATH/mcp_server.py"],',
    ]
    fenced = "```bash\n" + "\n".join(rejected) + "\n```\n"
    inline = "Then run `saidwhen-sync --full` or `python sync.py`.\n"

    assert _misstated_commands(accepted) == []
    assert _misstated_commands(fenced) == rejected
    assert _misstated_commands(inline) == ["saidwhen-sync --full", "python sync.py"]


def test_documented_entry_scripts_are_executable() -> None:
    """``./setup.sh`` and the LaunchAgent runners are run directly, so keep them 0755."""
    for relative in (
        "setup.sh",
        "scripts/scheduler.sh",
        "scripts/saidwhen-sync-runner.sh",
        "scripts/saidwhen-actions-runner.sh",
    ):
        assert os.access(ROOT / relative, os.X_OK), f"{relative} lost its executable bit"
