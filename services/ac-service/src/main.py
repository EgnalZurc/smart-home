"""AC Service — standalone microservice for air conditioning control.

Serves:
  GET  /smart-home/ac              → index.html (SPA)
  GET  /api/ac/status              → AC + sensor status
  GET  /api/ac/sensors             → per-sensor readings
  GET  /api/ac/sensors/history     → sensor reading history
  GET  /api/ac/history             → controller action history
  GET  /api/ac/event-log           → control command event log history
  GET  /api/ac/learning            → usage patterns & recommendations
  GET  /api/ac/thermal-curves      → heating/cooling curve analysis
  GET  /api/ac/config              → controller config
  POST /api/ac/config              → update config
  POST /api/ac/control             → set auto/manual/off
  POST /api/ac/manual              → set manual parameters
  POST /api/ac/manual/param        → update single manual parameter
  GET  /api/ac/real                → real AC state from MELCloud
  GET  /api/ac/outdoor             → outdoor temperature (cached)
  GET  /api/ac/errors              → active errors
  GET  /api/ac/alerts              → current AC alerts (unified alerts system)
  GET  /api/ac/energy/current      → energy consumption (placeholder)
  GET  /api/ac/energy/hourly       → hourly energy chart data (placeholder)
  GET  /api/ac/energy/monthly      → monthly energy chart data (placeholder)
  GET  /api/ac/subscriptions/stats → subscription manager stats
  GET  /api/ac/health/zigbee       → zigbee health check
  GET  /api/health/ac              → public health check
  GET  /health                     → service health check

Auth: nginx handles auth_request before requests reach this service.
      This service trusts all incoming requests as already authenticated.

Port: 8002
Depends on: mosquitto:1883 (MQTT broker, core infrastructure)
"""

from __future__ import annotations

import logging
import os
import time
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING

import httpx
from ac_temp_scheduler import AcTempScheduler
from config import (
    DEFAULT_CLEANUP_INTERVAL_SECONDS,
    DEFAULT_COOLDOWN_SECONDS,
    DEFAULT_FAN_SPEED_MAX,
    DEFAULT_HYSTERESIS_OFF,
    DEFAULT_HYSTERESIS_ON,
    DEFAULT_LOCATION_LATITUDE,
    DEFAULT_LOCATION_LONGITUDE,
    DEFAULT_MAX_HISTORY_PER_SENSOR,
    DEFAULT_MAX_SETPOINT,
    DEFAULT_MELCLOUD_MAX_FAILURES,
    DEFAULT_MELCLOUD_TIMEOUT,
    DEFAULT_MELCLOUD_UPDATE_INTERVAL,
    DEFAULT_MIN_SETPOINT,
    DEFAULT_MQTT_BROKER,
    DEFAULT_MQTT_CONNECT_RETRIES,
    DEFAULT_MQTT_KEEPALIVE,
    DEFAULT_MQTT_PORT,
    DEFAULT_MQTT_RETRY_DELAY,
    DEFAULT_MQTT_TLS_CA_CERTS,
    DEFAULT_MQTT_TLS_ENABLED,
    DEFAULT_OUTDOOR_CACHE_TTL,
    DEFAULT_OUTDOOR_UPDATE_INTERVAL,
    DEFAULT_SENSOR_TIMEOUT,
    DEFAULT_TARGET_TEMP,
    DEFAULT_Z2M_DISCOVERY_TIMEOUT,
    EVENT_LOG_MAX_HOURS,
    HISTORY_LIMIT_MAX,
    HISTORY_LIMIT_MIN,
    MELCLOUD_FAN_NAMES,
    MELCLOUD_MODE_NAMES,
    SENSOR_HISTORY_LIMIT_MAX,
)
from controllers.ac_controller import ACController, ControlConfig
from event_log import ACEventLog
from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from learning import analyze_history
from outdoor import build_outdoor_fetcher
from pydantic import BaseModel, Field, field_validator
from smart_home_common.clients.melcloud import MelCloudClient
from smart_home_common.clients.zigbee import Zigbee2MQTTClient
from smart_home_common.mqtt.handler import MqttHandler
from smart_home_common.mqtt.subscription import SubscriptionConfig, SubscriptionManager
from smart_home_common.rate_limiter import InMemoryRateLimiter
from smart_home_common.utils.error_tracker import ErrorTracker
from spa import serve_html
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import Response
from thermal_analysis import ThermalBuffer, analyze

if TYPE_CHECKING:
    from collections.abc import Callable

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(name)s] %(levelname)s: %(message)s",
)
logger = logging.getLogger(__name__)

# ── Configuration from environment ───────────────────────────────────────────

MQTT_BROKER = os.environ.get("MQTT_BROKER", DEFAULT_MQTT_BROKER)
MQTT_PORT = int(os.environ.get("MQTT_PORT", str(DEFAULT_MQTT_PORT)))
MQTT_USER = os.environ.get("MQTT_USER")
MQTT_PASSWORD = os.environ.get("MQTT_PASSWORD")
# TLS configuration - disabled by default for backward compatibility
MQTT_TLS_ENABLED = os.environ.get(
    "MQTT_TLS_ENABLED", str(DEFAULT_MQTT_TLS_ENABLED)
).lower() in (
    "true",
    "1",
    "yes",
)
MQTT_TLS_CA_CERTS = os.environ.get("MQTT_TLS_CA_CERTS", DEFAULT_MQTT_TLS_CA_CERTS)
# When MQTT_ALLOW_ANONYMOUS is true, skip the credentials warning (broker
# configured with allow_anonymous). Default false for safety.
MQTT_ALLOW_ANONYMOUS = os.environ.get("MQTT_ALLOW_ANONYMOUS", "false").lower() == "true"
if not MQTT_ALLOW_ANONYMOUS:
    if not MQTT_USER or not MQTT_PASSWORD:
        logger.error(
            "MQTT credentials required when MQTT_ALLOW_ANONYMOUS=false. "
            "Set MQTT_USER and MQTT_PASSWORD, or MQTT_ALLOW_ANONYMOUS=true."
        )
        raise RuntimeError("MQTT credentials required")
MQTT_CONNECT_RETRIES = int(
    os.environ.get("MQTT_CONNECT_RETRIES", str(DEFAULT_MQTT_CONNECT_RETRIES))
)
MQTT_RETRY_DELAY = int(
    os.environ.get("MQTT_RETRY_DELAY", str(DEFAULT_MQTT_RETRY_DELAY))
)
MQTT_KEEPALIVE = int(os.environ.get("MQTT_KEEPALIVE", str(DEFAULT_MQTT_KEEPALIVE)))

