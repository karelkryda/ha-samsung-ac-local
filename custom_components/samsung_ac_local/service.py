"""
Lifecycle service for Samsung AC DTLS sessions.

Owns connection state, backoff quiet periods, a single worker thread and a
FIFO command queue with TTL. Pure stdlib orchestration: no Home Assistant
imports, so state transitions can be tested deterministically with an
injected clock and fake client without starting threads.
"""

import asyncio
import concurrent.futures
import queue
import threading
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from time import monotonic
from typing import TYPE_CHECKING

from .api import (
    ACStatus,
    DeviceInfo,
    SamsungACConnectionError,
    SamsungACRequestError,
)
from .const import LOGGER

if TYPE_CHECKING:
    from collections.abc import Callable

_IO_ERRORS = (
    SamsungACConnectionError,
    SamsungACRequestError,
    OSError,
    ValueError,
    TypeError,
    KeyError,
    RuntimeError,
)


class ServiceState(StrEnum):
    """States of the session lifecycle state machine."""

    COLD_INIT = "cold_init"
    QUIET_GUARD = "quiet_guard"
    NETWORK_CHECK = "network_check"
    CONNECTING = "connecting"
    VERIFYING = "verifying"
    READY = "ready"
    DEGRADED = "degraded"
    BACKOFF = "backoff"
    STOPPING = "stopping"
    STOPPED = "stopped"


_QUIET_STATES = frozenset(
    {ServiceState.QUIET_GUARD, ServiceState.BACKOFF, ServiceState.NETWORK_CHECK}
)
_ONLINE_STATES = frozenset({ServiceState.READY, ServiceState.DEGRADED})


@dataclass
class ServiceConfig:
    """Explicit timing parameters logged verbatim at service start."""

    port: int = 49155
    poll_interval: float = 30.0
    coap_response_timeout: float = 2.0
    command_post_timeout: float = 3.0
    inter_request_delay: float = 0.05
    handshake_timeout: float = 8.0
    startup_quiet: float = 30.0
    session_dead_after: float = 60.0
    backoff_ladder: tuple[float, ...] = (60.0, 180.0, 300.0, 600.0)
    network_retry_interval: float = 30.0
    command_ttl: float = 10.0
    poll_batch_size: int = 3
    post_command_poll_delay: float = 3.0


@dataclass
class _Command:
    """Queued user command with creation timestamp."""

    method: str
    args: tuple
    future: concurrent.futures.Future
    enqueued_mono: float


def _backoff_for(ladder: tuple[float, ...], fail_streak: int) -> float:
    """Return backoff quiet duration for consecutive failure count."""
    idx = min(max(fail_streak - 1, 0), len(ladder) - 1)
    return ladder[idx]


def _fmt_clock_after(after_seconds: float) -> str:
    """Return local wall-clock HH:MM:SS for a moment `after_seconds` from now."""
    dt = datetime.now(UTC).astimezone() + timedelta(seconds=after_seconds)
    return dt.strftime("%H:%M:%S")


