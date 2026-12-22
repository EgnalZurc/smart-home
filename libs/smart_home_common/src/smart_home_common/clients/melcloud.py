"""Client for the MELCloud API.

Works with both the real API and the POC mock.
The base URL is configured via the MELCLOUD_URL environment variable.
"""

import logging
import threading
import time

import httpx

logger = logging.getLogger(__name__)

AC_MODE_HEAT = 1
AC_MODE_DRY = 2
AC_MODE_COOL = 3
AC_MODE_FAN = 7
AC_MODE_AUTO = 8

MODE_MAP = {
    "heat": AC_MODE_HEAT,
    "dry": AC_MODE_DRY,
    "cool": AC_MODE_COOL,
    "fan": AC_MODE_FAN,
    "auto": AC_MODE_AUTO,
}


class MelCloudClient:
    """HTTP client for the MELCloud API.

    The MELCloud ``ContextKey`` expires after a while (observed after several
    weeks). The client therefore keeps the account credentials in memory and
    transparently re-authenticates once when an API request returns 401.
    Failed login attempts are rate-limited to avoid hammering the API.
    """

    DEFAULT_LOGIN_COOLDOWN = 60.0

    def __init__(
        self,
        base_url: str,
        email: str,
        password: str,
        building_id: int = 0,
        timeout: float = 30.0,
        app_version: str = "1.32.1.0",
        login_cooldown: float = DEFAULT_LOGIN_COOLDOWN,
    ):
        # Normalize: if the URL already includes the base path, use it as is.
        # Otherwise, add it.
        base = base_url.rstrip("/")
        if base.endswith("/Mitsubishi.Wifi.Client"):
            self.base_url = base
        else:
            self.base_url = f"{base}/Mitsubishi.Wifi.Client"
        self.email = email
        # Retained in memory so an expired session can be renewed automatically.
        self.password = password
        self._building_id = building_id
        self._timeout = timeout
        self._app_version = app_version
        self._login_cooldown = login_cooldown
        self._auth_lock = threading.Lock()
        self._last_failed_login: float | None = None
        self.context_key: str | None = None
        self.client = httpx.Client(timeout=timeout)

    def _headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if self.context_key:
            headers["X-MitsContextKey"] = self.context_key
        return headers

    def login(self) -> bool:
        """Authenticate and get ContextKey."""
        with self._auth_lock:
            return self._login_locked()

    def _login_locked(self) -> bool:
        """Perform the login request. Caller must hold ``_auth_lock``."""
        self.context_key = None
        try:
            resp = self.client.post(
                f"{self.base_url}/Login/ClientLogin",
                json={
                    "Email": self.email,
                    "Password": self.password,
                    "Language": 0,
                    "AppVersion": self._app_version,
                    "Persist": True,
                    "CaptchaResponse": None,
                },
                headers=self._headers(),
            )
            resp.raise_for_status()
            data = resp.json()

            if data.get("ErrorId"):
                logger.error("Login failed: %s", data.get("ErrorMessage"))
                self._last_failed_login = time.monotonic()
                return False

            context_key = data.get("LoginData", {}).get("ContextKey")
            if not context_key:
                logger.error("Login OK but no ContextKey")
                self._last_failed_login = time.monotonic()
                return False

            self.context_key = context_key
            self._last_failed_login = None
            logger.info("Successful login to MELCloud")
            return True

        except httpx.HTTPError as e:
            self._last_failed_login = time.monotonic()
            logger.error("HTTP error on login: %s", e)
            return False

    def _ensure_authenticated(self) -> bool:
        """Login on demand if there is no active session (rate-limited)."""
        if self.context_key:
            return True
        with self._auth_lock:
            if self.context_key:
                return True
            if (
                self._last_failed_login is not None
                and time.monotonic() - self._last_failed_login < self._login_cooldown
            ):
                return False
            return self._login_locked()

    def _renew_session(self, stale_key: str | None) -> bool:
        """Obtain a new ContextKey after a 401 without duplicate logins."""
        with self._auth_lock:
            # Another thread may already have refreshed the session.
            if self.context_key is not None and self.context_key != stale_key:
                return True
            if (
                self._last_failed_login is not None
                and time.monotonic() - self._last_failed_login < self._login_cooldown
            ):
                return False
            return self._login_locked()

    def _send_authenticated(self, method: str, url: str, **kwargs: object) -> httpx.Response | None:
        """Send an authenticated request, re-logging in once on HTTP 401."""
        if not self._ensure_authenticated():
            logger.error("MELCloud request skipped: not authenticated")
            return None

        send = self.client.get if method.upper() == "GET" else self.client.post
        key_before = self.context_key
        try:
            resp = send(url, headers=self._headers(), **kwargs)
            if resp.status_code == 401:
                logger.warning("MELCloud session expired (401) — re-authenticating")
                if not self._renew_session(key_before):
                    return None
                resp = send(url, headers=self._headers(), **kwargs)
            resp.raise_for_status()
            return resp
        except httpx.HTTPError as e:
            logger.error("MELCloud request failed (%s %s): %s", method, url, e)
            return None

    def get_device_state(self, device_id: int, building_id: int) -> dict | None:
        """Gets complete AC state (raw dict from API)."""
        resp = self._send_authenticated(
            "GET",
            f"{self.base_url}/Device/Get",
            params={"id": device_id, "buildingID": building_id},
        )
        if resp is None:
            return None
        return resp.json()

    def set_temperature(
        self,
        device_id: int,
        setpoint: float,
        power: bool = True,
        mode: str = "cool",
        fan_speed: int = 0,
        building_id: int | None = None,
    ) -> bool:
        """Configures the AC.

        Method: GET complete state → modify fields → POST complete state.
        The MELCloud API requires sending the entire device state,
        not just the fields to modify.

        Args:
            device_id: Device ID in MELCloud.
            setpoint: Target temperature (16-31°C).
            power: Turn on/off.
            mode: "cool", "heat", "auto", "dry", "fan".
            fan_speed: 0=auto, 1-5=manual.
            building_id: Building ID (needed for previous GET).
        """
        setpoint = max(16.0, min(31.0, setpoint))
        operation_mode = MODE_MAP.get(mode, AC_MODE_COOL)

        # 1. Get current complete state
        state = self.get_device_state(device_id, building_id or self._building_id)
        if state is None:
            logger.error("Could not get current state for SetAta")
            return False

        # 2. Modify necessary fields
        state["Power"] = power
        state["OperationMode"] = operation_mode
        state["SetTemperature"] = setpoint
        state["SetFanSpeed"] = fan_speed
        state["EffectiveFlags"] = 0x1F  # Power + Mode + Temp + Fan + Vane
        state["HasPendingCommand"] = True

        # 3. Send modified complete state
        resp = self._send_authenticated(
            "POST",
            f"{self.base_url}/Device/SetAta",
            json=state,
        )
        if resp is None:
            return False
        data = resp.json()

        # Verify it was applied
        applied_temp = data.get("SetTemperature")
        if applied_temp != setpoint:
            logger.warning(
                "SetAta responded with SetTemp=%.1f (expected %.1f). May be temporarily offline.",
                applied_temp or 0,
                setpoint,
            )

        logger.info(
            "AC configured: power=%s, mode=%s, setpoint=%.1f°C, fan=%d",
            power,
            mode,
            setpoint,
            fan_speed,
        )
        return True

    def close(self):
        """Closes the HTTP client."""
        self.client.close()