MELCLOUD_URL = os.environ.get("MELCLOUD_URL", "https://app.melcloud.com")
MELCLOUD_EMAIL = os.environ.get("MELCLOUD_EMAIL")
MELCLOUD_PASSWORD = os.environ.get("MELCLOUD_PASSWORD")
MELCLOUD_TIMEOUT = float(
    os.environ.get("MELCLOUD_TIMEOUT", str(DEFAULT_MELCLOUD_TIMEOUT))
)
MELCLOUD_MAX_FAILURES = int(
    os.environ.get("MELCLOUD_MAX_FAILURES", str(DEFAULT_MELCLOUD_MAX_FAILURES))
)
MELCLOUD_APP_VERSION = os.environ.get("MELCLOUD_APP_VERSION", "1.32.1.0")

if not MELCLOUD_EMAIL or not MELCLOUD_PASSWORD:
    raise RuntimeError("MELCLOUD_EMAIL and MELCLOUD_PASSWORD are required")
if "@" not in MELCLOUD_EMAIL:
    raise RuntimeError("MELCLOUD_EMAIL must be a valid email address (must contain @)")
if MELCLOUD_PASSWORD.strip() == "":
    raise RuntimeError("MELCLOUD_PASSWORD cannot be empty or whitespace-only")
if "MELCLOUD_DEVICE_ID" not in os.environ:
    raise RuntimeError("MELCLOUD_DEVICE_ID is required")
if "MELCLOUD_BUILDING_ID" not in os.environ:
    raise RuntimeError("MELCLOUD_BUILDING_ID is required")

MELCLOUD_DEVICE_ID = int(os.environ["MELCLOUD_DEVICE_ID"])
MELCLOUD_BUILDING_ID = int(os.environ["MELCLOUD_BUILDING_ID"])

TARGET_TEMPERATURE = float(
    os.environ.get("TARGET_TEMPERATURE", str(DEFAULT_TARGET_TEMP))
)
HYSTERESIS_ON = float(os.environ.get("HYSTERESIS_ON", str(DEFAULT_HYSTERESIS_ON)))
HYSTERESIS_OFF = float(os.environ.get("HYSTERESIS_OFF", str(DEFAULT_HYSTERESIS_OFF)))
MIN_SETPOINT_TEMP = float(
    os.environ.get("MIN_SETPOINT_TEMP", str(DEFAULT_MIN_SETPOINT))
)
MAX_SETPOINT_TEMP = float(
    os.environ.get("MAX_SETPOINT_TEMP", str(DEFAULT_MAX_SETPOINT))
)
COOLDOWN_SECONDS = int(
    os.environ.get("COOLDOWN_SECONDS", str(DEFAULT_COOLDOWN_SECONDS))
)
LOOP_INTERVAL = int(os.environ.get("LOOP_INTERVAL", "10"))
SENSOR_TIMEOUT = int(os.environ.get("SENSOR_TIMEOUT", str(DEFAULT_SENSOR_TIMEOUT)))
FAN_SPEED_MAX_CONFIG = int(os.environ.get("FAN_SPEED_MAX", str(DEFAULT_FAN_SPEED_MAX)))

Z2M_DISCOVERY_TIMEOUT = float(
    os.environ.get("Z2M_DISCOVERY_TIMEOUT", str(DEFAULT_Z2M_DISCOVERY_TIMEOUT))
)
MAX_HISTORY_PER_SENSOR = int(
    os.environ.get("MAX_HISTORY_PER_SENSOR", str(DEFAULT_MAX_HISTORY_PER_SENSOR))
)
# CORS: require explicit origins in production. Each origin must be a valid
# http/https URL to prevent misconfiguration (e.g. typos, bare hostnames).
_cors_origins_raw = os.environ.get("CORS_ORIGINS", "")
_cors_origins_parsed = [o.strip() for o in _cors_origins_raw.split(",") if o.strip()]
for _origin in _cors_origins_parsed:
    if not _origin.startswith(("http://", "https://")):
        raise ValueError(
            f"Invalid CORS origin '{_origin}': must start with http:// or https://"
        )
CORS_ORIGINS = _cors_origins_parsed
LOCATION_LATITUDE = float(
    os.environ.get("LOCATION_LATITUDE", str(DEFAULT_LOCATION_LATITUDE))
)
LOCATION_LONGITUDE = float(
    os.environ.get("LOCATION_LONGITUDE", str(DEFAULT_LOCATION_LONGITUDE))
)
MELCLOUD_UPDATE_INTERVAL = int(
    os.environ.get("MELCLOUD_UPDATE_INTERVAL", str(DEFAULT_MELCLOUD_UPDATE_INTERVAL))
)
OUTDOOR_UPDATE_INTERVAL = int(
    os.environ.get("OUTDOOR_UPDATE_INTERVAL", str(DEFAULT_OUTDOOR_UPDATE_INTERVAL))
)
OUTDOOR_CACHE_TTL = int(
    os.environ.get("OUTDOOR_CACHE_TTL", str(DEFAULT_OUTDOOR_CACHE_TTL))
)
CLEANUP_INTERVAL_SECONDS = int(
    os.environ.get("CLEANUP_INTERVAL_SECONDS", str(DEFAULT_CLEANUP_INTERVAL_SECONDS))
)

AC_POWER_COOLING_MAX = float(os.environ.get("AC_POWER_COOLING_MAX", "2.5"))
AC_POWER_COOLING_MID = float(os.environ.get("AC_POWER_COOLING_MID", "1.75"))
AC_POWER_MODULATING = float(os.environ.get("AC_POWER_MODULATING", "1.25"))
AC_POWER_FORCED_ON = float(os.environ.get("AC_POWER_FORCED_ON", "2.5"))

# ── Global components (injected into routes) ──────────────────────────────────

mqtt_handler: MqttHandler | None = None
melcloud_client: MelCloudClient | None = None
ac_controller: ACController | None = None
subscription_manager: SubscriptionManager | None = None
error_tracker: ErrorTracker | None = None
ac_temp_scheduler: AcTempScheduler | None = None
event_log: ACEventLog | None = None

# In-memory thermal sample buffer feeding /api/ac/thermal-curves. Created once
# at import so the endpoint can be queried even before the lifespan wires it
# into the controller (it simply returns empty curves until samples arrive).
thermal_buffer: ThermalBuffer = ThermalBuffer()

