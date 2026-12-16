"""Project signals from local Claude Code and Codex logs.

The Claude app's window title is always "Claude", so titles can't tell which
project a session belongs to. The local logs can: they record the working
directory and the time of every prompt. Only timestamps, working directories
and Codex thread names are used; prompt and response texts are never kept,
logged or written anywhere.

Two things come out of this:
  - folder_for(): the working directory behind a foreground Claude/Codex window
  - agent_intervals(): when agents were working, per working directory
"""
from __future__ import annotations

import bisect
import json
import logging
import shutil
import sqlite3
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable, Iterator

log = logging.getLogger("aggregator.agent_activity")

CLAUDE_APPS = {"claude"}
CODEX_APPS = {"chatgpt", "codex"}

# How far a prompt may be from a snapshot to explain it. Before a prompt the
# user is typing it; after it they read along for a while.
BEFORE_PROMPT_SEC = 300
AFTER_PROMPT_SEC = 600
# Longest silence between two log events that still counts as agent work
# (long tool calls write nothing while they run).
MAX_EVENT_GAP_SEC = 600

# Folders in the home directory that are no project themselves
_HOME_SKIP = {"documents", "desktop", "downloads", "library", "applications", "pictures", "movies", "music"}
_SCRATCH = {"codex", "claude", "chatgpt"}  # ~/Documents/Codex/<date>/… holds throwaway chats


def _ts(value: str) -> float:
    return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()


def project_folder(cwd: str, roots: Iterable[str], home: "Path | None" = None) -> str:
    """Project folder name for a working directory ("" if it has none)."""
    try:
        parts = Path(cwd).relative_to(home or Path.home()).parts
    except ValueError:
        return ""
    if not parts or parts[0].startswith("."):
        return ""
    first = parts[0].lower()
    if first in {r.lower() for r in roots} or first == "documents":
        if len(parts) < 2 or (first == "documents" and parts[1].lower() in _SCRATCH):
            return ""
        return parts[1]
    return "" if first in _HOME_SKIP else parts[0]


def merge_intervals(intervals: Iterable[tuple[float, float]]) -> list[tuple[float, float]]:
    """Union of intervals, so parallel agents are counted once."""
    out: list[list[float]] = []
    for a, b in sorted(intervals):
        if out and a <= out[-1][1]:
            out[-1][1] = max(out[-1][1], b)
        elif b > a:
            out.append([a, b])
    return [(a, b) for a, b in out]


def _is_human_prompt(d: dict) -> bool:
    if d.get("type") != "user" or d.get("isMeta") or d.get("isSidechain") or d.get("isCompactSummary"):
        return False
    if d.get("promptSource") == "system":
        return False
    origin = d.get("origin")
    kind = origin.get("kind") if isinstance(origin, dict) else origin
    if kind not in (None, "human"):
        return False
    content = (d.get("message") or {}).get("content")
    return not (isinstance(content, list) and any(
        isinstance(b, dict) and b.get("type") == "tool_result" for b in content))


