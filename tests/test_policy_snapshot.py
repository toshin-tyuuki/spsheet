import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from spsheet_core import access, management_reads


class PolicySnapshotTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "history.sqlite"
        self.store = access.Store(self.path)
        self.addCleanup(self.store.db.close)

    def test_snapshot_reads_policy_and_revision_inside_one_transaction(self):
        observed = []
        for name in ("policy_revision", "global_revision", "auto_disclosure",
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
                "book", expected, rules={"structure": ("許可", 0)})
        self.assertIsInstance(saved, access.PolicyUpdated)
        self.assertEqual(saved.snapshot.book_rev, 1)
        self.assertEqual(external.snapshot_policy("book").book_rev, 2)
        self.assertEqual(dict((name, mode) for name, mode, _ in saved.snapshot.rules)["structure"], "許可")
        self.assertNotIn("delete", dict((name, mode) for name, mode, _ in saved.snapshot.rules))

    def test_expired_grant_is_kept_unmodified_when_only_auto_changes(self):
        expired = int(time.time()) - 1
        self.store.update("book", {"structure": ("許可", expired)})
        expected = self.store.snapshot_policy("book")
        result = self.store.compare_update(
            "book", expected, auto_disclosure="full")
        self.assertIsInstance(result, access.PolicyUpdated)
        self.assertEqual(self.store.rules("book")["structure"], ("許可", expired))
        self.assertEqual(self.store.snapshot_policy("book").mode("structure"), "確認")

    def test_untouched_fields_are_kept_and_explicit_auto_setting_is_observed(self):
        self.store.update("book", {"delete": ("禁止", 0)}, auto_disclosure="full")
        expected = self.store.snapshot_policy("book", now=100)
        self.assertEqual((expected.auto, expected.auto_preference), ("full", "full"))
        # Only the supplied rule changes; a value that is not supplied here
        # would be needed to change the auto value.
        result = self.store.compare_update(
            "book", expected, rules={"structure": ("許可", 0)})
        self.assertIsInstance(result, access.PolicyUpdated)
        self.assertEqual(self.store.rules("book")["delete"], ("禁止", 0))
        self.assertEqual((result.snapshot.auto, result.snapshot.auto_preference),
                         ("full", "full"))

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
        result = self.store.compare_update("book", expected,
                                           rules={"structure": ("許可", 0)})
        self.assertIsInstance(result, access.PolicyUpdated)
        self.assertEqual(self.store.rules("book")["structure"], ("許可", 0))
        self.assertEqual(result.snapshot.mode("structure"), "許可")

    def test_explicit_auto_full_is_effective_and_listed_value_agrees(self):
        self.store.update("book", {"structure": ("許可", 0)})
        expected = self.store.snapshot_policy("book", now=100)
        result = self.store.compare_update(
            "book", expected, auto_disclosure="full")
        self.assertIsInstance(result, access.PolicyUpdated)
        self.assertEqual((result.snapshot.auto, result.snapshot.auto_preference),
                         ("full", "full"))
        self.assertEqual(self.store.auto_disclosure("book"), "full")
        listed = management_reads.overview(self.store).policies["book"]
        self.assertEqual((listed.auto, listed.auto_preference), ("full", "full"))
        # A value that is not supplied cannot change auto; supplying rules
        # alone leaves it at the stored value.
        current = self.store.snapshot_policy("book", now=100)
        untouched = self.store.compare_update(
            "book", current, rules={"structure": ("許可", 0)})
        self.assertIsInstance(untouched, access.PolicyUpdated)
        self.assertEqual(untouched.snapshot.auto, "full")

    def test_conflict_and_expiry_keep_the_next_effective_auto(self):
        self.store.update("book", {"structure": ("許可", 0)}, auto_disclosure="full")
        stale = self.store.snapshot_policy("book", now=100)
        self.store.update("book", {"delete": ("禁止", 0)})
        conflict = self.store.compare_update(
            "book", stale, auto_disclosure="limited")
        self.assertIsInstance(conflict, access.PolicyConflict)
        self.assertEqual(self.store.snapshot_policy("book").auto, "full")
        current = self.store.snapshot_policy("book", now=100)
        expired = self.store.compare_update(
            "book", current, rules={"structure": ("許可", 100)})
        self.assertIsInstance(expired, access.PolicyExpired)
        self.assertEqual(self.store.snapshot_policy("book").auto, "full")
        self.assertEqual(self.store.snapshot_policy("book").mode("structure"), "許可")

    def test_prohibited_mode_gates_next_read_despite_explicit_auto_full(self):
        expected = self.store.snapshot_policy("book", now=100)
        result = self.store.compare_update(
            "book", expected, rules={"structure": ("禁止", 0)}, auto_disclosure="full")
        self.assertIsInstance(result, access.PolicyUpdated)
        self.assertEqual(result.snapshot.mode("structure"), "禁止")
        self.assertEqual(result.snapshot.auto, "full")
        self.assertEqual(self.store.snapshot_policy("book").mode("structure"), "禁止")

    def test_explicit_finite_permission_must_expire_in_the_future(self):
        expected = self.store.snapshot_policy("book", now=100)
        result = self.store.compare_update("book", expected,
                                           rules={"structure": ("許可", 100)})
        self.assertIsInstance(result, access.PolicyExpired)

    def test_one_sided_scope_edit_keeps_the_other_scope(self):
        self.store.update("book", {}, headers={(0, 1, 1, 2)}, append_ids={7})
        expected = self.store.snapshot_policy("book")
        # Only headers supplied: append registrations stay untouched.
        result = self.store.compare_update("book", expected, headers={(0, 2, 1, 3)})
        self.assertIsInstance(result, access.PolicyUpdated)
        self.assertEqual(self.store.headers("book"), {(0, 2, 1, 3)})
        self.assertEqual(self.store.append_ids("book"), {7})
        # Only append_ids supplied: header ranges stay untouched.
        current = self.store.snapshot_policy("book")
        result = self.store.compare_update("book", current, append_ids={8, 9})
        self.assertIsInstance(result, access.PolicyUpdated)
        self.assertEqual(self.store.headers("book"), {(0, 2, 1, 3)})
        self.assertEqual(self.store.append_ids("book"), {8, 9})

    def test_empty_scope_set_explicitly_clears_only_that_scope(self):
        self.store.update("book", {}, headers={(0, 1, 1, 2)}, append_ids={7})
        expected = self.store.snapshot_policy("book")
        result = self.store.compare_update("book", expected, headers=set())
        self.assertIsInstance(result, access.PolicyUpdated)
        self.assertEqual(self.store.headers("book"), set())
        self.assertEqual(self.store.append_ids("book"), {7})
        current = self.store.snapshot_policy("book")
        result = self.store.compare_update("book", current, append_ids=set())
        self.assertIsInstance(result, access.PolicyUpdated)
        self.assertEqual(self.store.append_ids("book"), set())

    def test_draft_without_a_value_key_leaves_it_unchanged(self):
        self.store.update("book", {"delete": ("禁止", 0)}, headers={(0, 1, 1, 2)},
                          auto_disclosure="full")
        base = self.store.snapshot_policy("book")
        # A draft carrying only a rules change by way of "base" + "rules".
        result = self.store.apply_draft(
            "book", {"base": base, "rules": {"structure": ("許可", 0)}})
        self.assertIsInstance(result, access.PolicyUpdated)
        self.assertEqual(self.store.rules("book")["delete"], ("禁止", 0))
        self.assertEqual(self.store.headers("book"), {(0, 1, 1, 2)})
        self.assertEqual(self.store.auto_disclosure("book"), "full")
        # An unknown key is not silently ignored.
        with self.assertRaises(ValueError):
            self.store.apply_draft("book", {"base": base, "disclosure": "full"})


if __name__ == "__main__":
    unittest.main()
