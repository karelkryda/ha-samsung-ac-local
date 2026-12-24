"""
Samsung AC local CoAP client.

Provides a blocking, thread-safe client for Samsung OCF air conditioners over
either DTLS/UDP or TLS/TCP (see ``transport.py``), with CBOR CoAP payloads.

The integration calls all public methods via ``hass.async_add_executor_job``
since the underlying I/O is synchronous.
"""

import contextlib
import threading
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

from .const import (
    COAP_GET,
    COAP_NOT_FOUND,
    COAP_POST,
    FAN_INDEX_TO_MODE,
    FAN_MODE_TO_INDEX,
    HVAC_MODE_WIND,
    LIGHT_OPTION,
    LOGGER,
    SAMSUNG_PREFIX,
    AirPurifyMode,
    AutoCleanAction,
    AutoCleanSetting,
    BeepVolume,
    ConvenientMode,
    FanMode,
    FreezeWashAction,
    HvacMode,
    LightMode,
    Oscillation,
    Power,
    Resource,
    SwingMode,
    TemperatureUnit,
    TransportMode,
)
from .transport import (
    AutoTransport,
    CoapTransport,
    SamsungACConnectionError,
    SamsungACRequestError,
    create_transport,
)

# The Light mode option is inverted relative to the panel state
_LIGHT_OPTION_INVERSE: dict[LightMode, LightMode] = {
    LightMode.ON: LightMode.OFF,
    LightMode.OFF: LightMode.ON,
}

# Swing mode -> (vertical, horizontal) state in wind/oscillation/vs/0
_SWING_TO_OSCILLATION: dict[SwingMode, tuple[Oscillation, Oscillation]] = {
    SwingMode.FIX: (Oscillation.FIX, Oscillation.FIX),
    SwingMode.VERTICAL: (Oscillation.SWING, Oscillation.FIX),
    SwingMode.HORIZONTAL: (Oscillation.FIX, Oscillation.SWING),
    SwingMode.ALL: (Oscillation.SWING, Oscillation.SWING),
}
_OSCILLATION_TO_SWING: dict[tuple[Oscillation, Oscillation], SwingMode] = {
    v: k for k, v in _SWING_TO_OSCILLATION.items()
}


@dataclass
class ACStatus:
    """
    Complete AC state snapshot.

    Populated by ``SamsungACClient.get_status`` from multiple CoAP resource
    queries. Fields are None when the corresponding resource could not be read.
    """

    power: Power | None = None
    hvac_mode: HvacMode | None = None
    current_temperature: float | None = None
    target_temperature: float | None = None
    fan_mode: FanMode | None = None
    swing_mode: SwingMode | None = None
    humidity: int | None = None
    light: LightMode | None = None
    convenient_mode: ConvenientMode | None = None
    beep: BeepVolume | None = None
    air_purify: AirPurifyMode | None = None
    auto_clean_setting: AutoCleanSetting | None = None
    auto_clean_active: bool | None = None
    auto_clean_progress: int | None = None
    freeze_wash_active: bool | None = None
    freeze_wash_progress: int | None = None
    filter_usage_hours: int | None = None
    filter_capacity_hours: int | None = None
    filter_status: str | None = None
    power_w: int | None = None
    energy_kwh: float | None = None
    supported_modes: list[HvacMode] = field(default_factory=list)
    supported_swing: list[SwingMode] = field(default_factory=list)
    supported_convenient: list[ConvenientMode] = field(default_factory=list)

    # Extracted from mode options array
    outdoor_temperature: float | None = None
    outdoor_connected: bool | None = None
    duration_on_minutes: int | None = None
    sleep_timer_minutes: int | None = None
    ai_temperature: float | None = None
    operation_count: int | None = None
    temperature_min: float | None = None
    temperature_max: float | None = None
    temperature_step: float | None = None

    # From the OCF units field
    temperature_unit: TemperatureUnit | None = None

    # Diagnostics
    rssi: int | None = None

    # Alarms
    alarms: list[dict] = field(default_factory=list)

    # AI sleep
    ai_sleep_active: bool | None = None
    ai_sleep_elapsed_minutes: int | None = None

    # Mute once (single-beep suppression)
    mute_once: bool | None = None

    # Cloud connection status (should be False if firewall is blocking)
    cloud_connected: bool | None = None


