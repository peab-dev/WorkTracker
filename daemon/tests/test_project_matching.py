"""Project matching and scheduling rules. Run: python -m unittest discover daemon/tests"""
import os
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

# Keep the aggregator's config and logs away from the real installation.
os.environ["HOME"] = tempfile.mkdtemp(prefix="wt-test-")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import aggregator as agg  # noqa: E402

PROJECTS = {
    "Webstorm": {"patterns": ["*webstorm*"], "category": "Development"},
    "Manager": {"patterns": ["*manager*"]},
    "Shop": {"patterns": ["*shop*"], "directories": ["shop"], "category": "Business"},
    "Tracker": {"patterns": ["*tracker*"], "directories": ["tracker"], "commands": ["wt *"]},
}
CTX = {
    "tool_apps": {"claude", "finder"},
    "tool_app_url_hosts": set(),
    "tool_app_title_suffixes": [" — Claude"],
    "project_roots": ("WebstormProjects", "ClaudeProjects"),
}
SERVER = "peter — node ~/WebstormProjects/shop/scripts/service.js prod — 132×27"


def match(title, app="Safari", cat="Browser", **kw):
    return agg.match_project(title, PROJECTS, "Other", app_name=app, app_category=cat, tool_ctx=CTX, **kw)


class PathFolders(unittest.TestCase):
    def test_path_resolves_to_folder_not_root(self):
        self.assertEqual(match(SERVER, "Terminal", "Dev Tools")[0], "Shop")

    def test_unknown_folder_is_its_own_project(self):
        # Must not be claimed by the loose *manager* pattern.
        self.assertEqual(match("node ~/ClaudeProjects/port-manager/x.js", "Terminal", "Dev Tools")[0], "port-manager")

    def test_root_alone_is_no_match(self):
        for title in ("WebstormProjects", "~/WebstormProjects", "~/WebstormProjects/", "~/WebstormProjects/notes.md"):
            self.assertEqual(match(title)[0], "Other", title)

    def test_real_app_name_still_matches(self):
        self.assertEqual(match("Download WebStorm")[0], "Webstorm")

    def test_absolute_path(self):
        self.assertEqual(match("/Users/peter/WebstormProjects/shop/a.js")[0], "Shop")


class TerminalRules(unittest.TestCase):
    def test_cwd_and_command_apply_to_dev_tools_category(self):
        self.assertEqual(match("shop — -zsh — 80×24", "Terminal", "Dev Tools")[0], "Shop")
        self.assertEqual(match("peter — python ◂ wt daily — 80×24", "Terminal", "Dev Tools")[0], "Tracker")

    def test_not_applied_to_other_apps(self):
        self.assertEqual(match("peter — python ◂ wt daily — 80×24", "Pages", "Productivity")[0], "Other")


class AmbientWindows(unittest.TestCase):
    def test_agreeing_windows_decide(self):
        self.assertEqual(match("Claude", "Claude", "AI", ambient_titles=[SERVER, "shop admin", "Inbox"])[0], "Shop")

    def test_conflicting_windows_do_not(self):
        got = match("Claude", "Claude", "AI", ambient_titles=[SERVER, "tracker stats"])
        self.assertEqual((got[0], got[2]), ("Other", "tool_app_unresolved"))

    def test_own_title_beats_background(self):
        self.assertEqual(match("tracker bug — Claude", "Claude", "AI", ambient_titles=[SERVER])[0], "Tracker")


class Inheritance(unittest.TestCase):
    @staticmethod
    def session(start, end, project, reason, tool=False):
        day = "2026-12-16T10:%02d:00+01:00"
        return {"start": day % start, "end": day % end, "project": project,
                "match_reason": reason, "is_tool_app": tool}

    def claude_between(self, project, reason):
        s = [self.session(0, 5, project, reason),
             self.session(5, 10, "Other", "tool_app_unresolved", True),
             self.session(10, 15, project, reason)]
        return agg.inherit_projects(s, projects=PROJECTS)[1]["project"]

    def test_tool_app_inherits_from_work_project(self):
        self.assertEqual(self.claude_between("Shop", "title_pattern"), "Shop")
        self.assertEqual(self.claude_between("new-app", "path_folder:new-app"), "new-app")

    def test_tool_app_does_not_inherit_website_or_guess(self):
        self.assertEqual(self.claude_between("News", "url_pattern"), "Other")
        self.assertEqual(self.claude_between("Shop", "inherited:sticky(Shop)"), "Other")


