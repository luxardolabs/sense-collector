import logging
import os
from pathlib import Path
from urllib.parse import urlsplit

from app.health.heartbeat import default_heartbeat_file, health_check_max_age

# Module logger, never the root logger: a bare `logging.warning(...)` module-level call goes
# to the root logger, which installs a default handler on first use (this module is imported
# before app.main calls configure_logging) and so bypasses the fleet logging setup. A named
# logger propagates to whatever configure_logging installs and can be filtered by source.
logger = logging.getLogger(__name__)


class ConfigValidator:
    """Validates configuration values."""

    @staticmethod
    def validate_int(
        value: str,
        min_val: int | None = None,
        max_val: int | None = None,
        default: int | None = None,
        name: str = "value",
    ) -> int:
        """Validate and convert string to integer with bounds checking."""
        try:
            num = int(value)
            # With a default (every setting), an out-of-range number is clamped to the
            # nearest bound: the operator meant something close, not the default.
            if default is not None and min_val is not None and num < min_val:
                logger.warning(
                    "%s=%s is below the minimum %s; using %s",
                    name,
                    num,
                    min_val,
                    min_val,
                )
                return min_val
            if default is not None and max_val is not None and num > max_val:
                logger.warning(
                    "%s=%s exceeds the maximum %s; using %s",
                    name,
                    num,
                    max_val,
                    max_val,
                )
                return max_val
            if min_val is not None and num < min_val:
                raise ValueError(f"Value {num} is below minimum {min_val}")
            if max_val is not None and num > max_val:
                raise ValueError(f"Value {num} exceeds maximum {max_val}")
            return num
        except (ValueError, TypeError) as e:
            if default is not None:
                logger.warning(
                    "Invalid integer value '%s', using default %s: %s",
                    value,
                    default,
                    e,
                )
                return default
            raise ValueError(f"Invalid integer value: {value}") from e

    @staticmethod
    def validate_float(
        value: str,
        min_val: float | None = None,
        max_val: float | None = None,
        default: float | None = None,
        name: str = "value",
    ) -> float:
        """Validate and convert string to float with bounds checking."""
        try:
            num = float(value)
            # With a default (every setting), an out-of-range number is clamped to the
            # nearest bound: the operator meant something close, not the default.
            if default is not None and min_val is not None and num < min_val:
                logger.warning(
                    "%s=%s is below the minimum %s; using %s",
                    name,
                    num,
                    min_val,
                    min_val,
                )
                return min_val
            if default is not None and max_val is not None and num > max_val:
                logger.warning(
                    "%s=%s exceeds the maximum %s; using %s",
                    name,
                    num,
                    max_val,
                    max_val,
                )
                return max_val
            if min_val is not None and num < min_val:
                raise ValueError(f"Value {num} is below minimum {min_val}")
            if max_val is not None and num > max_val:
                raise ValueError(f"Value {num} exceeds maximum {max_val}")
            return num
        except (ValueError, TypeError) as e:
            if default is not None:
                logger.warning(
                    "Invalid float value '%s', using default %s: %s", value, default, e
                )
                return default
            raise ValueError(f"Invalid float value: {value}") from e

    @staticmethod
    def validate_bool(value: str, default: bool | None = None) -> bool:
        """Validate and convert string to boolean."""
        if value.lower() in ("true", "1", "yes", "on"):
            return True
        elif value.lower() in ("false", "0", "no", "off"):
            return False
        elif default is not None:
            logger.warning(
                "Invalid boolean value '%s', using default %s", value, default
            )
            return default
        else:
            raise ValueError(f"Invalid boolean value: {value}")

    @staticmethod
    def validate_log_level(value: str, default: str = "INFO") -> str:
        """Validate log level string."""
        valid_levels = ["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"]
        upper_value = value.upper()
        if upper_value in valid_levels:
            return upper_value
        else:
            logger.warning("Invalid log level '%s', using default %s", value, default)
            return default


def get_env_int(
    key: str, default: int, min_val: int | None = None, max_val: int | None = None
) -> int:
    """Get integer from environment with validation."""
    value = os.getenv(key, str(default))
    return ConfigValidator.validate_int(value, min_val, max_val, default, key)


