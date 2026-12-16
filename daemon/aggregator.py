#!/usr/bin/env python3
"""WorkTracker Aggregator — processes Collector snapshots into sessions and Markdown reports."""

import argparse
import fnmatch
import functools
import json
import re
import logging
import logging.handlers
import math
import os
import subprocess
import sys
from collections import Counter, defaultdict
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlparse

import pandas as pd
import yaml
from rapidfuzz.fuzz import ratio as levenshtein_ratio

import categories
from agent_activity import AgentActivity, merge_intervals, project_folder
from web_categories import classify_url, build_web_category_tree
from motivation_extractor import extract_motivations
from topic_extractor import extract_topics

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

BASE_DIR = Path.home() / "WorkTracker"
CONFIG_PATH = BASE_DIR / "daemon" / "config.yaml"
CONFIG_DEFAULT_PATH = BASE_DIR / "daemon" / "config.default.yaml"
PATTERNS_PATH = BASE_DIR / "daemon" / "project_patterns.yaml"
PATTERNS_DEFAULT_PATH = BASE_DIR / "daemon" / "project_patterns.default.yaml"

# Template written to a missing user project_patterns.yaml on first load.
_USER_PATTERNS_TEMPLATE = """\
# WorkTracker — User project patterns (PRIVATE, gitignored)
#
# This file is machine-local and must never be committed to git. Add
# personal project matchers here. The committed file
# `daemon/project_patterns.default.yaml` provides the generic matching
# infrastructure (app_categories, tool_apps, …); at runtime the
# aggregator merges the default file with this one, with your entries
# winning per key.
#
# Typical usage: add entries under `projects:`. Example:
#
# projects:
#   MyProject:
#     patterns: ["*myproject*", "*my-project*"]
#     url_patterns: ["*myproject.com*"]
#     directories: ["myproject"]
#     git_repos: ["myproject"]
#     category: "Development"
#
# Websites and tools that are no project get `kind: activity`. A project
# can be split into `areas:`, each with its own rules:
#
#   MyProject:
#     patterns: ["*myproject*"]
#     areas:
#       Shop: {directories: ["myproject-shop"], url_patterns: ["*myproject.shop*"]}
#   Streaming:
#     url_patterns: ["*netflix.com*"]
#     kind: activity
#
# You can also override `app_categories`, `tool_apps`,
# `tool_app_url_hosts`, `tool_app_title_suffixes`, or `default_project`
# here. Lists are unioned with the default; dicts are merged per key
# (user wins).
#
# Tip: `wt review` promotes auto-discovered patterns from
# `daemon/learned_patterns.yaml` into this file.

projects: {}
"""
def _dirs_from_config() -> tuple[Path, Path, Path, Path, Path, Path]:
    try:
        with open(CONFIG_PATH) as f:
            cfg = yaml.safe_load(f) or {}
        summaries = Path(cfg["aggregator"]["summaries_dir"]).expanduser()
        return (
            Path(cfg["collector"]["data_dir"]),
            Path(cfg["aggregator"]["sessions_dir"]),
            summaries / "daily",
            summaries / "weekly",
            summaries / "monthly",
            Path(cfg["collector"]["log_dir"]),
        )
    except Exception:
        summaries = BASE_DIR / "summaries"
        return (
            BASE_DIR / "data" / "snapshots",
            BASE_DIR / "data" / "sessions",
            summaries / "daily",
            summaries / "weekly",
            summaries / "monthly",
            BASE_DIR / "logs",
        )

SNAPSHOTS_DIR, SESSIONS_DIR, DAILY_DIR, WEEKLY_DIR, MONTHLY_DIR, LOG_DIR = _dirs_from_config()
TZ = "Europe/Vienna"

def _safe_int(val, default: int = 0) -> int:
    """Convert value to int, handling NaN, None, and empty strings."""
    if val is None:
        return default
    try:
        if isinstance(val, float) and math.isnan(val):
            return default
        return int(val)
    except (ValueError, TypeError):
        return default


def _safe_str(val, default: str = "") -> str:
    """Convert value to str, handling NaN, None, and non-string types."""
    if val is None:
        return default
    if isinstance(val, float):
        if math.isnan(val):
            return default
        return str(val)
    if isinstance(val, str):
        return val
    return str(val)


import time as _time


class Progress:
    """Live phase-based progress display on stderr.

    Uses carriage return to rewrite one line when stderr is a TTY; falls
    back to plain newline-per-update otherwise. Cheap to call repeatedly.
    """

    def __init__(self, enabled: bool = False, tag: str = "", indent: str = "  "):
        self.enabled = bool(enabled)
        self.tag = tag
        self.indent = indent
        self._tty = sys.stderr.isatty() if self.enabled else False
        self._last_len = 0
        self._last_phase = ""
        self._t0 = _time.monotonic()

    def _render(self, phase: str, details: str = "") -> str:
        parts = [self.indent]
        if self.tag:
            parts.append(f"{self.tag}  ")
        parts.append(phase)
        if details:
            parts.append(f"  {details}")
        return "".join(parts)

    def update(self, phase: str, details: str = "") -> None:
        if not self.enabled:
            return
        line = self._render(phase, details)
        if self._tty:
            pad = " " * max(0, self._last_len - len(line))
            sys.stderr.write(f"\r{line}{pad}")
            sys.stderr.flush()
            self._last_len = len(line)
        else:
            # Non-TTY: only emit when the phase label changes, to keep logs quiet.
            if phase != self._last_phase:
                sys.stderr.write(line + "\n")
                sys.stderr.flush()
        self._last_phase = phase

    def finish(self, summary: str) -> None:
        """Replace the live line with a final summary and move to a new line."""
        if not self.enabled:
            return
        line = self._render("", summary).rstrip()
        if self._tty:
            pad = " " * max(0, self._last_len - len(line))
            sys.stderr.write(f"\r{line}{pad}\n")
            sys.stderr.flush()
            self._last_len = 0
        else:
            sys.stderr.write(line + "\n")
            sys.stderr.flush()

    def elapsed(self) -> float:
        return _time.monotonic() - self._t0


SYSTEM_APPS = {
    "WindowManager", "Finder", "Dock", "SystemUIServer",
    "Control Center", "Notification Center", "loginwindow",
    "Spotlight", "Passwords",
}

# Apps that represent inactive/lock-screen state — excluded from active time stats
INACTIVE_APPS = {"loginwindow"}

WEEKDAYS = {
    0: "Monday", 1: "Tuesday", 2: "Wednesday", 3: "Thursday",
    4: "Friday", 5: "Saturday", 6: "Sunday",
}
MONTH_NAMES = {
    1: "January", 2: "February", 3: "March", 4: "April",
    5: "May", 6: "June", 7: "July", 8: "August",
    9: "September", 10: "October", 11: "November", 12: "December",
}

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------


def setup_logging() -> logging.Logger:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger("aggregator")
    logger.setLevel(logging.INFO)
    fh = logging.handlers.RotatingFileHandler(
        LOG_DIR / "aggregator.log", maxBytes=5 * 1024 * 1024, backupCount=3,
    )
    fh.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s", datefmt="%Y-%m-%d %H:%M:%S"))
    logger.addHandler(fh)
    sh = logging.StreamHandler()
    sh.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s", datefmt="%Y-%m-%d %H:%M:%S"))
    logger.addHandler(sh)
    return logger


log = setup_logging()

# ---------------------------------------------------------------------------
# Config & Patterns
# ---------------------------------------------------------------------------


def _ensure_user_config() -> None:
    """Copy config.default.yaml → config.yaml on first run."""
    if CONFIG_PATH.exists():
        return
    if not CONFIG_DEFAULT_PATH.exists():
        return
    CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    CONFIG_PATH.write_text(CONFIG_DEFAULT_PATH.read_text())


def _ensure_user_patterns() -> None:
    """Write the commented user-patterns template on first run."""
    if PATTERNS_PATH.exists():
        return
    PATTERNS_PATH.parent.mkdir(parents=True, exist_ok=True)
    PATTERNS_PATH.write_text(_USER_PATTERNS_TEMPLATE)


def load_config() -> dict:
    _ensure_user_config()
    with open(CONFIG_PATH) as f:
        return yaml.safe_load(f) or {}


def _merge_patterns(default: dict, user: dict) -> dict:
    """Overlay *user* onto *default* with per-section merge semantics."""
    merged: dict = {}

    # app_categories: dict of name → list. User keys override default keys.
    merged["app_categories"] = {
        **(default.get("app_categories") or {}),
        **(user.get("app_categories") or {}),
    }

    # List fields: union, deduped, default first then user extras.
    for key in ("tool_apps", "tool_app_url_hosts", "tool_app_title_suffixes", "project_roots"):
        seen: set = set()
        out: list = []
        for src in (default.get(key) or [], user.get(key) or []):
            for item in src:
                if item is None:
                    continue
                marker = str(item)
                if marker in seen:
                    continue
                seen.add(marker)
                out.append(item)
        merged[key] = out

    # projects: dict of project-name → dict. User overrides per project name.
    merged["projects"] = {
        **(default.get("projects") or {}),
        **(user.get("projects") or {}),
    }

    # default_project: user wins if set, otherwise default.
    merged["default_project"] = (
        user.get("default_project") or default.get("default_project") or "Other"
    )

    return merged


RULE_KEYS = ("patterns", "url_patterns", "directories", "git_repos", "git_branches",
             "files", "file_prefixes", "commands", "calendar_patterns",
             "clipboard_keywords", "topics")


def _is_activity(info: "dict | None") -> bool:
    """Entries with ``kind: activity`` (websites, tools) are not projects."""
    return isinstance(info, dict) and info.get("kind") == "activity"


def _expand_areas(projects: dict[str, dict]) -> dict[str, dict]:
    """Let the rules of a project's ``areas`` count for the project itself."""
    out = {}
    for name, info in projects.items():
        areas = info.get("areas") if isinstance(info, dict) else None
        if areas:
            info = dict(info)
            for key in RULE_KEYS:
                rules = list(info.get(key) or [])
                for area in areas.values():
                    rules += [r for r in (area or {}).get(key) or [] if r not in rules]
                if rules:
                    info[key] = rules
        out[name] = info
    return out


def load_patterns() -> tuple[dict[str, dict], str, dict[str, list[str]], dict]:
    """Return (projects_dict, default_project, app_categories, tool_ctx).

    Reads the committed *project_patterns.default.yaml* first, then
    overlays the gitignored, machine-local *project_patterns.yaml*.
    Learned patterns in *learned_patterns.yaml* are suggestions only —
    they are NOT auto-merged. Use review_patterns.py to adopt them.

    *tool_ctx* carries context for Tool-App handling:
      - tool_apps: set of app names (case-insensitive) whose own name must
        never win the project match.
      - tool_app_url_hosts: set of host substrings that mark browser tabs
        as Tool-App sessions (e.g. claude.ai in Safari).
      - tool_app_title_suffixes: list of suffixes to strip from the window
        title before matching (e.g. " — Claude").
      - project_roots: names of folders that merely contain projects
        (e.g. WebstormProjects). Never a match themselves; the folder
        directly below them identifies the project.
    """
    default_data: dict = {}
    if PATTERNS_DEFAULT_PATH.exists():
        with open(PATTERNS_DEFAULT_PATH) as f:
            default_data = yaml.safe_load(f) or {}

    _ensure_user_patterns()
    user_data: dict = {}
    if PATTERNS_PATH.exists():
        with open(PATTERNS_PATH) as f:
            user_data = yaml.safe_load(f) or {}

    data = _merge_patterns(default_data, user_data)

    app_categories = data.get("app_categories", {})
    for proj, cat in categories.validate_project_categories(data.get("projects", {})):
        log.warning("Project %r: category %r is not in the category pool "
                    "(categories.yaml) — keeping it unchanged", proj, cat)
    tool_ctx = {
        "tool_apps": {str(a).strip().lower() for a in data.get("tool_apps", []) if a},
        "tool_app_url_hosts": {str(h).strip().lower() for h in data.get("tool_app_url_hosts", []) if h},
        "tool_app_title_suffixes": [str(s) for s in data.get("tool_app_title_suffixes", []) if s],
        "project_roots": tuple(
            Path(str(r)).name for r in data.get("project_roots", []) if r and Path(str(r)).name != "~"
        ),
    }
    return (
        _expand_areas(data.get("projects", {})),
        data.get("default_project", "Other"),
        app_categories,
        tool_ctx,
    )


def match_app_category(app_name: str, app_categories: dict) -> str:
    """Match app name against app_categories. Always returns a category string.

    Thin wrapper over the shared category pool (categories.classify_app).
    """
    return categories.classify_app(app_name, app_categories)


_FORGE_DOMAINS = {"github.com", "gitlab.com", "bitbucket.org"}


def _extract_repo_from_url(url: str) -> str | None:
    """Extract repository name from GitHub/GitLab/Bitbucket URLs."""
    try:
        host = urlparse(url).netloc.replace("www.", "").lower()
        if host not in _FORGE_DOMAINS:
            return None
        parts = [p for p in urlparse(url).path.split("/") if p]
        return parts[1] if len(parts) >= 2 else None
    except Exception:
        return None


def _parse_terminal_title(title: str) -> dict:
    """Extract CWD, command and arguments from Terminal window titles.

    Typical formats:
      "daemon — -zsh — 120×30"          → cwd=daemon,  command=zsh
      "peter — menubar.py — 120×30"     → cwd=peter,   command=menubar.py
      "peter — python ◂ wt daily — 120×30" → command=wt daily
      "WorkTracker — sleep ◂ wt — 120×30"  → cwd=WorkTracker, command=wt
    """
    parts = re.split(r"\s+—\s+", title)
    result: dict[str, str] = {"cwd": "", "command": "", "raw": title}

    if len(parts) >= 2:
        # Last segment is usually dimensions (e.g. "120×30") → drop it
        if re.match(r"^\d+[×x]\d+$", parts[-1].strip()):
            parts = parts[:-1]
        result["cwd"] = parts[0].strip()
        if len(parts) >= 2:
            cmd_part = parts[1].strip()
            # "python ◂ wt daily" → parent command = "wt daily"
            if "◂" in cmd_part:
                _sub, parent = cmd_part.split("◂", 1)
                result["command"] = parent.strip()
            else:
                result["command"] = cmd_part.lstrip("-")  # "-zsh" → "zsh"

    return result


def _parse_ide_title(title: str) -> list[str]:
    """Extract meaningful segments from IDE window titles.

    Returns list of stripped segments split on common IDE delimiters.
    """
    return [s.strip() for s in re.split(r"\s+[—\-|]\s+", title) if s.strip()]


def _extract_filename(title: str) -> str:
    """Extract a filename (with extension) from a window title."""
    m = re.search(r"[\w.-]+\.\w{1,5}", title)
    return m.group(0) if m else ""


def _strip_tool_app_suffix(title: str, suffixes: "list[str] | tuple[str, ...]") -> str:
    """Remove known tool-app suffixes from a window title.

    E.g. "Fix login bug — Claude" → "Fix login bug".
    Returns the semantic title used for further matching.
    """
    for suffix in suffixes or ():
        if title.endswith(suffix):
            return title[: -len(suffix)].strip()
    return title


_TERMINAL_APPS = ("terminal", "iterm*")


def _is_terminal(app_name: str, app_category: str = "") -> bool:
    """True for terminal apps, whatever category the user filed them under."""
    if app_category == "Terminal":
        return True
    app_l = (app_name or "").strip().lower()
    return any(fnmatch.fnmatch(app_l, pat) for pat in _TERMINAL_APPS)


