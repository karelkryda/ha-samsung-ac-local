"""Deterministic FSM and worker thread tests for AcSessionService."""

import logging
import time
from collections.abc import Callable

import pytest

from custom_components.samsung_ac_local.api import (
    ACStatus,
    DeviceInfo,
    SamsungACConnectionError,
)
from custom_components.samsung_ac_local.const import HvacMode, Power
from custom_components.samsung_ac_local.service import (
    AcSessionService,
    ServiceConfig,
    ServiceState,
)


class FakeClock:
    """Deterministic monotonic clock."""

    def __init__(self, start: float = 1000.0) -> None:
        """Initialize clock at given start value."""
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += max(0.0, seconds)


class FakeAcClient:
    """In-memory transport double driven by a FakeClock."""

    def __init__(self, clock: FakeClock) -> None:
        """Initialize fake client bound to clock."""
        self.clock = clock
        self.host = "192.168.1.100"
        self.port = 49155
        self.pacing_s = 0.0
        self.coap_timeout = 2.0
        self.post_timeout = 3.0
        self.rx_counter = 0
        self.last_rtt_s = 0.05
        self._connected = False

        self.connect_calls: list[tuple[int, float | None]] = []
        self.close_calls: list[float] = []
        self.connect_script: list[Exception | None] = []
        self.respond_to_polls = True
        self.command_log: list[tuple[str, tuple]] = []
        self.command_result = True
        self.poll_steps_count = 6

    def configure_timeouts(self, coap_timeout: float, post_timeout: float) -> None:
        """Record configured CoAP timeouts."""
        self.coap_timeout = coap_timeout
        self.post_timeout = post_timeout

    @property
    def connected(self) -> bool:
        return self._connected

    def connect_once(self, port: int, timeout: float | None = None) -> None:
        self.connect_calls.append((port, timeout))
        self.clock.advance(0.5)
        outcome = self.connect_script.pop(0) if self.connect_script else None
        if outcome is not None:
            self._connected = False
            raise outcome
        self._connected = True

    def close_local(self) -> None:
        self.close_calls.append(self.clock.now)
        self._connected = False

    def _make_step(self) -> Callable[[ACStatus], None]:
        def _step(st: ACStatus) -> None:
            self.clock.advance(0.05)
            if self.respond_to_polls:
                self.rx_counter += 1
                st.power = Power.ON
                st.hvac_mode = HvacMode.COOL

        return _step

    def poll_steps(self) -> list[tuple[str, Callable[[ACStatus], None]]]:
        return [(f"step_{i}", self._make_step()) for i in range(self.poll_steps_count)]

    def get_device_info(self) -> DeviceInfo:
        self.clock.advance(0.02)
        return DeviceInfo(mac_wifi="AA:BB:CC:DD:EE:FF", model_id="MODEL-X")

    def set_power(self, value: Power) -> bool:
        self.clock.advance(0.02)
        self.command_log.append(("set_power", (value,)))
        return self.command_result


def make_service(**overrides: object):
    clock = FakeClock()
    client = FakeAcClient(clock)
    statuses: list[ACStatus] = []
    offs: list[str] = []
    base = ServiceConfig(
        startup_quiet=0.0,
        poll_interval=10.0,
        post_command_poll_delay=2.0,
        inter_request_delay=0.0,
    )
    params = {**base.__dict__, **overrides}
    cfg = ServiceConfig(**params)
    svc = AcSessionService(client, cfg, clock=clock)
    svc.set_callbacks(on_status=statuses.append, on_unavailable=offs.append)
    return svc, clock, client, statuses, offs


def step_until(
    svc: AcSessionService,
    clock: FakeClock,
    cond: Callable[[AcSessionService], bool],
    max_steps: int = 2000,
) -> bool:
    for _ in range(max_steps):
        if cond(svc):
            return True
        dt = svc.run_step()
        if cond(svc):
            return True
        clock.advance(dt)
    return cond(svc)


def reach_ready(svc: AcSessionService, clock: FakeClock) -> None:
    assert step_until(svc, clock, lambda s: s.state == ServiceState.READY)


def test_config_and_transitions_logged_with_timings(
    caplog: pytest.LogCaptureFixture,
) -> None:
    svc, clock, _c, _st, _offs = make_service(startup_quiet=30.0)
    with caplog.at_level(logging.INFO):
        step_until(svc, clock, lambda s: s.state == ServiceState.READY)
    text = caplog.text
    assert "[AC-Service] CONFIG" in text
    assert "port=49155" in text
    assert "prev_state_time=" in text
    assert "poll_duration=" in text
    assert "rx=" in text


