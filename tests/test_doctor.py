"""Doctor diagnostics must never crash — a failing check is a [FAIL] line."""
import ast
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

SRC = str(Path(__file__).resolve().parents[1] / "src")
if SRC not in sys.path:
    sys.path.insert(0, SRC)

from phone_harness import admin  # noqa: E402


class DoctorAndroidNoneBounds(unittest.TestCase):
    """screen.bounds returning None must produce [FAIL], not TypeError (#218)."""

    def setUp(self):
        admin._failures.clear()

    @patch("phone_harness.admin.print")
    def test_none_bounds_prints_fail_without_crashing(self, mock_print):
        from phone_harness import android, config

        mock_phone = Mock()
        responses = {
            "session.state": "ready",
            "screen.bounds": None,
            "tree": [{"text": "Home", "desc": "", "id": "", "clickable": True,
                      "x": 100, "y": 100, "w": 50, "h": 50}],
        }
        mock_phone.send.side_effect = lambda op, **kw: responses[op]

        with patch.object(android, "Android", return_value=mock_phone), \
             patch.object(config, "get", return_value="adb"), \
             patch("shutil.which", return_value="/usr/bin/adb"), \
             patch.object(config, "devices_of", return_value={"phones": {}, "primary": None}):
            admin._doctor_android()

        printed = " ".join(str(c) for c in mock_print.call_args_list)
        self.assertIn("[FAIL]", printed)
        self.assertIn("screen bounds", printed.lower())
        self.assertTrue(admin._failures)


if __name__ == "__main__":
    unittest.main()
