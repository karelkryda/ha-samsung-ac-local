# AGENTS.md

## Project Overview

Home Assistant custom integration for local control of Samsung OCF air conditioners via DTLS/CoAP. Bypasses Samsung SmartThings cloud entirely using pyOpenSSL for DTLS transport.

## Architecture

- `service.py` - `AcSessionService`: owns the entire session lifecycle on a single dedicated worker thread (`ac-session-service-<port>`, never HA's shared `SyncWorker` pool). FSM states: `COLD_INIT`, `QUIET_GUARD`, `NETWORK_CHECK`, `CONNECTING`, `VERIFYING`, `READY`, `DEGRADED`, `BACKOFF`, `STOPPING`, `STOPPED`. FIFO command queue with `command_ttl`, cooperative polling in `poll_batch_size` batches checking the queue between batches, deterministic `run_step()` for tests with an injected `clock`. Logs `[AC-Service]` timing lines at INFO (`prev_state_time`, `quiet_planned`, `next_attempt_at`, `packets_during_quiet=0`).
- `__init__.py` - Non-blocking `async_setup_entry`: registers platforms immediately in `unavailable` (`coordinator.push_unavailable_from_service`) and starts `AcSessionService` in the background. Never raises `ConfigEntryNotReady` for transient AC offline and never blocks HA bootstrap. `entity_device_id` and `device_info_cache` are persisted in `entry.data` so `unique_id`s and device identifiers never change across reloads. Status/unavailable callbacks cross from worker thread via `loop.call_soon_threadsafe`. `hass.data[DOMAIN]["service_persist"]` preserves `fail_streak` and quiet timestamps across reloads within one HA process. `_async_options_updated` calls `service.set_poll_interval` live (no reload).
- `api.py` - Pure DTLS/CoAP transport and CBOR codec (`SamsungACClient`). `connect_once(port, timeout)` does exactly one handshake on `port`; `connect(port=None)` (used by `config_flow` only) tries `[self._port, *fallbacks]` once (default order 49155 then 49154) and locks `_auto_port=False` on success. No auto-reconnect, cooldown or port fallback inside `_request_locked` / `get_status`. `close_local()`/`disconnect()` close the UDP socket immediately without TLS shutdown (`close_notify`), closing `_connecting_sock` too and incrementing `_close_epoch`. `_perform_handshake` and `_receive_response` use 0.2 s `select` slices and check `_close_epoch` so external `close_local()` aborts within ~0.2 s. Typed errors: `SamsungACConnectionError` / `SamsungACRequestError` with `kind` (`timeout`, `port_closed`, `network_unreachable`, `ssl_protocol`, `closed_by_peer`, `disconnected`, `reset`). `poll_steps()` exposes individual `_poll_*` steps for cooperative batching; `_poll_*` write fields only when data arrived and `get_status(base)` merges partial results.
- `cert.py` - Bundled self-signed EC certificate with the Samsung cloud server UUID. No external cert files needed.
- `coordinator.py` - Push-only `DataUpdateCoordinator` (`update_interval=None`). `push_status_from_service` / `push_unavailable_from_service` fan out status and offline state. `async_update_optimistic` holds fields for `OPTIMISTIC_HOLD_S` (5 s) so early poll snapshots do not overwrite fresh commands before the unit applies them.
- `climate.py`, `switch.py`, `button.py` - Entities send commands via `await self._service.async_call(...)` (FIFO queue), raising `HomeAssistantError` on `False` and calling `coordinator.async_update_optimistic` on success. They never call `async_add_executor_job` for AC I/O.
- `sensor.py` - 13 sensors (energy, temps, filter, RSSI, timers, freeze wash progress, etc.)
- `binary_sensor.py` - 6 binary sensors (cloud connected, outdoor unit, auto clean active, freeze wash active, AI sleep, mute once).
- `config_flow.py` - Setup flow (host only, `client.connect()` tries 49155 then 49154 once) + options flow (poll interval 5-300 s).
- `const.py` - All enums, resource paths, protocol constants (`DTLS_PORT = 49155`, `DTLS_FALLBACK_PORTS = (49154,)`).
- `data.py` - Typed ConfigEntry runtime data (`client`, `coordinator`, `device_info`, `service`, `device_id`).

## Protocol Details

- Transport: DTLS 1.2 over UDP port 49155 by default (`DTLS_PORT = 49155`; `ARA-WW-TP1-22-COMMON` units listen on 49155 while 49154 answers non-TLS CoAP with 4.x). Fallback port 49154 is only tried once during initial `config_flow` `client.connect()` and is never cycled at runtime. pyOpenSSL `DTLS_CLIENT_METHOD` capped at DTLS 1.2 with `set_max_proto_version` because the AC fails handshakes that offer DTLS 1.3.
- Payload: CoAP (RFC 7252) with CBOR-encoded bodies
- Auth: Self-signed EC cert with Samsung cloud UUID in subject field - device checks UUID against ACL
- Handshake: ~0.5-5s when module is healthy, hard deadline `handshake_timeout` (default 8s); module can wedge after hard session drops and stop answering handshakes for ~35-60 min while ICMP ping still works
- Responses: Some resources use indefinite-length CBOR with 0xFF break codes
- CoAP payload marker found by walking options structure (not naive byte search)

## Key Design Decisions

- Single-owner worker thread instead of HA executor pool: pyOpenSSL DTLS is synchronous; running parallel jobs on HA `SyncWorker` caused overlapping handshakes, cross-thread cooldown collisions and session kills. One thread executing `run_step()` serializes everything and never blocks the HA event loop.
- No hidden reconnects or cooldowns inside `api.py`: the transport executes at most one attempt per call. Quiet windows and the backoff ladder (60/180/300/600 s, `ssl_protocol` minimum 180 s, `network_unreachable` 30 s, startup quiet 30 s) live exclusively in `AcSessionService`. During `QUIET_GUARD`/`BACKOFF`/`NETWORK_CHECK` zero packets are sent and queued commands are rejected with `False` (TTL expiry also returns `False` without sending).
- No `close_notify` on disconnect: sending TLS shutdown into a dead channel can block on embedded modules; `close_local()` closes the socket fd directly to unblock `select`/`recv` immediately and signal workers via `_close_epoch`.
- Resilient live session: a session is dead only after `session_dead_after` (default 60 s) of complete silence (`rx_counter` delta). Empty or partial polls merge into the last known `ACStatus` and put the FSM in `DEGRADED` without `unavailable` flapping.
- Bundled certificate: The Samsung cloud UUID is global (same for all Samsung OCF devices) and provisioned into every device's ACL during SmartThings pairing. The AC does not verify cert chains - it only extracts the UUID and checks ACL.
- Token and MID validation in responses: `_receive_response` skips mismatched tokens and empty ACKs (`TKL=0`) without consuming retries/budget, verifies piggyback ACK MID, and raises `kind="reset"` on CoAP RST for our MID.
- Samsung uses Fahrenheit for outdoor temp in options array despite device locale.
- `_get()` guards against non-dict CBOR responses (firmware quirk, returns None).
- Optimistic state updates: after `_post()` confirms via the service queue, entities apply `async_update_optimistic` immediately and the coordinator holds those fields for 5 s against stale polls. Service schedules a reconciliation poll after `post_command_poll_delay` (default 3 s).
- `_post()` validates: code == "2.04" AND controlResponse present AND (result is True OR errorCode == "unchanged"). Returns bool.
- Some firmwares answer a write with the written keys echoed and no controlResponse. `_post()` accepts a 2.04 reply without controlResponse when it contains at least one written key, ignoring the `x.com.samsung.da.` prefix. Values are not compared because the unit applies writes a few seconds later.

## CoAP Observe (Push) - Discovered, Not Yet Implemented

All 18 resources support CoAP Observe (RFC 7641). Tested:

- AC responds with Observe option in GET+Observe initial response.
- Notifications are NON (non-confirmable) with full resource payload (CBOR).
- Push works across connections (command on connection A triggers notification on connection B).
- Notification contains the real new state (arrives after internal propagation).
- Propagation time: 468-705ms for single resource.

Future enhancement: register Observe on all resources for instant push updates, keep polling as fallback for missed UDP packets. Would require client re-architecture (background listener thread for multiplexing notifications and command responses on same socket).

## Samsung Protocol Quirks

- Values in mode options array are strings (`"0"` not `0`), need `_to_int()`/`_to_float()`.
- `x.com.samsung.da.` prefix on some keys, bare on others - `_samsung_val()` tries both.
- `OutdoorTemp` value is in Fahrenheit, converted to Celsius in client.
- `remotedatacontrol/vs/0` occasionally returns malformed CBOR (0xFF break as payload).
- Fan modes use integer indices (0-4), not string names.
- Some firmwares omit `workingMode` from `mode/vs/0` and report the mode only in the one-element `modes` list.
- Some firmwares name fan-only mode `Wind` instead of `Fan`. The client reads `Wind` as `HvacMode.FAN` and writes `Wind` when `supportedModes` lists `Wind` and not `Fan`.
- Some firmwares ignore `/light/vs/0` and carry the display light as a `Light_` option in `mode/vs/0` with inverted values (`Light_On` means the panel is dark). When the options contain it, the client reads the light from it, skips `/light/vs/0` and writes the inverted option alone.
- Some firmwares report no current mode in `wind/direction/vs/0` and swing through `wind/oscillation/vs/0`, with `vertical` and `horizontal` set to `Swing` or `Fix`. The client reads and writes swing there while `wind/direction/vs/0` has no mode.
- Some firmwares answer 4.04 on `temperature/current/0` and `temperature/desired/0` and keep the current and desired temperatures only in the `temperatures/vs/0` item. After a 4.04 on `temperature/current/0`, the client reads the current temperature from the item and writes the desired one as `{"x.com.samsung.da.items": [{"x.com.samsung.da.id": "0", "x.com.samsung.da.desired": "<temp>"}]}`. Any 2.xx answer switches back, and a failed GET keeps the last decision.
- AC doesn't verify TLS cert chains - only extracts UUID from subject and checks ACL.

## Testing

Run `pytest tests/` from the project root (CI installs `requirements.txt` and runs `pytest tests/`). `tests/test_service.py` drives `AcSessionService.run_step()` directly on a fake clock for deterministic FSM timing tests plus real-thread start/stop tests; `tests/test_init.py` covers non-blocking config entry setup. Tests mock the DTLS socket layer and do not require a live AC (`TestTransportLifecycleGuards` uses a loopback UDP blackhole socket via `socket_enabled` to test `close_local()` interruption).

## Ruff Config

`select = ["ALL"]` with minimal ignores. Python 3.14 target. No `from __future__ import annotations` needed. Tests exempt from S101/SLF001/PLR2004/ANN201/D1xx/D205/D400/D415/TC001-003.
