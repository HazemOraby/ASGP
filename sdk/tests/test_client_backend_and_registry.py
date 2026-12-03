"""ASGP-44: ASGPClient checks the backend and reads/writes the tool registry with the same
retries and errors as every other SDK call."""

import httpx
import pytest
from asgp_sdk import ASGPClient, BackendIncompatible, RequestRejected, VerificationUnavailable


def scripted(*answers: httpx.Response) -> tuple[ASGPClient, list[str]]:
    """A client whose requests get ``answers`` in order; returns it and the requests seen."""
    seen: list[str] = []
    queue = list(answers)

    def asgp(request: httpx.Request) -> httpx.Response:
        seen.append(f"{request.method} {request.url.path} {request.headers.get('X-ASGP-Key')}")
        return queue.pop(0)

    client = ASGPClient(
        "http://asgp.test",
        api_key="agent-key",
        max_retries=2,
        http_client=httpx.Client(transport=httpx.MockTransport(asgp)),
        sleep=lambda _: None,
    )
    return client, seen


def health(version: str = "0.1.0", service: str = "asgp-backend") -> httpx.Response:
    return httpx.Response(200, json={"status": "ok", "service": service, "version": version})


def test_check_backend_accepts_a_supported_version() -> None:
    client, seen = scripted(health("0.1.0"))
    info = client.check_backend()
    assert info.version == "0.1.0" and info.base_url == "http://asgp.test"
    assert seen == ["GET /api/v1/health agent-key"]


def test_check_backend_retries_a_backend_that_is_still_starting() -> None:
    client, seen = scripted(httpx.Response(503), health("0.4.2"))
    assert client.check_backend().version == "0.4.2"
    assert len(seen) == 2


@pytest.mark.parametrize(
    ("answer", "message"),
    [
        (health("1.0.0"), "ASGP backend version 1.0.0 at http://asgp.test is not supported"),
        (health("0.0.9"), "ASGP backend version 0.0.9"),
        (health("latest"), "ASGP backend version latest"),
        (health("0.1.0", service="something-else"), "http://asgp.test is not an ASGP backend"),
        (httpx.Response(200, text="<html>"), "did not answer like an ASGP backend"),
    ],
)
def test_check_backend_refuses_what_is_not_a_supported_asgp(answer, message) -> None:
    client, _ = scripted(answer)
    with pytest.raises(BackendIncompatible, match=message):
        client.check_backend()


def test_check_backend_reports_an_unreachable_backend() -> None:
    client, seen = scripted(*[httpx.Response(503)] * 3)
    with pytest.raises(VerificationUnavailable):
        client.check_backend()
    assert len(seen) == 3  # the usual retries first


def test_registry_reads_and_writes_get_the_sdk_retries_and_errors() -> None:
    tools = httpx.Response(200, json=[{"name": "read_email"}, {"name": "send_email"}])
    client, seen = scripted(httpx.Response(502), tools)
    assert client.list_tool_names() == ["read_email", "send_email"]
    assert seen == ["GET /api/v1/tools agent-key"] * 2

    client, seen = scripted(httpx.Response(503), httpx.Response(200, json={}))
    client.register_tool({"name": "send_email", "sensitivity": "high"})
    assert seen == ["POST /api/v1/tools/register agent-key"] * 2

    client, seen = scripted(httpx.Response(401))
    with pytest.raises(RequestRejected) as refused:
        client.list_tool_names()
    assert refused.value.status_code == 401 and len(seen) == 1  # a 4xx is never retried

    client, _ = scripted(*[httpx.Response(503)] * 3)
    with pytest.raises(VerificationUnavailable):
        client.register_tool({"name": "x"})

    client, _ = scripted(httpx.Response(200, json={"not": "a list"}))
    with pytest.raises(VerificationUnavailable, match="not readable"):
        client.list_tool_names()
