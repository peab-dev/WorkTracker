"""Signals from Claude Code and Codex logs. Run: python -m unittest discover daemon/tests"""
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

os.environ["HOME"] = tempfile.mkdtemp(prefix="wt-test-")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agent_activity import AgentActivity, merge_intervals, project_folder  # noqa: E402

T0 = datetime(2026, 12, 16, 10, 0, tzinfo=timezone.utc).timestamp()
ROOTS = ("ClaudeProjects",)


def event(minute, kind, cwd, **extra):
    ts = datetime.fromtimestamp(T0 + minute * 60, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    return {"type": kind, "timestamp": ts, "cwd": cwd, "message": {"content": "SECRET"}, **extra}


class Logs(unittest.TestCase):
    def setUp(self):
        self.home = Path(tempfile.mkdtemp(prefix="wt-home-"))
        self.a, self.b = (str(self.home / "ClaudeProjects" / n) for n in "ab")

    def claude(self, name, events):
        d = self.home / ".claude" / "projects" / "x"
        d.mkdir(parents=True, exist_ok=True)
        (d / f"{name}.jsonl").write_text("\n".join(["not json", *map(json.dumps, events)]))

    def activity(self):
        return AgentActivity(T0 - 36000, T0 + 36000, home=self.home)

    def test_nearest_prompt_decides(self):
        self.claude("1", [event(0, "user", self.a), event(20, "user", self.b)])
        act = self.activity()
        at = lambda m: act.folder_for("Claude", "Claude", T0 + m * 60)  # noqa: E731
        self.assertEqual((at(5), at(16), at(19)), (self.a, self.b, self.b))
        self.assertEqual((at(12), at(-10), at(40)), ("", "", ""))
        self.assertEqual(act.folder_for("Safari", "Claude", T0), "")

    def test_automatic_messages_are_no_prompts(self):
        result = event(0, "user", self.a)
        result["message"]["content"] = [{"type": "tool_result"}]
        self.claude("1", [result, event(0, "user", self.a, isMeta=True), event(0, "user", self.a, isSidechain=True),
                          event(0, "user", self.a, origin={"kind": "task-notification"})])
        self.assertEqual(self.activity().folder_for("Claude", "Claude", T0), "")

    def test_agent_time_excludes_waiting_and_counts_parallel_once(self):
        self.claude("1", [event(0, "user", self.a), event(5, "assistant", self.a),
                          event(9, "user", self.a), event(11, "assistant", self.a),
                          event(60, "assistant", self.a)])
        self.claude("2", [event(3, "user", self.a), event(7, "assistant", self.a)])
        total = sum(b - a for a, b in self.activity().agent_intervals()[self.a])
        self.assertEqual(total, 9 * 60)  # 0-7 and 9-11

    def test_codex_thread_title_and_turns(self):
        codex = self.home / ".codex"
        codex.mkdir()
        rollout = codex / "r.jsonl"
        rollout.write_text(json.dumps({"payload": {"type": "task_complete", "started_at": T0, "completed_at": T0 + 90}}))
        con = sqlite3.connect(codex / "state_5.sqlite")
        con.execute("CREATE TABLE threads (id, title, name, cwd, rollout_path, created_at, updated_at)")
        for row in (("1", "Build map", None, self.a), ("2", "Same", None, self.a), ("3", "Same", None, self.b)):
            con.execute("INSERT INTO threads VALUES (?,?,?,?,?,?,?)", (*row, str(rollout if row[0] == "1" else codex / "-"), T0, T0))
        con.commit()
        con.close()
        act = self.activity()
        self.assertEqual(act.folder_for("ChatGPT", "Build map", T0), self.a)
        self.assertEqual(act.folder_for("ChatGPT", "Same", T0), "")  # ambiguous
        self.assertEqual(act.agent_intervals(), {self.a: [(T0, T0 + 90)]})

    def test_missing_logs_are_fine(self):
        self.assertEqual(self.activity().agent_intervals(), {})


class Helpers(unittest.TestCase):
    def test_project_folder(self):
        home = Path("/Users/me")
        cases = {"/Users/me/ClaudeProjects/app/.claude/worktrees/x": "app", "/Users/me/ClaudeProjects": "",
                 "/Users/me/tool": "tool", "/Users/me": "", "/Users/me/.codex": "", "/tmp/x": "",
                 "/Users/me/Documents/app": "app", "/Users/me/Documents/Codex/2026-12-16/chat": "",
                 "/Users/me/Downloads/zip": ""}
        for cwd, want in cases.items():
            self.assertEqual(project_folder(cwd, ROOTS, home), want, cwd)

    def test_merge(self):
        self.assertEqual(merge_intervals([(5, 9), (0, 3), (2, 4), (6, 7)]), [(0, 4), (5, 9)])


if __name__ == "__main__":
    unittest.main()
