"""Signed audit exports and signed retention records (ASGP-86).

Everything here works without the database, so ``python -m app.ops verify-export`` can check an
export offline.

- **Export.** One session's audit events with their chain hashes, the audit head, and the
  retention record if older events were removed, signed with Ed25519 over
  ``EXPORT_DOMAIN + canonical_json(export without "signature")``. The backend signs with its
  current intent signing key; the domain prefix keeps an export from ever being read as an
  intent token (those sign ``"v1." + body``).
- **Retention record ("prune").** When old events of an ended session are removed, the backend
  keeps where the remaining chain starts (``through_sequence`` and the entry hash of the last
  removed event) and how many events were removed, signed with the audit checkpoint key
  (``ASGP_CHECKPOINT_SIGNING_KEY``, not stored in the database). The remaining chain is then
  verified from that point, so removing events never breaks it, and nobody without the
  checkpoint key can hide removed events behind a forged record.
"""

import base64
import binascii
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from typing import Any

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

from app.core.canonical import audit_entry_hash, canonical_json

EXPORT_FORMAT = "asgp-audit-export"
EXPORT_VERSION = 1
EXPORT_DOMAIN = b"asgp-audit-export/v1\n"
PRUNE_VERSION = 1
PRUNE_DOMAIN = b"asgp-audit-prune/v1\n"
GENESIS_HASH = "0" * 64

EVENT_FIELDS = (
    "event_id",
    "action_id",
    "session_id",
    "sequence",
    "tool_name",
    "safe_parameters",
    "outcome",
    "reason_codes",
    "risk_before",
    "risk_after",
    "finding_codes",
    "stage_timings_ms",
    "previous_hash",
    "entry_hash",
    "created_at",
    "intent_anchor_hash",
    "decided_by",
    "actor",
    "action_risk",
)


def utc_text(value: datetime) -> str:
    """The timestamp text the audit hash uses (UTC, ``Z``)."""
    value = value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)
    return value.isoformat().replace("+00:00", "Z")


def public_key_text(key: Ed25519PrivateKey | Ed25519PublicKey) -> str:
    public = key.public_key() if isinstance(key, Ed25519PrivateKey) else key
    raw = public.public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    return base64.b64encode(raw).decode("ascii")


def load_public_key(value: str) -> Ed25519PublicKey:
    try:
        return Ed25519PublicKey.from_public_bytes(base64.b64decode(value.strip(), validate=True))
    except (binascii.Error, ValueError) as error:
        raise ValueError("not a base64 Ed25519 public key") from error


def _verify(public_key: Ed25519PublicKey, signature_b64: object, message: bytes) -> bool:
    try:
        public_key.verify(base64.b64decode(str(signature_b64), validate=True), message)
    except (binascii.Error, ValueError, InvalidSignature):
        return False
    return True


# Retention records


def prune_message(record: Mapping[str, Any]) -> bytes:
    fields = (
        "version",
        "session_id",
        "through_sequence",
        "last_hash",
        "event_count",
        "pruned_at",
        "public_key",
    )
    return PRUNE_DOMAIN + canonical_json({name: record[name] for name in fields})


def sign_prune(
    key: Ed25519PrivateKey,
    *,
    session_id: str,
    through_sequence: int,
    last_hash: str,
    event_count: int,
    pruned_at: datetime,
) -> dict[str, Any]:
    record: dict[str, Any] = {
        "version": PRUNE_VERSION,
        "session_id": session_id,
        "through_sequence": through_sequence,
        "last_hash": last_hash,
        "event_count": event_count,
        "pruned_at": utc_text(pruned_at),
        "public_key": public_key_text(key),
    }
    record["signature"] = base64.b64encode(key.sign(prune_message(record))).decode("ascii")
    return record


def prune_problems(
    record: Mapping[str, Any], session_id: str, trusted_key: Ed25519PublicKey | None
) -> list[str]:
    """Why a retention record cannot be trusted; empty when it can."""
    if trusted_key is None:
        return [
            "older events were removed by retention; checking that needs the audit checkpoint "
            "public key (ASGP_CHECKPOINT_PUBLIC_KEY)"
        ]
    try:
        if record["version"] != PRUNE_VERSION or record["session_id"] != session_id:
            return ["the retention record does not belong to this session"]
        if record["public_key"] != public_key_text(trusted_key):
            return ["the retention record was not signed with the audit checkpoint key"]
        if not _verify(trusted_key, record["signature"], prune_message(record)):
            return ["the retention record signature is invalid"]
        if not (
            int(record["through_sequence"]) >= 1
            and int(record["event_count"]) == int(record["through_sequence"])
        ):
            return ["the retention record is inconsistent"]
    except (KeyError, TypeError, ValueError):
        return ["the retention record is malformed"]
    return []


