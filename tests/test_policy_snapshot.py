import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from spsheet_core import access


class PolicySnapshotTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "history.sqlite"
        self.store = access.Store(self.path)
        self.addCleanup(self.store.db.close)

    def test_snapshot_reads_policy_and_revision_inside_one_transaction(self):
        observed = []
        for name in ("policy_revision", "global_revision", "disclosure", "auto_disclosure",
                     "rules", "headers", "append_ids"):
            method = getattr(self.store, name)

            def observe(*args, _method=method, **kwargs):
                observed.append(self.store.db.in_transaction)
                return _method(*args, **kwargs)

            setattr(self.store, name, observe)
        snapshot = self.store.snapshot_policy("book", now=100)
        self.assertEqual(set(observed), {True})
        self.assertEqual((snapshot.checked_at, snapshot.book_rev, snapshot.global_rev), (100, 0, 0))

    def test_policy_updated_returns_its_commit_version_if_another_update_follows(self):
        expected = self.store.snapshot_policy("book", now=100)
        update = self.store.update
        external = access.Store(self.path)
        self.addCleanup(external.db.close)

        def update_then_race(*args, **kwargs):
            result = update(*args, **kwargs)
            external.update("book", {"delete": ("禁止", 0)})
            return result

        with patch.object(self.store, "update", side_effect=update_then_race):
            saved = self.store.compare_update(
                "book", expected, {"rules"}, {"structure": ("許可", 0)})
        self.assertIsInstance(saved, access.PolicyUpdated)
        self.assertEqual(saved.snapshot.book_rev, 1)
        self.assertEqual(external.snapshot_policy("book").book_rev, 2)
        self.assertEqual(dict((name, mode) for name, mode, _ in saved.snapshot.rules)["structure"], "許可")
        self.assertNotIn("delete", dict((name, mode) for name, mode, _ in saved.snapshot.rules))

    def test_expired_grant_is_kept_unmodified_when_only_ceiling_changes(self):
        expired = int(time.time()) - 1
        self.store.update("book", {"structure": ("許可", expired)})
        expected = self.store.snapshot_policy("book")
        result = self.store.compare_update(
            "book", expected, {"ceiling"}, {}, disclosure="full")
        self.assertIsInstance(result, access.PolicyUpdated)
        self.assertEqual(self.store.rules("book")["structure"], ("許可", expired))
        self.assertEqual(self.store.snapshot_policy("book").mode("structure"), "確認")

    def test_untouched_fields_are_kept_and_explicit_auto_setting_is_observed(self):
        self.store.update("book", {"delete": ("禁止", 0)},
                          disclosure="full", auto_disclosure="full")
        expected = self.store.snapshot_policy("book", now=100)
        self.assertEqual((expected.auto, expected.auto_preference), ("full", "full"))
        result = self.store.compare_update(
            "book", expected, {"ceiling"}, {"delete": ("許可", 0)}, disclosure="limited")
        self.assertIsInstance(result, access.PolicyUpdated)
        self.assertEqual(self.store.rules("book")["delete"], ("禁止", 0))
        self.assertEqual((result.snapshot.ceiling, result.snapshot.auto,
                          result.snapshot.auto_preference), ("limited", "limited", "limited"))

    def test_snapshot_resolves_expiry_and_pause_at_its_own_observation_time(self):
        self.store.update("book", {"structure": ("許可", 120)})
        before_expiry = self.store.snapshot_policy("book", now=119)
        after_expiry = self.store.snapshot_policy("book", now=120)
        self.assertEqual(before_expiry.mode("structure"), "許可")
        self.assertEqual(after_expiry.mode("structure"), "確認")
        self.store.set_paused(True)
        self.assertEqual(self.store.snapshot_policy("book", now=119).mode("structure"), "確認")

    def test_expired_permission_can_be_explicitly_set_permanent(self):
        self.store.update("book", {"structure": ("許可", 120)})
        expected = self.store.snapshot_policy("book", now=121)
        result = self.store.compare_update("book", expected, {"rules.structure"},
                                           {"structure": ("許可", 0)})
        self.assertIsInstance(result, access.PolicyUpdated)
        self.assertEqual(self.store.rules("book")["structure"], ("許可", 0))
        self.assertEqual(result.snapshot.mode("structure"), "許可")

    def test_explicit_finite_permission_must_expire_in_the_future(self):
        expected = self.store.snapshot_policy("book", now=100)
        result = self.store.compare_update("book", expected, {"rules.structure"},
                                           {"structure": ("許可", 100)})
        self.assertIsInstance(result, access.PolicyExpired)


if __name__ == "__main__":
    unittest.main()