# Rate limiter for control endpoints (10 calls/minute)
control_rate_limiter = InMemoryRateLimiter(max_requests=10, window_seconds=60)


# ── Lifespan ──────────────────────────────────────────────────────────────────


@asynccontextmanager
async def lifespan(app: FastAPI):
    global mqtt_handler, melcloud_client, ac_controller
    global subscription_manager, error_tracker, ac_temp_scheduler
    global event_log

    error_tracker = ErrorTracker()
    event_log = ACEventLog()
    logger.info("=== AC Service starting ===")

    # 0. Discover sensors from Zigbee2MQTT
    z2m = Zigbee2MQTTClient(
        MQTT_BROKER,
        MQTT_PORT,
        timeout=Z2M_DISCOVERY_TIMEOUT,
        username=MQTT_USER,
        password=MQTT_PASSWORD,
        tls_enabled=MQTT_TLS_ENABLED,
        tls_ca_certs=MQTT_TLS_CA_CERTS,
    )
    sensor_names = z2m.discover_temperature_sensors()
    if not sensor_names:
        logger.warning("No sensors discovered — continuing without sensors")

    # 1. MQTT
    # Connection time: ~2-5s plain, ~5-15s with TLS (SSL handshake on Pi is slow).
    # connect_retries * retry_delay gives the max wait before giving up.
    mqtt_handler = MqttHandler(
        MQTT_BROKER,
        MQTT_PORT,
        sensor_names,
        connect_retries=MQTT_CONNECT_RETRIES,
        retry_delay=MQTT_RETRY_DELAY,
        keepalive=MQTT_KEEPALIVE,
        max_history=MAX_HISTORY_PER_SENSOR,
        username=MQTT_USER,
        password=MQTT_PASSWORD,
        tls_enabled=MQTT_TLS_ENABLED,
        tls_ca_certs=MQTT_TLS_CA_CERTS,
    )
    mqtt_handler.start()
    mqtt_handler.set_error_tracker(error_tracker)

    # 2. MELCloud
    melcloud_client = MelCloudClient(
        MELCLOUD_URL,
        MELCLOUD_EMAIL,
        MELCLOUD_PASSWORD,
        MELCLOUD_BUILDING_ID,
        timeout=MELCLOUD_TIMEOUT,
        app_version=MELCLOUD_APP_VERSION,
    )
    if not melcloud_client.login():
        logger.error("MELCloud login failed — controller will not act")
        error_tracker.register(
            "melcloud_auth", "error", "MELCloud authentication failed", "melcloud"
        )
    else:
        error_tracker.clear("melcloud_auth")

    # 3. AC Controller
    config = ControlConfig(
        target_temperature=TARGET_TEMPERATURE,
        hysteresis_on=HYSTERESIS_ON,
        hysteresis_off=HYSTERESIS_OFF,
        min_setpoint=MIN_SETPOINT_TEMP,
        max_setpoint=MAX_SETPOINT_TEMP,
        cooldown_seconds=COOLDOWN_SECONDS,
        loop_interval=LOOP_INTERVAL,
        sensor_timeout=SENSOR_TIMEOUT,
        fan_speed_max=FAN_SPEED_MAX_CONFIG,
        device_id=MELCLOUD_DEVICE_ID,
        building_id=MELCLOUD_BUILDING_ID,
        melcloud_max_failures=MELCLOUD_MAX_FAILURES,
        ac_power_cooling_max=AC_POWER_COOLING_MAX,
        ac_power_cooling_mid=AC_POWER_COOLING_MID,
        ac_power_modulating=AC_POWER_MODULATING,
        ac_power_forced_on=AC_POWER_FORCED_ON,
    )
    ac_controller = ACController(mqtt_handler, melcloud_client, config)
    ac_controller.restore_state()
    ac_controller.set_error_tracker(error_tracker)
    ac_controller.start()

    # 4. Subscription Manager
    sub_config = SubscriptionConfig(
        melcloud_interval=MELCLOUD_UPDATE_INTERVAL,
        outdoor_interval=OUTDOOR_UPDATE_INTERVAL,
    )
    subscription_manager = SubscriptionManager(sub_config)

    def fetch_melcloud_state():
        state = melcloud_client.get_device_state(
            MELCLOUD_DEVICE_ID, MELCLOUD_BUILDING_ID
        )
        if state is not None:
            ac_controller.update_ac_real_cache(state)
            if error_tracker is not None:
                error_tracker.clear("melcloud_auth")
        elif not melcloud_client.context_key and error_tracker is not None:
            error_tracker.register(
                "melcloud_auth", "error", "MELCloud authentication failed", "melcloud"
            )
        return state

    subscription_manager.subscribe(
        "melcloud", fetch_melcloud_state, interval=MELCLOUD_UPDATE_INTERVAL
    )

    fetch_outdoor_temp = build_outdoor_fetcher(
        LOCATION_LATITUDE, LOCATION_LONGITUDE, error_tracker
    )

    subscription_manager.subscribe(
        "outdoor", fetch_outdoor_temp, interval=OUTDOOR_UPDATE_INTERVAL
    )
    subscription_manager.start()

    # Wire thermal analysis: the controller appends one sample per tick,
    # enriched with the outdoor temperature from the subscription cache.
    def current_outdoor_temp() -> float | None:
        cached = subscription_manager.get_cached("outdoor", default={})
        return cached.get("temperature") if cached else None

    ac_controller.set_thermal_buffer(thermal_buffer, current_outdoor_temp)

    # 5. Scheduler
    ac_temp_scheduler = AcTempScheduler(mqtt_handler, ac_controller)
    ac_temp_scheduler.start()

    logger.info("=== AC Service ready ===")
    yield

    # Shutdown
    logger.info("=== AC Service shutting down ===")
    ac_temp_scheduler.stop()
    subscription_manager.stop()
    ac_controller.stop()
    mqtt_handler.stop()
    melcloud_client.close()


# ── App ───────────────────────────────────────────────────────────────────────

# Disable interactive API docs in production
_is_production = os.environ.get("ENVIRONMENT", "production") == "production"

app = FastAPI(
    title="AC Service",
    version="1.0.0",
    lifespan=lifespan,
    docs_url=None if _is_production else "/swagger",
    redoc_url=None if _is_production else "/redoc",
)


# ── CSRF Protection ───────────────────────────────────────────────────────────

