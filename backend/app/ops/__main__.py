"""``python -m app.ops``: audit-chain checks and signed checkpoints (ASGP-66).

    python -m app.ops verify-audit [--checkpoint-dir DIR]
    python -m app.ops checkpoint --checkpoint-dir DIR [--keep N]
    python -m app.ops monitor --checkpoint-dir DIR [--interval SECONDS] [--keep N]
    python -m app.ops public-key
    python -m app.ops prune --days N [--checkpoint-dir DIR]
    python -m app.ops verify-export FILE --public-key KEY [--checkpoint-public-key KEY]

The database is ``ASGP_DATABASE_URL``. Checkpoints are signed with ``ASGP_CHECKPOINT_SIGNING_KEY``
(base64 of a 32-byte Ed25519 seed, not the intent signing key) and checked with its public key,
or with ``ASGP_CHECKPOINT_PUBLIC_KEY`` when only that is set.

Retention (ASGP-86): ``prune`` removes audit events of ended sessions older than N days
(``--days`` or ``ASGP_AUDIT_RETENTION_DAYS``), only after every check passes, leaving a signed
retention record. ``monitor`` also applies it on every run when ``ASGP_AUDIT_RETENTION_DAYS`` is
set. ``verify-export`` checks an export from ``GET /api/v1/audit/{session}/export`` without the
database.

Exit codes: 0 all checks passed, 1 a check failed (audit alert), 2 a configuration error.
"""

import argparse
import json
import logging
import os
import sys
import time
from pathlib import Path

from app.core.audit_export import load_public_key as load_export_key
from app.core.audit_export import verify_export
from app.core.config import get_settings
from app.db.session import Database
from app.ops.audit_check import (
    apply_retention,
    load_public_key,
    load_signing_key,
    public_key_b64,
    run_once,
)
from app.services.store import DatabaseStore

logger = logging.getLogger("asgp.audit_monitor")


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m app.ops", description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    verify = commands.add_parser("verify-audit", help="verify every audit chain once")
    verify.add_argument("--checkpoint-dir", type=Path, help="also check these checkpoints")
    for name, text in (
        ("checkpoint", "verify, then write a signed checkpoint"),
        ("monitor", "verify and checkpoint on a schedule (runs until stopped)"),
    ):
        command = commands.add_parser(name, help=text)
        command.add_argument("--checkpoint-dir", type=Path, required=True)
        command.add_argument("--keep", type=int, default=48, help="checkpoints to keep")
        if name == "monitor":
            command.add_argument("--interval", type=float, default=3600, help="seconds")
    commands.add_parser("public-key", help="print the checkpoint public key")
    prune = commands.add_parser("prune", help="remove old audit events of ended sessions")
    prune.add_argument("--days", type=int, help="default: ASGP_AUDIT_RETENTION_DAYS")
    prune.add_argument(
        "--checkpoint-dir", type=Path, required=True, help="a signed checkpoint is written first"
    )
    prune.add_argument("--keep", type=int, default=48, help="checkpoints to keep")
    export = commands.add_parser("verify-export", help="check an audit export offline")
    export.add_argument("file", type=Path)
    export.add_argument(
        "--public-key", required=True, help="the backend intent signing public key (base64)"
    )
    export.add_argument(
        "--checkpoint-public-key",
        help="the audit checkpoint public key, needed when retention removed events",
    )
    return parser


def _retention_days(value: int | None) -> int | None:
    raw = str(value) if value is not None else os.getenv("ASGP_AUDIT_RETENTION_DAYS", "").strip()
    if not raw:
        return None
    try:
        days = int(raw)
    except ValueError as error:
        raise ValueError("ASGP_AUDIT_RETENTION_DAYS must be a whole number of days") from error
    if days < 1:
        raise ValueError("ASGP_AUDIT_RETENTION_DAYS must be at least 1")
    return days


def _verify_export(args: argparse.Namespace) -> int:
    try:
        public_key = load_export_key(args.public_key)
        checkpoint_key = (
            load_export_key(args.checkpoint_public_key) if args.checkpoint_public_key else None
        )
        export = json.loads(args.file.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 2
    problems = verify_export(export, public_key, checkpoint_key)
    for problem in problems:
        print(f"PROBLEM: {problem}")
    events = len(export.get("events", [])) if isinstance(export, dict) else 0
    print(f"{args.file}: {events} event(s), {len(problems)} problem(s)")
    return 0 if not problems else 1


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    if args.command == "verify-export":  # offline: no database, no configured keys
        return _verify_export(args)
    seed = os.getenv("ASGP_CHECKPOINT_SIGNING_KEY", "")
    public = os.getenv("ASGP_CHECKPOINT_PUBLIC_KEY", "")
    try:
        signing_key = load_signing_key(seed) if seed else None
        public_key = load_public_key(public) if public else None
        days = _retention_days(getattr(args, "days", None))
        if args.command == "prune" and days is None:
            raise ValueError("set --days or ASGP_AUDIT_RETENTION_DAYS")
        if signing_key is None and args.command in {"checkpoint", "monitor", "public-key", "prune"}:
            raise ValueError("ASGP_CHECKPOINT_SIGNING_KEY is not set")
        if signing_key and public_key and public_key_b64(signing_key) != public.strip():
            raise ValueError("ASGP_CHECKPOINT_PUBLIC_KEY does not match the signing key")
    except ValueError as error:
        print(f"error: {error}", file=sys.stderr)
        return 2
    if args.command == "public-key":
        assert signing_key is not None
        print(public_key_b64(signing_key))
        return 0

    store = DatabaseStore(
        Database(get_settings().database_url),
        audit_prune_public_key=public_key or (signing_key.public_key() if signing_key else None),
    )
    checkpoint_dir: Path | None = args.checkpoint_dir
    if args.command == "verify-audit":
        if checkpoint_dir is not None and signing_key is None and public_key is None:
            print("error: checking checkpoints needs a checkpoint key", file=sys.stderr)
            return 2
        report = run_once(
            store,
            checkpoint_dir=checkpoint_dir,
            signing_key=None,
            public_key=public_key or (signing_key.public_key() if signing_key else None),
        )
        print(f"{report.checked} audited session(s), {len(report.problems)} problem(s)")
        return 0 if report.ok else 1

    keep = max(1, args.keep)
    if args.command == "prune":
        assert signing_key is not None and days is not None
        retention = apply_retention(
            store, days=days, signing_key=signing_key, checkpoint_dir=checkpoint_dir, keep=keep
        )
        removed = sum(retention.pruned.values())
        print(
            f"{len(retention.pruned)} session(s) pruned, {removed} event(s) removed, "
            f"{len(retention.verification.problems)} problem(s)"
        )
        return 0 if retention.ok else 1
    if args.command == "checkpoint":
        report = run_once(store, checkpoint_dir=checkpoint_dir, signing_key=signing_key, keep=keep)
        return 0 if report.ok else 1

    while True:  # monitor
        try:
            if days is not None:  # retention verifies, checkpoints, then prunes
                assert signing_key is not None
                apply_retention(
                    store,
                    days=days,
                    signing_key=signing_key,
                    checkpoint_dir=checkpoint_dir,
                    keep=keep,
                )
            else:
                run_once(store, checkpoint_dir=checkpoint_dir, signing_key=signing_key, keep=keep)
        except Exception:  # a failed run is an alert, and the monitor keeps going
            logger.exception("AUDIT ALERT: the scheduled audit check failed")
        time.sleep(args.interval)


if __name__ == "__main__":
    raise SystemExit(main())
