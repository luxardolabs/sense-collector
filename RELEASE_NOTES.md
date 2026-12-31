# Release Notes

Release notes live in **[`app/release_notes/`](app/release_notes/)** — one file per version, named to match the `VERSION` file (`app/release_notes/2026.09.0.md`).

These are written for the people running this collector: what you would actually notice, in plain language. For the technical detail behind each release, see **[`CHANGELOG.md`](CHANGELOG.md)**.

The format is defined in [`app/release_notes/writing-guide.md`](app/release_notes/writing-guide.md).

## Versions

- [2026.12.3](app/release_notes/2026.12.3.md) — 2026-12-31 — readings survive a database outage of up to 10 minutes; drop-in upgrade
- [2026.12.2](app/release_notes/2026.12.2.md) — 2026-12-31 — fixes a gap in the power readings every 15 minutes; everyone should upgrade
- [2026.12.1](app/release_notes/2026.12.1.md) — 2026-12-30 — security update for the bundled InfluxDB and Grafana; copy your data volumes before upgrading them; short two-factor secrets are refused
- [2026.12.0](app/release_notes/2026.12.0.md) — 2026-12-21 — security update; container logs capped at 50 MB; drop-in upgrade
- [2026.11.1](app/release_notes/2026.11.1.md) — 2026-11-15 — security update; development dashboards reached by name with a required password
- [2026.11.0](app/release_notes/2026.11.0.md) — 2026-11-05 — two-factor sign-in, restart instead of going quiet, security update; prod hosts that set OUTPUT_DIR switch to OUTPUT_DIR_TYLE / OUTPUT_DIR_BB
- [2026.10.3](app/release_notes/2026.10.3.md) — 2026-10-25 — security and reliability update; set TAG= and your own InfluxDB token before upgrading
- [2026.10.2](app/release_notes/2026.10.2.md) — 2026-10-10 — security update: login token hidden from debug logs; every image architecture scanned
- [2026.10.1](app/release_notes/2026.10.1.md) — 2026-10-10 — logs are JSON on stdout (file logging removed), multidict security fix
- [2026.10.0](app/release_notes/2026.10.0.md) — 2026-10-02 — security update; drop-in upgrade
- [2026.09.1](app/release_notes/2026.09.1.md) — 2026-09-16 — fixes a collector that could silently stop recording
- [2026.09.0](app/release_notes/2026.09.0.md) — 2026-09-06 — security patches and a health-check fix; drop-in upgrade

## Surfaces

Sense Collector is headless — it has no user interface, so the surface badges are labels only and nothing renders them. This repo uses two:

- `Collector` — the running collector itself: what it reads, writes and logs.
- `Deployment` — the image, compose stacks and anything you run to operate it.
