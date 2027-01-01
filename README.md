# Samsung AC Local

Local control of Samsung OCF air conditioners via DTLS/CoAP - no cloud, no SmartThings dependency after initial pairing.

> [!IMPORTANT]
> This is a personal project built and tested on my own Samsung AC. Support is best effort. I read issues and pull requests, but I can't promise a fix or a feature for every unit. See [LICENSE](LICENSE) for details.

## Features

- Direct local communication over DTLS (encrypted UDP)
- Persistent connection with ~50ms command latency
- Zero-config certificate - just enter the AC's IP address
- Full climate entity (HVAC modes, temperature, fan, swing, presets)
- Celsius and Fahrenheit units, following the unit the AC reports
- WindFree, Sleep, Quiet, Smart, Speed, DryComfort preset modes
- Sensors: outdoor temperature, energy consumption, filter usage, WiFi RSSI
- Switches: display light, beep, air purify, auto-clean
- Binary sensors: cloud connection status, auto-clean activity, freeze wash activity
- Buttons: start/stop auto-clean cycle, start/stop freeze wash

## Requirements

- Samsung OCF air conditioner (WindFree, AR series, etc.)
- AC must have been paired with SmartThings at least once (this provisions the necessary ACL)
- AC on the same local network as Home Assistant

<!-- ha-marketplace:exclude-start -->

## Installation

### Marketplace (recommended)

Requires Home Assistant 2026.11 or newer.

