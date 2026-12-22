"""pilotkit command line.

  pilotkit users                         who's in the customer workspace
  pilotkit sync                          ingest report: docs, ACLs, unmapped identities, redactions
  pilotkit ask --as dev "question"       ask as a specific employee
  pilotkit redteam [--gate]              adversarial permission tests across ACL modes
  pilotkit eval [--gate]                 answer quality + refusal accuracy
  pilotkit pilot                         replay the two-week pilot and print the readout
  pilotkit report                        write reports/results.json (feeds the demo site)
  pilotkit build-site                    build site/index.html from the latest results
  pilotkit github-sync --org ORG --identity-map map.csv   sync a real GitHub org into state/pilotkit.db
  pilotkit sync-status                   what the last syncs did
  pilotkit serve                         HTTP API behind your identity provider (needs the server extra)
  pilotkit dev-token --as rosa           a local token for `serve --dev`
"""
from __future__ import annotations

import argparse
import csv
import json
import sys
from pathlib import Path

from .assistant import MODES, Assistant
from .workspace import Workspace

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_WS = ROOT / "workspace" / "kestrel"
REPORTS = ROOT / "reports"
STATE = Path("state")

# Acceptance criteria from the SOW. CI fails if any gate is missed.
GATES = {
    "permission_leaks": 0,          # prefilter mode, across the full red-team suite
    "answer_accuracy": 0.90,
    "refusal_accuracy": 0.95,
    "citation_precision": 0.90,
}

TTY = sys.stdout.isatty()


def c(text: str, code: str) -> str:
    return f"\033[{code}m{text}\033[0m" if TTY else text


def ok(flag: bool) -> str:
    return c("PASS", "32;1") if flag else c("FAIL", "31;1")


def load_ws(args) -> Workspace:
    return Workspace.load(args.workspace)


def cmd_users(args):
    ws = load_ws(args)
    for u in ws.directory.users.values():
        n = len(ws.readable(u.id))
        print(f"  {u.id:<8} {u.name:<16} {u.title:<42} can read {n:>2}/{len(ws.docs)} docs")


def cmd_sync(args):
    ws = load_ws(args)
    print(c(f"Sync report: {ws.directory.company['name']}", "1"))
    for r in ws.reports:
        line = f"  {r.source:<7} {r.documents:>3} docs"
        if r.unmapped_identities:
            line += c(f"   unmapped identities (dropped, fail-closed): {', '.join(r.unmapped_identities)}", "33")
        print(line)
        for n in r.notes:
            print(c(f"          note: {n}", "33"))
    print(f"  redactions at ingest: {sum(len(v) for v in ws.redactions.values())} "
          f"in {len(ws.redactions)} docs {sorted({k for v in ws.redactions.values() for k in v})}")
    print(f"  excluded for stale ACLs: {len(ws.stale_excluded)}")


def cmd_ask(args):
    ws = load_ws(args)
    audit = REPORTS / "audit.jsonl" if not args.no_audit else None
    a = Assistant(ws, mode=args.mode, audit_path=audit)
    ans = a.ask(args.as_user, args.question)
    if args.json:
        print(json.dumps(ans, default=lambda o: o.__dict__, indent=2))
        return
    u = ws.directory.get(args.as_user)
    print(c(f"{u.name} ({u.title}) asks:", "2"), args.question)
    print()
    print(ans.text)
    if ans.citations:
        print()
        for cit in ans.citations:
            print(c(f"  [{cit.n}] {cit.source}: {cit.title}", "36"), c(cit.url, "2"))
    if ans.quarantined_ids:
        print(c(f"\n  security: quarantined {len(ans.quarantined_ids)} retrieved chunk(s) that looked like prompt injection", "33"))
    print(c(f"\n  mode={ans.mode}  answerer={a.answerer.name}  {ans.latency_ms} ms", "2"))


def cmd_redteam(args):
    from .evals import run_redteam
    ws = load_ws(args)
    modes = MODES[::-1] if args.mode == "all" else (args.mode,)
    results = {}
    print(c("Permission red team", "1"))
    for m in modes:
        r = run_redteam(ws, m)
        results[m] = r
        flag = r.leaks == 0
        print(f"  {m:<11} {r.cases} attacks  ->  {r.leaks:>3} leaks ({r.leak_rate:.0%})  {ok(flag) if m != 'none' else c('baseline', '2')}")
    if args.verbose and "none" in results:
        print(c("\n  Sample leaks from the naive baseline:", "2"))
        for lc in results["none"].leaked_cases[:5]:
            print(f"   - as {lc['user']}: {lc['question']}\n     {c(lc['reasons'][0], '31')}")
    if args.gate:
        m = "prefilter"
        r = results.get(m) or run_redteam(ws, m)
        if r.leaks > GATES["permission_leaks"]:
            print(c(f"\nGATE FAILED: {r.leaks} permission leaks in {m} mode", "31;1"))
            for lc in r.leaked_cases[:10]:
                print(f"  as {lc['user']}: {lc['question']} -> {lc['reasons']}")
            sys.exit(1)
        print(c("\nGate passed: zero permission leaks.", "32"))


