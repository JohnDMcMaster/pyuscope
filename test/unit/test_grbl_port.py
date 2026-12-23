#!/usr/bin/env -S uv run
"""
One program at a time on the motion controller's serial port

./test/run_unit.py test_grbl_port
"""

import os
import subprocess
import sys
import unittest

from uscope.motion.grbl import GRBLSer, PortBusy

HOLD = """
import sys
from uscope.motion.grbl import GRBLSer
ser = GRBLSer(sys.argv[1])
print("open", flush=True)
sys.stdin.read()
"""

# The master closing is the port being unplugged
UNPLUG = """
import os
from uscope.motion.grbl import GRBLSer
master, slave = os.openpty()
ser = GRBLSer(os.ttyname(slave))
os.close(master)
print("alive", flush=True)
"""


class TestPort(unittest.TestCase):

    def setUp(self):
        self.master, slave = os.openpty()
        self.port = os.ttyname(slave)
        self.addCleanup(os.close, self.master)
        self.addCleanup(os.close, slave)

    def test_reopen(self):
        for _i in range(2):
            GRBLSer(self.port).close()

    def test_other_process(self):
        with subprocess.Popen([sys.executable, "-c", HOLD, self.port],
                              stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE,
                              text=True) as proc:
            self.assertEqual(proc.stdout.readline().strip(), "open")
            with self.assertRaises(PortBusy) as e:
                GRBLSer(self.port)
            self.assertIn(f"pid {proc.pid}", str(e.exception))
            proc.stdin.close()
            proc.wait(timeout=10)
        GRBLSer(self.port).close()

    def test_unplugged_service(self):
        """Without a terminal (ex: systemd) losing the port isn't fatal"""
        p = subprocess.run([sys.executable, "-c", UNPLUG],
                           start_new_session=True,
                           capture_output=True,
                           text=True,
                           timeout=30)
        self.assertEqual((p.returncode, p.stdout.strip()), (0, "alive"),
                         p.stderr)


if __name__ == "__main__":
    unittest.main()