def get_env_float(
    key: str, default: float, min_val: float | None = None, max_val: float | None = None
) -> float:
    """Get float from environment with validation."""
    value = os.getenv(key, str(default))
    return ConfigValidator.validate_float(value, min_val, max_val, default, key)


def get_env_bool(key: str, default: bool) -> bool:
    """Get boolean from environment with validation."""
    value = os.getenv(key, str(default).lower())
    return ConfigValidator.validate_bool(value, default)


def get_env_log_level(key: str, default: str = "INFO") -> str:
    """Get log level from environment with validation."""
    value = os.getenv(key, default)
    return ConfigValidator.validate_log_level(value, default)


# Build Information
BUILD_VERSION = os.getenv("SENSE_COLLECTOR_BUILD_VERSION", "dev")
BUILD_TIMESTAMP = os.getenv("SENSE_COLLECTOR_BUILD_TIMESTAMP", "unknown")

# Credentials + InfluxDB connection (required — presence is validated in
# app.main.validate_environment; describe_settings() masks them in the startup log).
API_USERNAME = os.getenv("SENSE_COLLECTOR_API_USERNAME", "")
API_PASSWORD = os.getenv("SENSE_COLLECTOR_API_PASSWORD", "")
# Optional: the base32 TOTP secret of an MFA-enabled Sense account (the seed shown when 2FA is
# turned on). With it, each login completes the MFA step on its own; unset, login is
# password-only.


# Invisible characters str.split() does not treat as whitespace, which a copied secret can
# still carry: zero-width space, non-joiner and joiner, word joiner, and the byte-order mark.
_INVISIBLE = dict.fromkeys(map(ord, "\u200b\u200c\u200d\u2060\ufeff"))


def normalize_mfa_secret(raw: str) -> str:
    """The secret as base32 reads it: authenticator apps and web pages show it in lowercase
    or in groups, and a copy can carry any kind of space, visible or not. Only an ASCII value
    is upper-cased: upper() turns some other letters into ASCII ones (dotless i to I), which
    would accept a different secret instead of refusing the one pasted."""
    secret = "".join(raw.translate(_INVISIBLE).split())
    return secret.upper() if secret.isascii() else secret


MFA_SECRET = normalize_mfa_secret(os.getenv("SENSE_COLLECTOR_MFA_SECRET", ""))
INFLUXDB_URL = os.getenv("SENSE_COLLECTOR_INFLUXDB_URL", "")
INFLUXDB_TOKEN = os.getenv("SENSE_COLLECTOR_INFLUXDB_TOKEN", "")
INFLUXDB_ORG = os.getenv("SENSE_COLLECTOR_INFLUXDB_ORG", "")
INFLUXDB_BUCKET = os.getenv("SENSE_COLLECTOR_INFLUXDB_BUCKET", "")

# InfluxDB tokens committed in this public repository (.env.demo, .env.e2e). They set up the
# throwaway demo and e2e InfluxDBs and must never authenticate a stack that holds real data.
PUBLIC_INFLUXDB_TOKENS = frozenset(
    {"sense-collector-demo-token-not-secret", "sense-e2e-token"}
)

# API URLs and Endpoints
SENSE_CLOUD_API_BASE_URL = "https://api.sense.com/apiservice/api/v1"
API_BASE_URL = os.getenv("SENSE_COLLECTOR_API_BASE_URL", SENSE_CLOUD_API_BASE_URL)


def is_sense_cloud(url: str) -> bool:
    """The URL names the real Sense cloud (any *.sense.com host), however it is spelled."""
    host = (urlsplit(url).hostname or "").rstrip(".")
    return host == "sense.com" or host.endswith(".sense.com")


WS_BASE_URL = os.getenv("SENSE_COLLECTOR_WS_BASE_URL", "wss://clientrt.sense.com")

# API Headers and Versions
API_CLIENT_VERSION = os.getenv("SENSE_COLLECTOR_CLIENT_VERSION", "3.0.0")
API_PROTOCOL_VERSION = os.getenv("SENSE_COLLECTOR_PROTOCOL_VERSION", "3")
API_USER_AGENT = os.getenv("SENSE_COLLECTOR_USER_AGENT", "okhttp/3.8.0")
API_USER_AGENT_INTERNAL = os.getenv(
    "SENSE_COLLECTOR_USER_AGENT_INTERNAL", "SenseCollector/3.0"
)

