"""GitHub connector.

public repo   -> everyone
internal repo -> org members (not outside collaborators) + collaborators
private repo  -> granted teams + direct collaborators
"""
from __future__ import annotations

import base64
import http.client
import json
import os
import re
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone

from ..identity import Directory
from ..models import PUBLIC, Document, SyncReport
from .base import IdentityMap, parse_ts


def normalize(native: dict, directory: Directory) -> tuple[list[Document], SyncReport]:
    report = SyncReport(source="github")
    emails = {m["login"]: m.get("saml_email") for m in native["members"]}
    emails.update({c["login"]: c.get("email") for c in native.get("outside_collaborators", [])})
    ids = IdentityMap(directory, emails, report)
    org_members = ids.resolve(m["login"] for m in native["members"] if m.get("saml_email"))
    teams = {t["slug"]: t["members"] for t in native["teams"]}
    org = native["org"]
    report.notes.extend(native.get("notes", []))

    docs = []
    for repo in native["repos"]:
        collaborators = ids.resolve(c["login"] for c in repo.get("collaborators", []))
        vis = repo["visibility"]
        if vis == "public":
            acl = {PUBLIC}
        elif vis == "internal":
            acl = set(org_members) | collaborators
        elif vis == "private":
            acl = set(collaborators)
            for grant in repo.get("teams", []):
                acl |= ids.resolve(teams.get(grant["slug"], []))
        else:  # unknown visibility: fail closed
            report.notes.append(f"{repo['name']}: unknown visibility '{vis}', skipped")
            continue
        # A repo carried over from an earlier sync keeps its own, older timestamp,
        # so the ACL freshness check still expires it on schedule.
        synced = parse_ts(repo.get("synced_at") or native["synced_at"])
        for f in repo["files"]:
            docs.append(Document(
                id=f"github:{repo['name']}/{f['path']}",
                source="github",
                container=f"{org}/{repo['name']}",
                title=f.get("title") or f"{repo['name']}/{f['path']}",
                text=f["content"],
                url=f"https://github.com/{org}/{repo['name']}/blob/main/{f['path']}",
                acl=frozenset(acl),
                synced_at=synced,
            ))
    report.documents = len(docs)
    return docs, report


# --------------------------------------------------------------------------
# Live mode: fetch the same native shape from the GitHub REST API.
#
# Failure policy, per repo:
#   temporary failure (rate limit, 5xx, dropped connection) after retries
#       -> keep the last good copy, with its old timestamp, until the ACL TTL drops it
#   definite answer (403, 404: access removed, repo gone)
#       -> drop the repo now
#   visibility changed since the last good copy
#       -> never reuse it, the old permissions no longer apply
# If the org-level lists (members, teams) can't be read, the whole sync fails and
# nothing is written.
# --------------------------------------------------------------------------

API = "https://api.github.com"
DOC_PATH = re.compile(r"^(README\.md|docs/.+\.md)$", re.IGNORECASE)
MAX_DOC_BYTES = 200_000


class GitHubError(Exception):
    def __init__(self, message: str, status: int | None = None, transient: bool = False):
        super().__init__(message)
        self.status = status
        self.transient = transient