# Default origins for CSRF validation (used when CORS_ORIGINS is not configured).
_DEFAULT_ORIGINS: frozenset[str] = frozenset(
    {
        "https://raspberrypi.tailaa37cd.ts.net",
        "http://raspberrypi.local",
        "http://localhost",
        "http://localhost:8002",
        "http://127.0.0.1",
        "http://127.0.0.1:8002",
    }
)

# Allowed origins for CSRF validation: use CORS_ORIGINS if configured,
# otherwise fall back to defaults. This ensures CSRF and CORS stay in sync.
_ALLOWED_ORIGINS: frozenset[str] = (
    frozenset(CORS_ORIGINS) if CORS_ORIGINS else _DEFAULT_ORIGINS
)

# Paths exempt from Origin/Referer requirement (health checks, internal callers).
_CSRF_EXEMPT_PATHS: frozenset[str] = frozenset(
    {
        "/health",
        "/api/health/ac",
    }
)


def _extract_origin_from_referer(referer: str) -> str | None:
    """Extract origin (scheme://host[:port]) from Referer header.

    Args:
        referer: The Referer header value.

    Returns:
        Origin string if extraction succeeds, None otherwise.
    """
    try:
        from urllib.parse import urlparse

        parsed = urlparse(referer)
        if parsed.scheme and parsed.netloc:
            return f"{parsed.scheme}://{parsed.netloc}"
    except Exception:
        pass
    return None


def _validate_origin(request: Request) -> tuple[bool, str | None]:
    """Validate request origin for CSRF protection (fail-closed).

    Rules:
        - GET/HEAD/OPTIONS: always allowed (safe methods)
        - Exempt paths (health checks): always allowed
        - POST/PUT/DELETE/PATCH: require Origin OR Referer header from allowed origins
        - If neither header present, reject with 403 (fail-closed)

    Args:
        request: The incoming HTTP request.

    Returns:
        Tuple of (is_valid, error_message). error_message is None if valid.
    """
    # Safe methods are always allowed
    if request.method in ("GET", "HEAD", "OPTIONS"):
        return True, None

    # Exempt paths (health checks) are always allowed
    if request.url.path in _CSRF_EXEMPT_PATHS:
        return True, None

    # Check Origin header first
    origin = request.headers.get("Origin")
    if origin is not None:
        if origin in _ALLOWED_ORIGINS:
            return True, None
        return False, "Invalid origin"

    # Fall back to Referer header (some browsers/proxies strip Origin)
    referer = request.headers.get("Referer")
    if referer is not None:
        extracted_origin = _extract_origin_from_referer(referer)
        if extracted_origin and extracted_origin in _ALLOWED_ORIGINS:
            return True, None
        return False, "Invalid referer"

    # No Origin and no Referer: fail-closed (reject)
    return False, "Missing Origin/Referer header"


# ── Security Middlewares ──────────────────────────────────────────────────────


class CSRFProtectionMiddleware(BaseHTTPMiddleware):
    """CSRF protection middleware that validates Origin/Referer on state-changing requests.

    Implements fail-closed validation:
    - Safe methods (GET/HEAD/OPTIONS) always pass
    - Exempt paths (health checks) always pass
    - State-changing requests require Origin OR Referer from allowed origins
    - Requests without either header are rejected (fail-closed)
    """

    async def dispatch(
        self, request: Request, call_next: Callable[[Request], Response]
    ) -> Response:
        """Check origin/referer before processing request."""
        is_valid, error_msg = _validate_origin(request)
        if not is_valid:
            logger.warning(
                "CSRF: blocked request to %s - %s (Origin: %s, Referer: %s)",
                request.url.path,
                error_msg,
                request.headers.get("Origin"),
                request.headers.get("Referer"),
            )
            response = Response(
                content=f'{{"detail":"{error_msg}"}}',
                status_code=403,
                media_type="application/json",
            )
            # Add security headers to CSRF rejection responses
            response.headers["X-Content-Type-Options"] = "nosniff"
            response.headers["X-Frame-Options"] = "DENY"
            response.headers["X-XSS-Protection"] = "1; mode=block"
            # CSP matches SecurityHeadersMiddleware.CSP_HEADER
            response.headers["Content-Security-Policy"] = (
                "default-src 'self'; "
                "script-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net; "
                "style-src 'self' 'unsafe-inline'; "
                "img-src 'self' data:; "
                "connect-src 'self' wss:; "
                "frame-ancestors 'none'"
            )
            return response
        return await call_next(request)


class SecurityHeadersMiddleware(BaseHTTPMiddleware):
    """Add security headers to all responses.

    Headers added:
        - X-Content-Type-Options: nosniff - Prevents MIME type sniffing
        - X-Frame-Options: DENY - Prevents clickjacking via iframes
        - X-XSS-Protection: 1; mode=block - Legacy XSS protection for older browsers
        - Content-Security-Policy: Restricts resource loading (see CSP_HEADER below)

    CSP breakdown:
        - default-src 'self': Fallback for all fetch directives
        - script-src 'self' 'unsafe-inline' cdn.jsdelivr.net: Allow Chart.js and
          inline onclick handlers (legacy frontend, would need refactor to remove)
        - style-src 'self' 'unsafe-inline': Allow inline style attributes
        - img-src 'self' data:: Allow inline SVGs and data URIs
        - connect-src 'self' wss:: Allow WebSocket connections for real-time updates
        - frame-ancestors 'none': Prevent iframe embedding (clickjacking protection)
    """

    # CSP policy matching nginx/snippets/csp-static.conf for consistency
    CSP_HEADER: str = (
        "default-src 'self'; "
        "script-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net; "
        "style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data:; "
        "connect-src 'self' wss:; "
        "frame-ancestors 'none'"
    )

    async def dispatch(
        self, request: Request, call_next: Callable[[Request], Response]
    ) -> Response:
        """Process request and add security headers to response."""
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["X-XSS-Protection"] = "1; mode=block"
        response.headers["Content-Security-Policy"] = self.CSP_HEADER
        return response


# Middleware order matters: SecurityHeaders wraps everything (outermost),
# then CSRF checks origin, then CORS handles preflight.
app.add_middleware(SecurityHeadersMiddleware)
app.add_middleware(CSRFProtectionMiddleware)
# CORS allowed headers: restrict to headers actually used by the frontend.
# Content-Type: required for JSON POST requests
# Authorization: not used (nginx handles auth), but included for future flexibility
# X-Requested-With: identifies AJAX requests (optional but common)
_CORS_ALLOWED_HEADERS: list[str] = ["Content-Type", "Authorization", "X-Requested-With"]