# HTTP Configuration
HTTP_TIMEOUT_TOTAL = get_env_int(
    "SENSE_COLLECTOR_HTTP_TIMEOUT_TOTAL", 60, min_val=10, max_val=300
)
HTTP_TIMEOUT_CONNECT = get_env_int(
    "SENSE_COLLECTOR_HTTP_TIMEOUT_CONNECT", 10, min_val=5, max_val=60
)
HTTP_TIMEOUT_READ = get_env_int(
    "SENSE_COLLECTOR_HTTP_TIMEOUT_READ", 30, min_val=10, max_val=120
)
HTTP_AUTH_TIMEOUT = get_env_int(
    "SENSE_COLLECTOR_HTTP_AUTH_TIMEOUT", 30, min_val=10, max_val=60
)

# Connection Pool Configuration
CONN_POOL_LIMIT = get_env_int(
    "SENSE_COLLECTOR_CONN_POOL_LIMIT", 100, min_val=10, max_val=500
)
CONN_POOL_LIMIT_PER_HOST = get_env_int(
    "SENSE_COLLECTOR_CONN_POOL_LIMIT_PER_HOST", 30, min_val=5, max_val=100
)
CONN_POOL_TTL_DNS = get_env_int(
    "SENSE_COLLECTOR_CONN_POOL_TTL_DNS", 300, min_val=60, max_val=3600
)

# WebSocket Configuration with validation
WS_HEARTBEAT_INTERVAL = get_env_int(
    "SENSE_COLLECTOR_WS_HEARTBEAT_INTERVAL", 10, min_val=1, max_val=300
)
WS_HEARTBEAT_TIMEOUT = get_env_int(
    "SENSE_COLLECTOR_WS_HEARTBEAT_TIMEOUT", 30, min_val=5, max_val=600
)
# Seconds to wait for the peer's close frame on shutdown or reconnect.
WS_CLOSE_TIMEOUT = get_env_float(
    "SENSE_COLLECTOR_WS_CLOSE_TIMEOUT", 2.0, min_val=0.5, max_val=10.0
)
# Do not remove: Sense silently stops a monitor's power updates 15 minutes after the latest
# connection to it opened, and leaves every connection up. A short second connection this often
# restarts those 15 minutes; without it, readings are lost every quarter of an hour.
WS_RENEW_INTERVAL = get_env_int(
    "SENSE_COLLECTOR_WS_RENEW_INTERVAL", 600, min_val=60, max_val=780
)
WS_RECONNECT_DELAY_INITIAL = get_env_int(
    "SENSE_COLLECTOR_WS_RECONNECT_DELAY_INITIAL", 5, min_val=1, max_val=60
)
WS_RECONNECT_DELAY_CAP = get_env_int(
    "SENSE_COLLECTOR_WS_RECONNECT_DELAY_CAP", 60, min_val=10, max_val=3600
)
WS_HEALTH_LOG_INTERVAL = get_env_int(
    "SENSE_COLLECTOR_WS_HEALTH_LOG_INTERVAL", 300, min_val=60, max_val=3600
)
# Consecutive WebSocket auth rejections (401/403) tolerated before the collector exits, so
# the container restart policy surfaces it instead of the collector idling with no data.
# Any other connect failure (a 5xx, a network error, a timeout) ends the run of rejections.
# Each rejection is followed by a retry, re-authenticating first unless the token is younger
# than AUTH_MIN_REAUTH_AGE, so this trips when fresh tokens keep being refused or the
# re-authentication keeps failing: a refused credential, a failing Sense login, or Sense's
# realtime service rejecting valid tokens.
WS_AUTH_FAILURE_LIMIT = get_env_int(
    "SENSE_COLLECTOR_WS_AUTH_FAILURE_LIMIT", 5, min_val=1, max_val=100
)
WS_HEALTH_CHECK_INTERVAL = get_env_int(
    "SENSE_COLLECTOR_WS_HEALTH_CHECK_INTERVAL", 1, min_val=1, max_val=10
)

