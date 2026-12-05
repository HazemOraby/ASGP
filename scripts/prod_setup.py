"""Prepare the production Compose stack (ASGP-63, compose.prod.yaml).

    python scripts/prod_setup.py env  [--origin https://asgp.example.org] [--http-port 80] [--force]
    python scripts/prod_setup.py cert [--host asgp.example.org] [--force]

``env`` writes deploy/prod.env with new random secrets: the database password, one API key per
role, and the intent signing key. ``cert`` writes a self-signed certificate to deploy/certs/ for
local use; for a real host put your own fullchain.pem and privkey.pem there instead.
Both refuse to overwrite existing files unless --force is given. Both files are git-ignored.
"""

import argparse
import base64
import datetime
import ipaddress
import os
import secrets
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEPLOY = ROOT / "deploy"
ENV_FILE = DEPLOY / "prod.env"
CERT_DIR = DEPLOY / "certs"


def _refuse_overwrite(paths: list[Path], force: bool) -> None:
    existing = [str(path) for path in paths if path.exists()]
    if existing and not force:
        sys.exit(f"Refusing to overwrite {', '.join(existing)} (use --force).")


def write_env(origin: str, force: bool, path: Path = ENV_FILE, http_port: int = 80) -> Path:
    _refuse_overwrite([path], force)
    key = lambda: secrets.token_urlsafe(32)  # noqa: E731  43 characters
    port = origin.rsplit(":", 1)[1] if origin.count(":") == 2 else "443"
    lines = [
        "# Production secrets for compose.prod.yaml, made by scripts/prod_setup.py.",
        "# Keep this file private. Never commit it (deploy/prod.env is git-ignored).",
        f"ASGP_PUBLIC_ORIGIN={origin}",
        f"ASGP_HTTPS_PORT={port}",
        f"ASGP_HTTP_PORT={http_port}",
        f"POSTGRES_PASSWORD={key()}",
        "# role:name:key; the dashboard signs in with the user (or admin) key, agents with the",
        "# agent key. Add more entries with names of their own.",
        f"ASGP_API_KEYS=admin:ops:{key()},user:reviewer:{key()},agent:demo-agent:{key()}",
        f"ASGP_INTENT_SIGNING_KEY={base64.b64encode(os.urandom(32)).decode('ascii')}",
    ]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    if os.name != "nt":
        path.chmod(0o600)
    return path


def write_cert(host: str, force: bool, directory: Path = CERT_DIR) -> tuple[Path, Path]:
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    cert_path, key_path = directory / "fullchain.pem", directory / "privkey.pem"
    _refuse_overwrite([cert_path, key_path], force)
    key = ec.generate_private_key(ec.SECP256R1())
    names: list[x509.GeneralName] = [x509.DNSName(host)]
    if host == "localhost":
        names += [
            x509.IPAddress(ipaddress.ip_address("127.0.0.1")),
            x509.IPAddress(ipaddress.ip_address("::1")),
        ]
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, host)])
    now = datetime.datetime.now(datetime.UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=5))
        .not_valid_after(now + datetime.timedelta(days=397))
        .add_extension(x509.SubjectAlternativeName(names), critical=False)
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .sign(key, hashes.SHA256())
    )
    directory.mkdir(parents=True, exist_ok=True)
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    if os.name != "nt":
        # nginx runs as uid 101 in its container and must read the bind-mounted key. For a real
        # key prefer `sudo chown 101 privkey.pem && chmod 600 privkey.pem`.
        key_path.chmod(0o644)
    return cert_path, key_path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    env = commands.add_parser("env", help="write deploy/prod.env with random secrets")
    env.add_argument("--origin", default="https://localhost", help="the dashboard's https origin")
    env.add_argument("--http-port", type=int, default=80, help="host port of the http redirect")
    env.add_argument("--force", action="store_true")
    cert = commands.add_parser("cert", help="write a self-signed certificate to deploy/certs/")
    cert.add_argument("--host", default="localhost")
    cert.add_argument("--force", action="store_true")
    args = parser.parse_args(argv)
    if args.command == "env":
        if not args.origin.startswith("https://"):
            parser.error("--origin must start with https://")
        written = write_env(args.origin, args.force, http_port=args.http_port)
        print(f"Wrote {written.relative_to(ROOT)}")
    else:
        for path in write_cert(args.host, args.force):
            print(f"Wrote {path.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
