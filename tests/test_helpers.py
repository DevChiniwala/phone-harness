"""helpers.py behaviour that needs no phone: bounds checks and error messages."""
import sys
import unittest
from pathlib import Path
from unittest.mock import Mock

SRC = str(Path(__file__).resolve().parents[1] / "src")
if SRC not in sys.path:
    sys.path.insert(0, SRC)

from phone_harness import helpers  # noqa: E402


def _fake_send(op, **kw):
    if op == "screen.text":
        return [
            {"text": "Submit", "confidence": 0.95, "source": "tree",
             "x": 400, "y": 520, "w": 100, "h": 40},
        ]
    if op == "tree":
        return [
            {"text": "OK", "desc": "", "id": "", "clickable": True,
             "x": 300, "y": 600, "w": 80, "h": 40},
        ]
    if op == "input.tap":
        return None
    return None


class TapTextIndexBounds(unittest.TestCase):
    """tap_text must raise RuntimeError, not IndexError, on out-of-range index (#220)."""

    def setUp(self):
        self._orig = helpers.phone
        helpers.phone = Mock()
        helpers.phone.send.side_effect = _fake_send

    def tearDown(self):
        helpers.phone = self._orig

    def test_index_beyond_matches_raises_runtime_error(self):
        with self.assertRaises(RuntimeError) as cm:
            helpers.tap_text("Submit", index=1)
        self.assertIn("1 match", str(cm.exception))
        self.assertIn("index=1", str(cm.exception))

    def test_negative_index_beyond_matches_raises_runtime_error(self):
        with self.assertRaises(RuntimeError) as cm:
            helpers.tap_text("Submit", index=-2)
        self.assertIn("1 match", str(cm.exception))
        self.assertIn("index=-2", str(cm.exception))

    def test_valid_index_zero_taps_and_returns(self):
        hit = helpers.tap_text("Submit", index=0)
        self.assertEqual(hit["text"], "Submit")
        helpers.phone.send.assert_any_call("input.tap", x=400, y=520)


class TapUiIndexBounds(unittest.TestCase):
    """tap_ui must raise RuntimeError, not IndexError, on out-of-range index (#220)."""

    def setUp(self):
        self._orig = helpers.phone
        helpers.phone = Mock()
        helpers.phone.send.side_effect = _fake_send

    def tearDown(self):
        helpers.phone = self._orig

    def test_index_beyond_ui_matches_raises_runtime_error(self):
        with self.assertRaises(RuntimeError) as cm:
            helpers.tap_ui("OK", index=2)
        self.assertIn("1 match", str(cm.exception))
        self.assertIn("index=2", str(cm.exception))

    def test_valid_index_zero_taps_and_returns(self):
        node = helpers.tap_ui("OK", index=0)
        self.assertEqual(node["text"], "OK")
        helpers.phone.send.assert_any_call("input.tap", x=300, y=600)


if __name__ == "__main__":
    unittest.main()