# Queue Configuration
QUEUE_SIZE_API = get_env_int(
    "SENSE_COLLECTOR_QUEUE_SIZE_API", 1000, min_val=100, max_val=10000
)
QUEUE_SIZE_DEVICE = get_env_int(
    "SENSE_COLLECTOR_QUEUE_SIZE_DEVICE", 1000, min_val=100, max_val=10000
)
QUEUE_TIMEOUT = get_env_float(
    "SENSE_COLLECTOR_QUEUE_TIMEOUT", 1.0, min_val=0.1, max_val=10.0
)
QUEUE_BATCH_SIZE = get_env_int(
    "SENSE_COLLECTOR_QUEUE_BATCH_SIZE", 100, min_val=10, max_val=1000
)
QUEUE_BATCH_TIMEOUT = get_env_float(
    "SENSE_COLLECTOR_QUEUE_BATCH_TIMEOUT", 1.0, min_val=0.1, max_val=10.0
)

# Device Configuration with validation
DEVICE_CACHE_EXPIRY_SECONDS = get_env_int(
    "SENSE_COLLECTOR_DEVICE_CACHE_EXPIRY_SECONDS", 900, min_val=300, max_val=3600
)
DEVICE_CACHE_MAX_SIZE = get_env_int(
    "SENSE_COLLECTOR_DEVICE_CACHE_MAX_SIZE", 500, min_val=50, max_val=5000
)
DEVICE_MAX_CONCURRENT_LOOKUPS = get_env_int(
    "SENSE_COLLECTOR_DEVICE_MAX_CONCURRENT_LOOKUPS", 4, min_val=1, max_val=20
)
DEVICE_LOOKUP_DELAY_SECONDS = get_env_float(
    "SENSE_COLLECTOR_DEVICE_LOOKUP_DELAY_SECONDS", 0.5, min_val=0.1, max_val=10.0
)

# API Rate Limiting
API_RATE_LIMIT_CONCURRENT = get_env_int(
    "SENSE_COLLECTOR_API_RATE_LIMIT_CONCURRENT", 10, min_val=1, max_val=50
)
API_MIN_INTERVAL = get_env_float(
    "SENSE_COLLECTOR_API_MIN_INTERVAL", 0.1, min_val=0.01, max_val=5.0
)
API_RETRY_MAX = get_env_int("SENSE_COLLECTOR_API_RETRY_MAX", 3, min_val=1, max_val=10)
API_RETRY_BACKOFF_BASE = get_env_int(
    "SENSE_COLLECTOR_API_RETRY_BACKOFF_BASE", 2, min_val=2, max_val=10
)

# API Configuration with validation
TOKEN_RENEW_INTERVAL = get_env_int(
    "SENSE_COLLECTOR_API_TOKEN_RENEW", 43200, min_val=3600, max_val=86400
)  # 1-24 hours

# Fetch Intervals
# The longest a 429's Retry-After may park a request (seconds): Sense controls the header,
# and one day-long value would stall the REST path, or startup, for a day.
API_RETRY_AFTER_MAX = get_env_int(
    "SENSE_COLLECTOR_API_RETRY_AFTER_MAX", 300, min_val=10, max_val=3600
)

# Pacing for password logins (seconds): the longest backoff after a failed login, and the
# youngest token a REST 401 may replace (a fresh token that gets 401 is not expired).
AUTH_RETRY_MAX_DELAY = get_env_int(
    "SENSE_COLLECTOR_AUTH_RETRY_MAX_DELAY", 900, min_val=60, max_val=86400
)
AUTH_MIN_REAUTH_AGE = get_env_int(
    "SENSE_COLLECTOR_AUTH_MIN_REAUTH_AGE", 60, min_val=0, max_val=3600
)

MONITOR_STATUS_INTERVAL = get_env_int(
    "SENSE_COLLECTOR_MONITOR_STATUS_INTERVAL", 60, min_val=30, max_val=3600
)
DEVICE_LIST_INTERVAL = get_env_int(
    "SENSE_COLLECTOR_DEVICE_LIST_INTERVAL", 3600, min_val=300, max_val=86400
)

