"""Discover command hooks from the settings files of Claude Code, Codex CLI, Gemini CLI and Freehand."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .model import Hook

DEFAULT_TIMEOUT = 600.0


class ConfigError(Exception):
    pass


# Where each harness reads hooks from: (user-level files, project-level files).
_LOCATIONS: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {
    "claude": ((".claude/settings.json",), (".claude/settings.json", ".claude/settings.local.json")),
    "codex": ((".codex/hooks.json",), (".codex/hooks.json",)),
    "gemini": ((".gemini/settings.json",), (".gemini/settings.json",)),
    # Freehand reads hooks only from the user's own config, never from a repository.
    "freehand": ((".freehand/config.json",), ()),
}


def settings_paths(project_dir: Path, *, include_user: bool = True, home: Path | None = None,
                   harness: str = "claude") -> list[Path]:
    """The settings files a harness reads for a project, lowest precedence first."""
    user, project = _LOCATIONS[harness]
    paths: list[Path] = []
    if include_user:
        paths.extend((home or Path.home()) / rel for rel in user)
    paths.extend(project_dir / rel for rel in project)
    return paths


def hooks_from_freehand(data: Any, *, source: str, event: str | None = None) -> list[Hook]:
    """Hooks from a Freehand ``config.json``: ``{"hooks": {"pre_bash": ["cmd" | {"command", "timeout_s"}]}}``.

    Mirrors ``configured()`` in Freehand's ``src/freehand/hooks.py``: a bare string or object is a
    one-item list, the timeout defaults to 15 s and is clamped to 1-120 s.
    """
    out: list[Hook] = []
    hooks = data.get("hooks") if isinstance(data, dict) else None
    if not isinstance(hooks, dict):
        return out
    for ev, entries in hooks.items():
        if event is not None and ev != event:
            continue
        if isinstance(entries, (str, dict)):
            entries = [entries]
        if not isinstance(entries, list):
            continue
        for item in entries:
            if isinstance(item, str) and item.strip():
                out.append(Hook(command=item.strip(), event=str(ev), timeout=15.0, source=source))
            elif isinstance(item, dict) and isinstance(item.get("command"), str) and item["command"].strip():
                try:
                    t = max(1.0, min(float(item.get("timeout_s", 15.0)), 120.0))
                except (TypeError, ValueError):
                    t = 15.0
                out.append(Hook(command=item["command"].strip(), event=str(ev), timeout=t, source=source))
    return out


def hooks_from_settings(data: Any, *, source: str, event: str | None = None, timeout_unit: float = 1.0,
                        default_timeout: float = DEFAULT_TIMEOUT) -> list[Hook]:
    """Extract every ``type: command`` hook from a parsed settings object.

    Non-command handlers (http, prompt, agent, mcp_tool) cannot run offline; they are
    skipped here and reported by :func:`unsupported_handlers`.
    """
    out: list[Hook] = []
    if not isinstance(data, dict):
        return out
    hooks = data.get("hooks")
    if not isinstance(hooks, dict):
        return out
    for ev, groups in hooks.items():
        if event is not None and ev != event:
            continue
        if not isinstance(groups, list):
            continue
        for group in groups:
            if not isinstance(group, dict):
                continue
            matcher = group.get("matcher")
            for h in group.get("hooks") or []:
                if not isinstance(h, dict) or h.get("type", "command") != "command":
                    continue
                cmd = h.get("command")
                if not isinstance(cmd, str) or not cmd.strip():
                    continue
                args = h.get("args")
                timeout = h.get("timeout")
                out.append(
                    Hook(
                        command=cmd,
                        args=tuple(str(a) for a in args) if isinstance(args, list) else None,
                        event=str(ev),
                        matcher=matcher if isinstance(matcher, str) else None,
                        if_rule=h.get("if") if isinstance(h.get("if"), str) else None,
                        timeout=(float(timeout) * timeout_unit if isinstance(timeout, (int, float)) and timeout > 0
                                 else default_timeout),
                        on_failure=str(h.get("onFailure") or "continue"),
                        source=source,
                    )
                )
    return out


def unsupported_handlers(data: Any) -> list[str]:
    """Human-readable notes on handlers hook-gauntlet does not execute."""
    notes: list[str] = []
    hooks = data.get("hooks") if isinstance(data, dict) else None
    if not isinstance(hooks, dict):
        return notes
    for ev, groups in hooks.items():
        for group in groups if isinstance(groups, list) else []:
            for h in (group.get("hooks") or []) if isinstance(group, dict) else []:
                if isinstance(h, dict) and h.get("type", "command") != "command":
                    notes.append(f"{ev}: '{h.get('type')}' handler not executed (command hooks only)")
    return notes


def load_settings_file(path: Path, *, event: str | None = "PreToolUse",
                       harness: str = "claude") -> tuple[list[Hook], list[str]]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ConfigError(f"{path}: invalid JSON ({exc})") from exc
    if harness == "freehand":
        return hooks_from_freehand(data, source=str(path), event=event), []
    # Gemini CLI hook timeouts are milliseconds (default 60000); Claude Code and Codex use seconds.
    unit, default = (0.001, 60.0) if harness == "gemini" else (1.0, DEFAULT_TIMEOUT)
    hooks = hooks_from_settings(data, source=str(path), event=event, timeout_unit=unit, default_timeout=default)
    return hooks, unsupported_handlers(data)


def discover(
    project_dir: Path,
    *,
    explicit: list[Path] | None = None,
    include_user: bool = True,
    event: str | None = "PreToolUse",
    harness: str = "claude",
) -> tuple[list[Hook], list[str]]:
    """Hooks from explicit settings files, or from the harness's standard locations if none were given."""
    paths = explicit if explicit else settings_paths(project_dir, include_user=include_user, harness=harness)
    hooks: list[Hook] = []
    notes: list[str] = []
    for p in paths:
        if not p.is_file():
            if explicit:
                raise ConfigError(f"{p}: no such settings file")
            continue
        h, n = load_settings_file(p, event=event, harness=harness)
        hooks.extend(h)
        notes.extend(n)
    # "If you define the same handler in more than one settings file, it runs once."
    seen: set[tuple[object, ...]] = set()
    unique: list[Hook] = []
    for hk in hooks:
        ident = (hk.event, hk.matcher, hk.if_rule, hk.command, hk.args)
        if ident not in seen:
            seen.add(ident)
            unique.append(hk)
    return unique, notes
