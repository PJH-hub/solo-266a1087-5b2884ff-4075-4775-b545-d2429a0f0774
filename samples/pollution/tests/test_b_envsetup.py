"""First polluting test: leaves the environment "initialized" behind."""
import unittest

from . import state


class TestEnvSetup(unittest.TestCase):
    def test_04_bootstraps_environment(self):
        """sets ENV_INITIALIZED and never resets it (order pollution #1)"""
        state.ENV_INITIALIZED = True
        self.assertTrue(state.ENV_INITIALIZED)


if __name__ == "__main__":
    unittest.main()
