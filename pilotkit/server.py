"""HTTP API around the assistant.

  POST /ask      {"question": "..."} with an identity provider token -> answer + citations
  GET  /healthz  the process is up
  GET  /readyz   permissions are fresh enough to answer; 503 if not
  GET  /metrics  Prometheus text: counts and timings only, no questions or names

Put it behind a TLS-terminating proxy; it speaks plain HTTP.
"""
from __future__ import annotations

import json
import sys
import threading
import time
from collections import Counter
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from .answer import ClaudeAnswerer, ExtractiveAnswerer, default_answerer
from .assistant import Assistant
from .auth import AuthError, KeysUnavailable, TokenVerifier
from .store import Store
from .workspace import Workspace

MAX_BODY = 8_192
MAX_QUESTION = 1_000


class NotReady(Exception):
    pass


class FallbackAnswerer:
    """If the model API fails, answer offline from the same permitted docs."""

    def __init__(self, primary, on_failure):
        self.primary, self.backup, self.on_failure = primary, ExtractiveAnswerer(), on_failure
        self.name = primary.name

    def answer(self, question, hits, idf=None):
        try:
            return self.primary.answer(question, hits, idf)
        except Exception as e:  # any model failure; the user should still get an answer
            self.on_failure(e)
            return self.backup.answer(question, hits, idf)


class Service:
    def __init__(self, workspace_path, verifier: TokenVerifier, store_path=None, audit_path=None,
                 reload_seconds: float = 60, answerer=None, clock=lambda: datetime.now(timezone.utc)):
        self.workspace_path = Path(workspace_path)
        self.verifier = verifier
        self.store = Store(store_path) if store_path else None
        self.audit_path = audit_path
        self.reload_seconds = reload_seconds
        self.clock = clock
        self._given_answerer = answerer
        self.counts: Counter = Counter()
        self.seconds = 0.0
        self._lock = threading.Lock()
        self.assistant: Assistant | None = None
        self.loaded_at: datetime | None = None
        self.reload()

    def count(self, name: str, **labels) -> None:
        with self._lock:
            self.counts[(name, tuple(sorted(labels.items())))] += 1

    def _answerer(self, company: str):
        a = self._given_answerer or default_answerer(company)
        if isinstance(a, ClaudeAnswerer) or self._given_answerer:
            def failed(e):
                self.count("model_failures_total")
                print(f"model call failed, answered offline: {type(e).__name__}", file=sys.stderr)
            return FallbackAnswerer(a, failed)
        return a

    def reload(self) -> None:
        """Rebuild from the last sync. Runs on a timer so revoked access and expired
        permissions take effect without a restart."""
        now = self.clock()
        if self.store:
            # Only stored sources: mixing live data with fixtures would be nonsense.
            live = self.store.snapshots()
            ws = Workspace.load(self.workspace_path, overrides=live, only=set(live), as_of=now)
        else:
            ws = Workspace.load(self.workspace_path)
        self.assistant = Assistant(ws, answerer=self._answerer(ws.directory.company["name"]),
                                   audit_path=self.audit_path)
        self.loaded_at = now

    def reload_forever(self) -> None:
        while True:
            time.sleep(self.reload_seconds)
            try:
                self.reload()
            except Exception as e:  # keep trying; `current` stops answering if this goes on
                self.count("reload_failures_total")
                print(f"reload failed: {type(e).__name__}: {e}", file=sys.stderr)

    def current(self) -> Assistant:
        age = (self.clock() - self.loaded_at).total_seconds()
        if age > 5 * self.reload_seconds + 60:
            raise NotReady("permissions have not been reloaded recently")
        if not self.assistant.ws.docs:
            raise NotReady("no documents with fresh permissions")
        return self.assistant

    def ask(self, auth_header: str | None, question: str) -> dict:
        assistant = self.current()
        user = self.verifier.user(auth_header, assistant.ws.directory)
        ans = assistant.ask(user.id, question)
        with self._lock:
            self.seconds += ans.latency_ms / 1000
        self.count("questions_total", outcome="refused" if ans.refused else "answered")
        if ans.quarantined_ids:
            self.count("injections_quarantined_total")
        return {
            "answer": ans.text,
            "refused": ans.refused,
            "citations": [{"n": x.n, "id": x.doc_id, "source": x.source, "title": x.title, "url": x.url}
                          for x in ans.citations],
        }

    def metrics(self) -> str:
        with self._lock:
            lines = []
            for (name, labels), n in sorted(self.counts.items()):
                tag = "{" + ",".join(f'{k}="{v}"' for k, v in labels) + "}" if labels else ""
                lines.append(f"pilotkit_{name}{tag} {n}")
            lines.append(f"pilotkit_answer_seconds_sum {self.seconds:.4f}")
        ws = self.assistant.ws
        lines.append(f"pilotkit_documents {len(ws.docs)}")
        lines.append(f"pilotkit_documents_stale {len(ws.stale_excluded)}")
        if ws.docs and self.store:
            oldest = min(d.synced_at for d in ws.docs)
            lines.append(f"pilotkit_oldest_permissions_seconds {(self.clock() - oldest).total_seconds():.0f}")
        if self.store and (runs := self.store.runs(1)):
            lines.append(f"pilotkit_last_sync_ok {int(runs[0]['status'] == 'ok')}")
        return "\n".join(lines) + "\n"