# API Worker Configuration
API_WORKER_COUNT = get_env_int(
    "SENSE_COLLECTOR_API_WORKER_COUNT", 3, min_val=1, max_val=10
)
API_WORKER_ERROR_SLEEP = get_env_int(
    "SENSE_COLLECTOR_API_WORKER_ERROR_SLEEP", 1, min_val=1, max_val=60
)
MONITOR_STATUS_CHECK_INTERVAL = get_env_int(
    "SENSE_COLLECTOR_MONITOR_STATUS_CHECK_INTERVAL", 10, min_val=5, max_val=60
)
DEVICE_LIST_CHECK_INTERVAL = get_env_int(
    "SENSE_COLLECTOR_DEVICE_LIST_CHECK_INTERVAL", 30, min_val=10, max_val=300
)

# InfluxDB Configuration
INFLUXDB_TIMEOUT = get_env_int(
    "SENSE_COLLECTOR_INFLUXDB_TIMEOUT", 30000, min_val=5000, max_val=120000
)  # ms
INFLUXDB_ENABLE_GZIP = get_env_bool("SENSE_COLLECTOR_INFLUXDB_ENABLE_GZIP", True)
# No batch_size/flush_interval knobs: the fleet standard uses the asyncio-native client and
# writes one batch per poll cycle, each write awaited inline.
# How much is kept in memory, and tried again, while InfluxDB takes no writes: readings of the
# last so many seconds (0 keeps none), within so many MB. Past either, the oldest are dropped.
INFLUXDB_RETRY_MAX_SECONDS = get_env_int(
    "SENSE_COLLECTOR_INFLUXDB_RETRY_MAX_SECONDS", 600, min_val=0, max_val=86400
)
INFLUXDB_RETRY_MAX_MB = get_env_int(
    "SENSE_COLLECTOR_INFLUXDB_RETRY_MAX_MB", 32, min_val=1, max_val=1024
)

# InfluxDB Measurement Names (customizable)
MEASUREMENT_MAINS = os.getenv("SENSE_COLLECTOR_MEASUREMENT_MAINS", "sense_mains")
MEASUREMENT_O11Y = os.getenv("SENSE_COLLECTOR_MEASUREMENT_O11Y", "sense_o11y")
MEASUREMENT_DEVICES = os.getenv("SENSE_COLLECTOR_MEASUREMENT_DEVICES", "sense_devices")
MEASUREMENT_ALWAYS_ON = os.getenv(
    "SENSE_COLLECTOR_MEASUREMENT_ALWAYS_ON", "sense_always_on"
)
MEASUREMENT_ALWAYS_ON_COMPARISON = os.getenv(
    "SENSE_COLLECTOR_MEASUREMENT_ALWAYS_ON_COMPARISON", "sense_always_on_comparison"
)
MEASUREMENT_ALWAYS_ON_DEVICES = os.getenv(
    "SENSE_COLLECTOR_MEASUREMENT_ALWAYS_ON_DEVICES", "sense_always_on_devices"
)
MEASUREMENT_EVENT = os.getenv("SENSE_COLLECTOR_MEASUREMENT_EVENT", "sense_event")
MEASUREMENT_HELLO = os.getenv("SENSE_COLLECTOR_MEASUREMENT_HELLO", "hello_event")
MEASUREMENT_DATA_CHANGE = os.getenv(
    "SENSE_COLLECTOR_MEASUREMENT_DATA_CHANGE", "data_change_event"
)
MEASUREMENT_DEVICE_STATE = os.getenv(
    "SENSE_COLLECTOR_MEASUREMENT_DEVICE_STATE", "device_state_event"
)
MEASUREMENT_MONITOR_STATUS = os.getenv(
    "SENSE_COLLECTOR_MEASUREMENT_MONITOR_STATUS", "sense_monitor_status"
)
MEASUREMENT_DEVICE_DETECTION = os.getenv(
    "SENSE_COLLECTOR_MEASUREMENT_DEVICE_DETECTION", "sense_device_detection"
)

# Data Processing Configuration
MAX_CHANNELS = get_env_int("SENSE_COLLECTOR_MAX_CHANNELS", 2, min_val=1, max_val=10)
YEARLY_COST_DIVISOR = get_env_int(
    "SENSE_COLLECTOR_YEARLY_COST_DIVISOR", 100, min_val=1, max_val=1000
)
DEFAULT_VOLTAGE = get_env_float(
    "SENSE_COLLECTOR_DEFAULT_VOLTAGE", 0.0, min_val=0.0, max_val=240.0
)
DEFAULT_WIFI_STRENGTH = get_env_float(
    "SENSE_COLLECTOR_DEFAULT_WIFI_STRENGTH", 0.0, min_val=-100.0, max_val=0.0
)

