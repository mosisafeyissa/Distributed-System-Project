"""T11 contract tests for frozen v1 event JSON Schemas (LLD v0.2 §8.1)."""

import copy
import json
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID, uuid4, uuid5

import pytest
from freight_platform.consumer import QUEUE_BINDINGS
from freight_platform.events import (
    EVENT_EXCHANGES,
    EVENT_TYPES,
    make_envelope,
    validate_envelope,
)
from jsonschema import Draft202012Validator, ValidationError
from referencing import Registry, Resource

ROOT = Path(__file__).resolve().parents[2]
EVENTS_DIR = ROOT / "contracts" / "events"
EXAMPLES_DIR = EVENTS_DIR / "examples" / "valid"
DEFINITIONS_PATH = ROOT / "infra" / "compose" / "definitions.json"


def _load_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _build_registry_and_schemas() -> tuple[Registry, dict[str, dict]]:
    schemas: dict[str, dict] = {}
    resources = []
    for path in sorted(EVENTS_DIR.glob("*.v1.json")):
        schema = _load_json(path)
        schemas[path.name] = schema
        resources.append((schema["$id"], Resource.from_contents(schema)))
    registry = Registry().with_resources(resources)
    return registry, schemas


REGISTRY, SCHEMAS = _build_registry_and_schemas()


def _validator(event_type: str) -> Draft202012Validator:
    schema = SCHEMAS[f"{event_type}.v1.json"]
    return Draft202012Validator(
        schema,
        registry=REGISTRY,
        format_checker=Draft202012Validator.FORMAT_CHECKER,
    )


def _assert_both_reject(event_type: str, payload: dict) -> None:
    with pytest.raises(ValidationError):
        _validator(event_type).validate(payload)
    with pytest.raises(ValueError):
        validate_envelope(payload)


def _assert_both_accept(event_type: str, payload: dict) -> None:
    _validator(event_type).validate(payload)
    assert validate_envelope(payload) == payload


def _example(event_type: str) -> dict:
    return copy.deepcopy(_load_json(EXAMPLES_DIR / f"{event_type}.v1.json"))


@pytest.mark.req("T11")
def test_all_schemas_are_valid_draft_2020_12():
    assert "envelope.v1.json" in SCHEMAS
    for _name, schema in SCHEMAS.items():
        Draft202012Validator.check_schema(schema)


@pytest.mark.req("T11")
def test_exact_one_schema_and_example_per_event_type():
    expected_files = {f"{event_type}.v1.json" for event_type in EVENT_TYPES}
    actual_event_schemas = set(SCHEMAS) - {"envelope.v1.json"}
    actual_examples = {path.name for path in EXAMPLES_DIR.glob("*.v1.json")}
    assert len(EVENT_TYPES) == 9
    assert actual_event_schemas == expected_files
    assert actual_examples == expected_files


@pytest.mark.req("LLD-8.1")
@pytest.mark.parametrize("event_type", sorted(EVENT_TYPES))
def test_valid_examples_pass_schema_and_runtime_validator(event_type: str):
    _assert_both_accept(event_type, _example(event_type))


@pytest.mark.req("LLD-8.1")
@pytest.mark.parametrize("event_type", sorted(EVENT_TYPES))
def test_make_envelope_outputs_pass_schema(event_type: str):
    sample = _example(event_type)
    built = make_envelope(
        event_type,
        sample["producer"],
        sample["data"],
        correlation_id=sample["correlationId"],
    )
    _assert_both_accept(event_type, built)


@pytest.mark.req("LLD-6.5")
def test_delivery_confirmed_accepts_uuid5_timeout_event_id():
    shipment_id = uuid4()
    timeout_event_id = uuid5(shipment_id, "confirmed-timeout")
    assert timeout_event_id.version == 5
    event = make_envelope(
        "delivery.confirmed",
        "shipment-event",
        {
            "shipmentId": str(shipment_id),
            "loadId": str(uuid4()),
            "awardId": str(uuid4()),
            "confirmedBy": "TIMEOUT",
            "confirmedAt": "2026-12-15T14:19:58Z",
        },
        event_id=timeout_event_id,
        occurred_at=datetime(2026, 12, 15, 14, 20, 0, tzinfo=UTC),
    )
    _assert_both_accept("delivery.confirmed", event)
    assert UUID(_example("delivery.confirmed")["eventId"]).version == 4


