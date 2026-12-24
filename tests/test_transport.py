"""
Tests for the Samsung AC Local transport layer.

Covers the shared CoAP encoding/decoding helpers and the DTLS transport's
frame building, response parsing, token validation and connection handling.
These exercise the wire logic that ``api.py`` delegates to ``transport.py``.
All tests are pure unit tests - no Home Assistant fixtures required.
"""

import itertools
import logging
import struct
from unittest.mock import MagicMock, patch

import cbor2
import pytest

from custom_components.samsung_ac_local.const import (
    COAP_FORMAT_CBOR,
    COAP_GET,
    COAP_POST,
    DTLS1_2_VERSION,
    DTLS_PORT,
)
from custom_components.samsung_ac_local.transport import (
    DtlsTransport,
    SamsungACConnectionError,
    SamsungACRequestError,
    decode_payload,
    encode_request,
    parse_code,
    payload_offset,
)

FAKE_CERT = "-----BEGIN CERTIFICATE-----\nfake\n-----END CERTIFICATE-----"
FAKE_KEY = "-----BEGIN EC PRIVATE KEY-----\nfake\n-----END EC PRIVATE KEY-----"

SELECT = "custom_components.samsung_ac_local.transport.select.select"


class TestEncodeRequest:
    """Tests for encode_request CoAP option and payload encoding."""

    def test_uri_path_segments_encoded(self) -> None:
        """Each path segment becomes a separate URI-Path option."""
        enc = encode_request("power/vs/0", None)
        # First option: delta=11, length=5 ("power")
        assert enc[0] == (11 << 4) | 5
        assert enc[1:6] == b"power"
        # Second option: delta=0, length=2 ("vs")
        assert enc[6] == (0 << 4) | 2
        assert enc[7:9] == b"vs"
        # Third option: delta=0, length=1 ("0")
        assert enc[9] == (0 << 4) | 1
        assert enc[10:11] == b"0"

    def test_long_segment_uses_extended_length(self) -> None:
        """Path segments >= 13 chars use extended length encoding."""
        long_segment = "a" * 20
        enc = encode_request(long_segment, None)
        # delta=11, length=13 (extended): (11 << 4) | 13 = 0xBD
        assert enc[0] == 0xBD
        # Extended length byte: 20 - 13 = 7
        assert enc[1] == 7
        assert enc[2:22] == long_segment.encode()

    def test_post_includes_cbor_payload(self) -> None:
        """A payload is appended as CBOR after the marker."""
        payload = {"temperature": 22.0}
        enc = encode_request("temperature/desired/0", payload)
        off = payload_offset(enc, 0)
        assert off is not None
        assert cbor2.loads(enc[off:]) == payload

    def test_content_format_option_precedes_payload(self) -> None:
        """The Content-Format option (12, CBOR) precedes the payload marker."""
        enc = encode_request("power/vs/0", {"key": "value"})
        off = payload_offset(enc, 0)
        # Content-format option: delta 11->12 = 1, length 1, value CBOR (60)
        fmt_header = bytes([(1 << 4) | 1, COAP_FORMAT_CBOR])
        assert fmt_header in enc[:off]

    def test_no_payload_has_no_marker(self) -> None:
        """A request without payload has no payload marker."""
        enc = encode_request("power/vs/0", None)
        assert payload_offset(enc, 0) is None


