"""Scheduled audit-chain checks and signed audit checkpoints (ASGP-66).

``verify_all`` checks every session's hash chain in the database. A checkpoint records each
session's audit head (sequence, entry hash, event count), signed with an Ed25519 key that is
not stored in the database, and is written to a directory outside it. ``verify_checkpoint``
later checks the database against it: every recorded head must still be in its chain at the
same sequence with the same hash. Someone who rewrites the database and recomputes every hash
gets a chain that verifies on its own, but no longer matches the checkpoint.

The monitor never writes a new checkpoint while any check fails, so a broken or rewritten chain
is never signed as good.
"""

import base64
import binascii
import json
import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
from sqlalchemy import select

from app.core.canonical import canonical_json
from app.db.models import AuditHeadRecord, AuditPruneRecord, AuditRecord
from app.services.store import DatabaseStore

logger = logging.getLogger("asgp.audit_monitor")

CHECKPOINT_VERSION = 1
CHECKPOINT_GLOB = "audit-checkpoint-*.json"


@dataclass(frozen=True)
class AuditReport:
    checked: int
    problems: tuple[str, ...] = field(default_factory=tuple)

    @property
    def ok(self) -> bool:
        return not self.problems


def load_signing_key(seed_b64: str) -> Ed25519PrivateKey:
    if not seed_b64.strip():
        raise ValueError("ASGP_CHECKPOINT_SIGNING_KEY is not set")
    try:
        seed = base64.b64decode(seed_b64, validate=True)
    except (binascii.Error, ValueError) as error:
        raise ValueError("ASGP_CHECKPOINT_SIGNING_KEY must be base64") from error
    if len(seed) != 32:
        raise ValueError("ASGP_CHECKPOINT_SIGNING_KEY must decode to a 32-byte seed")
    return Ed25519PrivateKey.from_private_bytes(seed)


def public_key_b64(key: Ed25519PrivateKey | Ed25519PublicKey) -> str:
    public = key.public_key() if isinstance(key, Ed25519PrivateKey) else key
    raw = public.public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    return base64.b64encode(raw).decode("ascii")


def load_public_key(value: str) -> Ed25519PublicKey:
    try:
        return Ed25519PublicKey.from_public_bytes(base64.b64decode(value, validate=True))
    except (binascii.Error, ValueError) as error:
        raise ValueError("not a base64 Ed25519 public key") from error


def audited_sessions(store: DatabaseStore) -> list[UUID]:
    """Every session with an audit event or an audit head."""
    with store.database.session() as db:
        ids = set(db.scalars(select(AuditRecord.session_id).distinct()))
        ids |= set(db.scalars(select(AuditHeadRecord.session_id)))
    return sorted(UUID(value) for value in ids)


def verify_all(store: DatabaseStore) -> AuditReport:
    sessions = audited_sessions(store)
    problems: list[str] = []
    for session_id in sessions:
        try:
            result = store.verify_audit_chain(session_id)
        except Exception as error:  # an unreadable chain is a broken chain (fail closed)
            problems.append(f"session {session_id}: could not be verified ({error})")
            continue
        problems += [f"session {session_id}: {error}" for error in result.errors]
    return AuditReport(checked=len(sessions), problems=tuple(problems))


def _signed_part(checkpoint: dict[str, Any]) -> bytes:
    return canonical_json({k: v for k, v in checkpoint.items() if k != "signature"})


def make_checkpoint(store: DatabaseStore, key: Ed25519PrivateKey) -> dict[str, Any]:
    with store.database.session() as db:
        heads = {
            head.session_id: {
                "sequence": head.last_sequence,
                "hash": head.last_hash,
                "event_count": head.event_count,
            }
            for head in db.scalars(select(AuditHeadRecord))
        }
    checkpoint: dict[str, Any] = {
        "version": CHECKPOINT_VERSION,
        "created_at": datetime.now(UTC).isoformat(),
        "public_key": public_key_b64(key),
        "heads": dict(sorted(heads.items())),
    }
    checkpoint["signature"] = base64.b64encode(key.sign(_signed_part(checkpoint))).decode()
    return checkpoint


def verify_checkpoint(
    store: DatabaseStore, checkpoint: dict[str, Any], public_key: Ed25519PublicKey
) -> list[str]:
    """Problems found comparing the database with a checkpoint; empty when it matches."""
    try:
        signature = base64.b64decode(checkpoint["signature"], validate=True)
        public_key.verify(signature, _signed_part(checkpoint))
    except (KeyError, TypeError, binascii.Error, ValueError, InvalidSignature):
        return ["checkpoint signature is invalid or was not made with the configured key"]
    if checkpoint.get("version") != CHECKPOINT_VERSION:
        return [f"unsupported checkpoint version {checkpoint.get('version')!r}"]
    problems: list[str] = []
    with store.database.session() as db:
        for session_id, recorded in checkpoint["heads"].items():
            if recorded["sequence"] == 0:
                continue
            pruned = db.get(AuditPruneRecord, session_id)
            if pruned is not None and recorded["sequence"] <= pruned.through_sequence:
                # Removed by retention (ASGP-86). The signed retention record vouches for it;
                # its signature is checked with the chain. At the record's own sequence the
                # hash must still match.
                if (
                    recorded["sequence"] == pruned.through_sequence
                    and recorded["hash"] != pruned.last_hash
                ):
                    problems.append(
                        f"session {session_id}: event {recorded['sequence']} differs from the "
                        "checkpoint (the chain was rewritten)"
                    )
                head = db.get(AuditHeadRecord, session_id)
                if head is None or head.event_count < recorded["event_count"]:
                    problems.append(
                        f"session {session_id}: events were removed since the checkpoint"
                    )
                continue
            event_hash = db.scalar(
                select(AuditRecord.entry_hash).where(
                    AuditRecord.session_id == session_id,
                    AuditRecord.sequence == recorded["sequence"],
                )
            )
            if event_hash is None:
                problems.append(
                    f"session {session_id}: event {recorded['sequence']} from the checkpoint "
                    "is missing"
                )
            elif event_hash != recorded["hash"]:
                problems.append(
                    f"session {session_id}: event {recorded['sequence']} differs from the "
                    "checkpoint (the chain was rewritten)"
                )
            head = db.get(AuditHeadRecord, session_id)
            if head is None or head.event_count < recorded["event_count"]:
                problems.append(f"session {session_id}: events were removed since the checkpoint")
    return problems


