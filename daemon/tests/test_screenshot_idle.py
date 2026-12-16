"""Screenshots pause while idle. Run: python -m unittest discover daemon/tests"""
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

os.environ["HOME"] = tempfile.mkdtemp(prefix="wt-test-")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import collector  # noqa: E402


def idle(keyboard, mouse):
    return {"idle_seconds_keyboard": keyboard, "idle_seconds_mouse": mouse}


class ScreenshotIdle(unittest.TestCase):
    def test_both_inputs_must_be_quiet(self):
        self.assertTrue(collector._is_idle(idle(300, 900), 300))
        self.assertFalse(collector._is_idle(idle(900, 5), 300))
        self.assertFalse(collector._is_idle(idle(5, 900), 300))
        self.assertFalse(collector._is_idle(idle(900, 900), 0))
        self.assertFalse(collector._is_idle(idle(-1, 900), 300))

    def snapshot(self, seconds, state):
        cfg = {"collector": {"track_all_windows": False, "track_media": False, "track_input_counts": False,
                             "track_clipboard_content": False}}
        with mock.patch.multiple(
            collector, collect_idle=lambda: idle(seconds, seconds), _screen_is_locked=lambda: False,
            collect_active_app=lambda: None, collect_running_apps=lambda: [],
            _capture_all_displays_png=lambda path: True,
        ):
            return collector.collect_snapshot(
                None, mock.Mock(), cfg, screenshot_state=state, screenshot_dir=Path(tempfile.mkdtemp()),
                screenshot_cfg={"enabled": True, "interval_seconds": 120, "max_idle_seconds": 300})

    def test_pauses_and_resumes_at_once(self):
        before = time.time() - 600
        state = {"last_ts": before}
        self.assertIsNone(self.snapshot(400, state)["screenshot_path"])
        self.assertEqual(state["last_ts"], before)
        self.assertTrue(self.snapshot(1, state)["screenshot_path"])
        self.assertGreater(state["last_ts"], before)


if __name__ == "__main__":
    unittest.main()
