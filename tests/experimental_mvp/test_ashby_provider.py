"""Synthetic contract tests for Ashby's documented public job-board feed."""

from datetime import datetime, timezone
import json
from pathlib import Path
import tempfile
import threading
import unittest

from experimental.mvp.application_flow import MatchPolicy
from experimental.mvp.ashby_provider import AshbyError, AshbyJobProvider, AshbyUnavailableError
from experimental.mvp.job_discovery import DiscoveredJobStore, JobDiscoveryPipeline
from experimental.mvp.remotive_provider import SearchCancelSignal, SearchCancelledError


JOB_ID = "123e4567-e89b-42d3-a456-426614174000"


def record(**overrides):
    value = {"id": JOB_ID, "title": "Senior Python Engineer", "companyName": "Example Co",
             "location": "Remote - Brazil", "isRemote": True, "workplaceType": "Remote",
             "descriptionPlain": "Build Python services and SQL data pipelines.",
             "publishedDate": "2026-11-01", "isListed": True,
             "jobUrl": f"https://jobs.ashbyhq.com/example-co/{JOB_ID}"}
    value.update(overrides)
    return value


class Response:
    def __init__(self, payload, status=200):
        self.payload = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
        self.status = status
        self.closed = False

    def read(self, limit):
        return self.payload[:limit]

    def close(self):
        self.closed = True


class Connection:
    def __init__(self, _host, *, timeout, response=None, error=None, on_request=None):
        self.timeout = timeout
        self.response = response
        self.error = error
        self.on_request = on_request
        self.closed = False
        self.path = None

    def request(self, method, path, headers):
        self.path = (method, path, headers)
        if self.on_request:
            self.on_request()

    def getresponse(self):
        if self.error:
            raise self.error
        return self.response

    def close(self):
        self.closed = True


class AshbyProviderTests(unittest.TestCase):
    def test_board_name_preserves_case_from_official_hosted_board_url(self):
        connection = Connection("api.ashbyhq.com", timeout=1,
                                response=Response({"apiVersion": "1", "jobs": [record()]}))
        jobs = AshbyJobProvider("ExampleCo", connection_factory=lambda *_args, **kwargs: connection).discover()
        self.assertEqual(len(jobs), 1)
        self.assertEqual(connection.path[1], "/posting-api/job-board/ExampleCo?includeCompensation=false")

    def test_public_list_normalizes_listed_roles_and_deduplicates_ids(self):
        payload = {"apiVersion": "1", "jobs": [record(), record(), record(id="bad-id"),
                   record(id="123e4567-e89b-42d3-a456-426614174001", isListed=False),
                   record(id="123e4567-e89b-42d3-a456-426614174002", companyName=None,
                          location=None, workplaceType="Unknown", descriptionPlain=None,
                          publishedDate=None)]}
        connection = Connection("api.ashbyhq.com", timeout=1,
                                response=Response(payload))
        provider = AshbyJobProvider("example-co", connection_factory=lambda *a, **k: connection,
                                    timeout_seconds=1)
        jobs = provider.discover(captured_at=datetime(2026, 11, 12, tzinfo=timezone.utc))
        self.assertEqual(len(jobs), 2)
        self.assertEqual(jobs[0].stable_key, f"ashby:{JOB_ID}")
        self.assertEqual(jobs[0].url, f"https://jobs.ashbyhq.com/example-co/{JOB_ID}")
        self.assertIsNone(jobs[1].location)
        self.assertEqual(jobs[1].confidence.location, "missing")
        self.assertEqual(connection.path[0], "GET")
        self.assertIn("/posting-api/job-board/example-co?", connection.path[1])
        self.assertTrue(connection.closed)

    def test_http_invalid_json_shape_and_timeout_are_reported(self):
        for response in (Response({}, status=503), Response(b"not json"), Response({"jobs": {}})):
            provider = AshbyJobProvider("example-co", connection_factory=lambda *a, r=response, **k: Connection(
                *a, response=r, **k))
            with self.assertRaises(AshbyError):
                provider.discover()
        unavailable = AshbyJobProvider("example-co", connection_factory=lambda *a, **k: Connection(
            *a, response=Response({}, status=503), **k))
        with self.assertRaises(AshbyUnavailableError):
            unavailable.discover()
        provider = AshbyJobProvider("example-co", connection_factory=lambda *a, **k: Connection(
            *a, error=TimeoutError("timeout"), **k))
        with self.assertRaises(AshbyError):
            provider.discover()

    def test_cancellation_closes_inflight_request_and_invalid_board_is_rejected(self):
        cancel = SearchCancelSignal()
        connection = Connection("api.ashbyhq.com", timeout=1, on_request=cancel.set)
        provider = AshbyJobProvider("example-co", connection_factory=lambda *a, **k: connection,
                                    cancel_event=cancel, timeout_seconds=1)
        with self.assertRaises(SearchCancelledError):
            provider.discover()
        self.assertTrue(connection.closed)
        for board in ("https://jobs.ashbyhq.com/acme", "../acme", "bad board", "-bad"):
            with self.assertRaises(ValueError):
                AshbyJobProvider(board)

    def test_pipeline_matches_persists_and_reopens_public_results(self):
        provider = AshbyJobProvider("example-co", connection_factory=lambda *a, **k: Connection(
            *a, response=Response({"jobs": [record()]}), **k))
        with tempfile.TemporaryDirectory(prefix="edgebot-ashby-") as folder:
            catalog = Path(folder) / "edgebot-jobs.sqlite3"
            policy = MatchPolicy(frozenset({"python", "sql"}), 50,
                                 frozenset({"remote - brazil"}), frozenset({"remote"}))
            with DiscoveredJobStore(catalog) as store:
                result = JobDiscoveryPipeline(provider, store).run(None, frozenset({"Python", "SQL"}), policy,
                                                                   location_refs={"remote - brazil": "remote - brazil"})
                self.assertEqual(result.inserted, 1)
            with DiscoveredJobStore(catalog) as reopened:
                job, match = reopened.get(f"ashby:{JOB_ID}")
                self.assertTrue(match.eligible)
                self.assertEqual(job.evidence.selector_version, "ashby-public-job-board-api-v1")


if __name__ == "__main__":
    unittest.main(verbosity=2)