@dataclass
class DeviceInfo:
    """
    Static device information fetched once at integration setup.

    Does not change during runtime - firmware version, model, capabilities.
    """

    firmware_version: str | None = None
    firmware_update_available: bool | None = None
    model_id: str | None = None
    os_version: str | None = None
    one_ui_version: str | None = None
    mac_wifi: str | None = None
    mac_ble: str | None = None
    capabilities: list[str] = field(default_factory=list)


class SamsungACClient:
    """
    CoAP client for Samsung OCF air conditioners.

    Maintains a persistent secure connection (DTLS/UDP or TLS/TCP, chosen by
    ``transport``) for fast command execution after the initial handshake.
    Automatically reconnects on connection loss.

    All public methods are blocking and thread-safe.
    """

    def __init__(
        self,
        host: str,
        cert_pem: str,
        key_pem: str,
        transport: TransportMode = TransportMode.AUTO,
        port: int | None = None,
    ) -> None:
        """
        Initialize the client.

        Args:
            host: AC IP address on the local network.
            cert_pem: Client certificate in PEM format.
            key_pem: Client EC private key in PEM format (no passphrase).
            transport: Which secure transport to use (auto/dtls/tcp).
            port: Explicit port, or None to use the default / discover.

        """
        self._host = host
        self._transport: CoapTransport = create_transport(
            host, cert_pem, key_pem, transport, port
        )
        self._lock = threading.Lock()

        # Whether the AC names fan-only mode Wind, read from supportedModes
        self._fan_only_is_wind = False

        # Whether the AC carries the display light in the mode options
        self._light_in_mode_options = False

        # Whether the AC swings through wind/oscillation/vs/0
        self._swing_in_oscillation = False

        # Whether the AC has no temperature/current/0 and keeps temperatures
        # only in temperatures/vs/0
        self._temperature_in_items = False

    @property
    def host(self) -> str:
        """Return the AC host address."""
        return self._host

    @property
    def connected(self) -> bool:
        """Return True if the secure connection is active."""
        return self._transport.connected

    @property
    def port(self) -> int | None:
        """Return the resolved port (available after connect)."""
        return self._transport.port

    @property
    def resolved_transport(self) -> TransportMode:
        """The concrete transport in use (resolves ``auto`` after connect)."""
        transport = self._transport
        if isinstance(transport, AutoTransport) and transport.resolved_mode:
            return transport.resolved_mode
        return transport.mode

    def connect(self) -> None:
        """
        Establish the secure connection.

        Raises:
            SamsungACConnectionError: If the handshake fails or times out.

        """
        with self._lock:
            self._transport.connect()

    def disconnect(self) -> None:
        """Close the secure connection gracefully."""
        with self._lock:
            self._transport.close()

    def get_status(self) -> ACStatus:
        """
        Fetch the complete AC state.

        Queries all relevant CoAP resources and returns a populated ACStatus.
        Individual fields will be None if the corresponding request failed.

        Returns:
            ACStatus dataclass with current AC state.

        """
        status = ACStatus()
        self._poll_power(status)
        self._poll_mode(status)
        self._poll_temperatures(status)
        self._poll_fan(status)
        self._poll_swing(status)
        self._poll_humidity(status)
        self._poll_convenient(status)
        self._poll_light(status)
        self._poll_air_purify(status)
        self._poll_auto_clean(status)
        self._poll_filter(status)
        self._poll_energy(status)
        self._poll_rssi(status)
        self._poll_alarms(status)
        self._poll_ai_sleep(status)
        self._poll_mute_once(status)
        self._poll_cloud_connected(status)

        return status

    def get_device_info(self) -> DeviceInfo:
        """
        Fetch static device information.

        Should be called once during integration setup. Returns firmware
        version, model info, and device capabilities.

        Returns:
            DeviceInfo dataclass with device metadata.

        """
        info = DeviceInfo()

        data = self._get(Resource.OTN_INFO)
        if data:
            sw_info = data.get("swVersionInfo")
            if isinstance(sw_info, dict):
                info.os_version = sw_info.get("osVersion")
                info.one_ui_version = sw_info.get("oneUiVersion")

            otn_list = data.get("otnList")
            if isinstance(otn_list, list) and otn_list:
                first = otn_list[0]
                if isinstance(first, dict):
                    info.model_id = first.get("modelId")
                    versions = first.get("versions")
                    if isinstance(versions, list) and versions:
                        info.firmware_version = versions[0]

            update = data.get("x.com.samsung.da.newVersionAvailable")
            if update is not None:
                info.firmware_update_available = update is True or update == "true"

        data = self._get(Resource.CONFIGURATION)
        if data:
            caps = _samsung_val(data, "airconOptionList")
            if isinstance(caps, list):
                info.capabilities = caps

        data = self._get(Resource.WIRELESS_INFO)
        if data:
            info.mac_wifi = data.get("macaddressWiFi")
            info.mac_ble = data.get("macaddressBLE")

        return info

    # --- Setters ---
    def set_power(self, power: Power) -> bool:
        """
        Turn the AC on or off.

        Args:
            power: Desired power state.

        Returns:
            True if the AC accepted the command.

        """
        return self._post(Resource.POWER, {f"{SAMSUNG_PREFIX}power": power.value})

    def set_hvac_mode(self, mode: HvacMode) -> bool:
        """
        Set the HVAC operating mode.

        Args:
            mode: One of Auto, Cool, Dry, Fan, Heat. Fan is sent as Wind when
                the AC names fan-only mode Wind.

        Returns:
            True if the AC accepted the command.

        """
        value = (
            HVAC_MODE_WIND
            if mode == HvacMode.FAN and self._fan_only_is_wind
            else mode.value
        )
        return self._post(Resource.MODE, {f"{SAMSUNG_PREFIX}modes": [value]})

    def set_target_temperature(self, temp: float) -> bool:
        """
        Set the target temperature.

        Args:
            temp: Temperature in the unit the AC reports, within its range.

        Returns:
            True if the AC accepted the command.

        """
        if self._temperature_in_items:
            item = {
                f"{SAMSUNG_PREFIX}id": "0",
                f"{SAMSUNG_PREFIX}desired": str(float(temp)),
            }
            return self._post(Resource.TEMPERATURES, {f"{SAMSUNG_PREFIX}items": [item]})

        return self._post(Resource.TEMPERATURE_DESIRED, {"temperature": temp})

    def set_fan_mode(self, mode: FanMode) -> bool:
        """
        Set the fan speed.

        Args:
            mode: Desired fan speed.

        Returns:
            True if the AC accepted the command.

        """
        return self._post(
            Resource.WIND_STRENGTH,
            {f"{SAMSUNG_PREFIX}modes": str(FAN_MODE_TO_INDEX[mode])},
        )

    def set_swing_mode(self, mode: SwingMode) -> bool:
        """
        Set the air swing direction.

        Args:
            mode: Desired swing mode.

        Returns:
            True if the AC accepted the command.

        """
        if self._swing_in_oscillation:
            vertical, horizontal = _SWING_TO_OSCILLATION[mode]
            return self._post(
                Resource.WIND_OSCILLATION,
                {"vertical": vertical.value, "horizontal": horizontal.value},
            )

        return self._post(
            Resource.WIND_DIRECTION,
            {f"{SAMSUNG_PREFIX}modes": mode.value},
        )

    def set_convenient_mode(self, mode: ConvenientMode) -> bool:
        """
        Set the convenient (comfort/preset) mode.

        Includes WindFree, Sleep, Quiet, Smart, Speed, DryComfort.

        Args:
            mode: Desired convenient mode.

        Returns:
            True if the AC accepted the command.

        """
        return self._post(Resource.CONVENIENT, {f"{SAMSUNG_PREFIX}modes": mode.value})

    def set_beep(self, volume: BeepVolume) -> bool:
        """
        Set the beep volume.

        Args:
            volume: Desired beep setting.

        Returns:
            True if the AC accepted the command.

        """
        return self._post(Resource.MODE, {f"{SAMSUNG_PREFIX}options": [volume.value]})

    def set_light(self, mode: LightMode) -> bool:
        """
        Set the display panel light.

        On firmwares that carry the light in the mode options, the inverted
        Light option is written alone, the same way set_beep writes Volume.

        Args:
            mode: On or Off.

        Returns:
            True if the AC accepted the command.

        """
        if self._light_in_mode_options:
            option = f"{LIGHT_OPTION}_{_LIGHT_OPTION_INVERSE[mode]}"
            return self._post(Resource.MODE, {f"{SAMSUNG_PREFIX}options": [option]})

        return self._post(Resource.LIGHT, {"mode": mode.value})

    def set_auto_clean(self, setting: AutoCleanSetting) -> bool:
        """
        Enable or disable auto-clean.

        Args:
            setting: Desired auto-clean setting.

        Returns:
            True if the AC accepted the command.

        """
        return self._post(
            Resource.AUTO_CLEAN, {f"{SAMSUNG_PREFIX}settingStatus": setting.value}
        )

    def set_auto_clean_action(self, action: AutoCleanAction) -> bool:
        """
        Start or stop an auto-clean cycle immediately.

        Args:
            action: Start or Stop.

        Returns:
            True if the AC accepted the command.

        """
        return self._post(
            Resource.AUTO_CLEAN, {f"{SAMSUNG_PREFIX}status": action.value}
        )

    def set_freeze_wash_action(self, action: FreezeWashAction) -> bool:
        """
        Start or stop a freeze wash cycle immediately.

        Args:
            action: Start or Stop.

        Returns:
            True if the AC accepted the command.

        """
        return self._post(
            Resource.MODE,
            {f"{SAMSUNG_PREFIX}options": [f"SmartCoolClean_{action.value}"]},
        )

    def set_air_purify(self, mode: AirPurifyMode) -> bool:
        """
        Set the air purify (ionizer) mode.

        Args:
            mode: On or Off.

        Returns:
            True if the AC accepted the command.

        """
        return self._post(Resource.AIR_PURIFY, {f"{SAMSUNG_PREFIX}modes": mode.value})

    # --- Raw CoAP access ---
    def coap_get(self, path: str) -> tuple[str | None, dict | None]:
        """
        Send a raw CoAP GET request.

        Args:
            path: Resource path without leading slash.

        Returns:
            Tuple of (response code like "2.05", decoded CBOR payload or None).

        """
        with self._lock:
            return self._request_locked(COAP_GET, path)

    def coap_post(self, path: str, payload: dict) -> tuple[str | None, dict | None]:
        """
        Send a raw CoAP POST request.

        Args:
            path: Resource path without leading slash.
            payload: Dictionary to CBOR-encode as the request body.

        Returns:
            Tuple of (response code like "2.04", decoded CBOR payload or None).

        """
        with self._lock:
            return self._request_locked(COAP_POST, path, payload)

    # --- CoAP request (private, caller must hold lock) ---
    def _ensure_connected(self) -> None:
        """Connect the transport if the secure channel is down."""
        if not self._transport.connected:
            self._transport.connect()

    def _request_locked(
        self,
        method: int,
        path: str,
        payload: dict | None = None,
    ) -> tuple[str | None, dict | None]:
        """
        Send a CoAP request and return the response.

        Reconnects once on any transport failure before giving up.
        """
        for attempt in range(2):
            try:
                self._ensure_connected()
                return self._transport.roundtrip(method, path, payload)
            except Exception as err:  # noqa: BLE001
                self._transport.close()
                if attempt == 0:
                    LOGGER.debug(
                        "Request to %s failed (%s); reconnecting", path, err
                    )
                    continue
                msg = f"Request to {path} failed: {err}"
                raise SamsungACRequestError(msg) from err

        return None, None

    # --- Convenience wrappers (private) ---
    def _get(self, resource: Resource) -> dict | None:
        """GET a resource, returning the parsed payload or None."""
        _, data = self._get_response(resource)
        return data

    def _get_response(self, resource: Resource) -> tuple[str | None, dict | None]:
        """
        GET a resource, returning the response code and the parsed payload.

        The code is None when the request failed. The payload is None unless
        the code is 2.xx and the body is a dict.
        """
        with self._lock:
            try:
                code, data = self._request_locked(COAP_GET, resource.value)
            except (SamsungACConnectionError, SamsungACRequestError) as err:
                LOGGER.warning("GET %s failed: %s", resource.value, err)
                return None, None

        if code and code.startswith("2."):
            if isinstance(data, dict):
                return code, data

            LOGGER.debug(
                "GET %s returned non-dict payload: %s", resource.value, type(data)
            )
            return code, None

        LOGGER.debug("GET %s returned %s", resource.value, code)
        return code, None

    def _post(self, resource: Resource, payload: dict) -> bool:
        """POST to a resource, returning True if the AC accepted the command."""
        with self._lock:
            try:
                code, data = self._request_locked(COAP_POST, resource.value, payload)
            except (SamsungACConnectionError, SamsungACRequestError) as err:
                LOGGER.error("POST %s failed: %s", resource.value, err)
                return False

        if code != "2.04":
            LOGGER.warning("POST %s returned code %s", resource.value, code)
            return False

        response = data.get("controlResponse") if isinstance(data, dict) else None
        if not response:
            # Some firmwares answer a successful write without controlResponse
            # and echo the written keys instead. The values can still be the
            # old ones because the unit applies the write a few seconds later.
            written = {_bare_key(key) for key in payload}
            if isinstance(data, dict) and written & {_bare_key(key) for key in data}:
                return True

            LOGGER.warning("POST %s: no controlResponse in reply", resource.value)
            return False

        accepted = (
            response.get("result") is True or response.get("errorCode") == "unchanged"
        )
        if not accepted:
            LOGGER.warning("POST %s rejected: %s", resource.value, response)

        return accepted

    # --- Status polling helpers (private) ---
    def _poll_power(self, status: ACStatus) -> None:
        data = self._get(Resource.POWER)
        if data:
            status.power = _parse_enum(Power, _samsung_val(data, "power"))
            status.operation_count = _to_int(data.get("operationNumber"))

    def _poll_mode(self, status: ACStatus) -> None:
        data = self._get(Resource.MODE)
        if not data:
            return

        # Some firmwares omit workingMode and report the mode only in a
        # one-element modes list
        mode = _parse_hvac_mode(data.get("workingMode"))
        if mode is None:
            modes = _samsung_val(data, "modes")
            if isinstance(modes, list) and modes:
                mode = _parse_hvac_mode(modes[0])

        status.hvac_mode = mode
        status.beep = _parse_beep(data)

        supported = _samsung_val(data, "supportedModes")
        if isinstance(supported, list):
            self._fan_only_is_wind = (
                HVAC_MODE_WIND in supported and HvacMode.FAN not in supported
            )
            status.supported_modes = _parse_hvac_mode_list(supported)

        # Parse options array for embedded values
        options = _samsung_val(data, "options")
        if isinstance(options, list):
            _parse_mode_options(status, options)
            self._light_in_mode_options = _has_mode_option(options, LIGHT_OPTION)

    def _poll_temperatures(self, status: ACStatus) -> None:
        # Some firmwares answer 4.04 here and keep the current and desired
        # temperatures only in temperatures/vs/0
        code, data = self._get_response(Resource.TEMPERATURE_CURRENT)
        if code == COAP_NOT_FOUND:
            self._temperature_in_items = True
        elif code is not None and code.startswith("2."):
            self._temperature_in_items = False

        if data:
            status.current_temperature = _to_float(data.get("temperature"))
            units = data.get("units")
            if isinstance(units, str):
                status.temperature_unit = _parse_enum(TemperatureUnit, units.upper())

            temp_range = data.get("range")
            if isinstance(temp_range, list):
                range_min, range_max, *_ = *temp_range, None, None
                status.temperature_min = _to_float(range_min)
                status.temperature_max = _to_float(range_max)

        data = self._get(Resource.TEMPERATURES)
        if data:
            items = _samsung_val(data, "items")
            if isinstance(items, list) and items:
                item = items[0]
                if self._temperature_in_items:
                    status.current_temperature = _to_float(
                        _samsung_val(item, "current")
                    )

                status.target_temperature = _to_float(_samsung_val(item, "desired"))

                if status.temperature_min is None:
                    status.temperature_min = _to_float(_samsung_val(item, "minimum"))

                if status.temperature_max is None:
                    status.temperature_max = _to_float(_samsung_val(item, "maximum"))

                status.temperature_step = _to_float(_samsung_val(item, "increment"))

    def _poll_fan(self, status: ACStatus) -> None:
        data = self._get(Resource.WIND_STRENGTH)
        if not data:
            return

        idx = _to_int(_samsung_val(data, "modes"))
        if idx is not None:
            status.fan_mode = FAN_INDEX_TO_MODE.get(idx)

    def _poll_swing(self, status: ACStatus) -> None:
        data = self._get(Resource.WIND_DIRECTION)
        if not data:
            return

        # Some firmwares report no current mode here and swing through
        # wind/oscillation/vs/0 instead
        mode = _samsung_val(data, "modes")
        if mode is None:
            oscillation = self._get(Resource.WIND_OSCILLATION)
            swing = _parse_oscillation(oscillation)
            if swing is not None:
                self._swing_in_oscillation = True
        else:
            self._swing_in_oscillation = False
            swing = _parse_enum(SwingMode, mode)

        status.swing_mode = swing
        status.supported_swing = _parse_enum_list(
            SwingMode, _samsung_val(data, "supportedModes")
        )

    def _poll_humidity(self, status: ACStatus) -> None:
        data = self._get(Resource.HUMIDITY)
        if data:
            val = _samsung_val(data, "fivepercentHumidity")
            if val is not None:
                status.humidity = int(val)

    def _poll_light(self, status: ACStatus) -> None:
        # /light/vs/0 is a stub on firmwares that carry the light in the mode
        # options, which _poll_mode has already parsed
        if self._light_in_mode_options:
            return

        data = self._get(Resource.LIGHT)
        if data:
            status.light = _parse_enum(LightMode, data.get("mode"))

    def _poll_convenient(self, status: ACStatus) -> None:
        data = self._get(Resource.CONVENIENT)
        if data:
            status.convenient_mode = _parse_enum(
                ConvenientMode, _samsung_val(data, "modes")
            )
            status.supported_convenient = _parse_enum_list(
                ConvenientMode, _samsung_val(data, "supportedModes")
            )

    def _poll_auto_clean(self, status: ACStatus) -> None:
        data = self._get(Resource.AUTO_CLEAN)
        if not data:
            return

        status.auto_clean_setting = _parse_enum(
            AutoCleanSetting, _samsung_val(data, "settingStatus")
        )
        action = _samsung_val(data, "status")
        status.auto_clean_active = action == AutoCleanAction.START
        status.auto_clean_progress = _to_int(_samsung_val(data, "progress"))

    def _poll_filter(self, status: ACStatus) -> None:
        data = self._get(Resource.FILTER)
        if data:
            status.filter_usage_hours = _to_int(_samsung_val(data, "filterUsage"))
            status.filter_capacity_hours = _to_int(_samsung_val(data, "filterCapacity"))
            status.filter_status = _samsung_val(data, "filterStatus")

    def _poll_energy(self, status: ACStatus) -> None:
        data = self._get(Resource.ENERGY)
        if data:
            status.power_w = _to_int(_samsung_val(data, "instantaneousPower"))
            wh = _to_int(_samsung_val(data, "cumulativePower"))
            status.energy_kwh = round(wh / 1000, 3) if wh is not None else None

    def _poll_air_purify(self, status: ACStatus) -> None:
        data = self._get(Resource.AIR_PURIFY)
        if data:
            status.air_purify = _parse_enum(AirPurifyMode, _samsung_val(data, "modes"))

    def _poll_rssi(self, status: ACStatus) -> None:
        data = self._get(Resource.RM_WIFI)
        if not data:
            return

        rssi_list = data.get("x.com.samsung.rm.rssi")
        if isinstance(rssi_list, list) and rssi_list:
            status.rssi = _to_int(rssi_list[0])

    def _poll_alarms(self, status: ACStatus) -> None:
        data = self._get(Resource.ALARMS)
        if not data:
            return

        items = _samsung_val(data, "items")
        if isinstance(items, list):
            status.alarms = [
                {
                    "code": _samsung_val(item, "code"),
                    "state": _samsung_val(item, "state"),
                    "time": _samsung_val(item, "triggeredTime"),
                }
                for item in items
                if isinstance(item, dict)
            ]

    def _poll_ai_sleep(self, status: ACStatus) -> None:
        data = self._get(Resource.AI_SLEEP)
        if not data:
            return

        elapsed = _to_int(_samsung_val(data, "elapsedTime"))
        status.ai_sleep_elapsed_minutes = elapsed
        status.ai_sleep_active = elapsed is not None and elapsed > 0

    def _poll_mute_once(self, status: ACStatus) -> None:
        data = self._get(Resource.MUTE_ONCE)
        if not data:
            return

        status.mute_once = data.get("muteonce") == "On"

    def _poll_cloud_connected(self, status: ACStatus) -> None:
        data = self._get(Resource.REMOTE_DATA_CONTROL)
        if not data:
            return

        conn_status = _samsung_val(data, "connectionStatus")
        status.cloud_connected = conn_status == "Connected"


