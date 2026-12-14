# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Mykhailo Zvir
"""The Claude Code plugin is text, so test it as a contract: every command, subcommand and MCP tool
a skill, agent or hook names must exist, and the manifests must point at real files."""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from codebrief import mcp_server
from codebrief.cli import build_parser

ROOT = Path(__file__).resolve().parents[1]
PLUGIN = ROOT / "plugin"
TOOLS = {"symbol", "neighbors", "impact", "context"}


def _frontmatter(path: Path) -> tuple[dict[str, str], str]:
    text = path.read_text(encoding="utf-8")
    assert text.startswith("---\n"), f"{path} has no frontmatter"
    head, body = text[4:].split("\n---\n", 1)
    meta = {}
    for line in head.splitlines():
        key, _, value = line.partition(":")
        meta[key.strip()] = value.strip()
    return meta, body


def _subcommands() -> set[str]:
    sub = next(a for a in build_parser()._actions if a.dest == "cmd")
    return set(sub.choices)  # type: ignore[arg-type]


SKILLS = sorted((PLUGIN / "skills").glob("*/SKILL.md"))
AGENTS = sorted((PLUGIN / "agents").glob("*.md"))


def test_manifest_points_at_real_files() -> None:
    manifest = json.loads((PLUGIN / ".claude-plugin" / "plugin.json").read_text(encoding="utf-8"))
    assert manifest["name"] == "codebrief"
    assert re.fullmatch(r"\d+\.\d+\.\d+", manifest["version"])
    for key in ("mcpServers", "hooks"):
        assert (PLUGIN / manifest[key]).is_file(), key
    market = json.loads((ROOT / ".claude-plugin" / "marketplace.json").read_text(encoding="utf-8"))
    assert [p["source"] for p in market["plugins"]] == ["./plugin"]


def test_mcp_config_starts_the_cli_server() -> None:
    cfg = json.loads((PLUGIN / ".mcp.json").read_text(encoding="utf-8"))
    entry = cfg["mcpServers"]["codebrief"]
    assert entry["command"] == "codebrief" and entry["args"][0] in _subcommands()


def test_hooks_call_existing_subcommands_and_never_block() -> None:
    cfg = json.loads((PLUGIN / "hooks" / "hooks.json").read_text(encoding="utf-8"))["hooks"]
    assert set(cfg) == {"SessionStart", "PreToolUse"}
    assert cfg["PreToolUse"][0]["matcher"] == "Grep|Glob|Read"
    for groups in cfg.values():
        for group in groups:
            for h in group["hooks"]:
                calls = re.findall(r"codebrief (hook) ([a-z-]+)", h["command"])
                assert len(calls) == 1, h["command"]
                build_parser().parse_args(list(calls[0]))  # raises SystemExit on an unknown event
                assert h["timeout"] <= 60 and "permissionDecision" not in h["command"]


def _hook_commands() -> dict[str, str]:
    cfg = json.loads((PLUGIN / "hooks" / "hooks.json").read_text(encoding="utf-8"))["hooks"]
    return {event: groups[0]["hooks"][0]["command"] for event, groups in cfg.items()}


BASH = shutil.which("bash")


@pytest.mark.skipif(BASH is None, reason="Claude Code runs hook commands with a POSIX shell; none here")
def test_hook_commands_without_codebrief_on_path(tmp_path: Path) -> None:
    """Plugin installed, package not: SessionStart says so once (valid hook JSON), PreToolUse stays silent; both exit 0."""
    assert BASH is not None
    env = {"PATH": str(tmp_path), "HOME": str(tmp_path)}  # a PATH with no codebrief on it
    cmds = _hook_commands()
    start = subprocess.run([BASH, "-c", cmds["SessionStart"]], input="{}", env=env, capture_output=True, text=True, timeout=30)
    assert start.returncode == 0, start.stderr
    ctx = json.loads(start.stdout)["hookSpecificOutput"]
    assert ctx["hookEventName"] == "SessionStart" and "not on PATH" in ctx["additionalContext"]
    pre = subprocess.run([BASH, "-c", cmds["PreToolUse"]], input="{}", env=env, capture_output=True, text=True, timeout=30)
    assert pre.returncode == 0 and pre.stdout == ""


@pytest.mark.skipif(BASH is None, reason="Claude Code runs hook commands with a POSIX shell; none here")
def test_hook_commands_call_codebrief_when_present(tmp_path: Path) -> None:
    assert BASH is not None
    fake = tmp_path / "codebrief"
    fake.write_bytes(b'#!/bin/sh\necho "called $*"\n')
    fake.chmod(0o755)
    env = {"PATH": f"{tmp_path}:/usr/bin:/bin", "HOME": str(tmp_path)}
    if os.name == "nt":  # Git Bash wants POSIX paths in PATH
        env["PATH"] = (
            subprocess.run([BASH, "-c", f"cygpath -u '{tmp_path}'"], capture_output=True, text=True).stdout.strip() + ":/usr/bin:/bin"
        )
    for event, sub in (("SessionStart", "session-start"), ("PreToolUse", "pre-tool")):
        r = subprocess.run([BASH, "-c", _hook_commands()[event]], input="{}", env=env, capture_output=True, text=True, timeout=30)
        assert r.returncode == 0 and r.stdout.strip() == f"called hook {sub}", (event, r.stdout, r.stderr)


@pytest.mark.parametrize("path", SKILLS + AGENTS, ids=lambda p: p.parent.name if p.name == "SKILL.md" else p.stem)
def test_skill_and_agent_text_names_only_real_commands(path: Path) -> None:
    meta, body = _frontmatter(path)
    assert meta.get("name") and len(meta.get("description", "")) >= 60
    subs = _subcommands()
    for cmd in re.findall(r"`codebrief ([a-z-]+)", body):
        assert cmd in subs, f"{path.name}: `codebrief {cmd}` does not exist"
    for tool in re.findall(r"MCP tools? `([a-z_]+)`", body):
        assert tool in TOOLS, f"{path.name}: unknown MCP tool {tool}"
    for flag in re.findall(r"`codebrief [a-z]+ [^`]*?(--[a-z-]+)", body):
        assert flag in {"--json", "--to", "--depth", "--budget", "--min-conf", "--limit", "--repo", "--model"}, flag


@pytest.mark.parametrize("path", AGENTS, ids=lambda p: p.stem)
def test_agents_are_read_only_and_use_real_tools(path: Path) -> None:
    meta, _ = _frontmatter(path)
    tools = [t.strip() for t in meta["tools"].split(",")]
    assert not {"Write", "Edit", "NotebookEdit"} & set(tools), "review agents must stay read-only"
    for t in tools:
        if t.startswith("mcp__"):
            server, name = t.split("__")[1:]
            assert server == "codebrief" and name in TOOLS, t


def test_skill_names_match_folders() -> None:
    assert {p.parent.name for p in SKILLS} == {"impact-check", "architecture-brief", "safe-refactor"}
    for p in SKILLS:
        assert _frontmatter(p)[0]["name"] == p.parent.name


def test_mcp_tools_match_what_the_plugin_promises() -> None:
    schemas = asyncio.run(mcp_server.tool_schemas())
    assert {s["name"] for s in schemas} == TOOLS