app.add_middleware(
    CORSMiddleware,
    allow_origins=CORS_ORIGINS,
    allow_methods=["GET", "POST", "PUT", "DELETE"],
    allow_headers=_CORS_ALLOWED_HEADERS,
    allow_credentials=bool(CORS_ORIGINS),  # Only with explicit origins
)


# ── Pydantic models ───────────────────────────────────────────────────────────


class ConfigUpdate(BaseModel):
    target_temperature: float | None = None
    hysteresis_on: float | None = None
    hysteresis_off: float | None = None
    loop_interval: int | None = None


class ControlModeRequest(BaseModel):
    mode: str

    @field_validator("mode")
    @classmethod
    def validate_mode(cls, v: str) -> str:
        allowed = {"auto", "manual", "off"}
        if v.lower() not in allowed:
            raise ValueError(f"mode must be one of {allowed}")
        return v.lower()


class ACSetpointRequest(BaseModel):
    """Request model for AC setpoint temperature."""

    # MELCloud limits: MELCLOUD_TEMP_MIN (16.0) to MELCLOUD_TEMP_MAX (31.0)
    temperature: float = Field(ge=16.0, le=31.0)


class ACModeRequest(BaseModel):
    """Request model for AC mode changes."""

    mode: str

    @field_validator("mode")
    @classmethod
    def validate_mode(cls, v: str) -> str:
        allowed = {"heat", "cool", "auto", "dry", "fan"}
        if v.lower() not in allowed:
            raise ValueError(f"mode must be one of {allowed}")
        return v.lower()


class ACPowerRequest(BaseModel):
    """Request model for AC power changes."""

    power: bool


class ManualParamsRequest(BaseModel):
    """Request model for manual AC control parameters."""

    mode: str = "cool"
    # Fan speed: FAN_SPEED_MIN (0) to FAN_SPEED_MAX (3)
    fan_speed: int = Field(default=0, ge=0, le=3)
    # Temperature: MELCLOUD_TEMP_MIN (16.0) to MELCLOUD_TEMP_MAX (31.0)
    temperature: float = Field(default=23.0, ge=16.0, le=31.0)

    @field_validator("mode")
    @classmethod
    def validate_mode(cls, v: str) -> str:
        allowed = {"cool", "heat"}
        if v.lower() not in allowed:
            raise ValueError(f"mode must be one of {allowed}")
        return v.lower()


class ManualParamUpdate(BaseModel):
    """Request model for updating a single manual parameter.

    The ``value`` field accepts str | float | int to support all parameter types:
    - mode: str ("cool" | "heat")
    - fan_speed: int (0-3)
    - temperature: float (16.0-31.0)
    Pydantic coerces the value to the expected type in the endpoint handler.
    """

    param: str
    value: str | float | int

    @field_validator("param")
    @classmethod
    def validate_param(cls, v: str) -> str:
        allowed = {"mode", "fan_speed", "temperature"}
        if v not in allowed:
            raise ValueError(f"param must be one of {allowed}")
        return v


# ── Rate limiting helper ──────────────────────────────────────────────────────


def get_client_ip(request: Request) -> str:
    """Extract real client IP from request, handling reverse proxy headers.

    Priority:
    1. X-Forwarded-For (first IP in chain, set by nginx)
    2. X-Real-IP (alternative header)
    3. request.client.host (direct connection fallback)

    IPv6 addresses are normalized by stripping zone IDs (e.g., %eth0) and
    collapsing to canonical form to ensure consistent rate limiting keys.
    """
    forwarded = request.headers.get("X-Forwarded-For")
    if forwarded:
        # X-Forwarded-For can be "client, proxy1, proxy2" - take the first
        raw_ip = forwarded.split(",")[0].strip()
    else:
        real_ip = request.headers.get("X-Real-IP")
        # Use X-Real-IP if present, otherwise fall back to client.host
        raw_ip = real_ip or (request.client.host if request.client else "unknown")

    # Normalize IPv6: strip zone ID (e.g., "fe80::1%eth0" -> "fe80::1")
    # and handle IPv4-mapped IPv6 (e.g., "::ffff:192.168.1.1" -> "192.168.1.1")
    if raw_ip != "unknown" and ":" in raw_ip:
        # Strip zone ID if present
        if "%" in raw_ip:
            raw_ip = raw_ip.split("%")[0]
        # Convert IPv4-mapped IPv6 to plain IPv4 for consistency
        if raw_ip.lower().startswith("::ffff:"):
            raw_ip = raw_ip[7:]  # Strip "::ffff:" prefix
    return raw_ip


def _check_rate_limit(endpoint: str, request: Request) -> None:
    """Check rate limit for control endpoints and raise 429 if exceeded.

    Args:
        endpoint: The endpoint name for rate limit bucketing (e.g., "control",
            "config", "manual"). Combined with client IP to form the rate key.
        request: FastAPI Request object to extract client IP from.

    Raises:
        HTTPException: 429 Too Many Requests if the client has exceeded
            the rate limit (10 requests per 60 seconds per endpoint).

    Note:
        Rate limit key format: "{client_ip}:{endpoint}"
        IPv6 addresses are normalized to ensure consistent rate limiting.
    """
    client_ip = get_client_ip(request)
    rate_key = f"{client_ip}:{endpoint}"
    if not control_rate_limiter.is_allowed(rate_key):
        status = control_rate_limiter.get_status(rate_key)
        raise HTTPException(
            status_code=429,
            detail={
                "error": "Rate limit exceeded",
                "reset_at": status.reset_at.isoformat(),
                "max_requests": control_rate_limiter.max_requests,
                "window_seconds": control_rate_limiter.window_seconds,
            },
        )


# ── Command event logging helper ──────────────────────────────────────────────


def _log_command(
    command: str,
    params: dict[str, object] | None,
    result: bool,
    error_msg: str | None = None,
) -> None:
    """Record a control command to the event log, swallowing any error.

    Logging must never break the actual command, so failures here are only
    logged and never raised to the caller.
    """
    if event_log is None:
        return
    event_log.log_command(command, params, result, error_msg)


# ── Health ────────────────────────────────────────────────────────────────────


@app.get("/health", tags=["Health"])
def health() -> dict[str, object]:
    """Internal health check for Docker/nginx.

    Returns:
        Dictionary with service online status.

    Note:
        This endpoint is used by Docker HEALTHCHECK and nginx upstream health.
        Always returns 200 OK if the service is running.
    """
    return {"online": True, "service": "ac"}


