"""Second polluting test: only creates the account when the env was bootstrapped."""
import unittest

from . import state


class TestAccountCreation(unittest.TestCase):
    def test_05_creates_account(self):
        """sets ACCOUNT_CREATED, but only when ENV_INITIALIZED is already True

        Run on its own this test simply skips its side effect; it only pollutes
        when test_b ran first.  This is why the shortest sequence needs *both*
        prefixes.
        """
        if state.ENV_INITIALIZED:
            state.ACCOUNT_CREATED = True
        # The test itself passes either way - the damage is the leftover state.
        self.assertIn(state.ACCOUNT_CREATED, (True, False))


if __name__ == "__main__":
    unittest.main()