def checkpoint_files(directory: Path) -> list[Path]:
    return sorted(directory.glob(CHECKPOINT_GLOB))


def write_checkpoint(directory: Path, checkpoint: dict[str, Any], keep: int) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
    path = directory / f"audit-checkpoint-{stamp}.json"
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(checkpoint, indent=2, sort_keys=True), encoding="utf-8")
    temporary.replace(path)
    for old in checkpoint_files(directory)[:-keep]:
        old.unlink()
    return path


def check_against_checkpoints(
    store: DatabaseStore, directory: Path, public_key: Ed25519PublicKey
) -> list[str]:
    problems: list[str] = []
    for path in checkpoint_files(directory):
        try:
            checkpoint = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as error:
            problems.append(f"{path.name}: unreadable ({error})")
            continue
        problems += [
            f"{path.name}: {problem}"
            for problem in verify_checkpoint(store, checkpoint, public_key)
        ]
    return problems


def run_once(
    store: DatabaseStore,
    *,
    checkpoint_dir: Path | None,
    signing_key: Ed25519PrivateKey | None,
    public_key: Ed25519PublicKey | None = None,
    keep: int = 48,
) -> AuditReport:
    """One scheduled check: every chain, every kept checkpoint, then a new checkpoint.

    A new checkpoint is written only when every check passed.
    """
    report = verify_all(store)
    problems = list(report.problems)
    verifier = public_key or (signing_key.public_key() if signing_key else None)
    if checkpoint_dir is not None and verifier is not None:
        problems += check_against_checkpoints(store, checkpoint_dir, verifier)
    report = AuditReport(checked=report.checked, problems=tuple(problems))
    if not report.ok:
        for problem in report.problems:
            logger.error("AUDIT ALERT: %s", problem)
        logger.error(
            "AUDIT ALERT: %d problem(s) in %d audited session(s); no new checkpoint was written",
            len(report.problems),
            report.checked,
        )
        return report
    logger.info("Audit chains verified: %d session(s), no problems", report.checked)
    if checkpoint_dir is not None and signing_key is not None:
        path = write_checkpoint(checkpoint_dir, make_checkpoint(store, signing_key), keep)
        logger.info("Audit checkpoint written: %s", path)
    return report


@dataclass(frozen=True)
class RetentionReport:
    verification: AuditReport
    pruned: dict[str, int] = field(default_factory=dict)  # session -> events removed

    @property
    def ok(self) -> bool:
        return self.verification.ok


def apply_retention(
    store: DatabaseStore,
    *,
    days: int,
    signing_key: Ed25519PrivateKey,
    checkpoint_dir: Path | None = None,
    keep: int = 48,
    now: datetime | None = None,
) -> RetentionReport:
    """Remove audit events of ended sessions older than ``days`` (ASGP-86).

    Nothing is removed unless every chain, and every kept checkpoint, verifies first; then a
    signed checkpoint of the current heads is written (when ``checkpoint_dir`` is given), so a
    good state is recorded before anything is deleted. Each session then keeps a signed
    retention record, and its remaining chain is verified again.
    """
    if days < 1:
        raise ValueError("retention needs at least 1 day")
    if store.audit_prune_public_key is None:
        store.audit_prune_public_key = signing_key.public_key()
    report = run_once(store, checkpoint_dir=checkpoint_dir, signing_key=signing_key, keep=keep)
    if not report.ok:
        logger.error("AUDIT ALERT: retention skipped because the audit check failed")
        return RetentionReport(report)
    cutoff = (now or datetime.now(UTC)) - timedelta(days=days)
    pruned: dict[str, int] = {}
    problems: list[str] = []
    for session_id in store.ended_audited_sessions():
        before = store.audit_prune(session_id)
        record = store.prune_audit(session_id, older_than=cutoff, key=signing_key)
        if record is None:
            continue
        removed = record["event_count"] - (before["event_count"] if before else 0)
        pruned[str(session_id)] = removed
        logger.info("Audit retention: session %s, %d event(s) removed", session_id, removed)
        result = store.verify_audit_chain(session_id)
        problems += [f"session {session_id}: {error}" for error in result.errors]
    for problem in problems:
        logger.error("AUDIT ALERT: after retention: %s", problem)
    return RetentionReport(AuditReport(report.checked, tuple(problems)), pruned)