# Chain check shared by the database verifier and the offline export verifier


def chain_problems(
    events: list[Mapping[str, Any]],
    *,
    start_sequence: int = 1,
    start_hash: str = GENESIS_HASH,
    label: Callable[[Mapping[str, Any]], str] = lambda event: str(event["event_id"]),
) -> tuple[list[str], str]:
    """Problems in a chain of events, and the hash it ends on."""
    problems: list[str] = []
    expected_previous, expected_sequence = start_hash, start_sequence
    for event in events:
        name = label(event)
        if event["sequence"] != expected_sequence:
            problems.append(f"Sequence gap at event {name}")
        if event["previous_hash"] != expected_previous:
            problems.append(f"Previous hash mismatch at event {name}")
        created_at = event["created_at"]
        if isinstance(created_at, str):
            created_at = datetime.fromisoformat(created_at.replace("Z", "+00:00"))
        calculated = audit_entry_hash(
            event_id=str(event["event_id"]),
            action_id=str(event["action_id"]),
            session_id=str(event["session_id"]),
            sequence=event["sequence"],
            tool_name=event["tool_name"],
            safe_parameters=event["safe_parameters"],
            outcome=str(event["outcome"]),
            reason_codes=list(event["reason_codes"]),
            risk_before=event["risk_before"],
            risk_after=event["risk_after"],
            finding_codes=list(event["finding_codes"]),
            stage_timings_ms=event["stage_timings_ms"],
            previous_hash=event["previous_hash"],
            created_at=created_at,
            intent_anchor_hash=event.get("intent_anchor_hash"),
            decided_by=event.get("decided_by"),
            actor=event.get("actor"),
            action_risk=event.get("action_risk"),
        )
        if calculated != event["entry_hash"]:
            problems.append(f"Entry hash mismatch at event {name}")
        expected_previous = event["entry_hash"]
        expected_sequence += 1
    return problems, expected_previous


# Exports


def export_message(export: Mapping[str, Any]) -> bytes:
    return EXPORT_DOMAIN + canonical_json({k: v for k, v in export.items() if k != "signature"})


def sign_export(export: dict[str, Any], key: Ed25519PrivateKey, kid: str) -> dict[str, Any]:
    signed = dict(export)
    signed["signature"] = {
        "algorithm": "Ed25519",
        "kid": kid,
        "public_key": public_key_text(key),
        "value": base64.b64encode(key.sign(export_message(export))).decode("ascii"),
    }
    return signed


def verify_export(
    export: Mapping[str, Any],
    public_key: Ed25519PublicKey,
    checkpoint_public_key: Ed25519PublicKey | None = None,
) -> list[str]:
    """Every problem with an export, checked without the database; empty when it verifies.

    ``public_key`` is the backend's intent signing public key, obtained separately (for example
    ``GET /api/v1/intents/public-key``); the key inside the export is not trusted on its own.
    ``checkpoint_public_key`` is needed only when retention removed older events.
    """
    try:
        if export.get("format") != EXPORT_FORMAT or export.get("version") != EXPORT_VERSION:
            return ["not an ASGP audit export (format or version)"]
        signature = export["signature"]
        if signature.get("algorithm") != "Ed25519":
            return ["unsupported signature algorithm"]
        if signature.get("public_key") != public_key_text(public_key):
            return ["the export was not signed with the given public key"]
        if not _verify(public_key, signature.get("value"), export_message(export)):
            return ["the export signature is invalid (the export was changed after signing)"]

        session_id = str(export["session_id"])
        events = list(export["events"])
        problems: list[str] = []
        if any(str(event["session_id"]) != session_id for event in events):
            problems.append("an event belongs to another session")
        start_sequence, start_hash, removed = 1, GENESIS_HASH, 0
        pruned = export.get("pruned")
        if pruned is not None:
            problems += prune_problems(pruned, session_id, checkpoint_public_key)
            start_sequence = int(pruned["through_sequence"]) + 1
            start_hash = str(pruned["last_hash"])
            removed = int(pruned["event_count"])
        chain, last_hash = chain_problems(
            events, start_sequence=start_sequence, start_hash=start_hash
        )
        problems += chain
        head = export["head"]
        if head["event_count"] != removed + len(events):
            problems.append("Audit head event count mismatch")
        if head["last_hash"] != last_hash:
            problems.append("Audit head hash mismatch")
        if head["last_sequence"] != start_sequence - 1 + len(events):
            problems.append("Audit head sequence mismatch")
        return problems
    except (KeyError, TypeError, ValueError, AttributeError) as error:
        return [f"the export is malformed ({type(error).__name__}: {error})"]