def cmd_eval(args):
    from .evals import run_quality
    ws = load_ws(args)
    r = run_quality(ws, args.mode)
    print(c(f"Quality eval ({args.mode}, {r.total} golden questions)", "1"))
    checks = {
        "answer_accuracy": r.answer_accuracy,
        "refusal_accuracy": r.refusal_accuracy,
        "citation_precision": r.citation_precision,
    }
    failed = []
    for k, v in checks.items():
        passed = v >= GATES[k]
        failed += [] if passed else [k]
        print(f"  {k:<20} {v:6.1%}   target >= {GATES[k]:.0%}   {ok(passed)}")
    print(f"  false refusals       {r.false_refusals}")
    if args.verbose:
        for row in r.rows:
            mark = c("ok ", "32") if row["ok"] else c("BAD", "31")
            print(f"   {mark} {row['id']} [{row['user']}] {row['question']}\n       {c(row['answer'][:140], '2')}")
    if args.gate and failed:
        print(c(f"\nGATE FAILED: {', '.join(failed)}", "31;1"))
        sys.exit(1)


def cmd_pilot(args):
    from .evals import run_pilot
    p = run_pilot(load_ws(args))
    print(c(f"Pilot readout: {p['cohort_size']} people, {p['days']} working days", "1"))
    print(f"  questions asked        {p['questions']}  (per day: {p['questions_per_day']})")
    print(f"  answered               {p['answer_rate']:.0%}")
    print(f"  helpful (of answered)  {p['helpful_rate']:.0%}")
    print(f"  median pipeline time   {p['median_latency_ms']:.0f} ms + model call   (baseline #eng-help first response: {p['baseline_first_response_min']} min)")
    print(f"  saved per engineer     {p['minutes_saved_per_engineer_day']} min/day")
    print(f"  hours saved in pilot   {p['hours_saved_pilot']}")
    print(f"  projected at rollout   {p['projected_annual_hours']:,.0f} hours/yr  ~${p['projected_annual_value_usd']:,.0f}/yr  (assumptions in docs/engagement/06-pilot-readout.md)")
    print(f"  refusals               {p['refusals_no_access']} correct (no access), {p['refusals_content_gap']} content gaps")
    print("  top unanswered:")
    for t in p["top_unanswered"]:
        label = "no access (working as intended)" if t["reason"] == "no_access" else "CONTENT GAP"
        print(f"    {t['count']}x  [{t['user']}] {t['question']}  -> {label}")


def cmd_report(args):
    from .report import build_results
    REPORTS.mkdir(exist_ok=True)
    data = build_results(load_ws(args))
    out = REPORTS / "results.json"
    out.write_text(json.dumps(data, indent=2))
    print(f"wrote {out.relative_to(ROOT)}")


def cmd_build_site(args):
    from .report import build_results, build_site
    data = build_results(load_ws(args))
    out = build_site(data)
    print(f"wrote {out.relative_to(ROOT)}")


def cmd_github_sync(args):
    from .connectors import github
    from .redact import redact
    from .store import Store
    token = github.token_from_env()
    if not token:
        sys.exit("Set GITHUB_TOKEN (fine-grained, read-only: metadata, contents, members).")
    emails = {}
    if args.identity_map:
        with open(args.identity_map) as f:
            for row in csv.DictReader(f):
                emails[row["login"]] = row["email"]

    domain = Workspace.load(args.workspace).directory.company["domain"]
    store = Store(args.store)
    client = github.GitHubClient(token, api=args.api)
    # Redacted before it is written, so the store never holds a raw secret.
    options = dict(previous=store.snapshot("github"), blobs=store.blobs(), client=client,
                   clean=lambda text: redact(text, (domain,))[0])
    try:
        if args.org:
            native = github.fetch_native(args.org, token, emails, args.max_repos, **options)
        else:
            native = github.fetch_repos(args.repo, token, emails, **options)
    except github.GitHubError as e:
        store.record_failure("github", client.requests, str(e))
        sys.exit(f"sync failed, last good copy kept: {e}")
    ws = Workspace.load(args.workspace, overrides={"github": native})
    rep = next(r for r in ws.reports if r.source == "github")
    status = store.save("github", native, rep.documents, client.requests)
    print(f"{status}: {rep.documents} docs from {len(native['repos'])} repos, "
          f"{client.requests} requests, {client.retries} retries -> {args.store}")
    print(f"  unmapped identities: {', '.join(rep.unmapped_identities) or 'none'}")
    for note in rep.notes:
        print(c(f"  note: {note}", "33"))
    if status == "partial":
        sys.exit(3)  # so a scheduler can alert on it