# Logging Configuration with validation
LOG_LEVEL_API = get_env_log_level("SENSE_COLLECTOR_LOG_LEVEL_API", "INFO")
LOG_LEVEL_STORAGE = get_env_log_level("SENSE_COLLECTOR_LOG_LEVEL_STORAGE", "INFO")
LOG_LEVEL_GENERAL = get_env_log_level("SENSE_COLLECTOR_LOG_LEVEL_GENERAL", "INFO")

# Export Configuration with validation
OUTPUT_RECEIVED_DATA = get_env_bool("SENSE_COLLECTOR_OUTPUT_RECEIVED_DATA", False)
EXPORT_FOLDER = os.getenv("SENSE_COLLECTOR_EXPORT_FOLDER", "output")

# File naming patterns
EXPORT_FILE_RECEIVED_DATA = os.getenv(
    "SENSE_COLLECTOR_EXPORT_FILE_RECEIVED_DATA", "received_data"
)
EXPORT_FILE_DEVICE_PREFIX = os.getenv(
    "SENSE_COLLECTOR_EXPORT_FILE_DEVICE_PREFIX", "device_"
)
EXPORT_FILE_EXTENSION = os.getenv("SENSE_COLLECTOR_EXPORT_FILE_EXTENSION", ".json")

# File Path Security
# The ceiling keeps "device_" + the ID + the longest extension within NAME_MAX (255 bytes).
FILE_MAX_DEVICE_ID_LENGTH_CEILING = 240
FILE_MAX_DEVICE_ID_LENGTH = get_env_int(
    "SENSE_COLLECTOR_FILE_MAX_DEVICE_ID_LENGTH",
    100,
    min_val=20,
    max_val=FILE_MAX_DEVICE_ID_LENGTH_CEILING,
)

# Validate export folder. EXPORT_FOLDER_UNWRITABLE names the configured folder when it could
# not be used and the exports fell back to a temp dir.
EXPORT_FOLDER_UNWRITABLE: str | None = None
_CONFIGURED_EXPORT_FOLDER = EXPORT_FOLDER
try:
    export_path = Path(EXPORT_FOLDER)
    # A folder created here is private; an existing (bind-mounted) one keeps its mode.
    export_path.mkdir(parents=True, exist_ok=True, mode=0o700)

    # Test write permissions
    test_file = export_path / ".write_test"
    try:
        test_file.touch()
        test_file.unlink()
    except Exception as e:
        raise PermissionError(
            f"Export folder {EXPORT_FOLDER} is not writable: {e}"
        ) from e

except Exception as e:
    logger.exception("Failed to create or validate export folder: %s", e)
    # Use temp directory as fallback; app.main refuses to start on it when exports are on.
    import tempfile

    EXPORT_FOLDER_UNWRITABLE = EXPORT_FOLDER
    EXPORT_FOLDER = tempfile.mkdtemp(prefix="sense_collector_")
    logger.warning("Using temporary export folder: %s", EXPORT_FOLDER)

