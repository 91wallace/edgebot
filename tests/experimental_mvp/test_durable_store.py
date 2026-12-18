"""Synthetic durable-store tests; every store is confined to temp fixtures."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import tempfile
from threading import Barrier, Event
import unittest
import uuid

import experimental.mvp.durable_store as durable_store_module
from experimental.mvp.application_flow import (
    ApplicationRecord,
    ApplicationStatus,
    MvpApplicationCoordinator,
    SubmissionStartResult,
    SyntheticFeed,
    SyntheticJobProvider,
    SyntheticSubmitProvider,
)
from experimental.mvp.durable_store import DurableSyntheticApplicationStore, SyntheticStorageWorkspace
from experimental.mvp.auth_flow import AuthOutcome, AuthStatus
from experimental.mvp.fixtures import sample_application_stack
from experimental.mvp.profile_registry import SyntheticProfileRegistry


NOW = datetime(2030, 1, 1, tzinfo=timezone.utc)


class DurableSyntheticStoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="edgebot-mvp-test-")
        self.workspace = SyntheticStorageWorkspace.create(temporary_parent=Path(self.temp.name))
        self.store = DurableSyntheticApplicationStore(self.workspace)

    def reopen_store(self):
        return DurableSyntheticApplicationStore.reopen(
            self.store.storage_id,
            temporary_parent=self.workspace.root.parent,
        )

    def tearDown(self):
        self.temp.cleanup()

    def test_profile_and_application_state_survive_store_reopen(self):
        applicant, jobs, _, _, _ = sample_application_stack(NOW)
        profile_registry = SyntheticProfileRegistry(self.store)
        profile_registry.register_initial(applicant)
        job = jobs.feeds[0].jobs[0]
        key = (applicant.candidate_ref, job.platform_ref, job.job_ref)
        record = ApplicationRecord(
            applicant.candidate_ref, applicant.intake_ref, applicant.revision_ref,
            job.platform_ref, job.job_ref, ApplicationStatus.PREPARED, 100,
        )
        wrong_binding = replace(
            record,
            intake_ref="fixture:intake:other",
            revision_ref="fixture:revision:other",
            job_ref="fixture:job:other",
        )
        with self.assertRaises(ValueError):
            self.store.put_if_absent(
                (wrong_binding.candidate_ref, wrong_binding.platform_ref, wrong_binding.job_ref),
                wrong_binding,
            )
        self.store.put_if_absent(key, record)
        with self.assertRaises(ValueError):
            self.store.replace(
                key,
                replace(
                    record,
                    status=ApplicationStatus.CANCELLED,
                    intake_ref="fixture:intake:other",
                    revision_ref="fixture:revision:other",
                ),
            )
        self.assertEqual(self.store.get(key), record)

        state_path = self.workspace.root / "application-store.json"
        original_payload = state_path.read_bytes()
        malformed_data = json.loads(original_payload)
        malformed_data["records"][0]["revision_ref"] = "fixture:revision:orphan"
        malformed_payload = json.dumps(malformed_data, sort_keys=True, separators=(",", ":")).encode("utf-8")
        state_path.write_bytes(malformed_payload)
        with self.assertRaises(ValueError):
            DurableSyntheticApplicationStore.reopen(
                self.store.storage_id,
                temporary_parent=self.workspace.root.parent,
            )
        self.assertEqual(state_path.read_bytes(), malformed_payload)
        state_path.write_bytes(original_payload)

        reopened = DurableSyntheticApplicationStore.reopen(
            self.store.storage_id,
            temporary_parent=self.workspace.root.parent,
        )
        reopened_registry = SyntheticProfileRegistry(reopened)
        self.assertEqual(reopened_registry.read_current(applicant.candidate_ref), applicant)
        self.assertEqual(reopened.records(), (record,))

    def test_revision_association_is_durable_and_does_not_copy_answers(self):
        applicant, _, _, _, _ = sample_application_stack(NOW)
        registry = SyntheticProfileRegistry(self.store)
        registry.register_initial(applicant)
        revised = replace(
            applicant,
            revision_ref="fixture:revision:alpha-v2",
            application_answer_refs=(),
        )
        registry.associate_revision(revised, expected_current_revision_ref=applicant.revision_ref)
        reopened = DurableSyntheticApplicationStore.reopen(
            self.store.storage_id,
            temporary_parent=self.workspace.root.parent,
        )
        restored_registry = SyntheticProfileRegistry(reopened)
        self.assertEqual(restored_registry.read_current(applicant.candidate_ref), revised)
        self.assertEqual(restored_registry.read_revision(applicant.candidate_ref, applicant.revision_ref), applicant)
        self.assertEqual(restored_registry.read_current(applicant.candidate_ref).application_answer_refs, ())

    def test_rejected_write_and_injected_persist_failure_leave_authoritative_bytes_unchanged(self):
        applicant, jobs, _, _, _ = sample_application_stack(NOW)
        SyntheticProfileRegistry(self.store).register_initial(applicant)
        job = jobs.feeds[0].jobs[0]
        key = (applicant.candidate_ref, job.platform_ref, job.job_ref)
        before = self.store.snapshot().payload
        invalid = ApplicationRecord(
            applicant.candidate_ref, applicant.intake_ref, applicant.revision_ref,
            job.platform_ref, job.job_ref, ApplicationStatus.SUBMITTED, 100,
            evidence_ref="fixture:evidence:missing",
        )
        with self.assertRaises(ValueError):
            self.store.put_if_absent(key, invalid)
        self.assertEqual(self.store.snapshot().payload, before)

        valid = replace(invalid, status=ApplicationStatus.PREPARED, evidence_ref=None)
        original_persist = self.store._persist_locked

        def fail_persist():
            raise OSError("synthetic disk failure")

        self.store._persist_locked = fail_persist
        with self.assertRaises(OSError):
            self.store.put_if_absent(key, valid)
        self.assertEqual(self.store.records(), ())
        self.store._persist_locked = original_persist
        self.assertEqual(
            DurableSyntheticApplicationStore.reopen(
                self.store.storage_id,
                temporary_parent=self.workspace.root.parent,
            ).records(),
            (),
        )

    def test_corrupt_snapshot_is_rejected_without_repair(self):
        with self.assertRaises(OSError):
            SyntheticStorageWorkspace(self.store.storage_id, self.workspace.root.parent)
        path = self.workspace.root / "application-store.json"
        original = path.read_bytes()
        path.write_bytes(b"{\"schema_version\":2,\"records\":[]}")
        with self.assertRaises(ValueError):
            self.reopen_store()
        self.assertEqual(path.read_bytes(), b"{\"schema_version\":2,\"records\":[]}")
        path.write_bytes(original)

        applicant, jobs, _, authorization, _ = sample_application_stack(NOW)
        SyntheticProfileRegistry(self.store).register_initial(applicant)
        job = jobs.feeds[0].jobs[0]
        key = (applicant.candidate_ref, job.platform_ref, job.job_ref)
        prepared = ApplicationRecord(
            applicant.candidate_ref, applicant.intake_ref, applicant.revision_ref,
            job.platform_ref, job.job_ref, ApplicationStatus.PREPARED, 100,
        )
        self.store.put_if_absent(key, prepared)
        self.store.begin_submission(
            key, authorization.authorization_ref, NOW,
            authorization.valid_from, authorization.valid_until,
            authorization.daily_limit, authorization.total_limit,
            replace(prepared, status=ApplicationStatus.SUBMITTING),
        )
        v3_data = json.loads(path.read_bytes())
        legacy_data = {name: value for name, value in v3_data.items() if name != "inflight_owners"}
        legacy_data["schema_version"] = 2
        legacy_payload = json.dumps(legacy_data, sort_keys=True, separators=(",", ":")).encode("utf-8")
        path.write_bytes(legacy_payload)
        legacy_reopened = self.reopen_store()
        self.assertEqual(legacy_reopened.get(key).status, ApplicationStatus.OUTCOME_UNKNOWN)
        self.assertEqual(path.read_bytes(), legacy_payload)

        malformed_current = {**legacy_data, "schema_version": 3, "inflight_owners": []}
        malformed_payload = json.dumps(malformed_current, sort_keys=True, separators=(",", ":")).encode("utf-8")
        path.write_bytes(malformed_payload)
        with self.assertRaises(ValueError):
            self.reopen_store()
        self.assertEqual(path.read_bytes(), malformed_payload)
        path.write_bytes(original)

    def test_two_store_instances_cannot_both_reserve_last_quota_slot(self):
        applicant, jobs, _, _, _ = sample_application_stack(NOW)
        registry = SyntheticProfileRegistry(self.store)
        job = jobs.feeds[0].jobs[0]
        keys = []
        for candidate_suffix in ("one", "two"):
            key = (
                f"fixture:candidate:{candidate_suffix}", job.platform_ref,
                f"fixture:job:{candidate_suffix}",
            )
            record = ApplicationRecord(
                key[0], f"fixture:intake:{candidate_suffix}", f"fixture:revision:{candidate_suffix}",
                key[1], key[2], ApplicationStatus.PREPARED, 100,
            )
            registry.register_initial(replace(
                applicant,
                candidate_ref=key[0],
                intake_ref=f"fixture:intake:{candidate_suffix}",
                revision_ref=f"fixture:revision:{candidate_suffix}",
            ))
            self.store.put_if_absent(key, record)
            keys.append(key)
        second_store = self.reopen_store()

        def reserve(store, key):
            return store.reserve_submission(key, "fixture:authorization:shared", NOW, 1, 1)

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda args: reserve(*args), ((self.store, keys[0]), (second_store, keys[1]))))
        self.assertEqual(sorted(results), [False, True])
        self.assertEqual(self.store.counts("fixture:authorization:shared", NOW), (1, 1))

    def test_lock_timeout_does_not_change_state(self):
        lock_dir = self.workspace.root / ".application-store.lock"
        lock_dir.mkdir()
        owner_path = lock_dir / "owner.json"
        owner_path.write_text(json.dumps({"pid": os.getpid(), "token": str(uuid.uuid4())}), encoding="utf-8")
        before = (self.workspace.root / "application-store.json").read_bytes()
        with self.assertRaises(TimeoutError):
            DurableSyntheticApplicationStore.reopen(
                self.store.storage_id,
                temporary_parent=self.workspace.root.parent,
                lock_timeout_seconds=0.05,
            )
        self.assertEqual((self.workspace.root / "application-store.json").read_bytes(), before)
        owner_path.unlink()
        lock_dir.rmdir()

    def test_revocation_and_submission_start_linearize_and_recover_conservatively(self):
        applicant, jobs, _, authorization, _ = sample_application_stack(NOW)
        SyntheticProfileRegistry(self.store).register_initial(applicant)
        job = jobs.feeds[0].jobs[0]
        key = (applicant.candidate_ref, job.platform_ref, job.job_ref)
        prepared = ApplicationRecord(
            applicant.candidate_ref, applicant.intake_ref, applicant.revision_ref,
            job.platform_ref, job.job_ref, ApplicationStatus.PREPARED, 100,
        )
        self.store.put_if_absent(key, prepared)
        unguarded_start = replace(prepared, status=ApplicationStatus.SUBMITTING)
        with self.assertRaises(ValueError):
            self.store.replace(key, unguarded_start)
        with self.assertRaises(ValueError):
            self.store.transition_if_status(key, ApplicationStatus.PREPARED, unguarded_start)
        second_store = self.reopen_store()
        barrier = Barrier(3)

        def begin():
            barrier.wait()
            return self.store.begin_submission(
                key, authorization.authorization_ref, NOW,
                authorization.valid_from, authorization.valid_until,
                authorization.daily_limit, authorization.total_limit,
                replace(prepared, status=ApplicationStatus.SUBMITTING),
            )

        def revoke():
            barrier.wait()
            return second_store.revoke(authorization.authorization_ref)

        with ThreadPoolExecutor(max_workers=2) as pool:
            start_future = pool.submit(begin)
            revoke_future = pool.submit(revoke)
            barrier.wait()
            start_result = start_future.result()
            revoke_future.result()

        self.assertTrue(self.store.is_revoked(authorization.authorization_ref))
        record = self.store.get(key)
        reopened = self.reopen_store()
        self.assertTrue(reopened.is_revoked(authorization.authorization_ref))
        self.assertFalse(reopened.reserve_submission(
            key, authorization.authorization_ref, NOW,
            authorization.daily_limit, authorization.total_limit,
        ))

        if start_result is SubmissionStartResult.STARTED:
            self.assertEqual(record.status, ApplicationStatus.SUBMITTING)
            self.assertEqual(reopened.counts(authorization.authorization_ref, NOW), (1, 1))
            from experimental.mvp.application_flow import MvpApplicationCoordinator, SyntheticSubmitProvider

            coordinator = MvpApplicationCoordinator(reopened, jobs, SyntheticSubmitProvider())
            self.assertEqual(coordinator.recover_inflight(), ())
            original_liveness = durable_store_module._pid_is_alive
            durable_store_module._pid_is_alive = lambda _pid: False
            try:
                recovered = coordinator.recover_inflight()
            finally:
                durable_store_module._pid_is_alive = original_liveness
            self.assertEqual([item.status for item in recovered], [ApplicationStatus.OUTCOME_UNKNOWN])
            after_recovery = self.reopen_store()
            self.assertTrue(after_recovery.is_revoked(authorization.authorization_ref))
            self.assertEqual(after_recovery.get(key).status, ApplicationStatus.OUTCOME_UNKNOWN)
        else:
            self.assertIs(start_result, SubmissionStartResult.REVOKED)
            self.assertEqual(record.status, ApplicationStatus.PREPARED)
            self.assertEqual(reopened.counts(authorization.authorization_ref, NOW), (0, 0))

    def test_revocation_persistence_failure_is_not_confirmed_and_retry_is_idempotent(self):
        applicant, _, _, authorization, _ = sample_application_stack(NOW)
        before = (self.workspace.root / "application-store.json").read_bytes()
        persist = self.store._persist_locked

        def fail_persist():
            raise OSError("synthetic revocation persistence failure")

        self.store._persist_locked = fail_persist
        with self.assertRaises(OSError):
            self.store.revoke(authorization.authorization_ref)
        self.store._persist_locked = persist
        self.assertEqual((self.workspace.root / "application-store.json").read_bytes(), before)
        self.assertFalse(self.reopen_store().is_revoked(
            authorization.authorization_ref
        ))

        self.store.revoke(authorization.authorization_ref)
        committed = (self.workspace.root / "application-store.json").read_bytes()
        self.store.revoke(authorization.authorization_ref)
        self.assertEqual((self.workspace.root / "application-store.json").read_bytes(), committed)
        self.assertTrue(self.reopen_store().is_revoked(
            authorization.authorization_ref
        ))

    def test_revocation_during_provider_wait_blocks_later_jobs_without_store_lock(self):
        applicant, jobs, match_policy, authorization, _ = sample_application_stack(NOW)
        SyntheticProfileRegistry(self.store).register_initial(applicant)
        first = jobs.feeds[0].jobs[0]
        second = replace(
            first,
            platform_ref="fixture:platform:beta",
            job_ref="fixture:job:frontend-revocation-second",
        )
        eligible_jobs = SyntheticJobProvider((
            SyntheticFeed("fixture:platform:alpha", (first,)),
            SyntheticFeed("fixture:platform:beta", (second,)),
        ))
        entered, release = Event(), Event()
        submitter = SyntheticSubmitProvider(
            submit_entered=entered,
            continue_submit=release,
            submit_wait_timeout=5,
        )
        coordinator = MvpApplicationCoordinator(self.store, eligible_jobs, submitter)
        revoker = self.reopen_store()

        with ThreadPoolExecutor(max_workers=2) as pool:
            run_future = pool.submit(
                coordinator.run,
                applicant,
                AuthOutcome(
                    "fixture:operation:durable-revocation",
                    AuthStatus.AUTHENTICATED,
                    ("authenticated",),
                    candidate_ref=applicant.candidate_ref,
                    intake_ref=applicant.intake_ref,
                    revision_ref=applicant.revision_ref,
                ),
                authorization,
                match_policy,
                ("fixture:platform:alpha", "fixture:platform:beta"),
                now=NOW,
                operation_prefix="fixture:run:revoke-during-provider",
            )
            self.assertTrue(entered.wait(1))
            revoke_future = pool.submit(revoker.revoke, authorization.authorization_ref)
            try:
                revoke_future.result(timeout=1)
            finally:
                release.set()
            results = run_future.result()

        self.assertEqual([item.status for item in results], [ApplicationStatus.SUBMITTED, ApplicationStatus.REJECTED])
        self.assertTrue(self.reopen_store().is_revoked(
            authorization.authorization_ref
        ))


if __name__ == "__main__":
    unittest.main()