def test_cold_start_sends_zero_packets_during_startup_quiet() -> None:
    svc, clock, client, _st, _offs = make_service(startup_quiet=30.0)
    svc.run_step()  # COLD_INIT -> QUIET_GUARD
    assert svc.state == ServiceState.QUIET_GUARD
    for _ in range(40):
        dt = svc.run_step()
        clock.advance(min(dt, max(0.0, 29.0 - (clock.now - 1000.0))))
        if clock.now - 1000.0 >= 29.0:
            break
    assert clock.now - 1000.0 < 30.0
    assert client.connect_calls == []
    reach_ready(svc, clock)
    assert client.connect_calls[0][0] == 49155


def test_handshake_timeout_backoff_ladder_and_zero_connects_in_quiet(
    caplog: pytest.LogCaptureFixture,
) -> None:
    svc, clock, client, _st, offs = make_service(startup_quiet=0.0)
    client.connect_script = [SamsungACConnectionError("timed out", kind="timeout")] * 5
    expected_pauses = [60.0, 180.0, 300.0, 600.0, 600.0]
    with caplog.at_level(logging.INFO):
        for idx, expected_pause in enumerate(expected_pauses, start=1):
            assert step_until(
                svc,
                clock,
                lambda _s, expected_connects=idx: (
                    len(client.connect_calls) == expected_connects
                    and svc.state == ServiceState.BACKOFF
                ),
            )
            quiet_end = svc.quiet_until_mono
            assert quiet_end - clock.now == pytest.approx(expected_pause)

            # Run steps inside quiet window: zero new handshake attempts.
            while clock.now < quiet_end - 0.5:
                dt = svc.run_step()
                clock.advance(min(dt, max(0.0, quiet_end - 0.2 - clock.now)))
            assert len(client.connect_calls) == idx
            clock.advance(quiet_end - clock.now)
    assert "packets_during_quiet=0" in caplog.text
    assert "next_attempt_at=" in caplog.text
    assert len(offs) >= 1  # deduplicated per offline episode


def test_ssl_protocol_error_forces_minimum_180s_backoff() -> None:
    svc, clock, client, _st, _offs = make_service(startup_quiet=0.0)
    client.connect_script = [
        SamsungACConnectionError("unexpected message", kind="ssl_protocol")
    ]
    assert step_until(svc, clock, lambda s: s.state == ServiceState.BACKOFF)
    assert svc.quiet_until_mono - clock.now >= 180.0


def test_network_unreachable_enters_network_check_state() -> None:
    svc, clock, _c, _st, offs = make_service(
        startup_quiet=0.0, network_retry_interval=30.0
    )
    # Use connect script via client reference captured from svc._client
    svc._client.connect_script = [
        SamsungACConnectionError("no route", kind="network_unreachable")
    ]
    assert step_until(svc, clock, lambda s: s.state == ServiceState.NETWORK_CHECK)
    assert svc.quiet_until_mono - clock.now == pytest.approx(30.0)
    assert len(offs) == 1


def test_ready_emits_status_and_initial_future_completes() -> None:
    svc, clock, _c, statuses, offs = make_service(startup_quiet=0.0)
    reach_ready(svc, clock)
    assert svc.online is True
    assert statuses
    assert offs == []
    assert svc._initial_future.done()
    info, st = svc._initial_future.result(timeout=0)
    assert info.model_id == "MODEL-X"
    assert st.power == Power.ON


def test_offline_commands_rejected_without_sending_packets() -> None:
    svc, clock, client, _st, _offs = make_service(startup_quiet=0.0)
    client.connect_script = [SamsungACConnectionError("timeout", kind="timeout")]
    assert step_until(svc, clock, lambda s: s.state == ServiceState.BACKOFF)
    fut = svc.submit_command("set_power", Power.ON)
    svc.run_step()
    assert fut.done()
    assert fut.result() is False
    assert client.command_log == []


def test_command_past_ttl_is_dropped_and_never_executed() -> None:
    svc, clock, client, _st, _offs = make_service(startup_quiet=0.0, command_ttl=10.0)
    reach_ready(svc, clock)
    fut = svc.submit_command("set_power", Power.OFF)
    clock.advance(11.0)  # waited in queue > TTL (worker may be busy/paused)
    for _ in range(20):
        if fut.done():
            break
        clock.advance(svc.run_step())
    assert fut.result(timeout=0) is False
    assert client.command_log == []


def test_valid_command_executes_in_order_and_polls_after_delay() -> None:
    svc, clock, client, _st, _offs = make_service(
        startup_quiet=0.0, post_command_poll_delay=2.0
    )
    reach_ready(svc, clock)
    client.command_log.clear()
    fut1 = svc.submit_command("set_power", Power.OFF)
    fut2 = svc.submit_command("set_power", Power.ON)
    for _ in range(100):
        if fut1.done() and fut2.done():
            break
        dt = svc.run_step()
        clock.advance(dt)
    assert fut1.result(timeout=0) is True
    assert fut2.result(timeout=0) is True
    assert [entry[1][0] for entry in client.command_log] == [Power.OFF, Power.ON]


