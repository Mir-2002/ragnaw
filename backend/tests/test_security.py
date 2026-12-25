import asyncio
import json
import sys
from concurrent.futures import ThreadPoolExecutor

import pytest
from fakes import Script, ScriptedRouter
from fastapi.testclient import TestClient
from starlette.requests import Request

from ragnaw.chat import BUSY_MESSAGE, Agent
from ragnaw.config import LLMProvider, Settings, get_settings
from ragnaw.llm import LLMRouter, Token
from ragnaw.main import app, create_app
from ragnaw.rate_limit import RateLimiter, client_key

PEER = "10.0.0.1"


def key(*headers: tuple[str, str], ip_header: str = "x-real-ip", peer: str | None = PEER) -> str:
    raw = [(name.encode(), value.encode()) for name, value in headers]
    client = (peer, 1234) if peer else None
    return client_key(Request({"type": "http", "headers": raw, "client": client}), ip_header)


def test_client_ip_comes_from_the_configured_header():
    assert key(("x-real-ip", "203.0.113.7")) == "203.0.113.7"
    assert key(("x-real-ip", " 203.0.113.7 ")) == "203.0.113.7"


def test_client_ip_ignores_headers_that_are_not_configured():
    spoofed = [("x-forwarded-for", "1.1.1.1"), ("x-real-ip", "2.2.2.2")]
    assert key(*spoofed, ip_header="") == PEER
    assert key(("x-forwarded-for", "1.1.1.1")) == PEER


@pytest.mark.parametrize("value", ["", "nonsense", "1.1.1.1, 2.2.2.2", "1.1.1.1:80", "x" * 5000])
def test_invalid_client_ip_falls_back_to_the_connection(value):
    # Otherwise any made-up string would be a fresh allowance.
    assert key(("x-real-ip", value)) == PEER


def test_repeated_client_ip_header_is_not_trusted():
    assert key(("x-real-ip", "1.1.1.1"), ("x-real-ip", "2.2.2.2")) == PEER


def test_ipv6_clients_count_per_64_block():
    first = key(("x-real-ip", "2001:db8:1:2::1"))
    assert first == key(("x-real-ip", "2001:db8:1:2:ffff::9"))
    assert first != key(("x-real-ip", "2001:db8:1:3::1"))
    assert key(("x-real-ip", "::ffff:203.0.113.7")) == "203.0.113.7"


def test_unknown_peer_still_has_a_key():
    assert key(peer=None) == "unknown"
    assert key(peer="testclient") == "testclient"


def test_simultaneous_requests_cannot_exceed_the_limit():
    interval = sys.getswitchinterval()
    sys.setswitchinterval(1e-6)  # switch threads constantly, so a race shows up
    try:
        with ThreadPoolExecutor(32) as pool:
            for _ in range(40):
                limiter = RateLimiter("5/minute", "1000/minute")
                results = list(pool.map(lambda _, rl=limiter: rl.hit("a"), range(64)))
                assert results.count(None) == 5
    finally:
        sys.setswitchinterval(interval)


@pytest.fixture
def chat(client, tools, monkeypatch):
    """POST /chat with a limit of 2 per visitor and no real LLM."""
    router = ScriptedRouter(*[Script(tokens=["ok"]) for _ in range(10)])
    monkeypatch.setattr(client.app.state, "agent", Agent(router, tools, 3, 6000))
    monkeypatch.setattr(client.app.state, "rate_limiter", RateLimiter("2/minute", "50/minute"))
    settings = Settings(_env_file=None, client_ip_header="x-real-ip")
    client.app.dependency_overrides[get_settings] = lambda: settings
    yield (
        lambda **headers: (
            client.post(
                "/chat",
                json={"question": "hi"},
                headers={k.replace("_", "-"): v for k, v in headers.items()},
            ).status_code
        )
    )
    client.app.dependency_overrides.clear()


def test_rotating_x_forwarded_for_does_not_reset_the_limit(chat):
    assert [chat(x_forwarded_for=f"1.1.1.{i}") for i in range(4)] == [200, 200, 429, 429]


def test_visitors_have_separate_limits(chat):
    assert [chat(x_real_ip="1.1.1.1") for _ in range(3)] == [200, 200, 429]
    assert chat(x_real_ip="2.2.2.2") == 200


def test_large_bodies_are_refused(client):
    origin = {"Origin": "http://localhost:3000"}
    declared = client.post("/chat", json={"question": "x" * 20_000}, headers=origin)
    assert declared.status_code == 413
    # Readable by the browser, so the frontend can report it.
    assert declared.headers["access-control-allow-origin"] == origin["Origin"]

    def chunks():  # no Content-Length, so only counting the bytes catches it
        for _ in range(100):
            yield b"x" * 1000

    streamed = client.post("/chat", content=chunks(), headers={"Content-Type": "application/json"})
    assert streamed.status_code == 413


def test_longest_valid_question_fits_in_the_body_limit(chat, client):
    body = json.dumps({"question": "\U0001f600" * 500})  # 12 bytes each once escaped
    res = client.post("/chat", content=body, headers={"Content-Type": "application/json"})
    assert res.status_code == 200


@pytest.mark.parametrize("path", ["/health", "/missing"])
def test_security_headers(client, path):
    headers = client.get(path).headers
    assert headers["x-content-type-options"] == "nosniff"
    assert headers["referrer-policy"] == "no-referrer"
    assert headers["cache-control"] == "no-store"
    assert "default-src 'none'" in headers["content-security-policy"]


def test_docs_are_off_unless_enabled(client, monkeypatch):
    paths = ("/docs", "/redoc", "/openapi.json")
    assert [client.get(p).status_code for p in paths] == [404, 404, 404]

    monkeypatch.setattr("ragnaw.main.get_settings", lambda: Settings(enable_docs=True))
    with_docs = TestClient(create_app())  # no lifespan, so no index to load
    res = with_docs.get("/docs")
    assert res.status_code == 200
    assert "content-security-policy" not in res.headers


def test_only_configured_origins_get_cors(client):
    res = client.get("/health", headers={"Origin": "https://evil.example"})
    assert "access-control-allow-origin" not in res.headers


class StallingRouter:
    """Streams some tokens, then goes quiet like a hung provider."""

    def __init__(self, *tokens: str):
        self.tokens, self.closed = tokens, False

    async def stream(self, messages, tools, tool_choice="auto", prefer=None):
        try:
            for text in self.tokens:
                yield Token(text)
            await asyncio.sleep(60)
        finally:
            self.closed = True


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("tokens", "last"),
    [
        (["Gengar is"], ("done", {"provider": "", "rounds": 1, "truncated": True})),
        ([], ("error", {"message": BUSY_MESSAGE})),
    ],
)
async def test_answers_stop_at_the_deadline(tools, tokens, last):
    router = StallingRouter(*tokens)
    agent = Agent(router, tools, 3, 6000, max_answer_seconds=0.05)
    async with asyncio.timeout(5):
        events = [(e.name, e.data) async for e in agent.answer("q")]
    assert events[-1] == last
    assert router.closed  # the upstream request isn't left running


def test_provider_clients_do_not_retry():
    provider = LLMProvider("groq", "https://groq.example/v1", "k", "m")
    router = LLMRouter([provider], timeout=5, max_tokens=100)
    assert router.clients["groq"].max_retries == 0


def test_app_is_built_with_the_default_limits():
    assert Settings(_env_file=None).max_body_bytes == 16 * 1024
    assert app.openapi_url is None