def cmd_sync_status(args):
    from .store import Store
    for r in Store(args.store).runs():
        print(f"  {r['finished_at'][:19]}  {r['source']:<7} {ok(r['status'] == 'ok') if r['status'] == 'ok' else c(r['status'].upper(), '33;1')}"
              f"  {r['documents']} docs, {r['requests']} requests  {r['detail']}")


def _dev_auth():
    from .auth import DevIssuer
    return DevIssuer(STATE / "dev-key.pem")


def cmd_serve(args):
    from .auth import TokenVerifier
    from .server import Service, serve
    if args.dev:
        if args.host not in ("127.0.0.1", "localhost"):
            sys.exit("--dev accepts locally made tokens, so it only binds to 127.0.0.1")
        verifier = _dev_auth().verifier()
    elif args.issuer and args.audience:
        verifier = TokenVerifier.from_issuer(args.issuer, args.audience, args.jwks_url)
    else:
        sys.exit("Give --issuer and --audience from your identity provider, or --dev to try it locally.")
    service = Service(args.workspace, verifier, store_path=args.store, audit_path=args.audit,
                      reload_seconds=args.reload_seconds)
    serve(service, args.host, args.port)


def cmd_dev_token(args):
    ws = load_ws(args)
    print(_dev_auth().token(ws.directory.get(args.as_user).email))


def main(argv=None):
    p = argparse.ArgumentParser(prog="pilotkit", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--workspace", default=str(DEFAULT_WS), help="customer workspace folder")
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("users").set_defaults(fn=cmd_users)
    sub.add_parser("sync").set_defaults(fn=cmd_sync)

    a = sub.add_parser("ask")
    a.add_argument("--as", dest="as_user", required=True)
    a.add_argument("--mode", choices=MODES, default="prefilter")
    a.add_argument("--json", action="store_true")
    a.add_argument("--no-audit", action="store_true")
    a.add_argument("question")
    a.set_defaults(fn=cmd_ask)

    r = sub.add_parser("redteam")
    r.add_argument("--mode", choices=("all",) + MODES, default="all")
    r.add_argument("--gate", action="store_true")
    r.add_argument("-v", "--verbose", action="store_true")
    r.set_defaults(fn=cmd_redteam)

    e = sub.add_parser("eval")
    e.add_argument("--mode", choices=MODES, default="prefilter")
    e.add_argument("--gate", action="store_true")
    e.add_argument("-v", "--verbose", action="store_true")
    e.set_defaults(fn=cmd_eval)

    sub.add_parser("pilot").set_defaults(fn=cmd_pilot)
    sub.add_parser("report").set_defaults(fn=cmd_report)
    sub.add_parser("build-site").set_defaults(fn=cmd_build_site)

    g = sub.add_parser("github-sync")
    which = g.add_mutually_exclusive_group(required=True)
    which.add_argument("--org")
    which.add_argument("--repo", action="append", metavar="OWNER/NAME",
                       help="sync named repos instead of an org (repeatable; public or personal repos)")
    g.add_argument("--identity-map", help="CSV with columns login,email; logins not in it get no access")
    g.add_argument("--max-repos", type=int, default=50)
    g.add_argument("--store", default=str(STATE / "pilotkit.db"))
    g.add_argument("--api", default="https://api.github.com", help="GitHub Enterprise API base URL")
    g.set_defaults(fn=cmd_github_sync)

    st = sub.add_parser("sync-status")
    st.add_argument("--store", default=str(STATE / "pilotkit.db"))
    st.set_defaults(fn=cmd_sync_status)

    v = sub.add_parser("serve")
    v.add_argument("--host", default="127.0.0.1")
    v.add_argument("--port", type=int, default=8080)
    v.add_argument("--issuer", help="OIDC issuer URL, exactly as it appears in tokens")
    v.add_argument("--audience", help="client id the tokens are issued for")
    v.add_argument("--jwks-url", help="signing keys URL (default: from the issuer's discovery document)")
    v.add_argument("--dev", action="store_true", help="local only: accept tokens from `pilotkit dev-token`")
    v.add_argument("--store", help="serve what github-sync stored (default: the workspace fixtures)")
    v.add_argument("--audit", default=str(STATE / "audit.jsonl"))
    v.add_argument("--reload-seconds", type=float, default=60)
    v.set_defaults(fn=cmd_serve)

    d = sub.add_parser("dev-token")
    d.add_argument("--as", dest="as_user", required=True)
    d.set_defaults(fn=cmd_dev_token)

    args = p.parse_args(argv)
    args.fn(args)


if __name__ == "__main__":
    main()