# --- Module-level helpers ---
def _samsung_val(data: dict, key: str) -> Any:
    """Look up a value by bare key or Samsung-prefixed key."""
    return data.get(key, data.get(f"{SAMSUNG_PREFIX}{key}"))


def _bare_key(key: str) -> str:
    """Strip a leading Samsung prefix from a resource key."""
    return key.removeprefix(SAMSUNG_PREFIX)


def _to_int(value: Any) -> int | None:
    """Convert a value to int, handling strings. Returns None on failure."""
    if value is None:
        return None

    with contextlib.suppress(ValueError, TypeError):
        return int(value)

    return None


def _to_float(value: Any) -> float | None:
    """Convert a value to float, handling strings. Returns None on failure."""
    if value is None:
        return None

    with contextlib.suppress(ValueError, TypeError):
        return float(value)

    return None


def _parse_enum[T: StrEnum](enum_class: type[T], value: Any) -> T | None:
    """Safely convert a value to an enum member, returning None on mismatch."""
    if value is None:
        return None

    with contextlib.suppress(ValueError):
        return enum_class(value)

    return None


def _parse_enum_list[T: StrEnum](enum_class: type[T], values: Any) -> list[T]:
    """Convert a list of values to enum members, skipping invalid entries."""
    if not isinstance(values, list):
        return []

    result: list[T] = []
    for v in values:
        with contextlib.suppress(ValueError):
            result.append(enum_class(v))

    return result


