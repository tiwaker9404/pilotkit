"""A local stand-in for the GitHub API that can be told to misbehave."""
import base64
import hashlib
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit


def sha(text):
    return hashlib.sha1(text.encode()).hexdigest()


class FakeGitHub:
    def __init__(self):
        self.members = ["mokafor", "devr-k"]
        self.teams = {"platform": ["mokafor"]}
        self.repos = {
            "infra": {"visibility": "private", "teams": ["platform"], "collaborators": [],
                      "files": {"README.md": "Infra runs on Postgres 16."}},
            "handbook": {"visibility": "internal", "teams": [], "collaborators": [],
                         "files": {"docs/oncall.md": "On-call rotates weekly."}},
        }
        self.faults = []       # [path part, status or "drop", headers, times left]
        self.log = []
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                url = urlsplit(self.path)
                fake.log.append(url.path)
                for f in fake.faults:
                    if f[0] in url.path and f[3] > 0:
                        f[3] -= 1
                        if f[1] == "drop":
                            self.connection.close()
                            return
                        return self.reply(f[1], {"message": "fault"}, f[2])
                body = fake.route(url.path)
                self.reply(200 if body is not None else 404, body if body is not None else {})

            def reply(self, status, body, headers=None):
                data = json.dumps(body).encode()
                self.send_response(status)
                for k, v in (headers or {}).items():
                    self.send_header(k, v)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *a):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, args=(0.02,), daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()

    def fail(self, part, status, headers=None, times=10**6):
        self.faults.append([part, status, headers, times])

    def rate_limit_reset_in(self, seconds):
        return {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": str(int(time.time()) + seconds)}

    def route(self, path):
        p = path.strip("/").split("/")
        logins = lambda names: [{"login": n} for n in names]
        if p[0] == "orgs":
            if p[2:] == ["members"]:
                return logins(self.members)
            if p[2:] == ["teams"]:
                return [{"slug": s} for s in self.teams]
            if p[2] == "teams":
                return logins(self.teams[p[3]])
            if p[2:] == ["outside_collaborators"]:
                return []
            if p[2:] == ["repos"]:
                return [self.describe(n) for n in self.repos]
        repo = self.repos.get(p[2]) if p[0] == "repos" else None
        if repo is None:
            return None
        if len(p) == 3:
            return self.describe(p[2])
        if p[3] == "teams":
            return [{"slug": s, "permission": "pull"} for s in repo["teams"]]
        if p[3] == "collaborators":
            return logins(repo["collaborators"])
        if p[4] == "trees":
            return {"truncated": False, "tree": [{"type": "blob", "path": k, "sha": sha(t), "size": len(t)}
                                                 for k, t in repo["files"].items()]}
        if p[4] == "blobs":
            text = next(t for t in repo["files"].values() if sha(t) == p[5])
            return {"content": base64.b64encode(text.encode()).decode()}

    def describe(self, name):
        return {"name": name, "visibility": self.repos[name]["visibility"], "default_branch": "main",
                "owner": {"type": "Organization"}}