@app.get("/api/health/ac", tags=["Health"])
def health_api() -> dict[str, object]:
    """Public health check endpoint (matches dashboard pattern).

    Returns:
        Dictionary with service online status.

    Note:
        Used by the dashboard to verify service availability.
        Follows the /api/health/{service} pattern for consistency.
    """
    return {"online": True, "service": "ac"}


# ── SPA ───────────────────────────────────────────────────────────────────────


@app.get("/smart-home/ac", tags=["SPA"])
async def serve_ac():
    """Serve the AC control SPA."""
    return serve_html("index.html")


# ── API routes (/api/ac/*) ────────────────────────────────────────────────────


@app.get("/api/ac/status", tags=["AC Control"])
def get_status() -> dict[str, object]:
    """Get current AC and sensor status."""
    state = ac_controller.current_state
    return {
        "average_temperature": state.average_temp,
        "average_humidity": state.average_humidity,
        "target_temperature": ac_controller.config.target_temperature,
        "ac_state": {
            "action": state.state,
            "setpoint": state.setpoint,
            "mode": state.ac_mode,
            "fan_speed": state.fan_speed,
            "active_sensors": state.active_sensors,
            "total_sensors": state.total_sensors,
            "control_mode": state.control_mode,
            "sensor_alert": state.sensor_alert,
            "melcloud_error": state.melcloud_error,
        },
        "ac_real": {
            "power": state.ac_real_power,
            "mode": state.ac_real_mode,
            "fan_speed": state.ac_real_fan_speed,
            "setpoint": state.ac_real_setpoint,
            "room_temp": state.ac_real_room_temp,
            "last_update": state.ac_real_last_update,
        },
        "manual_params": {
            "mode": state.manual_params.mode if state.manual_params else "cool",
            "fan_speed": state.manual_params.fan_speed if state.manual_params else 0,
            "temperature": state.manual_params.temperature
            if state.manual_params
            else 23.0,
        },
        "last_update": state.last_update,
        "mqtt_connected": mqtt_handler.is_connected,
    }


@app.get("/api/ac/sensors", tags=["Sensors"])
def get_sensors() -> dict[str, list[dict[str, object]]]:
    """Get all sensor readings."""
    all_sensors = mqtt_handler.sensor_names
    now = time.time()
    sensors: list[dict[str, object]] = []
    for name in all_sensors:
        reading = mqtt_handler.readings.get(name)
        if reading:
            age = now - reading.timestamp
            sensors.append(
                {
                    "name": name,
                    "online": age < ac_controller.config.sensor_timeout,
                    "temperature": reading.temperature,
                    "humidity": reading.humidity,
                    "battery": reading.battery,
                    "last_seen_seconds": round(age, 1),
                    "timestamp": reading.timestamp,
                }
            )
        else:
            sensors.append(
                {
                    "name": name,
                    "online": False,
                    "temperature": None,
                    "humidity": None,
                    "battery": None,
                    "last_seen_seconds": None,
                    "timestamp": None,
                }
            )
    return {"sensors": sensors}


@app.get("/api/ac/sensors/history", tags=["Sensors"])
def get_sensors_history(
    start: float | None = None, end: float | None = None, last: int | None = None
) -> dict[str, list[dict[str, object]]]:
    """Get sensor reading history.

    Args:
        start: Unix timestamp to filter readings from (inclusive).
        end: Unix timestamp to filter readings until (inclusive).
        last: Number of most recent readings per sensor to return.

    Note:
        Results are capped at SENSOR_HISTORY_LIMIT_MAX records per sensor
        to prevent unbounded responses.
    """
    result: dict[str, list[dict[str, object]]] = {}
    # Use context manager for thread-safe access to shared history data.
    # MqttHandler exposes _lock as its synchronization primitive; we access
    # it via the lock property pattern to avoid direct attribute access.
    lock = getattr(mqtt_handler, "_lock", None)
    if lock is None:
        # Fallback: no lock available, return empty (should not happen)
        logger.warning("MqttHandler lock not available for history access")
        return result
    with lock:
        for name, readings_list in mqtt_handler.history.items():
            if start is not None or end is not None:
                filtered = [
                    r
                    for r in readings_list
                    if (start is None or r.timestamp >= start)
                    and (end is None or r.timestamp <= end)
                ]
                entries = filtered[:SENSOR_HISTORY_LIMIT_MAX]
            elif last is not None:
                # Clamp last to max limit
                clamped_last = min(last, SENSOR_HISTORY_LIMIT_MAX)
                entries = readings_list[-clamped_last:]
            else:
                # Default: return up to max limit
                entries = readings_list[-SENSOR_HISTORY_LIMIT_MAX:]
            result[name] = [
                {
                    "temperature": r.temperature,
                    "humidity": r.humidity,
                    "timestamp": r.timestamp,
                }
                for r in entries
            ]
    return result


@app.get("/api/ac/history", tags=["AC Control"])
def get_history(limit: int = 100) -> dict[str, list[dict[str, object]]]:
    """Get controller action history."""
    limit = max(HISTORY_LIMIT_MIN, min(limit, HISTORY_LIMIT_MAX))
    return {"history": ac_controller.get_history(limit)}


@app.get("/api/ac/event-log", tags=["AC Control"])
def get_event_log(hours: int = 24) -> dict[str, object]:
    """Get the history of control commands sent to the AC.

    Returns every logged command (mode changes, manual params, config
    updates) from the last ``hours`` hours, newest first.
    """
    hours = max(1, min(hours, EVENT_LOG_MAX_HOURS))
    if event_log is None:
        return {"events": [], "hours": hours}
    return {"events": event_log.get_history(hours), "hours": hours}


@app.get("/api/ac/learning", tags=["AC Control"])
def get_learning(window: int = HISTORY_LIMIT_MAX) -> dict[str, object]:
    """Return usage patterns, correlations and recommendations.

    Performs a basic statistical analysis over the controller action history
    (no machine learning): frequent on-hours, preferred setpoints, the
    temperature-vs-setpoint correlation and short human-readable hints.

    Args:
        window: number of most-recent history records to analyse (1-1000).
    """
    window = max(HISTORY_LIMIT_MIN, min(window, HISTORY_LIMIT_MAX))
    if ac_controller is None:
        return analyze_history([])
    records = ac_controller.get_history(window)
    return analyze_history(records)


