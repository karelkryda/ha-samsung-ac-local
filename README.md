# Samsung AC Local

Local control of Samsung OCF air conditioners via CoAP over DTLS or TLS - no cloud, no SmartThings dependency after initial pairing.

> [!IMPORTANT]
> This is a personal project built and tested on my own Samsung AC. Support is best effort. I read issues and pull requests, but I can't promise a fix or a feature for every unit. See [LICENSE](LICENSE) for details.

## Features

- Direct local communication over DTLS/UDP or TLS/TCP, auto-detected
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
4. Leave **Transport** on **auto** (it detects DTLS first, then TLS/TCP), and leave **Port** blank to use the default or auto-discover
5. The integration tests the connection during setup

That's it for most units. No certificate generation or file management needed.

> [!NOTE]
> **Transport.** Newer units speak CoAP over **DTLS/UDP** (port 49154). Older units
> (for example ARTIK051) speak CoAP over **TLS/TCP** on a port the AC assigns itself,
> which changes on power cycle. `auto` tries DTLS, then discovers the TCP port with a
> short local scan. On routers with SYN-flood protection that scan can come up empty -
> if it does, set **Transport** to `tcp` and enter the **Port** yourself (find it with
> `nmap -p- <ac-ip>`; it is the single open TLS port). A discovered port is saved, so a
> scan only runs again if that port stops responding.

### Options

- **Polling interval** (default 30s): configurable via integration options after setup

## How it works

The integration uses a bundled certificate that authenticates as the Samsung cloud server UUID.
Every Samsung OCF device trusts this UUID after SmartThings pairing. The AC does not verify
certificate chains - it only checks the UUID against its access control list.

The AC is reached over whichever secure transport its firmware exposes: CoAP over DTLS/UDP,
or CoAP over TLS/TCP (RFC 8323). The transport is auto-detected at setup and the result saved.

After setup, the integration communicates directly with the AC over the local network.
SmartThings cloud control continues to work in parallel.

## Supported models

Tested on Samsung WindFree 2 (AR series) over DTLS/UDP, and on an ARTIK051 unit (`ARTIK051_PRAC_20K`) over TLS/TCP. Should work with any Samsung OCF air conditioner that exposes either transport after SmartThings pairing.

Users have reported these firmware variants, and the integration handles how they differ from the EU firmware:

- US WindFree units on the ARA-WW firmware (`TP1X_DA-AC-RAC-01001_0000`)
- `TP2X_RAC_20K` units (firmware `11260324`)
- US FJM multi-zone heads (AR07, AR09 and AR12 `CSFCMWKNCV`)
- WindFree units sold in Brazil (`TP1X_DA-AC-RAC-01011_0000`)

## Credits

Built on reverse-engineering research of the Samsung OCF protocol, including BLE pairing flow capture and IoTivity protocol analysis.