class GitHubClient:
    def __init__(self, token: str, api: str = API, attempts: int = 4, max_wait: float = 60.0, sleep=time.sleep):
        self.token = token
        self.api = api.rstrip("/")
        self.attempts = attempts
        self.max_wait = max_wait      # longest single wait; a rate limit further out than this fails the call
        self.sleep = sleep
        self.requests = 0
        self.retries = 0

    def _wait_for(self, e: urllib.error.HTTPError, attempt: int) -> float | None:
        """Seconds to wait before retrying this response, or None if retrying is pointless."""
        after, remaining = e.headers.get("Retry-After"), e.headers.get("X-RateLimit-Remaining")
        if e.code in (403, 429):
            if after and after.isdigit():
                return float(after)
            if remaining == "0":
                return max(0.0, float(e.headers.get("X-RateLimit-Reset", 0)) - time.time()) + 1
            return 2.0 ** attempt if e.code == 429 else None
        return 2.0 ** attempt if e.code >= 500 else None

    def _req(self, url: str):
        path = url[len(self.api):]
        for attempt in range(self.attempts):
            req = urllib.request.Request(url, headers={
                "Authorization": f"Bearer {self.token}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
                "User-Agent": "pilotkit",
            })
            self.requests += 1
            try:
                with urllib.request.urlopen(req, timeout=30) as resp:
                    return json.loads(resp.read().decode()), resp.headers.get("Link", "")
            except urllib.error.HTTPError as e:
                wait, status, why = self._wait_for(e, attempt), e.code, f"HTTP {e.code}"
                if wait is None:
                    raise GitHubError(f"{path}: {why}", status) from e
            except (urllib.error.URLError, http.client.HTTPException, OSError, ValueError) as e:
                wait, status, why = 2.0 ** attempt, None, type(e).__name__
            if attempt + 1 == self.attempts or wait > self.max_wait:
                raise GitHubError(f"{path}: {why} after {attempt + 1} attempt(s)", status, transient=True)
            self.retries += 1
            self.sleep(wait)

    def get(self, path: str):
        body, _ = self._req(f"{self.api}{path}")
        return body

    def paginate(self, path: str) -> list:
        sep = "&" if "?" in path else "?"
        url, out = f"{self.api}{path}{sep}per_page=100", []
        while url:
            body, link = self._req(url)
            out.extend(body)
            m = re.search(r'<([^>]+)>;\s*rel="next"', link)
            url = m.group(1) if m else None
            if url and not url.startswith(self.api + "/"):
                raise GitHubError(f"{path}: next page points at another host")  # would send the token there
        return out


def _fetch_files(gh: GitHubClient, full: str, branch: str, blobs, clean, notes: list[str]) -> list[dict]:
    try:
        tree = gh.get(f"/repos/{full}/git/trees/{branch}?recursive=1")
    except GitHubError as e:
        if e.status == 409:  # GitHub's answer for a repo with no commits
            return []
        raise
    if tree.get("truncated"):
        notes.append(f"{full}: file list truncated by GitHub, some docs may be missing")
    files = []
    for node in tree.get("tree", []):
        if node["type"] != "blob" or not DOC_PATH.match(node["path"]):
            continue
        if node.get("size", 0) >= MAX_DOC_BYTES:
            notes.append(f"{full}/{node['path']}: over {MAX_DOC_BYTES // 1000} KB, skipped")
            continue
        text = blobs.get(node["sha"])  # a blob sha never changes content, so a hit needs no request
        if text is None:
            blob = gh.get(f"/repos/{full}/git/blobs/{node['sha']}")
            text = clean(base64.b64decode(blob["content"]).decode("utf-8", "replace"))
            blobs[node["sha"]] = text
        files.append({"path": node["path"], "sha": node["sha"],
                      "title": f"{full.split('/')[1]}/{node['path']}", "content": text})
    return files


def _fetch_repo(gh: GitHubClient, r: dict, owner: str, blobs, clean, notes: list[str]) -> dict:
    name, vis = r["name"], r.get("visibility", "private")
    full, grants, collabs = f"{owner}/{name}", [], []
    if vis != "public":
        personal = r.get("owner", {}).get("type") == "User"  # personal repos have no teams
        if not personal:
            grants = [{"slug": t["slug"], "permission": t.get("permission", "pull")}
                      for t in gh.paginate(f"/repos/{full}/teams")]
        collabs = [{"login": c["login"]}
                   for c in gh.paginate(f"/repos/{full}/collaborators?affiliation=direct")]
    # Permissions first: if they can't be read, no content is fetched at all.
    files = _fetch_files(gh, full, r["default_branch"], blobs, clean, notes)
    return {"name": name, "visibility": vis, "synced_at": datetime.now(timezone.utc).isoformat(),
            "teams": grants, "collaborators": collabs, "files": files}