class TestPayloadOffset:
    """Tests for payload_offset option traversal from a start offset."""

    # A 5-byte DTLS header+token (TKL=1) precedes the options in these frames.
    HEADER = bytes([0x41, 0x01, 0x00, 0x01, 0xAA])

    def test_simple_options_then_payload(self) -> None:
        """Finds the payload after a single option."""
        option = bytes([(11 << 4) | 5]) + b"power"
        payload = cbor2.dumps({"key": "val"})
        data = self.HEADER + option + b"\xff" + payload

        offset = payload_offset(data, len(self.HEADER))
        assert offset == len(self.HEADER) + len(option) + 1
        assert cbor2.loads(data[offset:]) == {"key": "val"}

    def test_multiple_options(self) -> None:
        """Walks past multiple options to find the payload."""
        opt1 = bytes([(11 << 4) | 2]) + b"ab"
        opt2 = bytes([(0 << 4) | 3]) + b"cde"
        data = self.HEADER + opt1 + opt2 + b"\xff" + cbor2.dumps({})

        offset = payload_offset(data, len(self.HEADER))
        assert offset == len(self.HEADER) + len(opt1) + len(opt2) + 1

    def test_no_payload_marker(self) -> None:
        """Returns None when no payload marker exists."""
        data = self.HEADER + bytes([(11 << 4) | 3]) + b"abc"
        assert payload_offset(data, len(self.HEADER)) is None

    def test_extended_delta_one_byte(self) -> None:
        """Handles a 1-byte extended delta (delta nibble 13)."""
        opt = bytes([(13 << 4) | 2, 2]) + b"xy"
        data = self.HEADER + opt + b"\xff" + cbor2.dumps({"x": 1})

        offset = payload_offset(data, len(self.HEADER))
        assert offset is not None
        assert cbor2.loads(data[offset:]) == {"x": 1}

    def test_extended_delta_two_bytes(self) -> None:
        """Handles a 2-byte extended delta (delta nibble 14)."""
        opt = bytes([(14 << 4) | 1, 0x00, 0x01]) + b"z"
        data = self.HEADER + opt + b"\xff" + cbor2.dumps({"y": 2})

        offset = payload_offset(data, len(self.HEADER))
        assert offset is not None
        assert cbor2.loads(data[offset:]) == {"y": 2}

    def test_extended_length_one_byte(self) -> None:
        """Handles a 1-byte extended length (length nibble 13)."""
        opt = bytes([(11 << 4) | 13, 7]) + b"a" * 20
        data = self.HEADER + opt + b"\xff" + cbor2.dumps({})

        offset = payload_offset(data, len(self.HEADER))
        assert offset is not None
        assert cbor2.loads(data[offset:]) == {}

    def test_start_past_options_returns_none(self) -> None:
        """A start at the end of the data returns None."""
        assert payload_offset(self.HEADER, len(self.HEADER)) is None


class TestParseCode:
    """Tests for parse_code CoAP code rendering."""

    @pytest.mark.parametrize(
        ("code_class", "detail", "expected"),
        [(2, 5, "2.05"), (2, 4, "2.04"), (4, 4, "4.04")],
    )
    def test_parse_code(self, code_class: int, detail: int, expected: str) -> None:
        """A code byte renders as class.detail."""
        assert parse_code((code_class << 5) | detail) == expected