@functools.lru_cache(maxsize=8)
def _project_root_regex(roots: "tuple[str, ...]") -> "re.Pattern | None":
    if not roots:
        return None
    names = "|".join(re.escape(r) for r in sorted(roots, key=len, reverse=True))
    return re.compile(
        rf"(?:(?:~|/Users/[^/\s]+)/)?(?<![\w.-])(?:{names})(?![\w.-])(?:/([^/\s]*)(/?))?",
        re.IGNORECASE,
    )


def _extract_project_folder(title: str, roots: "tuple[str, ...]") -> str:
    """Return the folder directly below a project root mentioned in *title*.

    "node ~/WebstormProjects/shop/server.js" → "shop". A file lying directly
    in the root ("~/WebstormProjects/notes.md") is not a project folder.
    """
    regex = _project_root_regex(tuple(roots or ()))
    if not regex:
        return ""
    for m in regex.finditer(title):
        folder = m.group(1) or ""
        if not folder or folder.startswith("."):
            continue
        if not m.group(2) and re.search(r"\.\w{1,5}$", folder):
            continue
        return folder
    return ""


def _strip_project_roots(title: str, roots: "tuple[str, ...]") -> str:
    """Drop root folder names so e.g. *webstorm* can't match WebstormProjects."""
    regex = _project_root_regex(tuple(roots or ()))
    if not regex:
        return title
    return regex.sub(lambda m: (m.group(1) or "") + (m.group(2) or ""), title)


def _project_for_folder(folder: str, projects: dict[str, dict]) -> tuple[str, str]:
    """Map a project folder to (project, category).

    Explicit directories/git_repos and exact names win. Title patterns only
    count for projects that declare a directory or repo, because patterns of
    auto-learned entries ("*manager*") are too loose to claim a folder. An
    unknown folder is a project of its own.
    """
    fl = folder.lower()
    for name, info in projects.items():
        known = [*(info.get("directories") or []), *(info.get("git_repos") or [])]
        if fl == name.lower() or any(fnmatch.fnmatch(fl, str(d).lower()) for d in known):
            return name, info.get("category", "")
    for name, info in projects.items():
        if not (info.get("directories") or info.get("git_repos")):
            continue
        if any(fnmatch.fnmatch(fl, str(p).lower()) for p in info.get("patterns") or []):
            return name, info.get("category", "")
    return folder, "Development"


def _is_tool_app(app_name: str, url: str, tool_ctx: dict) -> bool:
    app_l = (app_name or "").strip().lower()
    if app_l and app_l in tool_ctx.get("tool_apps", set()):
        return True
    url_l = (url or "").lower()
    if url_l:
        for host in tool_ctx.get("tool_app_url_hosts", set()):
            if host and host in url_l:
                return True
    return False


def match_area(info: dict, title: str, url: str, roots: "tuple[str, ...]" = (),
               folder: str = "") -> str:
    """Name of the project area a window belongs to ("" if none)."""
    title, url = _safe_str(title), _safe_str(url)
    folder = (folder or _extract_project_folder(title, roots)).lower()
    cwd = _parse_terminal_title(title)["cwd"].lower()
    text = _strip_project_roots(title, roots).lower()
    for name, area in (info.get("areas") or {}).items():
        area = area or {}
        for d in area.get("directories") or []:
            if any(v and fnmatch.fnmatch(v, str(d).lower()) for v in (folder, cwd)):
                return name
        if url and any(fnmatch.fnmatch(url.lower(), str(p).lower()) for p in area.get("url_patterns") or []):
            return name
        if text and any(fnmatch.fnmatch(text, str(p).lower()) for p in area.get("patterns") or []):
            return name
    return ""


def match_project(
    title: str,
    projects: dict[str, dict],
    default: str,
    url: str = "",
    app_name: str = "",
    *args,
    **kwargs,
) -> tuple[str, str, str]:
    """Match work projects first, then activities (``kind: activity``).

    Returns *(entry_name, category, match_reason)*, see ``_match_entries``.
    Activities are not tried for tool-apps: a chat titled "Crypto chart" is
    more likely project work than visiting a crypto site.
    """
    work = {n: i for n, i in projects.items() if not _is_activity(i)}
    result = _match_entries(title, work, default, url, app_name, *args, **kwargs)
    if result[0] != default or len(work) == len(projects):
        return result
    if _is_tool_app(app_name, _safe_str(url), kwargs.get("tool_ctx") or {}):
        return result
    activities = {n: i for n, i in projects.items() if _is_activity(i)}
    found = _match_entries(title, activities, default, url, app_name, *args, **kwargs)
    return found if found[0] != default else result


def _match_entries(
    title: str,
    projects: dict[str, dict],
    default: str,
    url: str = "",
    app_name: str = "",
    git_repo: str = "",
    app_category: str = "",
    *,
    git_branch: str = "",
    calendar_event: str = "",
    clipboard_text: str = "",
    ambient_titles: "list[str] | tuple[str, ...]" = (),
    tool_ctx: "dict | None" = None,
) -> tuple[str, str, str]:
    """Multi-signal project matching.

    Returns *(project_name, category, match_reason)*.

    Tier order (new):
      1  git_repo
      2  git_branch
      3  URL repo extraction
      4  calendar event title
      5  project folder in a path (~/WebstormProjects/<folder>/…)
      6  filename in semantic title (file_prefixes, files, fuzzy project name)
      7  title patterns              (SKIPPED when is_tool_app)
      8  url patterns                (SKIPPED when is_tool_app)
      9  terminal signals
      10 IDE signals
      11 clipboard keywords
      12 single-word directory name
      13 ambient parallel window titles (only when is_tool_app, and only
         when every recognised window points to the same project)
      →  default
    """
    tool_ctx = tool_ctx or {}
    title = _safe_str(title)
    url = _safe_str(url)
    git_repo = _safe_str(git_repo)
    git_branch = _safe_str(git_branch)
    calendar_event = _safe_str(calendar_event)
    clipboard_text = _safe_str(clipboard_text)

    if not any([title, url, git_repo, git_branch, calendar_event, clipboard_text, ambient_titles]):
        return default, "", "empty"

    is_tool_app = _is_tool_app(app_name, url, tool_ctx)
    semantic_title = _strip_tool_app_suffix(
        title, tool_ctx.get("tool_app_title_suffixes", ())
    )
    roots = tool_ctx.get("project_roots", ())
    folder = _extract_project_folder(semantic_title, roots)
    semantic_title = _strip_project_roots(semantic_title, roots)
    sem_lower = semantic_title.lower()
    url_lower = url.lower()

    # --- Tier 1: Git repo ---
    if git_repo:
        git_lower = git_repo.lower()
        for proj_name, proj_info in projects.items():
            for repo_pat in proj_info.get("git_repos", []):
                if fnmatch.fnmatch(git_lower, repo_pat.lower()):
                    return proj_name, proj_info.get("category", ""), f"git_repo:{git_repo}"

    # --- Tier 2: Git branch ---
    if git_branch:
        gb_lower = git_branch.lower()
        for proj_name, proj_info in projects.items():
            for b_pat in proj_info.get("git_branches", []):
                if fnmatch.fnmatch(gb_lower, b_pat.lower()):
                    return proj_name, proj_info.get("category", ""), f"git_branch:{git_branch}"

    # --- Tier 3: URL repo extraction (GitHub/GitLab/Bitbucket) ---
    if url:
        extracted = _extract_repo_from_url(url)
        if extracted:
            ext_lower = extracted.lower()
            for proj_name, proj_info in projects.items():
                if ext_lower == proj_name.lower():
                    return proj_name, proj_info.get("category", ""), f"url_repo:{extracted}"
                for gr in proj_info.get("git_repos", []):
                    if ext_lower == gr.lower():
                        return proj_name, proj_info.get("category", ""), f"url_repo:{extracted}"

    # --- Tier 4: Calendar event title ---
    if calendar_event:
        cal_lower = calendar_event.lower()
        for proj_name, proj_info in projects.items():
            for pat in proj_info.get("calendar_patterns", []):
                if fnmatch.fnmatch(cal_lower, pat.lower()):
                    return proj_name, proj_info.get("category", ""), f"calendar:{calendar_event[:40]}"

    # --- Tier 5: Project folder in a path ---
    if folder:
        proj_name, category = _project_for_folder(folder, projects)
        return proj_name, category, f"path_folder:{folder}"

    # --- Tier 6: Filename in (semantic) title ---
    if semantic_title:
        filename = _extract_filename(semantic_title)
        if filename:
            fn_lower = filename.lower()
            for proj_name, proj_info in projects.items():
                # explicit files list
                for f in proj_info.get("files", []):
                    if fnmatch.fnmatch(fn_lower, f.lower()):
                        return proj_name, proj_info.get("category", ""), f"filename:{filename}"
                # file_prefixes (new)
                for prefix in proj_info.get("file_prefixes", []):
                    if fn_lower.startswith(prefix.lower()):
                        return proj_name, proj_info.get("category", ""), f"file_prefix:{prefix}"
                # Fuzzy: project name substring in filename
                pn = proj_name.lower()
                if len(pn) >= 4 and pn in fn_lower:
                    return proj_name, proj_info.get("category", ""), f"filename_fuzzy:{filename}"

    # --- Tier 7: Title patterns (on semantic_title) ---
    # For tool-apps the tool's own name has already been removed from the
    # YAML, so matching on the (possibly suffix-stripped) title is safe.
    for proj_name, proj_info in projects.items():
        for pattern in proj_info.get("patterns", []):
            if fnmatch.fnmatch(sem_lower, pattern.lower()):
                reason = "title_pattern_semantic" if is_tool_app else "title_pattern"
                return proj_name, proj_info.get("category", ""), reason

    # --- Tier 8: URL patterns — skipped for tool-apps ---
    if not is_tool_app and url_lower:
        for proj_name, proj_info in projects.items():
            for pattern in proj_info.get("url_patterns", []):
                if fnmatch.fnmatch(url_lower, pattern.lower()):
                    return proj_name, proj_info.get("category", ""), "url_pattern"

    # --- Tier 9: Terminal signal matching (CWD, command, files) ---
    if _is_terminal(app_name, app_category) and title:
        parsed = _parse_terminal_title(title)
        cwd = parsed["cwd"].lower()
        cmd = parsed["command"].lower()
        for proj_name, proj_info in projects.items():
            for d in proj_info.get("directories", []):
                if fnmatch.fnmatch(cwd, d.lower()):
                    return proj_name, proj_info.get("category", ""), f"terminal_cwd:{cwd}"
            for c in proj_info.get("commands", []):
                if fnmatch.fnmatch(cmd, c.lower()):
                    return proj_name, proj_info.get("category", ""), f"terminal_cmd:{cmd}"
            for f in proj_info.get("files", []):
                if fnmatch.fnmatch(cmd, f.lower()):
                    return proj_name, proj_info.get("category", ""), f"terminal_file:{cmd}"

    # --- Tier 10: IDE signal matching ---
    if app_category == "IDE" and title:
        segments = _parse_ide_title(title)
        for segment in segments:
            seg_lower = segment.lower().strip("~/")
            for proj_name, proj_info in projects.items():
                for d in proj_info.get("directories", []):
                    if d.lower() in seg_lower:
                        return proj_name, proj_info.get("category", ""), f"ide_dir:{d}"
                if proj_name.lower() in seg_lower:
                    return proj_name, proj_info.get("category", ""), f"ide_name:{proj_name}"

    # --- Tier 11: Clipboard keywords (privacy-sensitive, never logged) ---
    if clipboard_text:
        cb_lower = clipboard_text.lower()
        for proj_name, proj_info in projects.items():
            for kw in proj_info.get("clipboard_keywords", []):
                if kw and kw.lower() in cb_lower:
                    return proj_name, proj_info.get("category", ""), "clipboard_kw"

    # --- Tier 12: Single-word directory name (Finder etc.) ---
    if semantic_title and " " not in semantic_title.strip():
        tc = semantic_title.strip().lower()
        if tc and len(tc) >= 3:
            for proj_name, proj_info in projects.items():
                for d in proj_info.get("directories", []):
                    if fnmatch.fnmatch(tc, d.lower()):
                        return proj_name, proj_info.get("category", ""), f"dir_name:{tc}"

    # --- Tier 13: Ambient parallel window titles (only for tool-apps) ---
    # Background windows are weak evidence: a dev server left running in a
    # terminal says little about the foreground app. Use them only if all
    # recognised windows agree.
    if is_tool_app and ambient_titles:
        votes: dict[str, tuple[str, str]] = {}
        for amb in ambient_titles:
            amb_str = _safe_str(amb)
            if not amb_str:
                continue
            amb_folder = _extract_project_folder(amb_str, roots)
            if amb_folder:
                name, category = _project_for_folder(amb_folder, projects)
                votes.setdefault(name, (category, amb_str))
                continue
            amb_lower = _strip_project_roots(amb_str, roots).lower()
            for proj_name, proj_info in projects.items():
                if any(fnmatch.fnmatch(amb_lower, pat.lower()) for pat in proj_info.get("patterns", [])):
                    votes.setdefault(proj_name, (proj_info.get("category", ""), amb_str))
                    break
        if len(votes) == 1:
            name, (category, amb_str) = next(iter(votes.items()))
            return name, category, f"ambient:{amb_str[:40]}"

    if is_tool_app:
        return default, "", "tool_app_unresolved"
    return default, "", "default"


def assign_projects_by_topic(
    sessions: list[dict],
    projects: dict[str, dict],
    default_project: str = "Other",
) -> int:
    """Assign unresolved sessions to projects based on LLM-generated topics.

    Applies ONLY to sessions that would otherwise use the default project
    ("Other") or be marked tool_app_unresolved. Stronger signals such as Git,
    URL, title, directory, and inheritance retain priority. Matches each
    project's ``topics`` glob against the session topic case-insensitively.

    Must run AFTER ``extract_topics`` because ``topic`` is empty beforehand.
    Returns the number of newly assigned sessions.
    """
    # (proj_name, category, topic_glob_lower) in project order
    rules = []
    for proj_name, info in sorted(projects.items(), key=lambda kv: _is_activity(kv[1])):
        if not isinstance(info, dict):
            continue
        for pat in info.get("topics") or []:
            rules.append((proj_name, info.get("category", ""), str(pat).lower()))
    if not rules:
        return 0

    n = 0
    for s in sessions:
        if not _is_unresolved(s, default_project):
            continue
        topic = str(s.get("topic") or "").strip().lower()
        if not topic:
            continue
        for proj_name, category, glob in rules:
            if fnmatch.fnmatch(topic, glob):
                if _is_activity(projects[proj_name]):
                    s["activity"] = proj_name
                else:
                    s["project"] = proj_name
                s["category"] = category
                # sanitize_session_for_report reads _match_reason for the
                # persisted match_reason. Set both so stats and the raw session
                # contain the same reason.
                reason = f"topic:{topic[:40]}"
                s["match_reason"] = reason
                s["_match_reason"] = reason
                n += 1
                break
    return n


# ---------------------------------------------------------------------------
# Data Loading
# ---------------------------------------------------------------------------


def load_snapshots(date: datetime) -> pd.DataFrame:
    """Load a single day's JSONL into a DataFrame."""
    path = SNAPSHOTS_DIR / f"{date.strftime('%Y-%m-%d')}.jsonl"
    if not path.exists():
        log.warning("No data for %s", date.strftime("%Y-%m-%d"))
        return pd.DataFrame()
    df = pd.read_json(path, lines=True)
    if df.empty:
        return df
    df["ts"] = pd.to_datetime(df["ts"], utc=True).dt.tz_convert(TZ)
    df = df.sort_values("ts").reset_index(drop=True)
    return df


