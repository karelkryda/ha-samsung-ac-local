"""
Secure CoAP transports for Samsung OCF air conditioners.

Samsung OCF appliances expose their local control surface over one of two
secure transports, depending on the firmware generation:

* **DTLS over UDP** (``DtlsTransport``) - newer units, CoAP framed per RFC 7252
  with a 4-byte header and a 16-bit Message-ID. Fixed port (``DTLS_PORT``) or
  discovered.
* **TLS over TCP** (``TcpTlsTransport``) - older units such as ``ARTIK051``,
  CoAP-over-TCP framed per RFC 8323 (length-prefixed, no Message-ID). The TLS
  port is kernel-assigned and changes on power cycle, so it is discovered by a
  bounded TCP scan when not pinned.

Both authenticate with the same bundled client certificate: Samsung OCF devices
do not verify the certificate chain, they read the UUID from the client-cert
subject and check it against the device ACL, into which SmartThings pairing has
provisioned the Samsung cloud-server UUID with full access.

``SamsungACClient`` owns reconnect policy and resource logic; a transport owns
only the secure channel and CoAP framing. ``AutoTransport`` tries DTLS first and
falls back to TCP-TLS, so a user needs only supply the AC's IP address.
"""

import contextlib
import select
import socket
import struct
import time
from abc import ABC, abstractmethod
from concurrent.futures import ThreadPoolExecutor

import cbor2
from OpenSSL import SSL, crypto

from .const import (
    COAP_FORMAT_CBOR,
    COAP_GET,
    COAP_OPTION_EXT_THRESHOLD,
    COAP_OPTION_EXT_TWO_BYTE,
    COAP_PAYLOAD_MARKER,
    DTLS1_2_VERSION,
    DTLS_PORT,
    LOGGER,
    TCP_CIPHER,
    TLS1_2_VERSION,
    TCP_SCAN_MAX_PORT,
    TCP_SCAN_MIN_PORT,
    TCP_SCAN_TIMEOUT,
    TCP_SCAN_ATTEMPTS,
    TCP_SCAN_WORKERS,
    DTLS_PROBE_TIMEOUT,
    TransportMode,
)


class SamsungACConnectionError(Exception):
    """Raised when the secure channel cannot be established."""


class SamsungACRequestError(Exception):
    """Raised when a CoAP request fails or receives no valid response."""


def _noop_verify(*_args: object) -> bool:
    """Accept the server cert unconditionally (auth is by client-cert UUID)."""
    return True


# --- Shared CoAP encoding/decoding (RFC 7252 options; same on UDP and TCP) ---

def _option_header(delta: int, length: int) -> bytes:
    """Encode a CoAP option header for the given delta and value length."""

    def _nibble(value: int) -> int:
        if value < COAP_OPTION_EXT_THRESHOLD:
            return value
        if value < 269:
            return COAP_OPTION_EXT_THRESHOLD
        return COAP_OPTION_EXT_TWO_BYTE

    dn, ln = _nibble(delta), _nibble(length)
    out = bytes([(dn << 4) | ln])
    if dn == COAP_OPTION_EXT_THRESHOLD:
        out += bytes([delta - COAP_OPTION_EXT_THRESHOLD])
    elif dn == COAP_OPTION_EXT_TWO_BYTE:
        out += (delta - 269).to_bytes(2, "big")
    if ln == COAP_OPTION_EXT_THRESHOLD:
        out += bytes([length - COAP_OPTION_EXT_THRESHOLD])
    elif ln == COAP_OPTION_EXT_TWO_BYTE:
        out += (length - 269).to_bytes(2, "big")
    return out


