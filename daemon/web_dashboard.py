#!/usr/bin/env python3
"""WorkTracker Web Dashboard — Flask Server"""

import json
import math
import os
from datetime import datetime, timedelta
from pathlib import Path

from flask import Flask, abort, jsonify, render_template_string, request, send_from_directory
import subprocess

from aggregator import aggregate_topics
from web_categories import build_web_category_tree, classify_url
import categories as catpool

app = Flask(__name__)


def sanitize_for_json(obj):
    """Replace NaN/Inf floats with None so JSON serialization works."""
    if isinstance(obj, float) and (math.isnan(obj) or math.isinf(obj)):
        return None
    if isinstance(obj, dict):
        return {k: sanitize_for_json(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [sanitize_for_json(v) for v in obj]
    return obj

import fnmatch
import yaml

BASE = Path.home() / "WorkTracker"
PATTERNS_FILE = BASE / "daemon" / "project_patterns.yaml"
PATTERNS_DEFAULT_FILE = BASE / "daemon" / "project_patterns.default.yaml"
CONFIG_FILE = BASE / "daemon" / "config.yaml"
CONFIG_DEFAULT_FILE = BASE / "daemon" / "config.default.yaml"


def _paths_from_config():
    try:
        with open(CONFIG_FILE) as f:
            cfg = yaml.safe_load(f) or {}
        col = cfg.get("collector", {})
        agg = cfg.get("aggregator", {})
        summaries = Path(agg["summaries_dir"]).expanduser()
        return (
            Path(col["data_dir"]),
            Path(agg["sessions_dir"]),
            Path(col["screenshot"]["dir"]),
            summaries,
            Path(col["log_dir"]),
        )
    except Exception:
        summaries = BASE / "summaries"
        return (
            BASE / "data" / "snapshots",
            BASE / "data" / "sessions",
            BASE / "data" / "screenshots",
            summaries,
            BASE / "logs",
        )


DATA_SNAP, DATA_SESS, DATA_SCREENSHOTS, SUMMARIES, LOGS = _paths_from_config()

# Apps that represent inactive/lock-screen state — excluded from stats
INACTIVE_APPS = {"loginwindow"}


def _ensure_user_config() -> None:
    """Bootstrap config.yaml from config.default.yaml on first run."""
    if CONFIG_FILE.exists() or not CONFIG_DEFAULT_FILE.exists():
        return
    CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
    CONFIG_FILE.write_text(CONFIG_DEFAULT_FILE.read_text())


def _load_app_categories():
    """Load app_categories from default + user project_patterns files.

    Default values provide the baseline; any user-file keys override
    per category name.
    """
    merged: dict = {}
    for path in (PATTERNS_DEFAULT_FILE, PATTERNS_FILE):
        try:
            with open(path) as f:
                data = yaml.safe_load(f) or {}
            merged.update(data.get("app_categories") or {})
        except Exception:
            continue
    return merged


import unicodedata
import re

_INVISIBLE_RE = re.compile(
    r"[\u200e\u200f\u200b\u200c\u200d\u2060\u2061\u2062\u2063\u2064"
    r"\ufeff\u00ad\u034f\u061c\u2028\u2029\u202a-\u202e\u2066-\u2069]"
)


def _clean_name(name):
    """Strip invisible unicode chars (LRM, soft-hyphen, ZWS, etc.)."""
    return _INVISIBLE_RE.sub("", name or "")


def classify_app(app_name, categories=None):
    """Return the category for an app name using current config."""
    if categories is None:
        categories = _load_app_categories()
    return catpool.classify_app(app_name, categories)


# ── Daten ────────────────────────────────────────────────────


def tail_jsonl(path, n=30):
    try:
        with open(path, "rb") as f:
            f.seek(0, 2)
            fsize = f.tell()
            if fsize == 0:
                return []
            f.seek(max(0, fsize - n * 8192))
            lines = f.read().decode("utf-8", errors="replace").strip().split("\n")
            result = []
            for l in lines[-n:]:
                try:
                    result.append(json.loads(l))
                except json.JSONDecodeError:
                    pass
            return result
    except FileNotFoundError:
        return []


def load_sessions(date_str):
    path = DATA_SESS / f"{date_str}.json"
    try:
        with open(path) as f:
            sessions = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return []
    # Canonicalize legacy category names when reading the category pool. Derive
    # activity_category for older sessions that do not have one (project → web → tool).
    for s in sessions:
        if s.get("category"):
            s["category"] = catpool.canonical(s["category"])
        if s.get("web_category"):
            s["web_category"] = catpool.canonical(s["web_category"])
        if not s.get("activity_category"):
            s["activity_category"] = catpool.derive_activity_category(s)
    return sessions


def _dates_in_range(start_str, end_str):
    """Yield YYYY-MM-DD strings from start..end inclusive."""
    start = datetime.strptime(start_str, "%Y-%m-%d").date()
    end = datetime.strptime(end_str, "%Y-%m-%d").date()
    if end < start:
        start, end = end, start
    d = start
    one = timedelta(days=1)
    while d <= end:
        yield d.strftime("%Y-%m-%d")
        d += one


_NO_TOPIC = "(no topic)"
_NO_PROJECT = "(no project)"
_NO_APP = "(unknown app)"


def aggregate_triples(sessions):
    """Group sessions by (topic, project, app_name).

    Missing/empty values get placeholder labels so they still appear in
    visualizations. Returns list sorted by duration desc.
    """
    buckets = {}
    proj_cat = {}  # project -> category (last non-empty value wins)
    for s in sessions:
        topic = (s.get("topic") or "").strip() or _NO_TOPIC
        project = (s.get("project") or "").strip() or _NO_PROJECT
        app_name = (s.get("app_name") or "").strip() or _NO_APP
        dur = int(s.get("duration_seconds", 0) or 0)
        if dur <= 0:
            continue
        cat = (s.get("category") or "").strip()
        if cat:
            proj_cat[project] = cat
        key = (topic, project, app_name)
        if key not in buckets:
            buckets[key] = {"sec": 0, "count": 0}
        buckets[key]["sec"] += dur
        buckets[key]["count"] += 1
    items = [
        {"topic": t, "project": p, "app": a, "sec": v["sec"], "count": v["count"],
         "category": proj_cat.get(p, "")}
        for (t, p, a), v in buckets.items()
    ]
    items.sort(key=lambda x: x["sec"], reverse=True)
    return items


def snapshot_count(date_str):
    path = DATA_SNAP / f"{date_str}.jsonl"
    try:
        with open(path, "rb") as f:
            return sum(1 for _ in f)
    except FileNotFoundError:
        return 0


def _pgrep_process(pattern):
    """Return (pid, started_epoch) for the first process matching *pattern*.

    Uses ``ps -Ao pid,lstart,command`` so it finds both launchd-managed and
    plain user-launched processes (e.g. when collector is started via
    ``wt start`` instead of launchctl).
    """
    try:
        r = subprocess.run(
            ["ps", "-Axo", "pid=,lstart=,command="],
            capture_output=True, text=True, timeout=3,
        )
        if r.returncode != 0:
            return None
        from datetime import datetime as _dt
        for line in r.stdout.splitlines():
            line = line.strip()
            if pattern not in line:
                continue
            # Format: "12345 Wed Apr 15 01:23:45 2026 /path/to/cmd args"
            parts = line.split(None, 1)
            if len(parts) < 2:
                continue
            try:
                pid = int(parts[0])
            except ValueError:
                continue
            rest = parts[1]
            # lstart is a fixed 24-char field in ps output format "%c"
            # e.g. "Wed Apr 15 01:23:45 2026"
            tokens = rest.split(None, 5)
            if len(tokens) < 6:
                continue
            lstart_str = " ".join(tokens[:5])
            try:
                started = _dt.strptime(lstart_str, "%a %b %d %H:%M:%S %Y")
                return (pid, started.timestamp())
            except ValueError:
                return (pid, None)
    except Exception:
        pass
    return None


def launchd_status(label):
    """Return status for a launchd label with a pgrep fallback.

    Fields:
      loaded:     bool — launchctl knows about this label
      running:    bool — there is an active process for this collector
      pid:        int|None — PID of the running process
      started_at: float|None — epoch seconds when the process started
      uptime_sec: int|None — seconds since the process started
      exit:       int|None — last exit status (launchd only)
    """
    info = {
        "loaded": False, "running": False, "pid": None,
        "started_at": None, "uptime_sec": None, "exit": None,
    }

    # 1. Primary path: launchctl for properly installed services.
    try:
        r = subprocess.run(
            ["launchctl", "list", label],
            capture_output=True, text=True, timeout=3,
        )
        if r.returncode == 0:
            info["loaded"] = True
            for line in r.stdout.split("\n"):
                if "LastExitStatus" in line:
                    for tok in line.replace('"', "").replace(";", "").split():
                        try:
                            info["exit"] = int(tok)
                        except ValueError:
                            pass
            lines = r.stdout.strip().split("\n")
            if len(lines) >= 2:
                tok = lines[1].split()
                if tok and tok[0] != "-":
                    try:
                        info["pid"] = int(tok[0])
                    except ValueError:
                        pass
    except Exception:
        pass

    # 2. Fallback: pgrep for plain user-launched processes.
    #    Map known labels → process-search patterns.
    if not info["pid"]:
        pattern = None
        if "collector" in label:
            pattern = "daemon/collector.py"
        elif "aggregator" in label:
            pattern = "daemon/aggregator.py"
        if pattern:
            found = _pgrep_process(pattern)
            if found:
                info["pid"], started = found
                info["started_at"] = started

    # 3. If we have a PID, get its start time via ps (if we didn't already).
    if info["pid"] and info["started_at"] is None:
        try:
            from datetime import datetime as _dt
            r = subprocess.run(
                ["ps", "-o", "lstart=", "-p", str(info["pid"])],
                capture_output=True, text=True, timeout=2,
            )
            if r.returncode == 0 and r.stdout.strip():
                started = _dt.strptime(r.stdout.strip(), "%a %b %d %H:%M:%S %Y")
                info["started_at"] = started.timestamp()
        except Exception:
            pass

    if info["pid"]:
        info["running"] = True
        if info["started_at"]:
            info["uptime_sec"] = int(datetime.now().timestamp() - info["started_at"])

    return info


def latest_report(report_type):
    d = SUMMARIES / report_type
    try:
        files = sorted(d.glob("*.md"))
        if files:
            f = files[-1]
            st = f.stat()
            return {
                "name": f.name,
                "size": st.st_size,
                "path": str(f),
                "mtime": st.st_mtime,
            }
    except Exception:
        pass
    return None


def latest_report_group(report_type):
    """Return the latest group of files (raw, summary, short-summary) for a report type."""
    d = SUMMARIES / report_type
    try:
        # Find the latest base date by looking at all .md files
        all_files = sorted(d.glob("*.md"))
        if not all_files:
            return None

        # Get unique base prefixes (e.g. "2026-04-06", "2026-W15", "2026-04")
        bases = set()
        for f in all_files:
            name = f.name
            if name.startswith("."):
                continue
            if name.endswith("-short-summary.md"):
                bases.add(name.replace("-short-summary.md", ""))
            elif name.endswith("-summary.md"):
                bases.add(name.replace("-summary.md", ""))
            else:
                bases.add(name.replace(".md", ""))

        if not bases:
            return None

        latest_base = sorted(bases)[-1]
        group = {}
        for suffix, label in [(".md", "raw"), ("-summary.md", "summary"), ("-short-summary.md", "short")]:
            f = d / (latest_base + suffix)
            if f.exists():
                st = f.stat()
                group[label] = {
                    "name": f.name,
                    "size": st.st_size,
                    "mtime": st.st_mtime,
                }
        return group if group else None
    except Exception:
        return None


def all_reports(report_type):
    d = SUMMARIES / report_type
    try:
        files = sorted(d.glob("*.md"), reverse=True)
        result = []
        for f in files:
            st = f.stat()
            result.append({
                "name": f.name,
                "size": st.st_size,
                "mtime": st.st_mtime,
            })
        return result
    except Exception:
        return []


def log_tail(path, n=5):
    try:
        with open(path, "rb") as f:
            f.seek(0, 2)
            fsize = f.tell()
            if fsize == 0:
                return []
            f.seek(max(0, fsize - 4096))
            lines = f.read().decode("utf-8", errors="replace").strip().split("\n")
            return lines[-n:]
    except FileNotFoundError:
        return []


# ── API ──────────────────────────────────────────────────────


@app.route("/api/live")
def api_live():
    now = datetime.now()
    today = now.strftime("%Y-%m-%d")

    # Load config for interval (bootstraps user file on first run)
    try:
        _ensure_user_config()
        import yaml as _yaml
        with open(CONFIG_FILE) as _cf:
            _cfg = _yaml.safe_load(_cf) or {}
        interval = _cfg.get("collector", {}).get("interval_seconds", 10)
    except Exception:
        interval = 10

    snaps = tail_jsonl(DATA_SNAP / f"{today}.jsonl", 30)
    latest = snaps[-1] if snaps else None
    sessions = load_sessions(today)
    snap_total = snapshot_count(today)

    # Services
    services = {
        "collector": launchd_status("com.peab.worktracker.collector"),
        "agg_daily": launchd_status("com.peab.worktracker.aggregator.daily"),
        "agg_weekly": launchd_status("com.peab.worktracker.aggregator.weekly"),
        "agg_monthly": launchd_status("com.peab.worktracker.aggregator.monthly"),
    }

    # Live activity
    live = None
    if latest:
        aa = latest.get("active_app", {})
        inp = latest.get("input", {})

        # Input rates from last N snapshots
        recent = snaps[-6:]
        span = len(recent) * interval
        keys_pm = int(sum(s.get("input", {}).get("keystrokes", 0) for s in recent) * 60 / span) if span else 0
        clicks_pm = int(sum(
            s.get("input", {}).get("mouse_clicks_left", 0) +
            s.get("input", {}).get("mouse_clicks_right", 0)
            for s in recent
        ) * 60 / span) if span else 0
        scroll_pm = int(sum(s.get("input", {}).get("scroll_events", 0) for s in recent) * 60 / span) if span else 0

        live = {
            "app": aa.get("name"),
            "window": aa.get("window_title"),
            "media": latest.get("media"),
            "keys_pm": keys_pm,
            "clicks_pm": clicks_pm,
            "scroll_pm": scroll_pm,
            "idle_kb": inp.get("idle_seconds_keyboard", 0),
            "idle_ms": inp.get("idle_seconds_mouse", 0),
            "system": latest.get("system"),
            "git": latest.get("git"),
            "ts": latest.get("ts"),
        }

    # Daily statistics (exclude lock-screen / inactive apps)
    day_stats = None
    active_sessions = [s for s in sessions if s.get("app_name") not in INACTIVE_APPS]
    if active_sessions:
        total_sec = sum(s.get("duration_seconds", 0) for s in active_sessions)
        focus = [s for s in active_sessions if s.get("duration_seconds", 0) >= 1500]
        focus_sec = sum(s.get("duration_seconds", 0) for s in focus)
        apps = [s.get("app_name", "") for s in active_sessions]
        switches = sum(1 for i in range(1, len(apps)) if apps[i] != apps[i - 1])
        clip = sum(len(s.get("clipboard_events", [])) for s in active_sessions)
        keys = sum(s.get("keystrokes_total", 0) for s in active_sessions)
        clicks = sum(s.get("mouse_clicks_total", 0) for s in active_sessions)
        scrolls = sum(s.get("scroll_events_total", 0) for s in active_sessions)

        # Projects (exclude "Other")
        projects = {}
        for s in active_sessions:
            p = s.get("project", "Other")
            if p == "Other":
                continue
            if p not in projects:
                projects[p] = {"sec": 0, "n": 0, "intensity": []}
            projects[p]["sec"] += s.get("duration_seconds", 0)
            projects[p]["n"] += 1
            i = s.get("intensity_score")
            if i is not None:
                projects[p]["intensity"].append(i)

        proj_total_sec = sum(pd["sec"] for pd in projects.values())
        proj_list = []
        for pn, pd in sorted(projects.items(), key=lambda x: x[1]["sec"], reverse=True):
            avg_i = sum(pd["intensity"]) / len(pd["intensity"]) if pd["intensity"] else 0
            proj_list.append({
                "name": pn,
                "sec": pd["sec"],
                "pct": round(pd["sec"] / proj_total_sec * 100, 1) if proj_total_sec else 0,
                "sessions": pd["n"],
                "intensity": round(avg_i, 1),
            })

        # App categories with per-app breakdown (live from config)
        _app_cats = _load_app_categories()
        cat_times = {}
        cat_apps = {}  # {category: {app_name: sec}}
        for s in active_sessions:
            a = s.get("app_name", "Unknown")
            c = classify_app(a, _app_cats)
            dur = s.get("duration_seconds", 0)
            if c not in cat_times:
                cat_times[c] = {"sec": 0, "n": 0}
            cat_times[c]["sec"] += dur
            cat_times[c]["n"] += 1
            if c not in cat_apps:
                cat_apps[c] = {}
            cat_apps[c][a] = cat_apps[c].get(a, 0) + dur
        cat_list = []
        for c, d in sorted(cat_times.items(), key=lambda x: x[1]["sec"], reverse=True):
            apps_in_cat = [
                {"name": a, "sec": s, "pct": round(s / total_sec * 100, 1)}
                for a, s in sorted(cat_apps.get(c, {}).items(), key=lambda x: x[1], reverse=True)
            ]
            cat_list.append({
                "name": c, "sec": d["sec"],
                "pct": round(d["sec"] / total_sec * 100, 1),
                "sessions": d["n"],
                "apps": apps_in_cat,
            })

        # Apps
        app_times = {}
        for s in active_sessions:
            a = s.get("app_name", "Unknown")
            app_times[a] = app_times.get(a, 0) + s.get("duration_seconds", 0)
        app_list = [
            {"name": a, "sec": t, "pct": round(t / total_sec * 100, 1)}
            for a, t in sorted(app_times.items(), key=lambda x: x[1], reverse=True)
        ]

        # Hourly activity
        hourly = [0] * 24
        for s in active_sessions:
            try:
                h = datetime.fromisoformat(s["start"]).hour
                hourly[h] += s.get("duration_seconds", 0)
            except Exception:
                pass

        hrs = total_sec / 3600 if total_sec else 1

        # Zeitspanne / Pausen / Session-Kennzahlen
        starts, ends = [], []
        for s in active_sessions:
            try:
                st = datetime.fromisoformat(s["start"])
                starts.append(st)
                ends.append(st + timedelta(seconds=s.get("duration_seconds", 0)))
            except Exception:
                pass
        first_start = min(starts).strftime("%H:%M") if starts else None
        last_end = max(ends).strftime("%H:%M") if ends else None
        span_sec = int((max(ends) - min(starts)).total_seconds()) if starts else 0
        pause_sec = int(max(0, span_sec - total_sec))
        longest_sec = max(s.get("duration_seconds", 0) for s in active_sessions)
        intens_vals = [s.get("intensity_score") for s in active_sessions
                       if s.get("intensity_score") is not None]
        avg_intensity = round(sum(intens_vals) / len(intens_vals), 1) if intens_vals else 0
        peak_hour = hourly.index(max(hourly)) if any(hourly) else None
        shots_total = sum(len(s.get("screenshot_paths") or []) for s in active_sessions)

        # Per-hour series for the stat-tile sparklines
        hs = {k: [0] * 24 for k in (
            "sessions", "focus", "switches", "keys", "clicks",
            "scrolls", "clipboard", "screenshots")}
        h_apps = [set() for _ in range(24)]
        h_projects = [set() for _ in range(24)]
        h_topics = [set() for _ in range(24)]
        h_int = [[] for _ in range(24)]
        h_dur = [[] for _ in range(24)]
        prev_app = None
        for s in active_sessions:
            try:
                h = datetime.fromisoformat(s["start"]).hour
            except Exception:
                prev_app = s.get("app_name", "")
                continue
            a = s.get("app_name", "")
            dur = s.get("duration_seconds", 0)
            hs["sessions"][h] += 1
            if dur >= 1500:
                hs["focus"][h] += dur
            hs["keys"][h] += s.get("keystrokes_total", 0)
            hs["clicks"][h] += s.get("mouse_clicks_total", 0)
            hs["scrolls"][h] += s.get("scroll_events_total", 0)
            hs["clipboard"][h] += len(s.get("clipboard_events", []))
            hs["screenshots"][h] += len(s.get("screenshot_paths") or [])
            if prev_app is not None and a != prev_app:
                hs["switches"][h] += 1
            prev_app = a
            h_apps[h].add(a)
            p = s.get("project")
            if p and p != "Other":
                h_projects[h].add(p)
            t = s.get("topic")
            if t:
                h_topics[h].add(t)
            i = s.get("intensity_score")
            if i is not None:
                h_int[h].append(i)
            h_dur[h].append(dur)
        hourly_series = {
            **hs,
            "active": [int(v) for v in hourly],
            "apps": [len(x) for x in h_apps],
            "projects": [len(x) for x in h_projects],
            "topics": [len(x) for x in h_topics],
            "intensity": [round(sum(v) / len(v), 1) if v else 0 for v in h_int],
            "avg_session": [int(sum(v) / len(v)) if v else 0 for v in h_dur],
            "longest": [int(max(v)) if v else 0 for v in h_dur],
        }

        # Topics (grouped by `topic` field, filled by topic_extractor)
        topic_list = aggregate_topics(active_sessions, top_n=12, min_sec=60)

        day_stats = {
            "total_sec": total_sec,
            "sessions": len(active_sessions),
            "focus_count": len(focus),
            "focus_sec": focus_sec,
            "switches": switches,
            "switches_ph": round(switches / hrs, 1),
            "keys": keys,
            "clicks": clicks,
            "scrolls": scrolls,
            "clipboard": clip,
            "first_start": first_start,
            "last_end": last_end,
            "span_sec": span_sec,
            "pause_sec": pause_sec,
            "avg_session_sec": int(total_sec / len(active_sessions)),
            "longest_session_sec": longest_sec,
            "avg_intensity": avg_intensity,
            "peak_hour": peak_hour,
            "keys_ph": int(keys / hrs),
            "clicks_ph": int(clicks / hrs),
            "scrolls_ph": int(scrolls / hrs),
            # ~100 px per scroll event at 96 dpi → meters
            "scroll_m": round(scrolls * 100 * 0.0254 / 96, 1),
            "clipboard_ph": round(clip / hrs, 1),
            "sessions_ph": round(len(active_sessions) / hrs, 1),
            "screenshots_ph": round(shots_total / hrs, 1),
            "app_count": len(app_times),
            "project_count": len(projects),
            "screenshots": shots_total,
            "hourly_series": hourly_series,
            "projects": proj_list,
            "topics": topic_list,
            "app_categories": cat_list,
            "apps": app_list,
            "hourly": hourly,
            "web_categories": build_web_category_tree(active_sessions),
        }

    # Recent Sessions (exclude inactive apps)
    recent_sess = []
    for s in reversed(active_sessions):
        try:
            t = datetime.fromisoformat(s["start"]).strftime("%H:%M")
        except Exception:
            t = "—"
        shots = [p for p in (s.get("screenshot_paths") or []) if isinstance(p, str) and p]
        first_shot_url = ""
        if shots:
            try:
                parts = shots[0].split("/")
                first_shot_url = f"/screenshots/file/{parts[-2]}/{parts[-1]}"
            except Exception:
                first_shot_url = ""
        recent_sess.append({
            "time": t,
            "app": s.get("app_name", "—"),
            "title": (s.get("window_title") or "—")[:60],
            "project": s.get("project", ""),
            "topic": s.get("topic", ""),
            "dur": s.get("duration_seconds", 0),
            "intensity": s.get("intensity_score", 0),
            "screenshots": len(shots),
            "screenshot_url": first_shot_url,
        })

    # Reports
    reports = {
        "daily": latest_report("daily"),
        "weekly": latest_report("weekly"),
        "monthly": latest_report("monthly"),
    }
    report_groups = {
        "daily": latest_report_group("daily"),
        "weekly": latest_report_group("weekly"),
        "monthly": latest_report_group("monthly"),
    }

    # Logs
    logs = log_tail(LOGS / "collector.log", 3)

    return jsonify({
        "ts": now.isoformat(),
        "today": today,
        "snap_total": snap_total,
        "interval": interval,
        "services": services,
        "live": live,
        "day": day_stats,
        "recent_sessions": recent_sess,
        "reports": reports,
        "report_groups": report_groups,
        "logs": logs,
    })


@app.route("/api/rhythm")
@app.route("/api/rhythm/<int:weeks>")
def api_rhythm(weeks=2):
    """Return heatmap data for the last N weeks.

    Rhythm days follow a 06:00 → 06:00 definition: each day spans from
    06:00 on its start date to 06:00 on the next calendar day. Returned
    ``hours`` arrays are already ordered by display position, starting at
    ``display_start`` (6) and wrapping through midnight back to 05:00.
    """
    from rhythm_heatmap import get_active_hours
    from datetime import timedelta as td

    weeks = min(weeks, 8)
    days = weeks * 7

    DAY_START = 6   # 06:00 → 06:00 day definition (first column = 06:00–07:00)
    DAY_HR_START = 6   # Daytime work: 06:00–20:00
    DAY_HR_END = 20    # Nighttime work: 20:00–06:00

    def _hours_for_rhythm_day(start_date):
        """Return set of wall-clock hours active during start_date 06:00 → next 06:00."""
        active = set()
        # Part 1: start_date 06..23
        h1 = get_active_hours(SUMMARIES / "daily" / f"{start_date.strftime('%Y-%m-%d')}.md")
        for h in h1:
            if h >= DAY_START:
                active.add(h)
        # Part 2: (start_date + 1) 0..5
        next_date = start_date + td(days=1)
        h2 = get_active_hours(SUMMARIES / "daily" / f"{next_date.strftime('%Y-%m-%d')}.md")
        for h in h2:
            if h < DAY_START:
                active.add(h)
        return active

    # The rhythm day that contains "now": if now.hour >= 6, it starts today;
    # otherwise it started yesterday.
    now = datetime.now()
    if now.hour >= DAY_START:
        current_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    else:
        current_start = (now - td(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)

    # Display order: hours 06..23, then 0..5 (24 positions total)
    display_hours = list(range(DAY_START, 24)) + list(range(0, DAY_START))

    result = []
    for i in range(days - 1, -1, -1):
        start_date = current_start - td(days=i)
        hours = _hours_for_rhythm_day(start_date)
        cells = []
        for h in display_hours:
            is_day = DAY_HR_START <= h < DAY_HR_END
            if h in hours:
                cells.append("healthy" if is_day else "unhealthy")
            else:
                cells.append("missed" if is_day else "rest")
        result.append({
            "date": start_date.strftime("%Y-%m-%d"),
            "weekday": start_date.strftime("%a"),
            "weekend": start_date.weekday() >= 5,
            "today": i == 0,
            "hours": cells,
            "active": len(hours),
            "healthy": sum(1 for h in hours if DAY_HR_START <= h < DAY_HR_END),
            "unhealthy": sum(1 for h in hours if h < DAY_HR_START or h >= DAY_HR_END),
        })

    total_active = sum(d["active"] for d in result if d["active"])
    total_healthy = sum(d["healthy"] for d in result)
    total_night = sum(d["unhealthy"] for d in result)
    days_tracked = sum(1 for d in result if d["active"])

    return jsonify({
        "days": result,
        "display_hours": display_hours,
        "day_start": DAY_START,
        "healthy_start": DAY_HR_START,
        "healthy_end": DAY_HR_END,
        "stats": {
            "avg_active": round(total_active / days_tracked, 1) if days_tracked else 0,
            "healthy_pct": round(total_healthy / total_active * 100) if total_active else 0,
            "day_hours": total_healthy,
            "night_hours": total_night,
            "days_tracked": days_tracked,
            "total_days": days,
        }
    })


@app.route("/api/report/<rtype>/<name>")
def api_report(rtype, name):
    if rtype not in ("daily", "weekly", "monthly"):
        return "invalid", 400
    if ".." in name or "/" in name:
        return "invalid", 400
    path = SUMMARIES / rtype / name
    try:
        return path.read_text()
    except FileNotFoundError:
        return "not found", 404


@app.route("/api/reports/<rtype>")
def api_reports_list(rtype):
    if rtype not in ("daily", "weekly", "monthly"):
        return jsonify([]), 400
    return jsonify(all_reports(rtype))


@app.route("/api/open/<rtype>/<name>")
def api_open_file(rtype, name):
    if rtype not in ("daily", "weekly", "monthly"):
        return "invalid type", 400
    if ".." in name or "/" in name:
        return "invalid name", 400
    path = SUMMARIES / rtype / name
    if not path.exists():
        return "not found", 404
    subprocess.Popen(["open", str(path)])
    return jsonify({"ok": True, "path": str(path)})


@app.route("/")
def index():
    return render_template_string(HTML)


@app.route("/explore")
@app.route("/explore/<date>")
def explore(date=None):
    return render_template_string(EXPLORE_HTML)


@app.route("/statistics")
def statistics():
    return render_template_string(STATS_HTML)


# ── API: Explore ────────────────────────────────────────────


def get_available_dates():
    dates = set()
    for f in DATA_SESS.glob("*.json"):
        dates.add(f.stem)
    for f in DATA_SNAP.glob("*.jsonl"):
        dates.add(f.stem)
    return sorted(dates)


def load_all_snapshots(date_str):
    path = DATA_SNAP / f"{date_str}.jsonl"
    result = []
    try:
        with open(path) as f:
            for line in f:
                line = line.strip()
                if line:
                    try:
                        result.append(json.loads(line))
                    except json.JSONDecodeError:
                        pass
    except FileNotFoundError:
        pass
    return result


@app.route("/api/dates")
def api_dates():
    return jsonify(get_available_dates())


@app.route("/api/sessions/<date>")
def api_sessions(date):
    sessions = load_sessions(date)
    active = [s for s in sessions if s.get("app_name") not in INACTIVE_APPS]
    cats = _load_app_categories()
    for s in active:
        s["app_category"] = classify_app(s.get("app_name", ""), cats)
    return jsonify(sanitize_for_json(active))


@app.route("/api/topics/<date>")
def api_topics(date):
    """Return aggregated topics for a single day."""
    sessions = load_sessions(date)
    active = [s for s in sessions if s.get("app_name") not in INACTIVE_APPS]
    topics = aggregate_topics(active, top_n=50, min_sec=30)
    total_with_topic = sum(1 for s in active if (s.get("topic") or "").strip())
    return jsonify({
        "date": date,
        "topics": topics,
        "sessions_total": len(active),
        "sessions_with_topic": total_with_topic,
    })


@app.route("/api/snapshots/<date>/range")
def api_snapshots_range(date):
    from datetime import timezone
    from urllib.parse import unquote
    start = request.args.get("start", "")
    end = request.args.get("end", "")
    if not start or not end:
        return jsonify([]), 400

    # URL decoding may turn '+02:00' into ' 02:00'
    start = start.replace(" ", "+")
    end = end.replace(" ", "+")

    start_dt = datetime.fromisoformat(start).astimezone(timezone.utc)
    end_dt = datetime.fromisoformat(end).astimezone(timezone.utc)

    snaps = load_all_snapshots(date)
    result = []
    for s in snaps:
        ts = datetime.fromisoformat(s["ts"]).astimezone(timezone.utc)
        if ts < start_dt:
            continue
        if ts > end_dt:
            break
        result.append(s)
    return jsonify(result)


@app.route("/api/snapshots/<date>/timeline")
def api_snapshots_timeline(date):
    snaps = load_all_snapshots(date)
    result = []
    for s in snaps:
        inp = s.get("input", {})
        aa = s.get("active_app", {})
        result.append({
            "ts": s.get("ts"),
            "app": aa.get("name"),
            "title": aa.get("window_title"),
            "keys": inp.get("keystrokes", 0),
            "clicks": inp.get("mouse_clicks_left", 0) + inp.get("mouse_clicks_right", 0),
            "scroll": inp.get("scroll_events", 0),
            "idle_kb": inp.get("idle_seconds_keyboard", 0),
            "idle_ms": inp.get("idle_seconds_mouse", 0),
        })
    return jsonify(result)


@app.route("/api/statistics")
def api_statistics():
    """Aggregated topic×project×app triples for a date range."""
    end = request.args.get("end") or datetime.now().strftime("%Y-%m-%d")
    start = request.args.get("start")
    if not start:
        start_dt = datetime.strptime(end, "%Y-%m-%d") - timedelta(days=6)
        start = start_dt.strftime("%Y-%m-%d")

    try:
        datetime.strptime(start, "%Y-%m-%d")
        datetime.strptime(end, "%Y-%m-%d")
    except ValueError:
        return jsonify({"error": "invalid date format, expected YYYY-MM-DD"}), 400

    all_sessions = []
    days_with_data = 0
    for d in _dates_in_range(start, end):
        day_sessions = load_sessions(d)
        if not day_sessions:
            continue
        active = [s for s in day_sessions if s.get("app_name") not in INACTIVE_APPS]
        if active:
            days_with_data += 1
            all_sessions.extend(active)

    triples = aggregate_triples(all_sessions)
    total_sec = sum(t["sec"] for t in triples)
    total_count = sum(t["count"] for t in triples)

    return jsonify(sanitize_for_json({
        "start": start,
        "end": end,
        "days_with_data": days_with_data,
        "total_sec": total_sec,
        "total_sessions": total_count,
        "triples": triples,
    }))


# ── Screenshots ─────────────────────────────────────────────
import re as _re

# Accepted screenshot formats: PNG is what the collector writes; JPG/JPEG
# is what ``wt compress`` produces. The dashboard must serve both so old
# (compressed) days stay visible alongside today's (raw) captures.
_IMG_EXTS = ("png", "jpg", "jpeg")
_IMG_GLOBS = tuple(f"*.{ext}" for ext in _IMG_EXTS)
_MIME_FOR_EXT = {"png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg"}

_SAFE_DATE = _re.compile(r"^\d{4}-\d{2}-\d{2}$")
_SAFE_IMG = _re.compile(r"^[A-Za-z0-9_\-]+\.(?:png|jpe?g)$", _re.IGNORECASE)


def _iter_screenshots(folder):
    """Yield all image files in ``folder`` across supported extensions.

    macOS creates ``._<name>`` AppleDouble shadows on non-HFS+ volumes
    (e.g. external drives formatted exFAT). These are binary resource
    forks, not real images — skip them so the UI stays clean.
    """
    for pat in _IMG_GLOBS:
        for f in folder.glob(pat):
            if f.name.startswith("._"):
                continue
            yield f


def _folder_has_screenshots(folder) -> bool:
    return any(True for _ in _iter_screenshots(folder))


def _mimetype_for(filename: str) -> str:
    ext = filename.rsplit(".", 1)[-1].lower()
    return _MIME_FOR_EXT.get(ext, "application/octet-stream")


def _screenshot_dates() -> list[str]:
    if not DATA_SCREENSHOTS.exists():
        return []
    out = []
    for d in DATA_SCREENSHOTS.iterdir():
        if d.is_dir() and _SAFE_DATE.match(d.name) and _folder_has_screenshots(d):
            out.append(d.name)
    return sorted(out, reverse=True)


def _parse_shot_filename_to_iso(filename: str) -> "str | None":
    """Convert ``YYYYMMDDTHHMMSS.<ext>`` to an ISO timestamp string."""
    stem = filename.rsplit(".", 1)[0]
    try:
        return datetime.strptime(stem, "%Y%m%dT%H%M%S").isoformat()
    except ValueError:
        return None


def _build_path_to_session_map(sessions):
    """Map absolute screenshot paths to the owning session dict."""
    m = {}
    for s in sessions:
        for p in s.get("screenshot_paths") or []:
            if isinstance(p, str) and p:
                m[p] = s
    return m


@app.route("/api/screenshots/dates")
def api_screenshot_dates():
    return jsonify(_screenshot_dates())


@app.route("/api/screenshots/<date>")
def api_screenshots_for_date(date):
    if not _SAFE_DATE.match(date):
        return jsonify({"error": "invalid date"}), 400
    folder = DATA_SCREENSHOTS / date
    if not folder.is_dir():
        return jsonify({"date": date, "items": []})

    sessions = load_sessions(date)
    path_to_session = _build_path_to_session_map(sessions)

    items = []
    for f in sorted(_iter_screenshots(folder)):
        abs_path = str(f)
        sess = path_to_session.get(abs_path)
        ts_iso = _parse_shot_filename_to_iso(f.name)
        item = {
            "filename": f.name,
            "ts": ts_iso,
            "url": f"/screenshots/file/{date}/{f.name}",
            "size_bytes": f.stat().st_size,
            "session_app": (sess or {}).get("app_name") if sess else None,
            "session_project": (sess or {}).get("project") if sess else None,
            "session_topic": (sess or {}).get("topic") if sess else None,
            "session_motivation": (sess or {}).get("motivation_message") if sess else None,
            "session_start": (sess or {}).get("start") if sess else None,
            "session_end": (sess or {}).get("end") if sess else None,
        }
        items.append(item)

    items.sort(key=lambda it: it["ts"] or it["filename"], reverse=True)
    return jsonify({"date": date, "items": items})


@app.route("/screenshots/file/<date>/<filename>")
def screenshot_file(date, filename):
    if not _SAFE_DATE.match(date) or not _SAFE_IMG.match(filename):
        abort(404)
    folder = DATA_SCREENSHOTS / date
    if not (folder / filename).is_file():
        abort(404)
    return send_from_directory(folder, filename, mimetype=_mimetype_for(filename))


@app.route("/screenshots")
def screenshots_page():
    return render_template_string(SCREENSHOTS_HTML)


# ── Docs (static, served from ~/WorkTracker/docs) ────────────────────────────
DOCS_DIR = BASE / "docs"


@app.route("/docs")
@app.route("/docs/")
def docs_index():
    if not (DOCS_DIR / "index.html").exists():
        abort(404)
    return send_from_directory(str(DOCS_DIR), "index.html")


@app.route("/docs/<path:filename>")
def docs_file(filename):
    if ".." in filename:
        abort(400)
    return send_from_directory(str(DOCS_DIR), filename)


# ── HTML ─────────────────────────────────────────────────────

HTML = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>WorkTracker Dashboard</title>
<style>
/* Today: one figure, the day strip and the hourly columns on a shared axis */
.today { margin-bottom: 32px; }
.today-head { display: flex; flex-wrap: wrap; align-items: flex-end; gap: 20px 44px; margin-bottom: 24px; }
.today-main { margin-right: auto; }
.today-main h1 { font-size: 16px; font-weight: 600; color: var(--muted); }
.today-total { font-size: clamp(44px, 5vw, 68px); line-height: 1.05; font-weight: 750; letter-spacing: -.03em; color: var(--strong); }
.today-total small { font-size: 18px; font-weight: 500; letter-spacing: 0; color: var(--muted); margin-left: 8px; }
.facts { display: flex; flex-wrap: wrap; gap: 14px 36px; margin: 0; }
.facts dt { font-size: 13px; color: var(--muted); }
.facts dd { margin: 0; font-size: 22px; line-height: 1.25; font-weight: 650; color: var(--strong); }
.facts dd small { display: block; font-size: 13px; font-weight: 400; color: var(--muted); }

.readout { display: grid; grid-template-columns: auto minmax(0, 1fr); gap: 0 18px; align-items: center; min-height: 48px; margin-bottom: 12px; }
.readout time { grid-row: 1 / 3; font: 600 30px/1 var(--mono); color: var(--strong); }
.readout span { white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.readout span:nth-of-type(1) { font-size: 16px; color: var(--strong); font-weight: 550; }
.readout span:nth-of-type(2) { font-size: 14px; color: var(--muted); }
.day { --strip: 64px; position: relative; cursor: ew-resize; }
.strip { position: relative; height: var(--strip); background: var(--sunken); border-radius: 4px; overflow: hidden; }
.strip-in { position: absolute; inset: 0; animation: wipe .9s var(--ease) both; }
@keyframes wipe { from { clip-path: inset(0 100% 0 0); } to { clip-path: inset(0); } }
.strip-in i { position: absolute; top: 0; bottom: 0; transition: opacity .2s; }
.today.focusing .strip-in i:not(.hit) { opacity: .18; }
.hours-chart { position: relative; height: 96px; margin-top: 10px; display: grid; grid-template-columns: repeat(24, 1fr); border-bottom: 1px solid var(--line); }
.hours-chart::before { content: ""; position: absolute; inset: 0 0 auto; border-top: 1px solid var(--line); }
.hours-chart::after { content: ""; position: absolute; inset: 50% 0 auto; border-top: 1px solid var(--line); }
.hour { position: relative; z-index: 1; display: flex; justify-content: center; align-items: flex-end; height: 100%; }
.hour i { width: min(24px, 64%); height: calc(var(--v) * 100%); background: var(--s0); border-radius: 4px 4px 0 0; transform-origin: bottom;
  transition: height .6s var(--ease), background .15s; animation: grow .7s var(--ease) both; animation-delay: calc(var(--i) * 18ms); }
.hour.on i { background: var(--s1); }
@keyframes grow { from { transform: scaleY(0); } }
.ylab { position: absolute; right: 0; z-index: 2; transform: translateY(2px); font-size: 12px; color: var(--faint); background: var(--ground); padding-left: 5px; pointer-events: none; }
.axis { position: relative; height: 22px; margin-top: 6px; font-size: 13px; color: var(--muted); font-variant-numeric: tabular-nums; }
.axis b { position: absolute; font-weight: 400; transform: translateX(-50%); }
.axis b:first-child { transform: none; } .axis b:last-child { transform: translateX(-100%); }
.cursor { position: absolute; top: -5px; bottom: 23px; width: 2px; margin-left: -1px; z-index: 3; background: var(--strong); pointer-events: none; }
.day input { position: absolute; inset: 0; width: 100%; height: 100%; margin: 0; opacity: 0; cursor: ew-resize; z-index: 4; }
.day:has(input:focus-visible) { outline: 2px solid var(--link); outline-offset: 6px; border-radius: 4px; }
.legend { display: flex; flex-wrap: wrap; gap: 4px 6px; margin: 12px -8px 0; }
.legend button { display: inline-flex; align-items: center; gap: 8px; padding: 4px 8px; font-size: 14px; color: var(--text); background: none; border: 0; border-radius: 6px; cursor: pointer; transition: background .15s; }
.legend button:hover, .legend button[aria-pressed=true] { background: var(--sunken); color: var(--strong); }
.legend span:last-child { color: var(--muted); font-variant-numeric: tabular-nums; }

.grid { display: grid; gap: 16px; grid-template-columns: repeat(6, minmax(0, 1fr)); }
.grid > .card { grid-column: span 2; }
.grid > .wide { grid-column: 1 / -1; }
.grid > .two { grid-column: span 4; }
@media (max-width: 1150px) { .grid > .card { grid-column: span 3; } .grid > .two, .grid > .wide { grid-column: 1 / -1; } }
@media (max-width: 720px) { .grid > .card { grid-column: 1 / -1; } .readout time { font-size: 24px; } .day { --strip: 52px; } .axis b:not(:nth-child(3n+1)) { display: none; } }

/* Live */
.live-app { font-size: 22px; line-height: 1.3; font-weight: 680; color: var(--strong); }
.live-window { color: var(--muted); white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.live-media { margin-top: 6px; }
.idle-banner { display: none; margin-top: 10px; padding: 7px 11px; background: var(--sunken); border-radius: 6px; color: var(--strong); }
.idle-banner.show { display: block; }
.meters { display: grid; gap: 10px; margin-top: 18px; }
.meter { display: grid; grid-template-columns: 64px 1fr 44px; gap: 12px; align-items: center; }
.meter-bar { height: 8px; border-radius: 4px; overflow: hidden; background: color-mix(in srgb, var(--s1) 20%, var(--surface)); }
.meter-fill { height: 100%; width: 0; border-radius: 4px; background: var(--s1); transition: width .8s var(--ease); }
.meter-val { text-align: right; color: var(--strong); font-variant-numeric: tabular-nums; }
.sys-row { display: flex; flex-wrap: wrap; gap: 4px 18px; margin-top: 18px; color: var(--muted); font-size: 13px; }

/* Expandable categories */
.tree-row { width: 100%; padding: 0; text-align: left; background: none; border: 0; color: inherit; }
button.tree-row { cursor: pointer; }
button.tree-row:hover .bar-name { color: var(--strong); }
.tree .bar-name { display: flex; align-items: center; gap: 7px; }
.tree .bar-name span:last-child { overflow: hidden; text-overflow: ellipsis; }
.chev { width: 12px; flex: none; display: grid; color: var(--faint); transition: transform .25s var(--ease); }
[aria-expanded=true] .chev { transform: rotate(90deg); }
.subs { display: grid; grid-template-rows: 0fr; visibility: hidden; transition: grid-template-rows .3s var(--ease), visibility .3s; }
.subs.open { grid-template-rows: 1fr; visibility: visible; }
.subs > div { overflow: hidden; min-height: 0; }
.subs .bar-row { font-size: 13px; min-height: 26px; }
.subs .bar-name { padding-left: 19px; color: var(--muted); }
.subs .subs .bar-name { padding-left: 38px; }
.subs .bar-fill { opacity: .6; }

/* Activity details */
.metrics { display: grid; grid-template-columns: repeat(auto-fit, minmax(min(340px, 100%), 1fr)); gap: 8px 44px; }
.metrics h3 { font-size: 14px; font-weight: 600; color: var(--muted); padding-bottom: 6px; border-bottom: 1px solid var(--line); }
.metric { display: grid; grid-template-columns: 112px minmax(60px, 1fr) minmax(112px, auto); gap: 14px; align-items: center; min-height: 44px; border-bottom: 1px solid var(--line); }
.metric:last-child { border-bottom: 0; }
.metric-val { text-align: right; color: var(--strong); font-weight: 600; font-variant-numeric: tabular-nums; line-height: 1.25; }
.metric-val small { display: block; font-size: 12px; font-weight: 400; color: var(--muted); }
.spark { display: grid; grid-template-columns: repeat(24, 1fr); gap: 1px; height: 24px; align-items: end; }
.spark i { display: flex; align-items: end; height: 100%; }
.spark i::after { content: ""; width: 100%; height: max(1px, calc(var(--v) * 100%)); background: var(--s0); border-radius: 1px 1px 0 0; transition: height .5s var(--ease); }
.spark i.hi::after, .spark i:hover::after { background: var(--s1); }

/* Rhythm */
.heat { display: grid; grid-template-columns: 84px repeat(24, minmax(0, 1fr)) 36px; gap: 2px; align-items: center; font-size: 13px; color: var(--muted); font-variant-numeric: tabular-nums; }
.heat .cell { height: 16px; border-radius: 2px; background: var(--sunken); }
.heat .healthy { background: var(--s4); }
.heat .unhealthy { background: var(--s1); }
.heat .cell:hover { box-shadow: 0 0 0 2px var(--strong); z-index: 1; }
.heat .now { color: var(--strong); font-weight: 650; }
.heat .tot { text-align: right; }
.heat .gap { grid-column: 1 / -1; height: 6px; }
.heat-foot { display: flex; flex-wrap: wrap; gap: 10px 30px; align-items: center; margin-top: 16px; color: var(--muted); }
.heat-foot b { color: var(--strong); font-weight: 650; }
.heat-foot span { display: inline-flex; align-items: center; gap: 7px; }
.ratio { display: flex; gap: 2px; width: 180px; height: 8px; }
.ratio i { border-radius: 4px; transition: flex-grow .6s var(--ease); }

/* Services, reports, log */
.card h3 { font-size: 14px; font-weight: 600; color: var(--muted); margin: 18px 0 4px; }
.svc { display: grid; grid-template-columns: 10px 1fr auto; gap: 2px 10px; align-items: center; min-height: 46px; }
.svc.svc-working { opacity: .55; }
.svc-dot { width: 9px; height: 9px; border-radius: 50%; border: 2px solid var(--s0); }
.svc-dot.on { background: var(--good); border-color: var(--good); }
.svc-dot.sched { border-color: var(--link); }
.svc-name { color: var(--strong); font-weight: 550; }
.svc-info { display: block; font-size: 13px; font-weight: 400; color: var(--muted); }
.exit-err { color: var(--danger); }
.svc-actions { display: flex; gap: 4px; opacity: 0; transition: opacity .15s; }
.svc:hover .svc-actions, .svc:focus-within .svc-actions, .svc-working .svc-actions { opacity: 1; }
@media (hover: none) { .svc-actions { opacity: 1; } }
.svc-btn { min-height: 26px; padding: 2px 9px; }
.svc-stop:hover { color: var(--danger); border-color: var(--danger); }
.rpt { display: flex; align-items: baseline; gap: 10px; min-height: 28px; }
.rpt button { padding: 0; border: 0; background: none; color: var(--link); cursor: pointer; }
.rpt button:hover { text-decoration: underline; }
.rpt-name { min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.rpt-age { margin-left: auto; color: var(--muted); font-size: 13px; white-space: nowrap; }
.log-line { font: 12px/1.7 var(--mono); color: var(--muted); white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.log-lvl.warn { color: var(--warning); } .log-lvl.error { color: var(--danger); }

.topic-row { display: grid; grid-template-columns: minmax(0, 1fr) auto 62px; gap: 12px; align-items: center; min-height: 30px; }
.topic-proj { display: inline-flex; align-items: center; gap: 7px; color: var(--muted); font-size: 13px; }

/* Report dialog */
.modal { width: min(920px, calc(100vw - 32px)); max-height: 86vh; padding: 0; color: var(--text); background: var(--surface); border: 1px solid var(--line); border-radius: 10px; overflow: hidden;
  transition: opacity .2s, transform .25s var(--ease), display .25s allow-discrete, overlay .25s allow-discrete; opacity: 0; transform: translateY(14px); }
.modal[open] { opacity: 1; transform: none; display: flex; flex-direction: column; }
@starting-style { .modal[open] { opacity: 0; transform: translateY(14px); } }
.modal::backdrop { background: rgb(6 11 14 / .6); }
.modal-header { display: flex; align-items: center; justify-content: space-between; padding: 12px 14px 12px 20px; border-bottom: 1px solid var(--line); }
.modal-title { font-size: 16px; font-weight: 650; color: var(--strong); }
.modal-body { padding: 18px 20px; overflow-y: auto; font: 13px/1.65 var(--mono); white-space: pre-wrap; overflow-wrap: anywhere; }
</style>
</head>
<body>

@@NAV:dashboard@@

<section class="today" id="today" aria-label="Today">
  <div class="today-head">
    <div class="today-main">
      <h1 id="day-title">Today</h1>
      <div class="today-total" id="day-total">–</div>
    </div>
    <dl class="facts" id="day-facts"></dl>
  </div>
  <div id="day-figure" hidden>
    <div class="readout"><time id="ro-time"></time><span id="ro-main"></span><span id="ro-sub"></span></div>
    <div class="day" id="day">
      <div class="strip"><div class="strip-in" id="strip"></div></div>
      <div class="hours-chart" id="hourly-chart"></div>
      <span class="ylab" style="top:calc(var(--strip) + 11px)">60 min</span><span class="ylab" style="top:calc(var(--strip) + 59px)">30</span>
      <div class="axis" id="axis" aria-hidden="true"></div>
      <div class="cursor" id="cursor"></div>
      <input type="range" id="scrub" min="0" max="1439" step="5" aria-label="Time of day">
    </div>
    <div class="legend" id="legend"></div>
  </div>
  <div id="day-empty"><div class="wt-loading"><div class="wt-spinner"></div>Loading today…</div></div>
</section>

<div class="grid">
  <section class="card">
    <h2>Right now</h2>
    <div class="live-app" id="live-app">–</div>
    <div class="live-window" id="live-window">No snapshot yet</div>
    <div class="live-media" id="live-media" hidden></div>
    <div class="idle-banner" id="idle-banner"></div>
    <div class="meters">
      <div class="meter"><span>Keys</span><div class="meter-bar"><div class="meter-fill" id="m-keys"></div></div><span class="meter-val" id="v-keys">0</span></div>
      <div class="meter"><span>Clicks</span><div class="meter-bar"><div class="meter-fill" id="m-clicks"></div></div><span class="meter-val" id="v-clicks">0</span></div>
      <div class="meter"><span>Scroll</span><div class="meter-bar"><div class="meter-fill" id="m-scroll"></div></div><span class="meter-val" id="v-scroll">0</span></div>
    </div>
    <div class="sys-row" id="sys-info"></div>
  </section>
  <section class="card"><h2>Projects</h2><div id="projects"></div></section>
  <section class="card"><h2>Apps</h2><div id="apps"></div></section>

  <section class="card"><h2>App categories</h2><div class="tree" id="app-categories"></div></section>
  <section class="card"><h2>Web categories</h2><div class="tree" id="web-categories"></div></section>
  <section class="card"><h2>Topics</h2><div id="topics"></div></section>

  <section class="card wide"><h2>Activity details</h2><div class="metrics" id="day-stats"></div></section>

  <section class="card two"><h2>Rhythm, last 14 days</h2><div id="rhythm-heatmap"></div></section>
  <section class="card">
    <h2>Services</h2><div id="services"></div>
    <h3>Latest reports</h3><div id="reports"></div>
    <h3>Collector log</h3><div id="logs"></div>
  </section>

  <section class="card wide"><h2>Recent sessions</h2><div id="sessions"></div></section>
</div>

<dialog class="modal" id="report-modal" aria-labelledby="modal-title">
  <div class="modal-header"><span class="modal-title" id="modal-title">Report</span><button class="btn" id="modal-close" type="button">Close</button></div>
  <div class="modal-body" id="modal-body"></div>
</dialog>

<script>
const REFRESH = 5000;
const { esc, morph } = WT;
const $ = id => document.getElementById(id);
const num = n => (n || 0).toLocaleString('en');
const pad = n => String(n).padStart(2, '0');
const hm = min => pad(Math.floor(min / 60)) + ':' + pad(min % 60);
let last = null;

// Open/closed state that survives refreshes and reloads.
function storedSet(key) {
  const s = new Set(JSON.parse(localStorage.getItem(key) || '[]'));
  return { has: k => s.has(k), toggle(k) { s.has(k) ? s.delete(k) : s.add(k); localStorage.setItem(key, JSON.stringify([...s])); } };
}
const openApps = storedSet('wt_expanded_cats');
const openWeb = storedSet('wt_expanded_wcats');
const openLists = storedSet('wt_expanded_lists');
const listPage = {};

function fmt(sec) {
  if (!sec || sec < 0) return '–';
  sec = Math.round(sec);
  if (sec < 60) return sec + 's';
  const h = Math.floor(sec / 3600), m = Math.floor((sec % 3600) / 60);
  return h > 0 ? h + 'h ' + pad(m) + 'm' : m + 'm';
}
function fmtUptime(sec) {
  sec = Math.floor(sec);
  const d = Math.floor(sec / 86400), h = Math.floor((sec % 86400) / 3600), m = Math.floor((sec % 3600) / 60);
  if (d) return d + 'd ' + h + 'h';
  if (h) return h + 'h ' + pad(m) + 'm';
  return m ? m + 'm' : sec + 's';
}
function fmtAge(mtime) {
  const sec = Math.floor(Date.now() / 1000 - mtime);
  if (sec < 60) return 'just now';
  if (sec < 3600) return Math.floor(sec / 60) + ' min ago';
  if (sec < 86400) return Math.floor(sec / 3600) + ' h ago';
  return Math.floor(sec / 86400) + ' d ago';
}
// Scroll distance in metres with a landmark for scale.
function scrollDist(m) {
  if (!m) return ['–', ''];
  const units = [[42195, 'marathons'], [8849, '× Mount Everest'], [3798, '× Grossglockner'], [400, 'stadium laps'],
    [137, '× St. Stephen’s Cathedral'], [105, '× soccer field'], [50, '× swimming pool'], [1.8, '× body height']];
  const val = m >= 1000 ? (m / 1000).toFixed(1) + ' km' : Math.round(m) + ' m';
  const u = units.find(u => m >= u[0]);
  if (!u) return [val, ''];
  const n = m / u[0];
  return [val, '≈ ' + (n >= 10 ? Math.round(n) : n.toFixed(1)) + ' ' + u[1]];
}

/* ---- Day figure ---- */
let dayData = null, hoverMin = null, focusProject = null;

function renderDay(d) {
  const dy = d.day;
  $('day-title').textContent = new Date(d.today + 'T00:00:00').toLocaleDateString('en-GB', { weekday: 'long', day: 'numeric', month: 'long' });
  $('day-figure').hidden = !dy;
  $('day-empty').hidden = !!dy;
  if (!dy) {
    $('day-total').textContent = '0m';
    $('day-facts').innerHTML = '';
    $('day-empty').innerHTML = '<p class="empty">No sessions today yet. They appear here once the collector has recorded a few minutes.</p>';
    return;
  }
  morph($('day-total'), fmt(dy.total_sec) + '<small>active</small>');
  const share = dy.total_sec ? Math.round((dy.focus_sec || 0) / dy.total_sec * 100) : 0;
  morph($('day-facts'), [
    ['Focus', fmt(dy.focus_sec), dy.focus_count + (dy.focus_count === 1 ? ' block, ' : ' blocks, ') + share + '% of the day'],
    ['Breaks', fmt(dy.pause_sec), 'between ' + (dy.first_start || '–') + ' and ' + (dy.last_end || '–')],
    ['App switches', (dy.switches_ph || 0) + ' / h', num(dy.switches) + ' in total'],
    ['Intensity', dy.avg_intensity != null ? dy.avg_intensity : '–', 'out of 10'],
  ].map(([l, v, s]) => '<div><dt>' + l + '</dt><dd>' + v + '<small>' + s + '</small></dd></div>').join(''));

  const color = WT.palette('day:' + d.today, (dy.projects || []).map(p => p.name));
  const segs = (d.recent_sessions || []).filter(s => /^\d\d:\d\d$/.test(s.time)).map(s => {
    const from = +s.time.slice(0, 2) * 60 + +s.time.slice(3);
    return { from, to: Math.min(1440, from + (s.dur || 0) / 60), project: s.project || 'Other', app: s.app, title: s.title };
  }).sort((a, b) => a.from - b.from);
  // Join neighbouring sessions of one project so the strip shows blocks, not slivers.
  const runs = [];
  for (const s of segs) {
    const r = runs[runs.length - 1];
    if (r && r.project === s.project && s.from - r.to < 2) r.to = Math.max(r.to, s.to);
    else runs.push({ ...s });
  }
  const group = p => color(p) === 'var(--s0)' ? 'Other' : p;
  dayData = { dy, segs, color };
  if (focusProject && focusProject !== 'Other' && !(dy.projects || []).some(p => p.name === focusProject)) setFocus(null);
  morph($('strip'), runs.map(r => '<i' + (group(r.project) === focusProject ? ' class="hit"' : '') + ' data-p="' + esc(group(r.project))
    + '" style="left:' + (r.from / 14.4).toFixed(3) + '%;width:max(1px,calc(' + ((r.to - r.from) / 14.4).toFixed(3) + '% - 1px));background:' + color(r.project) + '"></i>').join(''));
  morph($('hourly-chart'), dy.hourly.map((v, h) => '<div class="hour" style="--i:' + h + '"><i style="--v:' + Math.min(1, v / 3600).toFixed(3) + '"></i></div>').join(''));
  if (!$('axis').childElementCount) {
    let ax = '';
    for (let h = 0; h <= 24; h += 2) ax += '<b style="left:' + (h / 24 * 100).toFixed(2) + '%">' + pad(h) + ':00</b>';
    $('axis').innerHTML = ax;
  }
  // Name every coloured project; the rest shares one neutral entry.
  const named = (dy.projects || []).filter(p => color(p.name) !== 'var(--s0)');
  const rest = Math.max(0, dy.total_sec - named.reduce((sum, p) => sum + p.sec, 0));
  morph($('legend'), named.map(p => '<button type="button" data-key="' + esc(p.name) + '" data-p="' + esc(p.name) + '" aria-pressed="' + (p.name === focusProject) + '"><span class="swatch" style="background:'
    + color(p.name) + '"></span><span>' + esc(p.name) + '</span><span>' + fmt(p.sec) + '</span></button>').join('')
    + (rest >= 60 ? '<button type="button" data-key="" data-p="Other" aria-pressed="' + (focusProject === 'Other') + '"><span class="swatch"></span><span>Other</span><span>' + fmt(rest) + '</span></button>' : ''));
  readout();
}

function readout() {
  if (!dayData) return;
  const now = new Date();
  const min = hoverMin == null ? now.getHours() * 60 + now.getMinutes() : hoverMin;
  const s = dayData.segs.filter(x => x.from <= min && x.to >= min).pop();
  $('ro-time').textContent = hm(min);
  $('ro-main').textContent = s ? s.project + ', in ' + s.app : min > now.getHours() * 60 + now.getMinutes() ? 'Still to come' : 'No activity';
  const h = Math.floor(min / 60);
  const active = Math.round((dayData.dy.hourly[h] || 0) / 60) + ' min active between ' + pad(h) + ':00 and ' + pad(h + 1) + ':00';
  $('ro-sub').textContent = s && s.title && s.title !== '—' ? active + '. ' + s.title : active;
  $('cursor').style.left = (min / 14.4) + '%';
  document.querySelectorAll('.hour').forEach((el, i) => el.classList.toggle('on', i === h));
  const inp = $('scrub');
  if (document.activeElement !== inp) inp.value = min;
  inp.setAttribute('aria-valuetext', hm(min) + ', ' + $('ro-main').textContent);
}
function setFocus(p) {
  focusProject = p;
  $('today').classList.toggle('focusing', !!p);
  document.querySelectorAll('#strip i').forEach(i => i.classList.toggle('hit', i.dataset.p === p));
  document.querySelectorAll('#legend button').forEach(b => b.setAttribute('aria-pressed', b.dataset.p === p));
}
$('day').addEventListener('pointermove', e => {
  const r = $('day').getBoundingClientRect();
  hoverMin = Math.max(0, Math.min(1439, Math.floor((e.clientX - r.left) / r.width * 1440)));
  readout();
});
$('day').addEventListener('pointerleave', () => { hoverMin = null; readout(); });
$('scrub').addEventListener('input', e => { hoverMin = +e.target.value; readout(); });
$('scrub').addEventListener('blur', () => { hoverMin = null; readout(); });
$('legend').addEventListener('click', e => {
  const b = e.target.closest('button');
  if (b) setFocus(focusProject === b.dataset.p ? null : b.dataset.p);
});

/* ---- Lists ---- */
function paginated(id, items, rowFn, init) {
  const PAGE = 50, open = openLists.has(id);
  const pages = Math.ceil(items.length / PAGE);
  const p = Math.min(listPage[id] || 0, pages - 1);
  let h = (open ? items.slice(p * PAGE, (p + 1) * PAGE) : items.slice(0, init)).map(rowFn).join('');
  if (items.length > init) {
    h += '<div class="more"><button type="button" data-list="' + id + '">' + (open ? 'Show fewer' : 'Show all ' + items.length) + '</button>';
    if (open && pages > 1) for (let i = 0; i < pages; i++)
      h += '<button type="button" class="dist-page-btn' + (i === p ? ' active' : '') + '" data-list="' + id + '" data-page="' + i + '">' + (i * PAGE + 1) + '–' + Math.min((i + 1) * PAGE, items.length) + '</button>';
    h += '</div>';
  }
  return h;
}
const barRow = (name, sec, pct, max, color, tip) => '<div class="bar-row" data-tip="' + esc(name + '\n' + fmt(sec) + ', ' + pct + '% of active time' + (tip || '')) + '">'
  + '<div class="bar-name">' + (color ? '<span class="swatch" style="margin-right:8px;background:' + color + '"></span>' : '') + esc(name) + '</div>'
  + '<div class="bar-wrap"><div class="bar-fill" style="width:' + (pct / max * 100).toFixed(1) + '%' + (color ? ';background:' + color : '') + '"></div></div>'
  + '<div class="bar-time">' + fmt(sec) + '</div></div>';

// Category tree; kids(node) returns the next level or nothing.
function tree(nodes, store, kids, path, max) {
  max = max || Math.max(...nodes.map(n => n.pct), 1);
  return nodes.map(n => {
    const name = n.name || n.domain, key = path ? path + '/' + name : name;
    const sub = kids(n), has = sub && sub.length, open = has && store.has(key);
    const tag = has ? 'button' : 'div';
    return '<' + tag + (has ? ' type="button" aria-expanded="' + open + '" data-cat="' + esc(key) + '"' : '') + ' class="bar-row tree-row" data-tip="' + esc(name + '\n' + fmt(n.sec) + ', ' + n.pct + '%') + '">'
      + '<span class="bar-name"><span class="chev">' + (has ? WT.icon.chevron : '') + '</span><span>' + esc(name) + '</span></span>'
      + '<span class="bar-wrap"><span class="bar-fill" style="display:block;width:' + Math.min(100, n.pct / max * 100).toFixed(1) + '%"></span></span>'
      + '<span class="bar-time">' + fmt(n.sec) + '</span></' + tag + '>'
      + (has ? '<div class="subs' + (open ? ' open' : '') + '"><div>' + tree(sub, store, kids, key) + '</div></div>' : '');
  }).join('');
}
const none = t => '<p class="empty">' + t + '</p>';

/* ---- Activity details ---- */
function metric(label, val, sub, series, hi, f) {
  let sp = '<div></div>';
  if (series && series.some(v => v > 0)) {
    const max = Math.max(...series);
    sp = '<div class="spark">' + series.map((v, h) => '<i' + (h === hi ? ' class="hi"' : '') + ' style="--v:' + (v / max).toFixed(3) + '" data-tip="' + label + '\n' + pad(h) + ':00 to ' + pad(h + 1) + ':00, ' + (f ? f(v) : num(v)) + '"></i>').join('') + '</div>';
  }
  return '<div class="metric"><span>' + label + '</span>' + sp + '<span class="metric-val">' + val + (sub ? '<small>' + sub + '</small>' : '') + '</span></div>';
}
function renderDetails(dy) {
  const S = dy.hourly_series || {}, ph = (v, t) => [num(v) + ' / h', num(t) + ' in total'];
  const [dist, landmark] = scrollDist(dy.scroll_m);
  const peak = dy.peak_hour;
  const groups = {
    'Time': [
      ['Active', fmt(dy.total_sec), peak != null ? 'peak ' + pad(peak) + ':00 to ' + pad((peak + 1) % 24) + ':00' : '', S.active, peak, fmt],
      ['Focus', fmt(dy.focus_sec), dy.focus_count + ' blocks', S.focus],
      ['Average session', fmt(dy.avg_session_sec), '', S.avg_session, null, fmt],
      ['Longest session', fmt(dy.longest_session_sec), '', S.longest, null, fmt],
      ['Sessions', ...ph(dy.sessions_ph, dy.sessions), S.sessions],
      ['App switches', ...ph(dy.switches_ph, dy.switches), S.switches],
    ],
    'Input': [
      ['Keys', ...ph(dy.keys_ph, dy.keys), S.keys],
      ['Clicks', ...ph(dy.clicks_ph, dy.clicks), S.clicks],
      ['Scroll events', ...ph(dy.scrolls_ph, dy.scrolls), S.scrolls],
      ['Scroll distance', dist, landmark, null],
      ['Clipboard', ...ph(dy.clipboard_ph, dy.clipboard), S.clipboard],
      ['Intensity', dy.avg_intensity != null ? dy.avg_intensity : '–', 'out of 10', S.intensity],
    ],
    'Context': [
      ['Apps', dy.app_count || 0, '', S.apps],
      ['Projects', dy.project_count || 0, '', S.projects],
      ['Topics', (dy.topics || []).length, '', S.topics],
      ['Screenshots', ...ph(dy.screenshots_ph, dy.screenshots), S.screenshots],
    ],
  };
  morph($('day-stats'), Object.entries(groups).map(([g, rows]) => '<div><h3>' + g + '</h3>' + rows.map(r => metric(...r)).join('') + '</div>').join(''));
}

/* ---- Live, services, reports ---- */
function renderLive(lv) {
  $('live-app').textContent = lv.app || '–';
  $('live-window').textContent = lv.window || '–';
  $('live-window').title = lv.window || '';
  const m = lv.media;
  $('live-media').hidden = !(m && m.title);
  if (m && m.title) $('live-media').textContent = 'Playing: ' + m.title + (m.artist ? ', ' + m.artist : '') + (m.service || m.app ? ' (' + (m.service || m.app) + ')' : '');
  for (const [k, max] of [['keys', 200], ['clicks', 80], ['scroll', 200]]) {
    $('m-' + k).style.width = Math.min(lv[k + '_pm'] / max * 100, 100) + '%';
    $('v-' + k).textContent = num(lv[k + '_pm']);
  }
  const idle = Math.max(lv.idle_kb || 0, lv.idle_ms || 0);
  $('idle-banner').classList.toggle('show', idle > 60);
  $('idle-banner').textContent = 'Idle for ' + fmt(idle);
  const sys = ['Input per minute'], s = lv.system || {};
  if (s.battery_pct != null) sys.push('Battery ' + s.battery_pct + '%' + (s.battery_charging ? ', charging' : ''));
  if (s.brightness != null) sys.push('Brightness ' + Math.round(s.brightness * 100) + '%');
  if (s.active_space != null) sys.push('Space ' + s.active_space);
  if (lv.git && lv.git.repo) sys.push('Git ' + lv.git.repo + '/' + (lv.git.branch || '–'));
  morph($('sys-info'), sys.map(t => '<span>' + esc(t) + '</span>').join(''));
}

const SVC_ACTION_LABEL = { start: 'Start', stop: 'Stop', restart: 'Restart' };
function renderServices(d) {
  morph($('services'), [
    ['collector', 'Collector', 'every ' + (d.interval || 10) + ' s'],
    ['agg_daily', 'Daily report', 'daily at 22:00'],
    ['agg_weekly', 'Weekly report', 'Sundays at 22:30'],
    ['agg_monthly', 'Monthly report', '1st of the month at 00:30'],
  ].map(([key, name, sched]) => {
    const s = d.services[key];
    let dot = 'off', info = 'Not loaded', actions = ['start'];
    if (s && (s.running || (s.loaded && s.pid))) {
      dot = 'on'; actions = ['restart', 'stop'];
      info = 'Running' + (s.uptime_sec > 0 ? ' for ' + fmtUptime(s.uptime_sec) : s.pid ? ', PID ' + s.pid : '');
    } else if (s && s.loaded) {
      dot = 'sched'; actions = ['start', 'restart', 'stop'];
      info = 'Scheduled ' + sched + (s.exit ? ', <span class="exit-err">last run failed (exit ' + s.exit + ')</span>' : '');
    }
    return '<div class="svc" data-key="' + key + '"><span class="svc-dot ' + dot + '"></span><span class="svc-name">' + name + '<span class="svc-info">' + info + '</span></span><span class="svc-actions">'
      + actions.map(a => '<button type="button" class="btn svc-btn svc-' + a + '" data-key="' + key + '" data-action="' + a + '" aria-label="' + SVC_ACTION_LABEL[a] + ' ' + name + '">' + SVC_ACTION_LABEL[a] + '</button>').join('')
      + '</span></div>';
  }).join(''));
}
function renderReports(d) {
  let h = '';
  for (const type of ['daily', 'weekly', 'monthly']) {
    const g = (d.report_groups || {})[type] || {};
    for (const key of ['short', 'summary', 'raw']) {
      const f = g[key];
      if (f) h += '<div class="rpt"><button type="button" class="rpt-name" data-report="' + type + '" data-name="' + esc(f.name) + '" data-tip="Read ' + esc(f.name) + '\n' + (f.size / 1024).toFixed(1) + ' KB">' + esc(f.name)
        + '</button><button type="button" data-open="' + type + '" data-name="' + esc(f.name) + '">Open in editor</button><span class="rpt-age">' + fmtAge(f.mtime) + '</span></div>';
    }
  }
  morph($('reports'), h || none('No reports yet'));
  morph($('logs'), (d.logs || []).map(l => {
    const m = l.match(/^(\S+)\s+(\S+)\s+\[(INFO|WARN|WARNING|ERROR|ERR)\]\s*(.*)$/);
    if (!m) return '<div class="log-line" title="' + esc(l) + '">' + esc(l) + '</div>';
    const cls = m[3].startsWith('ERR') ? 'error' : m[3].startsWith('WARN') ? 'warn' : 'info';
    return '<div class="log-line" title="' + esc(l) + '">' + esc(m[2].slice(0, 8)) + ' ' + (cls === 'info' ? '' : '<span class="log-lvl ' + cls + '">' + m[3] + '</span> ') + esc(m[4]) + '</div>';
  }).join(''));
}

function renderSessions(items) {
  const max = Math.max(...items.map(s => s.dur || 0), 1);
  const color = dayData ? dayData.color : () => 'var(--s0)';
  morph($('sessions'), paginated('dash-sess', items, s => '<div class="sess-row">'
    + '<div class="sess-time">' + s.time + '</div><div class="sess-app">' + esc(s.app) + '</div>'
    + '<div class="sess-title" title="' + esc(s.title) + '">' + esc(s.title) + '</div><div class="sess-topic">' + esc(s.topic) + '</div>'
    + '<div class="sess-proj"><span class="swatch" style="margin-right:8px;background:' + color(s.project || 'Other') + '"></span>' + esc(s.project || 'Other') + '</div>'
    + '<div class="sess-dur-wrap"><div class="sess-dur">' + fmt(s.dur) + '</div><div class="sess-dur-bar"><div class="sess-dur-fill" style="width:' + Math.round((s.dur || 0) / max * 100) + '%"></div></div></div>'
    + WT.intensity(s.intensity)
    + (s.screenshots && s.screenshot_url ? '<a class="sess-scr" href="' + esc(s.screenshot_url) + '" target="_blank" aria-label="' + s.screenshots + ' screenshots">' + WT.icon.camera + s.screenshots + '</a>' : '<span class="sess-scr-empty"></span>')
    + '</div>', 12) || none('No sessions yet'));
}

function update(d) {
  last = d;
  $('clock').textContent = new Date(d.ts).toLocaleTimeString('en-GB');
  $('snap-count').textContent = num(d.snap_total);
  if (d.live) renderLive(d.live);
  renderServices(d);
  renderReports(d);
  renderDay(d);
  const dy = d.day;
  if (dy) {
    renderDetails(dy);
    morph($('app-categories'), tree(dy.app_categories || [], openApps, n => n.apps) || none('No apps yet'));
    morph($('web-categories'), tree(dy.web_categories || [], openWeb, n => n.subcategories || n.domains) || none('No browser activity yet'));
    const proj = dy.projects || [], apps = dy.apps || [], topics = dy.topics || [];
    const pMax = Math.max(...proj.map(p => p.pct), 1), aMax = Math.max(...apps.map(a => a.pct), 1);
    morph($('projects'), paginated('dash-proj', proj, p => barRow(p.name, p.sec, p.pct, pMax, dayData.color(p.name), '\nIntensity ' + p.intensity + ' of 10'), 8) || none('No projects yet'));
    morph($('apps'), paginated('dash-apps', apps, a => barRow(a.name, a.sec, a.pct, aMax), 8) || none('No apps yet'));
    morph($('topics'), paginated('dash-topics', topics, t => '<div class="topic-row" data-tip="' + esc(t.name + '\n' + (t.sessions || 1) + ' sessions' + (t.topic_long ? '\n' + t.topic_long.trim() : '')) + '"><span class="bar-name">' + esc(t.name) + '</span>'
      + '<span class="topic-proj">' + (t.project ? '<span class="swatch" style="background:' + dayData.color(t.project) + '"></span>' + esc(t.project) : '') + '</span><span class="bar-time">' + fmt(t.sec) + '</span></div>', 8)
      || none('No topics yet. The local language model adds them when reports are built.'));
  } else {
    for (const id of ['app-categories', 'web-categories', 'projects', 'apps', 'topics', 'day-stats']) morph($(id), none('Nothing recorded today'));
  }
  renderSessions(d.recent_sessions || []);
}

/* ---- Rhythm ---- */
function renderHeatmap(data) {
  const hrs = data.display_hours || Array.from({ length: 24 }, (_, i) => i);
  let h = '<div class="heat"><span></span>' + hrs.map((x, i) => '<span>' + (i % 3 ? '' : pad(x)) + '</span>').join('') + '<span></span>';
  data.days.forEach((d, i) => {
    const dt = new Date(d.date + 'T00:00:00');
    if (dt.getDay() === 1 && i) h += '<div class="gap"></div>';
    h += '<span class="' + (d.today ? 'now' : '') + '">' + dt.toLocaleDateString('en-GB', { weekday: 'short', day: 'numeric', month: 'short' }).replace(',', '') + '</span>';
    d.hours.forEach((c, j) => {
      const kind = c === 'healthy' ? 'Active, daytime' : c === 'unhealthy' ? 'Active, night' : 'Inactive';
      h += '<div class="cell ' + c + '" data-tip="' + kind + '\n' + d.date + ', ' + pad(hrs[j]) + ':00 to ' + pad((hrs[j] + 1) % 24) + ':00"></div>';
    });
    h += '<span class="tot">' + (d.active ? d.active + 'h' : '') + '</span>';
  });
  const s = data.stats, tot = (s.day_hours || 0) + (s.night_hours || 0);
  const pct = tot ? Math.round(s.day_hours / tot * 100) : 0;
  h += '</div><div class="heat-foot"><span><i class="swatch" style="background:var(--s4)"></i>Daytime, 06 to 20 <b>' + s.day_hours + 'h</b></span>'
    + '<span><i class="swatch" style="background:var(--s1)"></i>Night, 20 to 06 <b>' + s.night_hours + 'h</b></span>'
    + (tot ? '<span class="ratio" data-tip="Daytime ' + pct + '%\nNight ' + (100 - pct) + '%"><i style="flex:' + s.day_hours + ' 0 0;background:var(--s4)"></i><i style="flex:' + s.night_hours + ' 0 0;background:var(--s1)"></i></span>' : '')
    + '<span><b>' + s.avg_active + 'h</b> average per day</span><span><b>' + s.days_tracked + ' of ' + s.total_days + '</b> days tracked</span></div>';
  morph($('rhythm-heatmap'), h);
}

/* ---- Data loading and actions ---- */
function runCountdown() {
  const bar = $('rf-bar');
  bar.getAnimations().forEach(a => a.cancel());
  bar.animate([{ transform: 'scaleX(1)' }, { transform: 'scaleX(0)' }], { duration: REFRESH, fill: 'forwards' });
}
async function refresh() {
  let ok = false;
  try {
    const r = await fetch('/api/live');
    ok = r.ok;
    if (ok) update(await r.json());
  } catch (e) { ok = false; console.error('Refresh error:', e); }
  $('live-state').classList.toggle('stale', !ok);
  $('live-state').dataset.tip = ok ? 'Live\nUpdates every ' + REFRESH / 1000 + ' seconds' : 'Connection lost\nThe dashboard server does not answer. Showing the last known data.';
  runCountdown();
}
async function loadRhythm() {
  try {
    const r = await fetch('/api/rhythm/2');
    if (r.ok) renderHeatmap(await r.json());
  } catch (e) { console.error('Rhythm error:', e); }
}

let svcBusy = false;
async function svcAction(key, action, btn) {
  if (svcBusy) return;
  svcBusy = true;
  const row = btn.closest('.svc');
  row.classList.add('svc-working');
  btn.disabled = true;
  try {
    const r = await fetch('/api/service/' + key + '/' + action, { method: 'POST' });
    const j = await r.json().catch(() => ({}));
    if (!r.ok || j.ok === false) throw new Error(j.error || r.statusText);
    await new Promise(res => setTimeout(res, 700));   // launchd needs a moment
    await refresh();
  } catch (e) {
    row.querySelector('.svc-info').textContent = SVC_ACTION_LABEL[action] + ' failed: ' + e.message;
    row.classList.remove('svc-working');
    btn.disabled = false;
  } finally { svcBusy = false; }
}

async function openReport(type, name) {
  $('modal-title').textContent = name;
  $('modal-body').innerHTML = '<div class="wt-loading"><div class="wt-spinner"></div>Loading report…</div>';
  $('report-modal').showModal();
  try {
    const r = await fetch('/api/report/' + type + '/' + encodeURIComponent(name));
    $('modal-body').textContent = r.ok ? await r.text() : 'This report could not be loaded (HTTP ' + r.status + ').';
  } catch (e) { $('modal-body').textContent = 'This report could not be loaded: ' + e.message; }
}
$('modal-close').addEventListener('click', () => $('report-modal').close());
$('report-modal').addEventListener('click', e => { if (e.target === $('report-modal')) $('report-modal').close(); });

// One delegated handler: the nodes inside are patched on every refresh.
document.addEventListener('click', e => {
  const b = e.target.closest('button');
  if (!b) return;
  const D = b.dataset;
  if (D.action) svcAction(D.key, D.action, b);
  else if (D.report) openReport(D.report, D.name);
  else if (D.open) fetch('/api/open/' + D.open + '/' + encodeURIComponent(D.name)).catch(err => console.error('Open file error:', err));
  else if (D.list) {
    if (D.page != null) listPage[D.list] = +D.page; else { openLists.toggle(D.list); listPage[D.list] = 0; }
    if (last) update(last);
  } else if (D.cat != null) {
    (b.closest('#web-categories') ? openWeb : openApps).toggle(D.cat);
    if (last) update(last);
  }
});

refresh();
loadRhythm();
setInterval(refresh, REFRESH);
setInterval(loadRhythm, 60000);
</script>
</body>
</html>"""


EXPLORE_HTML = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>WorkTracker Explore</title>
<style>

/* Date Nav */
.date-nav {
  display: flex; align-items: center; gap: 12px; margin-bottom: 16px;
  flex-wrap: wrap;
}

/* Filter bar */
.filter-bar {
  display: flex; gap: 8px; margin-bottom: 10px; flex-wrap: wrap; align-items: center;
}
.filter-count { color: var(--fg3); font-size: 11px; margin-left: auto; }
/* Topics with topic_long: dotted underline hints at the tooltip */
.sess-topic.has-long { cursor: help;
  text-decoration: underline dotted var(--fg3); text-underline-offset: 3px; }
.sess-snaps { width: 30px; flex-shrink: 0; text-align: right; color: var(--fg3); font-size: 11px; }
.sess-row.expanded .sess-arrow { transform: rotate(90deg); }
.detail-grid { display: grid; grid-template-columns: 1fr 1fr; gap: 10px; }
@media (max-width: 600px) { .detail-grid { grid-template-columns: 1fr; } }
.detail-field { font-size: 12px; }
.detail-val { color: var(--fg); word-break: break-all; }

/* Snapshot panel */
.snap-panel { margin-top: 12px; }
.snap-scrubber {
  display: flex; gap: 2px; flex-wrap: wrap; margin-bottom: 10px;
  padding: 6px; background: var(--bg); border-radius: 6px;
}
.snap-dot {
  width: 8px; height: 8px; border-radius: 50%;
  background: var(--fg3); cursor: pointer; transition: all 0.15s;
}
.snap-dot:hover { background: var(--cyan); transform: scale(1.4); }
.snap-dot.active { background: var(--cyan); transform: scale(1.5); }
.snap-dot.has-input { background: var(--green); }
.snap-dot.has-input.active { background: var(--cyan); }

/* Snapshot detail */
.snap-detail-card {
  background: var(--bg); border: 1px solid var(--bg3); border-radius: 6px; padding: 14px;
}
.snap-header {
  display: flex; justify-content: space-between; align-items: center;
  margin-bottom: 10px; font-size: 12px;
}
.snap-ts { color: var(--cyan); font-weight: 600; }
.snap-app-info { color: var(--fg); }
.snap-grid { display: grid; grid-template-columns: 1fr 1fr; gap: 12px; }
@media (max-width: 700px) { .snap-grid { grid-template-columns: 1fr; } }
.snap-section { }
.snap-metric {
  display: flex; justify-content: space-between; padding: 2px 0;
  font-size: 12px; border-bottom: 1px solid var(--bg3);
}
.snap-metric:last-child { border-bottom: none; }
.snap-metric-label { color: var(--fg2); }
.snap-metric-val { color: var(--fg); font-weight: 500; }

/* Window layout */
.win-layout {
  position: relative; background: var(--bg); border: 1px solid var(--bg3);
  border-radius: 6px; height: 150px; overflow: hidden;
}
.card { margin-bottom: 16px; }
.date-nav .wide { margin-left: 4px; }

/* Overview */
.stats { display: grid; grid-template-columns: repeat(auto-fit, minmax(118px, 1fr)); gap: 16px 24px; }
.stat { display: flex; flex-direction: column-reverse; justify-content: flex-end; }
.stat-val { font-size: 24px; line-height: 1.25; font-weight: 680; color: var(--strong); letter-spacing: -.01em; }
.stat-val small { display: block; font-size: 13px; font-weight: 400; letter-spacing: 0; color: var(--muted); }
.stat-label { font-size: 13px; color: var(--muted); }
.dist-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(min(380px, 100%), 1fr)); gap: 28px 44px; margin-top: 28px; }
.dist-head { display: flex; align-items: center; justify-content: space-between; gap: 12px; margin-bottom: 8px; padding-bottom: 8px; border-bottom: 1px solid var(--line); }
.dist-head h3 { font-size: 15px; font-weight: 650; }
.dist-head h3 span { color: var(--muted); font-weight: 400; }
.dist-search { width: 150px; min-height: 28px; padding: 3px 9px; }
.app-dot { display: inline-block; width: 10px; height: 10px; border-radius: 2px; margin-right: 8px; vertical-align: baseline; flex: none; }
.sess-row .app-dot { margin-right: -4px; }
.topic-dist-proj { color: var(--muted); font-size: 13px; margin-left: 8px; }

/* Timeline */
.timeline-svg { width: 100%; height: 132px; display: block; overflow: visible; animation: wipe .8s var(--ease) both; }
@keyframes wipe { from { clip-path: inset(0 100% 0 0); } to { clip-path: inset(0 -4px); } }
.timeline-svg .sess { cursor: pointer; transition: opacity .15s; }
.timeline-svg:has(.sess:hover) .sess:not(:hover) { opacity: .4; }
.timeline-hours { position: relative; height: 20px; margin-top: 6px; font-size: 13px; color: var(--muted); font-variant-numeric: tabular-nums; }
.timeline-hours span { position: absolute; transform: translateX(-50%); }
.timeline-hours span:first-child { transform: none; } .timeline-hours span:last-child { transform: translateX(-100%); }
@media (max-width: 720px) { .timeline-hours span:not(:nth-child(3n+1)) { display: none; } }
.timeline-legend { display: flex; flex-wrap: wrap; gap: 4px 18px; margin-top: 12px; color: var(--muted); }
.timeline-legend b { font-weight: 400; color: var(--text); }

/* Sessions */
.filter-bar input { flex: 0 1 260px; }
.filter-bar select { max-width: 190px; }
.filter-count { color: var(--muted); margin-left: auto; font-variant-numeric: tabular-nums; }
.sess-row { cursor: pointer; }
.sess-row.expanded { background: var(--sunken); border-radius: 6px 6px 0 0; }
.sess-arrow { width: 12px; flex: none; display: grid; color: var(--faint); transition: transform .25s var(--ease); }
.sess-topic.has-long { text-decoration: underline dotted var(--faint); text-underline-offset: 3px; }
.sess-tool { margin-left: 6px; font-size: 12px; color: var(--muted); font-weight: 400; }
.sess-detail { display: none; margin: 0 -8px 8px; padding: 16px 20px 20px; background: var(--sunken); border-radius: 0 0 6px 6px; }
.sess-detail.show { display: block; animation: reveal .25s var(--ease); }
@keyframes reveal { from { opacity: 0; transform: translateY(-6px); } }
.detail-field { margin-bottom: 10px; }
.detail-label { font-size: 13px; color: var(--muted); }
.topic-long-val { word-break: normal; overflow-wrap: break-word; max-width: 70ch; }
.input-bars { display: flex; gap: 20px; margin: 8px 0 14px; }
.input-bar { flex: 1; }
.input-bar-label { font-size: 13px; color: var(--muted); }
.input-bar-track { height: 8px; margin: 4px 0; }
.input-bar-fill { height: 100%; min-width: 2px; border-radius: 0 4px 4px 0; background: var(--s1); }
.input-bar-val { color: var(--strong); font-variant-numeric: tabular-nums; }
.snap-section h3 { font-size: 14px; font-weight: 600; margin-bottom: 4px; }
.win-rect { position: absolute; padding: 2px 5px; font-size: 11px; color: var(--muted); background: var(--surface); border: 1px solid var(--faint); border-radius: 3px; overflow: hidden; white-space: nowrap; text-overflow: ellipsis; transition: border-color .15s; }
.win-rect.active { border: 2px solid var(--s1); color: var(--strong); }
.win-rect:hover { border-color: var(--strong); color: var(--strong); z-index: 10; }
.running-app { font-size: 13px; padding: 2px 8px; border: 1px solid var(--line); border-radius: 5px; color: var(--muted); }
.running-app.active-app { color: var(--strong); border-color: var(--muted); }
</style>
</head>
<body>

@@NAV:explore@@

<!-- Date Nav -->
<div class="date-nav">
  <button class="btn" onclick="prevDay()" id="btn-prev" aria-label="Previous day">&lsaquo;</button>
  <div class="dp" id="dp">
    <button class="dp-trigger" id="dp-trigger" type="button">
      <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" width="15" height="15">
        <rect x="3" y="4" width="18" height="18" rx="2"/><line x1="16" y1="2" x2="16" y2="6"/>
        <line x1="8" y1="2" x2="8" y2="6"/><line x1="3" y1="10" x2="21" y2="10"/></svg>
      <span id="date-label">—</span>
    </button>
    <div class="dp-pop" id="dp-pop" hidden>
      <div class="dp-head">
        <button class="dp-nav" id="dp-prev" type="button">&lsaquo;</button>
        <span class="dp-title" id="dp-title"></span>
        <button class="dp-nav" id="dp-next" type="button">&rsaquo;</button>
      </div>
      <div class="dp-weekdays"><span>Mon</span><span>Tue</span><span>Wed</span>
      <span>Thu</span><span>Fri</span><span>Sat</span><span>Sun</span></div>
      <div class="dp-grid" id="dp-grid"></div>
    </div>
  </div>
  <button class="btn" onclick="nextDay()" id="btn-next" aria-label="Next day">&rsaquo;</button>
  <button class="btn wide" onclick="goToday()">Today</button>
</div>

<!-- Day Overview -->
<div class="card" id="overview-card">
  <h2>Day overview</h2>
  <div class="stats" id="day-stats"></div>
  <div class="dist-grid" id="distributions"></div>
</div>

<!-- Timeline -->
<div class="card" id="timeline-card">
  <h2>Activity timeline</h2>
  <div class="timeline-wrap" id="timeline-wrap">
    <svg class="timeline-svg" id="timeline-svg" role="img" aria-label="Sessions and input over the day"></svg>
    <div class="timeline-hours" id="timeline-hours"></div>
    <div class="timeline-legend" id="timeline-legend"></div>
  </div>
</div>

<!-- Sessions -->
<div class="card" id="sessions-card">
  <h2>Sessions</h2>
  <div class="filter-bar" id="filter-bar">
    <input type="search" class="field" id="f-text" placeholder="Search title, topic or app" aria-label="Search sessions" oninput="applyFilters()">
    <select class="field" aria-label="Filter by app" id="f-app" onchange="applyFilters()"><option value="">All Apps</option></select>
    <select class="field" aria-label="Filter by project" id="f-proj" onchange="applyFilters()"><option value="">All Projects</option></select>
    <select class="field" aria-label="Filter by topic" id="f-topic" onchange="applyFilters()"><option value="">All Topics</option></select>
    <button class="btn active" id="sort-time" onclick="sortBy('time')">By time</button>
    <button class="btn" id="sort-dur" onclick="sortBy('duration')">By duration</button>
    <span class="filter-count" id="filter-count"></span>
  </div>
  <div id="sessions-list"></div>
</div>

<script>
let appColor = () => 'var(--s0)';   // set per day in loadDate()

// State
let currentDate = '';
let availableDates = [];
let sessions = [];
let timelineData = [];
let filteredSessions = [];
let expandedIdx = null;
let loadedSnapshots = {};
let sortMode = 'time';

function fmt(sec) {
  if (!sec || sec < 0) return '\u2014';
  sec = Math.round(sec);
  if (sec < 60) return sec + 's';
  const h = Math.floor(sec / 3600), m = Math.floor((sec % 3600) / 60);
  return h > 0 ? h + 'h ' + String(m).padStart(2, '0') + 'm' : m + 'm';
}
const esc = WT.esc;
function pad(n) { return String(n).padStart(2, '0'); }

// --- Init ---
async function init() {
  const r = await fetch('/api/dates');
  availableDates = await r.json();

  // Determine date from URL or use today/latest
  const path = location.pathname;
  const m = path.match(/\/explore\/(\d{4}-\d{2}-\d{2})/);
  if (m && availableDates.includes(m[1])) {
    currentDate = m[1];
  } else if (availableDates.length) {
    const today = new Date().toISOString().slice(0, 10);
    currentDate = availableDates.includes(today) ? today : availableDates[availableDates.length - 1];
  }
  if (currentDate) {
    loadDate(currentDate);
  } else {
    document.getElementById('sessions-list').innerHTML = '<div class="empty">No data available</div>';
  }
}

function updateDateUI() {
  const d = new Date(currentDate + 'T00:00:00');
  const days = ['Sun','Mon','Tue','Wed','Thu','Fri','Sat'];
  const months = ['Jan','Feb','Mar','Apr','May','Jun','Jul','Aug','Sep','Oct','Nov','Dec'];
  document.getElementById('date-label').textContent =
    days[d.getDay()] + ', ' + d.getDate() + '. ' + months[d.getMonth()] + ' ' + d.getFullYear();
  const idx = availableDates.indexOf(currentDate);
  document.getElementById('btn-prev').disabled = idx <= 0;
  document.getElementById('btn-next').disabled = idx >= availableDates.length - 1;
  history.replaceState(null, '', '/explore/' + currentDate);
}

function prevDay() {
  const idx = availableDates.indexOf(currentDate);
  if (idx > 0) loadDate(availableDates[idx - 1]);
}
function nextDay() {
  const idx = availableDates.indexOf(currentDate);
  if (idx < availableDates.length - 1) loadDate(availableDates[idx + 1]);
}
function goToday() {
  const today = new Date().toISOString().slice(0, 10);
  if (availableDates.includes(today)) loadDate(today);
  else if (availableDates.length) loadDate(availableDates[availableDates.length - 1]);
}
// ── Date picker (as on Screenshots; only days with data are clickable) ──
const DP_MONTHS = ['January','February','March','April','May','June','July',
                   'August','September','October','November','December'];
let dpY, dpM;   // Month currently shown in the popover.

function dpRender() {
  const avail = new Set(availableDates);
  document.getElementById('dp-title').textContent = DP_MONTHS[dpM] + ' ' + dpY;
  const first = new Date(dpY, dpM, 1);
  const offset = (first.getDay() + 6) % 7;      // Monday first.
  const daysInMonth = new Date(dpY, dpM + 1, 0).getDate();
  let cells = '';
  for (let i = 0; i < offset; i++) cells += '<div class="dp-day dp-empty"></div>';
  const tn = new Date();
  const todayIso = tn.getFullYear() + '-' + pad(tn.getMonth() + 1) + '-' + pad(tn.getDate());
  for (let day = 1; day <= daysInMonth; day++) {
    const iso = dpY + '-' + pad(dpM + 1) + '-' + pad(day);
    const has = avail.has(iso);
    const sel = iso === currentDate;
    const cls = 'dp-day' + (has ? ' has' : ' muted') + (sel ? ' sel' : '')
      + (iso === todayIso ? ' today' : '');
    cells += '<div class="' + cls + '"' + (has ? ' data-d="' + iso + '"' : '') + '>' + day + '</div>';
  }
  const gridEl = document.getElementById('dp-grid');
  gridEl.innerHTML = cells;
  gridEl.querySelectorAll('.dp-day.has').forEach(el =>
    el.addEventListener('click', () => {
      document.getElementById('dp-pop').hidden = true;
      loadDate(el.dataset.d);
    })
  );
  // Disable navigation outside the available range.
  const minIso = availableDates.length ? availableDates[0] : null;
  const maxIso = availableDates.length ? availableDates[availableDates.length - 1] : null;
  document.getElementById('dp-prev').disabled = minIso ? (dpY*12+dpM) <= (+minIso.slice(0,4)*12 + (+minIso.slice(5,7)-1)) : true;
  document.getElementById('dp-next').disabled = maxIso ? (dpY*12+dpM) >= (+maxIso.slice(0,4)*12 + (+maxIso.slice(5,7)-1)) : true;
}

function dpShiftMonth(delta) {
  dpM += delta;
  if (dpM < 0) { dpM = 11; dpY--; }
  else if (dpM > 11) { dpM = 0; dpY++; }
  dpRender();
}

document.getElementById('dp-trigger').addEventListener('click', (e) => {
  e.stopPropagation();
  const pop = document.getElementById('dp-pop');
  if (pop.hidden && currentDate) {
    dpY = +currentDate.slice(0,4); dpM = +currentDate.slice(5,7) - 1;
    dpRender();
  }
  pop.hidden = !pop.hidden;
});
document.getElementById('dp-prev').addEventListener('click', (e) => { e.stopPropagation(); dpShiftMonth(-1); });
document.getElementById('dp-next').addEventListener('click', (e) => { e.stopPropagation(); dpShiftMonth(1); });
document.getElementById('dp-pop').addEventListener('click', (e) => e.stopPropagation());
document.addEventListener('click', () => { document.getElementById('dp-pop').hidden = true; });

async function loadDate(date) {
  currentDate = date;
  expandedIdx = null;
  loadedSnapshots = {};

  updateDateUI();
  document.getElementById('sessions-list').innerHTML =
    '<div class="wt-loading"><div class="wt-spinner"></div><span class="wt-load-label">Loading sessions…</span></div>';
  document.getElementById('day-stats').innerHTML =
    '<div class="wt-loading inline"><div class="wt-spinner sm"></div><span class="wt-load-label">Loading…</span></div>';
  document.getElementById('distributions').innerHTML = '';

  const [sessR, tlR] = await Promise.all([
    fetch('/api/sessions/' + date),
    fetch('/api/snapshots/' + date + '/timeline')
  ]);
  sessions = await sessR.json();
  timelineData = await tlR.json();

  // Assign colors deterministically by total time
  const appTimes = {};
  sessions.forEach(s => {
    appTimes[s.app_name] = (appTimes[s.app_name] || 0) + (s.duration_seconds || 0);
  });
  appColor = WT.palette('explore:' + date, Object.keys(appTimes).sort((a, b) => appTimes[b] - appTimes[a]));

  renderOverview();
  renderTimeline();
  populateFilters();
  applyFilters();

  document.getElementById('status-text').textContent =
    sessions.length + ' sessions, ' + timelineData.length.toLocaleString('en') + ' snapshots';
}

// --- Overview ---
function renderOverview() {
  if (!sessions.length) {
    document.getElementById('day-stats').innerHTML = '<div class="empty">No sessions</div>';
    document.getElementById('distributions').innerHTML = '';
    return;
  }
  const totalSec = sessions.reduce((s, x) => s + (x.duration_seconds || 0), 0);
  const focus = sessions.filter(s => (s.duration_seconds || 0) >= 1500);
  const focusSec = focus.reduce((s, x) => s + (x.duration_seconds || 0), 0);
  const apps = sessions.map(s => s.app_name);
  const switches = apps.reduce((c, a, i) => i > 0 && a !== apps[i-1] ? c+1 : c, 0);
  const keys = sessions.reduce((s, x) => s + (x.keystrokes_total || 0), 0);
  const clicks = sessions.reduce((s, x) => s + (x.mouse_clicks_total || 0), 0);
  const scrolls = sessions.reduce((s, x) => s + (x.scroll_events_total || 0), 0);
  const clip = sessions.reduce((s, x) => s + (x.clipboard_events || []).length, 0);

  // Topic stats
  const topicSecs = {};
  const topicCount = {};
  const topicProject = {};
  let sessionsWithTopic = 0;
  sessions.forEach(s => {
    const t = (s.topic || '').trim();
    if (!t) return;
    sessionsWithTopic++;
    topicSecs[t] = (topicSecs[t] || 0) + (s.duration_seconds || 0);
    topicCount[t] = (topicCount[t] || 0) + 1;
    if (!topicProject[t]) topicProject[t] = s.project || '';
  });
  const distinctTopics = Object.keys(topicSecs).length;

  document.getElementById('day-stats').innerHTML = [
    ['Active', fmt(totalSec)],
    ['Sessions', sessions.length],
    ['Focus', fmt(focusSec) + '<small>' + focus.length + ' blocks</small>'],
    ['Switches', switches],
    ['Keys', keys.toLocaleString('en')],
    ['Clicks', clicks.toLocaleString('en')],
    ['Scroll', scrolls.toLocaleString('en')],
    ['Clipboard', clip],
    ['Topics', distinctTopics + '<small>in ' + sessionsWithTopic + ' sessions</small>'],
  ].map(([l,v]) => '<div class="stat"><div class="stat-val">'+v+'</div><div class="stat-label">'+l+'</div></div>').join('');

  // Distributions
  const appDist = {};
  const projDist = {};
  sessions.forEach(s => {
    const a = s.app_name || 'Unknown';
    const p = s.project || 'Other';
    appDist[a] = (appDist[a] || 0) + (s.duration_seconds || 0);
    projDist[p] = (projDist[p] || 0) + (s.duration_seconds || 0);
  });

  // Store dist data globally for search (Topics reuses the proj-coloured dot)
  window._distData = { Apps: appDist, Projects: projDist, Topics: topicSecs };
  window._topicProject = topicProject;
  window._topicCount = topicCount;

  function distRowHtml(title, name, sec, max) {
    const pct = Math.round(sec / totalSec * 100);
    const c = title === 'Apps' ? appColor(name) : 'var(--s1)';
    const proj = title === 'Topics' ? window._topicProject[name] : '';
    const cnt = title === 'Topics' ? window._topicCount[name] : 0;
    return '<div class="bar-row" data-tip="' + esc(name + '\n' + fmt(sec) + ', ' + pct + '% of active time' + (cnt ? '\n' + cnt + ' sessions' : '')) + '">'
      + '<div class="bar-name">' + (title === 'Apps' ? '<span class="app-dot" style="background:' + c + '"></span>' : '') + esc(name)
      + (proj ? '<span class="topic-dist-proj">' + esc(proj) + '</span>' : '') + '</div>'
      + '<div class="bar-wrap"><div class="bar-fill" style="width:' + (sec / max * 100).toFixed(1) + '%;background:' + c + '"></div></div>'
      + '<div class="bar-time">' + fmt(sec) + '</div></div>';
  }

  function renderDist(title, dist, query) {
    let sorted = Object.entries(dist).sort((a,b) => b[1]-a[1]);
    const id = 'dist-' + title.replace(/[^a-zA-Z]/g, '');
    const INIT = 15, PAGE = 50;

    // search filter
    if (query) {
      const q = query.toLowerCase();
      sorted = sorted.filter(([n]) => n.toLowerCase().includes(q));
    }

    const max = sorted[0] ? sorted[0][1] : 1;
    let h = '<div class="dist-head"><h3>' + title + ' <span>' + sorted.length + '</span></h3>'
      + '<input type="search" class="field dist-search" id="' + id + '-search" placeholder="Search" aria-label="Search ' + title.toLowerCase() + '" oninput="filterDist(\'' + title + '\')" value="' + esc(query || '') + '"></div>';
    h += '<div id="'+id+'-rows">';

    // first 15
    sorted.slice(0, INIT).forEach(([n, s]) => { h += distRowHtml(title, n, s, max); });

    if (sorted.length > INIT) {
      const distOpen = JSON.parse(localStorage.getItem('wt_expanded_lists') || '[]').includes(id);
      h += '<div id="'+id+'-more" style="display:'+(distOpen?'block':'none')+'">';
      sorted.slice(INIT, PAGE).forEach(([n, s]) => { h += distRowHtml(title, n, s, max); });
      h += '</div>';
      const showN = Math.min(sorted.length, PAGE);
      h += '<a href="#" class="dist-toggle" id="'+id+'-btn" onclick="'
        + 'event.preventDefault();'
        + 'var m=document.getElementById(\''+id+'-more\');'
        + 'var pg=document.getElementById(\''+id+'-pages\');'
        + 'var show=m.style.display===\'none\';'
        + 'm.style.display=show?\'block\':\'none\';'
        + 'if(pg)pg.style.display=show?\'block\':\'none\';'
        + 'var ls=JSON.parse(localStorage.getItem(\'wt_expanded_lists\')||\'[]\');'
        + 'if(show){if(!ls.includes(\''+id+'\'))ls.push(\''+id+'\')}else{ls=ls.filter(function(x){return x!==\''+id+'\'})};'
        + 'localStorage.setItem(\'wt_expanded_lists\',JSON.stringify(ls));'
        + 'this.textContent=show?\'Show less\':\'Show all '+showN+'\';'
        + '">'+(distOpen?'Show less':'Show all '+showN)+'</a>';
    }

    if (sorted.length > PAGE) {
      const distOpen = JSON.parse(localStorage.getItem('wt_expanded_lists') || '[]').includes(id);
      h += '<div id="'+id+'-pages" style="display:'+(distOpen?'block':'none')+'">';
      const pages = Math.ceil((sorted.length - PAGE) / PAGE);
      for (let p = 0; p < pages; p++) {
        const start = PAGE + p * PAGE;
        const end = Math.min(start + PAGE, sorted.length);
        h += '<div id="'+id+'-page-'+p+'" style="display:'+(p===0?'block':'none')+'">';
        sorted.slice(start, end).forEach(([n, s]) => { h += distRowHtml(title, n, s, max); });
        h += '</div>';
      }
      h += '<div class="dist-pagination">';
      for (let p = 0; p < pages; p++) {
        const start = PAGE + p * PAGE;
        if (start >= sorted.length) break;
        const end = Math.min(start + PAGE, sorted.length);
        h += '<a href="#" class="dist-page-btn'+(p===0?' active':'')+'" onclick="'
          + 'event.preventDefault();'
          + 'document.querySelectorAll(\'#'+id+'-pages>div[id]\').forEach(function(el){el.style.display=\'none\'});'
          + 'document.getElementById(\''+id+'-page-'+p+'\').style.display=\'block\';'
          + 'this.parentNode.querySelectorAll(\'.dist-page-btn\').forEach(function(b){b.classList.remove(\'active\')});'
          + 'this.classList.add(\'active\');'
          + '">'+(start+1)+'–'+end+'</a>';
      }
      h += '</div></div>';
    }

    h += '</div>';
    return h;
  }

  window.filterDist = function(title) {
    const id = 'dist-' + title.replace(/[^a-zA-Z]/g, '');
    const q = document.getElementById(id+'-search').value;
    const card = document.getElementById(id+'-search').closest('.dist-card');
    card.innerHTML = renderDist(title, window._distData[title], q);
    // restore focus to search input
    const inp = document.getElementById(id+'-search');
    if (inp) { inp.focus(); inp.selectionStart = inp.selectionEnd = inp.value.length; }
  };

  let distHtml =
    '<div class="dist-card">' + renderDist('Apps', appDist, '') + '</div>'
    + '<div class="dist-card">' + renderDist('Projects', projDist, '') + '</div>';
  if (distinctTopics > 0) {
    distHtml += '<div class="dist-card">' + renderDist('Topics', topicSecs, '') + '</div>';
  }
  document.getElementById('distributions').innerHTML = distHtml;
}

// --- Timeline ---
function renderTimeline() {
  let hh = '';
  for (let h = 0; h <= 24; h += 2) hh += '<span style="left:' + (h / 24 * 100).toFixed(2) + '%">' + pad(h) + ':00</span>';
  document.getElementById('timeline-hours').innerHTML = hh;

  const svg = document.getElementById('timeline-svg');
  const w = svg.getBoundingClientRect().width || 1200;
  const H = 132, LANE = 64, BASE = 131, INPUT = 50;
  svg.setAttribute('viewBox', '0 0 ' + w + ' ' + H);
  const dayStart = new Date(currentDate + 'T00:00:00').getTime();
  const scale = w / 86400000;
  let out = '<rect x="0" y="0" width="' + w + '" height="' + LANE + '" rx="4" fill="var(--sunken)"/>';
  for (let h = 2; h < 24; h += 2) {
    const x = (h * 3600000 * scale).toFixed(1);
    out += '<line x1="' + x + '" x2="' + x + '" y1="0" y2="' + H + '" stroke="var(--line)"/>';
  }
  sessions.forEach((s, i) => {
    const start = new Date(s.start), end = new Date(s.end);
    const x = Math.max(0, (start - dayStart) * scale);
    const rw = Math.max(1, Math.min(w - x, (end - start) * scale - 1));
    const tip = s.app_name + '\n' + (s.window_title || '') + '\n' + pad(start.getHours()) + ':' + pad(start.getMinutes()) + ' to '
      + pad(end.getHours()) + ':' + pad(end.getMinutes()) + ', ' + fmt(s.duration_seconds) + '\n' + (s.project || 'Other');
    out += '<rect class="sess" x="' + x.toFixed(1) + '" y="0" width="' + rw.toFixed(1) + '" height="' + LANE + '" fill="' + appColor(s.app_name) + '" data-idx="' + i + '" data-tip="' + esc(tip) + '"/>';
  });

  // Keys and clicks in ten-minute columns below the sessions.
  const bins = new Array(144).fill(0);
  timelineData.forEach(s => {
    const b = Math.floor((new Date(s.ts).getTime() - dayStart) / 600000);
    if (b >= 0 && b < 144) bins[b] += (s.keys || 0) + (s.clicks || 0);
  });
  const maxInput = Math.max(...bins, 1), bw = w / 144;
  bins.forEach((v, b) => {
    if (!v) return;
    const bh = Math.max(1, v / maxInput * INPUT);
    const from = pad(Math.floor(b / 6)) + ':' + (b % 6) + '0';
    out += '<rect x="' + (b * bw).toFixed(1) + '" y="' + (BASE - bh).toFixed(1) + '" width="' + Math.max(1, bw - 2).toFixed(1) + '" height="' + bh.toFixed(1)
      + '" rx="1.5" fill="var(--s0)" data-tip="' + v.toLocaleString('en') + ' keys and clicks\nTen minutes from ' + from + '"/>';
  });
  out += '<line x1="0" x2="' + w + '" y1="' + BASE + '" y2="' + BASE + '" stroke="var(--line)"/>';
  svg.innerHTML = out;

  const times = {};
  let rest = false;
  sessions.forEach(s => { if (appColor(s.app_name) === 'var(--s0)') rest = true; else times[s.app_name] = (times[s.app_name] || 0) + (s.duration_seconds || 0); });
  document.getElementById('timeline-legend').innerHTML = Object.keys(times).sort((a, b) => times[b] - times[a])
    .map(n => '<span><span class="app-dot" style="background:' + appColor(n) + '"></span><b>' + esc(n) + '</b></span>').join('')
    + (rest ? '<span><span class="app-dot" style="background:var(--s0)"></span><b>Other apps</b></span>' : '')
    + '<span>Columns below: keys and clicks</span>';
}
document.getElementById('timeline-svg').addEventListener('click', e => {
  if (e.target.dataset.idx) scrollToSession(+e.target.dataset.idx);
});

function scrollToSession(idx) {
  const el = document.getElementById('sess-' + idx);
  if (el) {
    el.scrollIntoView({ behavior: 'smooth', block: 'center' });
    toggleSession(idx);
  }
}

// --- Filters ---
function populateFilters() {
  const apps = [...new Set(sessions.map(s => s.app_name))].sort();
  const projs = [...new Set(sessions.map(s => s.project || 'Other'))].sort();
  const topics = [...new Set(sessions.map(s => (s.topic || '').trim()).filter(Boolean))].sort();
  let ao = '<option value="">All Apps</option>';
  apps.forEach(a => ao += '<option>' + esc(a) + '</option>');
  document.getElementById('f-app').innerHTML = ao;
  let po = '<option value="">All Projects</option>';
  projs.forEach(p => po += '<option>' + esc(p) + '</option>');
  document.getElementById('f-proj').innerHTML = po;
  let to = '<option value="">All Topics (' + topics.length + ')</option>';
  topics.forEach(t => to += '<option>' + esc(t) + '</option>');
  document.getElementById('f-topic').innerHTML = to;
}

function applyFilters() {
  sessActivePage = 0;
  const text = document.getElementById('f-text').value.toLowerCase();
  const app = document.getElementById('f-app').value;
  const proj = document.getElementById('f-proj').value;
  const topic = document.getElementById('f-topic').value;

  filteredSessions = sessions.filter((s, i) => {
    s._origIdx = i;
    if (app && s.app_name !== app) return false;
    if (proj && (s.project || 'Other') !== proj) return false;
    if (topic && (s.topic || '') !== topic) return false;
    if (text) {
      const hay = ((s.app_name || '') + ' ' + (s.window_title || '') + ' ' + (s.project || '') + ' ' + (s.topic || '')).toLowerCase();
      if (!hay.includes(text)) return false;
    }
    return true;
  });

  if (sortMode === 'duration') {
    filteredSessions.sort((a, b) => (b.duration_seconds || 0) - (a.duration_seconds || 0));
  }

  document.getElementById('filter-count').textContent =
    filteredSessions.length + ' / ' + sessions.length;

  renderSessions();
}

function sortBy(mode) {
  sortMode = mode;
  document.getElementById('sort-time').classList.toggle('active', mode === 'time');
  document.getElementById('sort-dur').classList.toggle('active', mode === 'duration');
  applyFilters();
}

// --- Sessions List ---
let sessShowAll = localStorage.getItem('wt_sess_expanded') === 'true';
let sessActivePage = 0;
const SESS_INIT = 15, SESS_PAGE = 50;

let _sessMaxDur = 1;

function scrUrlFromPath(p) {
  if (!p) return '';
  const parts = String(p).split('/');
  if (parts.length < 2) return '';
  return '/screenshots/file/' + parts[parts.length - 2] + '/' + parts[parts.length - 1];
}

function sessRowHtml(s) {
  const i = s._origIdx;
  const start = new Date(s.start);
  const t = pad(start.getHours()) + ':' + pad(start.getMinutes());
  const c = appColor(s.app_name);
  const expanded = expandedIdx === i;
  const durPct = Math.round((s.duration_seconds || 0) / _sessMaxDur * 100);
  const topicHtml = s.topic ? esc(s.topic) : '';
  const toolBadge = s.is_tool_app ? '<span class="sess-tool">tool</span>' : '';
  const scrPaths = s.screenshot_paths || [];
  const scrN = scrPaths.length;
  const scrUrl = scrN ? scrUrlFromPath(scrPaths[0]) : '';
  const scrHtml = scrN && scrUrl
    ? '<a class="sess-scr" href="'+esc(scrUrl)+'" target="_blank" onclick="event.stopPropagation()" title="'+scrN+' Screenshot'+(scrN>1?'s':'')+'">'+WT.icon.camera+scrN+'</a>'
    : '<span class="sess-scr-empty"></span>';
  let h = '<div class="sess-row' + (expanded ? ' expanded' : '') + '" id="sess-' + i + '" onclick="toggleSession(' + i + ')">'
    + '<span class="sess-arrow">' + WT.icon.chevron + '</span>'
    + '<div class="sess-time">' + t + '</div>'
    + '<span class="app-dot" style="background:'+c+'"></span>'
    + '<div class="sess-app">' + esc(s.app_name) + toolBadge + '</div>'
    + '<div class="sess-title">' + esc(s.window_title || '\u2014') + '</div>'
    + '<div class="sess-topic' + (s.topic_long ? ' has-long' : '') + '"'
    + (s.topic_long ? ' data-tip="' + esc(s.topic + '\n' + s.topic_long) + '"' : '') + '>' + topicHtml + '</div>'
    + '<div class="sess-proj">' + esc(s.project || '') + '</div>'
    + '<div class="sess-dur-wrap"><div class="sess-dur">' + fmt(s.duration_seconds) + '</div>'
    + '<div class="sess-dur-bar"><div class="sess-dur-fill" style="width:'+durPct+'%"></div></div></div>'
    + WT.intensity(s.intensity_score)
    + scrHtml
    + '<div class="sess-snaps">' + (s.snapshot_count || 0) + '</div>'
    + '</div>';
  h += '<div class="sess-detail' + (expanded ? ' show' : '') + '" id="detail-' + i + '">'
    + renderDetail(s, i) + '</div>';
  return h;
}

function renderSessions() {
  if (!filteredSessions.length) {
    document.getElementById('sessions-list').innerHTML = '<div class="empty">No sessions found</div>';
    return;
  }

  _sessMaxDur = Math.max(...filteredSessions.map(s => s.duration_seconds || 0), 1);
  const total = filteredSessions.length;
  let h = '';

  // first 15
  filteredSessions.slice(0, SESS_INIT).forEach(s => { h += sessRowHtml(s); });

  if (total > SESS_INIT) {
    h += '<div id="sess-more" style="display:' + (sessShowAll ? 'block' : 'none') + '">';
    filteredSessions.slice(SESS_INIT, SESS_PAGE).forEach(s => { h += sessRowHtml(s); });
    h += '</div>';

    if (total > SESS_PAGE) {
      h += '<div id="sess-pages" style="display:' + (sessShowAll ? 'block' : 'none') + '">';
      const pages = Math.ceil((total - SESS_PAGE) / SESS_PAGE);
      for (let p = 0; p < pages; p++) {
        const start = SESS_PAGE + p * SESS_PAGE;
        const end = Math.min(start + SESS_PAGE, total);
        h += '<div id="sess-page-' + p + '" style="display:' + (p === sessActivePage ? 'block' : 'none') + '">';
        filteredSessions.slice(start, end).forEach(s => { h += sessRowHtml(s); });
        h += '</div>';
      }
      h += '<div class="dist-pagination">';
      for (let p = 0; p < pages; p++) {
        const start = SESS_PAGE + p * SESS_PAGE;
        if (start >= total) break;
        const end = Math.min(start + SESS_PAGE, total);
        h += '<a href="#" class="dist-page-btn' + (p === sessActivePage ? ' active' : '') + '" onclick="'
          + 'event.preventDefault();event.stopPropagation();'
          + 'sessActivePage='+p+';'
          + 'document.querySelectorAll(\'#sess-pages>div[id]\').forEach(function(el){el.style.display=\'none\'});'
          + 'document.getElementById(\'sess-page-'+p+'\').style.display=\'block\';'
          + 'this.parentNode.querySelectorAll(\'.dist-page-btn\').forEach(function(b){b.classList.remove(\'active\')});'
          + 'this.classList.add(\'active\');'
          + '">' + (start + 1) + '\u2013' + end + '</a>';
      }
      h += '</div></div>';
    }

    const showN = Math.min(total, SESS_PAGE);
    h += '<a href="#" class="dist-toggle" id="sess-toggle" onclick="'
      + 'event.preventDefault();'
      + 'sessShowAll=!sessShowAll;localStorage.setItem(\'wt_sess_expanded\',sessShowAll);'
      + 'var m=document.getElementById(\'sess-more\');'
      + 'var pg=document.getElementById(\'sess-pages\');'
      + 'if(m)m.style.display=sessShowAll?\'block\':\'none\';'
      + 'if(pg)pg.style.display=sessShowAll?\'block\':\'none\';'
      + 'this.textContent=sessShowAll?\'Show less\':\'Show all '+showN+'\';'
      + '">' + (sessShowAll ? 'Show less' : 'Show all ' + showN) + '</a>';
  }

  document.getElementById('sessions-list').innerHTML = h;
}

function renderDetail(s, idx) {
  let h = '<div class="detail-grid">';

  // Left column
  h += '<div>';
  if (s.window_title) h += '<div class="detail-field"><div class="detail-label">Window Title</div><div class="detail-val">' + esc(s.window_title) + '</div></div>';
  if (s.topic) h += '<div class="detail-field"><div class="detail-label">Topic</div><div class="detail-val">' + esc(s.topic) + '</div></div>';
  if (s.topic_long) h += '<div class="detail-field"><div class="detail-label">Description</div><div class="detail-val topic-long-val">' + esc(s.topic_long) + '</div></div>';
  if (s.project) h += '<div class="detail-field"><div class="detail-label">Project</div><div class="detail-val">' + esc(s.project) + (s.category ? ' <span style="color:var(--fg3);font-size:11px">· ' + esc(s.category) + '</span>' : '') + '</div></div>';
  if (s.match_reason) h += '<div class="detail-field"><div class="detail-label">Match Reason</div><div class="detail-val" style="font-family:monospace;font-size:11px;color:var(--fg2)">' + esc(s.match_reason) + '</div></div>';
  if (s.url) h += '<div class="detail-field"><div class="detail-label">URL</div><div class="detail-val">' + esc(s.url) + '</div></div>';
  if (s.git_repo) h += '<div class="detail-field"><div class="detail-label">Git</div><div class="detail-val">' + esc(s.git_repo) + ' / ' + esc(s.git_branch || '\u2014') + '</div></div>';
  if (s.calendar_event) h += '<div class="detail-field"><div class="detail-label">Calendar</div><div class="detail-val">' + esc(s.calendar_event) + '</div></div>';
  if (s.app_category) h += '<div class="detail-field"><div class="detail-label">Category</div><div class="detail-val">' + esc(s.app_category) + '</div></div>';
  if (s.parallel_media) h += '<div class="detail-field"><div class="detail-label">Media</div><div class="detail-val">\u266B ' + esc(typeof s.parallel_media === 'string' ? s.parallel_media : JSON.stringify(s.parallel_media)) + '</div></div>';

  // Clipboard
  const clips = s.clipboard_events || [];
  if (clips.length) {
    h += '<div class="detail-field"><div class="detail-label">Clipboard (' + clips.length + ')</div><div class="detail-val">';
    clips.forEach(c => {
      h += '<span style="color:var(--fg2);font-size:11px">' + esc(c.source_app || '') + ' \u2014 ' + esc(c.type || '') + ' (' + (c.length || 0) + ' chars)</span><br>';
    });
    h += '</div></div>';
  }
  h += '</div>';

  // Right column — input bars
  h += '<div>';
  const maxInput = Math.max(s.keystrokes_total || 0, s.mouse_clicks_total || 0, s.scroll_events_total || 0, 1);
  h += '<div class="detail-field"><div class="detail-label">Duration</div><div class="detail-val">' + fmt(s.duration_seconds)
    + ' (' + (s.snapshot_count || 0) + ' Snapshots)</div></div>';
  h += '<div class="input-bars">';
  h += inputBar('Keys', s.keystrokes_total || 0, maxInput);
  h += inputBar('Clicks', s.mouse_clicks_total || 0, maxInput);
  h += inputBar('Scroll', s.scroll_events_total || 0, maxInput);
  h += '</div>';
  h += '<div class="detail-field" style="margin-top:8px"><div class="detail-label">Intensity</div><div class="detail-val">' + (s.intensity_score || 0) + ' / 10</div></div>';
  h += '</div>';

  h += '</div>'; // detail-grid

  // Snapshot button
  h += '<button class="btn" onclick="event.stopPropagation(); loadSnapshots(' + idx + ')" id="snap-btn-' + idx + '">'
    + 'Show snapshots (' + (s.snapshot_count || 0) + ')</button>';
  h += '<div class="snap-panel" id="snap-panel-' + idx + '"></div>';

  return h;
}

function inputBar(label, val, max) {
  const pct = Math.round(val / max * 100);
  return '<div class="input-bar">'
    + '<div class="input-bar-label">' + label + '</div>'
    + '<div class="input-bar-track"><div class="input-bar-fill" style="width:'+pct+'%"></div></div>'
    + '<div class="input-bar-val">' + val.toLocaleString('en') + '</div></div>';
}

function toggleSession(idx) {
  const prevIdx = expandedIdx;
  if (expandedIdx === idx) {
    expandedIdx = null;
  } else {
    expandedIdx = idx;
  }

  // Close previous via DOM
  if (prevIdx !== null) {
    const prevRow = document.getElementById('sess-' + prevIdx);
    const prevDetail = document.getElementById('detail-' + prevIdx);
    if (prevRow) prevRow.classList.remove('expanded');
    if (prevDetail) prevDetail.classList.remove('show');
  }

  // Open new via DOM
  if (expandedIdx !== null) {
    const row = document.getElementById('sess-' + expandedIdx);
    const detail = document.getElementById('detail-' + expandedIdx);
    if (row) row.classList.add('expanded');
    if (detail) {
      detail.classList.add('show');
      detail.innerHTML = renderDetail(sessions[expandedIdx], expandedIdx);
    }
  }
}

// --- Snapshots ---
async function loadSnapshots(idx) {
  const s = sessions[idx];
  const panel = document.getElementById('snap-panel-' + idx);
  const btn = document.getElementById('snap-btn-' + idx);

  if (loadedSnapshots[idx]) {
    // Toggle visibility
    if (panel.style.display === 'none') {
      panel.style.display = '';
      btn.textContent = 'Hide snapshots';
    } else {
      panel.style.display = 'none';
      btn.textContent = 'Show snapshots (' + (s.snapshot_count || 0) + ')';
    }
    return;
  }

  btn.innerHTML = '<span class="wt-spinner sm"></span>Loading…';
  btn.disabled = true;

  try {
    const r = await fetch('/api/snapshots/' + currentDate + '/range?start=' + encodeURIComponent(s.start) + '&end=' + encodeURIComponent(s.end));
    const snaps = await r.json();
    loadedSnapshots[idx] = snaps;

    btn.textContent = 'Hide snapshots';
    btn.disabled = false;
    renderSnapshotPanel(idx, snaps, 0);
  } catch(e) {
    btn.textContent = 'Error loading';
    btn.disabled = false;
  }
}

function renderSnapshotPanel(idx, snaps, activeIdx) {
  const panel = document.getElementById('snap-panel-' + idx);
  if (!snaps.length) {
    panel.innerHTML = '<div class="empty">No snapshots in this period</div>';
    return;
  }

  let h = '<div class="snap-scrubber">';
  snaps.forEach((s, i) => {
    const inp = s.input || {};
    const hasInput = (inp.keystrokes || 0) + (inp.mouse_clicks_left || 0) > 0;
    const cls = (i === activeIdx ? ' active' : '') + (hasInput ? ' has-input' : '');
    const ts = new Date(s.ts);
    h += '<div class="snap-dot' + cls + '" onclick="event.stopPropagation(); showSnap(' + idx + ',' + i + ')" title="' + pad(ts.getHours()) + ':' + pad(ts.getMinutes()) + ':' + pad(ts.getSeconds()) + '"></div>';
  });
  h += '</div>';

  h += renderSnapshotDetail(snaps[activeIdx]);
  panel.innerHTML = h;
}

function showSnap(idx, snapIdx) {
  renderSnapshotPanel(idx, loadedSnapshots[idx], snapIdx);
}

function renderSnapshotDetail(snap) {
  const ts = new Date(snap.ts);
  const aa = snap.active_app || {};
  const inp = snap.input || {};
  const sys = snap.system || {};

  let h = '<div class="snap-detail-card">';

  // Header
  h += '<div class="snap-header">'
    + '<span class="snap-ts">' + pad(ts.getHours()) + ':' + pad(ts.getMinutes()) + ':' + pad(ts.getSeconds()) + '</span>'
    + '<span class="snap-app-info"><span class="app-dot" style="background:' + appColor(aa.name || '') + '"></span>' + esc(aa.name || '\u2014') + '</span>'
    + '</div>';

  h += '<div class="snap-grid">';

  // Left: Metrics + System
  h += '<div>';

  // Input
  h += '<div class="snap-section"><h3>Input</h3>';
  h += metric('Keystrokes', inp.keystrokes || 0);
  h += metric('Mouse Clicks (L/R)', (inp.mouse_clicks_left || 0) + ' / ' + (inp.mouse_clicks_right || 0));
  h += metric('Scroll Events', inp.scroll_events || 0);
  h += metric('Mouse Distance', Math.round(inp.mouse_distance_px || 0) + ' px');
  h += metric('Keyboard Idle', Math.round(inp.idle_seconds_keyboard || 0) + 's');
  h += metric('Mouse Idle', Math.round(inp.idle_seconds_mouse || 0) + 's');
  if (inp.mouse_position) h += metric('Mouse Position', inp.mouse_position.x + ', ' + inp.mouse_position.y);
  h += '</div>';

  // System
  h += '<div class="snap-section" style="margin-top:10px"><h3>System</h3>';
  if (sys.active_space != null) h += metric('Space', sys.active_space);
  if (sys.battery_pct != null) h += metric('Battery', sys.battery_pct + '%' + (sys.battery_charging ? ' \u26A1' : ''));
  if (sys.brightness != null) h += metric('Brightness', Math.round(sys.brightness * 100) + '%');
  h += '</div>';

  // Clipboard
  const clip = snap.clipboard || {};
  if (clip.changed) {
    h += '<div class="snap-section" style="margin-top:10px"><h3>Clipboard</h3>';
    h += metric('Source', clip.source_app || '\u2014');
    h += metric('Type', clip.type || '\u2014');
    h += metric('Length', clip.length || 0);
    h += '</div>';
  }

  // Media
  if (snap.media && snap.media.title) {
    h += '<div class="snap-section" style="margin-top:10px"><h3>Media</h3>';
    h += metric('Title', snap.media.title);
    if (snap.media.artist) h += metric('Artist', snap.media.artist);
    if (snap.media.service) h += metric('Service', snap.media.service);
    h += '</div>';
  }

  // Git
  if (snap.git && snap.git.repo) {
    h += '<div class="snap-section" style="margin-top:10px"><h3>Git</h3>';
    h += metric('Repo', snap.git.repo);
    h += metric('Branch', snap.git.branch || '\u2014');
    if (snap.git.recent_commits_count) h += metric('Recent Commits', snap.git.recent_commits_count);
    h += '</div>';
  }

  // Calendar
  if (snap.calendar && snap.calendar.in_meeting) {
    h += '<div class="snap-section" style="margin-top:10px"><h3>Calendar</h3>';
    h += metric('Event', snap.calendar.event_title || '\u2014');
    h += metric('Calendar', snap.calendar.event_calendar || '\u2014');
    if (snap.calendar.attendee_count) h += metric('Attendees', snap.calendar.attendee_count);
    h += '</div>';
  }

  h += '</div>';

  // Right: Window Layout + Running Apps
  h += '<div>';

  // Window title
  if (aa.window_title) {
    h += '<div class="snap-section"><h3>Window Title</h3>';
    h += '<div style="font-size:12px;color:var(--fg);word-break:break-all">' + esc(aa.window_title) + '</div></div>';
  }

  // Window layout
  const wins = snap.visible_windows || [];
  if (wins.length) {
    h += '<div class="snap-section" style="margin-top:10px"><h3>Visible windows (' + wins.length + ')</h3>';
    h += renderWindowLayout(wins);
    h += '</div>';
  }

  // Running apps
  const running = snap.running_apps || [];
  if (running.length) {
    h += '<div class="snap-section" style="margin-top:10px"><h3>Running apps (' + running.length + ')</h3>';
    h += '<div class="running-apps">';
    running.forEach(app => {
      const cls = app.active ? ' active-app' : '';
      h += '<span class="running-app' + cls + '">' + esc(app.name) + '</span>';
    });
    h += '</div></div>';
  }

  h += '</div>';
  h += '</div>'; // snap-grid
  h += '</div>'; // snap-detail-card
  return h;
}

function metric(label, val) {
  return '<div class="snap-metric"><span class="snap-metric-label">' + label + '</span><span class="snap-metric-val">' + esc(String(val)) + '</span></div>';
}

function renderWindowLayout(wins) {
  // Find screen bounds
  let maxW = 0, maxH = 0;
  wins.forEach(w => {
    const r = (w.position ? w.position.x : 0) + (w.size ? w.size.w : 100);
    const b = (w.position ? w.position.y : 0) + (w.size ? w.size.h : 100);
    if (r > maxW) maxW = r;
    if (b > maxH) maxH = b;
  });
  if (!maxW) maxW = 1920;
  if (!maxH) maxH = 1080;

  const layoutH = 150;
  const scale = Math.min(1, layoutH / maxH);
  const layoutW = maxW * scale;

  let h = '<div class="win-layout" style="height:'+layoutH+'px;width:100%;max-width:'+Math.round(layoutW)+'px">';
  wins.forEach(w => {
    const x = ((w.position ? w.position.x : 0) / maxW * 100);
    const y = ((w.position ? w.position.y : 0) / maxH * 100);
    const ww = ((w.size ? w.size.w : 100) / maxW * 100);
    const hh = ((w.size ? w.size.h : 100) / maxH * 100);
    const cls = w.is_active ? ' active' : '';
    h += '<div class="win-rect' + cls + '" style="left:'+x.toFixed(1)+'%;top:'+y.toFixed(1)+'%;width:'+ww.toFixed(1)+'%;height:'+hh.toFixed(1)+'%" title="' + esc(w.app) + ': ' + esc(w.title) + '">'
      + esc(w.app || '') + '</div>';
  });
  h += '</div>';
  return h;
}

// Resize timeline on window resize
window.addEventListener('resize', () => { if (sessions.length) renderTimeline(); });

init();
</script>
</body>
</html>"""


STATS_HTML = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>WorkTracker Statistics</title>
<script defer src="https://cdn.jsdelivr.net/npm/echarts@5/dist/echarts.min.js"></script>
<style>

/* Controls */
.controls { display: flex; flex-wrap: wrap; gap: 14px; align-items: center; }
.controls .group { display: flex; gap: 6px; align-items: center; }
.tab-panel { display: none; padding-top: 14px; }
.tab-panel.active { display: block; }
.selection-bar .spacer { flex: 1; }
@media (max-width: 900px) { .cf-cols { grid-template-columns: 1fr; } }
/* Sankey height is adjusted in JavaScript based on node count. */
#sankey-chart { height: 960px; min-height: 600px; }
.color-controls {
  display: flex; gap: 10px; align-items: center; flex-wrap: wrap;
  margin-bottom: 10px; padding-bottom: 10px; border-bottom: 1px solid var(--bg3);
  position: relative;
}
/* Color swatches open a color-wheel popover. */
.cw-swatch {
  display: inline-flex; align-items: center; gap: 7px; font-size: 12px; color: var(--fg2);
  background: var(--bg2); border: 1px solid var(--border); border-radius: 999px;
  padding: 4px 12px 4px 7px; cursor: pointer; transition: border-color .15s, background .15s;
}
.cw-swatch:hover { border-color: var(--accent2); }
.cw-swatch.active { border-color: var(--accent-line); background: var(--bg3); }
.cw-dot {
  width: 16px; height: 16px; border-radius: 50%; flex: 0 0 auto;
  border: 1px solid rgba(255,255,255,.25); box-shadow: inset 0 0 0 1px rgba(0,0,0,.25);
}
.cw-pop {
  position: absolute; z-index: 60; top: 100%; margin-top: 8px; width: 232px; padding: 14px;
  background: var(--bg2); border: 1px solid var(--border); border-radius: 14px;
  box-shadow: 0 12px 34px rgba(0,0,0,.5);
}
.cw-pop[hidden] { display: none; }
.cw-pop-title {
  font-size: 12px; color: var(--fg2); margin-bottom: 12px;
  display: flex; justify-content: space-between; align-items: center;
}
.cw-wheel-wrap { position: relative; width: 200px; height: 200px; margin: 0 auto 12px; }
.cw-wheel { width: 200px; height: 200px; border-radius: 50%; display: block; cursor: crosshair; touch-action: none; }
.cw-thumb {
  position: absolute; width: 14px; height: 14px; border-radius: 50%; border: 2px solid #fff;
  box-shadow: 0 0 0 1px rgba(0,0,0,.55), 0 1px 3px rgba(0,0,0,.5);
  transform: translate(-50%, -50%); pointer-events: none;
}
.cw-bri {
  -webkit-appearance: none; appearance: none; width: 100%; height: 14px; border-radius: 7px;
  outline: none; cursor: pointer; margin: 0 0 12px; border: 1px solid var(--border);
}
.cw-bri::-webkit-slider-thumb {
  -webkit-appearance: none; width: 16px; height: 16px; border-radius: 50%; background: #fff;
  border: 2px solid rgba(0,0,0,.45); box-shadow: 0 1px 3px rgba(0,0,0,.5); cursor: pointer;
}
.cw-bri::-moz-range-thumb {
  width: 16px; height: 16px; border-radius: 50%; background: #fff;
  border: 2px solid rgba(0,0,0,.45); cursor: pointer;
}
.cw-row { display: flex; gap: 8px; align-items: center; margin-bottom: 11px; }
.cw-hex {
  flex: 1; font: 12px ui-monospace, Menlo, monospace; text-transform: uppercase;
  background: var(--bg); color: var(--fg); border: 1px solid var(--border);
  border-radius: 8px; padding: 6px 8px; outline: none;
}
.cw-hex:focus { border-color: var(--accent-line); }
.cw-preview { width: 32px; height: 32px; border-radius: 8px; border: 1px solid var(--border); flex: 0 0 auto; }
.cw-presets { display: flex; flex-wrap: wrap; gap: 6px; }
.cw-preset { width: 18px; height: 18px; border-radius: 5px; border: 1px solid rgba(255,255,255,.18); cursor: pointer; padding: 0; transition: transform .1s; }
.cw-preset:hover { transform: scale(1.15); }
.card { margin-bottom: 16px; }
.controls label { display: inline-flex; gap: 8px; align-items: center; color: var(--muted); }
.figures { display: flex; flex-wrap: wrap; gap: 12px 40px; margin-top: 18px; }
.figures div { color: var(--muted); font-size: 13px; }
.figures b { display: block; font-size: 24px; line-height: 1.25; font-weight: 680; letter-spacing: -.01em; color: var(--strong); }
.tab-switcher { display: flex; gap: 4px; margin: -6px -8px 0; border-bottom: 1px solid var(--line); overflow-x: auto; scrollbar-width: none; }
.tab-btn { padding: 10px 14px; font-size: 14px; color: var(--muted); background: none; border: 0; cursor: pointer; box-shadow: inset 0 0 0 var(--accent-line); transition: color .15s, box-shadow .2s var(--ease); }
.tab-btn:hover { color: var(--strong); }
.tab-btn.active { color: var(--strong); font-weight: 600; box-shadow: inset 0 -3px 0 var(--accent-line); }
.tab-panel.active { animation: panel-in .2s ease-out; }
@keyframes panel-in { from { opacity: 0; } }
.selection-bar { display: flex; align-items: center; gap: 12px; padding-bottom: 14px; color: var(--muted); }
.selection-bar .spacer { flex: 1; }
.chart-hint { color: var(--muted); margin-bottom: 14px; max-width: 80ch; }
.chart-box { width: 100%; height: 760px; }
.matrix-controls { display: flex; flex-wrap: wrap; gap: 10px 20px; margin-bottom: 14px; color: var(--muted); }
.cc-label { color: var(--muted); }
.cf-col h3 { display: flex; justify-content: space-between; font-size: 15px; font-weight: 650; padding-bottom: 8px; margin-bottom: 6px; border-bottom: 1px solid var(--line); }
.cf-col h3 .count { color: var(--muted); font-weight: 400; }
.cf-cols { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 24px 36px; }
@media (max-width: 900px) { .cf-cols { grid-template-columns: minmax(0, 1fr); } }
.cf-rows { margin: 0 -8px; scrollbar-width: thin; }
.cf-row, .cat-prow { display: grid; grid-template-columns: minmax(0, 1.5fr) minmax(40px, 1fr) 62px 32px; gap: 12px; align-items: center; width: 100%; min-height: 30px; padding: 3px 8px; border: 0; border-radius: 5px; background: none; color: inherit; text-align: left; cursor: pointer; transition: background .12s; }
.cf-row:hover, .cat-prow:hover { background: var(--sunken); }
.cf-row.selected, .cat-prow.selected { background: var(--sunken); box-shadow: inset 3px 0 0 var(--accent-line); }
.cf-name { white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.selected .cf-name { color: var(--strong); font-weight: 600; }
.cf-bar-wrap { height: 8px; }
.cf-bar { display: block; height: 100%; min-width: 2px; border-radius: 0 4px 4px 0; transition: width .5s var(--ease); }
.col-topic .cf-bar { background: var(--col-topic); } .col-project .cf-bar { background: var(--col-project); } .col-app .cf-bar { background: var(--col-app); }
.cf-time { text-align: right; color: var(--strong); font-variant-numeric: tabular-nums; white-space: nowrap; }
.cf-count { text-align: right; color: var(--muted); font-size: 13px; font-variant-numeric: tabular-nums; }
.cf-empty { color: var(--muted); padding: 20px 0; text-align: center; }
.cf-empty .btn { margin-left: 8px; }
.cat-pools { display: grid; grid-template-columns: repeat(auto-fill, minmax(min(360px, 100%), 1fr)); gap: 24px 36px; }
.cat-pool-head { display: flex; align-items: center; gap: 9px; width: 100%; padding: 6px 0 8px; border: 0; border-bottom: 1px solid var(--line); background: none; color: inherit; text-align: left; cursor: pointer; }
.cat-pool-dot { width: 12px; height: 12px; border-radius: 3px; flex: none; }
.cat-pool-name { flex: 1; min-width: 0; font-size: 15px; font-weight: 650; color: var(--strong); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.cat-pool-head:hover .cat-pool-name { text-decoration: underline; }
.cat-pool.selected .cat-pool-head { border-bottom-color: var(--accent-line); }
.cat-pool-time { color: var(--strong); font-weight: 600; font-variant-numeric: tabular-nums; }
.cat-pool-meta { color: var(--muted); font-size: 13px; }
.cat-pool-projs { margin: 6px -8px 0; }
</style>
</head>
<body>

@@NAV:statistics@@

<div class="card">
  <div class="controls">
    <div class="group">
      <button class="btn preset-btn" data-preset="today">Today</button>
      <button class="btn preset-btn" data-preset="7d">7 days</button>
      <button class="btn preset-btn" data-preset="30d">30 days</button>
    </div>
    <div class="group">
      <label>From <input class="field" type="date" id="date-start"></label>
      <label>To <input class="field" type="date" id="date-end"></label>
      <button class="btn primary" id="refresh-btn">Refresh</button>
    </div>
    <div class="group">
      <label><input type="checkbox" id="hide-empty" checked> Hide entries without topic or project</label>
    </div>
    <div class="group">
      <label>Entries per level
        <select class="field" id="top-n">
          <option value="5">5</option>
          <option value="10">10</option>
          <option value="25">25</option>
          <option value="50" selected>50</option>
          <option value="100">100</option>
          <option value="all">All</option>
        </select>
      </label>
    </div>
  </div>
  <div class="figures" id="summary"><div class="wt-loading inline"><div class="wt-spinner sm"></div><span class="wt-load-label">Loading statistics…</span></div></div>
</div>

<div class="card">
  <div class="tab-switcher" role="tablist">
    <button type="button" role="tab" class="tab-btn active" data-tab="crossfilter">Relationships</button>
    <button type="button" role="tab" class="tab-btn" data-tab="categories">Categories</button>
    <button type="button" role="tab" class="tab-btn" data-tab="sankey">Flow</button>
    <button type="button" role="tab" class="tab-btn" data-tab="matrix">Matrix</button>
  </div>

  <!-- Tab 1: Crossfilter -->
  <div class="tab-panel active" id="panel-crossfilter" data-tab="crossfilter">
    <div class="selection-bar">
      <span id="selection-info">Select rows to filter the other columns.</span>
      <div class="spacer"></div>
      <button class="btn" id="reset-btn">Reset</button>
    </div>
    <div class="cf-cols">
      <div class="cf-col col-topic">
        <h3>Topics <span class="count">0</span></h3>
        <div class="cf-rows" id="col-topics"></div>
      </div>
      <div class="cf-col col-project">
        <h3>Projects <span class="count">0</span></h3>
        <div class="cf-rows" id="col-projects"></div>
      </div>
      <div class="cf-col col-app">
        <h3>Apps <span class="count">0</span></h3>
        <div class="cf-rows" id="col-apps"></div>
      </div>
    </div>
  </div>

  <!-- Tab: categories (project category pools) -->
  <div class="tab-panel" id="panel-categories" data-tab="categories">
    <div class="selection-bar">
      <span id="cat-selection-info">Select a category to filter by all its projects</span>
      <div class="spacer"></div>
      <button class="btn" id="cat-reset-btn">Reset</button>
    </div>
    <div class="chart-hint">Time by project category. Follows the filters from Relationships.</div>
    <div id="categories-list"></div>
  </div>

  <!-- Tab 2: Sankey -->
  <div class="tab-panel" id="panel-sankey" data-tab="sankey">
    <div class="color-controls">
      <span class="cc-label">Colors</span>
      <button type="button" class="cw-swatch" data-field="topic"><span class="cw-dot"></span>Topics</button>
      <button type="button" class="cw-swatch" data-field="project"><span class="cw-dot"></span>Projects</button>
      <button type="button" class="cw-swatch" data-field="app"><span class="cw-dot"></span>Apps</button>
      <button class="btn" id="color-reset">Reset colors</button>
      <div class="cw-pop" id="cw-pop" hidden>
        <div class="cw-pop-title"><span id="cw-pop-label">Topics</span></div>
        <div class="cw-wheel-wrap">
          <canvas class="cw-wheel" id="cw-wheel" width="200" height="200"></canvas>
          <div class="cw-thumb" id="cw-thumb"></div>
        </div>
        <input type="range" class="cw-bri" id="cw-bri" min="0" max="100" value="100">
        <div class="cw-row">
          <input type="text" class="cw-hex" id="cw-hex" maxlength="7" spellcheck="false">
          <div class="cw-preview" id="cw-preview"></div>
        </div>
        <div class="cw-presets" id="cw-presets"></div>
      </div>
    </div>
    <div class="chart-hint">From topic to project to app. Wider bands mean more time. Shows <span class="top-n-label">Top 50</span> per level and follows the filters from Relationships.</div>
    <div class="chart-box" id="sankey-chart"></div>
  </div>

  <!-- Tab 3: Matrix -->
  <div class="tab-panel" id="panel-matrix" data-tab="matrix">
    <div class="matrix-controls">
      <label>Rows:
        <select class="field" id="matrix-row">
          <option value="topic" selected>Topic</option>
          <option value="project">Project</option>
          <option value="app">App</option>
        </select>
      </label>
      <label>Columns:
        <select class="field" id="matrix-col">
          <option value="topic">Topic</option>
          <option value="project" selected>Project</option>
          <option value="app">App</option>
        </select>
      </label>
    </div>
    <div class="chart-hint">Stronger color means more time. Point at a cell for details. Shows <span class="top-n-label">Top 50</span> per axis.</div>
    <div class="chart-box" id="matrix-chart"></div>
  </div>
</div>

<script>
const API = '/api/statistics';
// DEFAULT_COLORS must be defined before `state`: the state initializer calls
// loadColors(), which reads DEFAULT_COLORS. Defining it later would put it in
// the temporal dead zone and break the script block.
const DEFAULT_COLORS = { topic: '#338ced', project: '#e76624', app: '#00a888' };

const state = {
  triples: [],
  meta: {},
  selection: { topic: new Set(), project: new Set(), app: new Set() },
  activeTab: 'crossfilter',
  hideEmpty: true,
  topN: 50,                       // Top-N per level (Topic/Project/App).
                                  // Infinity means "show all".
  matrixRow: 'topic',
  matrixCol: 'project',
  charts: { sankey: null, matrix: null },
  colors: loadColors(),           // Persisted column colors (Topic/Project/App).
};

function loadColors() {
  try {
    const saved = JSON.parse(localStorage.getItem('wt-stats-colors') || '{}');
    return Object.assign({}, DEFAULT_COLORS, saved);
  } catch (e) {
    return Object.assign({}, DEFAULT_COLORS);
  }
}

function applyColors() {
  const root = document.documentElement;
  root.style.setProperty('--col-topic', state.colors.topic);
  root.style.setProperty('--col-project', state.colors.project);
  root.style.setProperty('--col-app', state.colors.app);
  document.querySelectorAll('.cw-swatch').forEach(b => {
    const dot = b.querySelector('.cw-dot');
    if (dot) dot.style.background = state.colors[b.dataset.field];
  });
}

function saveColors() {
  localStorage.setItem('wt-stats-colors', JSON.stringify(state.colors));
}

// ---- Colorwheel (HSV, dependency-free) -----------------------------------
const CW = { field: null, h: 0, s: 0, v: 1, R: 98, cx: 100, cy: 100 };
const CW_PRESETS = ['#338ced','#e76624','#00a888','#d28e05','#e24d8b','#0aac23',
                    '#9887ef','#eb6263','#5c707c'];

function hsvToRgb(h, s, v) {
  const c = v*s, x = c*(1-Math.abs((h/60)%2-1)), m = v-c;
  let r,g,b;
  if (h<60){r=c;g=x;b=0;} else if(h<120){r=x;g=c;b=0;}
  else if(h<180){r=0;g=c;b=x;} else if(h<240){r=0;g=x;b=c;}
  else if(h<300){r=x;g=0;b=c;} else {r=c;g=0;b=x;}
  return { r: Math.round((r+m)*255), g: Math.round((g+m)*255), b: Math.round((b+m)*255) };
}
function rgbToHsv(r, g, b) {
  r/=255; g/=255; b/=255;
  const mx=Math.max(r,g,b), mn=Math.min(r,g,b), d=mx-mn;
  let h=0;
  if (d) { if (mx===r) h=((g-b)/d)%6; else if (mx===g) h=(b-r)/d+2; else h=(r-g)/d+4; h*=60; if (h<0) h+=360; }
  return { h, s: mx ? d/mx : 0, v: mx };
}
function hexToRgb(hex) {
  hex = (hex||'').replace('#','').trim();
  if (hex.length===3) hex = hex.split('').map(c=>c+c).join('');
  if (!/^[0-9a-fA-F]{6}$/.test(hex)) return null;
  const n = parseInt(hex,16); return { r:(n>>16)&255, g:(n>>8)&255, b:n&255 };
}
function rgbToHex(r,g,b){ return '#'+[r,g,b].map(x=>x.toString(16).padStart(2,'0')).join(''); }
function hsvToHex(h,s,v){ const c=hsvToRgb(h,s,v); return rgbToHex(c.r,c.g,c.b); }

// Draw the HSV wheel (angle = hue, radius = saturation) at brightness CW.v.
function cwDrawWheel() {
  const cv = $('cw-wheel'); if (!cv) return;
  const ctx = cv.getContext('2d');
  const img = ctx.createImageData(200,200), d = img.data, R = CW.R;
  for (let y=0;y<200;y++) for (let x=0;x<200;x++){
    const dx=x-CW.cx, dy=y-CW.cy, dist=Math.sqrt(dx*dx+dy*dy), i=(y*200+x)*4;
    if (dist<=R+1) {
      let h=Math.atan2(dy,dx)*180/Math.PI; if (h<0) h+=360;
      const c=hsvToRgb(h, Math.min(1,dist/R), CW.v);
      d[i]=c.r; d[i+1]=c.g; d[i+2]=c.b;
      d[i+3]= dist>R ? Math.max(0, Math.round(255*(1-(dist-R)))) : 255;
    } else d[i+3]=0;
  }
  ctx.putImageData(img,0,0);
}
function cwPositionThumb() {
  const ang=CW.h*Math.PI/180, r=CW.s*CW.R, th=$('cw-thumb');
  th.style.left=(CW.cx + r*Math.cos(ang))+'px';
  th.style.top =(CW.cy + r*Math.sin(ang))+'px';
  th.style.background=hsvToHex(CW.h, CW.s, CW.v);
}
// Sync CW to the UI and, with writeState=true, to state.colors and live charts.
function cwSync(writeState) {
  const hex = hsvToHex(CW.h, CW.s, CW.v);
  cwPositionThumb();
  $('cw-preview').style.background = hex;
  if (document.activeElement !== $('cw-hex')) $('cw-hex').value = hex.toUpperCase();
  $('cw-bri').style.background = 'linear-gradient(90deg,#000,'+hsvToHex(CW.h, CW.s, 1)+')';
  if (writeState && CW.field) {
    state.colors[CW.field] = hex;
    saveColors(); applyColors();
    if (state.activeTab === 'sankey') renderSankey();
  }
}
function cwPick(ev) {
  const cv=$('cw-wheel'), rect=cv.getBoundingClientRect();
  const x=(ev.clientX-rect.left)*(200/rect.width), y=(ev.clientY-rect.top)*(200/rect.height);
  let dx=x-CW.cx, dy=y-CW.cy, dist=Math.sqrt(dx*dx+dy*dy);
  if (dist>CW.R){ const k=CW.R/dist; dx*=k; dy*=k; dist=CW.R; }
  let h=Math.atan2(dy,dx)*180/Math.PI; if (h<0) h+=360;
  CW.h=h; CW.s=Math.min(1, dist/CW.R);
  cwSync(true);
}
function cwOpen(field, btn) {
  CW.field = field;
  const rgb = hexToRgb(state.colors[field]) || {r:88,g:166,b:255};
  const hsv = rgbToHsv(rgb.r, rgb.g, rgb.b);
  CW.h=hsv.h; CW.s=hsv.s; CW.v=hsv.v;
  $('cw-pop-label').textContent = btn.textContent.trim();
  $('cw-bri').value = Math.round(CW.v*100);
  const pop = $('cw-pop');
  pop.style.left = Math.max(0, Math.min(btn.offsetLeft, btn.parentElement.clientWidth - 232)) + 'px';
  pop.hidden = false;
  document.querySelectorAll('.cw-swatch').forEach(b => b.classList.toggle('active', b===btn));
  cwDrawWheel(); cwSync(false);
}
function cwClose() {
  $('cw-pop').hidden = true;
  document.querySelectorAll('.cw-swatch').forEach(b => b.classList.remove('active'));
  CW.field = null;
}
function cwSetHsvFromHex(hex) {
  const rgb = hexToRgb(hex); if (!rgb) return false;
  const hsv = rgbToHsv(rgb.r, rgb.g, rgb.b);
  CW.h=hsv.h; CW.s=hsv.s; CW.v=hsv.v;
  $('cw-bri').value = Math.round(CW.v*100);
  cwDrawWheel(); cwSync(true);
  return true;
}

// Helper: apply state.topN to a sorted list. Infinity → return as-is.
function applyTopN(items) {
  return Number.isFinite(state.topN) ? items.slice(0, state.topN) : items;
}

// Helper: format the current Top-N for hint labels.
function topNLabel() {
  return Number.isFinite(state.topN) ? ('Top ' + state.topN) : 'All';
}

const $ = id => document.getElementById(id);

// Resolve theme tokens to rgb() so ECharts follows light and dark.
const themeCol = name => WT.col(name);

function fmtTime(sec) {
  sec = Math.round(sec || 0);
  const h = Math.floor(sec / 3600);
  const m = Math.floor((sec % 3600) / 60);
  if (h > 0) return h + 'h ' + m + 'm';
  if (m > 0) return m + 'm';
  return sec + 's';
}

const escapeHtml = WT.esc;

function todayStr() {
  const d = new Date();
  return d.getFullYear() + '-' +
    String(d.getMonth() + 1).padStart(2, '0') + '-' +
    String(d.getDate()).padStart(2, '0');
}

function daysAgoStr(n) {
  const d = new Date();
  d.setDate(d.getDate() - n);
  return d.getFullYear() + '-' +
    String(d.getMonth() + 1).padStart(2, '0') + '-' +
    String(d.getDate()).padStart(2, '0');
}

function setPreset(name) {
  document.querySelectorAll('.preset-btn').forEach(b => {
    b.classList.toggle('active', b.dataset.preset === name);
  });
  const end = todayStr();
  let start = end;
  if (name === '7d') start = daysAgoStr(6);
  else if (name === '30d') start = daysAgoStr(29);
  $('date-start').value = start;
  $('date-end').value = end;
  loadStats();
}

async function loadStats() {
  const start = $('date-start').value;
  const end = $('date-end').value;
  if (!start || !end) return;
  $('summary').innerHTML = '<div class="wt-loading inline"><div class="wt-spinner sm"></div><span class="wt-load-label">Loading statistics…</span></div>';
  try {
    const r = await fetch(API + '?start=' + start + '&end=' + end);
    const data = await r.json();
    if (data.error) {
      $('summary').textContent = 'Error: ' + data.error;
      return;
    }
    state.triples = data.triples || [];
    state.meta = data;
    state.selection = { topic: new Set(), project: new Set(), app: new Set() };
    renderAll();
  } catch (e) {
    $('summary').textContent = 'Error loading: ' + e.message;
  }
}

function filteredTriples(exceptField) {
  const sel = state.selection;
  return state.triples.filter(t => {
    if (state.hideEmpty && (t.topic === '(no topic)' || t.project === '(no project)')) return false;
    if (exceptField !== 'topic' && sel.topic.size && !sel.topic.has(t.topic)) return false;
    if (exceptField !== 'project' && sel.project.size && !sel.project.has(t.project)) return false;
    if (exceptField !== 'app' && sel.app.size && !sel.app.has(t.app)) return false;
    return true;
  });
}

function aggregateBy(field, triples) {
  const buckets = new Map();
  for (const t of triples) {
    const k = t[field];
    if (!buckets.has(k)) buckets.set(k, { name: k, sec: 0, count: 0 });
    const b = buckets.get(k);
    b.sec += t.sec;
    b.count += t.count;
  }
  return [...buckets.values()].sort((a, b) => b.sec - a.sec);
}

function updateSummary() {
  const m = state.meta;
  const filtered = filteredTriples();
  const secSum = filtered.reduce((a, t) => a + t.sec, 0);
  const cntSum = filtered.reduce((a, t) => a + t.count, 0);
  const combos = filtered.length;
  const total = state.triples.length;
  const rangeStr = (m.start === m.end) ? (m.start || '') : ((m.start || '') + ' to ' + (m.end || ''));
  const comboTxt = (combos === total) ? combos : (combos + ' of ' + total);
  $('summary').innerHTML = [
    [fmtTime(secSum), 'tracked, ' + rangeStr],
    [cntSum.toLocaleString('en'), 'sessions'],
    [m.days_with_data || 0, 'days with data'],
    [comboTxt, 'topic, project and app combinations'],
  ].map(([v, l]) => '<div><b>' + escapeHtml(v) + '</b>' + escapeHtml(l) + '</div>').join('');
}

// Explain an empty view. The usual cause is the filter that hides entries
// without a topic, so offer to switch it off.
function emptyHtml() {
  const hidden = state.hideEmpty && state.triples.length && !filteredTriples().length;
  return '<div class="cf-empty">' + (hidden
    ? 'All ' + state.triples.length + ' entries in this period lack a topic or project. <button type="button" class="btn" data-show-all>Show them</button>'
    : 'No data in this period') + '</div>';
}

function renderCrossfilter() {
  const sel = state.selection;
  const selTexts = [];
  if (sel.topic.size) selTexts.push(sel.topic.size + ' topic(s)');
  if (sel.project.size) selTexts.push(sel.project.size + ' project(s)');
  if (sel.app.size) selTexts.push(sel.app.size + ' app(s)');
  $('selection-info').textContent = selTexts.length
    ? 'Filtered by ' + selTexts.join(', ')
    : 'Select rows to filter the other columns. Several rows in one column add up.';

  const cols = [
    { field: 'topic', el: 'col-topics' },
    { field: 'project', el: 'col-projects' },
    { field: 'app', el: 'col-apps' },
  ];
  cols.forEach(c => {
    // Each column sees triples filtered by the OTHER columns only,
    // so selecting in a column doesn't collapse that column to 1 row.
    const allItems = aggregateBy(c.field, filteredTriples(c.field));
    const items = applyTopN(allItems);
    const max = (items[0] && items[0].sec) || 1;
    const container = $(c.el);
    const countEl = container.parentElement.querySelector('.count');
    // Show "visible / total" when Top-N clips the list.
    if (countEl) {
      countEl.textContent = (items.length < allItems.length)
        ? (items.length + ' / ' + allItems.length)
        : items.length;
    }
    if (!items.length) {
      container.innerHTML = c.field === 'project' ? emptyHtml() : '';
      return;
    }
    const selectedSet = sel[c.field];
    WT.morph(container, items.map(it => {
      const selected = selectedSet.has(it.name);
      const pct = Math.round((it.sec / max) * 100);
      return '<button type="button" class="cf-row' + (selected ? ' selected' : '') +
        '" aria-pressed="' + selected + '" data-key="' + escapeHtml(it.name) + '" data-field="' + c.field + '" data-name="' + escapeHtml(it.name) +
        '" data-tip="' + escapeHtml(it.name + '\n' + fmtTime(it.sec) + ' in ' + it.count + ' sessions') + '">' +
        '<span class="cf-name">' + escapeHtml(it.name) + '</span>' +
        '<span class="cf-bar-wrap"><span class="cf-bar" style="width:' + pct + '%"></span></span>' +
        '<span class="cf-time">' + fmtTime(it.sec) + '</span>' +
        '<span class="cf-count">' + it.count + '</span></button>';
    }).join(''));
  });
}

function toggleSelect(field, name) {
  const set = state.selection[field];
  if (set.has(name)) set.delete(name); else set.add(name);
  renderAll();
}

// Category colors from the central pool (/api/categories); these constants
// are fallbacks until the pool has loaded.
let CAT_COLORS = {
  "Development": "#6fe28a", "Business": "#ffb347", "Creative": "#ff79c6",
  "Music": "#c792ea", "Crypto": "#f5d400", "Finance": "#4fc3d8",
  "AI": "#d4f500", "News": "#ff8a5c", "Communication": "#7aa2f7",
  "Social Media": "#5ab0f7", "Entertainment": "#ff5a8a", "Research": "#9ece6a",
};
let CAT_ALIAS = {};
function canonCat(cat) {
  if (!cat) return cat;
  return CAT_ALIAS[String(cat).toLowerCase()] || cat;
}
async function loadCatPool() {
  try {
    const d = await (await fetch('/api/categories')).json();
    const m = {};
    for (const [n, i] of Object.entries(d.tool || {})) if (i && i.color) m[n] = i.color;
    for (const [n, i] of Object.entries(d.activity || {})) if (i && i.color) m[n] = i.color;
    CAT_COLORS = m;
    CAT_ALIAS = d.alias_map || {};
  } catch (e) { /* Keep fallback colors. */ }
}
function catColor(cat) {
  cat = canonCat(cat);
  if (!cat || cat === 'No Category') return '#8a95a3';
  if (CAT_COLORS[cat]) return CAT_COLORS[cat];
  let h = 0;
  for (const ch of cat) h = (h * 31 + ch.charCodeAt(0)) % 360;
  return 'hsl(' + h + ', 65%, 62%)';
}

const CAT_NONE = 'No Category';

function renderCategories() {
  const container = $('categories-list');
  // Exclude project filters so project selections do not collapse the pool list.
  const triples = filteredTriples('project');

  const sel = state.selection.project;
  $('cat-selection-info').textContent = sel.size
    ? 'Selection: ' + sel.size + ' project(s), also in the other tabs'
    : 'Select a category to filter by all its projects';

  // Group category → {sec,count, projs: Map}.
  const cats = new Map();
  for (const t of triples) {
    const cat = (t.category && t.category.trim()) ? t.category.trim() : CAT_NONE;
    if (!cats.has(cat)) cats.set(cat, { name: cat, sec: 0, count: 0, projs: new Map() });
    const c = cats.get(cat);
    c.sec += t.sec; c.count += t.count;
    if (!c.projs.has(t.project)) c.projs.set(t.project, { name: t.project, sec: 0, count: 0 });
    const p = c.projs.get(t.project);
    p.sec += t.sec; p.count += t.count;
  }

  let pools = [...cats.values()].sort((a, b) => b.sec - a.sec);
  pools = applyTopN(pools);
  if (!pools.length) {
    container.innerHTML = emptyHtml();
    return;
  }
  WT.morph(container, '<div class="cat-pools">' + pools.map(c => {
    const col = catColor(c.name);
    const projs = [...c.projs.values()].sort((a, b) => b.sec - a.sec);
    const pmax = projs[0] ? projs[0].sec : 1;
    // Selected when all projects in the pool are selected.
    const allSel = projs.length && projs.every(p => sel.has(p.name));
    const rows = projs.map(p => {
      const psel = sel.has(p.name);
      const pp = Math.round((p.sec / pmax) * 100);
      return '<button type="button" class="cat-prow' + (psel ? ' selected' : '') +
        '" aria-pressed="' + psel + '" data-name="' + escapeHtml(p.name) + '">' +
        '<span class="cf-name">' + escapeHtml(p.name) + '</span>' +
        '<span class="cf-bar-wrap"><span class="cf-bar" style="width:' + pp + '%;background:' + col + '"></span></span>' +
        '<span class="cf-time">' + fmtTime(p.sec) + '</span>' +
        '<span class="cf-count">' + p.count + '</span></button>';
    }).join('');
    return '<div class="cat-pool' + (allSel ? ' selected' : '') + '">' +
      '<button type="button" class="cat-pool-head" data-cat="' + escapeHtml(c.name) + '">' +
        '<span class="cat-pool-dot" style="background:' + col + '"></span>' +
        '<span class="cat-pool-name">' + escapeHtml(c.name) + '</span>' +
        '<span class="cat-pool-meta">' + c.count + ' sessions</span>' +
        '<span class="cat-pool-time">' + fmtTime(c.sec) + '</span></button>' +
      '<div class="cat-pool-projs">' + rows + '</div></div>';
  }).join('') + '</div>');
}

// Clicking a category selects or clears all its projects.
function toggleCategory(catName) {
  const triples = filteredTriples('project');
  const projs = new Set();
  for (const t of triples) {
    const cat = (t.category && t.category.trim()) ? t.category.trim() : CAT_NONE;
    if (cat === catName) projs.add(t.project);
  }
  const set = state.selection.project;
  const allSel = [...projs].every(p => set.has(p));
  if (allSel) { for (const p of projs) set.delete(p); }
  else { for (const p of projs) set.add(p); }
  renderAll();
}

function resetSelection() {
  state.selection = { topic: new Set(), project: new Set(), app: new Set() };
  renderAll();
}

function showEmptyChart(chart, msg) {
  chart.clear();
  chart.setOption({
    backgroundColor: 'transparent',
    title: {
      text: msg, left: 'center', top: 'center',
      textStyle: { color: themeCol('--fg2'), fontSize: 14, fontWeight: 'normal' },
    },
  });
}

function renderSankey() {
  if (typeof echarts === 'undefined') {
    $('sankey-chart').innerHTML = '<div class="cf-empty" style="padding:24px">The chart library (ECharts) could not be loaded. Check your internet connection.</div>';
    return;
  }
  if (!state.charts.sankey) {
    state.charts.sankey = echarts.init($('sankey-chart'), null, { renderer: 'canvas' });
  }
  const chart = state.charts.sankey;
  const triples = filteredTriples();
  if (!triples.length) {
    showEmptyChart(chart, 'No data in this period');
    return;
  }
  // Limit each axis to top N by total duration, otherwise labels overlap.
  // state.topN controls this; Infinity means "show every distinct value".
  const topTotals = new Map(), projTotals = new Map(), appTotals = new Map();
  for (const t of triples) {
    topTotals.set(t.topic, (topTotals.get(t.topic) || 0) + t.sec);
    projTotals.set(t.project, (projTotals.get(t.project) || 0) + t.sec);
    appTotals.set(t.app, (appTotals.get(t.app) || 0) + t.sec);
  }
  const topKeep  = new Set(applyTopN([...topTotals.entries() ].sort((a,b)=>b[1]-a[1])).map(x=>x[0]));
  const projKeep = new Set(applyTopN([...projTotals.entries()].sort((a,b)=>b[1]-a[1])).map(x=>x[0]));
  const appKeep  = new Set(applyTopN([...appTotals.entries() ].sort((a,b)=>b[1]-a[1])).map(x=>x[0]));
  const keptTriples = triples.filter(t => topKeep.has(t.topic) && projKeep.has(t.project) && appKeep.has(t.app));
  if (!keptTriples.length) {
    showEmptyChart(chart, 'No overlapping top entries');
    return;
  }
  const nodes = new Map();
  const tp = new Map();
  const pa = new Map();
  for (const t of keptTriples) {
    const tN = 'T: ' + t.topic;
    const pN = 'P: ' + t.project;
    const aN = 'A: ' + t.app;
    if (!nodes.has(tN)) nodes.set(tN, { name: tN, itemStyle: { color: state.colors.topic }, depth: 0 });
    if (!nodes.has(pN)) nodes.set(pN, { name: pN, itemStyle: { color: state.colors.project }, depth: 1 });
    if (!nodes.has(aN)) nodes.set(aN, { name: aN, itemStyle: { color: state.colors.app }, depth: 2 });
    const k1 = tN + '\u0001' + pN;
    tp.set(k1, (tp.get(k1) || 0) + t.sec);
    const k2 = pN + '\u0001' + aN;
    pa.set(k2, (pa.get(k2) || 0) + t.sec);
  }
  const links = [];
  for (const [k, v] of tp) {
    const [s, d] = k.split('\u0001');
    links.push({ source: s, target: d, value: v });
  }
  for (const [k, v] of pa) {
    const [s, d] = k.split('\u0001');
    links.push({ source: s, target: d, value: v });
  }
  // Size to the largest column so every node and label fits. Allow at least
  // 18px per node plus padding, and never use less than 600px.
  const depthCounts = [0, 0, 0];
  for (const n of nodes.values()) depthCounts[n.depth]++;
  const maxNodes = Math.max(...depthCounts);
  const neededPx = Math.max(600, maxNodes * 18 + 320);
  const box = $('sankey-chart');
  if (Math.abs(box.clientHeight - neededPx) > 4) {
    box.style.height = neededPx + 'px';
    chart.resize();
  }

  chart.clear();
  chart.setOption({
    backgroundColor: 'transparent',
    tooltip: {
      trigger: 'item',
      backgroundColor: themeCol('--bg2'),
      borderColor: themeCol('--border'),
      textStyle: { color: themeCol('--fg') },
      formatter: (p) => {
        if (p.dataType === 'edge') {
          return escapeHtml(p.data.source.slice(3)) + ' to ' + escapeHtml(p.data.target.slice(3)) +
            '<br><b>' + fmtTime(p.data.value) + '</b>';
        }
        return escapeHtml(p.data.name.slice(3)) + '<br><b>' + fmtTime(p.value || 0) + '</b>';
      },
    },
    animationDuration: 600, animationEasing: 'cubicOut',
    series: [{
      type: 'sankey',
      data: [...nodes.values()],
      links: links,
      emphasis: { focus: 'adjacency' },
      lineStyle: { color: 'gradient', curveness: 0.5, opacity: 0.28 },
      itemStyle: { borderWidth: 0, borderRadius: 2 },
      label: { color: themeCol('--fg'), fontSize: 12, width: 170, overflow: 'truncate', formatter: p => p.name.slice(3) },
      nodeGap: 15,
      labelLayout: { hideOverlap: true },
      nodeWidth: 14,
      left: 10, right: 190, top: 10, bottom: 10,
    }],
  });
}

function renderMatrix() {
  if (typeof echarts === 'undefined') {
    $('matrix-chart').innerHTML = '<div class="cf-empty" style="padding:24px">The chart library (ECharts) could not be loaded. Check your internet connection.</div>';
    return;
  }
  if (!state.charts.matrix) {
    state.charts.matrix = echarts.init($('matrix-chart'), null, { renderer: 'canvas' });
  }
  const chart = state.charts.matrix;
  const triples = filteredTriples();
  if (!triples.length) {
    showEmptyChart(chart, 'No data in this period');
    return;
  }
  const row = state.matrixRow;
  const col = state.matrixCol;
  const third = ['topic', 'project', 'app'].find(d => d !== row && d !== col);

  // Top-N per axis by total duration (configurable via state.topN).
  const rowTotals = new Map();
  const colTotals = new Map();
  for (const t of triples) {
    rowTotals.set(t[row], (rowTotals.get(t[row]) || 0) + t.sec);
    colTotals.set(t[col], (colTotals.get(t[col]) || 0) + t.sec);
  }
  const topRows = applyTopN([...rowTotals.entries()].sort((a, b) => b[1] - a[1])).map(x => x[0]);
  const topCols = applyTopN([...colTotals.entries()].sort((a, b) => b[1] - a[1])).map(x => x[0]);
  const rowKeep = new Set(topRows);
  const colKeep = new Set(topCols);
  const rowIdx = new Map(topRows.map((r, i) => [r, i]));
  const colIdx = new Map(topCols.map((c, i) => [c, i]));

  // Aggregate
  const cellAgg = new Map();
  for (const t of triples) {
    const rv = t[row], cv = t[col];
    if (!rowKeep.has(rv) || !colKeep.has(cv)) continue;
    const key = rv + '\u0001' + cv;
    if (!cellAgg.has(key)) cellAgg.set(key, { sec: 0, count: 0, third: new Map() });
    const b = cellAgg.get(key);
    b.sec += t.sec;
    b.count += t.count;
    if (third) b.third.set(t[third], (b.third.get(t[third]) || 0) + t.sec);
  }

  const data = [];
  let maxVal = 0;
  for (const [key, b] of cellAgg) {
    const [rv, cv] = key.split('\u0001');
    data.push([colIdx.get(cv), rowIdx.get(rv), b.sec, b.count, rv, cv]);
    if (b.sec > maxVal) maxVal = b.sec;
  }
  if (!maxVal) maxVal = 1;
  // Robust color scale: use 90th percentile as visualMap max so a few
  // outlier cells don't flatten the rest of the heatmap into darkness.
  const sortedSecs = data.map(d => d[2]).sort((a, b) => a - b);
  let visualMax = maxVal;
  if (sortedSecs.length >= 10) {
    visualMax = sortedSecs[Math.floor(sortedSecs.length * 0.9)] || maxVal;
    if (visualMax < maxVal / 20) visualMax = maxVal / 20;
  }

  // Give every row room to breathe; the page scrolls instead of the labels.
  $('matrix-chart').style.height = topRows.length * 26 + 200 + 'px';
  chart.resize();

  chart.clear();
  chart.setOption({
    backgroundColor: 'transparent',
    tooltip: {
      backgroundColor: themeCol('--bg2'),
      borderColor: themeCol('--border'),
      textStyle: { color: themeCol('--fg') },
      formatter: (p) => {
        const rv = p.data[4], cv = p.data[5];
        const sec = p.data[2], cnt = p.data[3];
        const key = rv + '\u0001' + cv;
        const b = cellAgg.get(key);
        let html = '<b>' + escapeHtml(rv) + '</b> × <b>' + escapeHtml(cv) + '</b><br>' +
          fmtTime(sec) + ', ' + cnt + ' sessions';
        if (third && b && b.third.size) {
          const topThird = [...b.third.entries()].sort((a, b) => b[1] - a[1]).slice(0, 3);
          html += '<br><span style="color:' + themeCol('--fg2') + '">Top ' + third + ':</span>';
          topThird.forEach(entry => {
            html += '<br>· ' + escapeHtml(entry[0]) + ' (' + fmtTime(entry[1]) + ')';
          });
        }
        return html;
      },
    },
    grid: { left: 210, right: 40, bottom: 140, top: 20 },
    xAxis: {
      type: 'category', data: topCols, splitLine: { show: true, lineStyle: { color: themeCol('--line') } }, axisTick: { show: false },
      axisLabel: { color: themeCol('--fg2'), rotate: 40, interval: 0, fontSize: 12, width: 130, overflow: 'truncate' },
      axisLine: { lineStyle: { color: themeCol('--fg3') } },
    },
    yAxis: {
      type: 'category', data: topRows, splitLine: { show: true, lineStyle: { color: themeCol('--line') } }, axisTick: { show: false },
      inverse: true, axisLabel: { color: themeCol('--fg2'), fontSize: 12, width: 190, overflow: 'truncate' },
      axisLine: { lineStyle: { color: themeCol('--fg3') } },
    },
    visualMap: {
      min: 0, max: visualMax, calculable: true,
      dimension: 2,
      orient: 'horizontal', left: 'center', bottom: 10,
      itemHeight: 220, itemWidth: 12,
      // One hue from near the surface to strong, so darker or lighter only means more time.
      inRange: { color: document.documentElement.getAttribute('data-theme') === 'light'
        ? ['#cce3fd', '#6aabf1', '#257de0', '#0e3d7e']
        : ['#1b3a5c', '#1b64be', '#519ced', '#cce3fd'] },
      textStyle: { color: themeCol('--fg2') },
      formatter: v => (v >= visualMax && visualMax < maxVal ? 'over ' : '') + fmtTime(v),
    },
    series: [{
      name: 'Duration', type: 'heatmap', data: data,
      encode: { x: 0, y: 1, value: 2 },
      itemStyle: { borderColor: themeCol('--surface'), borderWidth: 2, borderRadius: 3 },
      emphasis: { itemStyle: { borderColor: themeCol('--strong'), borderWidth: 2 } },
    }],
  });
}

function switchTab(name) {
  state.activeTab = name;
  document.querySelectorAll('.tab-btn').forEach(b => {
    b.classList.toggle('active', b.dataset.tab === name);
    b.setAttribute('aria-selected', b.dataset.tab === name);
  });
  document.querySelectorAll('.tab-panel').forEach(p => {
    p.classList.toggle('active', p.dataset.tab === name);
  });
  setTimeout(() => {
    if (name === 'sankey') {
      if (state.charts.sankey) state.charts.sankey.resize();
      renderSankey();
    } else if (name === 'matrix') {
      if (state.charts.matrix) state.charts.matrix.resize();
      renderMatrix();
    }
  }, 30);
}

function renderAll() {
  updateSummary();
  renderCrossfilter();
  renderCategories();
  if (state.activeTab === 'sankey') renderSankey();
  if (state.activeTab === 'matrix') renderMatrix();
}

function tickClock() {
  const d = new Date();
  $('clock').textContent = d.toLocaleTimeString('en-GB');
}

function init() {
  document.querySelectorAll('.preset-btn').forEach(b => {
    b.addEventListener('click', () => setPreset(b.dataset.preset));
  });
  $('refresh-btn').addEventListener('click', loadStats);
  $('hide-empty').addEventListener('change', e => {
    state.hideEmpty = e.target.checked;
    renderAll();
  });
  $('top-n').addEventListener('change', e => {
    const v = e.target.value;
    state.topN = (v === 'all') ? Infinity : parseInt(v, 10);
    document.querySelectorAll('.top-n-label').forEach(el => el.textContent = topNLabel());
    renderAll();
  });
  $('reset-btn').addEventListener('click', resetSelection);
  document.addEventListener('click', e => {
    if (!e.target.closest('[data-show-all]')) return;
    $('hide-empty').checked = false;
    state.hideEmpty = false;
    renderAll();
  });

  // Moderne Colorwheels (Sankey + Crossfilter-Balken), live + persistent.
  const cwPresetWrap = $('cw-presets');
  CW_PRESETS.forEach(hex => {
    const b = document.createElement('button');
    b.type = 'button'; b.className = 'cw-preset';
    b.style.background = hex; b.title = hex; b.dataset.hex = hex;
    cwPresetWrap.appendChild(b);
  });
  document.querySelectorAll('.cw-swatch').forEach(btn => {
    btn.addEventListener('click', (e) => {
      e.stopPropagation();
      if (CW.field === btn.dataset.field) { cwClose(); return; }
      cwOpen(btn.dataset.field, btn);
    });
  });
  const wheel = $('cw-wheel');
  let cwDragging = false;
  wheel.addEventListener('pointerdown', (e) => { cwDragging = true; wheel.setPointerCapture(e.pointerId); cwPick(e); });
  wheel.addEventListener('pointermove', (e) => { if (cwDragging) cwPick(e); });
  wheel.addEventListener('pointerup',   () => { cwDragging = false; });
  $('cw-bri').addEventListener('input', (e) => { CW.v = (+e.target.value)/100; cwDrawWheel(); cwSync(true); });
  $('cw-hex').addEventListener('input', (e) => { cwSetHsvFromHex(e.target.value); });
  cwPresetWrap.addEventListener('click', (e) => {
    const p = e.target.closest('.cw-preset'); if (!p) return;
    cwSetHsvFromHex(p.dataset.hex);
  });
  // Clicking outside the popover or swatch closes the wheel.
  document.addEventListener('click', (e) => {
    if (!CW.field) return;
    if (e.target.closest('.cw-pop') || e.target.closest('.cw-swatch')) return;
    cwClose();
  });
  $('color-reset').addEventListener('click', () => {
    state.colors = Object.assign({}, DEFAULT_COLORS);
    saveColors();
    applyColors();
    if (CW.field) cwOpen(CW.field, document.querySelector('.cw-swatch[data-field="' + CW.field + '"]'));
    if (state.activeTab === 'sankey') renderSankey();
  });
  applyColors();

  document.querySelectorAll('.tab-btn').forEach(b => {
    b.addEventListener('click', () => switchTab(b.dataset.tab));
  });

  $('panel-crossfilter').addEventListener('click', e => {
    const row = e.target.closest('.cf-row');
    if (!row) return;
    toggleSelect(row.dataset.field, row.dataset.name);
  });

  $('panel-categories').addEventListener('click', e => {
    const prow = e.target.closest('.cat-prow');
    if (prow) { toggleSelect('project', prow.dataset.name); return; }
    const head = e.target.closest('.cat-pool-head');
    if (head) toggleCategory(head.dataset.cat);
  });
  $('cat-reset-btn').addEventListener('click', resetSelection);

  $('matrix-row').addEventListener('change', e => {
    state.matrixRow = e.target.value;
    renderMatrix();
  });
  $('matrix-col').addEventListener('change', e => {
    state.matrixCol = e.target.value;
    renderMatrix();
  });

  window.addEventListener('resize', () => {
    if (state.charts.sankey) state.charts.sankey.resize();
    if (state.charts.matrix) state.charts.matrix.resize();
  });

  // Rebuild charts with the new theme colors after a light/dark switch.
  window.addEventListener('wt-theme', () => {
    if (state.activeTab === 'sankey') renderSankey();
    if (state.activeTab === 'matrix') renderMatrix();
  });

  tickClock();
  setInterval(tickClock, 1000);

  // Load pool colors and aliases before the first render.
  loadCatPool().finally(() => setPreset('7d'));
}

init();
</script>
</body>
</html>"""


SCREENSHOTS_HTML = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>WorkTracker Screenshots</title>
<style>

.grid {
  display: grid; gap: 14px;
  grid-template-columns: repeat(auto-fill, minmax(320px, 1fr));
}
.meta { padding: 10px 12px 12px; }
.meta-row1 {
  display: flex; justify-content: space-between; align-items: baseline;
  gap: 8px; margin-bottom: 4px;
}

/* Lightbox */
.lightbox {
  position: fixed; inset: 0; background: rgba(0,0,0,0.92);
  display: none; align-items: center; justify-content: center;
  padding: 20px; z-index: 100; cursor: zoom-out;
}
.lightbox.active { display: flex; }
.lightbox img {
  max-width: 100%; max-height: 100%; object-fit: contain;
  border-radius: 4px; box-shadow: 0 0 40px rgba(0,0,0,0.6);
}
.lightbox-info {
  position: absolute; bottom: 20px; left: 20px; right: 20px;
  background: rgba(13,17,23,0.85); padding: 10px 16px; border-radius: 6px;
  color: var(--fg); font-size: 13px; max-width: 800px; margin: 0 auto;
  pointer-events: none;
}
.lightbox-info .lb-time { color: var(--cyan); font-weight: 600; }
.lightbox-info .lb-app { color: var(--fg2); margin-left: 10px; }
.lightbox-info .lb-topic { color: var(--fg); margin-top: 4px; }
.lightbox-info .lb-mot { color: var(--purple); font-style: italic; margin-top: 4px; }

/* Skip-rules modal with glass backdrop */
.skip-backdrop {
  position: fixed; inset: 0; z-index: 95;
  background: rgba(12,17,22,0.45);
  -webkit-backdrop-filter: blur(12px) saturate(130%);
  backdrop-filter: blur(12px) saturate(130%);
  display: flex; align-items: center; justify-content: center; padding: 24px;
  opacity: 0; pointer-events: none; transition: opacity .18s ease;
}
.skip-backdrop.active { opacity: 1; pointer-events: auto; }
.skip-modal {
  background: var(--surface);
  border: 1px solid var(--border); border-radius: 14px;
  width: min(680px, 100%); max-height: 86vh; overflow-y: auto;
  box-shadow: 0 24px 64px -16px rgba(0,0,0,.7);
  transform: translateY(10px) scale(.985); transition: transform .18s ease;
}
.skip-backdrop.active .skip-modal { transform: none; }
.skip-head {
  display: flex; align-items: center; justify-content: space-between;
  padding: 14px 18px; border-bottom: 1px solid var(--border);
  position: sticky; top: 0; background: var(--surface); z-index: 1;
  border-radius: 14px 14px 0 0;
}
.skip-head h2 { font-size: 16px; font-weight: 650; }
.skip-close {
  background: none; border: none; color: var(--fg2); cursor: pointer;
  font-size: 20px; line-height: 1; padding: 2px 8px; border-radius: 6px;
  font-family: inherit;
}
.skip-close:hover { background: var(--bg3); color: var(--fg); }
.skip-hint { color: var(--fg2); font-size: 13px; padding: 10px 18px 0; line-height: 1.5; }
.skip-hint code { color: var(--cyan); }
.skip-body { padding: 6px 18px 4px; }
.skip-field { padding: 12px 0; border-bottom: 1px solid var(--bg3); }
.skip-field:last-child { border-bottom: none; }
.skip-field .skip-label { font-size: 14px; color: var(--fg); font-weight: 600; }
.skip-field .skip-sub { color: var(--fg2); font-size: 13px; margin: 2px 0 8px; }
.skip-field textarea {
  width: 100%; min-height: 64px; resize: vertical;
  background: var(--bg); color: var(--fg);
  border: 1px solid var(--border); border-radius: 6px;
  padding: 7px 10px; font: 12px/1.5 inherit;
  outline: none; white-space: pre; overflow-x: auto;
}
.skip-field textarea:focus { border-color: var(--cyan); box-shadow: 0 0 0 1px var(--cyan); }
.skip-foot {
  display: flex; align-items: center; justify-content: space-between; gap: 12px;
  padding: 12px 18px 14px; border-top: 1px solid var(--border);
}
.skip-status { color: var(--fg2); font-size: 13px; min-height: 1em; }
.skip-status.ok { color: var(--green); }
.skip-status.err { color: var(--red); }

/* Screenshot Movie */
.movie-player[hidden] { display: none; }
.movie-player {
  position: fixed; inset: 0; z-index: 110;
  display: grid; place-items: center; padding: clamp(12px, 3vw, 40px);
  background: rgba(3,6,9,.9);
  -webkit-backdrop-filter: blur(18px) saturate(120%);
  backdrop-filter: blur(18px) saturate(120%);
}
.movie-shell {
  width: min(1420px, 100%); max-height: 100%;
  display: flex; flex-direction: column; overflow: hidden;
  background: var(--ground); border: 1px solid var(--line); border-radius: 18px;
  box-shadow: 0 32px 100px rgba(0,0,0,.72);
}
.movie-top {
  min-height: 58px; display: flex; align-items: center; gap: 16px;
  padding: 10px 14px 10px 18px; border-bottom: 1px solid var(--line);
}
.movie-heading { min-width: 0; display: flex; flex-direction: column; }
.movie-title {
  color: var(--white); font-size: 14px; line-height: 1.35;
  font-weight: 600; white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
}
.movie-top-meta {
  margin-left: auto; display: flex; align-items: center; gap: 8px;
  color: var(--fg2); font-size: 13px; white-space: nowrap;
}
.movie-badge {
  display: inline-flex; align-items: center; height: 25px; padding: 0 9px;
  border: 1px solid var(--line); border-radius: 999px; background: var(--sunken);
  color: var(--muted); font-size: 12px; font-weight: 700; letter-spacing: .6px;
}
.movie-icon-btn {
  width: 34px; height: 34px; flex: 0 0 auto;
  display: inline-grid; place-items: center; padding: 0;
  background: transparent; color: var(--fg2); border: 1px solid transparent;
  border-radius: 9px; cursor: pointer; transition: .15s ease;
}
.movie-icon-btn:hover {
  color: var(--white); background: var(--sunken); border-color: var(--line);
}
.movie-icon-btn svg { width: 16px; height: 16px; }
.movie-stage {
  position: relative; min-height: 0; flex: 1 1 auto;
  display: grid; place-items: center; overflow: hidden;
  background:
    radial-gradient(circle at 50% 40%, rgba(79,195,216,.08), transparent 52%),
    #020405;
  aspect-ratio: 16 / 9;
}
.movie-stage img {
  display: block; width: 100%; height: 100%;
  object-fit: contain; background: #000;
}
.movie-loading {
  position: absolute; inset: 0; display: grid; place-items: center;
  background: rgba(2,4,5,.72); transition: opacity .15s ease;
}
.movie-loading[hidden] { display: none; }
.movie-loading-card {
  min-width: 220px; display: flex; flex-direction: column; align-items: center;
  gap: 12px; padding: 18px 22px; color: var(--text); font-size: 13px;
  background: rgba(13,19,25,.9); border: 1px solid var(--line); border-radius: 12px;
}
.movie-load-track {
  width: 100%; height: 3px; overflow: hidden; border-radius: 999px;
  background: var(--line);
}
.movie-load-bar {
  display: block; width: 100%; height: 100%; background: var(--acid);
  transform: scaleX(0); transform-origin: left; transition: transform .12s linear;
}
.movie-info {
  display: grid; grid-template-columns: minmax(170px, auto) minmax(0, 1fr);
  gap: 10px 22px; align-items: center;
  min-height: 56px; padding: 9px 18px; border-top: 1px solid var(--line);
  background: var(--surface);
}
.movie-frame-time { color: var(--cyan); font-size: 13px; font-weight: 700; }
.movie-frame-app {
  color: var(--muted); margin-left: 10px; font-size: 12px;
  
}
.movie-frame-topic {
  min-width: 0; color: var(--text); font-size: 13px;
  white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
}
.movie-controls {
  display: grid; grid-template-columns: auto minmax(120px, 1fr) auto;
  gap: 14px; align-items: center; padding: 12px 16px 14px;
  border-top: 1px solid var(--line); background: var(--surface);
}
.movie-buttons { display: flex; align-items: center; gap: 6px; }
.movie-play-btn {
  width: 42px; height: 42px; border: 0; border-radius: 50%;
  display: inline-grid; place-items: center; cursor: pointer;
  color: var(--on-acid); background: var(--acid);
  box-shadow: 0 0 0 5px rgba(212,245,0,.08);
  transition: transform .15s ease, background .15s ease;
}
.movie-play-btn:hover { transform: scale(1.04); background: color-mix(in srgb, var(--acid) 85%, white); }
.movie-play-btn svg { width: 18px; height: 18px; }
.movie-play-btn .pause-icon { display: none; }
.movie-play-btn.playing .play-icon { display: none; }
.movie-play-btn.playing .pause-icon { display: block; }
.movie-timeline { display: flex; flex-direction: column; gap: 7px; min-width: 0; }
.movie-scrubber {
  width: 100%; height: 4px; margin: 0; cursor: pointer;
  accent-color: var(--acid);
}
.movie-timeline-labels {
  display: flex; justify-content: space-between; gap: 10px;
  color: var(--faint); font-size: 12px; letter-spacing: .3px;
}
.movie-counter {
  min-width: 112px; color: var(--muted); font-size: 13px;
  text-align: right; font-variant-numeric: tabular-nums;
}
.movie-shortcuts { color: var(--faint); font-size: 12px; margin-left: 6px; }
.movie-shell:fullscreen { width: 100%; height: 100%; max-height: none; border: 0; border-radius: 0; }
.movie-shell:fullscreen .movie-stage { aspect-ratio: auto; }

@media (max-width: 760px) {
  .movie-player { padding: 0; }
  .movie-shell { height: 100%; max-height: none; border: 0; border-radius: 0; }
  .movie-stage { aspect-ratio: auto; min-height: 0; }
  .movie-top { min-height: 54px; padding-left: 14px; gap: 8px; }
  .movie-kicker { display: none; }
  .movie-title { font-size: 13px; }
  .movie-top-meta { gap: 3px; }
  .movie-top-meta .movie-icon-btn { width: 30px; height: 30px; }
  .movie-badge.frames-badge, .movie-shortcuts { display: none; }
  .movie-info { grid-template-columns: 1fr; gap: 2px; min-height: 62px; padding: 8px 14px; }
  .movie-controls { grid-template-columns: auto minmax(0, 1fr); gap: 10px; padding: 10px 12px 14px; }
  .movie-counter { grid-column: 2; min-width: 0; text-align: left; }
}
@media (max-width: 380px) {
  .grid { grid-template-columns: minmax(0, 1fr); }
}
.summary { font-variant-numeric: tabular-nums; }
.movie-trigger { background: var(--acid); border-color: var(--accent-line); color: var(--on-acid); font-weight: 600; }
.movie-trigger:hover:not(:disabled) { color: var(--on-acid); border-color: var(--accent-line); background: color-mix(in srgb, var(--acid) 85%, white); }
.movie-trigger svg { color: currentColor; fill: currentColor; }
.movie-trigger:disabled { opacity: .4; cursor: not-allowed; }
.card { padding: 0; overflow: hidden; display: flex; flex-direction: column; transition: border-color .15s; }
.card:hover { border-color: var(--muted); }
.thumb { display: block; width: 100%; aspect-ratio: 16 / 9; object-fit: cover; background: var(--sunken); cursor: zoom-in; transition: filter .2s; }
.card:hover .thumb { filter: brightness(1.08); }
.time { color: var(--strong); font-weight: 600; font-variant-numeric: tabular-nums; }
.app { color: var(--muted); font-size: 13px; max-width: 60%; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.topic, .motivation { display: -webkit-box; -webkit-box-orient: vertical; -webkit-line-clamp: 2; overflow: hidden; }
.motivation { -webkit-line-clamp: 4; color: var(--muted); font-size: 13px; margin-top: 4px; }
.no-session { color: var(--faint); font-size: 13px; }
/* Image viewers stay dark in both themes. */
.lightbox, .movie-player { color-scheme: dark; color: var(--text); }
.lightbox.active { animation: viewer-in .2s ease-out; }
.movie-player:not([hidden]) { animation: viewer-in .2s ease-out; }
@keyframes viewer-in { from { opacity: 0; } }
</style>
</head>
<body>
@@NAV:screenshots@@

<div id="grid" class="grid"></div>
<div id="empty" class="empty" style="display:none">No screenshots for this date.</div>

<div id="lightbox" class="lightbox">
  <img id="lightbox-img" alt="">
  <div class="lightbox-info" id="lightbox-info"></div>
</div>

<div id="movie-player" class="movie-player" hidden>
  <section id="movie-shell" class="movie-shell" role="dialog" aria-modal="true" aria-labelledby="movie-title">
    <header class="movie-top">
      <div class="movie-heading">
        <h2 class="movie-title" id="movie-title">Screenshot Movie</h2>
      </div>
      <div class="movie-top-meta">
        <span class="movie-badge frames-badge" id="movie-frames-badge">0 frames</span>
        <span class="movie-badge">25 FPS</span>
        <button class="movie-icon-btn" id="movie-fullscreen" type="button" title="Full screen" aria-label="Full screen">
          <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M8 3H5a2 2 0 0 0-2 2v3"/><path d="M16 3h3a2 2 0 0 1 2 2v3"/><path d="M8 21H5a2 2 0 0 1-2-2v-3"/><path d="M16 21h3a2 2 0 0 0 2-2v-3"/></svg>
        </button>
        <button class="movie-icon-btn" id="movie-close" type="button" title="Close" aria-label="Close Screenshot Movie">
          <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><line x1="18" y1="6" x2="6" y2="18"/><line x1="6" y1="6" x2="18" y2="18"/></svg>
        </button>
      </div>
    </header>
    <div class="movie-stage">
      <img id="movie-image" alt="">
      <div class="movie-loading" id="movie-loading">
        <div class="movie-loading-card">
          <div class="wt-spinner sm"></div>
          <span id="movie-loading-label" aria-live="polite">Preparing frames…</span>
          <span class="movie-load-track"><span class="movie-load-bar" id="movie-load-bar"></span></span>
        </div>
      </div>
    </div>
    <div class="movie-info">
      <div>
        <span class="movie-frame-time" id="movie-frame-time">—</span>
        <span class="movie-frame-app" id="movie-frame-app"></span>
      </div>
      <div class="movie-frame-topic" id="movie-frame-topic">—</div>
    </div>
    <div class="movie-controls">
      <div class="movie-buttons">
        <button class="movie-play-btn" id="movie-play" type="button" title="Play / pause" aria-label="Play">
          <svg class="play-icon" viewBox="0 0 24 24" fill="currentColor" aria-hidden="true"><polygon points="6 3 20 12 6 21 6 3"/></svg>
          <svg class="pause-icon" viewBox="0 0 24 24" fill="currentColor" aria-hidden="true"><rect x="5" y="4" width="5" height="16" rx="1"/><rect x="14" y="4" width="5" height="16" rx="1"/></svg>
        </button>
        <button class="movie-icon-btn" id="movie-restart" type="button" title="Restart" aria-label="Restart movie">
          <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polyline points="1 4 1 10 7 10"/><path d="M3.5 15a9 9 0 1 0 2.1-9.4L1 10"/></svg>
        </button>
      </div>
      <div class="movie-timeline">
        <input class="movie-scrubber" id="movie-scrubber" type="range" min="0" max="0" value="0" step="1" aria-label="Movie timeline">
        <div class="movie-timeline-labels">
          <span id="movie-elapsed">00:00.0</span>
          <span id="movie-duration">00:00.0</span>
        </div>
      </div>
      <div class="movie-counter">
        <span id="movie-counter">Frame 0 / 0</span>
        <span class="movie-shortcuts">Space, ← →, F</span>
      </div>
    </div>
  </section>
</div>

<div id="skip-modal" class="skip-backdrop">
  <div class="skip-modal" role="dialog" aria-modal="true" aria-labelledby="skip-title">
    <div class="skip-head">
      <h2 id="skip-title">Screenshot skip rules</h2>
      <button class="skip-close" id="skip-close" type="button" title="Close">&times;</button>
    </div>
    <div class="skip-hint">
      While a rule matches, no screenshot is captured. Blocks are recorded in
      <code>logs/screenshot-skips.log</code>. Enter one item per line; changes are saved
      when the field loses focus and become active after “Restart Collector”.
    </div>
    <div class="skip-body" id="skip-body"></div>
    <div class="skip-foot">
      <span class="skip-status" id="skip-status"></span>
      <button class="btn primary" id="skip-restart" type="button">
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" width="13" height="13"><polyline points="23 4 23 10 17 10"/><polyline points="1 20 1 14 7 14"/><path d="M3.51 9a9 9 0 0 1 14.85-3.36L23 10M1 14l4.64 4.36A9 9 0 0 0 20.49 15"/></svg>
        Restart Collector</button>
    </div>
  </div>
</div>
<div id="toast" class="toast"></div>

<script>
const $ = sel => document.querySelector(sel);
const grid = $('#grid');
const empty = $('#empty');
const summary = $('#summary');
const lightbox = $('#lightbox');
const lightboxImg = $('#lightbox-img');
const lightboxInfo = $('#lightbox-info');
const moviePlayer = $('#movie-player');
const movieShell = $('#movie-shell');
const movieImage = $('#movie-image');
const movieLoading = $('#movie-loading');
const movieLoadingLabel = $('#movie-loading-label');
const movieLoadBar = $('#movie-load-bar');
const moviePlay = $('#movie-play');
const movieScrubber = $('#movie-scrubber');
const movieTrigger = $('#movie-trigger');
const MOVIE_FPS = 25;
const MOVIE_FRAME_MS = 1000 / MOVIE_FPS;
const MOVIE_INITIAL_BUFFER = 20;
const MOVIE_PRELOAD_AHEAD = 50;
const MOVIE_KEEP_BEHIND = 10;
let currentItems = [];
const movieState = {
  frames: [], index: 0, playing: false, buffering: false,
  raf: 0, anchorIndex: 0, anchorTime: 0, generation: 0,
  cache: new Map(), pending: new Map(),
};

function fmtTime(iso) {
  if (!iso) return '';
  try {
    const d = new Date(iso);
    return d.toLocaleTimeString('en-US', { hour: '2-digit', minute: '2-digit', second: '2-digit' });
  } catch (e) { return iso; }
}

function escapeHtml(s) {
  if (s == null) return '';
  return String(s)
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#039;');
}

function fmtMovieClock(seconds) {
  const safe = Math.max(0, seconds || 0);
  const minutes = Math.floor(safe / 60);
  const secs = safe - minutes * 60;
  return `${String(minutes).padStart(2, '0')}:${secs.toFixed(1).padStart(4, '0')}`;
}

function setMovieLoading(show, label, progress) {
  movieLoading.hidden = !show;
  if (label) movieLoadingLabel.textContent = label;
  const value = Math.max(0, Math.min(1, progress || 0));
  movieLoadBar.style.transform = `scaleX(${value})`;
}

function setMoviePlaying(playing) {
  movieState.playing = playing;
  moviePlay.classList.toggle('playing', playing);
  moviePlay.setAttribute('aria-label', playing ? 'Pause' : 'Play');
  if (!playing && movieState.raf) {
    cancelAnimationFrame(movieState.raf);
    movieState.raf = 0;
  }
}

function loadMovieFrame(index) {
  if (movieState.cache.has(index)) return Promise.resolve(movieState.cache.get(index));
  if (movieState.pending.has(index)) return movieState.pending.get(index).promise;
  const frame = movieState.frames[index];
  if (!frame) return Promise.reject(new Error('Frame outside movie'));
  const generation = movieState.generation;
  let image;
  const promise = new Promise((resolve, reject) => {
    image = new Image();
    image.decoding = 'async';
    image.onload = async () => {
      try { await image.decode(); } catch (_) {}
      movieState.pending.delete(index);
      if (generation === movieState.generation) movieState.cache.set(index, image);
      resolve(image);
    };
    image.onerror = () => {
      movieState.pending.delete(index);
      reject(new Error(`Could not load frame ${index + 1}`));
    };
    image.src = frame.url;
  });
  movieState.pending.set(index, {promise, image});
  return promise;
}

function warmMovieFrames(index) {
  const end = Math.min(movieState.frames.length - 1, index + MOVIE_PRELOAD_AHEAD);
  for (let i = index; i <= end; i++) loadMovieFrame(i).catch(() => {});
  for (const [cachedIndex, image] of movieState.cache) {
    if (cachedIndex < index - MOVIE_KEEP_BEHIND || cachedIndex > end + 5) {
      image.src = '';
      movieState.cache.delete(cachedIndex);
    }
  }
}

function updateMovieDetails(index) {
  const frame = movieState.frames[index];
  if (!frame) return;
  $('#movie-frame-time').textContent = fmtTime(frame.ts) || frame.filename;
  $('#movie-frame-app').textContent = frame.session_app || '';
  $('#movie-frame-topic').textContent =
    frame.session_topic || frame.session_project || '(not aggregated into a session)';
  movieScrubber.value = String(index);
  $('#movie-counter').textContent = `Frame ${index + 1} / ${movieState.frames.length}`;
  $('#movie-elapsed').textContent = fmtMovieClock(index / MOVIE_FPS);
}

async function showMovieFrame(index, showBuffering) {
  if (!movieState.frames.length) return;
  const target = Math.max(0, Math.min(movieState.frames.length - 1, Number(index) || 0));
  const generation = movieState.generation;
  if (!movieState.cache.has(target) && showBuffering) {
    movieState.buffering = true;
    setMovieLoading(true, `Buffering frame ${target + 1}…`, .18);
  }
  try {
    const image = await loadMovieFrame(target);
    if (generation !== movieState.generation || moviePlayer.hidden) return;
    movieState.index = target;
    movieImage.src = image.src;
    movieImage.alt = movieState.frames[target].filename || `Screenshot frame ${target + 1}`;
    updateMovieDetails(target);
    warmMovieFrames(target);
    movieState.buffering = false;
    setMovieLoading(false);
  } catch (error) {
    if (generation !== movieState.generation) return;
    setMoviePlaying(false);
    setMovieLoading(true, error.message, 0);
  }
}

function movieTick(now) {
  if (!movieState.playing || movieState.buffering || moviePlayer.hidden) return;
  const last = movieState.frames.length - 1;
  const target = Math.min(last,
    movieState.anchorIndex + Math.floor((now - movieState.anchorTime) / MOVIE_FRAME_MS));
  if (target > movieState.index) {
    if (!movieState.cache.has(target)) {
      movieState.buffering = true;
      setMovieLoading(true, `Buffering frame ${target + 1}…`, .35);
      loadMovieFrame(target).then(() => {
        if (!movieState.playing || moviePlayer.hidden) return;
        showMovieFrame(target, false).then(() => {
          movieState.anchorIndex = target;
          movieState.anchorTime = performance.now();
          movieState.raf = requestAnimationFrame(movieTick);
        });
      }).catch(error => {
        setMoviePlaying(false);
        setMovieLoading(true, error.message, 0);
      });
      return;
    }
    const image = movieState.cache.get(target);
    movieState.index = target;
    movieImage.src = image.src;
    movieImage.alt = movieState.frames[target].filename || `Screenshot frame ${target + 1}`;
    updateMovieDetails(target);
    if (target % 8 === 0) warmMovieFrames(target);
  }
  if (target >= last) {
    setMoviePlaying(false);
    return;
  }
  movieState.raf = requestAnimationFrame(movieTick);
}

function playMovie() {
  if (!movieState.frames.length || movieState.buffering) return;
  if (movieState.index >= movieState.frames.length - 1) {
    showMovieFrame(0, true).then(playMovie);
    return;
  }
  setMoviePlaying(true);
  movieState.anchorIndex = movieState.index;
  movieState.anchorTime = performance.now();
  warmMovieFrames(movieState.index);
  movieState.raf = requestAnimationFrame(movieTick);
}

function pauseMovie() {
  setMoviePlaying(false);
}

function toggleMovie() {
  if (movieState.playing) pauseMovie();
  else playMovie();
}

async function openMovie() {
  if (!currentItems.length) return;
  lightbox.classList.remove('active');
  movieState.generation++;
  movieState.frames = currentItems.slice().sort((a, b) =>
    String(a.ts || a.filename).localeCompare(String(b.ts || b.filename)));
  movieState.index = 0;
  movieState.cache.clear();
  movieState.pending.clear();
  movieState.buffering = true;
  setMoviePlaying(false);
  moviePlayer.hidden = false;
  document.body.style.overflow = 'hidden';
  $('#movie-title').textContent = `Screenshot Movie · ${fmtDateLabel(selected)}`;
  $('#movie-frames-badge').textContent = `${movieState.frames.length} frames`;
  movieScrubber.max = String(Math.max(0, movieState.frames.length - 1));
  movieScrubber.value = '0';
  $('#movie-duration').textContent =
    fmtMovieClock(Math.max(0, movieState.frames.length - 1) / MOVIE_FPS);
  updateMovieDetails(0);
  setMovieLoading(true, 'Preparing playback…', 0);

  const generation = movieState.generation;
  const bufferSize = Math.min(MOVIE_INITIAL_BUFFER, movieState.frames.length);
  let loaded = 0;
  const initial = Array.from({length: bufferSize}, (_, index) =>
    loadMovieFrame(index).then(() => {
      loaded++;
      if (generation === movieState.generation) {
        setMovieLoading(true, `Preparing ${loaded} / ${bufferSize} frames…`, loaded / bufferSize);
      }
    }));
  try {
    await Promise.all(initial);
    if (generation !== movieState.generation || moviePlayer.hidden) return;
    movieState.buffering = false;
    await showMovieFrame(0, false);
    moviePlay.focus();
    playMovie();
  } catch (error) {
    if (generation === movieState.generation) {
      movieState.buffering = false;
      setMovieLoading(true, error.message, 0);
    }
  }
}

function closeMovie() {
  if (moviePlayer.hidden) return;
  setMoviePlaying(false);
  movieState.generation++;
  movieState.buffering = false;
  for (const image of movieState.cache.values()) image.src = '';
  for (const entry of movieState.pending.values()) entry.image.src = '';
  movieState.cache.clear();
  movieState.pending.clear();
  movieImage.removeAttribute('src');
  moviePlayer.hidden = true;
  document.body.style.overflow = '';
  if (document.fullscreenElement) document.exitFullscreen().catch(() => {});
  movieTrigger.focus();
}

function renderItems(items) {
  grid.innerHTML = '';
  if (!items.length) {
    empty.style.display = 'block';
    return;
  }
  empty.style.display = 'none';
  for (const it of items) {
    const card = document.createElement('div');
    card.className = 'card';
    const time = fmtTime(it.ts);
    const app = it.session_app || '';
    const topic = it.session_topic || '';
    const motivation = it.session_motivation || '';
    const hasSession = !!(app || topic);
    const motivationHtml = hasSession
      ? (motivation
          ? `<div class="motivation">${escapeHtml(motivation)}</div>`
          : `<div class="motivation empty-msg">(no description yet)</div>`)
      : `<div class="no-session">(not aggregated into a session)</div>`;

    card.innerHTML = `
      <img class="thumb" loading="lazy" src="${it.url}" alt="${escapeHtml(it.filename)}">
      <div class="meta">
        <div class="meta-row1">
          <span class="time">${time}</span>
          <span class="app">${escapeHtml(app)}</span>
        </div>
        ${topic ? `<div class="topic">${escapeHtml(topic)}</div>` : ''}
        ${motivationHtml}
      </div>
    `;
    card.querySelector('.thumb').addEventListener('click', () => openLightbox(it));
    grid.appendChild(card);
  }
}

function openLightbox(it) {
  lightboxImg.src = it.url;
  const time = fmtTime(it.ts);
  const app = escapeHtml(it.session_app || '');
  const topic = escapeHtml(it.session_topic || '');
  const motivation = escapeHtml(it.session_motivation || '');
  lightboxInfo.innerHTML = `
    <span class="lb-time">${time}</span>
    ${app ? `<span class="lb-app">${app}</span>` : ''}
    ${topic ? `<div class="lb-topic">${topic}</div>` : ''}
    ${motivation ? `<div class="lb-mot">${motivation}</div>` : ''}
  `;
  lightbox.classList.add('active');
}

movieTrigger.addEventListener('click', openMovie);
$('#movie-close').addEventListener('click', closeMovie);
moviePlay.addEventListener('click', toggleMovie);
$('#movie-restart').addEventListener('click', () => {
  pauseMovie();
  showMovieFrame(0, true);
});
$('#movie-fullscreen').addEventListener('click', () => {
  if (document.fullscreenElement) document.exitFullscreen().catch(() => {});
  else movieShell.requestFullscreen().catch(() => {});
});
movieScrubber.addEventListener('input', e => {
  pauseMovie();
  showMovieFrame(Number(e.target.value), true);
});

lightbox.addEventListener('click', () => lightbox.classList.remove('active'));
document.addEventListener('keydown', e => {
  if (e.key === 'Escape') {
    if (!moviePlayer.hidden) {
      closeMovie();
      return;
    }
    lightbox.classList.remove('active');
    closeSkipModal();
  }
  if (moviePlayer.hidden) return;
  if (e.key === ' ' || e.code === 'Space') {
    e.preventDefault();
    toggleMovie();
  } else if (e.key === 'ArrowLeft') {
    e.preventDefault();
    pauseMovie();
    showMovieFrame(movieState.index - 1, true);
  } else if (e.key === 'ArrowRight') {
    e.preventDefault();
    pauseMovie();
    showMovieFrame(movieState.index + 1, true);
  } else if (e.key.toLowerCase() === 'f') {
    e.preventDefault();
    if (document.fullscreenElement) document.exitFullscreen().catch(() => {});
    else movieShell.requestFullscreen().catch(() => {});
  }
});

// ── Skip-rules modal: edits screenshot.skip_* lists through /api/config ──
const SKIP_FIELDS = [
  { path: 'collector.screenshot.skip_bundle_ids', label: 'skip_bundle_ids',
    sub: 'Bundle IDs — no screenshot while this app is in the foreground',
    ph: 'com.1password.1password' },
  { path: 'collector.skip_urls', label: 'skip_urls',
    sub: 'Glob patterns matched against the active browser URL (wildcards required, e.g. *youtube.com*)',
    ph: '*youtube.com*' },
  { path: 'collector.skip_projects', label: 'skip_projects',
    sub: 'Project names from project_patterns.yaml (exact match)',
    ph: 'Private' },
  { path: 'collector.skip_categories', label: 'skip_categories',
    sub: 'Category names (exact match, e.g. Social Media)',
    ph: 'Social Media' },
];

const skipModal = $('#skip-modal');
const skipBody = $('#skip-body');
const skipStatus = $('#skip-status');
let skipLoaded = false;

let toastTimer = null;
function toast(msg, kind) {
  const t = $('#toast');
  t.textContent = msg;
  t.className = 'toast show ' + (kind || '');
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { t.className = 'toast ' + (kind || ''); }, 2400);
}

async function postJSON(url, body) {
  const r = await fetch(url, {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify(body || {}),
  });
  let j = null;
  try { j = await r.json(); } catch (_) {}
  if (!r.ok || (j && j.ok === false)) throw new Error((j && j.error) || r.statusText);
  return j;
}

function cfgGet(obj, path) {
  let cur = obj;
  for (const p of path.split('.')) {
    if (!cur || typeof cur !== 'object') return undefined;
    cur = cur[p];
  }
  return cur;
}

function setSkipStatus(msg, kind) {
  skipStatus.textContent = msg;
  skipStatus.className = 'skip-status ' + (kind || '');
}

async function loadSkipFields() {
  skipBody.innerHTML = '<div class="wt-loading"><div class="wt-spinner"></div><span class="wt-load-label">Loading configuration…</span></div>';
  let data;
  try {
    const r = await fetch('/api/config');
    data = await r.json();
  } catch (e) {
    skipBody.innerHTML = '<div class="skip-sub" style="color:var(--red);padding:12px 0">Error loading: ' + escapeHtml(e.message) + '</div>';
    return;
  }
  skipBody.innerHTML = '';
  for (const f of SKIP_FIELDS) {
    const userV = cfgGet(data.user, f.path);
    const defV = cfgGet(data.default, f.path);
    const current = Array.isArray(userV) ? userV : (Array.isArray(defV) ? defV : []);

    const field = document.createElement('div');
    field.className = 'skip-field';
    field.innerHTML = '<div class="skip-label">' + escapeHtml(f.label) + '</div>'
      + '<div class="skip-sub">' + escapeHtml(f.sub) + '</div>';
    const ta = document.createElement('textarea');
    ta.placeholder = f.ph;
    ta.spellcheck = false;
    ta.value = current.join('\n');
    let lastSaved = ta.value;
    ta.addEventListener('blur', async () => {
      if (ta.value === lastSaved) return;
      const arr = ta.value.split('\n').map(s => s.trim()).filter(s => s);
      setSkipStatus('saving…', '');
      try {
        await postJSON('/api/config', { path: f.path, value: arr });
        lastSaved = ta.value;
        setSkipStatus('saved · ' + f.label + ' — active after Restart Collector', 'ok');
        toast('saved · ' + f.path, 'ok');
      } catch (e) {
        setSkipStatus('Error: ' + e.message, 'err');
        toast('Error: ' + e.message, 'err');
      }
    });
    field.appendChild(ta);
    skipBody.appendChild(field);
  }
  skipLoaded = true;
}

function openSkipModal() {
  skipModal.classList.add('active');
  setSkipStatus('', '');
  if (!skipLoaded) loadSkipFields();
}

function closeSkipModal() {
  // Blurring a focused text field still triggers its save handler.
  if (document.activeElement && skipModal.contains(document.activeElement)) {
    document.activeElement.blur();
  }
  skipModal.classList.remove('active');
}

$('#skip-btn').addEventListener('click', openSkipModal);
$('#skip-close').addEventListener('click', closeSkipModal);
skipModal.addEventListener('click', e => { if (e.target === skipModal) closeSkipModal(); });

$('#skip-restart').addEventListener('click', async e => {
  const btn = e.currentTarget;
  btn.disabled = true;
  setSkipStatus('Restarting collector…', '');
  try {
    await postJSON('/api/config/restart/collector', {});
    setSkipStatus('Collector restarted — rules are active', 'ok');
    toast('Collector restarted', 'ok');
  } catch (err) {
    setSkipStatus('Restart failed: ' + err.message, 'err');
    toast('Restart failed: ' + err.message, 'err');
  } finally {
    btn.disabled = false;
  }
});

async function loadDate(date) {
  closeMovie();
  selected = date;
  currentItems = [];
  movieTrigger.disabled = true;
  $('#dp-label').textContent = fmtDateLabel(date);
  renderCalendar();
  grid.innerHTML = '<div class="wt-loading" style="grid-column:1/-1"><div class="wt-spinner"></div><span class="wt-load-label">Loading screenshots…</span></div>';
  empty.style.display = 'none';
  try {
    const res = await fetch(`/api/screenshots/${date}`);
    const data = await res.json();
    currentItems = data.items || [];
    renderItems(currentItems);
    summary.textContent = `${currentItems.length} Screenshots`;
    movieTrigger.disabled = !currentItems.length;
  } catch (e) {
    grid.innerHTML = '';
    empty.textContent = 'Error loading: ' + e.message;
    empty.style.display = 'block';
  }
}

// ── Datepicker (only days with screenshots are clickable) ──
const MONTHS = ['January','February','March','April','May','June','July',
                'August','September','October','November','December'];
let available = new Set();   // 'YYYY-MM-DD'
let selected = null;
let viewY, viewM;            // month currently shown in the popover

function fmtDateLabel(d) {
  const [y, m, dd] = d.split('-');
  return `${dd}.${m}.${y}`;
}

function renderCalendar() {
  $('#dp-title').textContent = `${MONTHS[viewM]} ${viewY}`;
  const first = new Date(viewY, viewM, 1);
  const offset = (first.getDay() + 6) % 7;      // Monday-first
  const daysInMonth = new Date(viewY, viewM + 1, 0).getDate();
  let cells = '';
  for (let i = 0; i < offset; i++) cells += '<div class="dp-day dp-empty"></div>';
  const tn = new Date();
  const todayIso = `${tn.getFullYear()}-${String(tn.getMonth()+1).padStart(2,'0')}-${String(tn.getDate()).padStart(2,'0')}`;
  for (let day = 1; day <= daysInMonth; day++) {
    const iso = `${viewY}-${String(viewM+1).padStart(2,'0')}-${String(day).padStart(2,'0')}`;
    const has = available.has(iso);
    const sel = iso === selected;
    const cls = 'dp-day' + (has ? ' has' : ' muted') + (sel ? ' sel' : '')
      + (iso === todayIso ? ' today' : '');
    cells += `<div class="${cls}"${has ? ` data-d="${iso}"` : ''}>${day}</div>`;
  }
  const gridEl = $('#dp-grid');
  gridEl.innerHTML = cells;
  gridEl.querySelectorAll('.dp-day.has').forEach(el =>
    el.addEventListener('click', () => {
      $('#dp-pop').hidden = true;
      loadDate(el.dataset.d);
    })
  );
  // Disable nav buttons beyond the available range
  const minIso = available.size ? [...available].sort()[0] : null;
  const maxIso = available.size ? [...available].sort().slice(-1)[0] : null;
  $('#dp-prev').disabled = minIso ? (viewY*12+viewM) <= (+minIso.slice(0,4)*12 + (+minIso.slice(5,7)-1)) : true;
  $('#dp-next').disabled = maxIso ? (viewY*12+viewM) >= (+maxIso.slice(0,4)*12 + (+maxIso.slice(5,7)-1)) : true;
}

function shiftMonth(delta) {
  viewM += delta;
  if (viewM < 0) { viewM = 11; viewY--; }
  else if (viewM > 11) { viewM = 0; viewY++; }
  renderCalendar();
}

$('#dp-trigger').addEventListener('click', (e) => {
  e.stopPropagation();
  const pop = $('#dp-pop');
  if (pop.hidden && selected) {
    viewY = +selected.slice(0,4); viewM = +selected.slice(5,7) - 1;
    renderCalendar();
  }
  pop.hidden = !pop.hidden;
});
$('#dp-prev').addEventListener('click', (e) => { e.stopPropagation(); shiftMonth(-1); });
$('#dp-next').addEventListener('click', (e) => { e.stopPropagation(); shiftMonth(1); });
$('#dp-pop').addEventListener('click', (e) => e.stopPropagation());
document.addEventListener('click', () => { $('#dp-pop').hidden = true; });

async function init() {
  try {
    const res = await fetch('/api/screenshots/dates');
    const dates = await res.json();
    if (!dates.length) {
      summary.textContent = 'No screenshots captured yet.';
      empty.style.display = 'block';
      $('#dp-trigger').disabled = true;
      movieTrigger.disabled = true;
      return;
    }
    available = new Set(dates);
    const latest = [...dates].sort().slice(-1)[0];
    viewY = +latest.slice(0,4); viewM = +latest.slice(5,7) - 1;
    loadDate(latest);
  } catch (e) {
    summary.textContent = 'Error: ' + e.message;
  }
}

init();
</script>
</body>
</html>"""


# ═══════════════════════════════════════════════════════════════════════════
# Config editor — `wt config` opens /config (label/value editor)
# ═══════════════════════════════════════════════════════════════════════════

AGG_LABELS = (
    "com.peab.worktracker.aggregator.daily",
    "com.peab.worktracker.aggregator.weekly",
    "com.peab.worktracker.aggregator.monthly",
)
# Keys that may not be written via the config editor API.
READONLY_CONFIG_PATHS = frozenset({"author", "version"})
COL_LABEL = "com.peab.worktracker.collector"
LAUNCH_AGENTS = Path.home() / "Library" / "LaunchAgents"


def _cfg_get(d, path):
    for p in path.split("."):
        if not isinstance(d, dict) or p not in d:
            return None
        d = d[p]
    return d


def _cfg_set(d, path, value):
    parts = path.split(".")
    for p in parts[:-1]:
        nxt = d.get(p)
        if not isinstance(nxt, dict):
            nxt = {}
            d[p] = nxt
        d = nxt
    d[parts[-1]] = value


def _cfg_coerce(value, default):
    """Coerce an incoming JSON value to the type suggested by the default."""
    if default is None:
        return value
    if isinstance(default, bool):
        if isinstance(value, bool):
            return value
        if isinstance(value, str):
            return value.strip().lower() in ("1", "true", "yes", "on")
        return bool(value)
    if isinstance(default, int) and not isinstance(default, bool):
        if isinstance(value, bool):
            return int(value)
        if isinstance(value, (int, float)):
            return int(value)
        s = str(value).strip()
        return int(s) if s else 0
    if isinstance(default, float):
        if isinstance(value, (int, float)):
            return float(value)
        s = str(value).strip()
        return float(s) if s else 0.0
    if isinstance(default, list):
        if isinstance(value, list):
            return value
        if isinstance(value, str):
            return [ln.strip() for ln in value.splitlines() if ln.strip()]
        return list(value) if value is not None else []
    if isinstance(default, dict):
        if isinstance(value, dict):
            return value
        raise ValueError("dict expected")
    # string default
    if value is None:
        return ""
    return str(value)


def _cfg_write_atomic(data: dict) -> None:
    _ensure_user_config()
    tmp = CONFIG_FILE.with_suffix(CONFIG_FILE.suffix + ".tmp")
    tmp.write_text(yaml.safe_dump(data, sort_keys=False, allow_unicode=True))
    os.replace(tmp, CONFIG_FILE)


def _cfg_load_pair():
    """Return (default_cfg, user_cfg). Bootstraps user file if missing."""
    _ensure_user_config()
    try:
        default = yaml.safe_load(CONFIG_DEFAULT_FILE.read_text()) or {}
    except Exception:
        default = {}
    try:
        user = yaml.safe_load(CONFIG_FILE.read_text()) or {}
    except Exception:
        user = {}
    return default, user


def _safe_path_under_home(p: str) -> Path | None:
    try:
        resolved = Path(p).expanduser().resolve()
    except Exception:
        return None
    home = Path.home().resolve()
    try:
        resolved.relative_to(home)
    except ValueError:
        return None
    return resolved


@app.route("/api/config", methods=["GET"])
def api_config_get():
    default, user = _cfg_load_pair()
    return jsonify({
        "default": default,
        "user": user,
        "config_path": str(CONFIG_FILE),
        "config_default_path": str(CONFIG_DEFAULT_FILE),
    })


@app.route("/api/config/open-file", methods=["POST"])
def api_config_open_file():
    """Open config.yaml or config.default.yaml in the default editor."""
    body = request.get_json(silent=True) or {}
    which = body.get("which")
    if which == "user":
        _ensure_user_config()
        path = CONFIG_FILE
    elif which == "default":
        path = CONFIG_DEFAULT_FILE
    else:
        return jsonify({"ok": False, "error": "which must be 'user' or 'default'"}), 400
    if not path.exists():
        return jsonify({"ok": False, "error": f"does not exist: {path}"}), 404
    subprocess.Popen(["open", str(path)])
    return jsonify({"ok": True, "path": str(path)})


@app.route("/api/config", methods=["POST"])
def api_config_set():
    body = request.get_json(silent=True) or {}
    updates = body.get("updates")
    if updates is None:
        if "path" not in body:
            return jsonify({"ok": False, "error": "missing 'path' or 'updates'"}), 400
        updates = [{"path": body["path"], "value": body.get("value")}]
    if not isinstance(updates, list):
        return jsonify({"ok": False, "error": "'updates' must be a list"}), 400

    default, user = _cfg_load_pair()
    try:
        for u in updates:
            path = u.get("path")
            if not isinstance(path, str) or not path:
                return jsonify({"ok": False, "error": "invalid path"}), 400
            if path in READONLY_CONFIG_PATHS:
                return jsonify({"ok": False, "error": f"'{path}' is read-only"}), 403
            default_value = _cfg_get(default, path)
            coerced = _cfg_coerce(u.get("value"), default_value)
            _cfg_set(user, path, coerced)
        _cfg_write_atomic(user)
    except ValueError as e:
        return jsonify({"ok": False, "error": str(e)}), 400
    except Exception as e:
        return jsonify({"ok": False, "error": f"{type(e).__name__}: {e}"}), 500
    return jsonify({"ok": True, "user": user})


@app.route("/api/config/pick-path", methods=["POST"])
def api_config_pick_path():
    body = request.get_json(silent=True) or {}
    title = str(body.get("title") or "Choose Directory")
    start_path = body.get("start_path")
    # Escape for AppleScript double-quoted strings
    title_esc = title.replace("\\", "\\\\").replace('"', '\\"')
    if start_path:
        try:
            start_resolved = Path(str(start_path)).expanduser().resolve()
        except Exception:
            start_resolved = None
    else:
        start_resolved = None
    if start_resolved and start_resolved.is_dir():
        sp_esc = str(start_resolved).replace("\\", "\\\\").replace('"', '\\"')
        script = (
            f'POSIX path of (choose folder with prompt "{title_esc}" '
            f'default location (POSIX file "{sp_esc}"))'
        )
    else:
        script = f'POSIX path of (choose folder with prompt "{title_esc}")'
    try:
        proc = subprocess.run(
            ["osascript", "-e", script],
            capture_output=True, text=True, timeout=120,
        )
    except subprocess.TimeoutExpired:
        return jsonify({"ok": False, "error": "timeout"}), 504
    if proc.returncode != 0:
        # User cancel → exit code 1, stderr contains "User canceled."
        if "User canceled" in (proc.stderr or ""):
            return jsonify({"ok": True, "cancelled": True})
        return jsonify({"ok": False, "error": proc.stderr.strip() or "osascript failed"}), 500
    picked = proc.stdout.strip().rstrip("/")
    # Replace home prefix with ~ for nicer display/storage
    home = str(Path.home())
    if picked == home:
        picked = "~"
    elif picked.startswith(home + "/"):
        picked = "~" + picked[len(home):]
    return jsonify({"ok": True, "path": picked})


@app.route("/api/config/reveal", methods=["POST"])
def api_config_reveal():
    body = request.get_json(silent=True) or {}
    raw = body.get("path")
    if not isinstance(raw, str) or not raw.strip():
        return jsonify({"ok": False, "error": "missing path"}), 400
    safe = _safe_path_under_home(raw)
    if safe is None:
        return jsonify({"ok": False, "error": "path must be under $HOME"}), 403
    if not safe.exists():
        # Try to create parent for nicer UX when the target dir is not yet there
        return jsonify({"ok": False, "error": f"does not exist: {safe}"}), 404
    subprocess.Popen(["open", str(safe)])
    return jsonify({"ok": True, "path": str(safe)})


def _run(cmd, timeout=30):
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return p.returncode, (p.stdout or "") + (p.stderr or "")
    except Exception as e:
        return 1, f"{type(e).__name__}: {e}"


@app.route("/api/config/restart/collector", methods=["POST"])
def api_config_restart_collector():
    plist = LAUNCH_AGENTS / f"{COL_LABEL}.plist"
    log = []
    _run(["launchctl", "stop", COL_LABEL])
    _run(["launchctl", "unload", str(plist)])
    rc1, o1 = _run(["launchctl", "load", str(plist)])
    log.append(o1)
    rc2, o2 = _run(["launchctl", "start", COL_LABEL])
    log.append(o2)
    ok = rc1 == 0 and rc2 == 0
    return jsonify({"ok": ok, "output": "\n".join(x for x in log if x)})


@app.route("/api/config/restart/aggregator", methods=["POST"])
def api_config_restart_aggregator():
    out = []
    all_ok = True
    for label in AGG_LABELS:
        plist = LAUNCH_AGENTS / f"{label}.plist"
        _run(["launchctl", "unload", str(plist)])
        rc, o = _run(["launchctl", "load", str(plist)])
        out.append(f"{label}: rc={rc} {o.strip()}")
        if rc != 0:
            all_ok = False
    return jsonify({"ok": all_ok, "output": "\n".join(out)})


# Map dashboard service keys → launchd labels. The collector is a long-running
# daemon (needs explicit start/stop); the aggregators are scheduled jobs where
# load/unload adds/removes them from the schedule.
_SERVICE_LABELS = {
    "collector": COL_LABEL,
    "agg_daily": "com.peab.worktracker.aggregator.daily",
    "agg_weekly": "com.peab.worktracker.aggregator.weekly",
    "agg_monthly": "com.peab.worktracker.aggregator.monthly",
}
_DAEMON_KEYS = frozenset({"collector"})


@app.route("/api/service/<key>/<action>", methods=["POST"])
def api_service_action(key, action):
    """Start / stop / restart a single launchd service.

    For the collector (a daemon) start/stop also kick/halt the process; for the
    scheduled aggregators load/unload toggles their presence in the schedule.
    """
    label = _SERVICE_LABELS.get(key)
    if not label or action not in ("start", "stop", "restart"):
        return jsonify({"ok": False, "error": "unknown service or action"}), 400

    plist = LAUNCH_AGENTS / f"{label}.plist"
    is_daemon = key in _DAEMON_KEYS
    out = []
    rcs = []

    def step(cmd):
        rc, o = _run(cmd)
        if o.strip():
            out.append(o.strip())
        rcs.append(rc)
        return rc

    if action == "stop":
        if is_daemon:
            step(["launchctl", "stop", label])
        step(["launchctl", "unload", str(plist)])
        ok = rcs[-1] == 0
    elif action == "start":
        step(["launchctl", "load", str(plist)])
        ok = rcs[-1] == 0
        if is_daemon:
            ok = step(["launchctl", "start", label]) == 0 and ok
    else:  # restart
        if is_daemon:
            step(["launchctl", "stop", label])
        step(["launchctl", "unload", str(plist)])
        ok = step(["launchctl", "load", str(plist)]) == 0
        if is_daemon:
            ok = step(["launchctl", "start", label]) == 0 and ok

    return jsonify({"ok": ok, "output": "\n".join(out)})


# ---------------------------------------------------------------------------
# Project editor — /projects (reads/writes daemon/project_patterns.yaml)
# ---------------------------------------------------------------------------

PROJECT_RULE_KEYS = ("patterns", "url_patterns", "directories", "git_repos", "commands", "topics")


def _patterns_load_user() -> dict:
    try:
        return yaml.safe_load(PATTERNS_FILE.read_text()) or {}
    except Exception:
        return {}


_PATTERNS_HEADER = (
    "# WorkTracker — User project patterns.\n"
    "# Managed by the web dashboard (/projects). Handwritten comments are\n"
    "# not preserved when saving. The previous version is stored alongside\n"
    "# this file as project_patterns.yaml.bak.\n"
)


def _patterns_write_atomic(data: dict) -> None:
    if PATTERNS_FILE.exists():
        bak = PATTERNS_FILE.with_suffix(PATTERNS_FILE.suffix + ".bak")
        bak.write_text(PATTERNS_FILE.read_text())
    tmp = PATTERNS_FILE.with_suffix(PATTERNS_FILE.suffix + ".tmp")
    tmp.write_text(_PATTERNS_HEADER + yaml.safe_dump(
        data, sort_keys=False, allow_unicode=True,
        default_flow_style=None, width=4096,
    ))
    os.replace(tmp, PATTERNS_FILE)
    # URL panel assignments depend on url_patterns, so invalidate the cache.
    _VISITED_URLS_CACHE.clear()


def _clean_rule_list(value) -> list:
    if not isinstance(value, list):
        return []
    out = []
    for v in value:
        s = str(v).strip()
        if s and s not in out:
            out.append(s)
    return out


@app.route("/api/categories")
def api_categories():
    """Return the central category pool (categories.default.yaml + categories.yaml)."""
    pool = catpool.load_pool()
    return jsonify({
        "activity": pool["activity"],
        "tool": pool["tool"],
        "alias_map": pool["alias_map"],
        "activity_names": catpool.activity_names(),
    })


@app.route("/api/projects", methods=["GET"])
def api_projects_get():
    data = _patterns_load_user()
    projects = data.get("projects") or {}
    if not isinstance(projects, dict):
        projects = {}
    # Suggest pool categories plus categories currently in use, canonicalized.
    in_use = {catpool.canonical(str(p.get("category"))) for p in projects.values()
              if isinstance(p, dict) and p.get("category")}
    categories = sorted(in_use | set(catpool.activity_names()), key=str.lower)
    return jsonify({
        "projects": projects,
        "categories": categories,
        "patterns_path": str(PATTERNS_FILE),
    })


@app.route("/api/projects", methods=["POST"])
def api_projects_save():
    body = request.get_json(silent=True) or {}
    name = _clean_name(str(body.get("name") or "")).strip()
    original = str(body.get("original_name") or "")
    if not name:
        return jsonify({"ok": False, "error": "Name must not be empty"}), 400

    data = _patterns_load_user()
    projects = data.setdefault("projects", {})
    if not isinstance(projects, dict):
        return jsonify({"ok": False, "error": "projects section is not a mapping"}), 500

    is_rename = bool(original) and original != name
    if name in projects and (is_rename or not original):
        return jsonify({"ok": False, "error": f'Project "{name}" already exists'}), 409

    # Preserve the existing entry so unknown keys such as clipboard_keywords
    # survive rename and edit operations.
    entry = {}
    if original and isinstance(projects.get(original), dict):
        entry = projects.pop(original)

    rules = body.get("rules") or {}
    for key in PROJECT_RULE_KEYS:
        vals = _clean_rule_list(rules.get(key))
        if vals:
            entry[key] = vals
        else:
            entry.pop(key, None)

    category = str(body.get("category") or "").strip()
    if category:
        entry["category"] = category
    else:
        entry.pop("category", None)

    if not any(entry.get(k) for k in PROJECT_RULE_KEYS):
        return jsonify({"ok": False, "error": "Specify at least one rule"}), 400

    projects[name] = entry
    _patterns_write_atomic(data)
    return jsonify({"ok": True, "name": name, "project": entry})


@app.route("/api/projects/delete", methods=["POST"])
def api_projects_delete():
    body = request.get_json(silent=True) or {}
    name = str(body.get("name") or "")
    data = _patterns_load_user()
    projects = data.get("projects") or {}
    if name not in projects:
        return jsonify({"ok": False, "error": f"Unknown project: {name}"}), 404
    del projects[name]
    _patterns_write_atomic(data)
    return jsonify({"ok": True})


@app.route("/api/projects/match", methods=["POST"])
def api_projects_match():
    """Return projects matching a window title or URL for the live tester.

    Mirrors aggregator order: all title patterns first (tier 7), followed by
    all URL patterns (tier 8). The first match wins.
    """
    body = request.get_json(silent=True) or {}
    text = _clean_name(str(body.get("text") or "")).strip().lower()
    if not text:
        return jsonify({"matches": []})
    projects = _patterns_load_user().get("projects") or {}
    matches = []
    seen = set()
    for field in ("patterns", "url_patterns"):
        for proj_name, info in projects.items():
            if proj_name in seen or not isinstance(info, dict):
                continue
            for pat in info.get(field) or []:
                if fnmatch.fnmatch(text, str(pat).lower()):
                    matches.append({"project": proj_name, "field": field, "pattern": pat})
                    seen.add(proj_name)
                    break
    return jsonify({"matches": matches})


def _tool_url_hosts() -> set:
    """Return the union of tool_app_url_hosts from default and user patterns."""
    hosts = set()
    for path in (PATTERNS_DEFAULT_FILE, PATTERNS_FILE):
        try:
            data = yaml.safe_load(path.read_text()) or {}
            hosts.update(str(h).lower() for h in data.get("tool_app_url_hosts") or [])
        except Exception:
            continue
    return hosts


def _ignored_sets() -> tuple[set, set]:
    """Return lowercased ignored_topics and ignored_url_hosts from user patterns."""
    data = _patterns_load_user()
    topics = {str(t).strip().lower() for t in data.get("ignored_topics") or [] if str(t).strip()}
    hosts = {str(h).strip().lower() for h in data.get("ignored_url_hosts") or [] if str(h).strip()}
    return topics, hosts


@app.route("/api/projects/ignore", methods=["POST"])
def api_projects_ignore():
    """Permanently hide a topic or URL host from suggestion lists.

    Writes to `ignored_topics` or `ignored_url_hosts` in project_patterns.yaml
    and applies server-side to the visited-urls and recognized-topics endpoints.
    """
    body = request.get_json(silent=True) or {}
    kind = str(body.get("type") or "").strip().lower()
    value = str(body.get("value") or "").strip()
    if not value:
        return jsonify({"ok": False, "error": "value is missing"}), 400
    if kind == "url":
        key, norm = "ignored_url_hosts", value.lower()
    elif kind == "topic":
        key, norm = "ignored_topics", value
    else:
        return jsonify({"ok": False, "error": "type must be 'url' or 'topic'"}), 400

    data = _patterns_load_user()
    lst = data.setdefault(key, [])
    if not isinstance(lst, list):
        lst = []
        data[key] = lst
    if not any(str(x).strip().lower() == norm.lower() for x in lst):
        lst.append(norm)
    _patterns_write_atomic(data)
    _RECOGNIZED_TOPICS_CACHE.clear()
    return jsonify({"ok": True, "type": kind, "value": norm})


# (days → (timestamp, payload)); scanning multiple daily JSONL files from a
# potentially external data volume is briefly cached.
_VISITED_URLS_CACHE: dict = {}
_VISITED_URLS_TTL = 60


@app.route("/api/projects/visited-urls")
def api_projects_visited_urls():
    """Return visited browser hosts from the last N days with project assignments."""
    try:
        days = max(1, min(60, int(request.args.get("days", 7))))
    except ValueError:
        days = 7

    now = datetime.now().timestamp()
    cached = _VISITED_URLS_CACHE.get(days)
    if cached and now - cached[0] < _VISITED_URLS_TTL:
        return jsonify(cached[1])

    from collections import Counter
    from urllib.parse import urlparse

    counts: Counter = Counter()
    samples: dict = {}
    for i in range(days):
        path = DATA_SNAP / f"{(datetime.now() - timedelta(days=i)):%Y-%m-%d}.jsonl"
        if not path.exists():
            continue
        try:
            with open(path) as f:
                for line in f:
                    if '"url"' not in line:
                        continue
                    try:
                        d = json.loads(line)
                    except Exception:
                        continue
                    aa = d.get("active_app") or {}
                    url = aa.get("url")
                    if not url:
                        continue
                    host = urlparse(url).netloc.lower()
                    if host.startswith("www."):
                        host = host[4:]
                    # Our own dashboards/dev servers are not a browsing signal
                    if not host or host.startswith(("127.0.0.1", "localhost")):
                        continue
                    counts[host] += 1
                    samples.setdefault(host, (url, aa.get("window_title") or ""))
        except Exception:
            continue

    interval = 10
    try:
        cfg = yaml.safe_load(CONFIG_FILE.read_text()) or {}
        interval = int(cfg.get("collector", {}).get("interval_seconds", 10)) or 10
    except Exception:
        pass

    projects = _patterns_load_user().get("projects") or {}
    tool_hosts = _tool_url_hosts()
    _, ignored_hosts = _ignored_sets()

    def assigned_to(host: str, sample_url: str):
        if host in tool_hosts:
            return "(Tool-App)"
        u = sample_url.lower()
        for proj_name, info in projects.items():
            if not isinstance(info, dict):
                continue
            for pat in info.get("url_patterns") or []:
                p = str(pat).lower()
                if fnmatch.fnmatch(u, p) or fnmatch.fnmatch(host, p):
                    return proj_name
        return None

    def project_category(proj_name):
        info = projects.get(proj_name) if proj_name else None
        if isinstance(info, dict):
            return catpool.canonical(str(info.get("category") or "")) or None
        return None

    urls = []
    for host, count in counts.most_common(80):
        if host in ignored_hosts:
            continue
        sample_url, sample_title = samples[host]
        proj = assigned_to(host, sample_url)
        web_main, web_sub = classify_url(sample_url)
        web_cat = web_main if web_main and web_main != "Other" else None
        urls.append({
            "host": host,
            "count": count,
            "minutes": round(count * interval / 60),
            "sample_url": sample_url[:300],
            "sample_title": sample_title[:200],
            "project": proj,
            "project_category": project_category(proj),
            "web_category": web_cat,
        })

    payload = {"urls": urls, "days": days}
    _VISITED_URLS_CACHE[days] = (now, payload)
    return jsonify(payload)


_RECOGNIZED_TOPICS_CACHE: dict = {}
_RECOGNIZED_TOPICS_TTL = 60


@app.route("/api/projects/recognized-topics")
def api_projects_recognized_topics():
    """Return LLM-recognized topics from the last N days with project assignments.

    Mirrors the Visited URLs panel. Each entry shows time spent, the currently
    dominant project, and whether a topics rule already assigns the topic.
    """
    try:
        days = max(1, min(60, int(request.args.get("days", 7))))
    except ValueError:
        days = 7

    now = datetime.now().timestamp()
    cached = _RECOGNIZED_TOPICS_CACHE.get(days)
    if cached and now - cached[0] < _RECOGNIZED_TOPICS_TTL:
        return jsonify(cached[1])

    from collections import Counter

    secs: Counter = Counter()
    proj_secs: dict = {}   # topic -> Counter(project -> sec) (observed assignment)
    app_cat_secs: dict = {}  # topic -> Counter(app_category -> sec)
    act_secs: dict = {}    # topic -> Counter(activity_category -> sec) (pool)
    longs: dict = {}       # topic -> example topic_long
    for i in range(days):
        date_str = f"{(datetime.now() - timedelta(days=i)):%Y-%m-%d}"
        for s in load_sessions(date_str):
            topic = (s.get("topic") or "").strip()
            if not topic:
                continue
            dur = int(s.get("duration_seconds", 0) or 0)
            secs[topic] += dur
            proj = (s.get("project") or "").strip()
            if proj and proj.lower() != "other":
                proj_secs.setdefault(topic, Counter())[proj] += dur
            app_cat = (s.get("app_category") or "").strip()
            if app_cat and app_cat.lower() != "other":
                app_cat_secs.setdefault(topic, Counter())[app_cat] += dur
            act = (s.get("activity_category") or "").strip()
            if act and act.lower() != "other":
                act_secs.setdefault(topic, Counter())[act] += dur
            if topic not in longs and s.get("topic_long"):
                longs[topic] = str(s.get("topic_long"))[:240]

    # Fixed assignment from project_patterns.yaml (topics rule per project).
    projects = _patterns_load_user().get("projects") or {}
    ignored_topics, _ = _ignored_sets()
    assigned: dict = {}   # topic-glob/lower -> project (assignment rules)
    for proj_name, info in projects.items():
        if not isinstance(info, dict):
            continue
        for pat in info.get("topics") or []:
            assigned[str(pat).lower()] = proj_name

    def assigned_to(topic: str):
        t = topic.lower()
        for pat, proj_name in assigned.items():
            if fnmatch.fnmatch(t, pat):
                return proj_name
        return None

    def project_category(proj_name):
        info = projects.get(proj_name) if proj_name else None
        if isinstance(info, dict):
            return catpool.canonical(str(info.get("category") or "")) or None
        return None

    topics = []
    for topic, sec in secs.most_common(80):
        if topic.lower() in ignored_topics:
            continue
        observed = proj_secs.get(topic)
        dominant = observed.most_common(1)[0][0] if observed else None
        rule_proj = assigned_to(topic)
        app_cats = app_cat_secs.get(topic)
        app_cat = app_cats.most_common(1)[0][0] if app_cats else None
        acts = act_secs.get(topic)
        proj_cat = project_category(rule_proj) or project_category(dominant)
        topics.append({
            "topic": topic,
            "minutes": round(sec / 60),
            "topic_long": longs.get(topic, ""),
            "project": rule_proj,                 # Fixed rule assignment.
            "observed_project": dominant,         # Currently dominant project.
            # Project category from rule assignment, otherwise observed project.
            "project_category": proj_cat,
            "app_category": app_cat,              # Dominant app category (web/app).
            # Pool category: project category or dominant derived activity
            # category from the sessions (web → tool bridge).
            "category": proj_cat or (acts.most_common(1)[0][0] if acts else None),
        })

    payload = {"topics": topics, "days": days}
    _RECOGNIZED_TOPICS_CACHE[days] = (now, payload)
    return jsonify(payload)


@app.route("/projects")
def projects_editor():
    return render_template_string(PROJECTS_HTML)


@app.route("/config")
def config_editor():
    return render_template_string(CONFIG_HTML)


CONFIG_HTML = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>WorkTracker Config</title>
<style>
.layout { display: grid; grid-template-columns: 232px minmax(0, 980px); gap: 48px; align-items: start; }
.side { position: sticky; top: calc(var(--bar) + 24px); display: grid; gap: 14px; max-height: calc(100vh - var(--bar) - 40px); overflow-y: auto; padding: 2px; }
.side .field { width: 100%; }
.side nav { display: grid; gap: 1px; }
.side nav b { margin: 12px 10px 4px; color: var(--strong); font-weight: 650; }
.side nav a { padding: 5px 10px; border-radius: 5px; color: var(--muted); text-decoration: none; transition: background .15s, color .15s; }
.side nav a:hover { background: var(--sunken); color: var(--strong); }
.side nav a.active { background: var(--acid); color: var(--on-acid); font-weight: 550; }

.cfg-head h1 { font-size: 30px; line-height: 1.2; font-weight: 720; letter-spacing: -.015em; }
.cfg-head p { margin: 6px 0 16px; color: var(--muted); max-width: 72ch; }
.path { font: 13px/1.5 var(--mono); color: var(--muted); overflow-wrap: anywhere; }
.cfg-toolbar { display: flex; flex-wrap: wrap; gap: 8px; margin-top: 16px; }

section { scroll-margin-top: calc(var(--bar) + 20px); margin-top: 40px; }
section > h2 { font-size: 20px; font-weight: 680; }
section > .hint { color: var(--muted); margin-top: 2px; max-width: 72ch; }
.rows { margin-top: 12px; border-top: 1px solid var(--line); }
.row { display: grid; grid-template-columns: minmax(240px, 1fr) minmax(0, 1.1fr); gap: 10px 32px; padding: 14px 0; border-bottom: 1px solid var(--line); }
.row[hidden], section[hidden] { display: none; }
.row .name { color: var(--strong); font-weight: 550; text-decoration: none; }
a.name:hover { text-decoration: underline; }
.row .sub { color: var(--muted); font-size: 13px; line-height: 1.45; margin-top: 2px; max-width: 56ch; }
.row .key { font: 12px/1.5 var(--mono); color: var(--faint); margin-top: 3px; overflow-wrap: anywhere; }
.control { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; align-self: start; min-height: 36px; }
.control .field { font: 13px/1.5 var(--mono); min-height: 36px; }
.control input[type=text] { flex: 1 1 240px; min-width: 0; }
.control input[type=number] { width: 130px; }
.control textarea { width: 100%; min-height: 88px; resize: vertical; white-space: pre; field-sizing: content; max-height: 360px; }
.field[readonly] { border-color: transparent; background: none; padding-left: 0; color: var(--muted); }
.unit { color: var(--muted); }
.was { flex-basis: 100%; display: flex; flex-wrap: wrap; gap: 4px 10px; font-size: 13px; color: var(--muted); }
.was[hidden] { display: none; }
.was button { padding: 0; background: none; border: 0; color: var(--link); cursor: pointer; }
.was button:hover { text-decoration: underline; }
.row.saved { animation: saved 1.4s ease-out; }
.row.failed .field { border-color: var(--danger); }
@keyframes saved { from { background: color-mix(in srgb, var(--good) 22%, transparent); } }

.switch { position: relative; width: 44px; height: 26px; flex: none; }
.switch input { position: absolute; inset: 0; width: 100%; height: 100%; margin: 0; opacity: 0; cursor: pointer; z-index: 1; }
.switch span { position: absolute; inset: 0; border-radius: 13px; background: var(--sunken); border: 1px solid var(--faint); transition: background .2s, border-color .2s; }
.switch span::before { content: ""; position: absolute; left: 3px; top: 3px; width: 18px; height: 18px; border-radius: 50%; background: var(--faint); transition: transform .25s var(--ease), background .2s; }
.switch input:checked + span { background: var(--acid); border-color: var(--accent-line); }
.switch input:checked + span::before { transform: translateX(18px); background: var(--on-acid); }
.switch input:focus-visible + span { outline: 2px solid var(--link); outline-offset: 2px; }

/* Appears once a saved change still needs a restart */
.pending { position: sticky; bottom: 16px; z-index: 20; margin-top: 32px; display: flex; flex-wrap: wrap; align-items: center; gap: 10px 14px; padding: 12px 16px; background: var(--sunken); border: 1px solid var(--muted); border-radius: 8px; color: var(--strong);
  transition: opacity .25s, transform .3s var(--ease); }
@starting-style { .pending { opacity: 0; transform: translateY(12px); } }
.pending[hidden] { display: none; }
body:has(.pending:not([hidden])) .toast { bottom: 92px; }
.pending span { margin-right: auto; }

@media (max-width: 900px) {
  .layout { grid-template-columns: minmax(0, 1fr); gap: 20px; }
  .side { position: static; max-height: none; }
  .side nav { display: flex; overflow-x: auto; }
  .side nav b { display: none; }
  .side nav a { white-space: nowrap; }
}
@media (max-width: 720px) { .row { grid-template-columns: minmax(0, 1fr); } }
</style>
</head>
<body>
@@NAV:config@@
<div class="layout">
  <aside class="side">
    <input type="search" class="field" id="filter" placeholder="Find a setting" aria-label="Find a setting" autocomplete="off">
    <nav id="toc" aria-label="Sections"></nav>
  </aside>
  <main>
    <header class="cfg-head">
      <h1>Configuration</h1>
      <p>Every change is saved as soon as you leave the field. <a href="/docs/index.html#config" target="_blank" rel="noopener">Read the documentation</a></p>
      <div class="path" id="cfgPath"></div>
      @@CFG_TOOLBAR@@
    </header>
    <div id="main"><div class="wt-loading"><div class="wt-spinner"></div>Loading configuration…</div></div>
    <div class="pending" id="pending" hidden><span id="pendingText"></span></div>
  </main>
</div>
<div id="toast" class="toast" role="status"></div>

<script>
const $ = id => document.getElementById(id);
const el = (tag, cls, text) => { const e = document.createElement(tag); if (cls) e.className = cls; if (text != null) e.textContent = text; return e; };
const READONLY_PATHS = new Set(["author", "version"]);
const PATH_KEY_HINTS = /_dir$|_path$|^dir$|^path$/;

// Section titles by path prefix. Nested groups become sections of their own.
const SECTIONS = {
  "collector": ["Recording", "What the collector captures, and how often."],
  "collector.screenshot": ["Screenshots", "Needs the Screen Recording permission in macOS."],
  "collector.notifications": ["Distraction alerts", "A macOS notification when you stay in a distracting category too long."],
  "aggregator": ["Sessions and reports", "How raw snapshots become sessions and summaries."],
  "aggregator.calendar_classification": ["Calendar", "How calendar time is sorted into meetings and deep work."],
  "aggregator.agent_activity": ["Agent activity", "Uses local Claude Code and Codex logs to find the project behind a window."],
  "aggregator.topic_llm": ["Topics with a local model", "Sends session titles, URLs and file names to the endpoint below."],
  "aggregator.motivation_llm": ["Session descriptions with a local vision model", "Sends screenshots to the endpoint below, so keep it on this Mac."],
};
const GROUPS = { collector: "Collector", aggregator: "Aggregator" };

// path: [name, explanation, unit]
const INFO = {
  "collector.interval_seconds": ["Snapshot interval", "Time between two snapshots.", "seconds"],
  "collector.data_dir": ["Snapshot folder"],
  "collector.log_dir": ["Log folder"],
  "collector.track_clipboard_content": ["Clipboard content", "Stores the copied text, not just that something was copied."],
  "collector.track_input_counts": ["Input counts", "Counts keys, clicks and scrolling."],
  "collector.track_media": ["Playing media"],
  "collector.track_all_windows": ["All visible windows", "Records every window on screen, not only the active one."],
  "collector.track_keystroke_content": ["Typed text", "Stores what you type in plain text, including passwords and private messages."],
  "collector.track_browser_urls": ["Browser URLs"],
  "collector.track_git": ["Git activity"],
  "collector.git_repos": ["Git repositories", "Folders to check for commits and branches, one per line."],
  "collector.git_scan_interval_seconds": ["Git scan interval", "", "seconds"],
  "collector.track_calendar": ["Calendar events", "Reads meetings from the macOS calendar."],
  "collector.screenshot.enabled": ["Take screenshots"],
  "collector.screenshot.interval_seconds": ["Screenshot interval", "", "seconds"],
  "collector.screenshot.max_idle_seconds": ["Pause when idle", "Stops after this long without keyboard or mouse input. 0 never pauses.", "seconds"],
  "collector.screenshot.dir": ["Screenshot folder"],
  "collector.screenshot.skip_bundle_ids": ["Never capture these apps", "Bundle IDs, one per line."],
  "collector.skip_urls": ["No screenshots on these URLs", "One pattern per line, with wildcards, such as *example.com*."],
  "collector.skip_projects": ["No screenshots in these projects", "Exact project names, one per line."],
  "collector.skip_categories": ["No screenshots in these categories", "Exact category names, one per line."],
  "collector.notifications.enabled": ["Send alerts"],
  "collector.notifications.threshold_minutes": ["Alert after", "Used for categories without their own limit.", "minutes"],
  "collector.notifications.cooldown_minutes": ["Time between alerts", "", "minutes"],
  "aggregator.sessions_dir": ["Session folder"],
  "aggregator.summaries_dir": ["Report folder"],
  "aggregator.idle_threshold_seconds": ["Idle after", "Time without input before a session ends.", "seconds"],
  "aggregator.focus_session_min_seconds": ["Focus starts at", "Sessions at least this long count as focus.", "seconds"],
  "aggregator.fuzzy_match_threshold": ["Title similarity", "From 0 to 1. Higher values need window titles to match more closely."],
  "aggregator.same_app_grace_period_seconds": ["Tab switch tolerance", "Gaps shorter than this within one app stay in the same session.", "seconds"],
  "aggregator.min_session_snapshots": ["Smallest session", "Smaller sessions are absorbed into the one before.", "snapshots"],
  "aggregator.calendar_classification.meeting_keywords": ["Meeting words", "Events containing one of these count as meetings. One per line."],
  "aggregator.calendar_classification.deep_work_min_minutes": ["Deep work starts at", "", "minutes"],
  "aggregator.agent_activity.enabled": ["Read agent logs", "Uses timestamps, folders and thread names, never prompt text."],
};
for (const k of ["topic_llm", "motivation_llm"]) Object.assign(INFO, {
  ["aggregator." + k + ".enabled"]: [k === "topic_llm" ? "Detect topics" : "Describe sessions"],
  ["aggregator." + k + ".endpoint"]: ["Endpoint", "Chat completions URL, such as http://localhost:1234/v1/chat/completions."],
  ["aggregator." + k + ".model"]: ["Model"],
  ["aggregator." + k + ".timeout_seconds"]: ["Timeout", "", "seconds"],
  ["aggregator." + k + ".batch_size"]: ["Batch size", "", "sessions"],
  ["aggregator." + k + ".max_sessions_per_day"]: ["Daily limit", "", "sessions"],
  ["aggregator." + k + ".min_session_seconds"]: ["Skip sessions shorter than", "", "seconds"],
  ["aggregator." + k + ".max_images_per_session"]: ["Images per session"],
  ["aggregator." + k + ".image_max_bytes"]: ["Largest image", "", "bytes"],
});
function info(path) {
  if (INFO[path]) return INFO[path];
  const leaf = path.split(".").pop();
  if (path.includes(".distraction_categories.")) return [leaf, "Alert after this long in the category.", "minutes"];
  const name = leaf.replace(/_/g, " ");
  return [name[0].toUpperCase() + name.slice(1)];
}

let toastTimer = null;
function toast(msg, kind) {
  const t = $("toast");
  t.textContent = msg;
  t.className = "toast show " + (kind || "");
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { t.className = "toast " + (kind || ""); }, 2800);
}

async function postJSON(url, body) {
  const r = await fetch(url, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body || {}) });
  let j = null;
  try { j = await r.json(); } catch (_) { /* no body */ }
  if (!r.ok || (j && j.ok === false)) throw new Error((j && j.error) || r.statusText);
  return j;
}

const same = (a, b) => JSON.stringify(a) === JSON.stringify(b);
const show = v => Array.isArray(v) ? (v.length ? v.length + (v.length === 1 ? " entry" : " entries") : "empty") : typeof v === "boolean" ? (v ? "on" : "off") : v === "" ? "empty" : String(v);

function renderRow(path, def, user) {
  const [name, text, unit] = info(path);
  const readonly = READONLY_PATHS.has(path);
  const row = el("div", "row");
  row.dataset.path = path;
  row.dataset.search = (name + " " + (text || "") + " " + path).toLowerCase();

  const label = el("div");
  const title = el(readonly ? "span" : "a", "name", name);
  if (!readonly) {
    title.href = "/docs/index.html#cfg-" + path;
    title.target = "_blank"; title.rel = "noopener"; title.title = "Open the documentation for this setting";
  }
  label.append(title);
  if (text) label.append(el("div", "sub", text));
  label.append(el("div", "key", path));

  const control = el("div", "control");
  const was = el("div", "was");
  let saved = user === undefined ? def : user;
  let read, write;

  async function save(value) {
    if (same(value, saved)) return;
    try {
      await postJSON("/api/config", { path, value });
    } catch (e) {
      row.classList.add("failed");
      toast(name + " was not saved: " + e.message, "err");
      if (typeof def === "boolean") write(saved);
      return;
    }
    saved = value;
    row.classList.remove("failed", "saved");
    void row.offsetWidth;                    // restart the highlight
    row.classList.add("saved");
    mark();
    toast(name + " saved", "ok");
    needRestart(path.split(".")[0]);
  }
  function mark() {
    was.hidden = readonly || same(saved, def);
    was.replaceChildren(el("span", "", "Default: " + show(def)));
    const b = el("button", "", "Use default");
    b.type = "button";
    b.onclick = () => { write(def); save(def); };
    was.append(b);
  }

  if (typeof def === "boolean") {
    const sw = el("span", "switch"), inp = el("input");
    inp.type = "checkbox"; inp.setAttribute("role", "switch"); inp.setAttribute("aria-label", name);
    write = v => { inp.checked = !!v; };
    inp.addEventListener("change", () => save(inp.checked));
    sw.append(inp, el("span"));
    control.append(sw);
  } else {
    const list = Array.isArray(def);
    const inp = el(list ? "textarea" : "input", "field");
    inp.setAttribute("aria-label", name);
    inp.spellcheck = false;
    if (list) {
      inp.placeholder = "One item per line";
      read = () => inp.value.split("\n").map(s => s.trim()).filter(Boolean);
      write = v => { inp.value = (Array.isArray(v) ? v : []).join("\n"); };
    } else if (typeof def === "number") {
      inp.type = "number"; inp.step = Number.isInteger(def) ? "1" : "any";
      read = () => inp.value === "" ? saved : Number(inp.value);
      write = v => { inp.value = v ?? 0; };
    } else {
      inp.type = "text";
      read = () => inp.value;
      write = v => { inp.value = v ?? ""; };
    }
    if (readonly) inp.readOnly = true;
    else {
      inp.addEventListener(typeof def === "number" ? "change" : "blur", () => { const v = read(); write(v); save(v); });
      if (!list) inp.addEventListener("keydown", e => { if (e.key === "Enter") inp.blur(); });
    }
    control.append(inp);
    if (unit) control.append(el("span", "unit", unit));
    if (typeof def === "string" && !readonly && (PATH_KEY_HINTS.test(path.split(".").pop()) || /^[~/]/.test(def))) {
      const browse = el("button", "btn", "Choose…"), open = el("button", "btn", "Show in Finder");
      browse.type = open.type = "button";
      browse.onclick = async () => {
        try {
          const r = await postJSON("/api/config/pick-path", { title: "Choose: " + name, start_path: inp.value });
          if (!r.cancelled) { write(r.path); save(r.path); }
        } catch (e) { toast("No folder chosen: " + e.message, "err"); }
      };
      open.onclick = () => postJSON("/api/config/reveal", { path: inp.value }).catch(e => toast("Could not open the folder: " + e.message, "err"));
      control.append(browse, open);
    }
  }
  write(saved);
  mark();
  control.append(was);
  row.append(label, control);
  return row;
}

/* Collect rows by section: "collector.screenshot.enabled" goes to "collector.screenshot". */
function collect(def, user, prefix, out) {
  for (const [k, v] of Object.entries(def)) {
    const path = prefix ? prefix + "." + k : k;
    const u = user && typeof user === "object" ? user[k] : undefined;
    if (v && typeof v === "object" && !Array.isArray(v)) { collect(v, u, path, out); continue; }
    let sec = path.includes(".") ? path.split(".").slice(0, 2).join(".") : "about";
    if (sec !== "about" && !(path.split(".").length > 2)) sec = path.split(".")[0];
    if (/^collector\.skip_/.test(path)) sec = "collector.screenshot";
    if (!out.has(sec)) out.set(sec, []);
    out.get(sec).push(renderRow(path, v, u));
  }
}

let spy;
async function load() {
  const main = $("main");
  let data;
  try {
    const r = await fetch("/api/config");
    if (!r.ok) throw new Error("HTTP " + r.status);
    data = await r.json();
  } catch (e) {
    main.replaceChildren(el("p", "empty", "The configuration could not be loaded: " + e.message));
    return;
  }
  $("cfgPath").textContent = data.config_path || "";
  const out = new Map();
  collect(data.default || {}, data.user || {}, "", out);
  // Show a group's own settings first, then its nested groups. About goes last.
  const rank = k => k === "about" ? 99 : Object.keys(SECTIONS).indexOf(k) + 1 || 50;
  const keys = [...out.keys()].sort((a, b) => rank(a) - rank(b));
  main.replaceChildren();
  let group = "";
  for (const key of keys) {
    const [title, hint] = SECTIONS[key] || [key === "about" ? "About" : info(key)[0], ""];
    const sec = el("section"); sec.id = "s-" + key.replace(/\W/g, "-");
    sec.append(el("h2", "", title));
    if (hint) sec.append(el("p", "hint", hint));
    const rows = el("div", "rows");
    // The API sorts keys by name; show them in the order of INFO instead.
    const order = r => { const i = Object.keys(INFO).indexOf(r.dataset.path); return i < 0 ? 999 : i; };
    rows.append(...out.get(key).sort((a, b) => order(a) - order(b)));
    sec.append(rows);
    main.append(sec);
    const g = GROUPS[key.split(".")[0]] || "Other";
    if (g !== group) { $("toc").append(el("b", "", g)); group = g; }
    const a = el("a", "", title); a.href = "#" + sec.id;
    $("toc").append(a);
  }
  markActive();
  addEventListener("scroll", markActive, { passive: true });
}
function markActive() {
  const secs = [...document.querySelectorAll("#main section:not([hidden])")];
  if (!secs.length) return;
  let cur = secs[0];
  for (const s of secs) if (s.getBoundingClientRect().top < innerHeight * .3) cur = s;
  if (innerHeight + scrollY >= document.documentElement.scrollHeight - 4) cur = secs[secs.length - 1];
  if (cur.id === spy) return;
  spy = cur.id;
  document.querySelectorAll("#toc a").forEach(a => a.classList.toggle("active", a.hash === "#" + spy));
}

const noHit = el("p", "empty", "No setting matches this search.");
$("filter").addEventListener("input", e => {
  const words = e.target.value.toLowerCase().split(/\s+/).filter(Boolean);
  let any = false;
  document.querySelectorAll("#main section").forEach(sec => {
    const inTitle = words.every(w => sec.querySelector("h2").textContent.toLowerCase().includes(w));
    let hit = false;
    sec.querySelectorAll(".row").forEach(r => { r.hidden = !(inTitle || words.every(w => r.dataset.search.includes(w))); hit = hit || !r.hidden; });
    sec.hidden = !hit;
    any = any || hit;
    document.querySelector('#toc a[href="#' + sec.id + '"]').hidden = !hit;
  });
  if (any) noHit.remove(); else $("main").append(noHit);
  spy = null; markActive();
});

/* ---- Restarts and files ---- */
const pending = new Set();
function needRestart(which) {
  if (!GROUPS[which]) return;
  pending.add(which);
  renderPending();
}
function renderPending() {
  const box = $("pending");
  box.hidden = !pending.size;
  box.querySelectorAll("button").forEach(b => b.remove());
  $("pendingText").textContent = pending.has("collector")
    ? "The collector uses your changes after a restart." : "Your changes apply to the next report, or right away after a restart.";
  for (const w of pending) {
    const b = el("button", "btn primary", "Restart " + w);
    b.type = "button";
    b.onclick = () => doRestart(w, b);
    box.append(b);
  }
}
async function doRestart(which, btn) {
  const lab = btn.querySelector(".btn-label") || btn, orig = lab.textContent;
  btn.disabled = true; lab.textContent = "Restarting…";
  try {
    await postJSON("/api/config/restart/" + which, {});
    pending.delete(which);
    toast(GROUPS[which] + " restarted", "ok");
  } catch (e) {
    toast(GROUPS[which] + " did not restart: " + e.message, "err");
  } finally {
    btn.disabled = false; lab.textContent = orig;
    renderPending();
  }
}
async function openCfgFile(which, btn) {
  btn.disabled = true;
  try { await postJSON("/api/config/open-file", { which }); }
  catch (e) { toast("The file could not be opened: " + e.message, "err"); }
  finally { btn.disabled = false; }
}
$("btnRestartCol").addEventListener("click", e => doRestart("collector", e.currentTarget));
$("btnRestartAgg").addEventListener("click", e => doRestart("aggregator", e.currentTarget));
$("btnOpenDefault").addEventListener("click", e => openCfgFile("default", e.currentTarget));
$("btnOpenUser").addEventListener("click", e => openCfgFile("user", e.currentTarget));

load();
</script>
</body>
</html>"""


PROJECTS_HTML = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>WorkTracker Projects</title>
<style>
  .hint { color: var(--muted); font-size: 13px; margin: 0 0 16px; }
  .test-result { margin-top: 10px; display: flex; gap: 8px; flex-wrap: wrap; align-items: center; min-height: 0; }
  .test-result:empty { margin-top: 0; }
  .test-detail { color: var(--muted); font: 12px var(--mono); }
  .test-none { color: var(--muted); font-size: 13px; }
  .urls-head { display: flex; align-items: center; gap: 14px; flex-wrap: wrap; margin-bottom: 4px; }
  .urls-head .ed-label { margin-bottom: 0; }
  .urls-toggle {
    margin-left: auto; display: inline-flex; align-items: center; gap: 6px;
    font-size: 13px; color: var(--muted); cursor: pointer; user-select: none;
  }
  .urls-list { display: flex; flex-wrap: wrap; gap: 6px; margin-top: 8px; }
  .url-chip:active { cursor: grabbing; }
  .url-chip .u-host { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .url-chip .u-count { color: var(--muted); font-size: 13px; }
  .url-chip .u-add {
    cursor: pointer; font-weight: 700; color: var(--muted);
    border: 1px solid var(--border); border-radius: 50%;
    width: 17px; height: 17px; line-height: 15px; text-align: center; flex: 0 0 auto;
    font-family: var(--sans);
  }
  .url-chip .u-add:hover { color: var(--on-acid); background: var(--accent); border-color: var(--accent-line); }
  /* „X“ — Topic/Host dauerhaft ignorieren */
  .url-chip .u-del {
    cursor: pointer; font-weight: 700; color: var(--muted);
    border: 1px solid var(--border); border-radius: 50%;
    width: 17px; height: 17px; line-height: 15px; text-align: center; flex: 0 0 auto;
    font-family: var(--sans);
  }
  .url-chip .u-del:hover { color: var(--on-acid); background: var(--err, #ff5555); border-color: var(--err, #ff5555); }
  /* Category badges: project category versus web/app category. */
  .cat-badge {
    font: 10px var(--mono); padding: 1px 6px;
    border-radius: 999px; flex: 0 0 auto; white-space: nowrap;
  }
  .cat-badge.cat-web  { color: var(--muted); border: 1px solid var(--border); background: transparent; }
  .url-chip.assigned .u-proj { font-size: 13px; color: var(--ok); }
  .url-chip.dragging { opacity: .4; }
  .topic-chip .u-obs { color: var(--muted); font-size: 13px; }
  .url-chip .u-proj.clickable, .url-chip .u-obs.clickable {
    cursor: pointer; border-radius: 999px; padding: 0 6px; transition: background .12s, color .12s;
  }
  .url-chip .u-proj.clickable:hover, .url-chip .u-obs.clickable:hover {
    background: var(--accent); color: var(--on-acid);
  }
  /* Drop targets while dragging a URL. */
  body.dragging-url .card,
  body.dragging-topic .card { outline: 1px dashed color-mix(in srgb, var(--link) 35%, transparent); outline-offset: 2px; }
  body.dragging-url .card.editor,
  body.dragging-topic .card.editor { outline: none; }
  .card.drop-hover { border-color: var(--accent-line) !important; box-shadow: 0 0 0 2px var(--accent-line); }
  body.dragging-url #btnNew { outline: 2px dashed var(--accent-line); outline-offset: 3px; }
  #btnNew.drop-hover { filter: brightness(1.2); box-shadow: 0 0 0 2px var(--accent-line); }
  /* Category heading as a drop target. */
  body.dragging-url .cat-head {
    border-radius: 6px; padding: 2px 6px; margin-left: -6px;
    outline: 1px dashed color-mix(in srgb, var(--link) 35%, transparent);
  }
  .cat-head.cat-drop-hover { outline: 1px solid var(--accent-line); color: var(--strong); }
  /* New-category drop zone, visible only while dragging a URL. */
  .newcat-drop {
    display: none; margin-top: 8px; padding: 14px; border-radius: 10px;
    border: 1px dashed var(--border); color: var(--muted);
    text-align: center; font-size: 13px;
  }
  body.dragging-url .newcat-drop { display: block; border-color: var(--accent2); color: var(--accent2); }

  /* --- Kopfzeile mit Suche + Neu ----------------------------------------- */
  .controls { display: flex; gap: 10px; margin-bottom: 6px; align-items: center; flex-wrap: wrap; }

  /* --- Category groups and cards ------------------------------------------ */
  .cat-group { margin-bottom: 24px; }
  .cat-dot { width: 10px; height: 10px; border-radius: 50%; flex: 0 0 auto; }
  .grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(280px, 1fr)); gap: 12px; }
  .card.dim { opacity: .35; }
  .card-chips { margin-top: 8px; display: flex; flex-wrap: wrap; gap: 5px; }

  /* --- Editor-Karte ------------------------------------------------------- */
  .card.editor { grid-column: 1 / -1; cursor: default; border-color: var(--accent2); margin-bottom: 12px; }
  .ed-label .dot { width: 8px; height: 8px; border-radius: 50%; flex: 0 0 auto; }
  .ed-section { margin-top: 16px; }
  .cat-new {
    background: var(--bg); border: 1px dashed var(--border); border-radius: 999px;
    padding: 4px 12px; color: var(--fg); font-size: 13px; outline: none; width: 160px;
  }
  .cat-new:focus { border-color: var(--accent2); border-style: solid; }
  .chips-edit {
    display: flex; flex-wrap: wrap; gap: 6px; padding: 8px;
    background: var(--bg); border: 1px solid var(--border); border-radius: 8px;
    min-height: 42px; align-items: center; cursor: text;
  }
  .chips-edit:focus-within { border-color: var(--accent2); }
  .chips-edit .chip { display: inline-flex; align-items: center; gap: 5px; font-size: 13px; padding: 3px 7px 3px 10px; }
  .chip .x { cursor: pointer; opacity: .55; font-weight: 700; padding: 0 3px; }
  .chip .x:hover { opacity: 1; color: var(--err); }
  .chip .edit { cursor: pointer; opacity: .55; padding: 0 2px; font-size: 13px; }
  .chip .edit:hover { opacity: 1; color: var(--accent2); }
  .chip-input {
    flex: 1 1 140px; min-width: 140px; background: transparent; border: none; outline: none;
    color: var(--fg); font: 12.5px var(--mono); padding: 4px;
  }
  .rule-hint { font-size: 13px; color: var(--muted); margin-top: 5px; }
  .ed-footer { display: flex; gap: 10px; margin-top: 20px; align-items: center; }
  .ed-footer .spacer { flex: 1; }
button:not([class*="wt-"]) { display: inline-flex; align-items: center; justify-content: center; gap: 7px; min-height: 34px; padding: 5px 13px; font: 500 13px/1.3 var(--sans); color: var(--text); background: transparent; border: 1px solid var(--line); border-radius: 6px; cursor: pointer; transition: background .15s, border-color .15s, color .15s; }
button:not([class*="wt-"]):hover { background: var(--sunken); border-color: var(--muted); color: var(--strong); }
button.primary:not([class*="wt-"]), button.primary:not([class*="wt-"]):hover { background: var(--acid); border-color: var(--accent-line); color: var(--on-acid); font-weight: 600; }
button.danger:not([class*="wt-"]) { color: var(--danger); }
button.danger:not([class*="wt-"]):hover { color: var(--danger); border-color: var(--danger); }
button:disabled { opacity: .5; cursor: not-allowed; }
.toolbar { display: flex; flex-wrap: wrap; align-items: center; gap: 12px; margin-bottom: 20px; }
.toolbar .path { font: 13px/1.5 var(--mono); color: var(--muted); overflow-wrap: anywhere; }
.toolbar-actions { margin-left: auto; }
.tester, .urls-panel { margin-bottom: 16px; padding: 18px 20px; background: var(--surface); border: 1px solid var(--line); border-radius: 8px; }
.tester input[type=text], .controls input[type=search], .ed-name { width: 100%; min-height: 38px; padding: 7px 12px; color: var(--text); background: var(--ground); border: 1px solid var(--line); border-radius: 6px; outline: none; transition: border-color .15s, box-shadow .15s; }
.controls input[type=search] { flex: 1 1 240px; width: auto; background: var(--surface); }
.tester input[type=text] { font: 13px var(--mono); }
.ed-name { font-size: 18px; font-weight: 650; color: var(--strong); }
.tester input[type=text]:focus, .controls input[type=search]:focus, .ed-name:focus { border-color: var(--link); box-shadow: 0 0 0 1px var(--link); }
.test-win { padding: 3px 11px; border-radius: 6px; font-weight: 600; background: var(--acid); color: var(--on-acid); }
.test-also { padding: 2px 10px; border: 1px solid var(--line); border-radius: 6px; color: var(--muted); }
.ed-label { display: flex; gap: 8px; align-items: center; margin-bottom: 8px; font-size: 15px; font-weight: 650; color: var(--strong); }
.ed-section .ed-label { font-size: 14px; }
.urls-days { display: flex; gap: 4px; }
.day-pill, .cat-pill { display: inline-flex; align-items: center; gap: 7px; padding: 4px 11px; font-size: 13px; color: var(--muted); border: 1px solid var(--line); border-radius: 6px; cursor: pointer; transition: background .15s, border-color .15s, color .15s; }
.day-pill:hover, .cat-pill:hover { color: var(--strong); border-color: var(--muted); }
.day-pill.active { color: var(--strong); background: var(--sunken); border-color: var(--muted); font-weight: 600; }
.cat-pill.active { color: var(--on-acid); background: var(--acid); border-color: var(--accent-line); font-weight: 600; }
.cat-pill .dot { width: 9px; height: 9px; border-radius: 2px; }
.url-chip { display: inline-flex; align-items: center; gap: 7px; max-width: 100%; padding: 4px 7px 4px 10px; font: 13px var(--mono); color: var(--text); background: var(--ground); border: 1px solid var(--line); border-radius: 6px; cursor: grab; transition: border-color .15s, opacity .15s; }
.url-chip:hover { border-color: var(--muted); }
.url-chip.assigned { color: var(--muted); background: transparent; }
.topic-chip { font-family: var(--sans); }
.cat-badge.cat-proj { color: var(--purple); border: 1px solid currentColor; }
.cat-head { display: flex; align-items: center; gap: 9px; margin: 0 0 10px; font-size: 15px; font-weight: 650; color: var(--strong); transition: color .15s; }
.cat-dot { border-radius: 3px; }
.card { padding: 13px 15px; cursor: pointer; border-left: 4px solid var(--line); transition: border-color .15s, box-shadow .15s, opacity .2s; }
.card:hover { box-shadow: 0 0 0 1px var(--muted); }
.card.winner { box-shadow: 0 0 0 2px var(--accent-line); }
.card.hit { box-shadow: 0 0 0 1px var(--link); }
.card.editor { animation: editor-in .25s var(--ease); box-shadow: 0 0 0 1px var(--muted); padding: 18px 20px; }
@keyframes editor-in { from { opacity: 0; transform: translateY(-6px); } }
.card-name { font-size: 15px; font-weight: 650; color: var(--strong); overflow-wrap: anywhere; }
/* Rule chips: the square says which kind of rule, the text stays readable. */
.chip { max-width: 100%; padding: 2px 8px; font: 12px/1.5 var(--mono); color: var(--text); background: var(--ground); border: 1px solid var(--line); border-radius: 5px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.chip[class*=" t-"]::before { content: ""; display: inline-block; width: 8px; height: 8px; margin-right: 6px; border-radius: 2px; background: var(--rule); flex: none; }
.t-patterns { --rule: var(--s1); } .t-url_patterns { --rule: var(--s2); } .t-directories { --rule: var(--s3); }
.t-git_repos { --rule: var(--s4); } .t-commands { --rule: var(--s5); } .t-topics { --rule: var(--s7); }
.rule-dot { background: var(--rule); border-radius: 2px !important; }
.newcat-drop.drop-hover { border-color: var(--accent-line); color: var(--strong); box-shadow: 0 0 0 2px var(--accent-line); }
</style>
</head>
<body>
@@NAV:projects@@
<div class="toolbar">
  <span class="path" id="patPath"></span>
  <div class="toolbar-actions">
    <button id="btnRestartAgg" class="primary" title="Reload aggregator jobs">
      <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" width="14" height="14"><polyline points="23 4 23 10 17 10"/><polyline points="1 20 1 14 7 14"/><path d="M3.51 9a9 9 0 0 1 14.85-3.36L23 10M1 14l4.64 4.36A9 9 0 0 0 20.49 15"/></svg>
      <span class="btn-label">Restart Aggregator</span></button>
  </div>
</div>
<main>
  <div class="tester">
    <div class="ed-label">Test a rule</div>
    <input type="text" id="testInput" autocomplete="off" spellcheck="false"
           placeholder="Enter a window title or URL to see which project would win…">
    <div class="test-result" id="testResult"></div>
  </div>
  <div class="urls-panel">
    <div class="urls-head">
      <div class="ed-label">Visited URLs</div>
      <div class="urls-days" id="urlsDays">
        <span class="day-pill" data-days="1">Today</span>
        <span class="day-pill active" data-days="7">7 days</span>
        <span class="day-pill" data-days="30">30 days</span>
      </div>
      <label class="urls-toggle"><input type="checkbox" id="showAssigned"> show assigned</label>
    </div>
    <div class="urls-list" id="urlsList"><span class="hint" style="margin:0">Loading visited URLs…</span></div>
    <div class="rule-hint">Drag a URL onto a project to save it as a URL rule, or onto a category or “＋ New Category” to create a new project.</div>
  </div>
  <div class="urls-panel">
    <div class="urls-head">
      <div class="ed-label">Recognized topics</div>
      <div class="urls-days" id="topicsDays">
        <span class="day-pill" data-days="1">Today</span>
        <span class="day-pill active" data-days="7">7 days</span>
        <span class="day-pill" data-days="30">30 days</span>
      </div>
      <label class="urls-toggle"><input type="checkbox" id="showAssignedTopics"> show assigned</label>
    </div>
    <div class="urls-list" id="topicsList"><span class="hint" style="margin:0">Loading topics…</span></div>
    <div class="rule-hint">Drag a topic onto a project to save it as a topic rule. Sessions with that topic that would otherwise use “Other” will be assigned to the project.</div>
  </div>
  <div class="controls">
    <input type="search" id="searchInput" placeholder="Filter projects…">
    <button id="btnNew" class="primary">+ New Project</button>
  </div>
  <div class="hint">Click a project to edit its name, category, and rules. Changes are saved to project_patterns.yaml and apply on the next aggregator run.</div>
  <div id="groups"><div class="wt-loading"><div class="wt-spinner"></div><span class="wt-load-label">Loading projects…</span></div></div>
</main>
<div id="toast" class="toast"></div>

<script>
const RULE_TYPES = [
  {key: "patterns",     label: "Window Titles",    ph: "e.g. worktracker",  cls: "t-patterns",
   hint: "Matches the window title. * represents any text; entries without * are automatically wrapped as *entry*."},
  {key: "url_patterns", label: "URLs",             ph: "e.g. github.com",   cls: "t-url_patterns",
   hint: "Matches the browser URL."},
  {key: "directories",  label: "Directories",     ph: "e.g. worktracker",  cls: "t-directories",
   hint: "Folder names detected in the terminal working directory, IDE, and Finder."},
  {key: "git_repos",    label: "Git Repositories", ph: "e.g. WorkTracker", cls: "t-git_repos",
   hint: "Repository names from the collector's Git signal."},
  {key: "commands",     label: "Terminal Commands", ph: "e.g. wt *",       cls: "t-commands",
   hint: "Commands extracted from the terminal title."},
  {key: "topics",       label: "Topics",           ph: "e.g. tax return",  cls: "t-topics",
   hint: "Topics recognized by the LLM. As a fallback, matching sessions that would otherwise use “Other” are assigned to this project. * is allowed as a wildcard."},
];

// Category colors from the central pool (/api/categories); these constants
// are fallbacks until the pool has loaded.
let CAT_COLORS = {
  "Development": "#6fe28a", "Business": "#ffb347", "Creative": "var(--s5)",
  "Music": "#c792ea", "Crypto": "#f5d400", "Finance": "#4fc3d8",
  "AI": "#d4f500", "News": "#ff8a5c", "Communication": "#7aa2f7",
  "Social Media": "#5ab0f7", "Entertainment": "#ff5a8a", "Research": "#9ece6a",
};
let CAT_ALIAS = {};
function canonCat(cat) {
  if (!cat) return cat;
  return CAT_ALIAS[String(cat).toLowerCase()] || cat;
}
async function loadCatPool() {
  try {
    const d = await (await fetch("/api/categories")).json();
    const m = {};
    for (const [n, i] of Object.entries(d.tool || {})) if (i && i.color) m[n] = i.color;
    for (const [n, i] of Object.entries(d.activity || {})) if (i && i.color) m[n] = i.color;
    CAT_COLORS = m;
    CAT_ALIAS = d.alias_map || {};
  } catch (e) { /* Keep fallback colors. */ }
}
function catColor(cat) {
  cat = canonCat(cat);
  if (!cat) return "#8a95a3";
  if (CAT_COLORS[cat]) return CAT_COLORS[cat];
  let h = 0;
  for (const ch of cat) h = (h * 31 + ch.charCodeAt(0)) % 360;
  return "hsl(" + h + ", 65%, 62%)";
}

let DB = {projects: {}, categories: []};
let openName = null;   // null = no editor, "" = new project, otherwise project name
let draft = null;
let dirty = false;
let filter = "";
let testMatches = [];
let URLS = [];
let urlDays = 7;
let draggingHost = null;
let TOPICS = [];
let topicDays = 7;
let draggingTopic = null;

let toastTimer = null;
function toast(msg, kind) {
  const t = document.getElementById("toast");
  t.textContent = msg;
  t.className = "toast show " + (kind || "");
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { t.className = "toast " + (kind || ""); }, 2400);
}

async function postJSON(url, body) {
  const r = await fetch(url, {
    method: "POST",
    headers: {"Content-Type": "application/json"},
    body: JSON.stringify(body || {}),
  });
  let j = null;
  try { j = await r.json(); } catch (_) {}
  if (!r.ok || (j && j.ok === false)) {
    const err = new Error((j && j.error) || r.statusText);
    err.status = r.status;
    throw err;
  }
  return j;
}

function newDraft(name, info) {
  const rules = {};
  for (const rt of RULE_TYPES) {
    rules[rt.key] = (info && Array.isArray(info[rt.key])) ? info[rt.key].slice() : [];
  }
  return {original: name || "", name: name || "", category: (info && info.category) || "", rules};
}

function openEditor(name, preset) {
  if (openName !== null && dirty && !confirm("Discard unsaved changes?")) return;
  openName = name;
  draft = newDraft(name, name ? DB.projects[name] : null);
  dirty = false;
  if (preset) {
    if (preset.name) draft.name = preset.name;
    if (preset.category) draft.category = preset.category;
    if (preset.rules) {
      for (const k of Object.keys(preset.rules)) draft.rules[k] = preset.rules[k].slice();
    }
    dirty = true;
  }
  render();
  const ni = document.getElementById("edName");
  if (ni) { ni.focus(); ni.scrollIntoView({block: "nearest", behavior: "smooth"}); }
}

function closeEditor(force) {
  if (dirty && !force && !confirm("Discard unsaved changes?")) return;
  openName = null; draft = null; dirty = false;
  render();
}

async function saveDraft() {
  const body = {
    original_name: draft.original,
    name: draft.name.trim(),
    category: draft.category.trim(),
    rules: draft.rules,
  };
  try {
    await postJSON("/api/projects", body);
    toast("saved · " + body.name, "ok");
    openName = null; draft = null; dirty = false;
    await load();
  } catch (e) { toast("Error: " + e.message, "err"); }
}

async function deleteProject() {
  if (!draft.original) { closeEditor(true); return; }
  if (!confirm('Delete project "' + draft.original + '"?')) return;
  try {
    await postJSON("/api/projects/delete", {name: draft.original});
    toast("deleted · " + draft.original, "ok");
    openName = null; draft = null; dirty = false;
    await load();
  } catch (e) { toast("Error: " + e.message, "err"); }
}

function buildChipsEdit(rt) {
  const wrap = document.createElement("div");
  wrap.className = "chips-edit";
  const inp = document.createElement("input");
  inp.className = "chip-input";
  inp.placeholder = rt.ph;
  inp.autocomplete = "off";
  inp.spellcheck = false;

  const renderChips = () => {
    wrap.querySelectorAll(".chip").forEach(c => c.remove());
    draft.rules[rt.key].forEach((val, i) => {
      const ch = document.createElement("span");
      ch.className = "chip " + rt.cls;
      const t = document.createElement("span");
      t.textContent = val;
      ch.appendChild(t);
      const ed = document.createElement("span");
      ed.className = "edit";
      ed.textContent = "✎";
      ed.title = "edit";
      ed.addEventListener("click", (e) => {
        e.stopPropagation();
        // Move the item from the list into the input for editing.
        draft.rules[rt.key].splice(i, 1);
        dirty = true;
        inp.value = val;
        renderChips();
        inp.focus();
        inp.setSelectionRange(val.length, val.length);
      });
      ch.appendChild(ed);
      const x = document.createElement("span");
      x.className = "x";
      x.textContent = "×";
      x.title = "remove";
      x.addEventListener("click", (e) => {
        e.stopPropagation();
        draft.rules[rt.key].splice(i, 1);
        dirty = true;
        renderChips();
      });
      ch.appendChild(x);
      wrap.insertBefore(ch, inp);
    });
  };

  const add = () => {
    let v = inp.value.trim();
    if (!v) return;
    // Automatically wrap title and URL patterns that do not contain a wildcard.
    if ((rt.key === "patterns" || rt.key === "url_patterns") && !/[*?\[]/.test(v)) {
      v = "*" + v + "*";
    }
    if (!draft.rules[rt.key].includes(v)) draft.rules[rt.key].push(v);
    dirty = true;
    inp.value = "";
    renderChips();
  };

  inp.addEventListener("keydown", (e) => {
    if (e.key === "Enter" || e.key === ",") { e.preventDefault(); add(); }
    else if (e.key === "Backspace" && !inp.value && draft.rules[rt.key].length) {
      draft.rules[rt.key].pop();
      dirty = true;
      renderChips();
    }
  });
  inp.addEventListener("blur", add);
  wrap.addEventListener("click", () => inp.focus());
  wrap.appendChild(inp);
  renderChips();
  return wrap;
}

function buildEditor() {
  const card = document.createElement("div");
  card.className = "card editor";

  const nameLab = document.createElement("div");
  nameLab.className = "ed-label";
  nameLab.textContent = draft.original ? "Edit Project" : "New Project";
  card.appendChild(nameLab);
  const name = document.createElement("input");
  name.id = "edName";
  name.className = "ed-name";
  name.placeholder = "Project name";
  name.value = draft.name;
  name.autocomplete = "off";
  name.spellcheck = false;
  name.addEventListener("input", () => { draft.name = name.value; dirty = true; });
  card.appendChild(name);

  // Category pills plus free text for new categories.
  const catSec = document.createElement("div");
  catSec.className = "ed-section";
  const catLab = document.createElement("div");
  catLab.className = "ed-label";
  catLab.textContent = "Category";
  catSec.appendChild(catLab);
  const pills = document.createElement("div");
  pills.className = "cat-pills";
  const cats = DB.categories.filter(c => c);
  const catInput = document.createElement("input");
  const refreshPills = () => {
    pills.querySelectorAll(".cat-pill").forEach(p => {
      p.classList.toggle("active", p.dataset.cat === draft.category);
    });
  };
  for (const c of cats) {
    const p = document.createElement("span");
    p.className = "cat-pill";
    p.dataset.cat = c;
    const dot = document.createElement("span");
    dot.className = "dot";
    dot.style.background = catColor(c);
    p.appendChild(dot);
    p.appendChild(document.createTextNode(c));
    p.addEventListener("click", () => {
      draft.category = (draft.category === c) ? "" : c;
      dirty = true;
      catInput.value = "";
      refreshPills();
    });
    pills.appendChild(p);
  }
  catInput.type = "text";
  catInput.className = "cat-new";
  catInput.placeholder = "New category…";
  catInput.autocomplete = "off";
  if (draft.category && !cats.includes(draft.category)) catInput.value = draft.category;
  catInput.addEventListener("input", () => {
    draft.category = catInput.value.trim();
    dirty = true;
    refreshPills();
  });
  pills.appendChild(catInput);
  catSec.appendChild(pills);
  card.appendChild(catSec);
  refreshPills();

  for (const rt of RULE_TYPES) {
    const sec = document.createElement("div");
    sec.className = "ed-section";
    const lab = document.createElement("div");
    lab.className = "ed-label";
    const dot = document.createElement("span");
    dot.className = "dot rule-dot " + rt.cls;
    lab.appendChild(dot);
    lab.appendChild(document.createTextNode(rt.label));
    sec.appendChild(lab);
    sec.appendChild(buildChipsEdit(rt));
    const hint = document.createElement("div");
    hint.className = "rule-hint";
    hint.textContent = rt.hint;
    sec.appendChild(hint);
    card.appendChild(sec);
  }

  const foot = document.createElement("div");
  foot.className = "ed-footer";
  if (draft.original) {
    const del = document.createElement("button");
    del.className = "danger";
    del.textContent = "Delete";
    del.addEventListener("click", deleteProject);
    foot.appendChild(del);
  }
  const sp = document.createElement("div");
  sp.className = "spacer";
  foot.appendChild(sp);
  const cancel = document.createElement("button");
  cancel.textContent = "Cancel";
  cancel.addEventListener("click", () => closeEditor(false));
  foot.appendChild(cancel);
  const save = document.createElement("button");
  save.className = "primary";
  save.textContent = "Save";
  save.addEventListener("click", saveDraft);
  foot.appendChild(save);
  card.appendChild(foot);

  // Drop onto the open editor to add a draft URL/topic rule without saving.
  card.addEventListener("dragover", (e) => {
    if (!draggingHost && !draggingTopic) return;
    e.preventDefault();
    e.dataTransfer.dropEffect = "copy";
  });
  card.addEventListener("drop", (e) => {
    if (!draggingHost && !draggingTopic) return;
    e.preventDefault();
    if (draggingTopic) {
      if (!draft.rules.topics.includes(draggingTopic)) {
        draft.rules.topics.push(draggingTopic);
        dirty = true;
        render();
        toast("added (not saved yet) · " + draggingTopic, "ok");
      }
      return;
    }
    const pat = "*" + draggingHost + "*";
    if (!draft.rules.url_patterns.includes(pat)) {
      draft.rules.url_patterns.push(pat);
      dirty = true;
      render();
      toast("added (not saved yet) · " + pat, "ok");
    }
  });
  return card;
}

function buildCard(name, info) {
  const card = document.createElement("div");
  card.className = "card";
  card.style.borderLeftColor = catColor(info.category || "");
  const head = document.createElement("div");
  head.className = "card-name";
  head.textContent = name;
  card.appendChild(head);

  const chips = document.createElement("div");
  chips.className = "card-chips";
  const all = [];
  for (const rt of RULE_TYPES) {
    for (const v of (info[rt.key] || [])) all.push([String(v), rt.cls]);
  }
  const MAX = 7;
  for (const [v, cls] of all.slice(0, MAX)) {
    const ch = document.createElement("span");
    ch.className = "chip " + cls;
    ch.textContent = v;
    ch.title = v;
    chips.appendChild(ch);
  }
  if (all.length > MAX) {
    const m = document.createElement("span");
    m.className = "chip";
    m.textContent = "+" + (all.length - MAX);
    chips.appendChild(m);
  }
  if (!all.length) {
    const m = document.createElement("span");
    m.className = "chip";
    m.textContent = "no rules";
    chips.appendChild(m);
  }
  card.appendChild(chips);

  const idx = testMatches.findIndex(m => m.project === name);
  if (idx === 0) card.classList.add("winner");
  else if (idx > 0) card.classList.add("hit");
  else if (testMatches.length) card.classList.add("dim");

  card.addEventListener("click", () => openEditor(name));

  // Drop target for URL and topic chips from the panels.
  card.addEventListener("dragover", (e) => {
    if (!draggingHost && !draggingTopic) return;
    e.preventDefault();
    e.dataTransfer.dropEffect = "copy";
    card.classList.add("drop-hover");
  });
  card.addEventListener("dragleave", () => card.classList.remove("drop-hover"));
  card.addEventListener("drop", (e) => {
    if (!draggingHost && !draggingTopic) return;
    e.preventDefault();
    card.classList.remove("drop-hover");
    if (draggingTopic) addTopicToProject(name, draggingTopic);
    else addUrlToProject(name, draggingHost);
  });
  return card;
}

function groupProjects() {
  const groups = new Map();
  for (const [name, info] of Object.entries(DB.projects)) {
    // Group by canonical pool category; Other/empty goes into Uncategorized.
    let cat = canonCat((info && info.category) || "");
    if (!cat || cat === "Other") cat = "Uncategorized";
    if (!groups.has(cat)) groups.set(cat, []);
    groups.get(cat).push(name);
  }
  const keys = [...groups.keys()].sort((a, b) => {
    const ua = a === "Uncategorized", ub = b === "Uncategorized";
    if (ua !== ub) return ua ? 1 : -1;
    return a.localeCompare(b, "en", {sensitivity: "base"});
  });
  return keys.map(k => [k, groups.get(k).sort((a, b) => a.localeCompare(b, "en", {sensitivity: "base"}))]);
}

function passesFilter(name, info) {
  if (!filter) return true;
  const f = filter.toLowerCase();
  if (name.toLowerCase().includes(f)) return true;
  if (String(info.category || "").toLowerCase().includes(f)) return true;
  for (const rt of RULE_TYPES) {
    for (const v of (info[rt.key] || [])) {
      if (String(v).toLowerCase().includes(f)) return true;
    }
  }
  return false;
}

function render() {
  const root = document.getElementById("groups");
  root.innerHTML = "";
  if (openName === "" && draft) root.appendChild(buildEditor());

  let total = 0, shown = 0;
  for (const [cat, names] of groupProjects()) {
    total += names.length;
    const vis = names.filter(n => passesFilter(n, DB.projects[n] || {}));
    if (!vis.length) continue;
    shown += vis.length;
    const g = document.createElement("div");
    g.className = "cat-group";
    const h = document.createElement("div");
    h.className = "cat-head";
    const dot = document.createElement("span");
    dot.className = "cat-dot";
    dot.style.background = catColor(cat);
    h.appendChild(dot);
    h.appendChild(document.createTextNode((cat === "Uncategorized" ? "No Category" : cat) + " · " + vis.length));
    // Dropping a URL on a category creates a new project in that category.
    h.addEventListener("dragover", (e) => {
      if (!draggingHost) return;
      e.preventDefault();
      e.dataTransfer.dropEffect = "copy";
      h.classList.add("cat-drop-hover");
    });
    h.addEventListener("dragleave", () => h.classList.remove("cat-drop-hover"));
    h.addEventListener("drop", (e) => {
      if (!draggingHost) return;
      e.preventDefault();
      h.classList.remove("cat-drop-hover");
      newProjectFromHost(draggingHost, cat === "Uncategorized" ? "" : cat);
    });
    g.appendChild(h);
    const grid = document.createElement("div");
    grid.className = "grid";
    for (const n of vis) {
      if (openName === n && draft) grid.appendChild(buildEditor());
      else grid.appendChild(buildCard(n, DB.projects[n] || {}));
    }
    g.appendChild(grid);
    root.appendChild(g);
  }
  if (!shown && openName === null) {
    const e = document.createElement("div");
    e.className = "hint";
    e.textContent = total
      ? "No projects match the filter."
      : "No projects yet — start with “+ New Project”.";
    root.appendChild(e);
  }
  // New-category drop zone, visible only while dragging a URL.
  const ncz = document.createElement("div");
  ncz.className = "newcat-drop";
  ncz.textContent = "＋ New Category from URL";
  ncz.addEventListener("dragover", (e) => {
    if (!draggingHost) return;
    e.preventDefault();
    e.dataTransfer.dropEffect = "copy";
    ncz.classList.add("drop-hover");
  });
  ncz.addEventListener("dragleave", () => ncz.classList.remove("drop-hover"));
  ncz.addEventListener("drop", (e) => {
    if (!draggingHost) return;
    e.preventDefault();
    ncz.classList.remove("drop-hover");
    newProjectFromHost(draggingHost, "");   // Empty category focuses the free-text field.
  });
  root.appendChild(ncz);
  const pc = document.getElementById("proj-count");
  if (pc) pc.textContent = total;
}

let testTimer = null;
async function runTest() {
  const text = document.getElementById("testInput").value.trim();
  const res = document.getElementById("testResult");
  if (!text) {
    testMatches = [];
    res.innerHTML = "";
    render();
    return;
  }
  try {
    const j = await postJSON("/api/projects/match", {text});
    testMatches = j.matches || [];
  } catch (e) {
    testMatches = [];
  }
  res.innerHTML = "";
  if (!testMatches.length) {
    const s = document.createElement("span");
    s.className = "test-none";
    s.textContent = "no match — would use “Other”";
    res.appendChild(s);
  } else {
    const w = testMatches[0];
    const s = document.createElement("span");
    s.className = "test-win";
    s.textContent = "→ " + w.project;
    res.appendChild(s);
    const d = document.createElement("span");
    d.className = "test-detail";
    d.textContent = (w.field === "patterns" ? "Title pattern " : "URL pattern ") + w.pattern;
    res.appendChild(d);
    for (const m of testMatches.slice(1, 5)) {
      const a = document.createElement("span");
      a.className = "test-also";
      a.textContent = m.project;
      a.title = m.pattern;
      res.appendChild(a);
    }
    if (testMatches.length > 5) {
      const a = document.createElement("span");
      a.className = "test-also";
      a.textContent = "+" + (testMatches.length - 5);
      res.appendChild(a);
    }
  }
  render();
}

document.getElementById("testInput").addEventListener("input", () => {
  clearTimeout(testTimer);
  testTimer = setTimeout(runTest, 250);
});
document.getElementById("searchInput").addEventListener("input", (e) => {
  filter = e.target.value.trim();
  render();
});
// ---- Visited URLs: load, render, drag and drop -----------------------------

function suggestName(host) {
  // "business.apple.com" → "Business Apple", "korodrogerie.de" → "Korodrogerie"
  const parts = host.split(".");
  if (parts.length > 1) parts.pop();
  return parts
    .filter(p => p)
    .map(p => p.charAt(0).toUpperCase() + p.slice(1))
    .join(" ") || host;
}

async function addUrlToProject(projName, host) {
  const info = DB.projects[projName];
  if (!info) return;
  const rules = {};
  for (const rt of RULE_TYPES) {
    rules[rt.key] = Array.isArray(info[rt.key]) ? info[rt.key].slice() : [];
  }
  const pat = "*" + host + "*";
  if (rules.url_patterns.includes(pat)) {
    toast(pat + ' already exists in "' + projName + '"', "err");
    return;
  }
  rules.url_patterns.push(pat);
  try {
    await postJSON("/api/projects", {
      original_name: projName, name: projName,
      category: info.category || "", rules,
    });
    toast(pat + " → " + projName, "ok");
    await load();
    await loadUrls();
  } catch (e) { toast("Error: " + e.message, "err"); }
}

async function addTopicToProject(projName, topic) {
  const info = DB.projects[projName];
  if (!info) return;
  const rules = {};
  for (const rt of RULE_TYPES) {
    rules[rt.key] = Array.isArray(info[rt.key]) ? info[rt.key].slice() : [];
  }
  if (rules.topics.includes(topic)) {
    toast('"' + topic + '" already exists in "' + projName + '"', "err");
    return;
  }
  rules.topics.push(topic);
  try {
    await postJSON("/api/projects", {
      original_name: projName, name: projName,
      category: info.category || "", rules,
    });
    toast("„" + topic + "“ → " + projName, "ok");
    await load();
    await loadTopics();
  } catch (e) { toast("Error: " + e.message, "err"); }
}

function newProjectFromHost(host, category) {
  const pat = "*" + host + "*";
  const preset = {name: suggestName(host), rules: {patterns: [pat], url_patterns: [pat]}};
  if (category) preset.category = category;
  openEditor("", preset);
  window.scrollTo({top: 0, behavior: "smooth"});
  // Without a preset category, focus the category free-text field.
  if (!category) {
    setTimeout(() => {
      const ci = document.querySelector(".card.editor .cat-new");
      if (ci) ci.focus();
    }, 60);
  }
}

// Category badge: kind = project category or web/app category.
function catBadge(text, kind) {
  const b = document.createElement("span");
  b.className = "cat-badge cat-" + kind;
  b.textContent = text;
  b.title = kind === "proj" ? "Project Category" : "Web/App Category";
  return b;
}

// X button: permanently ignore a topic/host, persisted server-side.
function makeDeleteBtn(type, value, onDone) {
  const x = document.createElement("span");
  x.className = "u-del";
  x.textContent = "×";
  x.title = "Permanently hide " + (type === "url" ? "host" : "topic");
  x.addEventListener("click", async (e) => {
    e.stopPropagation();
    try {
      await fetch("/api/projects/ignore", {
        method: "POST",
        headers: {"Content-Type": "application/json"},
        body: JSON.stringify({type, value}),
      });
    } catch (err) { /* Hide client-side even if persistence fails. */ }
    onDone();
  });
  return x;
}

function renderUrls() {
  const list = document.getElementById("urlsList");
  const showAssigned = document.getElementById("showAssigned").checked;
  list.innerHTML = "";
  const visible = URLS.filter(u => showAssigned || !u.project);
  if (!visible.length) {
    const s = document.createElement("span");
    s.className = "hint";
    s.style.margin = "0";
    s.textContent = URLS.length
      ? "All visited URLs are already assigned to a project."
      : "No visited URLs found in this period.";
    list.appendChild(s);
    return;
  }
  for (const u of visible) {
    const chip = document.createElement("span");
    chip.className = "url-chip" + (u.project ? " assigned" : "");
    chip.draggable = true;
    const tparts = ["≈ " + (u.minutes < 1 ? "<1" : u.minutes) + " min in browser"];
    if (u.sample_title) tparts.push("last: " + u.sample_title);
    if (u.project) tparts.push("assigned: " + u.project);
    chip.title = tparts.join("\n");

    const host = document.createElement("span");
    host.className = "u-host";
    host.textContent = u.host;
    chip.appendChild(host);
    const cnt = document.createElement("span");
    cnt.className = "u-count";
    cnt.textContent = (u.minutes < 1 ? "<1" : u.minutes) + "m";
    chip.appendChild(cnt);
    if (u.project) {
      const pr = document.createElement("span");
      pr.className = "u-proj";
      pr.textContent = "→ " + u.project;
      chip.appendChild(pr);
    }
    if (u.project_category) chip.appendChild(catBadge(u.project_category, "proj"));
    if (u.web_category) chip.appendChild(catBadge(u.web_category, "web"));
    const add = document.createElement("span");
    add.className = "u-add";
    add.textContent = "+";
    add.title = "New project from " + u.host;
    add.addEventListener("click", (e) => { e.stopPropagation(); newProjectFromHost(u.host); });
    chip.appendChild(add);
    chip.appendChild(makeDeleteBtn("url", u.host, () => {
      URLS = URLS.filter(x => x.host !== u.host);
      renderUrls();
    }));

    chip.addEventListener("dragstart", (e) => {
      draggingHost = u.host;
      chip.classList.add("dragging");
      document.body.classList.add("dragging-url");
      e.dataTransfer.effectAllowed = "copy";
      e.dataTransfer.setData("text/plain", u.host);
    });
    chip.addEventListener("dragend", () => {
      draggingHost = null;
      chip.classList.remove("dragging");
      document.body.classList.remove("dragging-url");
      document.querySelectorAll(".drop-hover").forEach(el => el.classList.remove("drop-hover"));
    });
    list.appendChild(chip);
  }
}

async function loadUrls() {
  try {
    const r = await fetch("/api/projects/visited-urls?days=" + urlDays);
    URLS = (await r.json()).urls || [];
  } catch (e) {
    URLS = [];
  }
  renderUrls();
}

document.getElementById("urlsDays").addEventListener("click", (e) => {
  const pill = e.target.closest(".day-pill");
  if (!pill) return;
  urlDays = parseInt(pill.dataset.days, 10);
  document.querySelectorAll("#urlsDays .day-pill").forEach(p => p.classList.toggle("active", p === pill));
  document.getElementById("urlsList").innerHTML = '<span class="hint" style="margin:0">Loading…</span>';
  loadUrls();
});
document.getElementById("showAssigned").addEventListener("change", renderUrls);

// ---- Recognized topics: load, render, drag and drop ------------------------
function renderTopics() {
  const list = document.getElementById("topicsList");
  const showAssigned = document.getElementById("showAssignedTopics").checked;
  list.innerHTML = "";
  const visible = TOPICS.filter(t => showAssigned || !t.project);
  if (!visible.length) {
    const s = document.createElement("span");
    s.className = "hint";
    s.style.margin = "0";
    s.textContent = TOPICS.length
      ? "All recognized topics are already assigned to a project."
      : "No topics found in this period. Topics are generated by the local LLM during aggregation.";
    list.appendChild(s);
    return;
  }
  for (const t of visible) {
    const chip = document.createElement("span");
    chip.className = "url-chip topic-chip" + (t.project ? " assigned" : "");
    chip.draggable = true;
    const tparts = ["≈ " + (t.minutes < 1 ? "<1" : t.minutes) + " min"];
    if (t.topic_long) tparts.push(t.topic_long);
    if (t.project) tparts.push("assigned: " + t.project);
    else if (t.observed_project) tparts.push("most recently: " + t.observed_project);
    chip.title = tparts.join("\n");

    const name = document.createElement("span");
    name.className = "u-host";
    name.textContent = t.topic;
    chip.appendChild(name);
    const cnt = document.createElement("span");
    cnt.className = "u-count";
    cnt.textContent = (t.minutes < 1 ? "<1" : t.minutes) + "m";
    chip.appendChild(cnt);
    if (t.project) {
      const pr = document.createElement("span");
      pr.className = "u-proj clickable";
      pr.textContent = "→ " + t.project;
      pr.title = 'Assign topic "' + t.topic + '" to "' + t.project + '" again';
      pr.draggable = false;
      pr.addEventListener("click", (e) => { e.stopPropagation(); addTopicToProject(t.project, t.topic); });
      chip.appendChild(pr);
    } else if (t.observed_project) {
      const ob = document.createElement("span");
      ob.className = "u-obs clickable";
      ob.textContent = "≈ " + t.observed_project;
      ob.title = 'Assign topic "' + t.topic + '" to project "' + t.observed_project + '"';
      ob.draggable = false;
      ob.addEventListener("click", (e) => { e.stopPropagation(); addTopicToProject(t.observed_project, t.topic); });
      chip.appendChild(ob);
    }
    if (t.project_category) chip.appendChild(catBadge(t.project_category, "proj"));
    // Pool category (project → web → tool bridge) instead of raw app category.
    else if (t.category) chip.appendChild(catBadge(t.category, "web"));
    else if (t.app_category) chip.appendChild(catBadge(t.app_category, "web"));
    chip.appendChild(makeDeleteBtn("topic", t.topic, () => {
      TOPICS = TOPICS.filter(x => x.topic !== t.topic);
      renderTopics();
    }));

    chip.addEventListener("dragstart", (e) => {
      draggingTopic = t.topic;
      chip.classList.add("dragging");
      document.body.classList.add("dragging-topic");
      e.dataTransfer.effectAllowed = "copy";
      e.dataTransfer.setData("text/plain", t.topic);
    });
    chip.addEventListener("dragend", () => {
      draggingTopic = null;
      chip.classList.remove("dragging");
      document.body.classList.remove("dragging-topic");
      document.querySelectorAll(".drop-hover").forEach(el => el.classList.remove("drop-hover"));
    });
    list.appendChild(chip);
  }
}

async function loadTopics() {
  try {
    const r = await fetch("/api/projects/recognized-topics?days=" + topicDays);
    TOPICS = (await r.json()).topics || [];
  } catch (e) {
    TOPICS = [];
  }
  renderTopics();
}

document.getElementById("topicsDays").addEventListener("click", (e) => {
  const pill = e.target.closest(".day-pill");
  if (!pill) return;
  topicDays = parseInt(pill.dataset.days, 10);
  document.querySelectorAll("#topicsDays .day-pill").forEach(p => p.classList.toggle("active", p === pill));
  document.getElementById("topicsList").innerHTML = '<span class="hint" style="margin:0">Loading…</span>';
  loadTopics();
});
document.getElementById("showAssignedTopics").addEventListener("change", renderTopics);

const btnNew = document.getElementById("btnNew");
btnNew.addEventListener("click", () => openEditor(""));
// + New Project is also a drop target for URL chips.
btnNew.addEventListener("dragover", (e) => {
  if (!draggingHost) return;
  e.preventDefault();
  e.dataTransfer.dropEffect = "copy";
  btnNew.classList.add("drop-hover");
});
btnNew.addEventListener("dragleave", () => btnNew.classList.remove("drop-hover"));
btnNew.addEventListener("drop", (e) => {
  if (!draggingHost) return;
  e.preventDefault();
  btnNew.classList.remove("drop-hover");
  newProjectFromHost(draggingHost);
});

document.addEventListener("keydown", (e) => {
  if (e.key === "Escape" && openName !== null) closeEditor(false);
});
document.getElementById("btnRestartAgg").addEventListener("click", async (e) => {
  const btn = e.currentTarget;
  const lab = btn.querySelector(".btn-label");
  const orig = lab.textContent;
  btn.disabled = true;
  lab.textContent = "…restarting";
  try {
    await postJSON("/api/config/restart/aggregator", {});
    toast("Aggregator restarted", "ok");
  } catch (err) {
    toast("Restart failed: " + err.message, "err");
  } finally {
    btn.disabled = false;
    lab.textContent = orig;
  }
});

async function load() {
  let data;
  try {
    const r = await fetch("/api/projects");
    data = await r.json();
  } catch (e) {
    document.getElementById("groups").innerHTML =
      '<div class="hint" style="color:var(--err)">Error loading: ' + e.message + "</div>";
    return;
  }
  DB = data;
  document.getElementById("patPath").textContent = data.patterns_path || "";
  render();
}

// Load pool colors and aliases before the first render.
loadCatPool().finally(() => {
  load();
  loadUrls();
  loadTopics();
});
</script>
</body>
</html>"""


# ---------------------------------------------------------------------------
# Shared navbar — one source injected into every template
# ---------------------------------------------------------------------------
# Read the WorkTracker version once. Single source of truth is the shipped
# config.default.yaml (bumped per release); the user config.yaml is only a
# fallback, since it is bootstrapped once and may carry a stale version.
def _wt_version() -> str:
    for f in (CONFIG_DEFAULT_FILE, CONFIG_FILE):
        try:
            v = (yaml.safe_load(f.read_text()) or {}).get("version")
            if v:
                return "v" + str(v)
        except Exception:
            pass
    return ""


WT_VERSION = _wt_version()

def _asset(name: str) -> str:
    """URL of a file in daemon/static, versioned so browsers pick up changes."""
    f = Path(__file__).resolve().parent / "static" / name
    version = int(f.stat().st_mtime) if f.exists() else 0
    return f"/static/{name}?v={version}"


# Shared <head> content. The theme is applied before the first paint so the
# saved mode shows without flicker; wtToggleTheme() emits wt-theme so pages
# with canvas charts can redraw. Page styles follow and may extend wt.css.
HEAD = """<script>
(function(){
  var root = document.documentElement, saved = null;
  try { saved = localStorage.getItem('wt_theme'); } catch(e) {}
  root.setAttribute('data-theme', saved === 'light' ? 'light' : 'dark');
  window.wtToggleTheme = function(){
    var next = root.getAttribute('data-theme') === 'light' ? 'dark' : 'light';
    root.setAttribute('data-theme', next);
    try { localStorage.setItem('wt_theme', next); } catch(e) {}
    window.dispatchEvent(new CustomEvent('wt-theme', {detail: next}));
  };
})();
</script>
<link rel="stylesheet" href="%s">
<script src="%s"></script>
""" % (_asset("wt.css"), _asset("wt.js"))

_NAV_ITEMS = [
    ("dashboard", "/", "Dashboard"),
    ("explore", "/explore", "Explore"),
    ("statistics", "/statistics", "Statistics"),
    ("screenshots", "/screenshots", "Screenshots"),
    ("projects", "/projects", "Projects"),
    ("config", "/config", "Config"),
]


# Sun/moon icons for the theme toggle (Feather style, currentColor)
_THEME_BTN = (
    '<button class="wt-theme-btn" type="button" onclick="wtToggleTheme()"'
    ' title="Toggle light/dark mode" aria-label="Toggle theme">'
    '<svg class="ico-moon" viewBox="0 0 24 24" fill="none" stroke="currentColor"'
    ' stroke-width="2" stroke-linecap="round" stroke-linejoin="round" width="15" height="15">'
    '<path d="M21 12.79A9 9 0 1 1 11.21 3 7 7 0 0 0 21 12.79z"/></svg>'
    '<svg class="ico-sun" viewBox="0 0 24 24" fill="none" stroke="currentColor"'
    ' stroke-width="2" stroke-linecap="round" stroke-linejoin="round" width="15" height="15">'
    '<circle cx="12" cy="12" r="5"/><line x1="12" y1="1" x2="12" y2="3"/>'
    '<line x1="12" y1="21" x2="12" y2="23"/><line x1="4.22" y1="4.22" x2="5.64" y2="5.64"/>'
    '<line x1="18.36" y1="18.36" x2="19.78" y2="19.78"/><line x1="1" y1="12" x2="3" y2="12"/>'
    '<line x1="21" y1="12" x2="23" y2="12"/><line x1="4.22" y1="19.78" x2="5.64" y2="18.36"/>'
    '<line x1="18.36" y1="5.64" x2="19.78" y2="4.22"/></svg>'
    '</button>'
)


def _navbar(active, right=""):
    links = "".join(
        '<a class="wt-link{cls}" href="{href}"{cur}>{label}</a>'.format(
            cls=" active" if key == active else "", href=href, label=label,
            cur=' aria-current="page"' if key == active else "",
        )
        for key, href, label in _NAV_ITEMS
    )
    ver = ('<span class="ver">' + WT_VERSION + "</span>") if WT_VERSION else ""
    brand = (
        '<a class="wt-brand" href="/">'
        'WORK<span class="colon">:</span>TRACKER' + ver + "</a>"
    )
    return (
        '<nav class="wt-nav" aria-label="Main">'
        + brand
        + '<div class="wt-links">' + links + "</div>"
        + '<div class="wt-right">' + right + "</div>"
        + _THEME_BTN
        + "</nav>"
    )


# Per-page content of the right navbar side (previously in the individual headers)
_NAV_RIGHT = {
    "dashboard": (
        '<span class="wt-live" id="live-state"><span class="dot"></span><span id="clock">–</span>'
        '<span class="drain"><i id="rf-bar"></i></span></span>'
        '<span><span id="snap-count">–</span> snapshots</span>'
    ),
    "explore": '<span id="status-text"></span>',
    "statistics": '<span id="clock">—</span>',
    "screenshots": (
        '<div class="dp" id="dp">'
        '<button class="dp-trigger" id="dp-trigger" type="button">'
        '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" width="14" height="14">'
        '<rect x="3" y="4" width="18" height="18" rx="2"/><line x1="16" y1="2" x2="16" y2="6"/>'
        '<line x1="8" y1="2" x2="8" y2="6"/><line x1="3" y1="10" x2="21" y2="10"/></svg>'
        '<span id="dp-label">—</span></button>'
        '<div class="dp-pop" id="dp-pop" hidden>'
        '<div class="dp-head">'
        '<button class="dp-nav" id="dp-prev" type="button">&lsaquo;</button>'
        '<span class="dp-title" id="dp-title"></span>'
        '<button class="dp-nav" id="dp-next" type="button">&rsaquo;</button>'
        '</div>'
        '<div class="dp-weekdays"><span>Mon</span><span>Tue</span><span>Wed</span>'
        '<span>Thu</span><span>Fri</span><span>Sat</span><span>Sun</span></div>'
        '<div class="dp-grid" id="dp-grid"></div>'
        '</div></div>'
        '<button class="dp-trigger movie-trigger" id="movie-trigger" type="button" '
        'title="Play selected day as a 25 FPS Screenshot Movie" disabled>'
        '<svg viewBox="0 0 24 24" width="14" height="14" aria-hidden="true">'
        '<polygon points="7 4 20 12 7 20 7 4"/></svg>'
        '<span>Play</span></button>'
        '<button class="dp-trigger" id="skip-btn" type="button" '
        'title="Edit screenshot skip rules">'
        '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" width="14" height="14">'
        '<line x1="4" y1="21" x2="4" y2="14"/><line x1="4" y1="10" x2="4" y2="3"/>'
        '<line x1="12" y1="21" x2="12" y2="12"/><line x1="12" y1="8" x2="12" y2="3"/>'
        '<line x1="20" y1="21" x2="20" y2="16"/><line x1="20" y1="12" x2="20" y2="3"/>'
        '<line x1="1" y1="14" x2="7" y2="14"/><line x1="9" y1="8" x2="15" y2="8"/>'
        '<line x1="17" y1="16" x2="23" y2="16"/></svg>'
        '<span>Skip rules</span></button>'
        '<span class="summary" id="summary"></span>'
    ),
    "projects": '<span><span id="proj-count">–</span> projects</span>',
    "config": "",
}

# Buttons in the header of the config page.
CONFIG_TOOLBAR = (
    '<div class="cfg-toolbar">'
    '<button type="button" class="btn" id="btnOpenUser"><span class="btn-label">Open config.yaml</span></button>'
    '<button type="button" class="btn" id="btnOpenDefault"><span class="btn-label">Open config.default.yaml</span></button>'
    '<button type="button" class="btn" id="btnRestartCol"><span class="btn-label">Restart collector</span></button>'
    '<button type="button" class="btn" id="btnRestartAgg"><span class="btn-label">Restart aggregator</span></button>'
    '</div>'
)


def _inject_navbar(html, page):
    html = html.replace("<style>", HEAD + "<style>", 1)
    return html.replace("@@NAV:%s@@" % page, _navbar(page, _NAV_RIGHT[page]))


HTML = _inject_navbar(HTML, "dashboard")
EXPLORE_HTML = _inject_navbar(EXPLORE_HTML, "explore")
STATS_HTML = _inject_navbar(STATS_HTML, "statistics")
SCREENSHOTS_HTML = _inject_navbar(SCREENSHOTS_HTML, "screenshots")
PROJECTS_HTML = _inject_navbar(PROJECTS_HTML, "projects")
CONFIG_HTML = _inject_navbar(CONFIG_HTML, "config")
CONFIG_HTML = CONFIG_HTML.replace("@@CFG_TOOLBAR@@", CONFIG_TOOLBAR)


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "7880"))
    app.run(host="127.0.0.1", port=port, debug=False)
