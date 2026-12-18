"""Contract tests for the public Remotive API reader; no internet is used."""

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch
import socket

from experimental.mvp.application_flow import MatchPolicy
from experimental.mvp.job_discovery import DiscoveredJobStore, JobDiscoveryPipeline
from experimental.mvp.remotive_provider import (
    RemotiveError, RemotiveJobProvider, RemotiveTimeoutError, RemotiveUnavailableError,
    SearchCancelSignal, SearchCancelledError,
    _fetch,
)


def item(job_id=771, **updates):
    result = {
        "id": job_id,
        "url": f"https://remotive.com/remote-jobs/product/python-engineer-{job_id}",
        "title": "Python Engineer",
        "company_name": "Remote Co",
        "publication_date": "2026-11-10T12:00:00",
        "candidate_required_location": "Worldwide",
        "description": "<p>Build <b>Python</b> APIs with SQL.</p><script>tracking()</script>",
    }
    result.update(updates)
    return result


def fetch_payload(jobs):
    return lambda url, timeout, cancel: json.dumps({"job-count": len(jobs), "jobs": jobs}).encode()


class RemotiveProviderTests(unittest.TestCase):
    def test_valid_records_normalize_html_query_and_deduplicate(self):
        captured = []

        def fetch(url, timeout, cancel):
            captured.append((url, timeout))
            return fetch_payload([item(), item()])(url, timeout, cancel)

        provider = RemotiveJobProvider(fetcher=fetch, role="Engineer", keywords=("Python", "SQL"))
        jobs = provider.discover(None)
        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0].stable_key, "remotive:771")
        self.assertEqual(jobs[0].source, "remotive")
        self.assertIn("Python APIs with SQL", jobs[0].description)
        self.assertNotIn("tracking", jobs[0].description)
        self.assertIn("search=Engineer+Python+SQL", captured[0][0])

    def test_empty_missing_fields_and_invalid_duplicate_quarantine(self):
        self.assertEqual(RemotiveJobProvider(fetcher=fetch_payload([])).discover(None), ())
        missing = RemotiveJobProvider(fetcher=fetch_payload([item(title=None)])).discover(None)
        self.assertEqual(missing, ())
        conflicting = RemotiveJobProvider(fetcher=fetch_payload([item(), item(title="Different")])).discover(None)
        self.assertEqual(conflicting, ())
        invalid = RemotiveJobProvider(fetcher=fetch_payload([
            item(url="https://evil.example/remote-jobs/python-engineer-771"),
            item(url="https://remotive.com/remote-jobs/python-engineer-no-id"),
        ])).discover(None)
        self.assertEqual(invalid, ())

    def test_http_json_timeout_and_cancel_errors(self):
        with self.assertRaises(RemotiveError):
            RemotiveJobProvider(fetcher=lambda *_: (_ for _ in ()).throw(RemotiveError("HTTP 503"))).discover(None)
        with self.assertRaises(RemotiveTimeoutError):
            RemotiveJobProvider(fetcher=lambda *_: (_ for _ in ()).throw(RemotiveTimeoutError("timeout"))).discover(None)
        with self.assertRaises(RemotiveError):
            RemotiveJobProvider(fetcher=lambda *_: b"not-json").discover(None)
        event = threading.Event()
        event.set()
        called = []
        provider = RemotiveJobProvider(fetcher=lambda *_: called.append(True), cancel_event=event)
        with self.assertRaises(SearchCancelledError):
            provider.discover(None)
        self.assertEqual(called, [])

    def test_transport_http_timeout_and_inflight_cancel_are_bounded(self):
        class Response:
            status = 503
            def getheader(self, _name): return None

        class FailedConnection:
            def __init__(self, *_args, **_kwargs): pass
            def request(self, *_args, **_kwargs): pass
            def getresponse(self): return Response()
            def close(self): pass

        with patch("experimental.mvp.remotive_provider.HTTPSConnection", FailedConnection):
            with self.assertRaisesRegex(RemotiveUnavailableError, "HTTP 503"):
                _fetch("https://remotive.com/api/remote-jobs", 1, threading.Event())

        class TimeoutConnection:
            def __init__(self, *_args, **_kwargs): pass
            def request(self, *_args, **_kwargs): raise socket.timeout()
            def close(self): pass

        with patch("experimental.mvp.remotive_provider.HTTPSConnection", TimeoutConnection):
            with self.assertRaises(RemotiveTimeoutError):
                _fetch("https://remotive.com/api/remote-jobs", 1, threading.Event())

        connected = threading.Event()
        closed = threading.Event()

        class BlockingConnection:
            def __init__(self, *_args, **_kwargs): pass
            def request(self, *_args, **_kwargs):
                connected.set()
                if closed.wait(1):
                    raise OSError("closed by cancel")
            def close(self): closed.set()

        signal = SearchCancelSignal()
        errors = []
        with patch("experimental.mvp.remotive_provider.HTTPSConnection", BlockingConnection):
            worker = threading.Thread(target=lambda: self._capture_error(lambda: _fetch(
                "https://remotive.com/api/remote-jobs", 2, signal), errors))
            worker.start()
            self.assertTrue(connected.wait(1))
            signal.set()
            worker.join(timeout=2)
        self.assertEqual(errors, [SearchCancelledError])

    @staticmethod
    def _capture_error(operation, output):
        try:
            operation()
        except Exception as exc:
            output.append(type(exc))

    def test_pipeline_matching_catalog_deduplication_and_reopen(self):
        provider = RemotiveJobProvider(fetcher=fetch_payload([item()]))
        policy = MatchPolicy(frozenset({"python", "sql"}), 50, frozenset({"brazil"}), frozenset({"remote"}))
        with tempfile.TemporaryDirectory(prefix="edgebot-remotive-") as directory:
            path = Path(directory) / "edgebot-jobs.sqlite3"
            with DiscoveredJobStore(path) as store:
                pipeline = JobDiscoveryPipeline(provider, store)
                first = pipeline.run(None, frozenset({"python", "sql"}), policy,
                                     location_refs={"worldwide": "brazil"})
                self.assertEqual(first.matches[0].score, 100)
                self.assertTrue(first.matches[0].eligible)
                self.assertEqual(first.inserted, 1)
                again = pipeline.run(None, frozenset({"python", "sql"}), policy,
                                     location_refs={"worldwide": "brazil"})
                self.assertEqual(again.inserted, 0)
                self.assertEqual(store.list_runs(10)[0][3], "completed")
            with DiscoveredJobStore(path) as reopened:
                self.assertEqual(reopened.get("remotive:771")[1].score, 100)

    def test_failed_catalog_write_is_logged_and_does_not_claim_saved_result(self):
        provider = RemotiveJobProvider(fetcher=fetch_payload([item()]))
        policy = MatchPolicy(frozenset({"python", "sql"}), 50, frozenset({"brazil"}), frozenset({"remote"}))
        with tempfile.TemporaryDirectory(prefix="edgebot-remotive-write-fail-") as directory:
            path = Path(directory) / "edgebot-jobs.sqlite3"
            with DiscoveredJobStore(path) as store:
                store._connection.execute("""CREATE TRIGGER reject_test_job BEFORE INSERT ON discovered_jobs
                    BEGIN SELECT RAISE(ABORT, 'synthetic persistence failure'); END""")
                pipeline = JobDiscoveryPipeline(provider, store)
                with self.assertRaises(sqlite3.IntegrityError):
                    pipeline.run(None, frozenset({"python", "sql"}), policy,
                                 location_refs={"worldwide": "brazil"})
                self.assertEqual(store.list_jobs(), ())
                run = store.list_runs(1)[0]
                self.assertEqual(run[3], "failed")
                self.assertEqual(run[5], "IntegrityError")
            with DiscoveredJobStore(path) as reopened:
                self.assertEqual(reopened.list_jobs(), ())
                self.assertEqual(reopened.list_runs(1)[0][3], "failed")

    def test_cancelled_provider_run_is_recorded_in_history(self):
        event = threading.Event()
        event.set()
        provider = RemotiveJobProvider(fetcher=fetch_payload([item()]), cancel_event=event)
        policy = MatchPolicy(frozenset({"python"}), 0, frozenset({"brazil"}), frozenset({"remote"}))
        with tempfile.TemporaryDirectory(prefix="edgebot-remotive-cancel-") as directory:
            with DiscoveredJobStore(Path(directory) / "edgebot-jobs.sqlite3") as store:
                pipeline = JobDiscoveryPipeline(provider, store)
                with self.assertRaises(SearchCancelledError):
                    pipeline.run(None, frozenset({"python"}), policy)
                run = store.list_runs(1)[0]
                self.assertEqual(run[3], "failed")
                self.assertEqual(run[5], "SearchCancelledError")


if __name__ == "__main__":
    unittest.main(verbosity=2)
