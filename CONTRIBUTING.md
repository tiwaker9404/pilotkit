# Contributing

## Setup

```bash
git clone https://github.com/tiwaker9404/pilotkit && cd pilotkit
python -m venv .venv && . .venv/bin/activate
pip install -e ".[server]"
make gate      # tests, red team, quality eval. Under a minute, no API key
```

## Good places to start

- **Live Linear, Notion or Slack fetching.** Each `normalize()` already works on API-shaped data. The missing part is a `fetch_native()` like the one in `pilotkit/connectors/github.py`, following the failure policy in its comments, with tests against a local stand-in like `tests/fake_github.py`.
- **Harder questions.** Add a line to `evals/golden.jsonl`, or a restricted doc and attack to `evals/canaries.json`. A case that fails is a useful contribution on its own.
- **More secret formats** in `pilotkit/redact.py`, with a test.

## Rules for changes

- Zero leaks. `make gate` fails on one, and that is never waived.
- When permissions are unknown, exclude the document. Every new failure path needs a test showing that.
- The core stays free of dependencies. Extras go behind an optional install.
- All data in `workspace/` is made up. Never commit real company data.

Found a way to see something you shouldn't? Please use GitHub's private vulnerability reporting on the Security tab, or if that's unavailable, open an issue that says only that you have one.