def encode_request(path: str, payload: dict | None) -> bytes:
    """
    Encode the options (and optional CBOR payload) of a CoAP request.

    Produces the URI-Path options followed, when a payload is present, by the
    Content-Format option and the ``0xFF``-marked CBOR body. The transport
    prepends its own fixed header (UDP or TCP) to this.
    """
    out = b""
    prev = 0
    for segment in path.split("/"):
        seg = segment.encode()
        out += _option_header(11 - prev, len(seg)) + seg
        prev = 11
    if payload is not None:
        out += _option_header(12 - prev, 1) + bytes([COAP_FORMAT_CBOR])
        out += bytes([COAP_PAYLOAD_MARKER]) + cbor2.dumps(payload)
    return out


def parse_code(code_byte: int) -> str:
    """Render a CoAP code byte as ``class.detail`` (e.g. ``2.05``)."""
    return f"{(code_byte >> 5) & 7}.{code_byte & 0x1F:02d}"


def payload_offset(data: bytes, start: int) -> int | None:
    """Walk CoAP options from ``start``; return the payload offset, or None."""
    pos = start
    while pos < len(data):
        if data[pos] == COAP_PAYLOAD_MARKER:
            return pos + 1
        delta = (data[pos] >> 4) & 0x0F
        length = data[pos] & 0x0F
        pos += 1
        if delta == COAP_OPTION_EXT_THRESHOLD:
            pos += 1
        elif delta == COAP_OPTION_EXT_TWO_BYTE:
            pos += 2
        if length == COAP_OPTION_EXT_THRESHOLD:
            length = data[pos] + COAP_OPTION_EXT_THRESHOLD
            pos += 1
        elif length == COAP_OPTION_EXT_TWO_BYTE:
            length = int.from_bytes(data[pos : pos + 2], "big") + 269
            pos += 2
        pos += length
    return None


def decode_payload(raw: bytes) -> dict | None:
    """Decode a CBOR response body to a dict, or None if not a dict/undecodable."""
    if not raw:
        return None
    try:
        value = cbor2.loads(raw)
    except (cbor2.CBORDecodeError, ValueError) as err:
        LOGGER.debug("Undecodable CBOR response (%s, raw=%s)", err, raw[:64].hex())
        return None
    if not isinstance(value, dict):
        LOGGER.debug("Non-dict CBOR response (type=%s)", type(value).__name__)
        return None
    return value


# --- Transport base ---

class CoapTransport(ABC):
    """A secure CoAP channel to one AC. Owns TLS/DTLS and CoAP framing."""

    mode: TransportMode

    _handshake_timeout: float = 10.0
    _recv_timeout: float = 3.0
    _max_recv_attempts: int = 2

    def __init__(
        self,
        host: str,
        cert_pem: str,
        key_pem: str,
        port: int | None = None,
    ) -> None:
        self._host = host
        self._cert_pem = cert_pem
        self._key_pem = key_pem
        self._port = port
        self._conn: SSL.Connection | None = None
        self._sock: socket.socket | None = None
        self._mid = 0

    @property
    def host(self) -> str:
        """Return the AC host address."""
        return self._host

    @property
    def port(self) -> int | None:
        """Return the resolved port (None until connected for auto-discovery)."""
        return self._port

    @property
    def connected(self) -> bool:
        """Return True if the secure channel is up."""
        return self._conn is not None

    @abstractmethod
    def connect(self) -> None:
        """Establish the secure channel. Raise SamsungACConnectionError on failure."""

    @abstractmethod
    def roundtrip(
        self,
        method: int,
        path: str,
        payload: dict | None,
    ) -> tuple[str, dict | None]:
        """Send one CoAP request and return ``(code, payload)``."""

    def close(self) -> None:
        """Close the channel and release the socket."""
        if self._conn is not None:
            with contextlib.suppress(SSL.Error, OSError):
                self._conn.shutdown()
            self._conn = None
        if self._sock is not None:
            with contextlib.suppress(OSError):
                self._sock.close()
            self._sock = None

    # --- shared helpers for the concrete transports ---

    def _make_context(
        self,
        method: int,
        max_version: int,
        cipher: bytes | None = None,
    ) -> SSL.Context:
        ctx = SSL.Context(method)
        ctx.use_certificate(
            crypto.load_certificate(crypto.FILETYPE_PEM, self._cert_pem.encode())
        )
        ctx.use_privatekey(
            crypto.load_privatekey(crypto.FILETYPE_PEM, self._key_pem.encode())
        )
        ctx.set_verify(SSL.VERIFY_NONE, _noop_verify)
        ctx.set_max_proto_version(max_version)
        if cipher is not None:
            ctx.set_cipher_list(cipher)
        return ctx

    def _run_handshake(self) -> None:
        """Drive the TLS/DTLS handshake with a timeout. Shared by both transports."""
        deadline = time.monotonic() + self._handshake_timeout
        while time.monotonic() < deadline:
            try:
                self._conn.do_handshake()
            except SSL.WantReadError:
                select.select([self._sock], [], [], self._recv_timeout)
                continue
            except TimeoutError:
                continue
            except SSL.Error as err:
                msg = f"handshake to {self._host}:{self._port} failed: {err}"
                raise SamsungACConnectionError(msg) from err
            else:
                return
        msg = f"handshake to {self._host}:{self._port} timed out"
        raise SamsungACConnectionError(msg)