@pytest.mark.req("LLD-8.1")
def test_nullable_fields_and_non_null_variants():
    matched = _example("load.matched")
    matched["data"]["brokerId"] = None
    _assert_both_accept("load.matched", matched)
    matched["data"]["brokerId"] = str(uuid4())
    _assert_both_accept("load.matched", matched)
    for field in ("loadId", "awardId", "bidId", "shipperId", "truckOwnerId"):
        candidate = _example("load.matched")
        candidate["data"][field] = None
        _assert_both_reject("load.matched", candidate)

    mismatch = _example("reconciliation.mismatch")
    mismatch["data"]["settlementId"] = None
    _assert_both_accept("reconciliation.mismatch", mismatch)
    mismatch["data"]["settlementId"] = str(uuid4())
    _assert_both_accept("reconciliation.mismatch", mismatch)
    mismatch["data"]["mismatchId"] = None
    _assert_both_reject("reconciliation.mismatch", mismatch)

    confirmed = _example("delivery.confirmed")
    for field in ("shipmentId", "loadId", "awardId"):
        candidate = copy.deepcopy(confirmed)
        candidate["data"][field] = None
        _assert_both_reject("delivery.confirmed", candidate)


@pytest.mark.req("LLD-8.1")
def test_invalid_uuids_in_payload_fields_rejected():
    for event_type, field in (
        ("load.matched", "loadId"),
        ("load.matched", "brokerId"),
        ("shipment.milestone.recorded", "eventId"),
        ("delivery.disputed", "openedBy"),
        ("escrow.released", "holdId"),
        ("reconciliation.mismatch", "settlementId"),
    ):
        for bad_uuid in ("not-a-uuid", f"{uuid4()}\n", f"{uuid4()}\r\n"):
            candidate = _example(event_type)
            candidate["data"][field] = bad_uuid
            _assert_both_reject(event_type, candidate)


@pytest.mark.req("LLD-8.1")
@pytest.mark.parametrize(
    "stamp",
    [
        "2026-12-14T10:32:11Z",
        "2026-12-14T10:32:11.123456Z",
        "2026-12-14T10:32:11+00:00",
        "2026-12-14T10:32:11-00:00",
        "2026-12-14T10:32:11.5+00:00",
        "2024-02-29T12:00:00Z",
    ],
)
def test_accepted_utc_timestamp_formats_match_runtime(stamp: str):
    event = _example("load.cancelled")
    event["occurredAt"] = stamp
    _assert_both_accept("load.cancelled", event)


@pytest.mark.req("LLD-8.1")
def test_space_separator_timestamp_runtime_vs_rfc3339_difference():
    # RFC 3339 date-time requires T/t; Python 3.12 fromisoformat() also accepts space.
    event = _example("load.cancelled")
    event["occurredAt"] = "2026-12-14 10:32:11Z"
    with pytest.raises(ValidationError):
        _validator("load.cancelled").validate(event)
    assert validate_envelope(event) == event


@pytest.mark.req("LLD-8.1")
@pytest.mark.parametrize(
    "stamp",
    [
        "yesterday",
        "2026-12-14T10:32:11+03:00",
        "2026-12-14T10:32:11",
        "2026-12-14t10:32:11z",
        "2026-02-29T12:00:00Z",
        "2026-02-30T10:00:00Z",
        "2026-13-01T10:00:00Z",
        "2026-00-10T10:00:00Z",
        "2026-04-31T10:00:00Z",
        "2026-12-14T24:00:00Z",
        "2026-12-14T10:60:00Z",
        "2026-12-14T10:32:60Z",
        "2026-12-14T10:32:11Z\n",
        "2026-12-14T10:32:11Z\r\n",
    ],
)
def test_invalid_or_non_utc_timestamps_rejected(stamp: str):
    event = _example("load.cancelled")
    event["occurredAt"] = stamp
    _assert_both_reject("load.cancelled", event)


@pytest.mark.req("LLD-8.1")
def test_invalid_timestamps_in_payload_fields_rejected():
    for event_type, field in (
        ("shipment.milestone.recorded", "occurredAt"),
        ("delivery.confirmed", "confirmedAt"),
    ):
        for bad_stamp in (
            "2026-02-30T10:00:00Z",
            "2026-12-14T10:32:11+03:00",
            "2026-12-14T10:32:11Z\n",
        ):
            candidate = _example(event_type)
            candidate["data"][field] = bad_stamp
            _assert_both_reject(event_type, candidate)


