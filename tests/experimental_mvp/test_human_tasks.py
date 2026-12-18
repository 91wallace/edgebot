"""Durable human-checkpoint state transitions and secret rejection."""

from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
import tempfile
import unittest

from experimental.mvp.human_tasks import HumanTaskStore


class HumanTaskStoreTests(unittest.TestCase):
    def test_checkpoint_reopens_and_auth_intervention_requires_verification_step(self):
        with tempfile.TemporaryDirectory(prefix="edgebot-human-task-") as folder:
            catalog = Path(folder) / "edgebot-jobs.sqlite3"
            with HumanTaskStore(catalog) as store:
                task = store.create("mfa", message="MFA solicitado.", checkpoint={"job": "remotive:12"})
                self.assertEqual(task["state"], "WAITING_FOR_HUMAN")
                verifying = store.transition(task["task_id"], "VERIFYING_SESSION", expected_revision=0)
                self.assertEqual(verifying["revision"], 1)
            with HumanTaskStore(catalog) as recovered:
                task = recovered.get(task["task_id"])
                self.assertEqual(task["state"], "VERIFYING_SESSION")
                resumed = recovered.transition(task["task_id"], "RESUMING", expected_revision=1)
                self.assertEqual(resumed["state"], "RESUMING")
                completed = recovered.transition(task["task_id"], "COMPLETED", expected_revision=2)
                self.assertEqual(completed["state"], "COMPLETED")

    def test_stale_revision_invalid_transition_and_secret_fields_fail_closed(self):
        with tempfile.TemporaryDirectory(prefix="edgebot-human-task-") as folder, \
                HumanTaskStore(Path(folder) / "edgebot-jobs.sqlite3") as store:
            task = store.create("document_review")
            store.transition(task["task_id"], "RESUMING", expected_revision=0)
            with self.assertRaises(RuntimeError):
                store.transition(task["task_id"], "COMPLETED", expected_revision=0)
            with self.assertRaises(ValueError):
                store.transition(task["task_id"], "VERIFYING_SESSION", expected_revision=1)
            with self.assertRaises(ValueError):
                store.create("login", checkpoint={"confirmation_code": "123456"})
            with self.assertRaises(ValueError):
                store.create("login", checkpoint={"nested": {"password": "not-stored"}})

    def test_execution_identity_survives_restart_and_resume_is_idempotent(self):
        with tempfile.TemporaryDirectory(prefix="edgebot-human-task-") as folder:
            catalog = Path(folder) / "edgebot-jobs.sqlite3"
            with HumanTaskStore(catalog) as store:
                task = store.create("mfa", checkpoint={"resume_action": "complete-synthetic"},
                                    source="ashby", job_id="ashby:fixture", profile_revision="profile-r1")
                execution_id = task["execution_id"]
                store.transition(task["task_id"], "VERIFYING_SESSION", expected_revision=0)
            with HumanTaskStore(catalog) as recovered:
                task = recovered.get(task["task_id"])
                self.assertEqual(task["execution_id"], execution_id)
                self.assertEqual((task["source"], task["job_id"], task["profile_revision"]),
                                 ("ashby", "ashby:fixture", "profile-r1"))
                resumed = recovered.transition(task["task_id"], "RESUMING", expected_revision=1)
                completed = recovered.complete_execution(task["task_id"], expected_revision=resumed["revision"],
                    result={"execution_id": execution_id, "resumed": True, "completed": True})
                repeated = recovered.complete_execution(task["task_id"], expected_revision=resumed["revision"],
                    result={"execution_id": execution_id, "resumed": True, "completed": True})
                self.assertEqual(completed["state"], "COMPLETED")
                self.assertEqual(repeated["result"], completed["result"])

    def test_expired_tasks_are_marked_during_catalog_recovery(self):
        with tempfile.TemporaryDirectory(prefix="edgebot-human-task-") as folder:
            catalog = Path(folder) / "edgebot-jobs.sqlite3"
            with HumanTaskStore(catalog) as store:
                task = store.create("operation_approval")
                store.db.execute("UPDATE human_tasks SET expires_at='2000-01-01T00:00:00+00:00' WHERE task_id=?",
                                 (task["task_id"],))
            with HumanTaskStore(catalog) as recovered:
                self.assertEqual(recovered.list()[0]["state"], "EXPIRED")

    def test_real_operation_checkpoint_survives_restart_and_finish_is_idempotent(self):
        with tempfile.TemporaryDirectory(prefix="edgebot-operation-") as folder:
            catalog = Path(folder) / "edgebot-jobs.sqlite3"
            with HumanTaskStore(catalog) as store:
                task = store.start_operation("job_discovery", message="Public search",
                    checkpoint={"resume_action": "repeat-public-discovery", "config": {"sources": ["ashby"]}},
                    execution_id="public-discovery-run-1", source="ashby")
                self.assertEqual(task["state"], "RUNNING")
            with HumanTaskStore(catalog) as recovered:
                task = recovered.get(task["task_id"])
                self.assertEqual(task["checkpoint"]["resume_action"], "repeat-public-discovery")
                complete = recovered.finish_operation(task["task_id"], result={"found_count": 3})
                repeat = recovered.finish_operation(task["task_id"], result={"found_count": 3})
                self.assertEqual(complete["state"], "COMPLETED")
                self.assertEqual(repeat["result"], complete["result"])

    def test_expired_transition_fails_closed_and_concurrent_resume_commits_once(self):
        with tempfile.TemporaryDirectory(prefix="edgebot-human-task-") as folder:
            catalog = Path(folder) / "edgebot-jobs.sqlite3"
            with HumanTaskStore(catalog) as store:
                expired = store.create("operation_approval")
                store.db.execute("UPDATE human_tasks SET expires_at='2000-01-01T00:00:00+00:00' WHERE task_id=?",
                                 (expired["task_id"],))
                result = store.transition(expired["task_id"], "RESUMING", expected_revision=0)
                self.assertEqual(result["state"], "EXPIRED")
                task = store.create("operation_approval")
                resumed = store.transition(task["task_id"], "RESUMING", expected_revision=0)

            def finish():
                with HumanTaskStore(catalog) as store:
                    return store.complete_execution(task["task_id"], expected_revision=resumed["revision"],
                        result={"execution_id": task["execution_id"], "completed": True})

            with ThreadPoolExecutor(max_workers=2) as pool:
                outcomes = list(pool.map(lambda _index: finish(), range(2)))
            self.assertEqual([item["state"] for item in outcomes], ["COMPLETED", "COMPLETED"])
            self.assertEqual(outcomes[0]["revision"], outcomes[1]["revision"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