def load_date_range(start: datetime, end: datetime) -> pd.DataFrame:
    """Load all JSONL files in a date range (inclusive)."""
    frames = []
    d = start
    while d <= end:
        day_df = load_snapshots(d)
        if not day_df.empty:
            frames.append(day_df)
        d += timedelta(days=1)
    if not frames:
        return pd.DataFrame()
    return pd.concat(frames, ignore_index=True).sort_values("ts").reset_index(drop=True)


# ---------------------------------------------------------------------------
# Flatten nested snapshot fields
# ---------------------------------------------------------------------------


def flatten_df(df: pd.DataFrame) -> pd.DataFrame:
    """Extract nested fields into flat columns."""
    if df.empty:
        return df

    # active_app
    aa = pd.json_normalize(df["active_app"].tolist()).add_prefix("app_")
    aa.index = df.index
    df = pd.concat([df, aa], axis=1)

    # input
    inp = pd.json_normalize(df["input"].tolist()).add_prefix("input_")
    inp.index = df.index
    df = pd.concat([df, inp], axis=1)

    # clipboard
    cb = pd.json_normalize(df["clipboard"].tolist()).add_prefix("clip_")
    cb.index = df.index
    df = pd.concat([df, cb], axis=1)

    # system
    sys_norm = pd.json_normalize(df["system"].tolist()).add_prefix("sys_")
    sys_norm.index = df.index
    df = pd.concat([df, sys_norm], axis=1)

    # media (can be None)
    media_records = []
    for m in df["media"]:
        if m is None:
            media_records.append({})
        else:
            media_records.append(m)
    med = pd.json_normalize(media_records).add_prefix("media_")
    med.index = df.index
    df = pd.concat([df, med], axis=1)

    # git (can be None)
    if "git" in df.columns:
        git_records = [g if g else {} for g in df["git"]]
        git_norm = pd.json_normalize(git_records).add_prefix("git_")
        git_norm.index = df.index
        df = pd.concat([df, git_norm], axis=1)

    # calendar (can be None)
    if "calendar" in df.columns:
        cal_records = [c if c else {} for c in df["calendar"]]
        cal_norm = pd.json_normalize(cal_records).add_prefix("cal_")
        cal_norm.index = df.index
        df = pd.concat([df, cal_norm], axis=1)

    # sleep_wake — keep as-is (list or None), no flattening needed
    # The column is used directly by _row_has_sleep_wake()

    # visible_windows → ambient_titles (list of non-active window titles)
    def _ambient_from_windows(wins):
        if not isinstance(wins, list):
            return []
        out = []
        for w in wins:
            if not isinstance(w, dict):
                continue
            if w.get("is_active"):
                continue
            t = str(w.get("title") or "").strip()
            if not t or len(t) < 3:
                continue
            if t not in out:
                out.append(t)
            if len(out) >= 5:
                break
        return out

    if "visible_windows" in df.columns:
        df["ambient_titles"] = df["visible_windows"].apply(_ambient_from_windows)
    else:
        df["ambient_titles"] = [[] for _ in range(len(df))]

    # Ensure clip_text_sample column exists (may be absent in older snapshots)
    if "clip_text_sample" not in df.columns:
        df["clip_text_sample"] = ""

    return df


# ---------------------------------------------------------------------------
# Session Detection
# ---------------------------------------------------------------------------


def detect_sessions(df: pd.DataFrame, cfg: dict,
                    agents: "AgentActivity | None" = None) -> list[dict]:
    """Group consecutive snapshots into sessions based on app, title similarity, and idle gap.

    Uses a two-tier merging strategy to reduce fragmentation:
    - Tier 1: Same app + small gap → always merge (covers rapid tab switching)
    - Tier 2: Same app + larger gap → require title similarity
    Sleep/wake events always force a session split.
    """
    if df.empty:
        return []

    agg_cfg = cfg.get("aggregator", {})
    idle_threshold = agg_cfg.get("idle_threshold_seconds", 120)
    fuzzy_threshold = agg_cfg.get("fuzzy_match_threshold", 0.7) * 100  # rapidfuzz uses 0-100
    same_app_grace = agg_cfg.get("same_app_grace_period_seconds", 30)
    min_snapshots = agg_cfg.get("min_session_snapshots", 2)

    projects, default_project, app_categories, tool_ctx = load_patterns()
    tool_ctx["agents"] = agents
    interval = cfg.get("collector", {}).get("interval_seconds", 10)

    sessions: list[dict] = []
    current: dict[str, Any] | None = None

    for _, row in df.iterrows():
        app_name = _safe_str(row.get("app_name"))
        title = _safe_str(row.get("app_window_title"))
        ts = row["ts"]
        identity = None  # matched lazily, only for rows merged into a session

        if current is None:
            current = _new_session(row, projects, default_project, app_categories, tool_ctx)
            continue

        # Sleep/wake event → always split
        has_gap = _row_has_sleep_wake(row)

        time_gap = (ts - current["_last_ts"]).total_seconds()
        same_app = app_name == current["app_name"]
        title_similar = levenshtein_ratio(title, current["_last_title"]) >= fuzzy_threshold
        idle_kb = row.get("input_idle_seconds_keyboard", 0) or 0
        idle_ms = row.get("input_idle_seconds_mouse", 0) or 0
        is_idle = min(idle_kb, idle_ms) > idle_threshold

        if has_gap:
            # Force split on sleep/wake gap
            sessions.append(_finalize_session(current, interval, min_snapshots))
            current = _new_session(row, projects, default_project, app_categories, tool_ctx)
        elif same_app and time_gap < same_app_grace and not is_idle:
            # Tier 1: same app + small gap → merge (tab switching)
            current["end"] = ts
            current["_titles"].append(title)
            _accumulate_session(current, row, interval)
            identity = _row_identity(row, projects, default_project, app_categories, tool_ctx)
        elif same_app and title_similar and time_gap < idle_threshold and not is_idle:
            # Tier 2: same app + larger gap → require title similarity
            current["end"] = ts
            current["_titles"].append(title)
            _accumulate_session(current, row, interval)
            identity = _row_identity(row, projects, default_project, app_categories, tool_ctx)
        else:
            # Different app, long gap, or idle → split
            sessions.append(_finalize_session(current, interval, min_snapshots))
            current = _new_session(row, projects, default_project, app_categories, tool_ctx)

        if identity:
            current["_identities"].append(identity)

    if current is not None:
        sessions.append(_finalize_session(current, interval, min_snapshots))

    # Post-process: absorb micro-sessions into neighbours
    if min_snapshots > 1 and len(sessions) > 1:
        sessions = _merge_micro_sessions(sessions, min_snapshots, interval)

    return sessions


def _row_has_sleep_wake(row: pd.Series) -> bool:
    """Check if a snapshot row contains sleep/wake events."""
    val = row.get("sleep_wake")
    if val is None:
        return False
    if isinstance(val, float) and math.isnan(val):
        return False
    if isinstance(val, list) and len(val) > 0:
        return True
    return False


def _merge_micro_sessions(sessions: list[dict], min_snapshots: int, interval: int) -> list[dict]:
    """Absorb sessions with fewer than *min_snapshots* into the preceding session.

    The predecessor's identity (app, project, title) wins; only time and
    interaction counts from the micro-session are absorbed. This lets brief
    focus-flashes from helper processes (menubar, dialogs) disappear into
    whatever the user was actually doing before.
    """
    merged: list[dict] = []
    for s in sessions:
        if s["snapshot_count"] < min_snapshots and merged:
            prev = merged[-1]
            prev["end"] = s["end"]
            prev["duration_seconds"] = (
                pd.Timestamp(prev["end"]) - pd.Timestamp(prev["start"])
            ).total_seconds()
            prev["snapshot_count"] += s["snapshot_count"]
            prev["keystrokes_total"] += s["keystrokes_total"]
            prev["mouse_clicks_total"] += s["mouse_clicks_total"]
            prev["scroll_events_total"] += s["scroll_events_total"]
            for sp in s.get("screenshot_paths", []) or []:
                if sp not in prev.setdefault("screenshot_paths", []):
                    prev["screenshot_paths"].append(sp)
            # Recalculate intensity
            dur = max(prev["duration_seconds"], float(max(min_snapshots - 1, 1) * interval))
            raw = (prev["keystrokes_total"] + prev["mouse_clicks_total"]) / dur
            prev["intensity_score"] = round(min(10.0, raw * 10), 1)
        else:
            merged.append(s)
    return merged


def _row_identity(row: pd.Series, projects: dict, default_project: str,
                  app_categories: dict[str, list[str]] | None = None,
                  tool_ctx: "dict | None" = None) -> dict:
    """What a single snapshot says about project, area and activity."""
    title = _safe_str(row.get("app_window_title"))
    url = _safe_str(row.get("app_url"))
    app_name = _safe_str(row.get("app_name"))
    app_cat = match_app_category(app_name, app_categories or {})
    git_repo_val = _safe_str(row.get("git_repo"))
    git_branch_val = _safe_str(row.get("git_branch"))
    cal_event_val = _safe_str(row.get("cal_event_title"))
    clip_text_val = _safe_str(row.get("clip_text_sample"))
    ambient = row.get("ambient_titles")
    if isinstance(ambient, float) and math.isnan(ambient):
        ambient = []
    if ambient is None:
        ambient = []
    if not isinstance(ambient, (list, tuple)):
        ambient = []
    agents = (tool_ctx or {}).get("agents")
    roots = (tool_ctx or {}).get("project_roots", ())
    folder = ""
    if agents is not None:
        cwd = agents.folder_for(app_name, title, row["ts"].timestamp())
        folder = project_folder(cwd, roots) if cwd else ""
    if folder:
        # The agent's working directory beats anything a window title suggests
        (proj, cat), reason = _project_for_folder(folder, projects), f"agent_cwd:{folder}"
    else:
        proj, cat, reason = match_project(
            title, projects, default_project,
            url=url, app_name=app_name,
            git_repo=git_repo_val, app_category=app_cat,
            git_branch=git_branch_val,
            calendar_event=cal_event_val,
            clipboard_text=clip_text_val,
            ambient_titles=ambient,
            tool_ctx=tool_ctx or {},
        )
    info = projects.get(proj) or {}
    activity = area = ""
    if _is_activity(info):
        proj, activity = default_project, proj
    elif info.get("areas"):
        area = match_area(info, title, url, roots, folder)
    return {
        "project": proj,
        "area": area,
        "activity": activity,
        "category": cat,
        "_match_reason": reason,
        "app_category": app_cat,
        "app_subcategory": categories.app_subcategory(app_cat, app_name, cat),
    }


def _choose_identity(identities: list[dict], default_project: str = "Other",
                     min_share: float = 1 / 3) -> dict:
    """Pick the identity that covers most of a session.

    One session can span many browser tabs, so the first tab must not decide
    alone. The most frequent project or activity wins if it covers at least
    *min_share* of the snapshots; otherwise the session stays unclear.
    """
    def key(i: dict) -> tuple[str, str]:
        return i["project"], i["activity"]

    votes = Counter(key(i) for i in identities if i["activity"] or i["project"] != default_project)
    if votes:
        best, n = votes.most_common(1)[0]
        if n / len(identities) >= min_share:
            same = [i for i in identities if key(i) == best]
            area = Counter(i["area"] for i in same).most_common(1)[0][0]
            return next(i for i in same if i["area"] == area)
    unclear = [i for i in identities if key(i) == (default_project, "")]
    if unclear:
        return unclear[0]
    return {**identities[0], "project": default_project, "area": "", "activity": "",
            "category": "", "_match_reason": "mixed"}


def _new_session(row: pd.Series, projects: dict, default_project: str,
                  app_categories: dict[str, list[str]] | None = None,
                  tool_ctx: "dict | None" = None) -> dict:
    identity = _row_identity(row, projects, default_project, app_categories, tool_ctx)
    title = _safe_str(row.get("app_window_title"))
    url = _safe_str(row.get("app_url"))
    app_name = _safe_str(row.get("app_name"))
    cal_event_val = _safe_str(row.get("cal_event_title"))
    clip_text_val = _safe_str(row.get("clip_text_sample"))
    ambient = row.get("ambient_titles")
    if not isinstance(ambient, (list, tuple)):
        ambient = []
    return {
        **identity,
        "_identities": [identity],
        "_default_project": default_project,
        "start": row["ts"],
        "end": row["ts"],
        "app_name": row.get("app_name") or "",
        "app_bundle_id": row.get("app_bundle_id") or "",
        "_titles": [title],
        "_last_title": title,
        "_last_ts": row["ts"],
        "_is_tool_app": _is_tool_app(app_name, url, tool_ctx or {}),
        "keystrokes_total": _safe_int(row.get("input_keystrokes")),
        "mouse_clicks_total": _safe_int(row.get("input_mouse_clicks_left"))
                              + _safe_int(row.get("input_mouse_clicks_right")),
        "scroll_events_total": _safe_int(row.get("input_scroll_events")),
        "_clipboard_events": [],
        "_media_snapshots": [],
        "_snapshot_count": 1,
        "_urls": [url] if url and pd.notna(url) else [],
        "_git_repo": row.get("git_repo", ""),
        "_git_branch": row.get("git_branch", ""),
        "_cal_event": cal_event_val,
        "_clip_text_samples": [clip_text_val] if clip_text_val else [],
        "_ambient_titles": list(ambient) if ambient else [],
        "_screenshot_paths": (
            [row.get("screenshot_path")]
            if isinstance(row.get("screenshot_path"), str) and row.get("screenshot_path")
            else []
        ),
    }


def _accumulate_session(session: dict, row: pd.Series, interval: int) -> None:
    session["_last_title"] = _safe_str(row.get("app_window_title"))
    session["_last_ts"] = row["ts"]
    session["keystrokes_total"] += _safe_int(row.get("input_keystrokes"))
    session["mouse_clicks_total"] += _safe_int(row.get("input_mouse_clicks_left")) \
                                     + _safe_int(row.get("input_mouse_clicks_right"))
    session["scroll_events_total"] += _safe_int(row.get("input_scroll_events"))
    session["_snapshot_count"] += 1

    # URLs
    url = row.get("app_url", "")
    if url and pd.notna(url):
        session["_urls"].append(url)

    # Git
    git_repo = row.get("git_repo", "")
    if git_repo and pd.notna(git_repo):
        session["_git_repo"] = git_repo
        session["_git_branch"] = row.get("git_branch", "")

    # Clipboard events
    if row.get("clip_changed"):
        session["_clipboard_events"].append({
            "source_app": row.get("clip_source_app", ""),
            "type": row.get("clip_type", ""),
            "length": _safe_int(row.get("clip_length")),
        })

    # Media
    media_title = row.get("media_title")
    if media_title and pd.notna(media_title):
        session["_media_snapshots"].append({
            "title": media_title,
            "artist": row.get("media_artist", ""),
            "app": row.get("media_app", ""),
            "service": row.get("media_service", ""),
        })

    # Calendar event (most recent wins)
    cal_event = row.get("cal_event_title")
    if cal_event and pd.notna(cal_event):
        session["_cal_event"] = _safe_str(cal_event)

    # Clipboard text samples (privacy-sensitive: never written to reports)
    clip_text = row.get("clip_text_sample")
    if clip_text and pd.notna(clip_text):
        lst = session.setdefault("_clip_text_samples", [])
        if len(lst) < 20:
            lst.append(_safe_str(clip_text))

    # Ambient titles from parallel windows
    amb = row.get("ambient_titles")
    if isinstance(amb, (list, tuple)) and amb:
        bag = session.setdefault("_ambient_titles", [])
        for t in amb:
            t_str = _safe_str(t)
            if t_str and t_str not in bag and len(bag) < 20:
                bag.append(t_str)

    # Screenshot path (one PNG per snapshot when capture is enabled)
    sp = row.get("screenshot_path")
    if isinstance(sp, str) and sp:
        paths = session.setdefault("_screenshot_paths", [])
        if sp not in paths:
            paths.append(sp)


