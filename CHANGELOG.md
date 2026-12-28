# Changelog

## 0.5.2 — 2026-12-22

Promoted to a stable release on 2026-12-28 with the original tag and unchanged installation files.

- Keep local telemetry independent of broker writes. Bound queued frames, preserve MQTT acknowledgements on fallback and enable TCP_NODELAY.
- Add an optional cloud watchdog, off by default. It retries only on a fresh station session, protects incomplete readings and limits forced disconnects to three per 15 minutes. Each retry interrupts local readings until the next complete sample.
- Add a disabled-by-default Cloud proxy diagnostic sensor with passive MQTT round-trip time. Preserve existing entity IDs, consent, history settings and the previous diagnostic attributes when available.
- Update English, Italian and Ukrainian options, test cloud failure and recovery, and add Marketplace validation.
- Thanks to [SteAltHAux in #4](https://github.com/citroale90/ha-bluetti-local/pull/4) for the watchdog, proxy diagnostics, socket options, Ukrainian translations and PR30V2 field feedback.

## 0.5.1 — 2026-12-18 (preview)

- Add opt-in compact history. Keep packet metadata on diagnostics and suppress repeated identical measurement events without reconnecting the station.
- Retain the current proxy setting, entity IDs and independent field expiration.

## 0.5.0 — 2026-12-18 (preview)

- Keep Wi-Fi readings local by default. Add an optional per-station app proxy with separate consent for data transmission and remote control. Traffic to BLUETTI uses TCP 18760 without TLS.
- Continue local decoding if the broker is unreachable, silent or disconnected. Never reconnect the broker halfway through a station session.
- Support PR30V2 and EL30V2, reject inconsistent models, preserve existing entity IDs and use entry-scoped Home Assistant device lookup.
- Add the US hostname to local DNS, Ukrainian translations and actual integration version in diagnostics.
- Thanks to [stone-rob in #2](https://github.com/citroale90/ha-bluetti-local/pull/2) for the US hostname and [SteAltHAux in #3](https://github.com/citroale90/ha-bluetti-local/pull/3) for the PR30V2 report, app proxy proposal and Ukrainian translation adapted here.

## 0.4.2 - 2026-12-16 (preview)

- Handle the low-byte rollover of EL30V2 0x01xx report cycles for numeric telemetry, AC/DC indicators and discovered fields.
- Keep the 90-second freshness rule and reject duplicate, late, mixed and ambiguous reports.
- Add regression tests for two consecutive rollovers, lost packets and delayed fragments.

## 0.4.1 — 2026-11-03 (preview)

- Localize all 23 entity names in English and Italian using Home Assistant's translation catalogs.
- Preserve existing entity IDs, user names, and charging mode state values.

## 0.4.0 — 2026-11-03 (preview)

- Discover all 19 known readable EL30V2 fields from fresh reports, for up to 23 entities including totals and diagnostics.
- Discover new fields after setup and restore known entities through the Home Assistant registry.
- Track freshness per field and count service messages separately from malformed reports.

## 0.3.1 — 2026-11-03 (preview)

- Restore read-only AC/DC enabled indicators from explicit registers 2011/2012. Zero watts does not imply an output is disabled.
- Separate status freshness, CRC/cycle validation and reconnect invalidation; output reports never renew numeric or watchdog freshness.
- Retain all existing numeric entity identifiers and automatic networking behavior. No control commands added.
- 95 isolated tests; five recorded frames compared with the existing BLE decoder, plus all four synthetic on/off combinations. Physical output switching was not performed.

## 0.3.0 — 2026-11-03 (preview)

- Close accepted MQTT/DNS clients before waiting for listeners, preventing reload/shutdown stalls with an active connection.
- Direct DNS mode for a separate HA host, using an existing resolver or an UPS-only built-in DNS listener on port 53.
- Guided DNS setup without router privileges; MQTT remains embedded in the integration.
- No additional Internet filter or permanent firewall/DNS changes.
- Runtime-only lifecycle: stop/reload/disable/remove cleans up routing tables, with serialized removal and cancellation handling. No startup rules or external runtime service.
- 82 isolated tests and real kernel tests of separate-host DNS/MQTT and scoped router redirects; physical-device Direct DNS validation remains pending.


## 0.2.1 — 2026-11-03 (preview)

- Explicit Home Assistant stop cleanup also covers setup cancelled before its background verification starts.
- Direct cancellation rolls back newly created, unverified rules. Confirmed rules still survive a full Home Assistant restart.
- 75 isolated tests, including actual Home Assistant stop-event handling.


## 0.2.0 — 2026-11-03 (preview)

- Optional automatic network setup inside the integration for a supported Linux router.
- Native configuration/options flow with capability checks, interface selection and explicit scope confirmation.
- Embedded nfnetlink routing: no external helper, command, service, broker or new package.
- Dedicated, owned UPS-only rules with atomic creation, idempotence, ownership checks and removal.
- Verification of two new reports, rollback of unverified changes and scoped data-connection recovery.
- Native 30-second rule reconciliation and redacted routing diagnostics.
- Close and reconnect stale data sessions even when MQTT keepalives continue; valid new reports renew the deadline.
- Existing entries retain Manual mode and unchanged telemetry identifiers.
- 73 isolated tests plus real synthetic DNS/MQTT routing checks in isolated Linux namespaces.
- Live automatic-mode migration verified after removal of the previous manual rules and integration reload; existing monitoring entity identifiers retained.


## 0.1.1 — 2026-11-03 (preview)

First public preview for EL30V2 with IoT firmware 8024.14.

- Read-only local MQTT telemetry, CRC validation and coherent report cycles.
- Eight measurement sensors, last-valid-sample timestamp and connection sensor.
- Freshness expiry and reconnect handling, including replacement of half-open sockets.
- Local UDP/TCP DNS for the bootstrap gateway and observed European broker names.
- Vendor bootstrap timestamp format, independently checked with a synthetic identifier.
- Separate integration domain, Italian/English configuration strings and bundled brand icons.
- HACS custom-repository metadata, setup instructions and reproducible isolated tests.

Validated with Home Assistant 2026.10.4: 53 isolated integration tests and real readings after restart and config-entry reload. Other device models, firmware versions, regions and long-term operation remain unverified.