class AgentActivity:
    """Claude Code and Codex activity within [start, end) (epoch seconds)."""

    def __init__(self, start: float, end: float, home: "Path | None" = None):
        self.start, self.end = start, end
        self.home = home or Path.home()
        self._prompts: list[tuple[float, str]] = []
        self._intervals: dict[str, list[tuple[float, float]]] = {}
        self._threads: dict[str, set[str]] = {}
        for load in (self._load_claude, self._load_codex):
            try:
                load()
            except Exception as e:  # a changed log format must not break reports
                log.warning("%s failed: %s", load.__name__, e)
        self._prompts.sort()
        self._prompt_ts = [p[0] for p in self._prompts]

    # ── Loading ────────────────────────────────────────────────────

    def _load_claude(self) -> None:
        # Neighbouring prompts just outside the day still explain its edges
        lo, hi = self.start - AFTER_PROMPT_SEC, self.end + BEFORE_PROMPT_SEC
        # Cheap pre-filter on the (UTC) date before parsing a line
        first, last = (datetime.fromtimestamp(t, timezone.utc).date() for t in (lo, hi))
        days = [f'"{first + timedelta(days=i)}T' for i in range((last - first).days + 1)]
        base = self.home / ".claude" / "projects"
        for path in base.glob("**/*.jsonl"):
            if path.stat().st_mtime < lo:
                continue
            events: list[tuple[float, str, bool]] = []
            with open(path, errors="ignore") as f:
                for line in f:
                    if not any(day in line for day in days):
                        continue
                    try:
                        d = json.loads(line)
                        if d.get("type") not in ("user", "assistant") or not d.get("cwd"):
                            continue
                        t = _ts(d["timestamp"])
                    except (ValueError, KeyError, AttributeError, TypeError):
                        continue
                    if lo <= t < hi:
                        events.append((t, d["cwd"], _is_human_prompt(d)))
            events.sort(key=lambda e: e[0])
            for (a, _, _), (b, cwd, human) in zip(events, events[1:]):
                # Time before a human prompt is the user thinking, not the agent
                if not human and b - a <= MAX_EVENT_GAP_SEC:
                    self._add_interval(cwd, a, b)
            self._prompts += [(t, cwd) for t, cwd, human in events if human]

    def _load_codex(self) -> None:
        db = self.home / ".codex" / "state_5.sqlite"
        if not db.exists():
            return
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=5)
        try:
            rows = con.execute("SELECT id, title, name, cwd, rollout_path, created_at, updated_at FROM threads").fetchall()
        finally:
            con.close()
        cwds = {}
        for tid, title, name, cwd, rollout, created, updated in rows:
            cwds[tid] = cwd
            for label in (title, name):
                self._add_thread(label, cwd)
            if updated >= self.start and created < self.end:
                self._load_codex_turns(Path(rollout), cwd)
        index = self.home / ".codex" / "session_index.jsonl"
        if index.exists():
            for line in index.read_text(errors="ignore").splitlines():
                try:
                    d = json.loads(line)
                    self._add_thread(d.get("thread_name"), cwds.get(d.get("id")))
                except (ValueError, AttributeError):
                    continue

    def _load_codex_turns(self, rollout: Path, cwd: str) -> None:
        for line in _read_rollout(rollout):
            if '"task_complete"' not in line:
                continue
            try:
                p = json.loads(line).get("payload") or {}
                if p.get("type") == "task_complete":
                    self._add_interval(cwd, float(p["started_at"]), float(p["completed_at"]))
            except (ValueError, KeyError, AttributeError, TypeError):
                continue

    def _add_thread(self, label: "str | None", cwd: "str | None") -> None:
        label = (label or "").strip().lower()
        if label and cwd:
            self._threads.setdefault(label, set()).add(cwd)

    def _add_interval(self, cwd: str, a: float, b: float) -> None:
        a, b = max(a, self.start), min(b, self.end)
        if b > a:
            self._intervals.setdefault(cwd, []).append((a, b))

    # ── Queries ────────────────────────────────────────────────────

    def folder_for(self, app_name: str, title: str, ts: float) -> str:
        """Working directory behind a foreground window ("" if unknown)."""
        app = (app_name or "").strip().lower()
        if app in CODEX_APPS:
            found = self._threads.get((title or "").strip().lower(), set())
            return next(iter(found)) if len(found) == 1 else ""
        if app in CLAUDE_APPS:
            i = bisect.bisect_left(self._prompt_ts, ts)
            near = []
            if i < len(self._prompts) and self._prompt_ts[i] - ts <= BEFORE_PROMPT_SEC:
                near.append((self._prompt_ts[i] - ts, self._prompts[i][1]))
            if i > 0 and ts - self._prompt_ts[i - 1] <= AFTER_PROMPT_SEC:
                near.append((ts - self._prompt_ts[i - 1], self._prompts[i - 1][1]))
            return min(near)[1] if near else ""
        return ""

    def agent_intervals(self) -> dict[str, list[tuple[float, float]]]:
        """Working directory → intervals in which an agent was working."""
        return {cwd: merge_intervals(iv) for cwd, iv in self._intervals.items()}


def _read_rollout(path: Path) -> Iterator[str]:
    """Lines of a Codex rollout; older ones are zstd-compressed."""
    if path.exists() and path.suffix != ".zst":
        with open(path, errors="ignore") as f:
            yield from f
        return
    packed = path if path.suffix == ".zst" else path.with_name(path.name + ".zst")
    tool = shutil.which("zstd")
    if packed.exists() and tool:
        out = subprocess.run([tool, "-dc", str(packed)], capture_output=True, timeout=60).stdout
        yield from out.decode(errors="ignore").splitlines()
