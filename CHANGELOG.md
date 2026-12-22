# Changelog

## 0.2.0

- `pilotkit serve`: HTTP API with identity provider sign-in, health checks and metrics.
- `github-sync` survives rate limits, outages and lost access, keeps the last good copy in SQLite, and skips unchanged files.
- `github-sync --repo` for people without an org.
- The red team also runs through the HTTP service.
- Fixed: a sync that had stopped completely never counted as stale, because freshness was measured against the newest document instead of the clock.
- Fixed: internal emails were recognised only for the demo company's domain. The directory's domain is used now.
- Changed: `github-sync` writes to `state/pilotkit.db` instead of `github.live.json`.

## 0.1.0

- First version: connectors, permission red team, quality eval, pilot replay, demo site.
