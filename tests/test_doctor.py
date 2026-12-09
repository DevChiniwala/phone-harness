"""Doctor diagnostics must never crash — a failing check is a [FAIL] line."""
import ast
import sys
import unittest
from pathlib import Path

SRC = str(Path(__file__).resolve().parents[1] / "src")
if SRC not in sys.path:
    sys.path.insert(0, SRC)

_ADMIN_SRC = Path(__file__).resolve().parents[1] / "src" / "phone_harness" / "admin.py"


class DoctorIosSessionGuard(unittest.TestCase):
    """session.state in _doctor_ios must be inside try/except (#92).

    Without the guard, a capture failure (missing Screen Recording permission)
    propagates through IPhone().send('session.state') and crashes the doctor
    with a traceback instead of printing a [FAIL] line.

    The Android branch already guards the equivalent tree check; this verifies
    the iOS branch does the same for the session-state step.
    """

    def test_session_state_is_inside_try_except(self):
        tree = ast.parse(_ADMIN_SRC.read_text())
        for node in ast.walk(tree):
            if not (isinstance(node, ast.FunctionDef) and node.name == "_doctor_ios"):
                continue
            for try_node in ast.walk(node):
                if not isinstance(try_node, ast.Try):
                    continue
                for sub in ast.walk(try_node):
                    if (isinstance(sub, ast.Constant)
                            and isinstance(sub.value, str)
                            and "session.state" in sub.value):
                        return
            self.fail("send('session.state') in _doctor_ios is not inside a "
                      "try/except; a capture failure will crash the doctor (#92)")


if __name__ == "__main__":
    unittest.main()
