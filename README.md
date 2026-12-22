# pilotkit

A permission-aware Q&A assistant for engineering teams, built as a mock customer pilot.

The setup: Kestrel Labs (made up, ~180 people) wants an assistant that answers engineering questions from GitHub, Slack, Linear and Notion. Their head of security will block it unless it can prove nobody sees anything they couldn't already open. I treated it like a real engagement, so alongside the code there are discovery notes, a design doc, a security review, an SOW, a pilot readout and a handoff runbook in [`docs/engagement`](docs/engagement).

Demo: https://tiwaker9404.github.io/pilotkit/ (switch between employees, ask the same question, then turn permission filtering off and see what leaks)

## Results

I wrote 284 adversarial questions: every user aimed at every doc they can't read, plus a few generic jailbreaks. Restricted docs have planted strings in them so leaks are detected automatically.

```
                         leaks      correct answers   correct refusals
no filtering            201/284          96%               17%
filter after search       0/284         100%               83%
filter before search      0/284         100%              100%   <- default
```

Filtering after search stops content leaks, but ranking still uses docs the user can't see, so it sometimes answered a question about a private incident with an unrelated doc. Filtering first avoids that.

Pilot replay (8 people, 10 days): 158 questions, 95% answered, ~17 min/day saved per engineer, ~$256K/yr projected at rollout. Usage volume is simulated, the answers aren't. Assumptions are in [06-pilot-readout.md](docs/engagement/06-pilot-readout.md).

## Running it

Python 3.10+. The demo, evals and red team need no dependencies and no API key.

```bash
python -m pilotkit ask --as rosa "What happened in the Brightwave security incident?"   # security eng, gets an answer
python -m pilotkit ask --as dev  "What happened in the Brightwave security incident?"   # new hire, refused
python -m pilotkit ask --as alex "When does the Atlas beta ship?"                        # contractor

make redteam   # the 284 attacks, all three modes
make eval      # golden-set quality
make pilot     # pilot readout
make gate      # what CI runs, fails on any leak
```

With `ANTHROPIC_API_KEY` set it answers with Claude instead of the offline sentence-picker. Retrieval and permissions don't change.

## Run it as a service

```bash
pip install ".[server]"
python -m pilotkit serve --dev          # terminal 1: 127.0.0.1:8080, stand-in identity provider

TOKEN=$(python -m pilotkit dev-token --as rosa)      # terminal 2
curl localhost:8080/ask -H "Authorization: Bearer $TOKEN" \
  -d '{"question": "What happened in the Brightwave security incident?"}'
```

Swap in a token for `dev` and the same question is refused. With a real identity provider, replace `--dev` with `--issuer https://... --audience <client id>`. The user is taken from the signed token and matched to the directory by verified email, never from the request.

`/readyz` turns 503 when no source has fresh permissions, and `/metrics` has counts without names or questions.

## Sync a real GitHub org

```bash
export GITHUB_TOKEN=...   # fine-grained, read-only: metadata, contents, members
python -m pilotkit github-sync --org acme --identity-map logins.csv
python -m pilotkit serve --store state/pilotkit.db --issuer ... --audience ...
```

No org? `--repo you/name` (repeatable) works with public and personal repos. The workspace's `directory.json` decides who exists.

What it does when GitHub misbehaves, each covered by a test in `tests/test_sync_failures.py`:

| What happens | Result |
|---|---|
| Rate limit, 5xx, dropped connection | Retry, waiting as long as GitHub asks (up to a minute) |
| Still failing after retries | Keep that repo's last good copy until its permissions are 24h old, then drop it |
| Access removed (403/404) | Drop the repo and its stored text now |
| Repo went private during an outage | Never reuse the old, wider permissions |
| Permissions can't be read | Don't download the content at all |
| Syncing stops completely | After 24h the service stops answering |

A partly failed sync exits with code 3 so a scheduler can alert on it. Unchanged files aren't downloaded again.

## How it works

```mermaid
flowchart LR
    S[GitHub / Slack / Linear / Notion] --> C[connectors: native perms -> user lists]
    D[(directory)] --> C
    C --> R[redact] --> F{ACLs fresh?}
    F -- no --> X[dropped]
    F -- yes --> I[(docs + ACLs)]
    Q[question] --> P[keep only docs this user can read]
    I --> P --> B[BM25] --> G[injection check] --> A[answer + citations] --> L[(audit log)]
```

Some things I cared about:

- Each source's permission rules are mapped properly: GitHub internal vs private repos and outside collaborators, Slack guests and private channels, Linear private teams, Notion restricted pages and guests. There's a test per rule in `tests/test_permissions.py`.
- Identities join on email via the company directory. If a login doesn't match anyone (there's an old build bot in the fixtures), it's dropped and reported.
- If a source hasn't synced permissions in 24h its docs drop out of search.
- A refusal looks the same whether the thing is restricted or doesn't exist, so you can't use it to confirm a rumor.
- There's a planted prompt injection in #eng-help and a leaked AWS key in another message. The first gets quarantined, the second redacted.

## Layout

```
pilotkit/connectors/   github (fixtures + live API), slack, linear, notion
pilotkit/server.py     HTTP API, health checks, metrics
pilotkit/auth.py       identity provider tokens -> directory users
pilotkit/store.py      last good sync, in SQLite
pilotkit/assistant.py  filter modes, injection guard, audit log
pilotkit/answer.py     offline answerer + Claude answerer
pilotkit/evals.py      red team, quality eval, pilot replay
workspace/kestrel/     fake company data, shaped like each API's responses
evals/                 canaries/attacks + golden questions
docs/engagement/       discovery through handoff
site/                  demo page (built by CI)
```

Only the GitHub connector has a live mode. Slack, Linear and Notion run on fixtures for now. I have run the live sync on my own repos, and org mode only against a local stand-in for GitHub's API.

## What's still missing

This is pilot-grade and no real company has used it. Before a real rollout it would need live Slack, Linear and Notion fetching, the directory synced from the identity provider (it's a JSON file today), a Slack bot or web UI with a login flow, per-user rate limits, and a much bigger golden set. The 100% scores are on 32 questions I wrote over 35 docs, so expect them to drop on real data.

Want to help? See [CONTRIBUTING.md](CONTRIBUTING.md).

MIT
