"""Demo cases for the "undetermined" verdicts.

These are not part of the main pollution scenario.  Use them as a *target* to
see how the tool records a process crash or a timeout instead of a
reproduction.
"""
import os
import time
import unittest


class TestUndeterminedDemos(unittest.TestCase):
    def test_99_hard_crashes_process(self):
        """kills the interpreter with SIGKILL -> recorded as crashed"""
        os.kill(os.getpid(), 9)

    def test_98_loops_forever(self):
        """sleeps past the run timeout -> recorded as timeout"""
        while True:
            time.sleep(60)


if __name__ == "__main__":
    unittest.main()
