# Runbook

For Kestrel's Platform team. Owner: Maya Okafor. Security contact: Lee Nakamura. Content gaps: Jordan Pike.

## Daily

Schedule `pilotkit github-sync` hourly (cron or similar) and alert on exit code 1 (failed, last good copy kept) or 3 (some repos failed). `pilotkit sync-status` shows recent runs. In the output, look for:
- unmapped identities: usually a bot or someone who left. Fix the mapping or leave it excluded. Don't add manual overrides without Security.
- stale ACL exclusions: a source didn't sync in 24h, so its docs are out of search. Usually an expired token.

Injection events (`prompt_injection_quarantined` in `state/audit.jsonl`) go to #security-alerts. Check the source message and remove it if it's malicious.

## Alerts worth having

- `/readyz` is 503: nobody is getting answers. Run `pilotkit sync-status` first; it's usually an expired token.
- `pilotkit_oldest_permissions_seconds` over 12 hours: a repo is failing to sync and will drop out at 24h.
- `pilotkit_model_failures_total` rising: the model API is failing and users are getting offline answers.
- `pilotkit_auth_rejected_total` jumping: a sign-in config change, or someone probing.

## Before every release

```
make gate
```

If the red team fails, don't ship. Some user can see something they shouldn't. The output lists the leaked cases. Fix the connector's permission mapping.

## Common stuff

- Add a golden question: append to `evals/golden.jsonl`, run `make eval`
- Add a restricted doc to the red team: add its id, planted strings and attack questions to `evals/canaries.json`
- Rotate a token: update it in the vault, next sync picks it up
- New GitHub org: `pilotkit github-sync --org <org> --identity-map logins.csv`
- "Why did X see Y?": find the request in the audit log (doc ids), then check that doc's readers on the access map
- Urgent offboarding: remove from Okta and from `directory.json`. The service picks that up within a minute; their existing token stops working then

## Escalation

- Possible permission leak: Lee immediately, then the vendor. Turn the assistant off until it's fixed.
- Broken connector: Platform on-call, then vendor support.
- Wrong answer: whoever owns the cited doc. Add a golden question once it's fixed.
