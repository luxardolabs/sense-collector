# Change Log

Technical change logs live in **[`app/change_logs/`](app/change_logs/)** — one file per version, named to match the `VERSION` file (`app/change_logs/2026.09.0.md`).

These are written for developers and operators: issue IDs, refactors, infra and ops changes, deploy steps. For the plain-language version of what changed, see **[`RELEASE_NOTES.md`](RELEASE_NOTES.md)**.

The format is defined in [`app/change_logs/writing-guide.md`](app/change_logs/writing-guide.md); the release process is `luxarch --doc FLEET-RELEASE-PROCESS`.

## Versions

- [2026.12.3](app/change_logs/2026.12.3.md) — 2026-12-31 — readings held in memory while InfluxDB is down and stored when it is back, bounded by age and size
- [2026.12.2](app/change_logs/2026.12.2.md) — 2026-12-31 — power updates renewed every 10 minutes, before Sense stops them; the reconnect timer counts power updates only
- [2026.12.1](app/change_logs/2026.12.1.md) — 2026-12-30 — bundled InfluxDB 2.10.3 and Grafana 13.4.1 (CVEs), every dependency at latest, no event refused over a field, guards to luxarch 0.393.0
- [2026.12.0](app/change_logs/2026.12.0.md) — 2026-12-21 — OS-layer CVEs cleared, control characters escaped in logged tracebacks, capped container logs, guards to luxarch 0.389.0
- [2026.11.1](app/change_logs/2026.11.1.md) — 2026-11-15 — zlib CVEs cleared, guards to luxarch 0.366.2 (logging v12), dev stacks moved to the dev host with a hardened dev Grafana guard, prod-bb make targets
- [2026.11.0](app/change_logs/2026.11.0.md) — 2026-11-05 — MFA login, WS auth limit really exits, nine recovered audit leads, apt CVE cleared, guards to luxarch 0.344.0
- [2026.10.3](app/change_logs/2026.10.3.md) — 2026-10-25 — adversarial audit burn-down (every finding fixed), image CVEs cleared, guards to luxarch 0.325.0 / luxaudit 0.15.0
- [2026.10.2](app/change_logs/2026.10.2.md) — 2026-10-10 — /adversarial fixes: WS token redacted at DEBUG, text-mode log forging, every platform scanned by digest, recursive .dockerignore
- [2026.10.1](app/change_logs/2026.10.1.md) — 2026-10-10 — guards to luxarch 0.276.0; fleet JSON logging; test block with a real InfluxDB; guarded + scanned release path; multidict CVE
- [2026.10.0](app/change_logs/2026.10.0.md) — 2026-10-02 — runtime image hardened (29 → 0 fixable CVEs), anyio/urllib3 floors, guards to luxarch 0.249.1
- [2026.09.1](app/change_logs/2026.09.1.md) — 2026-09-16 — WebSocket 401 recovery, run stacks as compose profiles
- [2026.09.0](app/change_logs/2026.09.0.md) — 2026-09-06 — security patches, health-check DST fix, narrowed exception handling

Releases before `2026.09.0` predate this standard and have no per-version file. `2026.8.0` (the first Luxardo Labs fleet-standard release) is described on its [GitHub release](https://github.com/luxardolabs/sense-collector/releases/tag/2026.8.0); the `2025.7.x` history is recorded internally.