def _parse_hvac_mode(value: Any) -> HvacMode | None:
    """Convert an HVAC mode value, reading the Wind alias as FAN."""
    if value == HVAC_MODE_WIND:
        return HvacMode.FAN

    return _parse_enum(HvacMode, value)


def _parse_hvac_mode_list(values: list) -> list[HvacMode]:
    """Convert supported HVAC modes, reading Wind as FAN without duplicates."""
    modes = (_parse_hvac_mode(v) for v in values)
    return list(dict.fromkeys(m for m in modes if m is not None))


def _parse_oscillation(data: dict | None) -> SwingMode | None:
    """Convert a wind/oscillation reply to a swing mode, None without a valid axis."""
    if not data:
        return None

    vertical = _parse_enum(Oscillation, data.get("vertical"))
    horizontal = _parse_enum(Oscillation, data.get("horizontal"))
    if vertical is None and horizontal is None:
        return None

    # An axis the reply leaves out does not swing
    return _OSCILLATION_TO_SWING[
        vertical or Oscillation.FIX, horizontal or Oscillation.FIX
    ]


def _parse_mode_options(status: ACStatus, options: list) -> None:
    """Extract structured values from the mode options string array."""
    for opt in options:
        if not isinstance(opt, str):
            continue

        key, sep, value = opt.rpartition("_")
        if not sep:
            continue

        if key == "OutdoorTemp" and (raw := _to_float(value)) is not None:
            # Samsung reports outdoor temp in Fahrenheit in the options array
            status.outdoor_temperature = round((raw - 32) * 5 / 9, 1)
        elif key == "OutdoorConnection":
            status.outdoor_connected = value == "Connected"
        elif key == "DurationOn":
            status.duration_on_minutes = _to_int(value)
        elif key == "Sleep":
            status.sleep_timer_minutes = _to_int(value)
        elif key == "AiTemp" and (raw := _to_float(value)) is not None:
            status.ai_temperature = raw / 10.0
        elif key == "SmartCoolClean":
            status.freeze_wash_active = value == FreezeWashAction.START
        elif key == "ProgressSmartClean":
            status.freeze_wash_progress = _to_int(value)
        elif key == LIGHT_OPTION and (light := _parse_enum(LightMode, value)):
            status.light = _LIGHT_OPTION_INVERSE[light]


def _has_mode_option(options: list, key: str) -> bool:
    """Return True if the mode options array has an option with the key."""
    return any(
        isinstance(opt, str) and opt.rpartition("_")[0] == key for opt in options
    )


def _parse_beep(data: dict) -> BeepVolume | None:
    """Extract beep volume from the mode resource options array."""
    options = _samsung_val(data, "options")
    if not isinstance(options, list):
        return None

    for opt in options:
        if isinstance(opt, str) and opt.startswith("Volume_"):
            with contextlib.suppress(ValueError):
                return BeepVolume(opt)

    return None
