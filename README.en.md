# BLUETTI Local Wi-Fi for Home Assistant

[Documentazione italiana](README.md) · [Network setup](docs/network.md)

**[Version 0.5.2](https://github.com/citroale90/ha-bluetti-local/releases/tag/v0.5.2)** supports the Elite 30 V2 (EL30V2) and Premium 30 V2 (PR30V2). Home Assistant receives local Wi-Fi measurements. This integration is derived in part from BLUETTI 1.0.5 and uses its own `bluetti_local` domain.

## Compact history

Use **Configure → History → Reduce history writes** to keep packet timestamps, cycles and counters on diagnostic entities. With identical repeated readings only 2 of 23 entities updated in the test. Actual value changes, CRC checks and the 90-second freshness rule remain active.

This option is off by default for compatibility. Before enabling it, move references to `last_successful_poll`, `report_cycle` and `valid_samples` from measurement entities to diagnostics. Use Last valid sample for the timestamp of the last complete report. Each field still expires independently.

## Local use and the BLUETTI app

**The proxy is off on new installs and upgrades from 0.4.2.** In this mode the integration is read-only, needs no account or Bluetooth, and sends no telemetry to BLUETTI or third parties. The remote app may show the station offline.

To use the app alongside local Wi-Fi readings, open **Settings → Devices & services → BLUETTI Local Wi-Fi → Configure → BLUETTI app and cloud** for the relevant station.

1. Enable the Wi-Fi proxy. Choose the BLUETTI server actually used by your station. Leave the proxy off if unsure.
2. Read and confirm the warning. **The proxy is bidirectional.** It forwards device authentication, identifiers and measurements to the selected server over TCP 18760 without TLS encryption. The app can send commands, including output changes. Home Assistant continues reading locally. The integration does not ask for your app password.
3. To return to local operation, turn the option off and save. Permission applies to one station and survives restarts. Saving network settings revokes it. Switching modes closes the data connection and readings may briefly become unavailable.

The receiver decodes local samples without waiting for cloud writes. If the broker is unreachable, misses an acknowledgement within five seconds or cannot keep up with the bounded queue, the receiver completes outstanding acknowledgements locally. It retries the cloud only in a fresh station session. See the [network guide](docs/network.md).

### Optional recovery and diagnostics in 0.5.2

**For continuous local readings, leave the watchdog blank or set it to `0`.** It stays off on upgrade, including when you already enabled the app proxy in 0.5.1. Existing cloud consent stays in place.

To recover the app automatically, open **BLUETTI app and cloud** and enter delays in minutes, for example `1, 5, 15, 60`. Use a decimal point. Each delay can range from `0.05` to `1440`. The last delay repeats until the broker accepts the MQTT connection. Editing delays reschedules recovery during local fallback and leaves a healthy cloud connection open.

Each forced attempt **closes the station data connection**. Local readings become unavailable until a new complete sample arrives. Recovery waits for a valid sample, automatic network verification and any partial numeric sample to complete or expire. The receiver limits forced retries to three per station in 15 minutes while loaded. Disabling the proxy or saving local network settings clears the watchdog.

Enable **Cloud proxy** in the device’s disabled entities to see the connection state, broker, passive MQTT round-trip time and last incoming publication when available. A publication may be automated. **Last valid sample** retains `cloud_proxy_state` and, when available, `last_cloud_publication` for existing automations. Up to 23 entities remain active by default.

**Isolation limit.** Disabling the proxy prevents forwarding by Home Assistant. Firmware may still access the Internet independently, for instance when automatic rules are removed. A permanent Internet block requires a separate router policy for the station.

The proxy is experimental. [SteAltHAux](https://github.com/citroale90/ha-bluetti-local/pull/4) reported daily use of 0.5.1 on a PR30V2 with the app and cloud integration. The 0.5.2 tests use simulated stations and brokers. Recovery times and stability on hardware remain to be verified.

## Earlier tests on 0.4.2

The EL30V2 sends a report about every 30 seconds. When the counter rolled from 511 to 256, earlier versions discarded fresh reports and marked the telemetry offline after 90 seconds. Version 0.4.2 accepts the rollover and keeps the 90-second freshness rule.

On 16 December 2026, 118 tests passed in an isolated Home Assistant 2026.12.2 environment. A live EL30V2 showed continuous telemetry across reports 510 → 511 → 256 → 257. Earlier tests covered IoT firmware 8024.14 and Home Assistant 2026.10.4. Other models, firmware versions, regions and long-term reliability remain unverified. This project is independent of BLUETTI.

Setup, options, all entity names, and charging mode labels are available in English, Italian and Ukrainian. Home Assistant handles language selection. Upgrading preserves existing entity IDs and custom names.

## What it provides

- Battery percentage, AC/DC output power, grid/DC input power and grid voltage.
- Read-only AC/DC output enable indicators from registers 2011 and 2012.
- Total input/output power calculated from the same complete report.
- A last-valid-sample timestamp and a local telemetry connection sensor.
- Availability based on a live connection and a complete, CRC-checked report no older than 90 seconds.
- Bundled brand icons served locally by Home Assistant.

The output indicators report explicit 0/1 register values, independently of wattage. Enabled at zero watts remains enabled. Each complete status report has its own CRC, cycle and 90-second freshness; it cannot renew numeric telemetry or watchdog freshness. Missing/stale reports and a reconnect without a new report leave those indicators unavailable. Unsupported flag values are ignored without renewing freshness.

### Continuous entity discovery

Version 0.4.0 automatically recognizes **all 19 readable fields in the known EL30V2 profile**. The previous 12 entities retain their IDs. Additional entities are created after two valid, distinct report cycles, including fields first received after startup. With all fields observed, the integration exposes **23 entities**: 19 readings, two derived totals and two connection diagnostics.

Additional fields cover remaining time, AC/DC ECO enable states, ECO shutdown durations and power thresholds, charging mode, Power Lifting, and reported model/serial diagnostics. Settings are represented only as sensors or binary sensors. Remaining time follows the device's generic estimate in hours; it is not classified as charge/discharge time.

Discovery runs continuously without a reload or manual entity definitions. HA's native entity registry retains identities, user names and disabled settings across reload/restart. Values are not cached: restored entities remain unavailable until new data arrives. Each field expires independently after 90 seconds; optional reports never renew core telemetry or watchdog freshness.

**Reports contain numeric registers, not self-describing entity metadata.** Discovery is limited to the verified `profile.py` map. Unknown registers and unsupported values do not become guessed entities; new fields/models need a verified profile. Diagnostics expose known observed/confirmed/fresh field keys, without values, serials or raw packets.

The map is cross-checked with [the EL30V2 reference](https://github.com/Patrick762/bluetti-bt-lib/blob/main/bluetti_bt_lib/devices/el30v2.py) and passive Wi-Fi reports: **19 fields, 87 matching comparisons, at least four distinct cycles per field**. Decoding is independently implemented without a runtime BLE dependency. Version 0.4.0 passes **114 isolated tests** in HA 2026.10.4, covering late discovery, reload persistence, user-disabled entities and independent field expiry. Physical validation reads existing states without toggling outputs.

There are no writable AC/DC output switches, firmware actions, reboot commands or automatic shutdown services. With the proxy off, the component only emits bootstrap and MQTT transport acknowledgements. Enabling the proxy allows remote commands via the app.

## Install

[Open BLUETTI Local Wi-Fi in Home Assistant](https://my.home-assistant.io/redirect/hacs_repository/?owner=citroale90&repository=ha-bluetti-local&category=integration)

Open **Settings → Marketplace** in Home Assistant 2026.11 or newer, or HACS in 2026.10.4. Search for **BLUETTI Local Wi-Fi**. If it is missing, add `https://github.com/citroale90/ha-bluetti-local` as a custom repository of type **Integration**. Download **BLUETTI Local Wi-Fi** and restart Home Assistant.

For a manual installation, copy `custom_components/bluetti_local` into your Home Assistant configuration's `custom_components` directory and restart Home Assistant.

Then open **Settings → Devices & services → Add integration → BLUETTI Local Wi-Fi**. Enter a device name, the numeric device serial with or without the `EL30V2` or `PR30V2` prefix, the UPS's reserved IPv4 address, a local IPv4 address belonging to the Home Assistant host, and the receiver ports:

| Setting | Default |
| --- | --- |
| Local data receiver | TCP 18760 |
| UPS-only DNS receiver | UDP/TCP 25354 |

## Network setup inside the integration

Choose **Automatic** if Home Assistant runs on the Linux router used by the UPS, shares its network namespace, and already has `NET_ADMIN`. Select the incoming LAN interface and confirm the displayed UPS-only scope. The component then manages its own three routing rules directly through the Linux kernel. **No router helper, external script, systemd service, MQTT broker, SSH account or additional package is installed.**

The receiver starts before the rules. Two new CRC-checked reports must arrive within three minutes; otherwise newly created rules are removed. If an existing cloud socket prevents reconnection, the component may expire only the UPS’s TCP/18760 connection-tracking entries. It never flushes connection tracking globally. Confirmed rules are rechecked every 30 seconds and restored after an external firewall reload, using Home Assistant’s scheduler.

The setup flow checks privileges and the local listening address before applying anything. HACS cannot grant kernel privileges or configure a separate router. Automatic mode is therefore **not universal plug-and-play**: on unsupported installations choose **Manual**, which preserves the previous behavior and uses rules configured on your router. See the [network guide](docs/network.md).

Stopping, reloading, disabling or removing the integration deletes its owned rules, including verified rules. Cancelling the background task cleans up its policy too. No startup firewall block is installed. Automatic mode retains the original vendor address in DNS answers, allowing the UPS to attempt its original route after redirects are removed. A forced process termination that cannot run cleanup may leave rules in the kernel until explicit cleanup or host restart. External manual rules remain independent.

The validated topology runs Home Assistant Container with host networking on a Linux router. A separate Home Assistant host or Docker bridge network may require additional routing or SNAT; these topologies have not been validated. Do not apply the example unchanged to them.

A data socket is also closed after 90 seconds without a new complete report, even if MQTT keepalives continue. Only the data session reconnects; no UPS output or power action is performed.

## Direct DNS with a stock router

Choose **Direct DNS** to receive MQTT on a separate Home Assistant host without router DNAT or NET_ADMIN. Reserve the UPS/receiver addresses; the receiver must be reachable on TCP **18760**.

- **External DNS:** configure an existing local resolver to rewrite the five observed BLUETTI gateway/broker names below to the Home Assistant IPv4 address. Ensure these names do not retain cloud AAAA answers. No built-in DNS socket is opened. Scope rewrites to this UPS where supported; global rewrites may affect other BLUETTI units.
- **Built-in DNS:** the component listens on UDP/TCP **53** and returns its local receiver address. The port must be free, bindable and reachable from the LAN. Assign this DNS **only to the UPS**, using a per-device DHCP setting. It only serves that source address and those five names: do not assign it as the whole home's DNS or put a router DNS proxy in front of it.

The integration does not reconfigure an arbitrary router's DHCP/DNS. Confirm those settings in its guided flow, then verify two fresh complete reports. No external MQTT broker is needed. Home Assistant OS/container networking and DNS-port exposure still require checking; HACS cannot grant privileges or publish ports.

External DNS rewrites survive unloading the integration. Cloud fallback while HA is off depends on those settings and the UPS cache, and is not guaranteed by Direct DNS. This integration does not impose a general Internet block.

A separate-host, direct-DNS topology passed real DNS/MQTT and reconnection checks in isolated Linux namespaces. Physical EL30V2 validation uses Automatic mode; Direct DNS on the physical UPS has not yet been validated.

## Reconnection and offline operation

The local DNS receiver supports the observed gateway/broker names `gw.bluettipower.com`, `gwpry.bluettipower.com`, `iotus.bluettipower.com`, `iotde.bluettipower.com` and `iot.bluettipower.com`, without an upstream DNS dependency. Supporting the historical generic broker alone is insufficient after a full reconnect.

The returned routing address is `47.254.169.86`; the UPS-only router DNAT keeps the connection local. Keeping the original routing address also avoids leaving a private receiver address cached in the UPS when reverting to its original network path.

The bootstrap response matches the observed vendor timestamp format, UTC minus eight hours. This affects only the wire handshake. Home Assistant telemetry timestamps remain normal UTC and are displayed in Home Assistant's configured timezone.

With local routing enabled and the proxy off, the BLUETTI cloud app may show the device offline. Reverting requires removing the dedicated data and DNS rules and closing/reloading the local connection. No UPS power interruption is required for this network change.

## Validated behavior and limits

The original transport passed 53 isolated integration tests and real telemetry checks. Version 0.3.0 passes **82 isolated integration tests**, plus a real Linux namespace test of UDP/TCP DNS, MQTT routing, client isolation, idempotence, scoped connection expiry and rule removal. Live validation on 3 November confirmed automatic mode, fresh real UPS readings after removal of the old manual rules, and successful integration reload. The tests cover framing, CRC, incomplete/replayed/stale reports, socket reconnection, local DNS and Home Assistant entity lifecycle. No UPS output change or power-loss test was performed.

Existing automations must use the new entity identifiers or be migrated explicitly. Missing/stale readings are unavailable, not zero battery or proof of a blackout. This repository does not include a host shutdown watchdog or the separate Bluetooth library fixes.

The observed MQTT transport is unencrypted and intended for a trusted LAN. Source-IP filtering and report CRC are not cryptographic authentication. Do not expose the listeners to the internet. MQTT CONNECT credentials are handled only in memory; raw payloads and credentials are not logged. Component diagnostics redact identifiers and addresses.

## Run the tests

On a Linux host with a Home Assistant image already present:

```bash
bash tools/test-in-homeassistant.sh
```

Or select an existing local image explicitly:

```bash
HA_IMAGE=ghcr.io/home-assistant/home-assistant:2026.10.4 bash tools/test-in-homeassistant.sh
```

The test container has no network access, no devices, a read-only root filesystem and no mount of your running Home Assistant configuration. The script does not pull images.

## License and attribution

Code is MIT licensed. Original BLUETTI copyright notices are retained; see [LICENSE](LICENSE), [NOTICE](NOTICE) and [provenance.json](provenance.json). Brand images remain the property of their respective owners; their source is recorded in [BRAND.md](custom_components/bluetti_local/BRAND.md).