# --- DTLS over UDP (RFC 7252) ---

class DtlsTransport(CoapTransport):
    """CoAP over DTLS/UDP. The original transport; newer OCF firmware."""

    mode = TransportMode.DTLS

    def connect(self) -> None:
        self.close()
        if self._port is None:
            self._port = DTLS_PORT
        ctx = self._make_context(SSL.DTLS_CLIENT_METHOD, DTLS1_2_VERSION)
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.settimeout(self._recv_timeout)
        sock.connect((self._host, self._port))
        self._sock = sock
        conn = SSL.Connection(ctx, sock)
        conn.set_connect_state()
        self._conn = conn
        t0 = time.monotonic()
        self._run_handshake()
        LOGGER.debug(
            "DTLS connected to %s:%d in %.1fs",
            self._host,
            self._port,
            time.monotonic() - t0,
        )

    def roundtrip(
        self,
        method: int,
        path: str,
        payload: dict | None,
    ) -> tuple[str, dict | None]:
        self._mid = (self._mid + 1) & 0xFFFF
        token = self._mid & 0xFF
        # Ver=1, Type=CON, TKL=1
        frame = (
            bytes([0x41, method])
            + struct.pack("!H", self._mid)
            + bytes([token])
            + encode_request(path, payload)
        )
        self._conn.send(frame)
        return self._receive(token)

    def _receive(self, expected_token: int) -> tuple[str, dict | None]:
        for _ in range(self._max_recv_attempts):
            ready, _, _ = select.select([self._sock], [], [], self._recv_timeout)
            if not ready:
                continue
            data = self._conn.recv(4096)
            tkl = data[0] & 0x0F
            # Header (4) + token (TKL); token at offset 4 for TKL=1
            if len(data) < 4 + tkl or data[4] != expected_token:
                LOGGER.debug("Discarding DTLS response with mismatched token")
                continue
            code = parse_code(data[1])
            off = payload_offset(data, 4 + tkl)
            return code, (decode_payload(data[off:]) if off is not None else None)
        msg = f"No DTLS response after {self._max_recv_attempts} attempts"
        raise SamsungACRequestError(msg)


# --- TLS over TCP, CoAP-over-TCP (RFC 8323) ---