def _finalize_session(session: dict, interval: int, min_snapshots: int) -> dict:
    duration = (session["end"] - session["start"]).total_seconds()
    # Minimum duration = real span of a min_session_snapshots-long session:
    # (min_snapshots - 1) * interval (first snapshot at t=0, last at t=(N-1)*interval).
    min_duration = float(max(min_snapshots - 1, 1) * interval)
    if duration < min_duration:
        duration = min_duration

    session.update(_choose_identity(session["_identities"], session["_default_project"]))

    # Most common title
    title_counts = Counter(session["_titles"])
    window_title = title_counts.most_common(1)[0][0] if title_counts else ""

    # Intensity score: (keystrokes + clicks) / duration, normalized to 0-10
    raw_intensity = (session["keystrokes_total"] + session["mouse_clicks_total"]) / duration
    intensity_score = min(10.0, raw_intensity * 10)

    # Parallel media: most common
    parallel_media = None
    if session["_media_snapshots"]:
        media_titles = [m["title"] for m in session["_media_snapshots"]]
        most_common_media = Counter(media_titles).most_common(1)[0][0]
        for m in session["_media_snapshots"]:
            if m["title"] == most_common_media:
                parallel_media = m
                break

    # Most common URL
    urls = [u for u in session.get("_urls", []) if u]
    url = Counter(urls).most_common(1)[0][0] if urls else None

    # Git info
    git_repo = session.get("_git_repo", "")
    git_branch = session.get("_git_branch", "")

    result = {
        "start": session["start"].isoformat(),
        "end": session["end"].isoformat(),
        "duration_seconds": round(duration),
        "app_name": session["app_name"],
        "app_bundle_id": session["app_bundle_id"],
        "app_category": session.get("app_category", "Other"),
        "app_subcategory": session.get("app_subcategory", ""),
        "window_title": window_title,
        "project": session["project"],
        "area": session.get("area", ""),
        "activity": session.get("activity", ""),
        "category": categories.canonical(session["category"]),
        "match_reason": session.get("_match_reason", ""),
        "is_tool_app": bool(session.get("_is_tool_app", False)),
        "topic": session.get("topic", ""),
        "topic_long": session.get("topic_long", ""),
        "screenshot_paths": list(session.get("_screenshot_paths", [])),
        "motivation_message": session.get("motivation_message", ""),
        # Privacy-sensitive: stripped by sanitize_session_for_report before write
        "_clip_text_samples": list(session.get("_clip_text_samples", [])),
        "_ambient_titles": list(session.get("_ambient_titles", [])),
        "keystrokes_total": session["keystrokes_total"],
        "mouse_clicks_total": session["mouse_clicks_total"],
        "scroll_events_total": session["scroll_events_total"],
        "intensity_score": round(intensity_score, 1),
        "clipboard_events": session["_clipboard_events"],
        "parallel_media": parallel_media,
        "snapshot_count": session["_snapshot_count"],
    }
    if url:
        result["url"] = url
        # Web category classification for browser sessions
        if session.get("app_category") == "Browser":
            wc_main, wc_sub = classify_url(url)
            result["web_category"] = wc_main
            result["web_subcategory"] = wc_sub
    # Canonical activity category from the shared pool — inherited by the
    # session's topic (project category → web category → tool bridge).
    result["activity_category"] = categories.derive_activity_category(result)
    if git_repo:
        result["git_repo"] = git_repo
        result["git_branch"] = git_branch
    cal_ev = session.get("_cal_event")
    if cal_ev:
        result["calendar_event"] = cal_ev
    return result


# ---------------------------------------------------------------------------
# Temporal Context Propagation
# ---------------------------------------------------------------------------


def _find_nearby_project(sessions: list[dict], idx: int, direction: int,
                          max_gap_sec: float) -> tuple[str, str] | None:
    """Find the nearest non-Other project in the given direction.

    Returns (project, category) or None if no match within *max_gap_sec*.
    """
    anchor_ts = sessions[idx]["start"] if direction < 0 else sessions[idx]["end"]
    i = idx + direction
    while 0 <= i < len(sessions):
        s = sessions[i]
        if s.get("project", "Other") != "Other":
            # Check time distance
            ref_ts = s["end"] if direction < 0 else s["start"]
            try:
                gap = abs(pd.Timestamp(anchor_ts) - pd.Timestamp(ref_ts)).total_seconds()
            except Exception:
                gap = 9999
            if gap <= max_gap_sec:
                return s["project"], s.get("category", "")
            return None  # too far
        i += direction
    return None


_PRIVATE_SESSION_KEYS = {
    # Raw clipboard samples — never leak to disk / reports.
    "_clip_text_samples",
    # Raw parallel-window titles — may contain unrelated PII.
    "_ambient_titles",
    # Internal flags used only within aggregator passes.
    "_match_reason",
    "_is_tool_app",
    "_cal_event",
    "_context_propagated",
}


def sanitize_session_for_report(session: dict) -> dict:
    """Strip privacy-sensitive fields before writing a session to disk.

    - Drops clipboard text samples entirely.
    - Drops raw ambient window titles (keeps only a count).
    - Keeps ``match_reason`` because we already populate it via an
      allow-listed, structured form (``git_repo:…``, ``filename:…`` etc.).
    """
    ambient = session.get("_ambient_titles") or []
    clip = session.get("_clip_text_samples") or []
    out = {k: v for k, v in session.items() if k not in _PRIVATE_SESSION_KEYS}
    out["ambient_window_count"] = len(ambient)
    out["clipboard_sample_count"] = len(clip)
    return out


def _is_unresolved(session: dict, default_project: str = "Other") -> bool:
    """True if this session should be considered for project inheritance.

    Eligible: projects that fell through to default (Other) or tool-app
    sessions that haven't been resolved by a content-level signal yet.
    A tool-app session that already carries an inherited or content-based
    match_reason is considered resolved and will not be touched again.
    """
    if session.get("activity"):
        return False  # known activity without a project
    proj = session.get("project", default_project)
    if proj == default_project or str(proj).startswith("Other"):
        return True
    if session.get("is_tool_app") or session.get("_is_tool_app"):
        reason = str(session.get("match_reason", ""))
        # Resolved states: anything that is content- or inheritance-derived.
        if reason and not reason.startswith("tool_app_unresolved"):
            return False
        return True
    return False


def inherit_projects(sessions: list[dict],
                      default_project: str = "Other",
                      sandwich_gap_sec: float = 120.0,
                      sticky_window_sec: float = 20 * 60,
                      sticky_ratio: float = 0.75,
                      projects: "dict[str, dict] | None" = None) -> list[dict]:
    """Two-pass temporal inheritance for tool-app / Other sessions.

    Pass 1 — Sandwich:
      For each unresolved session, find nearest *resolved* neighbours on
      both sides within ``sandwich_gap_sec``. If both exist and match the
      same project → inherit. Single-sided neighbour within the gap is a
      weaker signal and is applied only if the session is a tool-app.

    Pass 2 — Sticky window:
      For each still-unresolved session, look at the last
      ``sticky_window_sec`` of resolved sessions ending before this one.
      If one project covers ≥ ``sticky_ratio`` of that window's total
      duration → inherit.

    With *projects* given, tool-app sessions inherit only from directly
    matched work projects (path folder, or a project declaring directories or
    git_repos). Websites next to a Claude session don't make it theirs, and
    inherited guesses are not passed on.

    Modifies sessions in place and returns them.
    """
    if not sessions:
        return sessions

    def _is_donor(cand: dict, receiver: dict) -> bool:
        if cand.get("activity"):
            return False
        if projects is None or not (receiver.get("is_tool_app") or receiver.get("_is_tool_app")):
            return True
        reason = str(cand.get("match_reason", ""))
        if reason.startswith("inherited"):
            return False
        info = projects.get(cand.get("project")) or {}
        return reason.startswith(("path_folder", "agent_cwd")) or bool(info.get("directories") or info.get("git_repos"))

    def _ts(x):
        return pd.Timestamp(x)

    # --- Pass 1: Sandwich ---
    for i, s in enumerate(sessions):
        if not _is_unresolved(s, default_project):
            continue

        # Nearest resolved neighbours (ignoring other unresolved in between
        # if they're short — but here we just walk until resolved or gap).
        prev_proj = None
        j = i - 1
        while j >= 0:
            if not _is_unresolved(sessions[j], default_project) and _is_donor(sessions[j], s):
                gap = (_ts(s["start"]) - _ts(sessions[j]["end"])).total_seconds()
                if gap <= sandwich_gap_sec:
                    prev_proj = (sessions[j]["project"], sessions[j].get("category", ""))
                break
            j -= 1

        next_proj = None
        k = i + 1
        while k < len(sessions):
            if not _is_unresolved(sessions[k], default_project) and _is_donor(sessions[k], s):
                gap = (_ts(sessions[k]["start"]) - _ts(s["end"])).total_seconds()
                if gap <= sandwich_gap_sec:
                    next_proj = (sessions[k]["project"], sessions[k].get("category", ""))
                break
            k += 1

        if prev_proj and next_proj and prev_proj[0] == next_proj[0]:
            s["project"] = prev_proj[0]
            s["category"] = prev_proj[1]
            s["match_reason"] = f"inherited:sandwich({prev_proj[0]})"
            continue

    # --- Pass 2: Sticky window ---
    for i, s in enumerate(sessions):
        if not _is_unresolved(s, default_project):
            continue
        if not (s.get("is_tool_app") or s.get("_is_tool_app")):
            # Stickiness is mainly for tool-app noise; avoid overreach on Other.
            continue

        window_start_ts = _ts(s["start"]) - pd.Timedelta(seconds=sticky_window_sec)
        totals: dict[str, float] = {}
        cats: dict[str, str] = {}
        total_window = 0.0
        for j in range(i - 1, -1, -1):
            cand = sessions[j]
            if _is_unresolved(cand, default_project):
                continue
            end_ts = _ts(cand["end"])
            if end_ts < window_start_ts:
                break
            start_ts = _ts(cand["start"])
            dur = max(
                0.0,
                (min(end_ts, _ts(s["start"])) - max(start_ts, window_start_ts)).total_seconds(),
            )
            if dur <= 0:
                continue
            # Other activity still counts towards the window, so a short
            # glimpse of a project can't dominate it.
            total_window += dur
            if not _is_donor(cand, s):
                continue
            proj = cand["project"]
            totals[proj] = totals.get(proj, 0.0) + dur
            cats.setdefault(proj, cand.get("category", ""))

        if total_window <= 0 or not totals:
            continue

        dom_proj, dom_dur = max(totals.items(), key=lambda kv: kv[1])
        if dom_dur / total_window >= sticky_ratio:
            s["project"] = dom_proj
            s["category"] = cats.get(dom_proj, "")
            s["match_reason"] = f"inherited:sticky({dom_proj})"

    return sessions


# Backwards-compatible alias — old name kept for external callers.
def propagate_project_context(sessions: list[dict],
                               window_minutes: int = 5) -> list[dict]:
    return inherit_projects(sessions, sandwich_gap_sec=window_minutes * 60)


# ---------------------------------------------------------------------------
# Pandas Calculations
# ---------------------------------------------------------------------------


def aggregate_topics(sessions: list[dict], top_n: int = 12, min_sec: int = 60) -> list[dict]:
    """Aggregate sessions by topic → [{name, sec, pct, project, category, sessions}]."""
    totals: dict[str, int] = {}
    projects: dict[str, tuple[str, int]] = {}
    cats: dict[str, Counter] = {}
    longs: dict[str, tuple[str, int]] = {}
    counts: dict[str, int] = {}
    total_topic_sec = 0
    for s in sessions:
        topic = (s.get("topic") or "").strip()
        if not topic:
            continue
        dur = int(s.get("duration_seconds", 0) or 0)
        totals[topic] = totals.get(topic, 0) + dur
        counts[topic] = counts.get(topic, 0) + 1
        total_topic_sec += dur
        # Prefer the project of the longest session under this topic.
        cur_proj = projects.get(topic)
        if not cur_proj or dur > cur_proj[1]:
            projects[topic] = (s.get("project", ""), dur)
        # Pool category: dominant activity category across the topic's sessions.
        act = s.get("activity_category") or categories.derive_activity_category(s)
        if act and act != "Other":
            cats.setdefault(topic, Counter())[act] += dur
        # Likewise keep the topic_long from the longest session that has one.
        tl = (s.get("topic_long") or "").strip()
        if tl:
            cur_long = longs.get(topic)
            if not cur_long or dur > cur_long[1]:
                longs[topic] = (tl, dur)
    items = [
        {
            "name": t,
            "sec": totals[t],
            "pct": round((totals[t] / total_topic_sec) * 100, 1) if total_topic_sec else 0,
            "project": projects[t][0],
            "category": cats[t].most_common(1)[0][0] if cats.get(t) else "Other",
            "topic_long": longs.get(t, ("", 0))[0],
            "sessions": counts[t],
        }
        for t in totals
        if totals[t] >= min_sec
    ]
    items.sort(key=lambda x: x["sec"], reverse=True)
    return items[:top_n]


def _activity_rows(sdf: pd.DataFrame) -> list[dict]:
    """Time without a project: known activities, then the unclear rest."""
    if sdf.empty or "project" not in sdf.columns:
        return []
    rest = sdf[sdf["project"].str.startswith("Other", na=False)]
    if rest.empty:
        return []
    # Session files written before activities existed have no such column
    labels = (rest["activity"] if "activity" in rest.columns else pd.Series("", index=rest.index))
    grouped = rest.groupby(labels.fillna(""))["duration_seconds"].agg(["sum", "count"])
    rows = [{"activity": name, "total_seconds": r["sum"], "session_count": int(r["count"])}
            for name, r in grouped.iterrows()]
    return sorted(rows, key=lambda r: (r["activity"] == "", -r["total_seconds"]))


def _area_rows(sdf: pd.DataFrame) -> dict[str, list[tuple[str, float]]]:
    """Project → [(area, seconds)], longest first."""
    if sdf.empty or "area" not in sdf.columns:
        return {}
    named = sdf[sdf["area"].fillna("") != ""]
    out: dict[str, list[tuple[str, float]]] = {}
    if not named.empty:
        sums = named.groupby(["project", "area"])["duration_seconds"].sum().sort_values(ascending=False)
        for (proj, area), sec in sums.items():
            out.setdefault(proj, []).append((area, sec))
    return out


def _render_activities(rows: list[dict], total_sec: float) -> list[str]:
    if not rows:
        return []
    lines = ["## Activities Without Project", "| Activity | Time | Share | Sessions |",
             "|----------|------|--------|----------|"]
    for r in rows:
        lines.append(f"| {r['activity'] or '*Unclear*'} | {fmt_duration(r['total_seconds'])} "
                     f"| {pct_str(r['total_seconds'] / max(total_sec, 1))} | {r['session_count']} |")
    return lines + [""]