@app.get("/api/ac/thermal-curves", tags=["AC Control"])
def get_thermal_curves() -> dict[str, object]:
    """Heating/cooling curve analysis from accumulated thermal samples.

    Returns heating/cooling rates (°C/min), average time to reach the target
    setpoint, and an efficiency breakdown bucketed by outdoor temperature.
    Returns empty/None metrics until enough samples have accumulated.

    Note:
        Response size is bounded by ThermalBuffer's ring buffer capacity
        (DEFAULT_BUFFER_SIZE = 2000 samples). Oldest samples are automatically
        discarded when the buffer is full.
    """
    return analyze(thermal_buffer.snapshot())


@app.get("/api/ac/config", tags=["AC Control"])
def get_config() -> dict[str, object]:
    """Get controller configuration."""
    cfg = ac_controller.config
    return {
        "target_temperature": cfg.target_temperature,
        "hysteresis_on": cfg.hysteresis_on,
        "hysteresis_off": cfg.hysteresis_off,
        "min_setpoint": cfg.min_setpoint,
        "max_setpoint": cfg.max_setpoint,
        "loop_interval": cfg.loop_interval,
        "sensor_timeout": cfg.sensor_timeout,
        "ac_mode": cfg.ac_mode,
        "fan_speed_max": cfg.fan_speed_max,
        "fan_speed_modulate": cfg.fan_speed_modulate,
    }


@app.post("/api/ac/config", tags=["AC Control"])
def update_config(update: ConfigUpdate, request: Request) -> dict[str, object]:
    """Update controller configuration.

    Args:
        update: Configuration fields to update (partial update supported).
        request: FastAPI request object for rate limiting.

    Returns:
        Dictionary with update status and applied changes.

    Raises:
        HTTPException: 400 if no changes or temperature out of range.
        HTTPException: 429 if rate limit exceeded.
    """
    _check_rate_limit("config", request)
    changes = update.model_dump(exclude_none=True)
    if not changes:
        _log_command("config", {}, False, "No changes")
        raise HTTPException(400, "No changes")
    if "target_temperature" in changes:
        temp = changes["target_temperature"]
        if (
            temp < ac_controller.config.min_setpoint
            or temp > ac_controller.config.max_setpoint
        ):
            msg = (
                f"Temperature must be between {ac_controller.config.min_setpoint} "
                f"and {ac_controller.config.max_setpoint}"
            )
            _log_command("config", changes, False, msg)
            raise HTTPException(400, msg)
    logger.info("Config update requested: %s", changes)
    ac_controller.update_config(**changes)
    _log_command("config", changes, True)
    return {"status": "updated", "changes": changes}


@app.post("/api/ac/control", tags=["AC Control"])
def set_control_mode(req: ControlModeRequest, request: Request) -> dict[str, str]:
    """Set control mode (auto/manual/off).

    Args:
        req: Control mode request with validated mode.
        request: FastAPI request object for rate limiting.

    Returns:
        Dictionary with status and the applied control mode.

    Raises:
        HTTPException: 422 if mode is invalid (handled by Pydantic).
        HTTPException: 429 if rate limit exceeded.
    """
    _check_rate_limit("control", request)
    client_ip = get_client_ip(request)
    logger.info("Control mode change to '%s' requested from %s", req.mode, client_ip)
    # Pydantic validates mode and normalizes to lowercase
    if req.mode == "manual":
        state = ac_controller.current_state
        ac_controller.set_manual_params(
            temperature=state.setpoint,
            fan_speed=state.fan_speed,
            mode=state.ac_mode,
        )
    ac_controller.set_control_mode(req.mode)
    _log_command("control", {"mode": req.mode}, True)
    return {"status": "ok", "control_mode": req.mode}


@app.post("/api/ac/manual", tags=["AC Control"])
def set_manual_params(req: ManualParamsRequest, request: Request) -> dict[str, object]:
    """Set manual control parameters."""
    _check_rate_limit("manual", request)
    # Pydantic validates temperature (16-31), fan_speed (0-3), and mode (cool/heat)
    params: dict[str, object] = {
        "mode": req.mode,
        "fan_speed": req.fan_speed,
        "temperature": req.temperature,
    }
    ac_controller.set_manual_params(
        temperature=req.temperature, fan_speed=req.fan_speed, mode=req.mode
    )
    state = ac_controller.current_state
    if state.control_mode == "manual":
        # Use thread-safe method to avoid race with control loop
        success = ac_controller.set_temperature_safe(
            req.temperature,
            power=True,
            mode=req.mode,
            fan_speed=req.fan_speed,
        )
        _log_command(
            "manual",
            params,
            success,
            None if success else "MELCloud set_temperature failed",
        )
        return {
            "status": "ok" if success else "error",
            "applied": {
                "mode": req.mode,
                "fan_speed": req.fan_speed,
                "temperature": req.temperature,
            },
        }
    _log_command("manual", params, True)
    return {"status": "ok", "message": "Parameters saved"}


@app.post("/api/ac/manual/param", tags=["AC Control"])
def update_manual_param(req: ManualParamUpdate, request: Request) -> dict[str, object]:
    """Update a single manual parameter."""
    _check_rate_limit("manual_param", request)
    state = ac_controller.current_state
    if state.control_mode != "manual":
        raise HTTPException(400, "Not in manual mode")

    param = req.param
    value = req.value
    converted_value: str | int | float

    if param == "temperature":
        try:
            converted_value = float(value)
        except (ValueError, TypeError):
            raise HTTPException(400, "Temperature must be a number")
        min_temp = ac_controller.config.min_setpoint
        max_temp = ac_controller.config.max_setpoint
        if converted_value < min_temp or converted_value > max_temp:
            raise HTTPException(
                400, f"Temperature must be between {min_temp} and {max_temp}"
            )
    elif param == "fan_speed":
        try:
            converted_value = int(value)
        except (ValueError, TypeError):
            raise HTTPException(400, "Fan speed must be an integer")
        if converted_value < 0 or converted_value > 3:
            raise HTTPException(400, "Fan speed must be between 0 and 3")
    elif param == "mode":
        if str(value) not in ("cool", "heat"):
            raise HTTPException(400, "Mode must be 'cool' or 'heat'")
        converted_value = str(value)
    else:
        # Unreachable due to Pydantic validation, but explicit for safety
        raise HTTPException(400, f"Invalid parameter: {param}")
    ac_controller.update_manual_param(param, converted_value)
    manual_params = state.manual_params
    mode = converted_value if param == "mode" else manual_params.mode
    fan_speed = converted_value if param == "fan_speed" else manual_params.fan_speed
    temperature = (
        converted_value if param == "temperature" else manual_params.temperature
    )
    # Use thread-safe method to avoid race with control loop
    success = ac_controller.set_temperature_safe(
        temperature,
        power=True,
        mode=mode,
        fan_speed=fan_speed,
    )
    _log_command(
        "manual_param",
        {"param": param, "value": converted_value},
        success,
        None if success else "MELCloud set_temperature failed",
    )
    if success and subscription_manager is not None:
        subscription_manager.force_update("melcloud")
    return {
        "status": "ok" if success else "error",
        "applied": {"mode": mode, "fan_speed": fan_speed, "temperature": temperature},
    }