class TcpTlsTransport(CoapTransport):
    """CoAP over TLS/TCP. Older OCF firmware (e.g. ARTIK051)."""

    mode = TransportMode.TCP

    def connect(self) -> None:
        self.close()
        if self._port is not None:
            try:
                self._open(self._port)
                return
            except (SamsungACConnectionError, OSError, SSL.Error) as err:
                LOGGER.debug(
                    "TCP-TLS port %s on %s failed (%s); rediscovering",
                    self._port,
                    self._host,
                    err,
                )
                self.close()
        self._port = self._discover_port()
        self._open(self._port)

    def _open(self, port: int) -> None:
        ctx = self._make_context(SSL.TLS_CLIENT_METHOD, TLS1_2_VERSION, TCP_CIPHER)
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.settimeout(self._recv_timeout)
        sock.connect((self._host, port))
        self._sock = sock
        conn = SSL.Connection(ctx, sock)
        conn.set_connect_state()
        self._conn = conn
        t0 = time.monotonic()
        self._run_handshake()
        LOGGER.debug(
            "TCP-TLS connected to %s:%d in %.1fs",
            self._host,
            port,
            time.monotonic() - t0,
        )

    def roundtrip(
        self,
        method: int,
        path: str,
        payload: dict | None,
    ) -> tuple[str, dict | None]:
        self._mid = (self._mid + 1) & 0xFF
        token = bytes([self._mid or 1])
        body = encode_request(path, payload)
        length = len(body)
        if length < COAP_OPTION_EXT_THRESHOLD:
            header = bytes([(length << 4) | len(token)])
        elif length < 269:
            header = bytes([(COAP_OPTION_EXT_THRESHOLD << 4) | len(token), length - 13])
        elif length < 65805:
            header = bytes([(COAP_OPTION_EXT_TWO_BYTE << 4) | len(token)]) + (
                length - 269
            ).to_bytes(2, "big")
        else:
            header = bytes([(15 << 4) | len(token)]) + (length - 65805).to_bytes(4, "big")
        self._conn.send(header + bytes([method]) + token + body)
        return self._receive(token)

    def _receive(self, expected_token: bytes) -> tuple[str, dict | None]:
        b0 = self._recv_exact(1)[0]
        nibble, tkl = b0 >> 4, b0 & 0x0F
        if nibble < COAP_OPTION_EXT_THRESHOLD:
            length = nibble
        elif nibble == COAP_OPTION_EXT_THRESHOLD:
            length = self._recv_exact(1)[0] + 13
        elif nibble == COAP_OPTION_EXT_TWO_BYTE:
            length = int.from_bytes(self._recv_exact(2), "big") + 269
        else:
            length = int.from_bytes(self._recv_exact(4), "big") + 65805
        code = parse_code(self._recv_exact(1)[0])
        token = self._recv_exact(tkl)
        rest = self._recv_exact(length)
        if token != expected_token:
            LOGGER.debug("TCP-TLS response token mismatch (ordered stream)")
        off = payload_offset(rest, 0)
        return code, (decode_payload(rest[off:]) if off is not None else None)

    def _recv_exact(self, count: int) -> bytes:
        buf = b""
        deadline = time.monotonic() + self._recv_timeout * self._max_recv_attempts
        while len(buf) < count:
            if time.monotonic() > deadline:
                raise SamsungACRequestError("TCP-TLS response timed out")
            try:
                chunk = self._conn.recv(count - len(buf))
            except SSL.WantReadError:
                select.select([self._sock], [], [], self._recv_timeout)
                continue
            if not chunk:
                raise SamsungACConnectionError("TCP-TLS connection closed mid-frame")
            buf += chunk
        return buf

    def _discover_port(self) -> int:
        """
        Find the AC's OCF TLS port by scanning TCP and confirming OCF.

        The port is kernel-assigned and changes on power cycle, and plaintext
        CoAP discovery is unavailable on these units, so a bounded TCP scan is
        the only option. Closed ports reset instantly, so this is fast in
        practice; filtered hosts hit the per-port timeout.
        """
        for attempt in range(TCP_SCAN_ATTEMPTS):
            LOGGER.info(
                "Scanning %s for the OCF TLS port (attempt %d/%d)",
                self._host,
                attempt + 1,
                TCP_SCAN_ATTEMPTS,
            )
            for port in self._scan_open_ports():
                if self._confirms_ocf(port):
                    LOGGER.info(
                        "Discovered OCF TLS port %d on %s", port, self._host
                    )
                    return port

        msg = (
            f"No OCF TLS endpoint found on {self._host}. The port scan can fail "
            "on routers with SYN-flood protection; configure the TCP port "
            "explicitly if you know it."
        )
        raise SamsungACConnectionError(msg)

    def _scan_open_ports(self) -> list[int]:
        def probe(port: int) -> int | None:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
                sock.settimeout(TCP_SCAN_TIMEOUT)
                try:
                    sock.connect((self._host, port))
                    return port
                except OSError:
                    return None

        ports = range(TCP_SCAN_MIN_PORT, TCP_SCAN_MAX_PORT + 1)
        with ThreadPoolExecutor(max_workers=TCP_SCAN_WORKERS) as pool:
            return [p for p in pool.map(probe, ports) if p is not None]

    def _confirms_ocf(self, port: int) -> bool:
        probe = TcpTlsTransport(self._host, self._cert_pem, self._key_pem, port)
        try:
            probe._open(port)
            code, _ = probe.roundtrip(COAP_GET, "oic/d", None)
            return code.startswith("2.")
        except (SamsungACConnectionError, SamsungACRequestError, SSL.Error, OSError):
            return False
        finally:
            probe.close()


