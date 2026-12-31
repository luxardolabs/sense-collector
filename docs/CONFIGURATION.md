# Sense Collector Configuration Guide

This document describes all available configuration options for Sense Collector. All configuration is done through environment variables with the `SENSE_COLLECTOR_` prefix.

## Table of Contents

- [Required Configuration](#required-configuration)
- [API Configuration](#api-configuration)
- [WebSocket Configuration](#websocket-configuration)
- [HTTP Configuration](#http-configuration)
- [Connection Pool Configuration](#connection-pool-configuration)
- [Queue Configuration](#queue-configuration)
- [Device Configuration](#device-configuration)
- [InfluxDB Configuration](#influxdb-configuration)
- [Logging Configuration](#logging-configuration)
- [Export Configuration](#export-configuration)
- [Data Processing Configuration](#data-processing-configuration)
- [Measurement Names](#measurement-names)

## Required Configuration

These environment variables MUST be set for the application to run:

| Variable                          | Description                                                                                                                | Example                 |
| --------------------------------- | -------------------------------------------------------------------------------------------------------------------------- | ----------------------- |
| `SENSE_COLLECTOR_API_USERNAME`    | Your Sense account email                                                                                                   | `user@example.com`      |
| `SENSE_COLLECTOR_API_PASSWORD`    | Your Sense account password                                                                                                | `your-password`         |
| `SENSE_COLLECTOR_INFLUXDB_URL`    | InfluxDB server URL                                                                                                        | `http://localhost:8086` |
| `SENSE_COLLECTOR_INFLUXDB_TOKEN`  | InfluxDB authentication token. A stack that reads the real Sense cloud refuses the demo/e2e tokens committed in this repo. | `your-token`            |
| `SENSE_COLLECTOR_INFLUXDB_ORG`    | InfluxDB organization                                                                                                      | `your-org`              |
| `SENSE_COLLECTOR_INFLUXDB_BUCKET` | InfluxDB bucket name                                                                                                       | `sense-data`            |

## Multi-factor authentication

An account with multi-factor authentication (2FA) on cannot log in with its password alone: Sense answers with a request for the 6-digit code. A headless collector cannot be prompted, so give it the account's **TOTP secret**, and it computes the current code on every login and token renewal.

| Variable                     | Default | Description                                                                                                                                                                                                                         |
| ---------------------------- | ------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `SENSE_COLLECTOR_MFA_SECRET` | (unset) | The base32 TOTP secret of an MFA-enabled Sense account. Case and any whitespace (the groups an authenticator shows) are ignored. Unset: password-only login. Masked in the startup log; startup refuses a value that is not base32. |

The secret is the seed the Sense app shows when 2FA is turned on (often only as a QR code, whose `otpauth://` link carries it as `secret=`). It is a credential: anyone holding it with the password can log in, so keep it in the stack's gitignored `.env.<stack>` file only. If the account has MFA on and the secret is unset, the login stops with an error naming `SENSE_COLLECTOR_MFA_SECRET`. The container's clock must be correct to within about 30 seconds, since the code changes every 30 seconds.

## API Configuration

### URLs and Endpoints

| Variable                       | Default                                   | Description        |
| ------------------------------ | ----------------------------------------- | ------------------ |
| `SENSE_COLLECTOR_API_BASE_URL` | `https://api.sense.com/apiservice/api/v1` | Sense API base URL |
| `SENSE_COLLECTOR_WS_BASE_URL`  | `wss://clientrt.sense.com`                | WebSocket base URL |

No URL setting takes credentials. Startup refuses any `@` (a `user:password@`, encoded or not) in `SENSE_COLLECTOR_API_BASE_URL`, `SENSE_COLLECTOR_WS_BASE_URL` or `SENSE_COLLECTOR_INFLUXDB_URL`, because Sense authenticates with the account login and InfluxDB with its token, and the URL appears in error log lines.

A URL that names the Sense cloud (any `*.sense.com` host) must use `https://` or `wss://`: the account password and the bearer token travel to it, so startup refuses a plain `http://`, `ws://` or scheme-less spelling. Any other host, such as the bundled fake Sense (`http://sense_fake:8080`), may use plain `http://` and `ws://`.

### Headers and Versions

| Variable                              | Default              | Description                           |
| ------------------------------------- | -------------------- | ------------------------------------- |
| `SENSE_COLLECTOR_CLIENT_VERSION`      | `3.0.0`              | Client version sent in headers        |
| `SENSE_COLLECTOR_PROTOCOL_VERSION`    | `3`                  | Protocol version for X-Sense-Protocol |
| `SENSE_COLLECTOR_USER_AGENT`          | `okhttp/3.8.0`       | User agent for API requests           |
| `SENSE_COLLECTOR_USER_AGENT_INTERNAL` | `SenseCollector/3.0` | Internal user agent                   |

### Token Management

| Variable                               | Default            | Min  | Max   | Description                                                                                                                                         |
| -------------------------------------- | ------------------ | ---- | ----- | --------------------------------------------------------------------------------------------------------------------------------------------------- |
| `SENSE_COLLECTOR_API_TOKEN_RENEW`      | `43200` (12 hours) | 3600 | 86400 | Token renewal interval in seconds                                                                                                                   |
| `SENSE_COLLECTOR_AUTH_RETRY_MAX_DELAY` | `900`              | 60   | 86400 | Longest wait after a failed login before the next attempt (the current token is kept meanwhile); a login 429's `Retry-After` is honoured up to this |
| `SENSE_COLLECTOR_AUTH_MIN_REAUTH_AGE`  | `60`               | 0    | 3600  | A REST 401 or a WebSocket auth rejection logs in again only if the token is older than this; a fresh token that gets 401 is not expired             |

### Rate Limiting

| Variable                                    | Default | Min  | Max  | Description                                            |
| ------------------------------------------- | ------- | ---- | ---- | ------------------------------------------------------ |
| `SENSE_COLLECTOR_API_RATE_LIMIT_CONCURRENT` | `10`    | 1    | 50   | Maximum concurrent API calls                           |
| `SENSE_COLLECTOR_API_MIN_INTERVAL`          | `0.1`   | 0.01 | 5.0  | Minimum interval between API calls (seconds)           |
| `SENSE_COLLECTOR_API_RETRY_MAX`             | `3`     | 1    | 10   | Maximum API call retries                               |
| `SENSE_COLLECTOR_API_RETRY_BACKOFF_BASE`    | `2`     | 2    | 10   | Exponential backoff base for retries                   |
| `SENSE_COLLECTOR_API_RETRY_AFTER_MAX`       | `300`   | 10   | 3600 | Longest a 429 Retry-After may park a request (seconds) |

### Fetch Intervals

| Variable                                  | Default | Min | Max   | Description                             |
| ----------------------------------------- | ------- | --- | ----- | --------------------------------------- |
| `SENSE_COLLECTOR_MONITOR_STATUS_INTERVAL` | `60`    | 30  | 3600  | Monitor status fetch interval (seconds) |
| `SENSE_COLLECTOR_DEVICE_LIST_INTERVAL`    | `3600`  | 300 | 86400 | Device list fetch interval (seconds)    |

## WebSocket Configuration

| Variable                                     | Default | Min | Max  | Description                                                                |
| -------------------------------------------- | ------- | --- | ---- | -------------------------------------------------------------------------- |
| `SENSE_COLLECTOR_WS_HEARTBEAT_INTERVAL`      | `10`    | 1   | 300  | WebSocket heartbeat interval (seconds)                                     |
| `SENSE_COLLECTOR_WS_HEARTBEAT_TIMEOUT`       | `30`    | 5   | 600  | Seconds without a power update, or a ping answer, before reconnecting      |
| `SENSE_COLLECTOR_WS_CLOSE_TIMEOUT`           | `2.0`   | 0.5 | 10   | Seconds to wait for the server's close frame on shutdown or reconnect      |
| `SENSE_COLLECTOR_WS_RENEW_INTERVAL`          | `600`   | 60  | 780  | Seconds between renewals of the power updates                              |
| `SENSE_COLLECTOR_WS_RECONNECT_DELAY_INITIAL` | `5`     | 1   | 60   | Initial reconnection delay (seconds)                                       |
| `SENSE_COLLECTOR_WS_RECONNECT_DELAY_CAP`     | `60`    | 10  | 3600 | Maximum reconnection delay (seconds)                                       |
| `SENSE_COLLECTOR_WS_HEALTH_LOG_INTERVAL`     | `300`   | 60  | 3600 | Health status log interval (seconds)                                       |
| `SENSE_COLLECTOR_WS_HEALTH_CHECK_INTERVAL`   | `1`     | 1   | 10   | Health check interval (seconds)                                            |
| `SENSE_COLLECTOR_WS_AUTH_FAILURE_LIMIT`      | `5`     | 1   | 100  | Consecutive WebSocket auth rejections tolerated before the collector exits |

Sense stops sending a monitor's power updates 15 minutes after the latest connection to that monitor opened, and leaves the connection up. Every `SENSE_COLLECTOR_WS_RENEW_INTERVAL` seconds the collector therefore opens a second connection for about a second, which restarts the 15 minutes for the one it reads. Should the power updates stop anyway, it reconnects after `SENSE_COLLECTOR_WS_HEARTBEAT_TIMEOUT` seconds without one.

A WebSocket handshake rejected with 401 or 403 is followed by a retry, with a re-authentication first unless the token is younger than `SENSE_COLLECTOR_AUTH_MIN_REAUTH_AGE` seconds. Once more than `SENSE_COLLECTOR_WS_AUTH_FAILURE_LIMIT` rejections arrive in a row (about 2½ minutes at the default reconnect delays), the collector exits with status 1, so the container's restart policy shows the failure instead of a collector that runs with no data. Any other connect failure (a 5xx, a network error, a timeout) ends the run of rejections. The cause can be a refused credential, a failing Sense login, or Sense's realtime service rejecting valid tokens; the restarted collector logs in again and recovers once Sense does.

## Container Health Check

| Variable                                    | Default                                                                                            | Min | Max                                         | Description                                                                                          |
| ------------------------------------------- | -------------------------------------------------------------------------------------------------- | --- | ------------------------------------------- | ---------------------------------------------------------------------------------------------------- |
| `SENSE_COLLECTOR_HEALTH_CHECK_MAX_AGE`      | `120`                                                                                              | 10  | 86400                                       | Max heartbeat age before unhealthy (seconds); the collector and the healthcheck read it the same way |
| `SENSE_COLLECTOR_HEALTH_HEARTBEAT_FILE`     | `<export folder>/.heartbeat`, or `/tmp/sense-collector.heartbeat` when that folder is not writable | —   | —                                           | Heartbeat file the collector touches as data flows; the healthcheck picks the same default           |
| `SENSE_COLLECTOR_HEALTH_HEARTBEAT_INTERVAL` | `15`                                                                                               | 1   | half of `HEALTH_CHECK_MAX_AGE`, at most 300 | Min seconds between heartbeat touches (throttle)                                                     |

## HTTP Configuration

| Variable                               | Default | Min | Max | Description                              |
| -------------------------------------- | ------- | --- | --- | ---------------------------------------- |
| `SENSE_COLLECTOR_HTTP_TIMEOUT_TOTAL`   | `60`    | 10  | 300 | Total HTTP request timeout (seconds)     |
| `SENSE_COLLECTOR_HTTP_TIMEOUT_CONNECT` | `10`    | 5   | 60  | HTTP connection timeout (seconds)        |
| `SENSE_COLLECTOR_HTTP_TIMEOUT_READ`    | `30`    | 10  | 120 | HTTP read timeout (seconds)              |
| `SENSE_COLLECTOR_HTTP_AUTH_TIMEOUT`    | `30`    | 10  | 60  | Authentication request timeout (seconds) |

## Connection Pool Configuration

| Variable                                   | Default | Min | Max  | Description                 |
| ------------------------------------------ | ------- | --- | ---- | --------------------------- |
| `SENSE_COLLECTOR_CONN_POOL_LIMIT`          | `100`   | 10  | 500  | Total connection pool limit |
| `SENSE_COLLECTOR_CONN_POOL_LIMIT_PER_HOST` | `30`    | 5   | 100  | Per-host connection limit   |
| `SENSE_COLLECTOR_CONN_POOL_TTL_DNS`        | `300`   | 60  | 3600 | DNS cache TTL (seconds)     |

## Queue Configuration

| Variable                              | Default | Min | Max   | Description                        |
| ------------------------------------- | ------- | --- | ----- | ---------------------------------- |
| `SENSE_COLLECTOR_QUEUE_SIZE_API`      | `1000`  | 100 | 10000 | API call queue size                |
| `SENSE_COLLECTOR_QUEUE_SIZE_DEVICE`   | `1000`  | 100 | 10000 | Device data queue size             |
| `SENSE_COLLECTOR_QUEUE_TIMEOUT`       | `1.0`   | 0.1 | 10.0  | Queue get timeout (seconds)        |
| `SENSE_COLLECTOR_QUEUE_BATCH_SIZE`    | `100`   | 10  | 1000  | Batch processing size              |
| `SENSE_COLLECTOR_QUEUE_BATCH_TIMEOUT` | `1.0`   | 0.1 | 10.0  | Batch collection timeout (seconds) |

## Device Configuration

| Variable                                        | Default | Min | Max  | Description                     |
| ----------------------------------------------- | ------- | --- | ---- | ------------------------------- |
| `SENSE_COLLECTOR_DEVICE_CACHE_EXPIRY_SECONDS`   | `900`   | 300 | 3600 | Device cache expiry (seconds)   |
| `SENSE_COLLECTOR_DEVICE_CACHE_MAX_SIZE`         | `500`   | 50  | 5000 | Maximum cached devices          |
| `SENSE_COLLECTOR_DEVICE_MAX_CONCURRENT_LOOKUPS` | `4`     | 1   | 20   | Concurrent device lookups       |
| `SENSE_COLLECTOR_DEVICE_LOOKUP_DELAY_SECONDS`   | `0.5`   | 0.1 | 10.0 | Delay between lookups (seconds) |

## InfluxDB Configuration

| Variable                                     | Default | Min  | Max    | Description                                                                                                                                                  |
| -------------------------------------------- | ------- | ---- | ------ | ------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `SENSE_COLLECTOR_INFLUXDB_TIMEOUT`           | `30000` | 5000 | 120000 | InfluxDB timeout (milliseconds)                                                                                                                              |
| `SENSE_COLLECTOR_INFLUXDB_ENABLE_GZIP`       | `true`  | -    | -      | Enable gzip compression                                                                                                                                      |
| `SENSE_COLLECTOR_INFLUXDB_RETRY_MAX_SECONDS` | `600`   | 0    | 86400  | How old a reading held in memory may get while InfluxDB takes no writes (seconds); `0` holds none; below 30 little is held, as tries can be 10 seconds apart |
| `SENSE_COLLECTOR_INFLUXDB_RETRY_MAX_MB`      | `32`    | 1    | 1024   | How much memory the held readings may use (MB)                                                                                                               |

**When InfluxDB is down**, the collector goes on reading from Sense and holds the readings in memory. It tries again after 1 second, then less often, up to every 10 seconds, and stores everything held, in order and at its original time, once InfluxDB takes writes again. Past either limit the oldest readings are dropped. This covers a server that cannot be reached, does not answer within 3 seconds, or answers with a server error, a rate limit, or 401, 403, 404 or 408. Data InfluxDB refuses for its content (400, 422) is not tried again. What is held is lost if the collector itself stops before InfluxDB is back. InfluxDB must be reachable when the collector starts.

To ride out longer outages raise both limits: ten minutes of a home with 16 active devices take about 5 MB, and the container's own memory limit must leave room for it.

## Logging Configuration

The collector logs the fleet way (`app/core/logging_config.py`, emitted by luxarch): one JSON object per line on stdout, with the caller's fields under `attributes`. Collect it with your container log driver (`docker logs`, Loki, …); there is no file output. Every line passes through a redactor: the Sense access token, as the WebSocket URL's `access_token=` or as a `Bearer` value an exception quotes, is replaced with `[REDACTED]`, and control characters are escaped, at any level and in either format.

| Variable                            | Default | Values                                | Description                                              |
| ----------------------------------- | ------- | ------------------------------------- | -------------------------------------------------------- |
| `SENSE_COLLECTOR_LOG_LEVEL_API`     | `INFO`  | DEBUG, INFO, WARNING, ERROR, CRITICAL | API (Sense REST + WebSocket) logging level               |
| `SENSE_COLLECTOR_LOG_LEVEL_STORAGE` | `INFO`  | DEBUG, INFO, WARNING, ERROR, CRITICAL | Storage (InfluxDB) logging level                         |
| `SENSE_COLLECTOR_LOG_LEVEL_GENERAL` | `INFO`  | DEBUG, INFO, WARNING, ERROR, CRITICAL | General logging level                                    |
| `LOG_LEVEL`                         | `INFO`  | DEBUG, INFO, WARNING, ERROR, CRITICAL | Root level (third-party libraries)                       |
| `LOG_MODULE_LEVELS`                 | \`\`    | JSON object                           | Per-logger overrides at runtime, e.g. `{"api": "DEBUG"}` |
| `LOG_FORMAT`                        | `json`  | json, text                            | `text` gives a readable line for local development only  |

A number outside a setting's Min/Max is clamped to the nearest bound (and logged); a value that is not a number falls back to the default.

## Export Configuration

| Variable                                    | Default         | Description                           |
| ------------------------------------------- | --------------- | ------------------------------------- |
| `SENSE_COLLECTOR_OUTPUT_RECEIVED_DATA`      | `false`         | Export raw WebSocket data to files    |
| `SENSE_COLLECTOR_EXPORT_FOLDER`             | `output`        | Export directory path                 |
| `SENSE_COLLECTOR_EXPORT_FILE_RECEIVED_DATA` | `received_data` | Filename for received data            |
| `SENSE_COLLECTOR_EXPORT_FILE_DEVICE_PREFIX` | `device_`       | Prefix for device files               |
| `SENSE_COLLECTOR_EXPORT_FILE_EXTENSION`     | `.json`         | File extension for exports            |
| `SENSE_COLLECTOR_FILE_MAX_DEVICE_ID_LENGTH` | `100`           | Maximum device ID length in filenames |

In `compose.yml` the prod stacks bind their output folder to `/app/output` from a variable of their own, read from the shell or the stack's own env file (`.env.prod-tyle` / `.env.prod-bb`, which `make prod-up` / `make prod-bb-up` hand to compose, so a project `.env` is not read; on a remote node `make prod-deploy` installs `.env.prod-tyle` as the `.env` beside `compose.yml`, and that file must then set `PROD_TYLE_ENV_FILE=.env`): `OUTPUT_DIR_TYLE` (prod-tyle, default `/mnt/docker/sense-collector/output`) and `OUTPUT_DIR_BB` (prod-bb, default `/mnt/docker/sense-collector-bb/output`). The folder holds the stack's heartbeat, so two stacks never share one.

With exports on, the collector writes `device_<id>.json` per device, `devices.json` (the device list) and `received_data.jsonl` (raw WebSocket frames), each readable by its owner only (0600). In a device ID, characters other than letters, numbers, `_` and `-` are percent-encoded, so two devices never share a file; an ID too long for the limit is cut and given a hash of the whole ID.

## Data Processing Configuration

| Variable                                | Default | Min    | Max   | Description                                                            |
| --------------------------------------- | ------- | ------ | ----- | ---------------------------------------------------------------------- |
| `SENSE_COLLECTOR_MAX_CHANNELS`          | `2`     | 1      | 10    | Maximum power channels to process                                      |
| `SENSE_COLLECTOR_YEARLY_COST_DIVISOR`   | `100`   | 1      | 1000  | Divisor for yearly cost values (`sense_devices` and `sense_always_on`) |
| `SENSE_COLLECTOR_DEFAULT_VOLTAGE`       | `0.0`   | 0.0    | 240.0 | Default voltage value                                                  |
| `SENSE_COLLECTOR_DEFAULT_WIFI_STRENGTH` | `0.0`   | -100.0 | 0.0   | Default WiFi strength                                                  |

## Measurement Names

Customize InfluxDB measurement names:

| Variable                                           | Default                      | Description                  |
| -------------------------------------------------- | ---------------------------- | ---------------------------- |
| `SENSE_COLLECTOR_MEASUREMENT_MAINS`                | `sense_mains`                | Main power data              |
| `SENSE_COLLECTOR_MEASUREMENT_O11Y`                 | `sense_o11y`                 | Observability metrics        |
| `SENSE_COLLECTOR_MEASUREMENT_DEVICES`              | `sense_devices`              | Device power data            |
| `SENSE_COLLECTOR_MEASUREMENT_ALWAYS_ON`            | `sense_always_on`            | Always-on device data        |
| `SENSE_COLLECTOR_MEASUREMENT_ALWAYS_ON_COMPARISON` | `sense_always_on_comparison` | Comparison data              |
| `SENSE_COLLECTOR_MEASUREMENT_ALWAYS_ON_DEVICES`    | `sense_always_on_devices`    | Individual always-on devices |
| `SENSE_COLLECTOR_MEASUREMENT_EVENT`                | `sense_event`                | Timeline events              |
| `SENSE_COLLECTOR_MEASUREMENT_HELLO`                | `hello_event`                | Connection status            |
| `SENSE_COLLECTOR_MEASUREMENT_DATA_CHANGE`          | `data_change_event`          | Data change events           |
| `SENSE_COLLECTOR_MEASUREMENT_DEVICE_STATE`         | `device_state_event`         | Device state changes         |
| `SENSE_COLLECTOR_MEASUREMENT_MONITOR_STATUS`       | `sense_monitor_status`       | Monitor status               |
| `SENSE_COLLECTOR_MEASUREMENT_DEVICE_DETECTION`     | `sense_device_detection`     | Device detection progress    |

## Worker Configuration

| Variable                                 | Default | Min | Max | Description                            |
| ---------------------------------------- | ------- | --- | --- | -------------------------------------- |
| `SENSE_COLLECTOR_API_WORKER_ERROR_SLEEP` | `1`     | 1   | 60  | Sleep after API worker error (seconds) |

## Example Configuration File

Configuration is loaded from an env file. Copy `.env.example` to a **gitignored** `.env.dev` (or `.env.prod`) and fill it in — only `.env.example` is committed. Example `.env.dev`:

```bash
TZ=America/Chicago

# Required Configuration
SENSE_COLLECTOR_API_USERNAME=your-email@example.com
SENSE_COLLECTOR_API_PASSWORD=your-password
SENSE_COLLECTOR_INFLUXDB_URL=http://influxdb.example.com:8086
SENSE_COLLECTOR_INFLUXDB_TOKEN=your-influxdb-token
SENSE_COLLECTOR_INFLUXDB_ORG=your-org
SENSE_COLLECTOR_INFLUXDB_BUCKET=sense

# Optional: Increase logging for debugging
SENSE_COLLECTOR_LOG_LEVEL_API=DEBUG
SENSE_COLLECTOR_LOG_LEVEL_STORAGE=DEBUG
SENSE_COLLECTOR_LOG_LEVEL_GENERAL=DEBUG

# Optional: Readable log lines instead of JSON (local development only)
LOG_FORMAT=text

# Optional: Export raw data (written under the gitignored output/ dir)
SENSE_COLLECTOR_OUTPUT_RECEIVED_DATA=true
SENSE_COLLECTOR_EXPORT_FOLDER=output

# Optional: Adjust intervals
SENSE_COLLECTOR_MONITOR_STATUS_INTERVAL=120  # 2 minutes
SENSE_COLLECTOR_DEVICE_LIST_INTERVAL=7200    # 2 hours
```

Then run the collector — via Docker (the normal path):

```bash
make dev-deploy  # build + push this commit, then start BOTH dev stacks (dev-tyle, dev-bb) on the dev host
make dev-up      # start the dev-tyle stack on the dev host at the image .env.dev pins
```

The dev stacks run on the fleet's dev host (`DEV_HOST := devhost` in the Makefile, an ssh alias for it), which mounts this checkout at the same path. They publish no host port: each Grafana holds a pinned address on the dev host's `dev-edge` network (tyle 172.30.0.13, bb 172.30.0.14), which the edge routes its name to: dev-sense-collector (tyle) and dev-sense-collector-bb (bb).

The dev stacks bundle their own InfluxDB and Grafana, set up from `.env.dev` for both stacks (every dev target resolves them as `make dev-deploy` does; the bb collector reads its own Sense and InfluxDB credentials from `.env.dev-bb`). So `.env.dev` also needs the values those services are set up with on first start (the commented dev-stack block in `.env.example`): `INFLUX_USER`, `INFLUX_PASSWORD`, `INFLUX_ORG`, `INFLUX_BUCKET`, `INFLUX_TOKEN` (the same token as `SENSE_COLLECTOR_INFLUXDB_TOKEN`, and never the demo token), `GRAFANA_PASSWORD` and `GRAFANA_INFLUX_PASSWORD` (Grafana's read-only InfluxDB sign-in). A fresh dev InfluxDB is set up from these values, so on a fresh bb volume `.env.dev-bb`'s `SENSE_COLLECTOR_INFLUXDB_TOKEN`, `_ORG` and `_BUCKET` must equal `.env.dev`'s `INFLUX_TOKEN`, `INFLUX_ORG` and `INFLUX_BUCKET`; an InfluxDB already set up keeps its own token, and its collector's env file names that one. Each collector refuses to start while its own env file (`.env.dev`, `.env.dev-bb`) holds a demo or e2e token in `INFLUX_TOKEN` or `SENSE_COLLECTOR_INFLUXDB_TOKEN`. `.env.dev-bb`'s `GRAFANA_*` lines are not read. The dev Grafanas are reachable by name, so each refuses to start with no (or a whitespace-only) `GRAFANA_PASSWORD`, `admin`, the template's placeholder or a password holding a line break, and sets its admin password from `GRAFANA_PASSWORD` on every start (`ops/grafana/dev-entrypoint.sh`).

…or directly for local hacking (env must be exported into the shell first):

```bash
set -a; . ./.env.dev; set +a
python -m app.main
```