def _collect(gh, listing, owner, previous, blobs, clean, notes) -> tuple[list[dict], list[str]]:
    last_good = {r["name"]: r for r in (previous or {}).get("repos", [])}
    repos, degraded = [], []
    for r in listing:
        try:
            repos.append(_fetch_repo(gh, r, owner, blobs, clean, notes))
        except GitHubError as e:
            degraded.append(r["name"])
            old = last_good.get(r["name"])
            if e.transient and old and old["visibility"] == r.get("visibility", "private"):
                repos.append(old)
                notes.append(f"{r['name']}: {e}; kept the copy from {old['synced_at']}")
            else:
                notes.append(f"{r['name']}: {e}; excluded")
    return repos, degraded


def fetch_native(org: str, token: str, identity_emails: dict[str, str], max_repos: int = 50, *,
                 previous: dict | None = None, blobs=None, clean=lambda t: t,
                 client: GitHubClient | None = None) -> dict:
    # GitHub doesn't return corporate emails on the REST user object, so the
    # login -> email map comes in as a CSV instead of guessing.
    gh = client or GitHubClient(token)
    blobs = {} if blobs is None else blobs
    notes: list[str] = []
    members = [{"login": m["login"], "saml_email": identity_emails.get(m["login"])}
               for m in gh.paginate(f"/orgs/{org}/members")]
    teams = []
    for t in gh.paginate(f"/orgs/{org}/teams"):
        tm = gh.paginate(f"/orgs/{org}/teams/{t['slug']}/members")
        teams.append({"slug": t["slug"], "members": [m["login"] for m in tm]})
    outside = [{"login": c["login"], "email": identity_emails.get(c["login"])}
               for c in gh.paginate(f"/orgs/{org}/outside_collaborators")]
    listing = gh.paginate(f"/orgs/{org}/repos?type=all")
    if len(listing) > max_repos:
        notes.append(f"{len(listing)} repos found, only the first {max_repos} synced (raise --max-repos)")
    repos, degraded = _collect(gh, listing[:max_repos], org, previous, blobs, clean, notes)
    return {
        "org": org,
        "synced_at": datetime.now(timezone.utc).isoformat(),
        "members": members,
        "outside_collaborators": outside,
        "teams": teams,
        "repos": repos,
        "degraded": degraded,
        "notes": notes,
    }


def fetch_repos(full_names: list[str], token: str, identity_emails: dict[str, str], *,
                previous: dict | None = None, blobs=None, clean=lambda t: t,
                client: GitHubClient | None = None) -> dict:
    """Sync named repos of one owner, for people without an org. Public repos and
    private personal repos only: an org's private repos need its team list, so use --org."""
    gh = client or GitHubClient(token)
    blobs = {} if blobs is None else blobs
    owners = {n.split("/")[0] for n in full_names}
    if len(owners) != 1 or any(n.count("/") != 1 for n in full_names):
        raise ValueError("give repos as owner/name, all with the same owner")
    owner = owners.pop()
    notes: list[str] = []
    listing, degraded = [], []
    for full in full_names:
        try:
            r = gh.get(f"/repos/{full}")
        except GitHubError as e:
            # Current visibility is unknown, so an old copy can't be trusted either.
            degraded.append(full.split("/")[1])
            notes.append(f"{full}: {e}; excluded")
            continue
        if r.get("visibility", "private") != "public" and r.get("owner", {}).get("type") != "User":
            degraded.append(r["name"])
            notes.append(f"{full}: private org repo, needs --org to resolve teams; excluded")
            continue
        listing.append(r)
    repos, failed = _collect(gh, listing, owner, previous, blobs, clean, notes)
    logins = {c["login"] for r in repos for c in r["collaborators"]}
    return {
        "org": owner,
        "synced_at": datetime.now(timezone.utc).isoformat(),
        "members": [],
        "outside_collaborators": [{"login": x, "email": identity_emails.get(x)} for x in sorted(logins)],
        "teams": [],
        "repos": repos,
        "degraded": degraded + failed,
        "notes": notes,
    }


def token_from_env() -> str | None:
    return os.environ.get("GITHUB_TOKEN")