# Health heartbeat — the collector touches this file (throttled) as WebSocket data flows;
# the Docker healthcheck (app/health/check.py) asserts it stays fresh. Both choose the default
# from the CONFIGURED export folder with the same function, never from the temp fallback the
# healthcheck cannot know, so they always name the same file.
HEALTH_HEARTBEAT_FILE = os.getenv(
    "SENSE_COLLECTOR_HEALTH_HEARTBEAT_FILE",
    default_heartbeat_file(_CONFIGURED_EXPORT_FOLDER),
)
# The healthcheck's own staleness limit (read there too); the throttle must leave at least
# one touch inside every max-age window, or a collector receiving data flaps unhealthy.
HEALTH_CHECK_MAX_AGE = health_check_max_age(
    os.getenv("SENSE_COLLECTOR_HEALTH_CHECK_MAX_AGE")
)
HEALTH_HEARTBEAT_INTERVAL = get_env_int(
    "SENSE_COLLECTOR_HEALTH_HEARTBEAT_INTERVAL",
    15,
    min_val=1,
    max_val=min(300, max(1, HEALTH_CHECK_MAX_AGE // 2)),
)

# Required environment variables
REQUIRED_ENV_VARS = [
    "SENSE_COLLECTOR_API_USERNAME",
    "SENSE_COLLECTOR_API_PASSWORD",
    "SENSE_COLLECTOR_INFLUXDB_URL",
    "SENSE_COLLECTOR_INFLUXDB_TOKEN",
    "SENSE_COLLECTOR_INFLUXDB_ORG",
    "SENSE_COLLECTOR_INFLUXDB_BUCKET",
]


def describe_settings() -> dict[str, str]:
    """Effective config keyed by env-var name — the single source of truth for the startup
    log (app.main logs this, masking PASSWORD/TOKEN/USERNAME/SECRET). No hand-kept list that drifts.
    """
    return {
        "SENSE_COLLECTOR_API_USERNAME": API_USERNAME,
        "SENSE_COLLECTOR_API_PASSWORD": API_PASSWORD,
        "SENSE_COLLECTOR_MFA_SECRET": MFA_SECRET,
        "SENSE_COLLECTOR_INFLUXDB_URL": INFLUXDB_URL,
        "SENSE_COLLECTOR_INFLUXDB_TOKEN": INFLUXDB_TOKEN,
        "SENSE_COLLECTOR_INFLUXDB_ORG": INFLUXDB_ORG,
        "SENSE_COLLECTOR_INFLUXDB_BUCKET": INFLUXDB_BUCKET,
        "SENSE_COLLECTOR_API_BASE_URL": API_BASE_URL,
        "SENSE_COLLECTOR_WS_BASE_URL": WS_BASE_URL,
        "SENSE_COLLECTOR_CLIENT_VERSION": API_CLIENT_VERSION,
        "SENSE_COLLECTOR_WS_HEARTBEAT_INTERVAL": str(WS_HEARTBEAT_INTERVAL),
        "SENSE_COLLECTOR_WS_HEARTBEAT_TIMEOUT": str(WS_HEARTBEAT_TIMEOUT),
        "SENSE_COLLECTOR_WS_RENEW_INTERVAL": str(WS_RENEW_INTERVAL),
        "SENSE_COLLECTOR_DEVICE_CACHE_EXPIRY_SECONDS": str(DEVICE_CACHE_EXPIRY_SECONDS),
        "SENSE_COLLECTOR_DEVICE_MAX_CONCURRENT_LOOKUPS": str(
            DEVICE_MAX_CONCURRENT_LOOKUPS
        ),
        "SENSE_COLLECTOR_API_TOKEN_RENEW": str(TOKEN_RENEW_INTERVAL),
        "SENSE_COLLECTOR_MONITOR_STATUS_INTERVAL": str(MONITOR_STATUS_INTERVAL),
        "SENSE_COLLECTOR_DEVICE_LIST_INTERVAL": str(DEVICE_LIST_INTERVAL),
        "SENSE_COLLECTOR_INFLUXDB_TIMEOUT": str(INFLUXDB_TIMEOUT),
        "SENSE_COLLECTOR_INFLUXDB_ENABLE_GZIP": str(INFLUXDB_ENABLE_GZIP),
        "SENSE_COLLECTOR_INFLUXDB_RETRY_MAX_SECONDS": str(INFLUXDB_RETRY_MAX_SECONDS),
        "SENSE_COLLECTOR_INFLUXDB_RETRY_MAX_MB": str(INFLUXDB_RETRY_MAX_MB),
        "SENSE_COLLECTOR_EXPORT_FOLDER": EXPORT_FOLDER,
        "SENSE_COLLECTOR_OUTPUT_RECEIVED_DATA": str(OUTPUT_RECEIVED_DATA),
        "SENSE_COLLECTOR_LOG_LEVEL_API": LOG_LEVEL_API,
        "SENSE_COLLECTOR_LOG_LEVEL_STORAGE": LOG_LEVEL_STORAGE,
        "SENSE_COLLECTOR_LOG_LEVEL_GENERAL": LOG_LEVEL_GENERAL,
        "SENSE_COLLECTOR_HEALTH_HEARTBEAT_FILE": HEALTH_HEARTBEAT_FILE,
    }
