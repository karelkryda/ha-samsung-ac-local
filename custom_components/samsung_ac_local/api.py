"""
Samsung AC local DTLS/CoAP client.

Provides a blocking, thread-safe DTLS client for Samsung OCF air conditioners.
Uses pyOpenSSL for DTLS transport and CBOR for CoAP payload encoding.

Runtime calls are serialized by ``AcSessionService`` on its single dedicated
worker thread (``config_flow`` only uses ``connect()`` during initial setup).
"""

import contextlib
import errno
import select
import socket
import struct
import threading
import time
from dataclasses import dataclass, field
from enum import StrEnum
from typing import TYPE_CHECKING, Any

import cbor2
from OpenSSL import SSL, crypto

from .const import (
    COAP_FORMAT_CBOR,
    COAP_GET,
    COAP_HEADER_LEN,
    COAP_NOT_FOUND,
    COAP_OPTION_EXT_THRESHOLD,
    COAP_OPTION_EXT_TWO_BYTE,
    COAP_PAYLOAD_MARKER,
    COAP_POST,
    COAP_TYPE_ACK,
    COAP_TYPE_RST,
    DTLS1_2_VERSION,
    DTLS_FALLBACK_PORTS,
    DTLS_PORT,
    FAN_INDEX_TO_MODE,
    FAN_MODE_TO_INDEX,
    HVAC_MODE_WIND,
    LIGHT_OPTION,
    LOGGER,
    MAX_DRAIN_PACKETS,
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
)

if TYPE_CHECKING:
    from collections.abc import Callable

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


# Error kinds used by the lifecycle service to distinguish physical causes
KIND_TIMEOUT = "timeout"
KIND_PORT_CLOSED = "port_closed"
KIND_NETWORK_UNREACHABLE = "network_unreachable"
KIND_SSL_PROTOCOL = "ssl_protocol"
KIND_CLOSED_BY_PEER = "closed_by_peer"
KIND_DISCONNECTED = "disconnected"
KIND_RESET = "reset"


def _classify_exception_kind(err: BaseException) -> str:
    """Map OS/SSL/pyOpenSSL SysCallError to a physical failure kind."""
    kind = KIND_DISCONNECTED
    eno = getattr(err, "errno", None)
    if eno is None and getattr(err, "args", ()) and isinstance(err.args[0], int):
        eno = err.args[0]
    msg = str(err).lower()

    if isinstance(err, (TimeoutError, socket.timeout)):
        kind = KIND_TIMEOUT
    elif isinstance(err, SSL.ZeroReturnError):
        kind = KIND_CLOSED_BY_PEER
    elif eno in (
        errno.EHOSTUNREACH,
        errno.ENETUNREACH,
        errno.ENETDOWN,
        errno.EHOSTDOWN,
    ):
        kind = KIND_NETWORK_UNREACHABLE
    elif eno == errno.ECONNREFUSED:
        kind = KIND_PORT_CLOSED
    elif any(
        token in msg
        for token in (
            "unexpected message",
            "wrong version",
            "bad record",
            "decrypt",
            "handshake failure",
            "sslv3",
        )
    ):
        kind = KIND_SSL_PROTOCOL
    return kind


class SamsungACConnectionError(Exception):
    """Raised when the DTLS connection cannot be established or is lost."""

    def __init__(self, message: str, kind: str = KIND_DISCONNECTED) -> None:
        """Initialize connection error with message and failure kind."""
        super().__init__(message)
        self.kind = kind