@app.get("/api/ac/real", tags=["AC Control"])
def get_ac_real() -> dict[str, object]:
    """Get real AC state from MELCloud.

    Returns:
        Dictionary with current AC state including:
        - power: Whether AC is on/off
        - mode: Current operation mode (HEAT/COOL/DRY/FAN/AUTO)
        - fan_speed: Current fan speed setting
        - set_temp: Target temperature
        - room_temp: Current room temperature reading

    Note:
        Returns None values if MELCloud is unreachable or returns an error.
    """
    try:
        state = ac_controller.melcloud.get_device_state(
            ac_controller.config.device_id,
            ac_controller.config.building_id,
        )
        if state is None:
            logger.warning("MELCloud returned None for device state")
            return {
                "power": None,
                "mode": None,
                "fan_speed": None,
                "set_temp": None,
                "room_temp": None,
            }
        mode_names = MELCLOUD_MODE_NAMES
        fan_names = MELCLOUD_FAN_NAMES
        logger.debug(
            "MELCloud state fetched: power=%s, mode=%s, temp=%s",
            state.get("Power"),
            state.get("OperationMode"),
            state.get("SetTemperature"),
        )
        return {
            "power": state.get("Power", False),
            "mode": mode_names.get(state.get("OperationMode"), "?"),
            "fan_speed": fan_names.get(state.get("SetFanSpeed"), "—"),
            "set_temp": state.get("SetTemperature"),
            "room_temp": state.get("RoomTemperature"),
        }
    except httpx.TimeoutException:
        logger.warning("MELCloud request timed out")
        return {
            "power": None,
            "mode": None,
            "fan_speed": None,
            "set_temp": None,
            "room_temp": None,
        }
    except httpx.HTTPStatusError as e:
        logger.warning("MELCloud returned HTTP error: %s", e.response.status_code)
        return {
            "power": None,
            "mode": None,
            "fan_speed": None,
            "set_temp": None,
            "room_temp": None,
        }
    except httpx.RequestError as e:
        logger.warning("MELCloud request failed: %s", type(e).__name__)
        return {
            "power": None,
            "mode": None,
            "fan_speed": None,
            "set_temp": None,
            "room_temp": None,
        }


@app.get("/api/ac/outdoor", tags=["Environment"])
def get_outdoor() -> dict[str, object]:
    """Get outdoor temperature and air quality."""
    outdoor_data = subscription_manager.get_cached("outdoor", default={})
    if not outdoor_data:
        return {"temperature": None, "humidity": None, "timestamp": 0}
    cache_entry = subscription_manager.cache.get("outdoor")
    timestamp = cache_entry.timestamp if cache_entry else 0
    return {
        "temperature": outdoor_data.get("temperature"),
        "humidity": outdoor_data.get("humidity"),
        "aqi": outdoor_data.get("aqi"),
        "timestamp": timestamp,
    }


@app.get("/api/ac/errors", tags=["AC Control"])
def get_errors() -> dict[str, object]:
    """Get active errors."""
    if error_tracker is None:
        return {"errors": [], "has_errors": False}
    active = error_tracker.get_active()
    return {"errors": active, "has_errors": bool(active)}


@app.get("/api/ac/alerts", tags=["AC Control"])
def get_ac_alerts() -> dict[str, list[dict[str, object]]]:
    """Return current AC alerts for the unified alerts system."""
    alerts: list[dict[str, object]] = []
    if ac_controller is not None and ac_controller.current_state.sensor_alert:
        timeout = ac_controller.config.sensor_timeout
        alerts.append(
            {
                "source": "ac",
                "severity": "warning",
                "title": "Sensor sin datos",
                "title_en": "Sensor offline",
                "detail": f"Última lectura hace más de {timeout}s",
                "detail_en": f"Last reading over {timeout}s ago",
                "timestamp": datetime.now(timezone.utc).isoformat(),
            }
        )
    return {"alerts": alerts}


@app.get("/api/ac/energy/current", tags=["Energy"])
def get_energy_current() -> dict[str, object]:
    """Get current energy consumption (placeholder)."""
    return {
        "kwh": 0.0,
        "cost": 0.0,
        "last_update": time.time(),
        "note": "energy tracker not in ac-service",
    }


@app.get("/api/ac/energy/hourly", tags=["Energy"])
def get_energy_hourly() -> dict[str, dict[str, object]]:
    """Get hourly energy data (placeholder)."""
    return {"data": {}}


@app.get("/api/ac/energy/monthly", tags=["Energy"])
def get_energy_monthly() -> dict[str, dict[str, object]]:
    """Get monthly energy data (placeholder)."""
    return {"data": {}}


@app.get("/api/ac/subscriptions/stats", tags=["AC Control"])
def get_subscription_stats() -> dict[str, object]:
    """Get subscription manager stats."""
    if subscription_manager is None:
        return {"error": "not initialized"}
    return subscription_manager.get_stats()


@app.get("/api/ac/health/zigbee", tags=["Health"])
def get_zigbee_health() -> dict[str, object]:
    """Get Zigbee/MQTT health status."""
    mqtt_ok = mqtt_handler is not None and mqtt_handler.is_connected
    active: dict[str, object] = {}
    if mqtt_handler is not None:
        active = mqtt_handler.get_active_readings(max_age_seconds=7200)
    return {
        "online": mqtt_ok,
        "mqtt_connected": mqtt_ok,
        "active_sensors": len(active),
    }


# ── Static assets ─────────────────────────────────────────────────────────────

_static_dir = Path(__file__).parent / "static"
if _static_dir.exists():
    app.mount("/static/ac", StaticFiles(directory=str(_static_dir)), name="static")
