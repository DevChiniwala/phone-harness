"""Doctor diagnostic output: _check tags and the ApplicationServices guard."""
import io
import sys
import unittest
from pathlib import Path
from unittest import mock

SRC = str(Path(__file__).resolve().parents[1] / "src")
if SRC not in sys.path:
    sys.path.insert(0, SRC)

from phone_harness.admin import _check, _failures  # noqa: E402


class CheckTag(unittest.TestCase):
    """_check prints [PASS], [FAIL], or [WARN] depending on ok and fatal."""

    def setUp(self):
        _failures.clear()

    def test_pass(self):
        buf = io.StringIO()
        with mock.patch("sys.stdout", buf):
            _check("good", True)
        self.assertIn("[PASS]", buf.getvalue())
        self.assertEqual(_failures, [])

    def test_fatal_fail(self):
        buf = io.StringIO()
        with mock.patch("sys.stdout", buf):
            _check("bad", False, fatal=True)
        self.assertIn("[FAIL]", buf.getvalue())
        self.assertNotIn("[WARN]", buf.getvalue())
        self.assertEqual(_failures, ["bad"])

    def test_non_fatal_uses_warn_not_fail(self):
        buf = io.StringIO()
        with mock.patch("sys.stdout", buf):
            _check("optional", False, hint="not required", fatal=False)
        self.assertIn("[WARN]", buf.getvalue())
        self.assertNotIn("[FAIL]", buf.getvalue())
        self.assertEqual(_failures, [])

    def test_hint_shown_on_failure(self):
        buf = io.StringIO()
        with mock.patch("sys.stdout", buf):
            _check("missing", False, hint="install it")
        self.assertIn("install it", buf.getvalue())


if __name__ == "__main__":
    unittest.main()
