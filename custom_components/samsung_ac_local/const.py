"""
Constants for the Samsung AC Local integration.

Defines CoAP resource paths, enumerations for AC capabilities,
and protocol-level constants for the DTLS/CoAP communication.
"""

from enum import StrEnum
from logging import Logger, getLogger

LOGGER: Logger = getLogger(__package__)

DOMAIN = "samsung_ac_local"

# Config entry keys
CONF_HOST = "host"
CONF_TRANSPORT = "transport"
CONF_PORT = "port"
CONF_POLL_INTERVAL = "poll_interval"

# Network
DTLS_PORT = 49154
# OpenSSL's DTLS1_2_VERSION, which pyOpenSSL does not export. The AC only speaks
# DTLS 1.2 and fails the handshake when the ClientHello also offers DTLS 1.3,
# which OpenSSL 4.1 does by default.
DTLS1_2_VERSION = 0xFEFD

# Samsung global cloud server UUID (has full ACL access on any paired device)
SAMSUNG_CLOUD_UUID = "ab0b0ac4-aae9-4958-a04d-8ec36fe1b2f9"

# Samsung CoAP attribute prefix
SAMSUNG_PREFIX = "x.com.samsung.da."

# CoAP method codes (RFC 7252)
COAP_GET = 1
COAP_POST = 2

# CoAP response code for a resource the AC does not have
COAP_NOT_FOUND = "4.04"

# CoAP content format identifier for CBOR
COAP_FORMAT_CBOR = 60

# CoAP option delta/length extension threshold (RFC 7252 section 3.1)
COAP_OPTION_EXT_THRESHOLD = 13
COAP_OPTION_EXT_TWO_BYTE = 14

# CoAP payload marker byte (separates options from payload)
COAP_PAYLOAD_MARKER = 0xFF

# TLS 1.2 version word for CoAP-over-TCP (RFC 8323) units (OpenSSL TLS1_2_VERSION).
TLS1_2_VERSION = 0x0303

# Cipher Samsung OCF TCP units negotiate (EC client certificate).
TCP_CIPHER = b"ECDHE-ECDSA-AES128-GCM-SHA256"

# The TCP OCF port is kernel-assigned and changes on power cycle, and plaintext
# CoAP discovery is unavailable on these units, so it is found by a bounded scan.
TCP_SCAN_MIN_PORT = 1
TCP_SCAN_MAX_PORT = 65535
TCP_SCAN_TIMEOUT = 0.3
# Kept modest on purpose: high concurrency trips SYN-flood protection on some
# routers/CPEs, which then drops the real port's SYN and the scan finds nothing.
# On such networks, configure the TCP port explicitly instead of relying on this.
TCP_SCAN_WORKERS = 128
TCP_SCAN_ATTEMPTS = 2

# DTLS handshake wait when auto-probing (shorter than a committed connection,
# so a TCP-only unit falls through to TCP discovery quickly).
DTLS_PROBE_TIMEOUT = 5.0

# Power (W) above which the AC is actively heating/cooling rather than idle,
# used to derive the climate hvac_action from the measured instantaneous power.
RUNNING_POWER_THRESHOLD_W = 50


class TransportMode(StrEnum):
    """Secure transport used to reach the AC."""

    AUTO = "auto"
    DTLS = "dtls"
    TCP = "tcp"


class Resource(StrEnum):
    """
    CoAP resource paths exposed by the Samsung AC.

    Each value is the URI path (without leading slash) used in
    CoAP GET/POST requests over the DTLS connection.
    """

    POWER = "power/vs/0"
    MODE = "mode/vs/0"
    TEMPERATURE_CURRENT = "temperature/current/0"
    TEMPERATURES = "temperatures/vs/0"
    TEMPERATURE_DESIRED = "temperature/desired/0"
    WIND_STRENGTH = "wind/strength/vs/0"
    WIND_DIRECTION = "wind/direction/vs/0"
    WIND_OSCILLATION = "wind/oscillation/vs/0"
    HUMIDITY = "humidity/vs/0"
    LIGHT = "light/vs/0"
    CONVENIENT = "mode/convenient/vs/0"
    AUTO_CLEAN = "option/autoclean/vs/0"
    AIR_PURIFY = "option/airpurify/vs/0"
    MUTE_ONCE = "option/muteonce/vs/0"
    FILTER = "filter/airdustfilter/vs/0"
    ENERGY = "energy/consumption/vs/0"
    ALARMS = "alarms/vs/0"
    DEVICE = "device/0"
    CONFIGURATION = "configuration/vs/0"
    AI_SLEEP = "aisleep/vs/0"
    SELFCHECK = "selfcheck/vs/0"
    OTN_INFO = "otninformation/vs/0"
    DRLC = "drlc/vs/0"
    WIRELESS_INFO = "wirelessinfo/vs/0"
    CONNECTION_CONFIG = "connectionconfig/vs/0"
    RM_WIFI = "rm/wifi/vs/0"
    REMOTE_DATA_CONTROL = "remotedatacontrol/vs/0"


