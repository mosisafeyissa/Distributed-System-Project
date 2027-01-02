# Domain Event Contracts (`contracts/events/`)

This directory contains the JSON Schema (Draft 2020-12) contracts and valid example payloads for all nine v1 domain events specified in **LLD v0.2** (§§5.4, 6.4, 7.5, 8.1) and **Sprint Plan v0.3** (T11).

## Files

- `envelope.v1.json` — shared v1 event envelope schema and reusable `$defs`.
- `<event-type>.v1.json` — one schema per event type referencing `envelope.v1.json`.
- `examples/valid/<event-type>.v1.json` — one valid example envelope per event type for contract and consumer tests.

All `$ref` links are resolved locally/offline against the files in this directory; no network fetch is required.

## Event Catalog & Broker Topology (LLD v0.2 §8.1)

| Event Type (`routing_key`) | Exchange (`topic`, durable) | Producer | Bound Consumer Queues |
|---|---|---|---|
| `load.matched` | `matching.events` | Matching | `shipment-event.q.in`, `escrow.q.in` |
| `load.cancelled` | `matching.events` | Matching | `escrow.q.in` |
| `shipment.milestone.recorded` | `shipment.events` | Shipment-event | `shipment-event.q.projector` |
| `delivery.confirmed` | `shipment.events` | Shipment-event | `escrow.q.in` (via `delivery.*`) |
| `delivery.disputed` | `shipment.events` | Shipment-event | `escrow.q.in` (via `delivery.*`) |
| `delivery.failed` | `shipment.events` | Shipment-event | `escrow.q.in` (via `delivery.*`) |
| `escrow.released` | `escrow.events` | Escrow | `shipment-event.q.in` |
| `escrow.refunded` | `escrow.events` | Escrow | `matching.q.in` (`HOLD_EXPIRED` only), `shipment-event.q.in` |
| `reconciliation.mismatch` | `escrow.events` | Escrow | **None** (alert and finance view, LLD v0.2 §8.1) |

`reconciliation.mismatch` intentionally has no bound consumer queue.

## Contract Notes & Runtime-Only Checks

- **UUIDs:** `envelope.v1.json#/$defs/uuid` accepts standard hyphenated UUIDs including both **UUID v4** (default primary keys and event IDs) and **UUID v5** (deterministic `delivery.confirmed` timeout events: `uuid5(shipmentId, "confirmed-timeout")`, LLD v0.2 §6.5). Non-hyphenated UUID strings are accepted by Python's `UUID()` at runtime but intentionally rejected by the frozen JSON Schema contract.
- **Nullable fields:** Only `load.matched.data.brokerId` and `reconciliation.mismatch.data.settlementId` are nullable.
- **Additional properties:** Both the envelope and every event `data` object set `additionalProperties: false`, matching `libs/platform/freight_platform/events.py`.
- **Timestamps:** `envelope.v1.json#/$defs/utcTimestamp` enforces `format: "date-time"` (validated with `FormatChecker` via `jsonschema[format]` / `rfc3339-validator`) together with a UTC offset pattern (`Z`, `+00:00`, or `-00:00`, optional fractional seconds, `T`/`t` separator). Invalid calendar dates (e.g. `2026-02-30T10:00:00Z`, `2026-02-29T12:00:00Z`) and invalid clock values are rejected. Lowercase `z` is rejected to match `events.py`. Note: Python's `datetime.fromisoformat()` also accepts a space separator (`2026-12-14 10:32:11Z`), whereas RFC 3339 `date-time` requires `T`/`t`.
- **Monetary & sequence bounds:** Monetary `*Minor` fields are strict integers `0..2^63-1`, except `escrow.refunded.data.amountMinor` which requires `>= 1`. `sequenceNo` is a strict integer `1..2^31-1`.
- **Milestone coupling:** In `shipment.milestone.recorded`, `type` is in `{CUSTOMS_CLEARED, CUSTOMS_HOLD}` if and only if `stream == "CUSTOMS"`.
- **Regex end-of-input hardening:** Patterns in `envelope.v1.json` (`type`, `uuid`, `utcTimestamp`, and `correlationId`) use the ECMA-262-compatible absolute end-of-input assertion `(?![\s\S])` rather than `$` or Python-only `\Z`, so trailing `\n`, `\r`, `\r\n`, U+2028, and U+2029 cannot bypass validation in either ECMA-262 or Python's `re` engine.
- **Runtime-only checks:** `libs/platform/freight_platform/events.py` remains the runtime validator. It additionally enforces:
  1. `str.isprintable()` on `producer` (JSON Schema checks `minLength: 1` only, with no fixed enum or max length).
  2. Strict Python `type(value) is int` (JSON Schema Draft 2020-12 treats mathematically integral JSON numbers such as `1.0` or `version: 1.0` as `integer`, whereas Python's runtime validator rejects `float`).
  3. Heuristic credential-leak rejection regex on `correlationId`, `producer`, and free-text `delivery.disputed.data.reason` (Python regex semantics are not duplicated in ECMA-262 JSON Schema patterns).
  Producers must still avoid placing secrets or personal names in free-text fields.

## Governance

After T11 tags `contracts-v1`, any change to a schema under `contracts/events/` requires approval from the producer's owner and every consumer's owner (Sprint Plan v0.3 §8.6).