class AcSessionService:
    """
    Single-owner session service running the FSM in one dedicated thread.

    All socket operations happen on one worker thread in FIFO order: queued
    user commands are drained before background polling, stale commands past
    ``command_ttl`` are dropped without execution, and offline commands are
    rejected immediately with zero packets sent to the AC.
    """

    def __init__(
        self,
        client: object,
        config: ServiceConfig,
        *,
        clock: Callable[[], float] | None = None,
        initial_fail_streak: int = 0,
        initial_quiet_s: float | None = None,
    ) -> None:
        """Initialize service (does not start worker thread or callbacks)."""
        self._client = client
        self._config = config
        self._on_status_cb: Callable[[ACStatus], None] | None = None
        self._on_unavailable_cb: Callable[[str], None] | None = None
        self._clock = clock or monotonic
        self.fail_streak = initial_fail_streak

        quiet = (
            config.startup_quiet
            if initial_quiet_s is None
            else max(0.0, initial_quiet_s)
        )

        self._state = ServiceState.COLD_INIT
        self._state_since = self._clock()
        self._initial_quiet_s = quiet
        self._quiet_until = 0.0
        self._next_poll_due = 0.0
        self._last_rx_mono: float | None = None
        self._empty_cycles = 0

        self._queue: queue.Queue[_Command] = queue.Queue()
        self._stop_event = threading.Event()
        self._wake = threading.Event()
        self._thread: threading.Thread | None = None

        self._status: ACStatus | None = None
        self._device_info: DeviceInfo | None = None

        self._batch_steps: list[tuple[str, Callable]] = []
        self._batch_status: ACStatus | None = None
        self._batch_rx_start = 0
        self._batch_t0 = 0.0

        self._offline_notified = False
        self._connect_attempts = 0
        self._poll_cycles = 0
        self.last_error_reason = ""
        self.last_socket_close_mono = 0.0
        self.last_connect_duration_s: float | None = None
        self.last_poll_duration_s: float | None = None

        self._initial_future: concurrent.futures.Future = concurrent.futures.Future()

        client.configure_timeouts(
            config.coap_response_timeout, config.command_post_timeout
        )
        client.pacing_s = config.inter_request_delay

    @property
    def state(self) -> ServiceState:
        """Return current FSM state."""
        return self._state

    @property
    def device_info(self) -> DeviceInfo | None:
        """Return last fetched device info (None before first successful read)."""
        return self._device_info

    @property
    def online(self) -> bool:
        """Return True when session is online (READY or DEGRADED)."""
        return self._state in _ONLINE_STATES

    @property
    def quiet_until_mono(self) -> float:
        """Return monotonic timestamp when current quiet period ends."""
        return self._quiet_until

    def set_callbacks(
        self,
        *,
        on_status: Callable[[ACStatus], None] | None = None,
        on_unavailable: Callable[[str], None] | None = None,
    ) -> None:
        """Attach or replace status callbacks."""
        self._on_status_cb = on_status
        self._on_unavailable_cb = on_unavailable

    def start(self) -> None:
        """Start the dedicated worker thread once."""
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._run_loop,
            name=f"ac-session-service-{self._config.port}",
            daemon=True,
        )
        self._thread.start()

    def stop(self, timeout: float = 5.0) -> bool:
        """
        Stop worker thread promptly, closing socket locally (no shutdown).

        Args:
            timeout: Maximum seconds to join worker thread.

        Returns:
            True if worker thread exited within timeout.

        """
        if self._state not in (ServiceState.STOPPING, ServiceState.STOPPED):
            self._state = ServiceState.STOPPING
            self._state_since = self._clock()
            LOGGER.info(
                "[AC-Service] STOP requested: closing socket locally, "
                "join timeout=%.1fs",
                timeout,
            )
        self._stop_event.set()
        self._wake.set()
        self._client.close_local()
        self.last_socket_close_mono = self._clock()

        thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=timeout)
        alive = thread is not None and thread.is_alive()
        self._fail_all_pending_commands("service stopped")
        if not alive:
            self._state = ServiceState.STOPPED
        self._log_timing("stop completed", thread_alive_after_join=alive)
        return not alive

    def set_poll_interval(self, seconds: float) -> None:
        """Update poll interval live without reconnecting session."""
        old = self._config.poll_interval
        self._config.poll_interval = seconds
        self._next_poll_due = self._clock() + seconds
        self._wake.set()
        LOGGER.info(
            "[AC-Service] poll interval changed %.1fs -> %.1fs (session untouched)",
            old,
            seconds,
        )

    def submit_command(self, method: str, *args: object) -> concurrent.futures.Future:
        """
        Enqueue a user command for FIFO execution on worker thread.

        Args:
            method: Command method name on client.
            *args: Positional arguments for method.

        Returns:
            concurrent.futures.Future resolving to method result (bool).

        """
        fut: concurrent.futures.Future = concurrent.futures.Future()
        if self._stop_event.is_set():
            fut.set_result(False)
            return fut
        task = _Command(
            method=method,
            args=tuple(args),
            future=fut,
            enqueued_mono=self._clock(),
        )
        self._queue.put(task)
        self._wake.set()
        return fut

    async def async_call(self, method: str, *args: object) -> object:
        """
        Submit a command to the service queue and await result without HA pool threads.

        Args:
            method: Name of command method on client (e.g. set_power).
            *args: Positional arguments passed to method.

        Returns:
            Method result (typically bool) or False if rejected/timed out.

        """
        fut = self.submit_command(method, *args)
        loop = asyncio.get_running_loop()
        try:
            return await asyncio.wait_for(
                asyncio.wrap_future(fut, loop=loop),
                timeout=self._config.command_ttl + 20.0,
            )
        except TimeoutError:
            fut.cancel()
            LOGGER.warning("[AC-Service] async_call wait timed out for %s", method)
            return False

    async def async_wait_initial_ready(
        self, timeout_s: float
    ) -> tuple[DeviceInfo, ACStatus] | None:
        """
        Await first ready snapshot with device info, or return None on timeout.

        Args:
            timeout_s: Max seconds to wait.

        Returns:
            Tuple of (device_info, status) or None if not ready within timeout.

        """
        try:
            return await asyncio.wait_for(
                asyncio.wrap_future(self._initial_future), timeout=timeout_s
            )
        except TimeoutError:
            return None

    def _run_loop(self) -> None:
        """Worker thread loop executing deterministic steps until stopped."""
        while not self._stop_event.is_set():
            try:
                dt = self.run_step()
            except _IO_ERRORS as err:
                LOGGER.warning("[AC-Service] recoverable step error: %s", err)
                self._client.close_local()
                self.last_socket_close_mono = self._clock()
                self._enter_backoff(f"step IO error: {err}")
                dt = 0.5
            self._wake.clear()
            if dt > 0 and not self._stop_event.is_set():
                self._wake.wait(dt)

        self._client.close_local()
        self.last_socket_close_mono = self._clock()
        self._fail_all_pending_commands("service stopped")
        self._state = ServiceState.STOPPED

    def _transition(
        self, new_state: ServiceState, reason: str, extra: str = ""
    ) -> None:
        """Record and log FSM state transition with previous state duration."""
        if self._state in (ServiceState.STOPPING, ServiceState.STOPPED):
            return
        now = self._clock()
        prev = self._state
        spent = now - self._state_since
        self._state = new_state
        self._state_since = now
        tail = f" | {extra}" if extra else ""
        LOGGER.info(
            "[AC-Service] %s -> %s | %s%s | prev_state_time=%.2fs",
            prev.value,
            new_state.value,
            reason,
            tail,
            spent,
        )

    def _log_timing(self, label: str, **kv: object) -> None:
        """Log a service timing event with structured key=value pairs."""
        kv_text = " ".join(f"{k}={v}" for k, v in kv.items())
        LOGGER.info("[AC-Service] %s | %s", label, kv_text)

    def _backoff_duration(self) -> float:
        """Return backoff quiet seconds for current fail_streak."""
        return _backoff_for(self._config.backoff_ladder, self.fail_streak)

    def _enter_backoff(self, reason: str, force_min: float = 0.0) -> None:
        """Close socket locally and enter BACKOFF quiet period."""
        self._client.close_local()
        self.last_socket_close_mono = self._clock()
        pause = max(self._backoff_duration(), force_min)
        self._quiet_until = self._clock() + pause
        self._batch_steps = []
        self._batch_status = None
        next_at = _fmt_clock_after(pause)
        self._transition(
            ServiceState.BACKOFF,
            f"backoff quiet: {reason}",
            extra=(
                f"quiet_planned={pause:.1f}s next_attempt_at={next_at} "
                f"fail_streak={self.fail_streak} packets_during_quiet=0"
            ),
        )
        self._notify_unavailable(f"{reason} (pause {pause:.0f}s until {next_at})")

    def _enter_network_check(self, reason: str) -> None:
        """Enter NETWORK_CHECK quiet state for unreachable router/LAN."""
        self._client.close_local()
        self.last_socket_close_mono = self._clock()
        pause = self._config.network_retry_interval
        self._quiet_until = self._clock() + pause
        self._batch_steps = []
        self._batch_status = None
        next_at = _fmt_clock_after(pause)
        self._transition(
            ServiceState.NETWORK_CHECK,
            f"network unreachable: {reason}",
            extra=f"retry_interval={pause:.1f}s next_check_at={next_at}",
        )
        self._notify_unavailable(f"network unreachable until {next_at}")

    def _notify_unavailable(self, reason: str) -> None:
        """Notify listener of offline transition once per offline episode."""
        if self._offline_notified:
            return
        self._offline_notified = True
        if self._on_unavailable_cb is not None:
            try:
                self._on_unavailable_cb(reason)
            except RuntimeError, ValueError:
                LOGGER.warning("[AC-Service] on_unavailable callback raised")

    def _emit_status(self, status: ACStatus) -> None:
        """Deliver status snapshot to callback safely."""
        if self._on_status_cb is None:
            return
        try:
            self._on_status_cb(status)
        except RuntimeError, ValueError:
            LOGGER.warning("[AC-Service] on_status callback raised")

    def _fail_all_pending_commands(self, reason: str) -> None:
        """Resolve all queued command futures with False and debug log reason."""
        count = 0
        while True:
            try:
                task = self._queue.get_nowait()
            except queue.Empty:
                break
            if not task.future.done():
                task.future.set_result(False)
                count += 1
        if count:
            LOGGER.debug(
                "[AC-Service] failed %d pending commands (%s)",
                count,
                reason,
            )

    def _drain_reject_commands_offline(self, context: str) -> int:
        """Reject queued commands immediately without any network packets."""
        rejected = 0
        while True:
            try:
                task = self._queue.get_nowait()
            except queue.Empty:
                break
            if not task.future.done():
                task.future.set_result(False)
                rejected += 1
        if rejected:
            LOGGER.info(
                "[AC-Service] rejected %d offline commands immediately "
                "(%s state=%s, 0 packets sent)",
                rejected,
                context,
                self._state.value,
            )
        return rejected

    def run_step(self) -> float:
        """
        Execute one deterministic FSM step and return seconds to next wakeup.

        Can be called directly in tests with an injected fake clock.
        """
        if self._stop_event.is_set():
            self._client.close_local()
            self.last_socket_close_mono = self._clock()
            self._fail_all_pending_commands("stopped")
            self._state = ServiceState.STOPPED
            return 0.0

        if self._state == ServiceState.COLD_INIT:
            self._log_config_once()
            self._quiet_until = self._clock() + self._initial_quiet_s
            self._transition(
                ServiceState.QUIET_GUARD,
                "initial startup quiet guard",
                extra=f"quiet_planned={self._initial_quiet_s:.1f}s",
            )
            if self._initial_quiet_s <= 0:
                return 0.0
            return max(0.05, min(self._initial_quiet_s, 0.5))

        handlers: dict[ServiceState, Callable[[], float]] = {
            ServiceState.QUIET_GUARD: self._step_quiet,
            ServiceState.BACKOFF: self._step_quiet,
            ServiceState.NETWORK_CHECK: self._step_quiet,
            ServiceState.CONNECTING: self._step_connect,
            ServiceState.VERIFYING: self._step_verify,
            ServiceState.READY: self._step_online,
            ServiceState.DEGRADED: self._step_online,
        }
        handler = handlers.get(self._state)
        if handler is None:
            return 0.0
        return float(handler())

    def _log_config_once(self) -> None:
        """Log explicit timing configuration and start offsets."""
        c = self._config
        LOGGER.info(
            "[AC-Service] CONFIG port=%d poll_interval=%.1fs coap_timeout=%.2fs "
            "post_timeout=%.2fs pacing=%.3fs handshake_timeout=%.1fs "
            "startup_quiet=%.1fs initial_quiet=%.1fs session_dead_after=%.1fs "
            "backoff_ladder=%s network_retry=%.1fs command_ttl=%.1fs "
            "fail_streak_init=%d poll_batch=%d",
            c.port,
            c.poll_interval,
            c.coap_response_timeout,
            c.command_post_timeout,
            c.inter_request_delay,
            c.handshake_timeout,
            c.startup_quiet,
            self._initial_quiet_s,
            c.session_dead_after,
            c.backoff_ladder,
            c.network_retry_interval,
            c.command_ttl,
            self.fail_streak,
            c.poll_batch_size,
        )

    def _step_quiet(self) -> float:
        """Handle QUIET_GUARD / BACKOFF / NETWORK_CHECK wait."""
        self._drain_reject_commands_offline("quiet pause")
        remaining = self._quiet_until - self._clock()
        if remaining <= 0:
            self._transition(
                ServiceState.CONNECTING,
                "quiet period elapsed",
                extra=f"actual_quiet={self._clock() - self._state_since:.2f}s",
            )
            return 0.0
        return max(0.01, min(remaining, 0.5))

    def _step_connect(self) -> float:
        """One single DTLS handshake attempt on configured port."""
        self._connect_attempts += 1
        attempt_no = self._connect_attempts
        port = self._config.port
        t0 = self._clock()
        try:
            self._client.connect_once(port=port, timeout=self._config.handshake_timeout)
        except SamsungACConnectionError as err:
            duration = self._clock() - t0
            self.last_connect_duration_s = duration
            self.last_error_reason = str(err)
            kind = getattr(err, "kind", "timeout")
            self.fail_streak += 1
            if kind == "network_unreachable":
                self._enter_network_check(str(err))
            else:
                force_min = 180.0 if kind == "ssl_protocol" else 0.0
                self._enter_backoff(
                    f"connect failed in {duration:.2f}s kind={kind}",
                    force_min=force_min,
                )
            LOGGER.info(
                "[AC-Service] connect attempt #%d FAILED in %.2fs "
                "(kind=%s, fail_streak=%d, err=%s)",
                attempt_no,
                duration,
                kind,
                self.fail_streak,
                err,
            )
            return 0.0
        except (OSError, RuntimeError, ValueError) as err:
            duration = self._clock() - t0
            self.last_connect_duration_s = duration
            self.last_error_reason = str(err)
            self.fail_streak += 1
            self._enter_backoff(f"connect IO error in {duration:.2f}s: {err}")
            LOGGER.info(
                "[AC-Service] connect attempt #%d FAILED in %.2fs "
                "(IO error, fail_streak=%d)",
                attempt_no,
                duration,
                self.fail_streak,
            )
            return 0.0

        duration = self._clock() - t0
        self.last_connect_duration_s = duration
        self._transition(
            ServiceState.VERIFYING,
            f"DTLS handshake ok in {duration:.2f}s on port {port}",
            extra=f"attempt_no={attempt_no}",
        )
        return 0.0

    def _start_poll_batch(self, base: ACStatus | None) -> None:
        """Initialize a cooperative poll batch cycle."""
        self._batch_steps = list(self._client.poll_steps())
        self._batch_status = base if base is not None else ACStatus()
        self._batch_rx_start = self._client.rx_counter
        self._batch_t0 = self._clock()

    def _step_verify(self) -> float:
        """Verify session answers cooperatively, then enter READY."""
        if not self._batch_steps and self._batch_status is None:
            self._start_poll_batch(None)

        self._step_poll_batch()
        if self._batch_steps:
            return 0.0

        now = self._clock()
        duration = now - self._batch_t0
        self.last_poll_duration_s = duration
        self._poll_cycles += 1
        rx = int(self._client.rx_counter - self._batch_rx_start)
        status = self._batch_status
        self._batch_status = None
        if status is not None:
            self._status = status

        if rx <= 0 or self._status is None:
            self.fail_streak += 1
            self._enter_backoff(f"verify failed: 0 responses in {duration:.2f}s")
            return 0.0

        self._last_rx_mono = now
        self._empty_cycles = 0
        self.fail_streak = 0
        self._offline_notified = False
        self._ensure_device_info()
        self._next_poll_due = now + self._config.poll_interval

        self._transition(
            ServiceState.READY,
            "session verified and answering",
            extra=f"poll_duration={duration:.2f}s rx={rx}",
        )
        self._maybe_resolve_initial()
        if self._status is not None:
            self._emit_status(self._status)
        return self._config.poll_interval

    def _ensure_device_info(self) -> None:
        """Fetch device_info once when missing; never raise out of worker."""
        if self._device_info is not None:
            return
        try:
            self._device_info = self._client.get_device_info()
        except _IO_ERRORS as err:
            LOGGER.warning("[AC-Service] get_device_info failed: %s", err)

    def _maybe_resolve_initial(self) -> None:
        """Resolve initial ready future once both status and device_info exist."""
        if (
            self._device_info is not None
            and self._status is not None
            and not self._initial_future.done()
        ):
            self._initial_future.set_result((self._device_info, self._status))

    def _step_online(self) -> float:
        """Process command queue first, then cooperative poll batches."""
        now = self._clock()
        if not self._queue.empty():
            self._execute_one_command(now)
            if not self._queue.empty():
                return 0.0

        if self._batch_steps:
            self._step_poll_batch()
            if self._batch_steps:
                return 0.0
            return self._finish_poll_cycle()

        if now < self._next_poll_due:
            return max(0.05, min(self._next_poll_due - now, 5.0))

        self._start_poll_batch(self._status)
        self._step_poll_batch()
        if self._batch_steps:
            return 0.0
        return self._finish_poll_cycle()

    def _execute_one_command(self, now: float) -> None:
        """Run at most one queued command with TTL and offline guards."""
        try:
            task = self._queue.get_nowait()
        except queue.Empty:
            return
        if task.future.done() or task.future.cancelled():
            return

        waited = now - task.enqueued_mono
        if waited > self._config.command_ttl:
            LOGGER.warning(
                "[AC-Service] command %s dropped: waited %.2fs in queue "
                "> TTL %.2fs (never sent)",
                task.method,
                waited,
                self._config.command_ttl,
            )
            task.future.set_result(False)
            return

        if not self.online or not self._client.connected:
            LOGGER.info(
                "[AC-Service] command %s rejected "
                "(offline/state=%s, waited=%.2fs, 0 packets)",
                task.method,
                self._state.value,
                waited,
            )
            task.future.set_result(False)
            return

        t0 = self._clock()
        fn = getattr(self._client, task.method, None)
        ok: object = False
        if fn is None:
            self.last_error_reason = f"unknown method {task.method}"
            LOGGER.error("[AC-Service] unknown command method %s", task.method)
        else:
            try:
                ok = fn(*task.args)
            except _IO_ERRORS as err:
                ok = False
                self.last_error_reason = str(err)
                LOGGER.warning("[AC-Service] command %s failed: %s", task.method, err)
        duration = self._clock() - t0
        LOGGER.info(
            "[AC-Service] command %s -> %s | exec=%.2fs waited_in_queue=%.2fs state=%s",
            task.method,
            bool(ok),
            duration,
            waited,
            self._state.value,
        )
        if ok:
            self._next_poll_due = min(
                self._next_poll_due,
                self._clock() + self._config.post_command_poll_delay,
            )
        if not task.future.done():
            task.future.set_result(bool(ok))

    def _step_poll_batch(self) -> None:
        """Execute up to poll_batch_size poll steps cooperatively."""
        taken = 0
        status = self._batch_status
        if status is None:
            return
        while self._batch_steps and taken < self._config.poll_batch_size:
            name, step = self._batch_steps.pop(0)
            try:
                step(status)
            except _IO_ERRORS as err:
                LOGGER.debug("[AC-Service] poll step %s error: %s", name, err)
            taken += 1

    def _finish_poll_cycle(self) -> float:
        """Finish cooperative poll cycle and compute delay to next event."""
        now = self._clock()
        duration = now - self._batch_t0
        self.last_poll_duration_s = duration
        self._poll_cycles += 1
        rx = int(self._client.rx_counter - self._batch_rx_start)
        status = self._batch_status
        self._batch_status = None
        self._batch_steps = []
        if status is not None:
            self._status = status

        if rx > 0:
            self._last_rx_mono = now
            self._empty_cycles = 0
            self._offline_notified = False
            prev = self._state
            if prev != ServiceState.READY:
                self._transition(
                    ServiceState.READY,
                    "responses received again",
                    extra=f"poll_duration={duration:.2f}s rx={rx}",
                )
            self._ensure_device_info()
            self._maybe_resolve_initial()
            if self._status is not None:
                self._emit_status(self._status)
            self._next_poll_due = self._clock() + self._config.poll_interval
            LOGGER.info(
                "[AC-Service] poll #%d OK | duration=%.2fs next_poll_in=%.1fs",
                self._poll_cycles,
                duration,
                self._config.poll_interval,
            )
            return max(0.05, min(self._next_poll_due - self._clock(), 5.0))

        self._empty_cycles += 1
        last_rx = (
            self._last_rx_mono if self._last_rx_mono is not None else self._batch_t0
        )
        no_rx_for = now - last_rx
        dead_limit = self._config.session_dead_after
        if no_rx_for >= dead_limit:
            self.fail_streak += 1
            self.last_error_reason = (
                f"no responses for {no_rx_for:.1f}s (empty_cycles={self._empty_cycles})"
            )
            self._enter_backoff(
                f"session silent {no_rx_for:.1f}s >= limit {dead_limit:.1f}s "
                f"(empty_cycles={self._empty_cycles}, cycle_took={duration:.2f}s)"
            )
            self._next_poll_due = self._clock() + self._config.poll_interval
            return max(0.05, min(self._quiet_until - self._clock(), 0.5))

        if self._state != ServiceState.DEGRADED:
            self._transition(
                ServiceState.DEGRADED,
                "empty poll cycle (session kept open, no unavailable flap)",
                extra=(
                    f"poll_duration={duration:.2f}s no_rx_for={no_rx_for:.1f}s "
                    f"session_dead_after={dead_limit:.1f}s "
                    f"empty_cycles={self._empty_cycles}"
                ),
            )
        else:
            LOGGER.info(
                "[AC-Service] poll #%d empty | duration=%.2fs "
                "no_rx_for=%.1fs/%.1fs empty_cycles=%d",
                self._poll_cycles,
                duration,
                no_rx_for,
                dead_limit,
                self._empty_cycles,
            )
        self._next_poll_due = self._clock() + self._config.poll_interval
        return max(0.05, min(self._next_poll_due - self._clock(), 5.0))
