<p align="center">
  <a href="https://peab.at/work-tracker/docs/index.html">
    <picture>
      <source media="(prefers-color-scheme: dark)" srcset="docs/assets/day-dark.svg">
      <img src="docs/assets/day-light.svg" alt="WorkTracker: an example day, with your own time by project above and agent time below" width="100%">
    </picture>
  </a>
</p>

# WorkTracker

WorkTracker records what you do on your Mac every few seconds and turns it into daily, weekly and monthly reports by project. It runs on your Mac, and your data stays there.

[Documentation](https://peab.at/work-tracker/docs/index.html) | [Quick start](#quick-start) | [Privacy](#privacy) | [Releases](https://github.com/peab-dev/WorkTracker/releases)

![Version 0.3.2](https://img.shields.io/badge/version-0.3.2-d4f500)
![Public beta](https://img.shields.io/badge/status-public%20beta-4fc3d8)
![macOS](https://img.shields.io/badge/platform-macOS-5c707c)
[![MIT License](https://img.shields.io/badge/license-MIT-5c707c)](LICENSE)

## Quick start

You need macOS and Python 3.9 or newer. The installer offers to set up Python if it is missing.

```bash
git clone https://github.com/peab-dev/WorkTracker.git
cd WorkTracker
./install.sh
```

Then open **System Settings → Privacy & Security** and allow your terminal app under **Accessibility** and **Screen Recording**. Both are required. Quit and reopen the terminal, then check that everything runs:

```bash
wt status
```

> [!IMPORTANT]
> Clipboard contents are recorded by default. Read [Privacy](#privacy) before you start.

## What you get

**Reports by project.** Markdown files for every day, week and month: time per project, focus sessions, apps, websites and a full timeline. An example:

| Project | Time | Share |
|---|---|---|
| Web shop | 5h 00min | 52% |
| ↳ Storefront | 4h 15min | |
| ↳ Newsletter | 45min | |
| Mobile app | 1h 45min | 18% |
| Side project | 1h 30min | 16% |

**Project detection.** Git repos, folders, file names, window titles, URLs and calendar events decide which project a window belongs to. Websites and tools count as activities, and anything uncertain is listed as unclear instead of being guessed.

**Agent time.** If you use Claude Code or Codex, WorkTracker can assign their windows to the right project and show how long agents worked. That time is listed separately and never added to your own.

**Dashboards.** A web dashboard with day explorer, statistics and screenshots, a terminal dashboard and a menu bar widget. Project rules and settings can be edited in the browser.

**Local AI, if you want it.** Connect LM Studio or Ollama to give each session a short topic.

## Privacy

Everything is stored as plain files in `~/WorkTracker`. A new installation starts with these settings, which you can change in `daemon/config.yaml`:

| Data | Default | Setting |
|---|---|---|
| Active app and window titles | On | always recorded |
| Typed text | Off | `track_keystroke_content` |
| Clipboard text | **On** | `track_clipboard_content` |
| Browser URLs | On | `track_browser_urls` |
| Calendar events | On | `track_calendar` |
| Screenshots | Off | `screenshot.enabled` |
| Claude Code and Codex logs | Off | `agent_activity.enabled` |
| Local AI models | Off | `topic_llm.enabled`, `motivation_llm.enabled` |

Typed text can include passwords and private messages, so it is off in new installations. Versions up to 0.3.2 switched it on: if you installed one of them, set `track_keystroke_content: false` under `collector` and run `wt restart`.

Screenshots can be blocked by app, website, project or category, and paused while you are away.

## Commands

| Command | What it does |
|---|---|
| `wt status` | Show services, recorded data and latest reports |
| `wt daily` | Create today's report now |
| `wt web` | Start the web dashboard at `http://127.0.0.1:7880` |
| `wt menubar` | Start the menu bar widget |
| `wt restart` | Restart the collector after changing settings |
| `wt docs` | Open the documentation |

Reports are created automatically at 22:00 and completed at 00:10. All commands are listed in the [documentation](https://peab.at/work-tracker/docs/index.html#commands).

## Updating

```bash
cd ~/WorkTracker
git checkout -- launchd   # generated files, rebuilt by the installer
git pull
./install.sh
```

Your settings, project rules and recorded data are kept.

## Development

```bash
daemon/.venv/bin/python -m unittest discover daemon/tests
```

Bug reports and ideas are welcome in the [issues](https://github.com/peab-dev/WorkTracker/issues).

## License

WorkTracker is open source under the [MIT License](LICENSE).

---

Made in Austria by [peab.at](https://peab.at)