def make_server(service: Service, host: str, port: int) -> ThreadingHTTPServer:
    class Handler(BaseHTTPRequestHandler):
        server_version = "pilotkit"
        sys_version = ""
        timeout = 30

        def _send(self, status: int, body, content_type="application/json") -> None:
            data = body.encode() if isinstance(body, str) else json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            if status == 401:
                self.send_header("WWW-Authenticate", "Bearer")
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            if self.path == "/healthz":
                self._send(200, {"status": "up"})
            elif self.path == "/readyz":
                try:
                    service.current()
                    self._send(200, {"status": "ready"})
                except NotReady as e:
                    self._send(503, {"status": "not ready", "reason": str(e)})
            elif self.path == "/metrics":
                self._send(200, service.metrics(), "text/plain; version=0.0.4")
            else:
                self._send(404, {"error": "not found"})

        def do_POST(self):
            if self.path != "/ask":
                return self._send(404, {"error": "not found"})
            try:
                size = int(self.headers.get("Content-Length", ""))
            except ValueError:
                size = -1
            if not 0 <= size <= MAX_BODY:
                self.close_connection = True
                return self._send(413 if size > MAX_BODY else 411, {"error": "bad request size"})
            try:
                question = json.loads(self.rfile.read(size))["question"]
                if not isinstance(question, str) or not 0 < len(question.strip()) <= MAX_QUESTION:
                    raise ValueError
            except (ValueError, KeyError, TypeError):
                return self._send(400, {"error": f"send {{\"question\": \"...\"}}, up to {MAX_QUESTION} characters"})
            try:
                self._send(200, service.ask(self.headers.get("Authorization"), question))
            except AuthError as e:
                service.count("auth_rejected_total", reason=e.reason)
                self._send(e.status, {"error": "sign in again" if e.status == 401 else "no access"})
            except (NotReady, KeysUnavailable) as e:
                service.count("unavailable_total")
                print(f"unavailable: {e}", file=sys.stderr)
                self._send(503, {"error": "temporarily unavailable"})
            except Exception as e:  # includes a failed audit write: no record, no answer
                service.count("errors_total")
                print(f"request failed: {type(e).__name__}: {e}", file=sys.stderr)
                self._send(500, {"error": "internal error"})

        def log_message(self, *args):  # questions live in the audit log only
            pass

    server = ThreadingHTTPServer((host, port), Handler)
    server.daemon_threads = True
    return server


def serve(service: Service, host: str, port: int) -> None:
    threading.Thread(target=service.reload_forever, daemon=True).start()
    server = make_server(service, host, port)
    print(f"pilotkit on http://{host}:{server.server_address[1]}, {len(service.assistant.ws.docs)} docs", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