@pytest.mark.req("LLD-8.1")
def test_envelope_negative_parity():
    base = _example("load.cancelled")
    for bad in (
        base | {"extra": "nope"},
        {k: v for k, v in base.items() if k != "producer"},
        base | {"version": 2},
        base | {"version": True},
        base | {"type": "load.matched"},
        base | {"eventId": "not-a-uuid"},
        base | {"eventId": f"{uuid4()}\n"},
        base | {"eventId": f"{uuid4()}\r\n"},
        base | {"eventId": f"{uuid4()}\u2028"},
        base | {"correlationId": ""},
        base | {"correlationId": "x" * 129},
        base | {"correlationId": "bad\x00id"},
        base | {"correlationId": "abc\n"},
        base | {"correlationId": "abc\r"},
        base | {"correlationId": "abc\u2028"},
        base | {"correlationId": "abc\u2029"},
        base | {"correlationId": "café"},
        base | {"producer": ""},
    ):
        _assert_both_reject("load.cancelled", bad)


@pytest.mark.req("LLD-8.1")
@pytest.mark.parametrize("terminator", ["\n", "\r", "\r\n", "\u2028", "\u2029"])
def test_line_terminators_rejected_at_absolute_end_of_input(terminator: str):
    envelope_validator = Draft202012Validator(
        SCHEMAS["envelope.v1.json"],
        registry=REGISTRY,
        format_checker=Draft202012Validator.FORMAT_CHECKER,
    )
    base = _example("load.cancelled")
    for field in ("type", "eventId", "occurredAt", "correlationId"):
        candidate = copy.deepcopy(base)
        candidate[field] = f"{candidate[field]}{terminator}"
        with pytest.raises(ValidationError):
            envelope_validator.validate(candidate)
        with pytest.raises(ValueError):
            validate_envelope(candidate)


@pytest.mark.req("LLD-8.1")
def test_version_integral_float_runtime_vs_schema_difference():
    # JSON Schema Draft 2020-12 treats 1.0 as mathematically equal to integer 1.
    event = _example("load.cancelled")
    event["version"] = 1.0
    _validator("load.cancelled").validate(event)
    with pytest.raises(ValueError):
        validate_envelope(event)


@pytest.mark.req("LLD-8.1")
def test_producer_non_printable_rejected_at_runtime():
    for bad_producer in ("match\x00ing", "match\ning", "match\ring"):
        event = _example("load.cancelled")
        event["producer"] = bad_producer
        # JSON Schema checks minLength only; printability is enforced by runtime validator.
        _validator("load.cancelled").validate(event)
        with pytest.raises(ValueError):
            validate_envelope(event)


@pytest.mark.req("LLD-8.1")
def test_payload_additional_and_missing_fields_rejected():
    event = _example("load.cancelled")
    extra = copy.deepcopy(event)
    extra["data"]["currency"] = "ETB"
    _assert_both_reject("load.cancelled", extra)

    missing = copy.deepcopy(event)
    del missing["data"]["reason"]
    _assert_both_reject("load.cancelled", missing)


@pytest.mark.req("LLD-8.1")
def test_numeric_bounds_and_strict_integers():
    refund = _example("escrow.refunded")
    for bad in (0, -1, True, False, 1.5, 2**63):
        candidate = copy.deepcopy(refund)
        candidate["data"]["amountMinor"] = bad
        _assert_both_reject("escrow.refunded", candidate)
    refund["data"]["amountMinor"] = 2**63 - 1
    _assert_both_accept("escrow.refunded", refund)

    released = _example("escrow.released")
    for field in ("paidOwnerMinor", "paidBrokerMinor", "remainderMinor"):
        zeroed = copy.deepcopy(released)
        zeroed["data"][field] = 0
        _assert_both_accept("escrow.released", zeroed)
        for bad in (-1, True, False, 0.5, 2**63):
            candidate = copy.deepcopy(released)
            candidate["data"][field] = bad
            _assert_both_reject("escrow.released", candidate)

    milestone = _example("shipment.milestone.recorded")
    for bad in (0, -1, True, 1.5, 2**31):
        candidate = copy.deepcopy(milestone)
        candidate["data"]["sequenceNo"] = bad
        _assert_both_reject("shipment.milestone.recorded", candidate)
    # JSON Schema Draft 2020-12 treats 1.0 as mathematically integral; runtime rejects float.
    integral_float = copy.deepcopy(milestone)
    integral_float["data"]["sequenceNo"] = 1.0
    _validator("shipment.milestone.recorded").validate(integral_float)
    with pytest.raises(ValueError):
        validate_envelope(integral_float)
    milestone["data"]["sequenceNo"] = 2**31 - 1
    _assert_both_accept("shipment.milestone.recorded", milestone)


