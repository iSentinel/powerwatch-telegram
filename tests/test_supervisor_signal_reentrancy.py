"""Check that the supervisor stops cleanly on repeated stop signals.

The stop signal handler must stay a plain flag assignment. Python can run
the handler again while a first call is still in progress, so the handler
must never take a lock (for example ``threading.Event.set()``), or the
supervisor could hang forever while shutting down.
"""

from __future__ import annotations

import importlib.util
import os
import signal
import subprocess
import sys
import unittest
from pathlib import Path

SCRIPT = (
    Path(__file__).resolve().parents[1] / "scripts/supervised-container.py"
)
SPEC = importlib.util.spec_from_file_location("svt_supervisor_sig", SCRIPT)
assert SPEC and SPEC.loader
SUPERVISOR = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(SUPERVISOR)

# A disposable supervisor: the real supervise() loop with Docker calls
# replaced by fakes, so no container or database is ever touched.
FIXTURE = """
import importlib.util, sys, time
spec = importlib.util.spec_from_file_location("sup", sys.argv[1])
sup = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sup)
import signal
signal.signal(signal.SIGTERM, sup.on_signal)
signal.signal(signal.SIGINT, sup.on_signal)

def fake_wait(_name):
    # Behave like a running container until a stop signal arrives.
    while not sup.STOP:
        time.sleep(0.01)
    return 0

sup.start_if_clear = lambda _name, _db: True
sup.wait_container = fake_wait
print("READY", flush=True)
raise SystemExit(sup.supervise("svt-qa-disposable", None, False))
"""


class SupervisorSignalReentrancyTests(unittest.TestCase):
    """Repeated SIGTERM/SIGINT must stop the supervisor, never hang it."""

    def setUp(self) -> None:
        """Start every test with the stop flag cleared."""
        SUPERVISOR.STOP = False

    def test_stop_flag_is_a_plain_boolean(self) -> None:
        """A plain bool needs no lock, so the handler can safely re-enter."""
        self.assertIs(SUPERVISOR.STOP, False)
        SUPERVISOR.on_signal(signal.SIGTERM, None)
        SUPERVISOR.on_signal(signal.SIGINT, None)
        SUPERVISOR.on_signal(signal.SIGTERM, None)
        self.assertIs(SUPERVISOR.STOP, True)

    def test_repeated_signals_stop_disposable_supervisor(self) -> None:
        """Send several stop signals in a row; the loop must exit with 0."""
        child = subprocess.Popen(
            [sys.executable, "-I", "-c", FIXTURE, str(SCRIPT)],
            stdout=subprocess.PIPE,
            text=True,
        )
        self.addCleanup(child.kill)
        self.assertEqual(child.stdout.readline().strip(), "READY")
        for signum in (signal.SIGTERM, signal.SIGINT, signal.SIGTERM):
            os.kill(child.pid, signum)
        self.assertEqual(child.wait(timeout=10), 0)
        child.stdout.close()


if __name__ == "__main__":
    unittest.main()