class TestDecodePayload:
    """Tests for decode_payload CBOR decoding."""

    def test_dict_returned(self) -> None:
        """A CBOR dict is decoded and returned."""
        assert decode_payload(cbor2.dumps({"a": 1})) == {"a": 1}

    def test_empty_returns_none(self) -> None:
        """Empty bytes return None."""
        assert decode_payload(b"") is None

    def test_malformed_returns_none(self) -> None:
        """Truncated CBOR returns None."""
        # 0xBF starts an indefinite map, 0x61 text(1), then cut off.
        assert decode_payload(b"\xbf\x61") is None

    def test_bare_break_returns_none_and_logs(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A lone 0xFF break (firmware quirk) returns None and is logged."""
        caplog.set_level(logging.DEBUG, logger="custom_components.samsung_ac_local")
        assert decode_payload(b"\xff") is None
        assert "Undecodable CBOR response" in caplog.text
        assert "raw=ff" in caplog.text

    def test_non_dict_returns_none_and_logs(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A non-dict CBOR value (e.g. a list) returns None and is logged."""
        caplog.set_level(logging.DEBUG, logger="custom_components.samsung_ac_local")
        assert decode_payload(cbor2.dumps([1, 2, 3])) is None
        assert "Non-dict CBOR response" in caplog.text


def _dtls() -> DtlsTransport:
    """Return an unconnected DtlsTransport."""
    return DtlsTransport("192.168.1.100", FAKE_CERT, FAKE_KEY)


class TestDtlsFrame:
    """Tests for the DTLS request frame the transport sends."""

    def _sent_frame(
        self,
        transport: DtlsTransport,
        method: int,
        path: str,
        payload: dict | None = None,
    ) -> bytes:
        """Send a request with a stubbed receive and return the raw frame."""
        transport._conn = MagicMock()
        with patch.object(transport, "_receive", return_value=("2.05", None)):
            transport.roundtrip(method, path, payload)
        return transport._conn.send.call_args.args[0]

    def test_header_token_and_mid(self) -> None:
        """The frame has version 1, type CON, TKL 1, method, MID and token."""
        frame = self._sent_frame(_dtls(), COAP_GET, "power/vs/0")
        assert frame[0] == 0x41
        assert frame[1] == COAP_GET
        mid = struct.unpack("!H", frame[2:4])[0]
        assert mid == 1
        assert frame[4] == mid & 0xFF

    def test_mid_increments(self) -> None:
        """The Message ID increments with each request."""
        transport = _dtls()
        mid1 = struct.unpack("!H", self._sent_frame(transport, COAP_GET, "p")[2:4])[0]
        mid2 = struct.unpack("!H", self._sent_frame(transport, COAP_GET, "p")[2:4])[0]
        assert mid2 == mid1 + 1

    def test_mid_wraps_at_16bit(self) -> None:
        """The Message ID wraps around at 0xFFFF."""
        transport = _dtls()
        transport._mid = 0xFFFE
        assert (
            struct.unpack("!H", self._sent_frame(transport, COAP_GET, "p")[2:4])[0]
            == 0xFFFF
        )
        assert (
            struct.unpack("!H", self._sent_frame(transport, COAP_GET, "p")[2:4])[0] == 0
        )

    def test_post_method_and_payload(self) -> None:
        """A POST carries its method and a CBOR payload."""
        payload = {"temperature": 22.0}
        frame = self._sent_frame(_dtls(), COAP_POST, "temperature/desired/0", payload)
        assert frame[1] == COAP_POST
        off = payload_offset(frame, 5)
        assert off is not None
        assert cbor2.loads(frame[off:]) == payload


def _make_dtls_response(
    code_class: int,
    code_detail: int,
    payload: dict | list | None = None,
    token: int = 0x01,
) -> bytes:
    """Build a DTLS CoAP response frame (Ver=1, Type=ACK, TKL=1)."""
    code_byte = (code_class << 5) | code_detail
    frame = bytes([0x61, code_byte]) + struct.pack("!H", 1) + bytes([token])
    if payload is not None:
        frame += bytes([(12 << 4) | 1, COAP_FORMAT_CBOR])
        frame += b"\xff" + cbor2.dumps(payload)
    return frame


def _receiving(*frames: bytes) -> DtlsTransport:
    """Return a DtlsTransport whose socket yields the given raw frames."""
    transport = _dtls()
    transport._conn = MagicMock()
    transport._sock = MagicMock()
    if len(frames) == 1:
        transport._conn.recv.return_value = frames[0]
    else:
        transport._conn.recv.side_effect = list(frames)
    return transport


class TestDtlsReceive:
    """Tests for DtlsTransport._receive code extraction and token matching."""

    def test_success_code_and_payload(self) -> None:
        """A 2.05 response yields the code and decoded payload."""
        transport = _receiving(_make_dtls_response(2, 5, {"key": "value"}))
        with patch(SELECT, return_value=([transport._sock], [], [])):
            code, payload = transport._receive(0x01)
        assert code == "2.05"
        assert payload == {"key": "value"}

    def test_changed_code(self) -> None:
        """A 2.04 Changed response is extracted with its body."""
        body = {"controlResponse": {"result": True}}
        transport = _receiving(_make_dtls_response(2, 4, body))
        with patch(SELECT, return_value=([transport._sock], [], [])):
            code, payload = transport._receive(0x01)
        assert code == "2.04"
        assert payload == body

    def test_error_code_no_payload(self) -> None:
        """A 4.04 response has no payload."""
        transport = _receiving(_make_dtls_response(4, 4))
        with patch(SELECT, return_value=([transport._sock], [], [])):
            code, payload = transport._receive(0x01)
        assert code == "4.04"
        assert payload is None

    def test_no_payload_marker(self) -> None:
        """A response without a payload marker returns None payload."""
        transport = _receiving(_make_dtls_response(2, 5))
        with patch(SELECT, return_value=([transport._sock], [], [])):
            code, payload = transport._receive(0x01)
        assert code == "2.05"
        assert payload is None

    def test_malformed_cbor_returns_none(self) -> None:
        """Malformed CBOR after the marker returns None payload."""
        data = bytes([0x61, (2 << 5) | 5]) + struct.pack("!H", 1) + b"\x01"
        data += b"\xff\xbf\x61"
        transport = _receiving(data)
        with patch(SELECT, return_value=([transport._sock], [], [])):
            code, payload = transport._receive(0x01)
        assert code == "2.05"
        assert payload is None

    def test_non_dict_payload_returns_none(self) -> None:
        """A non-dict CBOR payload is treated as no payload."""
        transport = _receiving(_make_dtls_response(2, 5, [1, 2, 3]))
        with patch(SELECT, return_value=([transport._sock], [], [])):
            code, payload = transport._receive(0x01)
        assert code == "2.05"
        assert payload is None

    def test_matching_token_accepted(self) -> None:
        """A response whose token matches is accepted."""
        transport = _receiving(_make_dtls_response(2, 5, token=0x2A))
        with patch(SELECT, return_value=([transport._sock], [], [])):
            code, _ = transport._receive(0x2A)
        assert code == "2.05"

    def test_mismatched_token_discarded(self) -> None:
        """A response with the wrong token is discarded, then raises."""
        transport = _receiving(_make_dtls_response(2, 5, token=0x99))
        with (
            patch(SELECT, return_value=([transport._sock], [], [])),
            pytest.raises(SamsungACRequestError, match="No DTLS response after"),
        ):
            transport._receive(0x2A)

    def test_timeout_no_data_raises(self) -> None:
        """No data ready within the attempts raises."""
        transport = _receiving(b"")
        with (
            patch(SELECT, return_value=([], [], [])),
            pytest.raises(SamsungACRequestError, match="No DTLS response after"),
        ):
            transport._receive(0x01)

    def test_short_response_discarded(self) -> None:
        """A response shorter than header+token is discarded."""
        transport = _receiving(bytes([0x61, 0x45, 0x00, 0x01]))
        with (
            patch(SELECT, return_value=([transport._sock], [], [])),
            pytest.raises(SamsungACRequestError, match="No DTLS response after"),
        ):
            transport._receive(0x01)

    def test_second_response_matches(self) -> None:
        """A first mismatched response is discarded, the second is accepted."""
        wrong = _make_dtls_response(2, 5, token=0x99)
        correct = _make_dtls_response(2, 5, token=0x05)
        transport = _receiving(wrong, correct)
        with patch(SELECT, return_value=([transport._sock], [], [])):
            code, _ = transport._receive(0x05)
        assert code == "2.05"


class TestDtlsConnection:
    """Tests for DtlsTransport connect and close."""

    def test_connect_success(self) -> None:
        """A successful handshake sets up the connection on the DTLS port."""
        with (
            patch(
                "custom_components.samsung_ac_local.transport.socket.socket"
            ) as mock_socket_cls,
            patch("custom_components.samsung_ac_local.transport.crypto"),
            patch("custom_components.samsung_ac_local.transport.SSL") as mock_ssl,
        ):
            mock_sock = MagicMock()
            mock_socket_cls.return_value = mock_sock
            mock_ctx = MagicMock()
            mock_ssl.Context.return_value = mock_ctx
            mock_conn = MagicMock()
            mock_ssl.Connection.return_value = mock_conn
            mock_conn.do_handshake.return_value = None

            transport = _dtls()
            transport.connect()

            assert transport.connected is True
            mock_sock.connect.assert_called_once_with(("192.168.1.100", DTLS_PORT))
            mock_conn.set_connect_state.assert_called_once()
            mock_conn.do_handshake.assert_called()

    def test_connect_caps_dtls_at_1_2(self) -> None:
        """The context never offers more than DTLS 1.2 (the AC fails DTLS 1.3)."""
        with (
            patch("custom_components.samsung_ac_local.transport.socket.socket"),
            patch("custom_components.samsung_ac_local.transport.crypto"),
            patch("custom_components.samsung_ac_local.transport.SSL") as mock_ssl,
        ):
            mock_ctx = MagicMock()
            mock_ssl.Context.return_value = mock_ctx
            mock_ssl.Connection.return_value.do_handshake.return_value = None

            _dtls().connect()

            mock_ctx.set_max_proto_version.assert_called_once_with(DTLS1_2_VERSION)
            assert DTLS1_2_VERSION == 0xFEFD

    def test_connect_timeout_raises(self) -> None:
        """A handshake that never completes raises after the timeout."""
        with (
            patch(
                "custom_components.samsung_ac_local.transport.time.monotonic"
            ) as mock_time,
            patch(
                "custom_components.samsung_ac_local.transport.socket.socket"
            ) as mock_socket_cls,
            patch("custom_components.samsung_ac_local.transport.crypto"),
            patch("custom_components.samsung_ac_local.transport.SSL") as mock_ssl,
            patch(SELECT) as mock_select,
        ):
            mock_sock = MagicMock()
            mock_socket_cls.return_value = mock_sock
            mock_ssl.Context.return_value = MagicMock()
            mock_ssl.WantReadError = type("WantReadError", (Exception,), {})
            mock_ssl.Error = type("SSLError", (Exception,), {})
            mock_conn = MagicMock()
            mock_ssl.Connection.return_value = mock_conn
            mock_conn.do_handshake.side_effect = mock_ssl.WantReadError()
            mock_select.return_value = ([mock_sock], [], [])
            # t0, deadline base, one in-window check, then past the deadline.
            mock_time.side_effect = itertools.chain(
                [0.0, 0.0, 5.0], itertools.repeat(11.0)
            )

            with pytest.raises(SamsungACConnectionError, match="timed out"):
                _dtls().connect()

    def test_close_clears_state(self) -> None:
        """Close releases the connection and socket."""
        transport = _dtls()
        transport._conn = MagicMock()
        transport._sock = MagicMock()

        transport.close()

        assert transport._conn is None
        assert transport._sock is None
        assert transport.connected is False

    def test_close_when_not_connected(self) -> None:
        """Close is safe to call when not connected."""
        transport = _dtls()
        transport.close()
        assert transport.connected is False