class HvacMode(StrEnum):
    """
    HVAC operating modes supported by the AC.

    Values match the strings used in the Samsung CoAP protocol. Some
    firmwares name fan-only mode Wind, which the client maps to FAN.
    """

    AUTO = "Auto"
    COOL = "Cool"
    DRY = "Dry"
    FAN = "Fan"
    HEAT = "Heat"


# Fan-only mode name on firmwares whose supportedModes list Wind instead of Fan
HVAC_MODE_WIND = "Wind"


class FanMode(StrEnum):
    """
    Fan speed modes.

    The AC uses integer indices internally (0-4).
    These string labels come from the modesName array in responses.
    """

    AUTO = "Auto"
    LOW = "Low"
    MID = "Mid"
    HIGH = "High"
    TURBO = "Turbo"


FAN_MODE_TO_INDEX: dict[FanMode, int] = {
    FanMode.AUTO: 0,
    FanMode.LOW: 1,
    FanMode.MID: 2,
    FanMode.HIGH: 3,
    FanMode.TURBO: 4,
}

FAN_INDEX_TO_MODE: dict[int, FanMode] = {v: k for k, v in FAN_MODE_TO_INDEX.items()}


class SwingMode(StrEnum):
    """
    Swing (air direction) modes.

    Values match the Samsung CoAP protocol strings.
    """

    FIX = "Fix"
    VERTICAL = "Up_And_Low"
    HORIZONTAL = "Left_And_Right"
    ALL = "All"


class Oscillation(StrEnum):
    """
    Swing state of one axis in wind/oscillation/vs/0.

    Used on firmwares whose wind/direction/vs/0 reports no current mode.
    """

    FIX = "Fix"
    SWING = "Swing"


class ConvenientMode(StrEnum):
    """
    Convenient (comfort/preset) modes.

    These are the modes available on mode/convenient/vs/0.
    Includes WindFree variants and other comfort presets.
    """

    OFF = "Off"
    SLEEP = "Sleep"
    QUIET = "Quiet"
    SMART = "Smart"
    SPEED = "Speed"
    WINDFREE = "Nano"
    WINDFREE_SLEEP = "NanoSleep"
    DRY_COMFORT = "DryComfort"


class Power(StrEnum):
    """Power state values."""

    ON = "On"
    OFF = "Off"


class LightMode(StrEnum):
    """Display panel light modes."""

    ON = "On"
    OFF = "Off"


# Mode option that carries the display light on firmwares that ignore
# /light/vs/0. Its value is inverted, Light_On means the panel is dark.
LIGHT_OPTION = "Light"


class BeepVolume(StrEnum):
    """
    Beep volume options.

    These are sent as part of the mode options array.
    """

    ON = "Volume_100"
    OFF = "Volume_Mute"


class AirPurifyMode(StrEnum):
    """Air purify (ionizer) modes."""

    ON = "On"
    OFF = "Off"


class AutoCleanSetting(StrEnum):
    """Auto-clean on/off setting (whether it runs after AC turns off)."""

    ON = "On"
    OFF = "Off"


class AutoCleanAction(StrEnum):
    """Auto-clean immediate action (start/stop a cleaning cycle now)."""

    START = "Start"
    STOP = "Stop"


class FreezeWashAction(StrEnum):
    """Freeze wash immediate action (start/stop a cleaning cycle now)."""

    START = "On"
    STOP = "Off"


class OutdoorConnection(StrEnum):
    """Outdoor unit connection status."""

    CONNECTED = "Connected"
    DISCONNECTED = "Disconnected"


class TemperatureUnit(StrEnum):
    """Temperature scale from the OCF units field."""

    CELSIUS = "C"
    FAHRENHEIT = "F"