def _top_project(sdf: pd.DataFrame) -> str:
    """Project with the most time, ignoring time without a project."""
    named = sdf[~sdf["project"].str.startswith("Other", na=False)]
    return "—" if named.empty else named.groupby("project")["duration_seconds"].sum().idxmax()


def calc_daily_stats(df: pd.DataFrame, sessions: list[dict], cfg: Optional[dict] = None) -> dict:
    """Compute all daily statistics from DataFrame and sessions."""
    stats: dict[str, Any] = {}
    if cfg is None:
        cfg = {}
    if df.empty or not sessions:
        return stats

    sdf = pd.DataFrame(sessions)
    sdf["start_dt"] = pd.to_datetime(sdf["start"], format="ISO8601")
    sdf["end_dt"] = pd.to_datetime(sdf["end"], format="ISO8601")
    sdf["start_hour"] = sdf["start_dt"].dt.hour

    # Filter out lock-screen / inactive apps from active time stats
    active_sdf = sdf[~sdf["app_name"].isin(INACTIVE_APPS)]

    # --- Overview ---
    total_active_sec = active_sdf["duration_seconds"].sum()
    first_ts = active_sdf["start_dt"].min() if not active_sdf.empty else sdf["start_dt"].min()
    last_ts = active_sdf["end_dt"].max() if not active_sdf.empty else sdf["end_dt"].max()
    focus_sessions = active_sdf[active_sdf["duration_seconds"] > 1500]
    focus_count = len(focus_sessions)
    focus_total_sec = focus_sessions["duration_seconds"].sum() if focus_count > 0 else 0

    # App switches in raw data (exclude loginwindow from switch counting)
    active_df = df[~df["app_name"].isin(INACTIVE_APPS)]
    app_switches = (active_df["app_name"] != active_df["app_name"].shift(1)).sum() - 1
    app_switches = max(0, app_switches)
    hours_span = max(1, (last_ts - first_ts).total_seconds() / 3600)
    switches_per_hour = round(app_switches / hours_span)

    # Idle ratio
    idle_threshold = 30
    idle_kb = df.get("input_idle_seconds_keyboard", pd.Series(dtype=float))
    idle_ms = df.get("input_idle_seconds_mouse", pd.Series(dtype=float))
    if not idle_kb.empty and not idle_ms.empty:
        idle_snapshots = ((idle_kb > idle_threshold) & (idle_ms > idle_threshold)).sum()
        idle_ratio = idle_snapshots / len(df) if len(df) > 0 else 0
    else:
        idle_ratio = 0

    # Parallel media ratio
    media_while_working = 0
    for _, row in df.iterrows():
        mt = row.get("media_title")
        if mt and pd.notna(mt):
            media_app = row.get("media_app", "")
            active_app = row.get("app_name", "")
            if media_app != active_app:
                media_while_working += 1
    media_ratio = media_while_working / len(df) if len(df) > 0 else 0

    stats["overview"] = {
        "total_active_seconds": int(total_active_sec),
        "time_range_start": first_ts.strftime("%H:%M"),
        "time_range_end": last_ts.strftime("%H:%M"),
        "focus_session_count": focus_count,
        "focus_total_seconds": int(focus_total_sec),
        "app_switches": int(app_switches),
        "switches_per_hour": int(switches_per_hour),
        "idle_ratio": round(idle_ratio, 2),
        "media_ratio": round(media_ratio, 2),
    }

    # --- Project distribution (excluding inactive apps, excluding unmatched) ---
    matched_sdf = active_sdf[~active_sdf["project"].str.startswith("Other", na=False)] if "project" in active_sdf.columns else active_sdf
    if not matched_sdf.empty:
        proj_group = matched_sdf.groupby("project").agg(
            total_seconds=("duration_seconds", "sum"),
            session_count=("duration_seconds", "count"),
            avg_duration=("duration_seconds", "mean"),
            avg_intensity=("intensity_score", "mean"),
        ).sort_values("total_seconds", ascending=False)
        proj_group["pct"] = proj_group["total_seconds"] / max(total_active_sec, 1)
        stats["projects"] = proj_group.reset_index().to_dict("records")
    else:
        stats["projects"] = []
    stats["areas"] = _area_rows(active_sdf)
    stats["activities"] = _activity_rows(active_sdf)

    # --- Topic distribution (from topic-LLM) ---
    stats["topics"] = aggregate_topics(sessions, top_n=15, min_sec=60)

    # --- App category distribution (excluding inactive apps) ---
    if "app_category" in active_sdf.columns:
        cat_group = active_sdf.groupby("app_category").agg(
            total_seconds=("duration_seconds", "sum"),
            session_count=("duration_seconds", "count"),
        ).sort_values("total_seconds", ascending=False)
        cat_group["pct"] = cat_group["total_seconds"] / max(total_active_sec, 1)
        stats["app_categories"] = cat_group.reset_index().to_dict("records")
    else:
        stats["app_categories"] = []

    # --- App subcategory distribution (excluding inactive apps) ---
    if "app_category" in active_sdf.columns and "app_subcategory" in active_sdf.columns:
        sub_group = active_sdf.groupby(["app_category", "app_subcategory"]).agg(
            total_seconds=("duration_seconds", "sum"),
            session_count=("duration_seconds", "count"),
        ).sort_values("total_seconds", ascending=False)
        sub_group["pct"] = sub_group["total_seconds"] / max(total_active_sec, 1)
        stats["app_subcategories"] = sub_group.reset_index().to_dict("records")
    else:
        stats["app_subcategories"] = []

    # --- App usage (excluding inactive apps) ---
    app_agg = {
        "total_seconds": ("duration_seconds", "sum"),
        "top_project": ("project", lambda x: x.mode().iloc[0] if len(x.mode()) > 0 else ""),
    }
    if "app_category" in active_sdf.columns:
        app_agg["app_category"] = ("app_category", "first")
    app_group = active_sdf.groupby("app_name").agg(**app_agg).sort_values("total_seconds", ascending=False)
    app_group["pct"] = app_group["total_seconds"] / max(total_active_sec, 1)
    stats["apps"] = app_group.reset_index().to_dict("records")

    # --- Timeline (excluding inactive apps) ---
    stats["timeline"] = [s for s in sessions if s.get("app_name") not in INACTIVE_APPS]

    # --- Parallel media ---
    media_entries = []
    for s in sessions:
        if s.get("parallel_media"):
            media_entries.append({
                "start": s["start"],
                "end": s["end"],
                "media": s["parallel_media"],
                "app": s["app_name"],
            })
    stats["parallel_media"] = media_entries

    # --- Input analysis ---
    if "input_keystrokes" in df.columns:
        hourly_keys = df.groupby(df["ts"].dt.hour)["input_keystrokes"].sum()
        stats["hourly_keystrokes"] = {int(h): int(v) for h, v in hourly_keys.items()}
    else:
        stats["hourly_keystrokes"] = {}

    total_keystrokes = int(df.get("input_keystrokes", pd.Series([0])).sum())
    total_clicks = int(df.get("input_mouse_clicks_left", pd.Series([0])).sum()) + \
                   int(df.get("input_mouse_clicks_right", pd.Series([0])).sum())
    stats["input"] = {
        "total_keystrokes": total_keystrokes,
        "total_clicks": total_clicks,
        "peak_hour": int(max(stats["hourly_keystrokes"], key=stats["hourly_keystrokes"].get)) if stats["hourly_keystrokes"] else 0,
    }

    # --- Clipboard transfers ---
    clip_transfers: dict[str, int] = {}
    for s in sessions:
        for ce in s.get("clipboard_events", []):
            src = ce.get("source_app", "Unknown")
            dst = s["app_name"]
            key = f"{src} → {dst}"
            clip_transfers[key] = clip_transfers.get(key, 0) + 1
    stats["clipboard_transfers"] = [
        {"route": k, "count": v}
        for k, v in sorted(clip_transfers.items(), key=lambda x: -x[1])
    ]

    # --- Patterns ---
    patterns = []
    if focus_count > 0:
        longest_focus = focus_sessions.loc[focus_sessions["duration_seconds"].idxmax()]
        patterns.append(
            f"Longest focus session: {fmt_duration(longest_focus['duration_seconds'])} "
            f"({longest_focus['app_name']} — {longest_focus['project']})"
        )
    # Highest app switch rate per hour (excluding inactive apps)
    if "app_name" in active_df.columns:
        hourly_switches = active_df.groupby(active_df["ts"].dt.hour)["app_name"].apply(
            lambda x: (x != x.shift(1)).sum()
        )
        if not hourly_switches.empty:
            peak_switch_hour = int(hourly_switches.idxmax())
            patterns.append(
                f"Highest app switch rate: {peak_switch_hour}:00–{peak_switch_hour+1}:00 "
                f"({int(hourly_switches.max())} switches)"
            )
    stats["patterns"] = patterns

    # --- URL domain distribution ---
    url_domains: dict[str, int] = {}
    for s in sessions:
        url = s.get("url", "")
        if url:
            try:
                domain = urlparse(url).netloc
                if domain:
                    dur = s.get("duration_seconds", 0)
                    url_domains[domain] = url_domains.get(domain, 0) + dur
            except Exception:
                pass
    stats["url_domains"] = [
        {"domain": k, "total_seconds": v}
        for k, v in sorted(url_domains.items(), key=lambda x: -x[1])
    ]

    # --- Web categories ---
    stats["web_categories"] = build_web_category_tree(sessions)

    # --- Git activity ---
    git_commits = []
    git_repos_seen: set[str] = set()
    for s in sessions:
        repo = s.get("git_repo")
        if isinstance(repo, str) and repo.strip():
            git_repos_seen.add(repo.strip())
    # Load git commits at aggregation time for more complete data
    cfg_collector = cfg.get("collector", {})
    if cfg_collector.get("track_git", False):
        for repo_path_str in cfg_collector.get("git_repos", []):
            repo_path = Path(os.path.expanduser(repo_path_str))
            if not (repo_path / ".git").exists():
                continue
            try:
                date_str = df["ts"].iloc[0].strftime("%Y-%m-%d")
                log_out = subprocess.run(
                    ["git", "log", f"--since={date_str} 00:00", f"--until={date_str} 23:59",
                     "--format=%H|%an|%s|%aI", "--no-merges"],
                    capture_output=True, text=True, timeout=10, cwd=repo_path,
                ).stdout.strip()
                for line in log_out.splitlines():
                    parts = line.split("|", 3)
                    if len(parts) == 4:
                        git_commits.append({
                            "repo": repo_path.name,
                            "hash": parts[0][:8],
                            "author": parts[1],
                            "message": parts[2],
                            "timestamp": parts[3],
                        })
            except Exception:
                pass
    stats["git_activity"] = {
        "commits": git_commits,
        "active_repos": sorted(git_repos_seen),
        "total_commits": len(git_commits),
    }

    # --- Calendar / time classification ---
    calendar_stats: dict[str, Any] = {
        "total_meeting_seconds": 0,
        "total_deep_work_seconds": 0,
        "total_shallow_work_seconds": 0,
        "meetings": [],
        "longest_meeting_free_block": 0,
    }
    if "cal_in_meeting" in df.columns:
        meeting_snapshots = df[df.get("cal_in_meeting", pd.Series(dtype=bool)) == True]
        meeting_seconds = len(meeting_snapshots) * cfg.get("collector", {}).get("interval_seconds", 10)
        calendar_stats["total_meeting_seconds"] = meeting_seconds

        # Extract unique meetings
        seen_meetings: set[str] = set()
        for _, row in meeting_snapshots.iterrows():
            title = row.get("cal_event_title", "")
            if title and title not in seen_meetings:
                seen_meetings.add(title)
                calendar_stats["meetings"].append({
                    "title": title,
                    "calendar": row.get("cal_event_calendar", ""),
                    "attendees": _safe_int(row.get("cal_attendee_count")),
                })

        non_meeting_sec = total_active_sec - meeting_seconds
        # Deep work: sessions > deep_work_min in productive categories during non-meeting time
        agg_cfg_cal = cfg.get("aggregator", {}).get("calendar_classification", {})
        deep_work_min = agg_cfg_cal.get("deep_work_min_minutes", 60) * 60
        productive_cats = {"Development", "AI/Research", "Business", "Creative", "Music"}
        deep_work_sec = 0
        for s in sessions:
            if s.get("category") in productive_cats and s["duration_seconds"] >= deep_work_min:
                deep_work_sec += s["duration_seconds"]
        calendar_stats["total_deep_work_seconds"] = min(deep_work_sec, non_meeting_sec)
        calendar_stats["total_shallow_work_seconds"] = max(0, non_meeting_sec - deep_work_sec)

        # Longest meeting-free block
        if sessions:
            sorted_sessions = sorted(sessions, key=lambda s: s["start"])
            max_free = 0
            for i in range(len(sorted_sessions)):
                if not any(m["title"] for m in calendar_stats["meetings"]):
                    break
                # Simple: find gaps between meetings
                if i == 0:
                    continue
                gap = (pd.Timestamp(sorted_sessions[i]["start"]) -
                       pd.Timestamp(sorted_sessions[i-1]["end"])).total_seconds()
                if gap > max_free:
                    max_free = gap
            calendar_stats["longest_meeting_free_block"] = max_free

    stats["calendar"] = calendar_stats

    return stats


def calc_comparison(current_stats: dict, prev_sessions_path: Path) -> list[dict]:
    """Compare current day stats with previous day."""
    if not prev_sessions_path.exists():
        return []
    with open(prev_sessions_path) as f:
        prev_sessions = json.load(f)
    if not prev_sessions:
        return []

    prev_sdf = pd.DataFrame(prev_sessions)
    prev_total = prev_sdf["duration_seconds"].sum()
    prev_focus = len(prev_sdf[prev_sdf["duration_seconds"] > 1500])

    cur = current_stats.get("overview", {})
    cur_total = cur.get("total_active_seconds", 0)
    cur_focus = cur.get("focus_session_count", 0)
    cur_switches = cur.get("switches_per_hour", 0)
    cur_idle = cur.get("idle_ratio", 0)

    # Previous switches/h and idle are not stored in sessions — approximate
    prev_switches_h = 0
    prev_idle = 0

    # Top project
    cur_proj = current_stats.get("projects", [{}])[0].get("project", "—") if current_stats.get("projects") else "—"
    prev_top_proj = _top_project(prev_sdf)

    def delta_str(cur_v: float, prev_v: float, unit: str = "", invert: bool = False) -> str:
        if prev_v == 0:
            return "—"
        pct = ((cur_v - prev_v) / prev_v) * 100
        arrow = "↑" if pct > 0 else "↓"
        qualifier = ""
        if invert:
            qualifier = " better" if pct < 0 else ""
        else:
            qualifier = " better" if pct > 0 else ""
        return f"{arrow} {abs(pct):.0f}%{qualifier}"

    return [
        {"metric": "Work time", "today": fmt_duration(cur_total), "yesterday": fmt_duration(prev_total), "delta": delta_str(cur_total, prev_total)},
        {"metric": "Focus sessions", "today": str(cur_focus), "yesterday": str(prev_focus), "delta": delta_str(cur_focus, prev_focus)},
        {"metric": "App switches/h", "today": str(cur_switches), "yesterday": str(prev_switches_h) if prev_switches_h else "—", "delta": delta_str(cur_switches, prev_switches_h, invert=True) if prev_switches_h else "—"},
        {"metric": "Idle ratio", "today": f"{cur_idle:.0%}", "yesterday": f"{prev_idle:.0%}" if prev_idle else "—", "delta": delta_str(cur_idle, prev_idle, invert=True) if prev_idle else "—"},
        {"metric": "Top project", "today": cur_proj, "yesterday": prev_top_proj, "delta": "—"},
    ]


