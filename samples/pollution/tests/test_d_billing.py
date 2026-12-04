"""Target test.

Alone (fresh process, clean state) it passes.  After the two polluting
prefixes it fails on the assertion marked below, which is the fingerprint the
minimizer locks onto.
"""
import unittest

from . import state


class TestBillingReport(unittest.TestCase):
    def test_06_billing_report_has_no_account(self):
        """target: billing assumes a fresh environment without an account"""
        report = {"account_count": 1 if state.ACCOUNT_CREATED else 0}

        # --- original failing assertion (line kept stable for fingerprints) ---
        self.assertEqual(
            report["account_count"], 0,
            "billing report must start with zero accounts",
        )

    def test_07_unrelated_report_check(self):
        """another check on the same class, never part of the pollution"""
        self.assertEqual({}, {})


if __name__ == "__main__":
    unittest.main()
