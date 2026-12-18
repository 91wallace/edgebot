"""Contract checks for profile parsing, validation, and local storage."""

import unittest

from edgebot import profile_compat as compat


class ProfileCompatibilityTests(unittest.TestCase):
    def test_local_protection_round_trip_uses_per_user_boundary(self):
        payload = b"synthetic profile workspace payload"
        protected = compat.protect_local_data(payload)
        self.assertNotEqual(protected, payload)
        self.assertEqual(compat.unprotect_local_data(protected), payload)

    def test_validators_are_exposed_only_through_compatibility_contract(self):
        self.assertTrue({"full_name", "email_primary"} <= compat.REQUIRED_FIELDS)
        self.assertEqual(compat.validate_skill_ratings({"Python": 8}), {"Python": 8})
        self.assertTrue(compat.has_readable_text("Synthetic professional summary"))
        with self.assertRaises(ValueError):
            compat.validate_skill_ratings({"Python": 11})


if __name__ == "__main__":
    unittest.main(verbosity=2)