# --- Auto selection ---

class AutoTransport(CoapTransport):
    """Try DTLS, then TCP-TLS, and delegate to whichever connects."""

    mode = TransportMode.AUTO

    def __init__(
        self,
        host: str,
        cert_pem: str,
        key_pem: str,
        port: int | None = None,
    ) -> None:
        super().__init__(host, cert_pem, key_pem, port)
        self._delegate: CoapTransport | None = None

    @property
    def connected(self) -> bool:
        return self._delegate is not None and self._delegate.connected

    @property
    def port(self) -> int | None:
        return self._delegate.port if self._delegate else self._port

    @property
    def resolved_mode(self) -> TransportMode | None:
        """The concrete transport chosen, once connected (for persistence)."""
        return self._delegate.mode if self._delegate else None

    def connect(self) -> None:
        self.close()
        errors: list[str] = []
        for factory in (DtlsTransport, TcpTlsTransport):
            # A configured port is a TCP port (DTLS uses its fixed DTLS_PORT), so
            # only the TCP candidate takes it. This lets a user who picks auto and
            # enters the known TCP port skip the port scan.
            port = self._port if factory is TcpTlsTransport else None
            candidate = factory(self._host, self._cert_pem, self._key_pem, port)
            if isinstance(candidate, DtlsTransport):
                # Fail fast when there is no DTLS endpoint, so auto reaches TCP.
                candidate._handshake_timeout = DTLS_PROBE_TIMEOUT
            try:
                candidate.connect()
            except (SamsungACConnectionError, OSError, SSL.Error) as err:
                errors.append(f"{factory.__name__}: {err}")
                candidate.close()
                continue
            self._delegate = candidate
            return
        msg = f"No DTLS or TCP-TLS endpoint on {self._host} ({'; '.join(errors)})"
        raise SamsungACConnectionError(msg)

    def roundtrip(
        self,
        method: int,
        path: str,
        payload: dict | None,
    ) -> tuple[str, dict | None]:
        if self._delegate is None:
            raise SamsungACConnectionError("Not connected")
        return self._delegate.roundtrip(method, path, payload)

    def close(self) -> None:
        if self._delegate is not None:
            self._delegate.close()
            self._delegate = None


def create_transport(
    host: str,
    cert_pem: str,
    key_pem: str,
    mode: TransportMode = TransportMode.AUTO,
    port: int | None = None,
) -> CoapTransport:
    """Build the transport for the requested mode."""
    if mode == TransportMode.DTLS:
        return DtlsTransport(host, cert_pem, key_pem, port)
    if mode == TransportMode.TCP:
        return TcpTlsTransport(host, cert_pem, key_pem, port)
    return AutoTransport(host, cert_pem, key_pem, port)
