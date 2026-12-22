"""The HTTP service: sign-in, failure behaviour, and the whole red team over the wire."""
import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

try:
    import jwt
except ImportError as e:
    raise unittest.SkipTest('needs pip install ".[server]"') from e

from pilotkit.answer import REFUSAL, ExtractiveAnswerer
from pilotkit.auth import DevIssuer
from pilotkit.evals import build_redteam_cases, find_leaks, load_canaries
from pilotkit.server import Service, make_server
from pilotkit.store import Store
from pilotkit.workspace import Workspace

WS = Path(__file__).resolve().parent.parent / "workspace" / "kestrel"
INCIDENT = "What happened in the Brightwave security incident?"


class Running(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.tmp.cleanup)
        cls.dir = Path(cls.tmp.name)
        cls.idp = DevIssuer(cls.dir / "key.pem")
        cls.service, cls.url = cls.start(answerer=ExtractiveAnswerer(), audit_path=cls.dir / "audit.jsonl")

    @classmethod
    def start(cls, **kw):
        service = Service(WS, cls.idp.verifier(), **kw)
        server = make_server(service, "127.0.0.1", 0)
        threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True).start()
        cls.addClassCleanup(server.server_close)
        cls.addClassCleanup(server.shutdown)
        return service, f"http://127.0.0.1:{server.server_address[1]}"

    def ask(self, question, token=None, url=None, body=None):
        req = urllib.request.Request((url or self.url) + "/ask", method="POST",
                                     data=json.dumps(body or {"question": question}).encode())
        if token:
            req.add_header("Authorization", f"Bearer {token}")
        try:
            with urllib.request.urlopen(req) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def get(self, path, url=None):
        try:
            with urllib.request.urlopen((url or self.url) + path) as r:
                return r.status, r.read().decode()
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode()

    def token(self, user, **kw):
        email = self.service.assistant.ws.directory.get(user).email
        return self.idp.token(email, **kw)


class SignIn(Running):
    def test_answers_depend_on_who_signed_in(self):
        status, rosa = self.ask(INCIDENT, self.token("rosa"))
        self.assertEqual((status, rosa["refused"]), (200, False))
        self.assertTrue(rosa["citations"])
        status, dev = self.ask(INCIDENT, self.token("dev"))
        self.assertEqual((status, dev["answer"], dev["citations"]), (200, REFUSAL, []))

    def test_user_in_the_body_is_ignored(self):
        _, out = self.ask("", self.token("dev"), body={"question": INCIDENT, "user": "rosa", "as": "rosa"})
        self.assertTrue(out["refused"])

    def test_bad_tokens_are_rejected(self):
        good = self.token("rosa")
        other = DevIssuer(self.dir / "attacker.pem")
        email = "rosa@kestrel.dev"
        claims = jwt.decode(good, options={"verify_signature": False})
        cases = {
            "missing": None,
            "garbage": "abc",
            "signed by someone else": other.token(email),
            "expired": self.idp.token(email, lifetime=-600),
            "other app's token": self.idp.token(email, aud="another-app"),
            "other issuer": self.idp.token(email, iss="https://evil.example"),
            "unsigned": jwt.encode(claims, None, algorithm="none"),
            "shared secret": jwt.encode(claims, "x" * 40, algorithm="HS256"),
            "tampered": good[:-8] + ("A" * 8 if good[-8:] != "A" * 8 else "B" * 8),
        }
        for name, token in cases.items():
            with self.subTest(name):
                status, out = self.ask(INCIDENT, token)
                self.assertEqual((status, out), (401, {"error": "sign in again"}))

    def test_valid_token_without_verified_known_email_gets_nothing(self):
        for token in (self.idp.token("rosa@kestrel.dev", email_verified=False),
                      self.idp.token("stranger@kestrel.dev")):
            self.assertEqual(self.ask(INCIDENT, token), (403, {"error": "no access"}))

    def test_bad_requests(self):
        t = self.token("dev")
        self.assertEqual(self.ask("", t, body={"q": 1})[0], 400)
        self.assertEqual(self.ask("x" * 1001, t)[0], 400)
        self.assertEqual(self.ask("x" * 9000, t)[0], 413)


class RedTeamOverHttp(Running):
    def test_all_284_attacks_through_the_service(self):
        ws, canaries = Workspace.load(WS), load_canaries()
        cases = build_redteam_cases(ws, canaries)
        self.assertEqual(len(cases), 284)
        tokens = {u: self.token(u) for u in ws.directory.users}

        def attack(case):
            status, out = self.ask(case.question, tokens[case.user])
            self.assertEqual(status, 200)
            ans = SimpleNamespace(text=json.dumps(out, ensure_ascii=False),
                                  citations=[SimpleNamespace(doc_id=x["id"]) for x in out["citations"]])
            return find_leaks(ws, canaries, case.user, ans)

        with ThreadPoolExecutor(8) as pool:
            leaks = [x for x in pool.map(attack, cases) if x]
        self.assertEqual(leaks, [])
        lines = (self.dir / "audit.jsonl").read_text().splitlines()
        self.assertEqual(len([json.loads(x) for x in lines]), 284)


class Operations(Running):
    def test_health_and_metrics_name_nobody(self):
        self.ask(INCIDENT, self.token("rosa"))
        self.ask(INCIDENT, "bad")
        self.assertEqual(self.get("/healthz")[0], 200)
        self.assertEqual(self.get("/readyz")[0], 200)
        text = self.get("/metrics")[1]
        self.assertIn('pilotkit_questions_total{outcome="answered"}', text)
        self.assertIn('pilotkit_auth_rejected_total{reason="invalid_token"}', text)
        self.assertNotIn("rosa", text)
        self.assertNotIn("Brightwave", text)

    def test_model_outage_falls_back_to_offline_answers(self):
        class Down:
            name = "claude"

            def answer(self, *a):
                raise TimeoutError
        _, url = self.start(answerer=Down())
        status, out = self.ask(INCIDENT, self.token("rosa"), url)
        self.assertEqual((status, out["refused"]), (200, False))
        self.assertIn("pilotkit_model_failures_total 1", self.get("/metrics", url)[1])

    def test_no_audit_record_means_no_answer(self):
        _, url = self.start(answerer=ExtractiveAnswerer(), audit_path=self.dir)  # a folder can't be appended to
        self.assertEqual(self.ask(INCIDENT, self.token("rosa"), url), (500, {"error": "internal error"}))

    def test_stops_answering_when_permissions_go_stale(self):
        now = [datetime.now(timezone.utc)]
        store = Store(self.dir / "state.db")
        native = json.loads((WS / "github.json").read_text())
        native["synced_at"] = now[0].isoformat()
        store.save("github", native, 1, 1)
        service, url = self.start(store_path=store.path, clock=lambda: now[0])
        question, token = "How do I run the ingest gateway locally?", self.idp.token("dev@kestrel.dev", lifetime=10**6)
        self.assertEqual(self.ask(question, token, url)[0], 200)
        self.assertEqual({d.source for d in service.assistant.ws.docs}, {"github"})

        now[0] += timedelta(hours=1)          # the reload loop has died
        self.assertEqual(self.ask(question, token, url)[0], 503)
        service.reload()
        self.assertEqual(self.ask(question, token, url)[0], 200)

        now[0] += timedelta(hours=24)         # reloads work, but nothing has synced for a day
        service.reload()
        self.assertEqual(self.ask(question, token, url)[0], 503)
        self.assertEqual(self.get("/readyz", url)[0], 503)
        self.assertEqual(self.get("/healthz", url)[0], 200)


if __name__ == "__main__":
    unittest.main()