class ProjectModel(unittest.TestCase):
    ENTRIES = agg._expand_areas({
        "Video": {"patterns": ["*tube*"], "kind": "activity", "topics": ["watching"]},
        "Party": {"patterns": ["*party*"], "directories": ["party"],
                  "areas": {"Shop": {"directories": ["shop"], "url_patterns": ["*party.shop*"]}}},
    })

    def session(self, title, url="", app="Safari"):
        row = agg.pd.Series({"ts": agg.pd.Timestamp("2026-12-16T10:00:00+01:00"), "app_name": app,
                             "app_window_title": title, "app_url": url})
        return agg._new_session(row, self.ENTRIES, "Other", {}, CTX)

    def test_area_rules_lead_to_parent_project(self):
        s = self.session("Cart", "https://party.shop/cart")
        self.assertEqual((s["project"], s["area"]), ("Party", "Shop"))
        s = self.session(SERVER, app="Terminal")
        self.assertEqual((s["project"], s["area"]), ("Party", "Shop"))

    def test_activity_is_no_project_but_resolved(self):
        s = self.session("Some tube clip")
        self.assertEqual((s["project"], s["activity"]), ("Other", "Video"))
        self.assertFalse(agg._is_unresolved(s))

    def test_project_wins_over_activity_listed_first(self):
        self.assertEqual(self.session("party trailer on tube")["project"], "Party")

    def test_majority_of_tabs_decides(self):
        other = dict(project="Other", area="", activity="", category="", _match_reason="default")
        a, b = {**other, "project": "A"}, {**other, "project": "B"}
        self.assertEqual(agg._choose_identity([a, b, b, other])["project"], "B")
        self.assertEqual(agg._choose_identity([a, other, other, other])["project"], "Other")

    def test_activity_topic_sets_activity(self):
        s = {"project": "Other", "topic": "Watching"}
        agg.assign_projects_by_topic([s], self.ENTRIES)
        self.assertEqual((s["project"], s["activity"]), ("Other", "Video"))

    def test_activity_is_not_inherited(self):
        day = "2026-12-16T10:%02d:00+01:00"
        ss = [{"start": day % a, "end": day % (a + 5), "project": "Other", "activity": act, "match_reason": r}
              for a, act, r in ((0, "Video", "url_pattern"), (5, "", "default"), (10, "Video", "url_pattern"))]
        self.assertEqual(agg.inherit_projects(ss, projects=self.ENTRIES)[1]["match_reason"], "default")

    def test_rows_handle_old_session_files(self):
        df = agg.pd.DataFrame([{"project": "Other", "duration_seconds": 60}])
        self.assertEqual(agg._activity_rows(df)[0]["activity"], "")


class SecondRun(unittest.TestCase):
    def test_scheduled_target(self):
        self.assertEqual(agg.scheduled_target(datetime(2026, 12, 16, 22, 0)).day, 16)
        self.assertEqual(agg.scheduled_target(datetime(2026, 12, 17, 0, 10)).day, 16)
        self.assertEqual(agg.scheduled_target(datetime(2026, 12, 17, 8, 30)).day, 16)

    def test_topics_survive_and_time_is_not_recounted(self):
        old = [{"start": "2026-12-16T10:00:00+01:00", "end": "2026-12-16T21:59:00+01:00", "app_name": "A", "topic": "T"}]
        new = [{"start": "2026-12-16T10:00:00+01:00", "end": "2026-12-16T21:59:00+01:00", "app_name": "A", "topic": ""},
               {"start": "2026-12-16T22:30:00+01:00", "end": "2026-12-16T22:40:00+01:00", "app_name": "A", "topic": ""}]
        self.assertEqual(agg._carry_over_enrichment(new, old), 1)
        self.assertEqual([s["topic"] for s in new], ["T", ""])
        self.assertEqual(agg._sessions_after(new, old), new[1:])


if __name__ == "__main__":
    unittest.main()