def test_single_empty_poll_cycle_degrades_without_unavailable_or_socket_drop() -> None:
    svc, clock, client, _st, offs = make_service(
        startup_quiet=0.0, session_dead_after=60.0, poll_interval=5.0
    )
    reach_ready(svc, clock)
    closes_after_ready = len(client.close_calls)
    client.respond_to_polls = False
    clock.advance(6.0)
    assert step_until(svc, clock, lambda s: s.state == ServiceState.DEGRADED)
    assert svc.online is True
    assert offs == []
    assert len(client.close_calls) == closes_after_ready


def test_complete_silence_past_60s_drops_session_and_notifies_once() -> None:
    svc, clock, client, _st, offs = make_service(
        startup_quiet=0.0, session_dead_after=60.0, poll_interval=5.0
    )
    reach_ready(svc, clock)
    client.respond_to_polls = False
    assert step_until(
        svc, clock, lambda s: s.state == ServiceState.BACKOFF, max_steps=5000
    )
    assert len(offs) == 1
    assert client.close_calls[-1] >= 1000.0
    # Additional steps in same quiet episode never duplicate unavailable callback
    for _ in range(20):
        clock.advance(svc.run_step())
    assert len(offs) == 1


def test_set_poll_interval_live_leaves_session_untouched() -> None:
    svc, clock, client, _st, _offs = make_service(startup_quiet=0.0)
    reach_ready(svc, clock)
    connects, closes = len(client.connect_calls), len(client.close_calls)
    svc.set_poll_interval(45.0)
    assert len(client.connect_calls) == connects
    assert len(client.close_calls) == closes
    assert svc._config.poll_interval == 45.0


def test_transition_never_leaves_stopped_or_stopping() -> None:
    svc, _clock, _c, _st, _offs = make_service(startup_quiet=0.0)
    assert svc.stop(timeout=0.1) is True
    assert svc.state == ServiceState.STOPPED
    svc._transition(ServiceState.READY, "late callback")
    assert svc.state == ServiceState.STOPPED
    assert svc.submit_command("set_power", Power.ON).result(timeout=0) is False


def test_initial_future_resolves_on_later_poll_if_device_info_failed_once() -> None:
    svc, clock, client, _st, _offs = make_service(startup_quiet=0.0)
    attempts = [0]

    def flaky_info() -> DeviceInfo:
        attempts[0] += 1
        if attempts[0] == 1:
            msg = "info timeout"
            raise SamsungACConnectionError(msg, kind="timeout")
        return DeviceInfo(mac_wifi="AA:BB:CC:DD:EE:FF", model_id="MODEL-Y")

    client.get_device_info = flaky_info
    reach_ready(svc, clock)
    assert not svc._initial_future.done()
    clock.advance(11.0)
    assert step_until(svc, clock, lambda _s: svc._initial_future.done(), max_steps=100)
    info, _st = svc._initial_future.result(timeout=0)
    assert info.model_id == "MODEL-Y"


@pytest.mark.asyncio
async def test_real_worker_thread_command_and_clean_stop() -> None:
    cfg = ServiceConfig(
        startup_quiet=0.02,
        poll_interval=0.2,
        inter_request_delay=0.0,
        poll_batch_size=4,
        post_command_poll_delay=0.05,
    )
    clock = FakeClock()
    client = FakeAcClient(clock)
    # Use real monotonic clock for real thread
    svc = AcSessionService(client, cfg)

    # Replace client clock usage by using a real-time advancing helper client
    class RealClient(FakeAcClient):
        def connect_once(self, port: int, timeout: float | None = None) -> None:
            self.connect_calls.append((port, timeout))
            self._connected = True

        def _make_step(self) -> Callable[[ACStatus], None]:
            def _step(st: ACStatus) -> None:
                self.rx_counter += 1
                st.power = Power.ON
                st.hvac_mode = HvacMode.COOL

            return _step

        def set_power(self, value: Power) -> bool:
            self.command_log.append(("set_power", (value,)))
            return True

    rc = RealClient(clock)
    svc = AcSessionService(rc, cfg)
    svc.start()
    try:
        ready = await svc.async_wait_initial_ready(timeout_s=2.0)
        assert ready is not None
        ok = await svc.async_call("set_power", Power.OFF)
        assert ok is True
        assert rc.command_log[0] == ("set_power", (Power.OFF,))
    finally:
        t0 = time.monotonic()
        stopped = svc.stop(timeout=2.0)
        elapsed = time.monotonic() - t0
    assert stopped is True
    assert elapsed < 1.5
    assert svc.state == ServiceState.STOPPED
    assert await svc.async_call("set_power", Power.ON) is False