@pytest.mark.req("LLD-6.1")
def test_milestone_stream_type_coupling():
    base = _example("shipment.milestone.recorded")
    for stream, mtype in (
        ("TRANSPORT", "LOADED"),
        ("TRANSPORT", "CHECKPOINT"),
        ("TRANSPORT", "ARRIVED"),
        ("TRANSPORT", "DELIVERED"),
        ("CUSTOMS", "CUSTOMS_CLEARED"),
        ("CUSTOMS", "CUSTOMS_HOLD"),
    ):
        candidate = copy.deepcopy(base)
        candidate["data"]["stream"] = stream
        candidate["data"]["type"] = mtype
        _assert_both_accept("shipment.milestone.recorded", candidate)

    for stream, mtype in (
        ("CUSTOMS", "LOADED"),
        ("CUSTOMS", "ARRIVED"),
        ("TRANSPORT", "CUSTOMS_CLEARED"),
        ("TRANSPORT", "CUSTOMS_HOLD"),
    ):
        candidate = copy.deepcopy(base)
        candidate["data"]["stream"] = stream
        candidate["data"]["type"] = mtype
        _assert_both_reject("shipment.milestone.recorded", candidate)


@pytest.mark.req("LLD-8.1")
def test_enum_and_free_text_reason_parity():
    bad_enum_cases = [
        ("load.cancelled", "reason", "UNKNOWN"),
        ("delivery.confirmed", "confirmedBy", "ADMIN"),
        ("delivery.failed", "reason", "WEATHER"),
        ("escrow.refunded", "reason", "OTHER"),
        ("reconciliation.mismatch", "kind", "UNKNOWN_KIND"),
        ("shipment.milestone.recorded", "stream", "AIR"),
        ("shipment.milestone.recorded", "type", "LOST"),
    ]
    for event_type, field, bad_value in bad_enum_cases:
        candidate = _example(event_type)
        candidate["data"][field] = bad_value
        _assert_both_reject(event_type, candidate)

    disputed = _example("delivery.disputed")
    for blank in ("", "   ", "\t\n"):
        candidate = copy.deepcopy(disputed)
        candidate["data"]["reason"] = blank
        _assert_both_reject("delivery.disputed", candidate)


@pytest.mark.req("LLD-8.1")
def test_exchange_and_routing_key_parity_with_definitions():
    definitions = _load_json(DEFINITIONS_PATH)
    exchange_names = {item["name"] for item in definitions["exchanges"]}
    assert set(EVENT_EXCHANGES.values()).issubset(exchange_names)

    def _matches(routing_key: str, event_type: str) -> bool:
        rk_parts = routing_key.split(".")
        ev_parts = event_type.split(".")
        if len(rk_parts) != len(ev_parts):
            return False
        return all(r == "*" or r == e for r, e in zip(rk_parts, ev_parts, strict=True))

    def_bindings = [
        (b["source"], b["routing_key"], b["destination"])
        for b in definitions["bindings"]
        if b["source"] != "dlx.events"
    ]
    code_bindings = [
        (exchange, routing_key, queue)
        for queue, pairs in QUEUE_BINDINGS.items()
        for exchange, routing_key in pairs
    ]
    assert set(def_bindings) == set(code_bindings)

    for event_type, exchange in EVENT_EXCHANGES.items():
        matched_queues = {
            dest for src, rk, dest in def_bindings if src == exchange and _matches(rk, event_type)
        }
        if event_type == "reconciliation.mismatch":
            assert matched_queues == set()
        else:
            assert matched_queues, f"Expected at least one binding for {event_type}"


@pytest.mark.req("LLD-8.1")
def test_runtime_only_credential_heuristic_documented():
    disputed = _example("delivery.disputed")
    disputed["data"]["reason"] = "password=secret"
    # JSON Schema intentionally omits Python-only credential regex; runtime rejects it.
    _validator("delivery.disputed").validate(disputed)
    with pytest.raises(ValueError):
        validate_envelope(disputed)