# ---------------------------------------------------------------------------
# Formatting helpers
# ---------------------------------------------------------------------------


def fmt_duration(seconds: float) -> str:
    """Format seconds to 'Xh XXmin' or 'XXmin'."""
    s = int(seconds)
    if s < 60:
        return f"{s}s"
    h, m = divmod(s // 60, 60)
    if h > 0:
        return f"{h}h {m:02d}min"
    return f"{m}min"


def intensity_bar(score: float, width: int = 10) -> str:
    """Create a visual bar from intensity score 0-10."""
    filled = round(score * width / 10)
    filled = max(0, min(width, filled))
    return "█" * filled + "░" * (width - filled)


def pct_str(val: float) -> str:
    return f"{val:.0%}" if val < 1 else "100%"


# ---------------------------------------------------------------------------
# Markdown Renderers
# ---------------------------------------------------------------------------


def render_daily_md(date: datetime, stats: dict, comparison: list[dict]) -> str:
    """Render a complete daily Markdown report."""
    wd = WEEKDAYS.get(date.weekday(), "")
    date_str = date.strftime("%d.%m.%Y")
    ov = stats.get("overview", {})

    lines = [f"# WorkTracker — {wd}, {date_str}", ""]

    # --- Overview ---
    lines.append("## Overview")
    lines.append(f"- Active work time: {fmt_duration(ov.get('total_active_seconds', 0))}")
    lines.append(f"- Time range: {ov.get('time_range_start', '?')} – {ov.get('time_range_end', '?')}")
    fc = ov.get('focus_session_count', 0)
    ft = fmt_duration(ov.get('focus_total_seconds', 0))
    lines.append(f"- Focus sessions (>25min): {fc} (total {ft})")
    lines.append(f"- App switches: {ov.get('app_switches', 0)} (avg {ov.get('switches_per_hour', 0)}/h)")
    lines.append(f"- Idle ratio: {ov.get('idle_ratio', 0):.0%}")
    lines.append(f"- Parallel media: {ov.get('media_ratio', 0):.0%} of work time")
    lines.append("")

    # --- App Categories ---
    app_cats = stats.get("app_categories", [])
    if app_cats:
        lines.append("## App Categories")
        lines.append("| Category | Time | Share | Sessions |")
        lines.append("|----------|------|--------|----------|")
        for c in app_cats:
            lines.append(
                f"| {c['app_category']} | {fmt_duration(c['total_seconds'])} "
                f"| {pct_str(c['pct'])} | {c['session_count']} |"
            )
        lines.append("")

    # --- Project Distribution ---
    projects_list = stats.get("projects", [])
    if projects_list:
        lines.append("## Project Distribution")
        lines.append("| Project | Time | Share | Sessions | Avg Session | Intensity |")
        lines.append("|---------|------|--------|----------|-----------|------------|")
        for p in projects_list:
            lines.append(
                f"| {p['project']} | {fmt_duration(p['total_seconds'])} | {pct_str(p['pct'])} "
                f"| {p['session_count']} | {fmt_duration(p['avg_duration'])} "
                f"| {intensity_bar(p['avg_intensity'])} |"
            )
            for area, sec in stats.get("areas", {}).get(p["project"], []):
                lines.append(f"| ↳ {area} | {fmt_duration(sec)} | | | | |")
        lines.append("")

    lines += _render_activities(stats.get("activities", []), ov.get("total_active_seconds", 0))
    lines += _render_agent_time(stats.get("agent_time", {}))

    # --- Topics ---
    topics_list = stats.get("topics", [])
    if topics_list:
        lines.append("## Topics")
        lines.append("| Topic | Time | Share | Sessions | Top Project |")
        lines.append("|-------|------|--------|----------|-------------|")
        for t in topics_list:
            name = t["name"][:60] + "…" if len(t["name"]) > 60 else t["name"]
            lines.append(
                f"| {name} | {fmt_duration(t['sec'])} | {t['pct']:.1f}% "
                f"| {t['sessions']} | {t['project']} |"
            )
        lines.append("")

    # --- App Usage ---
    lines.append("## App Usage")
    lines.append("| App | Category | Time | Share | Top Project |")
    lines.append("|-----|----------|------|--------|-------------|")
    for a in stats.get("apps", []):
        cat = a.get('app_category', '')
        lines.append(f"| {a['app_name']} | {cat} | {fmt_duration(a['total_seconds'])} | {pct_str(a['pct'])} | {a['top_project']} |")
    lines.append("")

    # --- Timeline ---
    lines.append("## Timeline")
    lines.append("| From | To | Duration | App | Context | URL/Branch | Project | Intensity |")
    lines.append("|-----|-----|-------|-----|---------|------------|---------|------------|")
    for s in stats.get("timeline", []):
        start_t = pd.Timestamp(s["start"]).strftime("%H:%M")
        end_t = pd.Timestamp(s["end"]).strftime("%H:%M")
        dur = fmt_duration(s["duration_seconds"])
        wt = _safe_str(s.get("window_title"))
        title_short = wt[:40] + "…" if len(wt) > 40 else wt
        # URL or git branch as extra context
        extra = ""
        if s.get("url"):
            try:
                domain = urlparse(s["url"]).netloc
                extra = domain if domain else ""
            except Exception:
                pass
        elif s.get("git_repo"):
            extra = f"{s['git_repo']}:{s.get('git_branch', '')}"
        lines.append(
            f"| {start_t} | {end_t} | {dur} | {s['app_name']} "
            f"| {title_short} | {extra} | {s.get('activity') or s['project']} | {intensity_bar(s['intensity_score'])} |"
        )
    lines.append("")

    # --- Parallel Activities ---
    media_entries = stats.get("parallel_media", [])
    if media_entries:
        lines.append("## Parallel Activities")
        for me in media_entries:
            start_t = pd.Timestamp(me["start"]).strftime("%H:%M")
            end_t = pd.Timestamp(me["end"]).strftime("%H:%M")
            m = me["media"]
            title = m.get("title", "")
            svc = m.get("service", m.get("app", ""))
            lines.append(f"- {start_t}–{end_t}: {svc} \"{title}\" playing during {me['app']}")
        lines.append("")

    # --- Input Analysis ---
    lines.append("## Input Analysis")
    inp = stats.get("input", {})
    hk = stats.get("hourly_keystrokes", {})
    if hk:
        peak_h = inp.get("peak_hour", 0)
        peak_val = hk.get(peak_h, 0)
        lines.append(f"- Keystroke peak: {peak_h}:00–{peak_h+1}:00 ({peak_val} keystrokes)")
        lines.append(f"- Most productive hour: {peak_h}:00")
    lines.append(f"- Total keystrokes: {inp.get('total_keystrokes', 0)}")
    lines.append(f"- Total clicks: {inp.get('total_clicks', 0)}")
    if hk:
        max_val = max(hk.values()) if hk.values() else 1
        lines.append("- Hourly intensity:")
        for h in sorted(hk.keys()):
            bar_len = round(hk[h] / max(max_val, 1) * 10)
            bar = "█" * bar_len + "░" * (10 - bar_len)
            lines.append(f"  {h:02d}: {bar} ({hk[h]})")
    lines.append("")

    # --- Clipboard-Transfers ---
    ct = stats.get("clipboard_transfers", [])
    if ct:
        lines.append("## Clipboard Transfers")
        lines.append("| Route | Count |")
        lines.append("|-------|--------|")
        for c in ct:
            lines.append(f"| {c['route']} | {c['count']}x |")
        lines.append("")

    # --- Detected Patterns ---
    patterns = stats.get("patterns", [])
    if patterns:
        lines.append("## Detected Patterns")
        for p in patterns:
            lines.append(f"- {p}")
        lines.append("")

    # --- URL-Domains ---
    url_domains = stats.get("url_domains", [])
    if url_domains:
        lines.append("## Browser Domains")
        lines.append("| Domain | Time |")
        lines.append("|--------|------|")
        for ud in url_domains[:15]:
            lines.append(f"| {ud['domain']} | {fmt_duration(ud['total_seconds'])} |")
        lines.append("")

    # --- Git Activity ---
    git = stats.get("git_activity", {})
    if git.get("total_commits", 0) > 0:
        lines.append("## Git Activity")
        lines.append(f"- Total commits: {git['total_commits']}")
        lines.append(f"- Active repos: {', '.join(git.get('active_repos', []))}")
        lines.append("")
        lines.append("| Zeit | Repo | Commit |")
        lines.append("|------|------|--------|")
        for c in git["commits"]:
            try:
                ts = pd.Timestamp(c["timestamp"]).strftime("%H:%M")
            except Exception:
                ts = "?"
            msg = c["message"][:50] + "…" if len(c["message"]) > 50 else c["message"]
            lines.append(f"| {ts} | {c['repo']} | {msg} |")
        lines.append("")

    # --- Calendar & Time Classification ---
    cal = stats.get("calendar", {})
    total_meeting = cal.get("total_meeting_seconds", 0)
    total_deep = cal.get("total_deep_work_seconds", 0)
    total_shallow = cal.get("total_shallow_work_seconds", 0)
    if total_meeting > 0 or cal.get("meetings"):
        total_classified = total_meeting + total_deep + total_shallow
        lines.append("## Calendar & Time Classification")
        if total_classified > 0:
            lines.append(f"- Meetings: {fmt_duration(total_meeting)} ({total_meeting / total_classified:.0%})")
            lines.append(f"- Deep Work: {fmt_duration(total_deep)} ({total_deep / total_classified:.0%})")
            lines.append(f"- Shallow Work: {fmt_duration(total_shallow)} ({total_shallow / total_classified:.0%})")
        longest_free = cal.get("longest_meeting_free_block", 0)
        if longest_free > 0:
            lines.append(f"- Longest meeting-free block: {fmt_duration(longest_free)}")
        lines.append("")
        meetings = cal.get("meetings", [])
        if meetings:
            lines.append("### Meetings")
            lines.append("| Title | Calendar | Attendees |")
            lines.append("|-------|----------|------------|")
            for m in meetings:
                lines.append(f"| {m['title']} | {m['calendar']} | {m['attendees']} |")
            lines.append("")

    # --- Previous Day Comparison ---
    if comparison:
        lines.append("## Previous Day Comparison")
        lines.append("| Metric | Today | Yesterday | Delta |")
        lines.append("|--------|-------|---------|-------|")
        for c in comparison:
            lines.append(f"| {c['metric']} | {c['today']} | {c['yesterday']} | {c['delta']} |")
        lines.append("")

    return "\n".join(lines)


def render_weekly_md(date: datetime, all_sessions: list[dict], daily_stats_list: list[tuple[datetime, dict]]) -> str:
    """Render a weekly Markdown report."""
    # Calculate week boundaries (ISO week, Monday start)
    iso_year, iso_week, _ = date.isocalendar()
    monday = datetime.fromisocalendar(iso_year, iso_week, 1)
    sunday = monday + timedelta(days=6)

    lines = [f"# WorkTracker — Week W{iso_week:02d}, {monday.strftime('%d.%m.')} – {sunday.strftime('%d.%m.%Y')}", ""]

    if not all_sessions:
        lines.append("*No data for this week.*")
        return "\n".join(lines)

    sdf = pd.DataFrame(all_sessions)
    sdf["start_dt"] = pd.to_datetime(sdf["start"], format="ISO8601")
    sdf["day_name"] = sdf["start_dt"].dt.weekday

    total_sec = sdf["duration_seconds"].sum()
    focus = sdf[sdf["duration_seconds"] > 1500]

    # --- Overview ---
    lines.append("## Overview")
    lines.append(f"- Active work time: {fmt_duration(total_sec)}")
    lines.append(f"- Days with activity: {sdf['start_dt'].dt.date.nunique()}")
    lines.append(f"- Focus sessions (>25min): {len(focus)} (total {fmt_duration(focus['duration_seconds'].sum())})")
    lines.append(f"- Avg work time/day: {fmt_duration(total_sec / max(1, sdf['start_dt'].dt.date.nunique()))}")
    lines.append("")

    # --- Daily Comparison ---
    lines.append("## Daily Comparison")
    lines.append("| Day | Work Time | Focus | Top Project | Intensity |")
    lines.append("|-----|-------------|-------|-------------|------------|")
    for dow in range(7):
        day_sessions = sdf[sdf["day_name"] == dow]
        if day_sessions.empty:
            continue
        day_total = day_sessions["duration_seconds"].sum()
        day_focus = len(day_sessions[day_sessions["duration_seconds"] > 1500])
        top_proj = _top_project(day_sessions)
        avg_int = day_sessions["intensity_score"].mean()
        lines.append(
            f"| {WEEKDAYS[dow][:2]} | {fmt_duration(day_total)} | {day_focus} "
            f"| {top_proj} | {intensity_bar(avg_int)} |"
        )
    lines.append("")

    # --- Weekly Project Distribution ---
    lines.append("## Weekly Project Distribution")
    lines.append("| Project | Time | Share | Sessions | Avg Session |")
    lines.append("|---------|------|--------|----------|-----------|")
    proj_group = sdf[~sdf["project"].str.startswith("Other", na=False)].groupby("project").agg(
        total_seconds=("duration_seconds", "sum"),
        session_count=("duration_seconds", "count"),
        avg_duration=("duration_seconds", "mean"),
    ).sort_values("total_seconds", ascending=False)
    for _, row in proj_group.iterrows():
        pct = row["total_seconds"] / total_sec
        lines.append(
            f"| {row.name} | {fmt_duration(row['total_seconds'])} | {pct_str(pct)} "
            f"| {int(row['session_count'])} | {fmt_duration(row['avg_duration'])} |"
        )
    lines.append("")
    lines += _render_activities(_activity_rows(sdf), total_sec)
    lines += _render_agent_time(load_agent_time(monday, sunday))

    # --- Weekly Topics ---
    weekly_topics = aggregate_topics(all_sessions, top_n=20, min_sec=60)
    if weekly_topics:
        lines.append("## Topics")
        lines.append("| Topic | Time | Share | Sessions | Top Project |")
        lines.append("|-------|------|--------|----------|-------------|")
        for t in weekly_topics:
            name = t["name"][:60] + "…" if len(t["name"]) > 60 else t["name"]
            lines.append(
                f"| {name} | {fmt_duration(t['sec'])} | {t['pct']:.1f}% "
                f"| {t['sessions']} | {t['project']} |"
            )
        lines.append("")

    # --- Trends ---
    lines.append("## Trends")
    day_totals = sdf.groupby(sdf["start_dt"].dt.date)["duration_seconds"].sum()
    if not day_totals.empty:
        best_day = day_totals.idxmax()
        worst_day = day_totals.idxmin()
        lines.append(f"- Most productive day: {WEEKDAYS.get(best_day.weekday(), '')} ({fmt_duration(day_totals[best_day])})")
        if best_day != worst_day:
            lines.append(f"- Least productive day: {WEEKDAYS.get(worst_day.weekday(), '')} ({fmt_duration(day_totals[worst_day])})")
    lines.append("")

    # --- Weekly Git Activity ---
    git_repos_week: dict[str, int] = {}
    for s in all_sessions:
        repo = s.get("git_repo", "")
        if repo:
            git_repos_week[repo] = git_repos_week.get(repo, 0) + 1
    if git_repos_week:
        lines.append("## Git Activity")
        lines.append("| Repo | Sessions |")
        lines.append("|------|----------|")
        for repo, count in sorted(git_repos_week.items(), key=lambda x: -x[1]):
            lines.append(f"| {repo} | {count} |")
        lines.append("")

    # --- Weekly top browser domains ---
    url_domains_week: dict[str, int] = {}
    for s in all_sessions:
        url = s.get("url", "")
        if url:
            try:
                domain = urlparse(url).netloc
                if domain:
                    url_domains_week[domain] = url_domains_week.get(domain, 0) + s.get("duration_seconds", 0)
            except Exception:
                pass
    if url_domains_week:
        lines.append("## Top Browser Domains")
        lines.append("| Domain | Time |")
        lines.append("|--------|------|")
        for domain, sec in sorted(url_domains_week.items(), key=lambda x: -x[1])[:10]:
            lines.append(f"| {domain} | {fmt_duration(sec)} |")
        lines.append("")

    # --- Previous Week Comparison ---
    prev_monday = monday - timedelta(weeks=1)
    prev_sunday = prev_monday + timedelta(days=6)
    prev_sessions = _load_sessions_range(prev_monday, prev_sunday)
    if prev_sessions:
        prev_sdf = pd.DataFrame(prev_sessions)
        prev_total = prev_sdf["duration_seconds"].sum()
        prev_focus = len(prev_sdf[prev_sdf["duration_seconds"] > 1500])
        delta_time = ((total_sec - prev_total) / prev_total * 100) if prev_total else 0
        delta_focus = ((len(focus) - prev_focus) / prev_focus * 100) if prev_focus else 0

        lines.append("## Previous Week Comparison")
        lines.append("| Metric | This Week | Last Week | Delta |")
        lines.append("|--------|-----------|-----------|-------|")
        lines.append(f"| Work time | {fmt_duration(total_sec)} | {fmt_duration(prev_total)} | {'↑' if delta_time >= 0 else '↓'} {abs(delta_time):.0f}% |")
        lines.append(f"| Focus sessions | {len(focus)} | {prev_focus} | {'↑' if delta_focus >= 0 else '↓'} {abs(delta_focus):.0f}% |")
        lines.append("")

    return "\n".join(lines)


def render_monthly_md(date: datetime, all_sessions: list[dict]) -> str:
    """Render a monthly Markdown report."""
    month_name = MONTH_NAMES.get(date.month, "")
    year = date.year

    lines = [f"# WorkTracker — {month_name} {year}", ""]

    if not all_sessions:
        lines.append("*No data for this month.*")
        return "\n".join(lines)

    sdf = pd.DataFrame(all_sessions)
    sdf["start_dt"] = pd.to_datetime(sdf["start"], format="ISO8601")
    total_sec = sdf["duration_seconds"].sum()
    focus = sdf[sdf["duration_seconds"] > 1500]
    active_days = sdf["start_dt"].dt.date.nunique()

    # --- Overview ---
    lines.append("## Overview")
    lines.append(f"- Active work time: {fmt_duration(total_sec)}")
    lines.append(f"- Days with activity: {active_days}")
    lines.append(f"- Focus sessions (>25min): {len(focus)} (total {fmt_duration(focus['duration_seconds'].sum())})")
    lines.append(f"- Avg work time/day: {fmt_duration(total_sec / max(1, active_days))}")
    lines.append("")

    # --- Weekly Comparison ---
    sdf["iso_week"] = sdf["start_dt"].dt.isocalendar().week.astype(int)
    lines.append("## Weekly Comparison")
    lines.append("| Week | Work Time | Focus | Top Project | Intensity |")
    lines.append("|-------|-------------|-------|-------------|------------|")
    for week_num, wdf in sdf.groupby("iso_week"):
        w_total = wdf["duration_seconds"].sum()
        w_focus = len(wdf[wdf["duration_seconds"] > 1500])
        w_top = _top_project(wdf)
        w_int = wdf["intensity_score"].mean()
        lines.append(f"| W{week_num:02d} | {fmt_duration(w_total)} | {w_focus} | {w_top} | {intensity_bar(w_int)} |")
    lines.append("")

    # --- Monthly Project Distribution ---
    lines.append("## Monthly Project Distribution")
    lines.append("| Project | Time | Share | Sessions |")
    lines.append("|---------|------|--------|----------|")
    proj_group = sdf[~sdf["project"].str.startswith("Other", na=False)].groupby("project").agg(
        total_seconds=("duration_seconds", "sum"),
        session_count=("duration_seconds", "count"),
    ).sort_values("total_seconds", ascending=False)
    for _, row in proj_group.iterrows():
        pct = row["total_seconds"] / total_sec
        lines.append(f"| {row.name} | {fmt_duration(row['total_seconds'])} | {pct_str(pct)} | {int(row['session_count'])} |")
    lines.append("")
    lines += _render_activities(_activity_rows(sdf), total_sec)
    month_end = (date.replace(day=1) + timedelta(days=32)).replace(day=1) - timedelta(days=1)
    lines += _render_agent_time(load_agent_time(date.replace(day=1), month_end))

    # --- Monthly Topics ---
    monthly_topics = aggregate_topics(all_sessions, top_n=25, min_sec=60)
    if monthly_topics:
        lines.append("## Topics")
        lines.append("| Topic | Time | Share | Sessions | Top Project |")
        lines.append("|-------|------|--------|----------|-------------|")
        for t in monthly_topics:
            name = t["name"][:60] + "…" if len(t["name"]) > 60 else t["name"]
            lines.append(
                f"| {name} | {fmt_duration(t['sec'])} | {t['pct']:.1f}% "
                f"| {t['sessions']} | {t['project']} |"
            )
        lines.append("")

    # --- Long-term Trends ---
    lines.append("## Long-term Trends")
    daily_totals = sdf.groupby(sdf["start_dt"].dt.date)["duration_seconds"].sum()
    if len(daily_totals) > 1:
        first_half = daily_totals.iloc[:len(daily_totals)//2].mean()
        second_half = daily_totals.iloc[len(daily_totals)//2:].mean()
        trend = "increasing" if second_half > first_half else "decreasing"
        lines.append(f"- Work time trend: {trend} (1st half avg {fmt_duration(first_half)}/day → 2nd half avg {fmt_duration(second_half)}/day)")
    lines.append("")

    # --- Monthly Git Activity ---
    git_repos_month: dict[str, int] = {}
    for s in all_sessions:
        repo = s.get("git_repo", "")
        if repo:
            git_repos_month[repo] = git_repos_month.get(repo, 0) + 1
    if git_repos_month:
        lines.append("## Git Activity")
        lines.append("| Repo | Sessions |")
        lines.append("|------|----------|")
        for repo, count in sorted(git_repos_month.items(), key=lambda x: -x[1]):
            lines.append(f"| {repo} | {count} |")
        lines.append("")

    # --- Previous Month Comparison ---
    if date.month == 1:
        prev_month_date = date.replace(year=date.year - 1, month=12, day=1)
    else:
        prev_month_date = date.replace(month=date.month - 1, day=1)
    prev_month_end = date.replace(day=1) - timedelta(days=1)
    prev_sessions = _load_sessions_range(prev_month_date, prev_month_end)
    if prev_sessions:
        prev_sdf = pd.DataFrame(prev_sessions)
        prev_total = prev_sdf["duration_seconds"].sum()
        delta = ((total_sec - prev_total) / prev_total * 100) if prev_total else 0
        prev_name = MONTH_NAMES.get(prev_month_date.month, "")
        lines.append("## Previous Month Comparison")
        lines.append("| Metric | This Month | Last Month | Delta |")
        lines.append("|--------|------------|------------|-------|")
        lines.append(f"| Work time | {fmt_duration(total_sec)} | {fmt_duration(prev_total)} | {'↑' if delta >= 0 else '↓'} {abs(delta):.0f}% |")
        lines.append("")

    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Session I/O helpers
# ---------------------------------------------------------------------------


def _load_sessions_range(start: datetime, end: datetime) -> list[dict]:
    """Load all session files in a date range."""
    all_sessions = []
    d = start
    while d <= end:
        path = SESSIONS_DIR / f"{d.strftime('%Y-%m-%d')}.json"
        if path.exists():
            with open(path) as f:
                all_sessions.extend(json.load(f))
        d += timedelta(days=1)
    return all_sessions


# ---------------------------------------------------------------------------
# Mode Runners
# ---------------------------------------------------------------------------


def load_agent_activity(date: datetime, cfg: dict) -> "AgentActivity | None":
    """Claude Code / Codex activity of *date*, if enabled in the config."""
    if not (cfg.get("aggregator", {}).get("agent_activity") or {}).get("enabled"):
        return None
    day = pd.Timestamp(date.strftime("%Y-%m-%d"), tz=TZ)
    return AgentActivity(day.timestamp(), (day + pd.DateOffset(days=1)).timestamp())


def agent_time_by_project(agents: "AgentActivity") -> dict[str, int]:
    """Project → seconds in which at least one agent worked on it."""
    projects, _, _, tool_ctx = load_patterns()
    per_project: dict[str, list[tuple[float, float]]] = defaultdict(list)
    for cwd, intervals in agents.agent_intervals().items():
        folder = project_folder(cwd, tool_ctx.get("project_roots", ()))
        if folder:
            per_project[_project_for_folder(folder, projects)[0]] += intervals
    totals = {p: round(sum(b - a for a, b in merge_intervals(iv))) for p, iv in per_project.items()}
    return dict(sorted(totals.items(), key=lambda kv: -kv[1]))


def _agent_time_path(date: datetime) -> Path:
    return SESSIONS_DIR.parent / "agent_time" / f"{date.strftime('%Y-%m-%d')}.json"


def save_agent_time(date: datetime, totals: dict[str, int]) -> None:
    """Keep daily totals: the logs they come from are deleted after a while."""
    path = _agent_time_path(date)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(totals, indent=2, ensure_ascii=False))


def load_agent_time(start: datetime, end: datetime) -> dict[str, int]:
    """Sum of the saved daily totals from *start* to *end* (inclusive)."""
    total: Counter = Counter()
    day = start
    while day.date() <= end.date():
        try:
            total.update(json.loads(_agent_time_path(day).read_text()))
        except (OSError, ValueError):
            pass
        day += timedelta(days=1)
    return dict(total.most_common())


def _render_agent_time(totals: dict[str, int]) -> list[str]:
    rows = [(p, s) for p, s in totals.items() if s >= 60]
    if not rows:
        return []
    lines = ["## Agent Time",
             "Time Claude Code and Codex spent working, also while you did something else. "
             "Not part of your work time.", "",
             "| Project | Agent Time |", "|---------|------------|"]
    return lines + [f"| {p} | {fmt_duration(s)} |" for p, s in rows] + [""]


def _load_saved_sessions(date: datetime) -> list[dict]:
    """Sessions an earlier run already wrote for *date* ([] if none)."""
    path = SESSIONS_DIR / f"{date.strftime('%Y-%m-%d')}.json"
    try:
        with open(path) as f:
            data = json.load(f)
    except (OSError, ValueError):
        return []
    return data if isinstance(data, list) else []


def _carry_over_enrichment(sessions: list[dict], previous: list[dict]) -> int:
    """Fill missing LLM fields from the same session of an earlier run."""
    known = {(p.get("start"), p.get("app_name")): p for p in previous}
    n = 0
    for s in sessions:
        old = known.get((s.get("start"), s.get("app_name")))
        if not old:
            continue
        filled = False
        if not s.get("topic") and old.get("topic"):
            s["topic"] = old["topic"]
            s["topic_long"] = old.get("topic_long", "")
            filled = True
        if not s.get("motivation_message") and old.get("motivation_message"):
            s["motivation_message"] = old["motivation_message"]
            filled = True
        n += filled
    return n


def _sessions_after(sessions: list[dict], previous: list[dict]) -> list[dict]:
    """Sessions starting after the last one of an earlier run."""
    if not previous:
        return sessions
    last_end = max(pd.Timestamp(p["end"]) for p in previous)
    return [s for s in sessions if pd.Timestamp(s["start"]) > last_end]


def scheduled_target(now: datetime) -> datetime:
    """Day a scheduled daily run should process.

    The 22:00 run covers today so far. The run after midnight (or one that
    launchd catches up in the morning, after sleep) completes yesterday.
    """
    return now - timedelta(days=1) if now.hour < 12 else now


def run_daily(date: datetime, progress: "Progress | None" = None) -> None:
    progress = progress or Progress(enabled=False)
    log.info("Daily report for %s", date.strftime("%Y-%m-%d"))

    progress.update("loading snapshots")
    df = load_snapshots(date)
    if df.empty:
        log.warning("No snapshots — aborting.")
        progress.finish("⚠ no snapshots")
        print("[SUMMARY] sessions=0 inherited=0 topics=0 duration=0s")
        return

    # ── Midnight continuity: load tail of previous day (≥23:55) ──────
    prev_date = date - timedelta(days=1)
    prev_df = load_snapshots(prev_date)
    if not prev_df.empty:
        prev_tail = prev_df[
            (prev_df["ts"].dt.hour == 23) & (prev_df["ts"].dt.minute >= 55)
        ]
        if not prev_tail.empty:
            log.info(
                "Midnight merge: %d snapshots loaded from previous day", len(prev_tail),
            )
            df = pd.concat([prev_tail, df], ignore_index=True).sort_values("ts").reset_index(drop=True)

    progress.update("flattening", f"{len(df)} snapshots")
    df = flatten_df(df)
    cfg = load_config()

    # Detect sessions
    progress.update("detecting sessions")
    agents = load_agent_activity(date, cfg)
    sessions = detect_sessions(df, cfg, agents)
    progress.update("detecting sessions", f"{len(sessions)} raw sessions")

    # ── Clip midnight-carryover sessions to target date ──────────────
    midnight = pd.Timestamp(date.strftime("%Y-%m-%d"), tz=TZ)
    clipped = []
    for s in sessions:
        end_ts = pd.Timestamp(s["end"])
        if end_ts < midnight:
            continue  # session belongs entirely to previous day
        start_ts = pd.Timestamp(s["start"])
        if start_ts < midnight:
            # Clip start to midnight, recalculate duration
            s["start"] = midnight.isoformat()
            s["duration_seconds"] = (end_ts - midnight).total_seconds()
        clipped.append(s)
    sessions = clipped

    # Temporal inheritance: tool-app / Other sessions inherit project from neighbours
    progress.update("inherit projects", f"{len(sessions)} sessions")
    unresolved_before = sum(1 for s in sessions if _is_unresolved(s))
    sessions = inherit_projects(sessions, projects=load_patterns()[0])
    unresolved_after = sum(1 for s in sessions if _is_unresolved(s))
    n_inherited = unresolved_before - unresolved_after
    log.info(
        "%d sessions (%d resolved via inherit_projects, %d remaining)",
        len(sessions),
        n_inherited,
        unresolved_after,
    )
    progress.update("inherit projects", f"{n_inherited} resolved, {unresolved_after} open")

    previous_sessions = _load_saved_sessions(date)

    # Topic extraction via local LLM (best-effort, silent on failure)
    set_count = 0
    try:
        _proj, _default_proj, _, _tool_ctx = load_patterns()
        _suffixes = _tool_ctx.get("tool_app_title_suffixes", [])

        def _topic_progress(done: int, total: int, topics_set: int) -> None:
            progress.update("topics", f"batch {done}/{total}  {topics_set} set")

        progress.update("topics", "starting")
        set_count = extract_topics(
            sessions, cfg, title_suffixes=_suffixes, progress=_topic_progress
        )
        if set_count:
            log.info("Topic LLM: enriched %d sessions with a topic", set_count)
        progress.update("topics", f"{set_count} set")

        # Keep topics from an earlier run of this day when the LLM is offline now
        carried = _carry_over_enrichment(sessions, previous_sessions)
        if carried:
            log.info("Kept enrichment of %d sessions from the previous run", carried)

        # Secondary topic-to-project assignment for unresolved sessions using
        # the topics rule in project_patterns.yaml. Must run after extract_topics.
        topic_assigned = assign_projects_by_topic(sessions, _proj, _default_proj)
        if topic_assigned:
            log.info("Topic to project: assigned %d sessions", topic_assigned)
            progress.update("topics", f"{set_count} set, {topic_assigned} via topic")
    except Exception as e:
        log.warning("Topic extraction failed: %s", e, exc_info=True)

    # Motivation extraction via vision LLM (best effort, silent on failure)
    try:
        def _motiv_progress(done: int, total: int, set_n: int) -> None:
            progress.update("motivation", f"{done}/{total}  {set_n} set")

        progress.update("motivation", "starting")
        m_count = extract_motivations(sessions, cfg, progress=_motiv_progress)
        if m_count:
            log.info("Motivation LLM: enriched %d sessions", m_count)
        progress.update("motivation", f"{m_count} set")
    except Exception as e:
        log.warning("Motivation extraction failed: %s", e, exc_info=True)

    # Sanitize before anything reads the sessions — removes clipboard samples
    # and raw ambient titles from every downstream consumer (reports, stats).
    sessions = [sanitize_session_for_report(s) for s in sessions]

    # Save sessions
    progress.update("saving sessions")
    SESSIONS_DIR.mkdir(parents=True, exist_ok=True)
    sessions_path = SESSIONS_DIR / f"{date.strftime('%Y-%m-%d')}.json"
    with open(sessions_path, "w") as f:
        json.dump(sessions, f, indent=2, ensure_ascii=False)
    log.info("Sessions saved: %s", sessions_path)

    # Calculate stats
    progress.update("computing stats")
    try:
        stats = calc_daily_stats(df, sessions, cfg)
    except Exception as e:
        log.error("Error in statistics calculation: %s", e, exc_info=True)
        stats = {"overview": {}, "projects": [], "apps": [], "timeline": sessions}

    stats["agent_time"] = agent_time_by_project(agents) if agents else {}
    if agents:
        save_agent_time(date, stats["agent_time"])

    # Comparison with previous day
    prev_date = date - timedelta(days=1)
    prev_sessions_path = SESSIONS_DIR / f"{prev_date.strftime('%Y-%m-%d')}.json"
    try:
        comparison = calc_comparison(stats, prev_sessions_path)
    except Exception as e:
        log.error("Error in comparison: %s", e, exc_info=True)
        comparison = []

    # Render Markdown
    progress.update("rendering report")
    md = render_daily_md(date, stats, comparison)
    DAILY_DIR.mkdir(parents=True, exist_ok=True)
    md_path = DAILY_DIR / f"{date.strftime('%Y-%m-%d')}.md"
    with open(md_path, "w") as f:
        f.write(md)
    log.info("Daily-Report geschrieben: %s", md_path)

    # Auto-suggest patterns for unmatched sessions
    progress.update("pattern suggestions")
    try:
        # Only sessions the previous run hasn't seen, so a second run of the
        # same day doesn't count their time twice.
        suggest_patterns(_sessions_after(sessions, previous_sessions), date)
    except Exception as e:
        log.warning("Pattern suggestion failed: %s", e, exc_info=True)

    # Final summary — live progress gets replaced, [SUMMARY] goes to stdout for parsing
    elapsed = int(round(progress.elapsed()))
    summary = (
        f"sessions={len(sessions)} inherited={n_inherited} "
        f"topics={set_count} duration={elapsed}s"
    )
    progress.finish(f"✓ {summary}")
    print(f"[SUMMARY] {summary}")
    print(f"✓ Daily-Report: {md_path}")


# ---------------------------------------------------------------------------
# Pattern Suggestion (dynamic learning)
# ---------------------------------------------------------------------------


def suggest_patterns(sessions: list[dict], date: datetime) -> None:
    """Analyze unmatched sessions and write suggestions to learned_patterns.yaml."""
    sonstiges = [s for s in sessions
                 if s.get("project", "").startswith("Other") and not s.get("activity")]
    if not sonstiges:
        log.info("No unmatched sessions — no suggestions needed.")
        return

    # Group by extracted keyword / domain
    from urllib.parse import urlparse as _urlparse

    groups: dict[str, dict] = defaultdict(
        lambda: {"count": 0, "total_seconds": 0.0, "titles": set(), "urls": set(),
                 "directories": set(), "files": set(), "commands": set()}
    )

    os_user = os.environ.get("USER", "").lower()
    stopwords = {
        # English
        "the", "and", "for", "with", "this", "from", "that", "about",
        "which", "their", "there", "where", "would", "could", "should",
        "every", "after", "before", "between", "through", "during",
        "search", "welcome", "untitled", "neuer",
        # German
        "oder", "und", "der", "die", "das", "ein", "eine", "nicht",
        "keine", "unter", "über", "nach", "auch", "wenn", "wird",
        "haben", "werden", "diese", "dieser", "dieses", "andere",
        "suchen", "startseite", "willkommen",
        # System / app names (already covered by app_categories)
        "sleep", "python", "rechner", "musik", "mediathek", "fotos",
        "photos", "finder", "safari", "terminal", "notizen",
        "ticktick", "containers", "compass", "aktivitätsanzeige",
    }
    if os_user:
        stopwords.add(os_user)
    # Generic launchers say nothing about the project
    interpreters = {"node", "npm", "npx", "pnpm", "yarn", "bun", "python3", "ruby",
                    "sudo", "ssh", "git", "vim", "nano", "less", "tail", "login"}

    for s in sonstiges:
        title = _safe_str(s.get("window_title"))
        url = _safe_str(s.get("url"))
        dur = s.get("duration_seconds", 0)
        app_cat = s.get("app_category", "")

        key = None
        extra_fields: dict[str, list[str]] = {}

        # 1. URL domain extraction
        if url:
            try:
                domain = _urlparse(url).netloc.replace("www.", "")
                if domain:
                    key = domain
            except Exception:
                pass

        # 2. Terminal-specific: extract CWD and command
        if not key and _is_terminal(_safe_str(s.get("app_name")), app_cat) and title:
            parsed = _parse_terminal_title(title)
            cwd = parsed["cwd"].strip()
            cmd = parsed["command"].strip()
            if cwd and cwd.lower() != os_user and cwd.lower() not in stopwords:
                key = cwd.lower()
                extra_fields["directories"] = [cwd]
            elif cmd and cmd.lower() not in ("zsh", "bash", "fish", "sh"):
                # Extract command base name
                cmd_base = cmd.split()[0] if cmd else ""
                if (cmd_base and cmd_base.lower() not in stopwords
                        and cmd_base.lower() not in interpreters and len(cmd_base) > 2):
                    key = cmd_base.lower()
                    extra_fields["commands"] = [cmd_base]

        # 3. Filename extraction
        if not key and title:
            filename = _extract_filename(title)
            if filename and len(filename) > 4:
                key = filename.lower()
                extra_fields["files"] = [filename]

        # 4. Significant title words (fallback)
        if not key and title:
            clean_title = title
            if " — " in clean_title:
                parts = clean_title.split(" — ", 1)
                if len(parts[0].split()) == 1:
                    clean_title = parts[1]
            words = [w for w in clean_title.split() if len(w) > 5 and w.lower() not in stopwords]
            if words:
                candidate = words[0].lower().strip("…·|—-:,.")
                if re.match(r"^\d+[×x]\d+$", candidate):
                    continue
                if re.match(r"^[\d.]+$", candidate):
                    continue
                key = candidate

        if not key:
            continue

        groups[key]["count"] += 1
        groups[key]["total_seconds"] += dur
        if title:
            groups[key]["titles"].add(title[:60])
        if url:
            groups[key]["urls"].add(url)
        for field in ("directories", "files", "commands"):
            for val in extra_fields.get(field, []):
                groups[key][field].add(val)

    # Only keep groups with significant time (>5 minutes)
    significant = {k: v for k, v in groups.items() if v["total_seconds"] >= 30}
    if not significant:
        log.info("No significant 'Other' groups found.")
        return

    # Build suggestion YAML
    learned_path = PATTERNS_PATH.parent / "learned_patterns.yaml"
    existing: dict = {}
    if learned_path.exists():
        with open(learned_path) as f:
            existing = yaml.safe_load(f) or {}

    # Load static patterns to skip already-adopted suggestions
    with open(PATTERNS_PATH) as f:
        static_data = yaml.safe_load(f) or {}
    static_projects = static_data.get("projects", {})
    # Also build a set of all existing pattern strings for fuzzy dedup
    static_pattern_keys = set()
    for pi in static_projects.values():
        for pat in pi.get("patterns", []) + pi.get("url_patterns", []):
            static_pattern_keys.add(pat.lower().strip("*"))

    projects = existing.setdefault("projects", {})
    dismissed = set(existing.get("dismissed", []) or [])
    # Purge any dismissed entries that may still be lingering in projects
    for _dn in list(projects.keys()):
        if _dn in dismissed:
            projects.pop(_dn, None)
    date_str = date.strftime("%Y-%m-%d")

    for key, info in significant.items():
        # Create project name from key
        proj_name = key.replace(".", " ").title()

        # Skip if already in static project_patterns.yaml (by name or by pattern key)
        if proj_name in static_projects:
            continue
        if key.lower() in static_pattern_keys:
            continue
        # Skip suggestions the user has previously adopted or removed
        if proj_name in dismissed:
            continue

        if proj_name in projects:
            # Update existing entry
            projects[proj_name]["_total_time_seconds"] = round(
                projects[proj_name].get("_total_time_seconds", 0) + info["total_seconds"]
            )
            projects[proj_name]["_last_seen"] = date_str
            continue

        entry: dict[str, Any] = {
            "patterns": [f"*{key}*"],
            "category": "Uncategorized",
            "_auto_generated": True,
            "_total_time_seconds": round(info["total_seconds"]),
            "_first_seen": date_str,
            "_sample_titles": sorted(info["titles"])[:3],
        }
        if info["urls"]:
            entry["url_patterns"] = [f"*{key}*"]
        if info.get("directories"):
            entry["directories"] = sorted(info["directories"])
        if info.get("files"):
            entry["files"] = sorted(info["files"])
        if info.get("commands"):
            entry["commands"] = sorted(info["commands"])
        projects[proj_name] = entry

    with open(learned_path, "w") as f:
        yaml.dump(existing, f, default_flow_style=False, allow_unicode=True, sort_keys=False)
    log.info("Pattern-Suggestions geschrieben: %s (%d Gruppen)", learned_path, len(significant))
    print(f"✓ Suggestions: {learned_path}")


def run_weekly(date: datetime) -> None:
    iso_year, iso_week, _ = date.isocalendar()
    monday = datetime.fromisocalendar(iso_year, iso_week, 1)
    sunday = monday + timedelta(days=6)
    log.info("Weekly-Report W%02d (%s – %s)", iso_week, monday.strftime("%Y-%m-%d"), sunday.strftime("%Y-%m-%d"))

    # First ensure daily sessions exist for each day
    d = monday
    while d <= min(sunday, datetime.now()):
        sess_path = SESSIONS_DIR / f"{d.strftime('%Y-%m-%d')}.json"
        if not sess_path.exists():
            snap_path = SNAPSHOTS_DIR / f"{d.strftime('%Y-%m-%d')}.jsonl"
            if snap_path.exists():
                log.info("Generating missing sessions for %s", d.strftime("%Y-%m-%d"))
                run_daily(d)
        d += timedelta(days=1)

    # Load all sessions for the week
    all_sessions = _load_sessions_range(monday, sunday)
    if not all_sessions:
        log.warning("No sessions for week W%02d", iso_week)

    md = render_weekly_md(date, all_sessions, [])
    WEEKLY_DIR.mkdir(parents=True, exist_ok=True)
    md_path = WEEKLY_DIR / f"{iso_year}-W{iso_week:02d}.md"
    with open(md_path, "w") as f:
        f.write(md)
    log.info("Weekly report written: %s", md_path)
    print(f"✓ Weekly-Report: {md_path}")


def run_monthly(date: datetime) -> None:
    year, month = date.year, date.month
    first_day = date.replace(day=1)
    if month == 12:
        last_day = date.replace(year=year + 1, month=1, day=1) - timedelta(days=1)
    else:
        last_day = date.replace(month=month + 1, day=1) - timedelta(days=1)
    # Don't go past today
    last_day = min(last_day, datetime.now())

    log.info("Monthly report %s %d", MONTH_NAMES[month], year)

    # Ensure daily sessions exist
    d = first_day
    while d <= last_day:
        sess_path = SESSIONS_DIR / f"{d.strftime('%Y-%m-%d')}.json"
        if not sess_path.exists():
            snap_path = SNAPSHOTS_DIR / f"{d.strftime('%Y-%m-%d')}.jsonl"
            if snap_path.exists():
                log.info("Generating missing sessions for %s", d.strftime("%Y-%m-%d"))
                run_daily(d)
        d += timedelta(days=1)

    all_sessions = _load_sessions_range(first_day, last_day)
    if not all_sessions:
        log.warning("No sessions for %s %d", MONTH_NAMES[month], year)

    md = render_monthly_md(date, all_sessions)
    MONTHLY_DIR.mkdir(parents=True, exist_ok=True)
    md_path = MONTHLY_DIR / f"{year}-{month:02d}.md"
    with open(md_path, "w") as f:
        f.write(md)
    log.info("Monthly report written: %s", md_path)
    print(f"✓ Monthly-Report: {md_path}")


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def main() -> None:
    parser = argparse.ArgumentParser(description="WorkTracker Aggregator")
    parser.add_argument("--mode", choices=["daily", "weekly", "monthly"], required=True)
    parser.add_argument("--date", help="Date in YYYY-MM-DD format (default: today)", default=None)
    parser.add_argument("--scheduled", action="store_true",
                        help="Set by launchd: before noon, process yesterday instead of today.")
    parser.add_argument("--progress", action="store_true",
                        help="Emit live phase-based progress on stderr.")
    parser.add_argument("--tag", default="",
                        help="Label to prefix live progress lines with (e.g. the date).")
    args = parser.parse_args()

    if args.date:
        target = datetime.strptime(args.date, "%Y-%m-%d")
    elif args.scheduled and args.mode == "daily":
        target = scheduled_target(datetime.now())
    else:
        target = datetime.now()

    prog = Progress(enabled=args.progress, tag=args.tag)

    # In progress mode, keep stderr clean — file logging still works.
    if args.progress:
        for _h in list(log.handlers):
            if isinstance(_h, logging.StreamHandler) and not isinstance(
                _h, logging.FileHandler
            ):
                log.removeHandler(_h)

    if args.mode == "daily":
        run_daily(target, progress=prog)
    elif args.mode == "weekly":
        run_weekly(target)
    elif args.mode == "monthly":
        run_monthly(target)


if __name__ == "__main__":
    main()
