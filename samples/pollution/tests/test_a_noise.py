"""Noise cases that never touch the shared state.

They exist so the minimization has something to delete: a real reproducing
prefix hides among unrelated tests in the full CI order.
"""
import unittest

from . import state


class TestNoise(unittest.TestCase):
    def test_01_sanity(self):
        """pure arithmetic, no side effects"""
        self.assertEqual(2 + 2, 4)

    def test_02_string_ops(self):
        """pure string check, no side effects"""
        self.assertTrue("flask".startswith("fla"))

    def test_03_resets_own_state(self):
        """mutates shared state but cleans up after itself"""
        state.ENV_INITIALIZED = True
        try:
            self.assertTrue(state.ENV_INITIALIZED)
        finally:
            state.reset()


if __name__ == "__main__":
    unittest.main()
