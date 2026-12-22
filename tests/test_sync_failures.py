"""Live sync against a local GitHub stand-in that rate limits, drops connections and revokes access."""
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from pilotkit.connectors import github
from pilotkit.redact import redact
from pilotkit.store import Store
from pilotkit.workspace import Workspace
from tests.fake_github import FakeGitHub

WS = Path(__file__).resolve().parent.parent / "workspace" / "kestrel"
EMAILS = {"mokafor": "maya@kestrel.dev", "devr-k": "dev@kestrel.dev"}
INFRA, HANDBOOK = "github:infra/README.md", "github:handbook/docs/oncall.md"


class SyncFailures(unittest.TestCase):
    def setUp(self):
        self.gh = FakeGitHub()
        self.addCleanup(self.gh.close)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = Store(Path(tmp.name) / "state.db")
        self.waits = []

    def sync(self):
        client = github.GitHubClient("t0ken", api=self.gh.url, sleep=self.waits.append)
        native = github.fetch_native("acme", "t0ken", EMAILS, previous=self.store.snapshot("github"),
                                     blobs=self.store.blobs(), client=client, clean=lambda t: redact(t)[0])
        self.store.save("github", native, sum(len(r["files"]) for r in native["repos"]), client.requests)
        return native

    def load(self, later=timedelta()):
        live = self.store.snapshots()
        return Workspace.load(WS, overrides=live, only=set(live), as_of=datetime.now(timezone.utc) + later)

    def test_short_rate_limit_waits_as_told(self):
        self.gh.fail("/repos/acme/infra/teams", 429, {"Retry-After": "7"}, times=1)
        self.assertEqual(self.sync()["degraded"], [])
        self.assertEqual(self.waits, [7.0])

    def test_server_errors_and_dropped_connections_are_retried(self):
        self.gh.fail("/orgs/acme/members", 502, times=2)
        self.gh.fail("/git/blobs/", "drop", times=1)
        self.assertEqual(self.sync()["degraded"], [])
        self.assertEqual(len(self.load().docs), 2)

    def test_hour_long_rate_limit_fails_instead_of_hanging(self):
        self.gh.fail("/orgs/acme/members", 403, self.gh.rate_limit_reset_in(3600))
        with self.assertRaises(github.GitHubError) as e:
            self.sync()
        self.assertTrue(e.exception.transient)
        self.assertEqual(self.waits, [])

    def test_repo_outage_keeps_last_copy_until_permissions_expire(self):
        self.sync()
        self.gh.fail("/repos/acme/infra/", 503)
        self.assertEqual(self.sync()["degraded"], ["infra"])
        self.assertIsNotNone(self.load().get(INFRA))

        # A day into the outage the healthy repo has just synced again. The broken
        # one must expire on its own clock, not ride on the healthy one's.
        native = self.store.snapshot("github")
        for repo in native["repos"]:
            repo["synced_at"] = (datetime.now(timezone.utc) - timedelta(hours=25)).isoformat()
        self.store.save("github", native, 2, 0)
        self.sync()
        self.assertIsNone(self.load().get(INFRA))
        self.assertIsNotNone(self.load().get(HANDBOOK))

    def test_carried_over_repo_keeps_its_old_timestamp(self):
        first = self.sync()
        self.gh.fail("/repos/acme/infra/", 503)
        second = self.sync()
        stamp = lambda n: next(r["synced_at"] for r in n["repos"] if r["name"] == "infra")
        self.assertEqual(stamp(first), stamp(second))

    def test_lost_access_drops_repo_and_its_stored_text_at_once(self):
        self.sync()
        self.gh.fail("/repos/acme/infra/", 403)
        self.sync()
        self.assertIsNone(self.load().get(INFRA))
        self.assertIsNotNone(self.load().get(HANDBOOK))
        self.assertNotIn(b"Postgres 16", self.store.path.read_bytes())

    def test_outage_does_not_reuse_permissions_from_before_a_repo_went_private(self):
        self.gh.repos["handbook"]["visibility"] = "public"
        self.sync()
        self.gh.repos["handbook"]["visibility"] = "private"
        self.gh.fail("/repos/acme/handbook/", 503)
        self.sync()
        self.assertIsNone(self.load().get(HANDBOOK))

    def test_person_removed_from_team_loses_access_even_if_repo_calls_fail(self):
        self.sync()
        self.assertEqual(self.load().get(INFRA).acl, {"maya"})
        self.gh.teams["platform"] = []
        self.gh.fail("/repos/acme/infra/", 503)
        self.sync()
        self.assertEqual(self.load().get(INFRA).acl, frozenset())

    def test_no_content_is_fetched_when_permissions_cannot_be_read(self):
        self.gh.fail("/repos/acme/infra/collaborators", 403)
        self.sync()
        self.assertFalse([p for p in self.gh.log if p.startswith("/repos/acme/infra/git")])

    def test_unchanged_files_are_not_downloaded_again(self):
        self.sync()
        self.gh.log.clear()
        self.gh.repos["infra"]["files"]["docs/new.md"] = "New page."
        self.sync()
        self.assertEqual(len([p for p in self.gh.log if "/git/blobs/" in p]), 1)

    def test_a_sync_that_stopped_completely_goes_stale(self):
        self.sync()
        self.assertEqual(self.load(later=timedelta(hours=25)).docs, [])

    def test_secrets_never_reach_the_store(self):
        self.gh.repos["infra"]["files"]["README.md"] = "key AKIAQ7KESTRELDEMO123"
        self.sync()
        self.assertNotIn(b"AKIAQ7KESTRELDEMO123", self.store.path.read_bytes())

    def test_empty_repo_is_not_an_error(self):
        self.gh.fail("/repos/acme/infra/git/trees", 409)
        self.assertEqual(self.sync()["degraded"], [])

    def test_token_is_not_sent_to_another_host(self):
        self.gh.fail("/orgs/acme/members", 200, {"Link": '<https://evil.example/x>; rel="next"'})
        with self.assertRaises(github.GitHubError):
            github.GitHubClient("t0ken", api=self.gh.url).paginate("/orgs/acme/members?x=1")


if __name__ == "__main__":
    unittest.main()