[![Open your Home Assistant instance and open a repository in the Marketplace.](https://my.home-assistant.io/badges/marketplace_repository.svg)](https://my.home-assistant.io/redirect/marketplace_repository/?owner=karelkryda&repository=ha-samsung-ac-local&category=integration)

1. Select this badge, or go to Settings > Marketplace, select Add from link and enter `https://github.com/karelkryda/ha-samsung-ac-local`
2. Install "Samsung AC Local"
3. Restart Home Assistant

### Manual

Copy `custom_components/samsung_ac_local` to your HA `config/custom_components/` directory.

<!-- ha-marketplace:exclude-end -->

## Configuration

[![Open your Home Assistant instance and start setting up a new integration.](https://my.home-assistant.io/badges/config_flow_start.svg)](https://my.home-assistant.io/redirect/config_flow_start/?domain=samsung_ac_local)

1. Go to Settings > Devices & Services > Add Integration
2. Search for "Samsung AC Local"
3. Enter the AC's IP address
4. The integration will test the connection during setup

That's it. No certificate generation or file management needed.

### Options

- **Polling interval** (default 30s): configurable via integration options after setup

## How it works

The integration uses a bundled certificate that authenticates as the Samsung cloud server UUID.
Every Samsung OCF device trusts this UUID after SmartThings pairing. The AC does not verify
certificate chains - it only checks the UUID against its access control list.

After setup, the integration communicates directly with the AC over the local network.
SmartThings cloud control continues to work in parallel.

## Supported models

Tested on Samsung WindFree 2 (AR series) and a WindFree unit with Wi-Fi module `ARA-WW-TP1-22-COMMON` (firmware `ARA-WW-TP1-22-COMMON_11211014`), which listens for DTLS/CoAP on **UDP 49155** (port 49154 on that unit answers plain CoAP with 4.x errors). The default DTLS port is 49155; during initial config flow setup the client tries 49155 first and falls back to 49154 once. Runtime sessions never cycle ports.

Users have reported these firmware variants, and the integration handles how they differ from the EU firmware:

- US WindFree units on the ARA-WW firmware (`TP1X_DA-AC-RAC-01001_0000`)
- `TP2X_RAC_20K` units (firmware `11260324`)
- US FJM multi-zone heads (AR07, AR09 and AR12 `CSFCMWKNCV`)
- WindFree units sold in Brazil (`TP1X_DA-AC-RAC-01011_0000`)

## Session lifecycle and reconnect policy

Embedded Samsung OCF DTLS servers (especially `ARA-WW-TP1-22-COMMON` modules) handle only a limited
session state at a time and can stop answering new DTLS handshakes for ~35-60 minutes after a hard
session drop (power flicker, Wi-Fi outage, or abrupt HA restart) even while ICMP ping still succeeds.
Hammering them with parallel reconnects makes recovery slower and destabilizes the unit.

This integration manages the connection through a single dedicated service, `AcSessionService`
(`service.py`), rather than polling from Home Assistant's shared executor pool:

- **One dedicated worker thread per AC.** All socket I/O, handshakes and polls are serialized on one
  thread owned by the integration. Commands never run concurrently on HA's `SyncWorker` pool.
- **Pure transport in `api.py`.** `connect_once(port)` performs exactly one DTLS handshake with a hard
  deadline. CoAP requests make one send/receive attempt and never reconnect or close the socket on a
  response timeout — session lifecycle belongs entirely to `AcSessionService`.
- **Startup quiet guard and quiet backoff.** After startup (or a reload) the service waits a 30 s
  startup quiet period with zero packets so the AC can boot its Wi-Fi/DTLS stack first. Failed
  handshakes enter quiet backoff following a `60 -> 180 -> 300 -> 600 s` ladder (minimum 180 s on
  `ssl_protocol` errors such as `unexpected message`; `network_unreachable` uses a 30 s network-check
  pause). During quiet windows no packets are sent at all.
- **Tolerant live session monitoring.** While connected, single missed or partial polls put the FSM
  into `DEGRADED` without dropping the session and without marking entities unavailable. Only complete
  silence lasting `session_dead_after` (default 60 s) drops the session into backoff. Partial polls
  merge into the previous status snapshot so missing resources never blank entity attributes.
- **Bounded command queue (FIFO + TTL).** Climate, switch and button commands go through one FIFO queue
  with a 10 s TTL. Expired commands and commands sent while offline are rejected with `False` and send
  zero packets to the AC — no "zombie" commands execute late when a session recovers. Polling runs in
  cooperative batches and checks the command queue between batches so user commands stay responsive.
  After a confirmed write the entities update optimistically (held for 5 s against stale poll replies)
  and the service schedules a reconciliation poll (~3 s later).
- **Prompt, clean shutdown.** `close_local()` closes the UDP socket locally without sending a TLS
  `close_notify` into a possibly dead link. A close-epoch counter and 0.2 s `select()` slices abort a
  hung handshake or receive loop within well under 1 s, even while the AC is unreachable.
- **Non-blocking setup, stable entity IDs.** `async_setup_entry` registers platforms immediately in
  `unavailable` state and starts the service in the background: HA Core bootstrap is never blocked by
  an offline AC, and Home Assistant's `ConfigEntryNotReady` retry timer is never triggered. The service
  reconnects on its own schedule and pushes status to a push-only coordinator when the session is
  verified. Entity `device_id` and cached device info are stored in `entry.data` so `unique_id`s and
  device identifiers stay stable across reloads without creating duplicate entities.
- **Live options update.** Changing the polling interval in integration options applies via
  `service.set_poll_interval()` without reloading the integration or dropping the DTLS session.
- **Visible timings in logs.** With `INFO` logging enabled for `custom_components.samsung_ac_local`,
  every transition logs a `[AC-Service]` line with state duration (`prev_state_time`), planned quiet
  time, exact local `next_attempt_at` (HH:MM:SS), `packets_during_quiet=0` and handshake/poll durations.

### Tested environment for the lifecycle service

- **Air conditioner:** Samsung WindFree, Wi-Fi module `ARA-WW-TP1-22-COMMON`, firmware
  `ARA-WW-TP1-22-COMMON_11211014`, DTLS 1.2 over UDP port `49155`.
- **Home Assistant:** `2026.12.2` (initial deployment, 27 Dec 2026) and `2026.12.3` (verified after a
  Core update on 28 Dec 2026 and over subsequent days), Python 3.14, `pyOpenSSL` + `cbor2==6.3.0`.
- **Live soak result:** operated normally for multiple days. After abrupt module session wedges caused
  by HA restarts the service reconnected on its own once the module recovered (~50-60 min) without
  reloading the integration or restarting HA. Longest continuous single session verified in logs:
  over 1,270 consecutive 30 s poll cycles (each full 17-resource poll taking ~2.5 s).

## Credits

Built on reverse-engineering research of the Samsung OCF protocol, including BLE pairing flow capture and IoTivity protocol analysis.