class SamsungACRequestError(Exception):
    """Raised when a CoAP request fails or receives no response."""

    def __init__(self, message: str, kind: str = KIND_TIMEOUT) -> None:
        """Initialize request error with message and failure kind."""
        super().__init__(message)
        self.kind = kind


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
    energy_wh: int | None = None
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
    DTLS/CoAP client for Samsung OCF air conditioners.

    Maintains a persistent DTLS connection for fast command execution
    (approximately 50ms per request after the initial 4-5s handshake).
    Automatically reconnects on connection loss.

    All public methods are blocking and thread-safe.
    """

    # DTLS handshake timeout (AC takes ~4-5s)
    _timeout: float = 8.0
    # Per-response deadline for CoAP replies (~50-100ms typical)
    _recv_timeout: float = 2.0
    # Timeout for write (POST) replies
    _post_timeout: float = 3.0

    def __init__(
        self,
        host: str,
        cert_pem: str,
        key_pem: str,
        port: int | None = None,
    ) -> None:
        """
        Initialize the client.

        Args:
            host: AC IP address on the local network.
            cert_pem: Client certificate in PEM format.
            key_pem: Client EC private key in PEM format (no passphrase).
            port: AC DTLS port, or None to auto-detect (49155 first,
                then fallback ports).

        """
        self._host = host
        self._port = port if port is not None else DTLS_PORT
        self._auto_port = port is None
        self._poll_aborted = False
        self.pacing_s = 0.0
        self.rx_counter = 0
        self.last_rtt_s: float | None = None
        self._cert_pem = cert_pem
        self._key_pem = key_pem

        self._conn: SSL.Connection | None = None
        self._sock: socket.socket | None = None
        self._connecting_sock: socket.socket | None = None
        self._close_epoch: int = 0
        self._mid: int = 0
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

    def configure_timeouts(self, coap_timeout: float, post_timeout: float) -> None:
        """
        Configure CoAP response deadlines applied to subsequent requests.

        Args:
            coap_timeout: Deadline in seconds for one GET response.
            post_timeout: Deadline in seconds for one POST response.

        """
        self._recv_timeout = coap_timeout
        self._post_timeout = post_timeout

    @property
    def host(self) -> str:
        """Return the AC host address."""
        return self._host

    @property
    def port(self) -> int:
        """Return the current or last successfully used DTLS port."""
        return self._port

    @property
    def connected(self) -> bool:
        """Return True if the DTLS connection is active."""
        return self._conn is not None

    def connect(self, timeout: float | None = None, port: int | None = None) -> None:
        """
        Establish one DTLS session (used by setup validation).

        Tries known port first (default 49155), then configured fallback ports
        once without any internal cooldown loop.

        Args:
            timeout: Optional per-port handshake deadline in seconds.
            port: Optional explicit port override.

        Raises:
            SamsungACConnectionError: If all candidate ports fail.

        """
        with self._lock:
            self.close_local()
            target_port = (
                port if port is not None else (None if self._auto_port else self._port)
            )
            if target_port is not None:
                candidates = [target_port]
            else:
                candidates = [
                    self._port,
                    *(p for p in DTLS_FALLBACK_PORTS if p != self._port),
                ]
            last_error: SamsungACConnectionError | None = None
            for cand in candidates:
                try:
                    self._connect_port_locked(cand, timeout=timeout)
                except SamsungACConnectionError as err:
                    last_error = err
                    continue
                self._auto_port = False
                return
            if last_error is not None:
                raise last_error
            msg = "No DTLS ports configured"
            raise SamsungACConnectionError(msg, kind=KIND_DISCONNECTED)

    def connect_once(self, port: int, timeout: float | None = None) -> None:
        """
        Perform exactly one DTLS handshake attempt on a specific port.

        No port fallback loop and no cooldown here: the lifecycle service
        owns backoff scheduling. Closes any previous socket locally first.

        Args:
            port: DTLS UDP port to connect to.
            timeout: Optional handshake deadline in seconds.

        Raises:
            SamsungACConnectionError: On handshake failure with physical kind.

        """
        self.close_local()
        self._connect_port_locked(port, timeout=timeout)
        self._auto_port = False

    def close_local(self) -> None:
        """
        Close the UDP socket immediately without TLS shutdown (close_notify).

        Safe to call from another thread to unblock a select()/recv() loop.

        """
        self._close_epoch += 1
        sock = self._sock
        csock = self._connecting_sock
        self._sock = None
        self._conn = None
        self._connecting_sock = None
        self._poll_aborted = True
        for s_to_close in (sock, csock):
            if s_to_close is not None:
                with contextlib.suppress(OSError):
                    s_to_close.close()

    def disconnect(self) -> None:
        """Close local socket immediately without TLS close_notify."""
        self.close_local()

    def poll_steps(self) -> list[tuple[str, Callable[[ACStatus], None]]]:
        """Return ordered list of (name, poller) steps for cooperative polling."""
        return [
            ("power", self._poll_power),
            ("mode", self._poll_mode),
            ("temperatures", self._poll_temperatures),
            ("fan", self._poll_fan),
            ("swing", self._poll_swing),
            ("humidity", self._poll_humidity),
            ("convenient", self._poll_convenient),
            ("light", self._poll_light),
            ("air_purify", self._poll_air_purify),
            ("auto_clean", self._poll_auto_clean),
            ("filter", self._poll_filter),
            ("energy", self._poll_energy),
            ("rssi", self._poll_rssi),
            ("alarms", self._poll_alarms),
            ("ai_sleep", self._poll_ai_sleep),
            ("mute_once", self._poll_mute_once),
            ("cloud_connected", self._poll_cloud_connected),
        ]

    def get_status(self, base: ACStatus | None = None) -> ACStatus:
        """
        Poll all resources once over the current session.

        Fields that do not answer keep their previous values from ``base``
        (when supplied). Never reconnects or drops the socket on its own.

        Args:
            base: Optional previous snapshot to carry over missing fields from.

        Returns:
            Updated ACStatus snapshot.

        """
        self._poll_aborted = False
        status = base if base is not None else ACStatus()
        for _name, step in self.poll_steps():
            step(status)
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

    # --- Connection management (private, caller must hold lock) ---
    def _connect_locked(self) -> None:
        """Compatibility wrapper calling single connect on current port."""
        self.connect_once(self._port, timeout=self._timeout)

    def _connect_port_locked(self, port: int, timeout: float | None = None) -> None:
        """Establish a DTLS connection to a specific port."""
        ctx = SSL.Context(SSL.DTLS_CLIENT_METHOD)
        ctx.use_certificate(
            crypto.load_certificate(crypto.FILETYPE_PEM, self._cert_pem.encode())
        )
        ctx.use_privatekey(
            crypto.load_privatekey(crypto.FILETYPE_PEM, self._key_pem.encode())
        )
        ctx.set_verify(SSL.VERIFY_NONE, _noop_verify)
        ctx.set_max_proto_version(DTLS1_2_VERSION)

        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.connect((self._host, port))
        except (OSError, SSL.Error, SSL.SysCallError) as err:
            self._close_sock(sock)
            kind = _classify_exception_kind(err)
            msg = f"DTLS UDP connect to {self._host}:{port} failed: {err}"
            raise SamsungACConnectionError(msg, kind=kind) from err

        self._connecting_sock = sock
        epoch = self._close_epoch
        try:
            conn = SSL.Connection(ctx, sock)
            conn.set_connect_state()
            t_start = time.monotonic()
            try:
                handshake_done = self._perform_handshake(
                    conn, sock, port, timeout, epoch
                )
            except SamsungACConnectionError:
                self._close_sock(sock)
                raise
            except (OSError, SSL.Error, SSL.SysCallError) as err:
                self._close_sock(sock)
                kind = _classify_exception_kind(err)
                msg = f"DTLS handshake IO to {self._host}:{port} failed: {err}"
                raise SamsungACConnectionError(msg, kind=kind) from err
        finally:
            if self._connecting_sock is sock:
                self._connecting_sock = None

        if self._close_epoch != epoch:
            self._close_sock(sock)
            msg = "DTLS handshake superseded by local close"
            raise SamsungACConnectionError(msg, kind=KIND_DISCONNECTED)

        if not handshake_done:
            self._close_sock(sock)
            msg = f"DTLS handshake to {self._host}:{port} timed out"
            raise SamsungACConnectionError(msg, kind=KIND_TIMEOUT)

        self._conn = conn
        self._sock = sock
        self._port = port
        self._poll_aborted = False
        LOGGER.debug(
            "DTLS connected to %s:%d in %.3fs",
            self._host,
            port,
            time.monotonic() - t_start,
        )

    @staticmethod
    def _close_sock(sock: socket.socket) -> None:
        """Close UDP socket locally suppressing OS errors."""
        with contextlib.suppress(OSError):
            sock.close()

    def _perform_handshake(
        self,
        conn: SSL.Connection,
        sock: socket.socket,
        port: int = DTLS_PORT,
        timeout: float | None = None,
        epoch: int | None = None,
    ) -> bool:
        """Run DTLS handshake with hard deadline, checking local close every 0.2s."""
        limit = self._timeout if timeout is None else timeout
        deadline = time.monotonic() + limit
        close_epoch = self._close_epoch if epoch is None else epoch
        with contextlib.suppress(OSError):
            sock.settimeout(0.2)
        while True:
            if self._close_epoch != close_epoch:
                msg = "DTLS handshake aborted by local close"
                raise SamsungACConnectionError(msg, kind=KIND_DISCONNECTED)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            try:
                conn.do_handshake()
            except SSL.WantReadError, SSL.WantWriteError:
                self._wait_handshake_io(sock, min(0.2, remaining), close_epoch)
                continue
            except TimeoutError:
                continue
            except (SSL.Error, SSL.SysCallError, OSError) as err:
                if self._close_epoch != close_epoch:
                    msg = "DTLS handshake aborted by local close"
                    raise SamsungACConnectionError(msg, kind=KIND_DISCONNECTED) from err
                kind = _classify_exception_kind(err)
                msg = f"DTLS handshake to {self._host}:{port} failed: {err}"
                raise SamsungACConnectionError(msg, kind=kind) from err
            else:
                if self._close_epoch != close_epoch:
                    msg = "DTLS handshake superseded by local close"
                    raise SamsungACConnectionError(msg, kind=KIND_DISCONNECTED)
                return True

    def _wait_handshake_io(
        self, sock: socket.socket, wait_s: float, close_epoch: int
    ) -> None:
        """Select on socket in short slices, aborting promptly on local close."""
        try:
            select.select([sock], [], [], wait_s)
        except (OSError, ValueError) as err:
            if self._close_epoch != close_epoch:
                msg = "DTLS handshake aborted by local close"
                raise SamsungACConnectionError(msg, kind=KIND_DISCONNECTED) from err
            kind = _classify_exception_kind(err)
            msg = f"DTLS select failed: {err}"
            raise SamsungACConnectionError(msg, kind=kind) from err

    def _disconnect_locked(self) -> None:
        """Close local socket immediately (no TLS shutdown)."""
        self.close_local()

    def _ensure_connected(self) -> None:
        """Raise if no active session exists (never connects implicitly)."""
        if self._conn is None:
            msg = "Session is not connected"
            raise SamsungACConnectionError(msg, kind=KIND_DISCONNECTED)

    @property
    def _active_conn(self) -> SSL.Connection:
        """Return the connection, raising if not connected."""
        conn = self._conn
        if conn is None:
            msg = "Not connected"
            raise SamsungACConnectionError(msg)

        return conn

    @property
    def _active_sock(self) -> socket.socket:
        """Return the socket, raising if not connected."""
        sock = self._sock
        if sock is None:
            msg = "Not connected"
            raise SamsungACConnectionError(msg)

        return sock

    # --- CoAP protocol (private) ---
    def _build_message(
        self,
        method: int,
        path: str,
        payload: dict | None = None,
    ) -> bytes:
        """Build a CoAP confirmable message with URI-Path options."""
        self._mid = (self._mid + 1) & 0xFFFF
        token = bytes([self._mid & 0xFF])
        # Ver=1, Type=CON, TKL=1
        msg = bytes([0x41, method]) + struct.pack("!H", self._mid) + token

        prev_option = 0
        for segment in path.split("/"):
            delta = 11 - prev_option
            prev_option = 11
            seg_len = len(segment)
            if seg_len < COAP_OPTION_EXT_THRESHOLD:
                msg += bytes([(delta << 4) | seg_len])
            else:
                msg += bytes([(delta << 4) | 13, seg_len - 13])

            msg += segment.encode()

        if payload is not None:
            delta = 12 - prev_option
            msg += bytes([(delta << 4) | 1, COAP_FORMAT_CBOR])
            msg += b"\xff" + cbor2.dumps(payload)

        return msg

    def _parse_response(self, data: bytes) -> tuple[str, dict | None]:
        """Extract the response code and optional CBOR payload."""
        code = f"{(data[1] >> 5) & 7}.{data[1] & 0x1F:02d}"
        payload = None
        payload_start = self._find_payload_offset(data)
        if payload_start is not None:
            raw = data[payload_start:]
            try:
                payload = cbor2.loads(raw)
            except (cbor2.CBORDecodeError, ValueError) as err:
                LOGGER.debug(
                    "Undecodable CBOR response (%s, raw=%s)", err, raw[:64].hex()
                )

            if payload is not None and not isinstance(payload, dict):
                LOGGER.debug(
                    "Non-dict CBOR response (type=%s, raw=%s)",
                    type(payload).__name__,
                    raw[:64].hex(),
                )

        return code, payload

    @staticmethod
    def _find_payload_offset(data: bytes) -> int | None:
        """
        Walk CoAP options to find the payload start position.

        Returns the byte offset of the payload (after the 0xFF marker),
        or None if there is no payload.
        """
        # Header (4 bytes) + token (TKL from header byte 0)
        tkl = data[0] & 0x0F
        pos = 4 + tkl
        while pos < len(data):
            # 0xFF marks the payload boundary
            if data[pos] == COAP_PAYLOAD_MARKER:
                return pos + 1

            # Parse option delta and length from first byte
            delta = (data[pos] >> 4) & 0x0F
            length = data[pos] & 0x0F
            pos += 1

            # Extended delta
            if delta == COAP_OPTION_EXT_THRESHOLD:
                delta = data[pos] + COAP_OPTION_EXT_THRESHOLD
                pos += 1
            elif delta == COAP_OPTION_EXT_TWO_BYTE:
                delta = int.from_bytes(data[pos : pos + 2]) + 269
                pos += 2

            # Extended length
            if length == COAP_OPTION_EXT_THRESHOLD:
                length = data[pos] + COAP_OPTION_EXT_THRESHOLD
                pos += 1
            elif length == COAP_OPTION_EXT_TWO_BYTE:
                length = int.from_bytes(data[pos : pos + 2]) + 269
                pos += 2

            # Skip option value
            pos += length

        return None

    def _request_locked(
        self,
        method: int,
        path: str,
        payload: dict | None = None,
        timeout: float | None = None,
    ) -> tuple[str | None, dict | None]:
        """
        Send one CoAP message and wait once for its matching response.

        Performs exactly ONE attempt over the existing session: never
        reconnects, never closes the socket on response timeout, and never
        loops through candidate ports. Session lifecycle belongs to
        ``AcSessionService``.

        Args:
            method: CoAP method (GET/POST).
            path: Resource path.
            payload: Optional CBOR payload.
            timeout: Optional response deadline in seconds.

        Returns:
            Tuple of response code and decoded dict.

        Raises:
            SamsungACConnectionError: On transport/session failure.
            SamsungACRequestError: On response timeout or CoAP reset.

        """
        self._ensure_connected()
        if self.pacing_s > 0:
            time.sleep(self.pacing_s)
        self._drain_socket()

        t_send = time.monotonic()
        msg = self._build_message(method, path, payload)
        expected_mid = self._mid
        expected_token = bytes([self._mid & 0xFF])
        try:
            self._active_conn.send(msg)
            code, data = self._receive_response(
                timeout=self._recv_timeout if timeout is None else timeout,
                expected_token=expected_token,
                expected_mid=expected_mid,
            )
        except SamsungACRequestError:
            raise
        except SamsungACConnectionError:
            raise
        except (OSError, SSL.Error, SSL.SysCallError) as err:
            msg = f"CoAP IO to {path} failed: {err}"
            kind = _classify_exception_kind(err)
            raise SamsungACConnectionError(msg, kind=kind) from err

        self.rx_counter += 1
        self.last_rtt_s = time.monotonic() - t_send
        return code, data

    def _drain_socket(self) -> int:
        """Drain up to MAX_DRAIN_PACKETS stale datagrams without blocking."""
        drained = 0
        sock = self._sock
        conn = self._conn
        if sock is None or conn is None:
            return 0
        while drained < MAX_DRAIN_PACKETS:
            try:
                ready, _, _ = select.select([sock], [], [], 0)
            except OSError:
                break
            if not ready:
                break
            try:
                conn.recv(4096)
            except OSError, SSL.Error:
                break
            drained += 1
        return drained

    def _is_closed_locally(self, epoch: int) -> bool:
        """Return True if close_local() ran after epoch or session disconnected."""
        return self._close_epoch != epoch or self._conn is None

    def _receive_response(
        self,
        timeout: float | None = None,
        expected_token: bytes | None = None,
        expected_mid: int | None = None,
    ) -> tuple[str, dict | None]:
        """
        Wait for a CoAP response matching token until monotonic deadline.

        Unlike the legacy loop, empty CoAP ACKs, RST for other MIDs, notifications
        and foreign packets never burn request budget: they are skipped and we
        keep waiting until the monotonic deadline.

        Args:
            timeout: Overall deadline in seconds (default self._recv_timeout).
            expected_token: Expected CoAP token bytes (default from current _mid).
            expected_mid: Expected MID for piggyback ACKs (default current _mid).

        Returns:
            Parsed (code, payload) of the matching response.

        Raises:
            SamsungACRequestError: If deadline expires or our MID gets CoAP RST.
            SamsungACConnectionError: If socket/SSL fails during receive.

        """
        limit = self._recv_timeout if timeout is None else timeout
        token = bytes([self._mid & 0xFF]) if expected_token is None else expected_token
        mid = self._mid if expected_mid is None else expected_mid
        deadline = time.monotonic() + limit
        sock = self._active_sock
        epoch = self._close_epoch

        while True:
            if self._is_closed_locally(epoch):
                msg = "session closed locally during CoAP receive"
                raise SamsungACConnectionError(msg, kind=KIND_DISCONNECTED)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                msg = f"No response within {limit:.2f}s for mid={mid}"
                raise SamsungACRequestError(msg, kind=KIND_TIMEOUT)
            try:
                ready, _, _ = select.select([sock], [], [], min(remaining, 0.2))
            except (OSError, ValueError) as err:
                if self._is_closed_locally(epoch):
                    msg = "session closed locally during CoAP select"
                    raise SamsungACConnectionError(msg, kind=KIND_DISCONNECTED) from err
                msg = f"CoAP select failed: {err}"
                raise SamsungACConnectionError(
                    msg, kind=_classify_exception_kind(err)
                ) from err
            if not ready:
                continue

            try:
                data = self._active_conn.recv(4096)
            except (OSError, SSL.Error, SSL.SysCallError) as err:
                msg = f"CoAP recv failed: {err}"
                raise SamsungACConnectionError(
                    msg, kind=_classify_exception_kind(err)
                ) from err

            if self._packet_matches(data, token, mid):
                return self._parse_response(data)

    @staticmethod
    def _packet_matches(data: bytes, token: bytes, mid: int) -> bool:
        """Return True only for our CoAP response; raises on RST for our MID."""
        if len(data) < COAP_HEADER_LEN:
            return False
        mtype = (data[0] >> 4) & 0x03
        tkl = data[0] & 0x0F
        r_mid = struct.unpack("!H", data[2:4])[0]

        if tkl == 0:
            if mtype == COAP_TYPE_RST and r_mid == mid:
                msg = f"CoAP RST for mid={mid}"
                raise SamsungACRequestError(msg, kind=KIND_RESET)
            return False
        if len(data) < COAP_HEADER_LEN + tkl:
            return False
        r_token = data[4 : 4 + tkl]
        if r_token != token:
            LOGGER.debug(
                "Skipping non-matching CoAP packet token=%s expected=%s",
                r_token.hex(),
                token.hex(),
            )
            return False
        return not (mtype == COAP_TYPE_ACK and r_mid != mid)

    def _get(self, resource: Resource) -> dict | None:
        """GET a resource, returning the parsed payload or None."""
        _, data = self._get_response(resource)
        return data

    def _get_response(
        self,
        resource: Resource,
        timeout: float | None = None,
    ) -> tuple[str | None, dict | None]:
        """
        GET a resource once, returning the response code and parsed payload.

        Args:
            resource: CoAP resource.
            timeout: Optional response timeout override in seconds.

        Returns:
            Tuple (code, dict) or (None, None) on failure.

        """
        if self._poll_aborted:
            return None, None
        try:
            code, data = self._request_locked(
                COAP_GET, resource.value, None, timeout=timeout
            )
        except SamsungACConnectionError as err:
            if err.kind in (KIND_DISCONNECTED, KIND_CLOSED_BY_PEER):
                self._poll_aborted = True
            LOGGER.debug("GET %s connection issue: %s", resource.value, err)
            return None, None
        except SamsungACRequestError as err:
            LOGGER.debug("GET %s failed: %s", resource.value, err)
            return None, None

        if code and code.startswith("2."):
            if isinstance(data, dict):
                return code, data
            LOGGER.debug("GET %s returned non-dict payload", resource.value)
            return code, None

        LOGGER.debug("GET %s returned %s", resource.value, code)
        return code, None

    def _post(self, resource: Resource, payload: dict) -> bool:
        """POST once to a resource (no reconnects) and validate response."""
        try:
            code, data = self._request_locked(
                COAP_POST, resource.value, payload, timeout=self._post_timeout
            )
        except (SamsungACConnectionError, SamsungACRequestError) as err:
            LOGGER.warning("POST %s failed: %s", resource.value, err)
            return False

        if code != "2.04":
            LOGGER.warning("POST %s returned code %s", resource.value, code)
            return False

        response = data.get("controlResponse") if isinstance(data, dict) else None
        if not response:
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
            status.energy_wh = _to_int(_samsung_val(data, "cumulativePower"))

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
def _noop_verify(
    _conn: SSL.Connection,
    _cert: crypto.X509,
    _errno: int,
    _depth: int,
    _ok: int,
) -> bool:
    """Accept any server certificate (AC uses self-signed Samsung chain)."""
    return True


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
