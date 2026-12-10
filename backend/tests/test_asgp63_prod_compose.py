"""ASGP-63: the production Compose stack's configuration.

These check the files; scripts/check_prod_stack.sh checks a running stack (CI job
``Production stack``).
"""

import base64
import importlib.util
import re
from pathlib import Path

import pytest
import yaml
from cryptography import x509
from cryptography.hazmat.primitives import serialization

ROOT = Path(__file__).resolve().parents[2]
COMPOSE = yaml.safe_load((ROOT / "compose.prod.yaml").read_text(encoding="utf-8"))
SERVICES = COMPOSE["services"]
NGINX = (ROOT / "frontend" / "nginx" / "asgp.conf").read_text(encoding="utf-8")


def _setup_module():
    spec = importlib.util.spec_from_file_location("prod_setup", ROOT / "scripts" / "prod_setup.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


prod_setup = _setup_module()


def test_only_the_edge_is_published() -> None:
    assert set(SERVICES) == {"postgres", "redis", "backend", "edge"}
    assert "ports" not in SERVICES["postgres"]
    assert "ports" not in SERVICES["redis"]
    assert "ports" not in SERVICES["backend"]
    assert SERVICES["edge"]["ports"] == [
        "${ASGP_HTTPS_PORT:-443}:8443",
        "${ASGP_HTTP_PORT:-80}:8080",
    ]


@pytest.mark.parametrize("name", ["postgres", "redis", "backend", "edge"])
def test_every_service_is_non_root_read_only_and_without_capabilities(name: str) -> None:
    service = SERVICES[name]
    uid = str(service["user"]).split(":")[0]
    assert uid.isdigit() and int(uid) != 0
    assert service["read_only"] is True
    assert service["cap_drop"] == ["ALL"]
    assert "cap_add" not in service
    assert "no-new-privileges:true" in service["security_opt"]


def test_the_database_is_on_an_internal_network_only() -> None:
    assert COMPOSE["networks"]["data"]["internal"] is True
    assert SERVICES["postgres"]["networks"] == ["data"]
    assert SERVICES["redis"]["networks"] == ["data"]
    assert SERVICES["backend"]["networks"] == ["edge", "data"]
    assert SERVICES["edge"]["networks"] == ["edge"]


def test_backend_runs_multiple_workers_with_redis_rate_limiting() -> None:
    env = SERVICES["backend"]["environment"]
    assert env["ASGP_WORKERS"] == "${ASGP_WORKERS:-}"
    assert env["ASGP_RATE_LIMIT_BACKEND"] == "redis"
    assert env["ASGP_RATE_LIMIT_REDIS_URL"] == "redis://redis:6379/0"
    assert SERVICES["backend"]["depends_on"]["redis"] == {"condition": "service_healthy"}
    dockerfile = (ROOT / "backend" / "Dockerfile").read_text(encoding="utf-8")
    assert '".[redis,classifier]"' in dockerfile  # redis for shared limits; classifier (ASGP-6)
    assert "--workers" in dockerfile and "resolve_workers()" in dockerfile


def test_secrets_have_no_defaults_and_the_backend_runs_in_production() -> None:
    env = SERVICES["backend"]["environment"]
    assert env["ASGP_ENVIRONMENT"] == "production"
    for name in ("ASGP_API_KEYS", "ASGP_INTENT_SIGNING_KEY"):
        assert re.fullmatch(rf"\$\{{{name}:\?[^}}]+\}}", env[name]), name
    assert "${POSTGRES_PASSWORD:?" in env["ASGP_DATABASE_URL"]
    assert SERVICES["postgres"]["environment"]["POSTGRES_PASSWORD"].startswith(
        "${POSTGRES_PASSWORD:?"
    )
    text = (ROOT / "compose.prod.yaml").read_text(encoding="utf-8")
    assert "change-me" not in text


def test_the_backend_trusts_forwarded_headers_only_from_the_edge_network() -> None:
    subnet = COMPOSE["networks"]["edge"]["ipam"]["config"][0]["subnet"]
    assert SERVICES["backend"]["environment"]["FORWARDED_ALLOW_IPS"] == subnet
    assert "*" not in subnet


def test_nginx_serves_tls_redirects_http_and_proxies_only_the_api() -> None:
    http_server, https_server = NGINX.split("server {")[1:]
    assert "listen 8080;" in http_server and "return 301 https://" in http_server
    assert "proxy_pass" not in http_server
    assert "listen 8443 ssl;" in https_server
    assert "ssl_protocols TLSv1.2 TLSv1.3;" in https_server
    assert re.findall(r"location (\S+) \{\s*proxy_pass", https_server) == ["/api/"]
    assert "proxy_pass http://backend:8000;" in https_server
    assert "proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;" in https_server
    assert "Strict-Transport-Security" in https_server


def _final_user(dockerfile: Path) -> str:
    users = re.findall(r"^USER\s+(\S+)", dockerfile.read_text(encoding="utf-8"), re.MULTILINE)
    assert users, dockerfile
    return users[-1]


SECURITY_HEADERS = (
    "Strict-Transport-Security",
    "X-Content-Type-Options",
    "X-Frame-Options",
    "Referrer-Policy",
    "Content-Security-Policy",
)


def test_the_api_gets_one_copy_of_each_security_header() -> None:
    """The backend sets these too (ASGP-64); the edge hides its copies and sends its own."""
    api = NGINX[NGINX.index("location /api/") :]
    api = api[: api.index("}")]
    for header in SECURITY_HEADERS:
        assert f"proxy_hide_header {header};" in api
        assert re.search(rf"add_header {header} .+ always;", api)
    assert "default-src 'none'" in api


def test_images_run_as_non_root() -> None:
    assert _final_user(ROOT / "backend" / "Dockerfile") == "10001"
    assert _final_user(ROOT / "frontend" / "Dockerfile.prod") == "101"


PINNED = re.compile(r"^[\w./-]+:(?!latest@)[\w.-]+@sha256:[0-9a-f]{64}$")


def test_base_images_are_pinned_by_digest() -> None:
    """Tag + multi-arch index digest across Compose files and Dockerfiles (ASGP-63, ASGP-82)."""
    dev_compose = yaml.safe_load((ROOT / "compose.yaml").read_text(encoding="utf-8"))
    dev_services = dev_compose["services"]
    compose_images = [
        *(svc["image"] for svc in dev_services.values() if "image" in svc),
        *(svc["image"] for svc in SERVICES.values() if "image" in svc),
    ]
    # Check every image, including services added by other changes (e.g. Redis).
    assert compose_images
    assert dev_services["postgres"]["image"] == SERVICES["postgres"]["image"]
    assert dev_services["ollama"]["image"] == dev_services["ollama-pull"]["image"]

    dockerfile_images: list[str] = []
    for dockerfile in (
        "backend/Dockerfile",
        "Dockerfile.demo",
        "frontend/Dockerfile",
        "frontend/Dockerfile.prod",
        "ops/backup/Dockerfile",
    ):
        text = (ROOT / dockerfile).read_text(encoding="utf-8")
        dockerfile_images += re.findall(r"^FROM\s+(\S+)", text, flags=re.MULTILINE)
    assert len(dockerfile_images) == 6
    # The backup image (ASGP-83) is the database image plus age, so pg_dump matches the server.
    backup_base = re.findall(
        r"^FROM\s+(\S+)", (ROOT / "ops/backup/Dockerfile").read_text(encoding="utf-8"), re.M
    )
    assert backup_base == [dev_services["postgres"]["image"]]

    all_images = [*compose_images, *dockerfile_images]
    unpinned = [image for image in all_images if not PINNED.match(image)]
    assert unpinned == []


def test_dependabot_updates_the_pinned_images() -> None:
    config = yaml.safe_load((ROOT / ".github" / "dependabot.yml").read_text(encoding="utf-8"))
    ecosystems = {entry["package-ecosystem"]: entry for entry in config["updates"]}
    assert {"/backend", "/frontend", "/ops/backup"} <= set(ecosystems["docker"]["directories"])
    assert "/" in ecosystems["docker-compose"]["directories"]


def test_prod_env_has_strong_random_secrets(tmp_path: Path) -> None:
    path = prod_setup.write_env("https://asgp.example.org", False, tmp_path / "prod.env")
    values = dict(
        line.split("=", 1)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line and not line.startswith("#")
    )
    assert values["ASGP_PUBLIC_ORIGIN"] == "https://asgp.example.org"
    assert values["ASGP_HTTPS_PORT"] == "443"
    assert len(values["POSTGRES_PASSWORD"]) >= 32
    entries = [entry.split(":", 2) for entry in values["ASGP_API_KEYS"].split(",")]
    assert [role for role, _, _ in entries] == ["admin", "user", "agent"]
    assert len({name for _, name, _ in entries}) == 3
    assert all(len(key) >= 32 for _, _, key in entries)
    assert len(base64.b64decode(values["ASGP_INTENT_SIGNING_KEY"], validate=True)) == 32
    second = prod_setup.write_env("https://asgp.example.org", True, tmp_path / "other.env")
    assert second.read_text() != path.read_text()  # new secrets every time


def test_prod_env_port_follows_the_origin(tmp_path: Path) -> None:
    path = prod_setup.write_env("https://localhost:8443", False, tmp_path / "p.env", http_port=8080)
    text = path.read_text(encoding="utf-8")
    assert "ASGP_HTTPS_PORT=8443" in text and "ASGP_HTTP_PORT=8080" in text


def test_setup_refuses_to_overwrite(tmp_path: Path) -> None:
    path = prod_setup.write_env("https://localhost", False, tmp_path / "prod.env")
    before = path.read_text()
    with pytest.raises(SystemExit, match="Refusing to overwrite"):
        prod_setup.write_env("https://localhost", False, path)
    assert path.read_text() == before


def test_self_signed_certificate_matches_its_key(tmp_path: Path) -> None:
    cert_path, key_path = prod_setup.write_cert("localhost", False, tmp_path)
    cert = x509.load_pem_x509_certificate(cert_path.read_bytes())
    key = serialization.load_pem_private_key(key_path.read_bytes(), password=None)
    assert cert.public_key().public_numbers() == key.public_key().public_numbers()
    names = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    assert "localhost" in names.get_values_for_type(x509.DNSName)
    with pytest.raises(SystemExit):
        prod_setup.write_cert("localhost", False, tmp_path)


def test_prod_secrets_are_git_ignored() -> None:
    ignored = (ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()
    assert "/deploy/prod.env" in ignored and "/deploy/certs/" in ignored
