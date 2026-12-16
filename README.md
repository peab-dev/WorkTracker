# WORK:TRACKER

Automatic activity tracker for macOS — captures what you work on every 10 seconds, aggregates it into sessions, and generates daily/weekly/monthly summaries with AI-powered analysis.

Built for macOS (Apple Silicon), designed as a fully local, private productivity tool.

![Version](https://img.shields.io/badge/version-0.3.2-brightgreen)
![Status](https://img.shields.io/badge/status-public%20beta-blue)
![Platform](https://img.shields.io/badge/platform-macOS-lightgrey)
![License](https://img.shields.io/badge/license-open%20source-green)

`Runs Locally` · `Open Source` · `No Blackbox` · `App Tracking` · `Flow Insights`


[Go to Full Documentation](https://peab.at/work-tracker/docs/index.html)


---

## Quick Start

### 1. Install

```bash
git clone https://github.com/peab-dev/WorkTracker.git
cd WorkTracker
./install.sh
```

### 2. Grant Permissions

Grant permissions in **macOS Settings → Privacy & Security → Accessibility + Screen Recording** to Terminal.

### 3. Run

```bash
source ~/.zshrc   # or: wtrl
wt status
```

---

## Features

### Core
- macOS app + activity tracking
- Sessions, intensity, and reports
- Daily / weekly / monthly aggregation

### Project Detection
- Combines git repos, folders, file names, window titles, URLs and calendar events
- Projects can have areas (e.g. `Shop`, `Blog`); websites and tools count as activities, not projects
- Optional: assign Claude and ChatGPT/Codex windows to projects from their local logs, and report agent time separately from your own work time
- Web dashboard with day explorer, statistics, and screenshot browser

### Configure in the Browser
- `/projects` — visual editor for project patterns (drag & drop visited URLs, live match test)
- `/config` — documented config editor with service start/stop/restart
- Shared category pool: same names and colors across reports and dashboards

### Local-First
- Runs entirely on your Mac
- No black box, no fees
- Your data stays local
- Claude Code / Codex logs are read only if you enable it, and no prompt text is stored
- Screenshot privacy rules: block capture per URL, project, or category

### Optional: AI Power Up
Level up your Work:Tracker output. Uncover unseen activity patterns & time-wastings with the power of AI. Connect local LLMs of your choice & improve your workflow.

---

## Useful Commands

| Command      | Description                          |
|--------------|--------------------------------------|
| `wt status`  | Show service status and latest data  |
| `wt daily`   | Run daily aggregation now            |
| `wt web`     | Start the local web dashboard        |

---

## Made in Austria

WorkTracker v0.3.2 — made with <3 by [peab.at](https://peab.at)

---

[Go to Full Documentation](https://peab.at/work-tracker/docs/index.html)


