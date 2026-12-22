from __future__ import annotations

import asyncio

import pytest
from fastapi import HTTPException
from starlette.requests import Request

from app.auth import (
    extract_client_ip,
    is_https_request,
    is_trusted_proxy,
    should_use_secure_cookie,
    verify_same_origin,
)
from app.config import settings
from tests.conftest import TEST_BLOCK_ID


def _make_request(
    *,
    method: str = "POST",
    path: str = "/api/blocks/test/rows",
    client_host: str = "172.18.0.5",
    scheme: str = "http",
    headers: list[tuple[str, str]] | dict[str, str] | None = None,
    server: tuple[str, int] = ("oss.example.com", 80),
) -> Request:
    if isinstance(headers, dict):
        header_items = list(headers.items())
    else:
        header_items = list(headers or [])
    raw_headers = [(k.lower().encode("latin-1"), v.encode("latin-1")) for k, v in header_items]
    scope = {
        "type": "http",
        "method": method,
        "scheme": scheme,
        "path": path,
        "query_string": b"",
        "headers": raw_headers,
        "client": (client_host, 54321),
        "server": server,
    }
    return Request(scope)


def test_trusted_proxies_narrow_cidrs_empty_invalid_and_multi_header_smuggling(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1) Narrowed Docker-only CIDRs: corporate 10.x client behind NPM cannot spoof XFF
    monkeypatch.setattr(
        settings,
        "oss_trusted_proxies",
        "127.0.0.1/32, ::1/128, 172.18.0.0/16, 172.20.0.0/16",
    )
    assert is_trusted_proxy("172.18.0.5") is True
    assert is_trusted_proxy("::ffff:172.18.0.5") is True
    assert is_trusted_proxy("10.20.30.40") is False

    req_lan_spoof = _make_request(
        client_host="172.18.0.5",
        headers={"X-Forwarded-For": "192.0.2.99, 10.20.30.40, 172.20.0.2"},
    )
    assert extract_client_ip(req_lan_spoof) == "10.20.30.40"

    # 2) RFC 9110 duplicate X-Forwarded-For headers: proxy's appended header must win over attacker's first header
    req_dup_xff = _make_request(
        client_host="172.18.0.5",
        headers=[
            ("X-Forwarded-For", "192.0.2.1"),
            ("X-Forwarded-For", "198.51.100.77, 172.20.0.2"),
        ],
    )
    assert extract_client_ip(req_dup_xff) == "198.51.100.77"

    # 3) Duplicate X-Real-IP fallback selects rightmost valid IP from trusted proxy
    req_dup_real_ip = _make_request(
        client_host="172.18.0.5",
        headers=[
            ("X-Real-IP", "192.0.2.1"),
            ("X-Real-IP", "203.0.113.45"),
        ],
    )
    assert extract_client_ip(req_dup_real_ip) == "203.0.113.45"

    # 4) Invalid CIDR entries in OSS_TRUSTED_PROXIES are ignored without breaking valid CIDRs
    monkeypatch.setattr(
        settings,
        "oss_trusted_proxies",
        "not-a-cidr, *, 172.18.0.0/16, 999.999.999.999/32",
    )
    assert is_trusted_proxy("172.18.0.5") is True
    assert is_trusted_proxy("203.0.113.1") is False

    # 5) Empty OSS_TRUSTED_PROXIES disables all proxy header trust
    monkeypatch.setattr(settings, "oss_trusted_proxies", "")
    req_no_trust = _make_request(
        client_host="172.18.0.5",
        headers={
            "X-Forwarded-For": "198.51.100.42",
            "X-Real-IP": "198.51.100.43",
            "X-Forwarded-Proto": "https",
        },
    )
    assert is_trusted_proxy("172.18.0.5") is False
    assert extract_client_ip(req_no_trust) == "172.18.0.5"
    assert is_https_request(req_no_trust) is False


def test_is_https_request_and_secure_cookie_modes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "oss_trusted_proxies", "172.18.0.0/16")
    monkeypatch.setattr(settings, "oss_cookie_secure", "auto")

    # Rightmost X-Forwarded-Proto wins over spoofed leftmost value / duplicate headers
    req_https_chain = _make_request(
        client_host="172.18.0.5",
        headers=[
            ("X-Forwarded-Proto", "http"),
            ("X-Forwarded-Proto", "https"),
        ],
    )
    assert is_https_request(req_https_chain) is True
    assert should_use_secure_cookie(req_https_chain) is True

    req_http_chain = _make_request(
        client_host="172.18.0.5",
        headers={"X-Forwarded-Proto": "https, http"},
    )
    assert is_https_request(req_http_chain) is False
    assert should_use_secure_cookie(req_http_chain) is False

    # Untrusted peer cannot spoof X-Forwarded-Proto
    req_untrusted = _make_request(
        client_host="203.0.113.10",
        headers={"X-Forwarded-Proto": "https"},
    )
    assert is_https_request(req_untrusted) is False
    assert should_use_secure_cookie(req_untrusted) is False

    # Direct HTTPS without proxy headers
    req_direct_tls = _make_request(client_host="203.0.113.10", scheme="https")
    assert is_https_request(req_direct_tls) is True
    assert should_use_secure_cookie(req_direct_tls) is True

    # Explicit OSS_COOKIE_SECURE overrides auto detection
    monkeypatch.setattr(settings, "oss_cookie_secure", "true")
    assert should_use_secure_cookie(req_untrusted) is True
    monkeypatch.setattr(settings, "oss_cookie_secure", "false")
    assert should_use_secure_cookie(req_https_chain) is False


def test_verify_same_origin_hardening_edge_cases(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "oss_trusted_proxies", "172.18.0.0/16")

    # 1) Valid same-origin behind NPM over HTTPS (standard & custom port)
    verify_same_origin(
        _make_request(
            client_host="172.18.0.5",
            headers={
                "Host": "oss.example.com",
                "X-Forwarded-Host": "oss.example.com",
                "X-Forwarded-Proto": "https",
                "Origin": "https://oss.example.com",
                "Sec-Fetch-Site": "same-origin",
            },
        )
    )
    verify_same_origin(
        _make_request(
            client_host="172.18.0.5",
            headers={
                "Host": "oss.example.com:8443",
                "X-Forwarded-Proto": "https",
                "Origin": "https://oss.example.com:8443",
            },
        )
    )
    verify_same_origin(
        _make_request(
            client_host="172.18.0.5",
            headers={
                "Host": "oss.example.com",
                "X-Forwarded-Proto": "https",
                "Referer": "https://oss.example.com/blocks/rtu_cdr?view=details",
            },
        )
    )

    # 2) Port mismatch rejected
    with pytest.raises(HTTPException) as exc:
        verify_same_origin(
            _make_request(
                client_host="172.18.0.5",
                headers={
                    "Host": "oss.example.com:8443",
                    "X-Forwarded-Proto": "https",
                    "Origin": "https://oss.example.com",
                },
            )
        )
    assert exc.value.status_code == 403

    # 3) Untrusted peer cannot poison X-Forwarded-Host to match evil Origin
    with pytest.raises(HTTPException) as exc:
        verify_same_origin(
            _make_request(
                client_host="203.0.113.10",
                headers={
                    "Host": "oss.example.com",
                    "X-Forwarded-Host": "evil.example",
                    "X-Forwarded-Proto": "https",
                    "Origin": "https://evil.example",
                },
            )
        )
    assert exc.value.status_code == 403

    # 4) Rightmost X-Forwarded-Host from trusted chain overrides attacker's leftmost value
    verify_same_origin(
        _make_request(
            client_host="172.18.0.5",
            headers=[
                ("Host", "oss.example.com"),
                ("X-Forwarded-Host", "evil.example"),
                ("X-Forwarded-Host", "oss.example.com"),
                ("X-Forwarded-Proto", "https"),
                ("Origin", "https://oss.example.com"),
            ],
        )
    )

    # 5) Malicious X-Forwarded-Host / Origin / Referer / duplicate headers fail closed (403)
    malicious_header_sets: list[list[tuple[str, str]]] = [
        # Contradictory Sec-Fetch-Site even when Origin matches
        [
            ("Host", "oss.example.com"),
            ("X-Forwarded-Proto", "https"),
            ("Origin", "https://oss.example.com"),
            ("Sec-Fetch-Site", "cross-site"),
        ],
        [
            ("Host", "oss.example.com"),
            ("X-Forwarded-Proto", "https"),
            ("Origin", "https://oss.example.com"),
            ("Sec-Fetch-Site", "same-site"),
        ],
        # Duplicate Origin / Referer / Host headers
        [
            ("Host", "oss.example.com"),
            ("Origin", "http://oss.example.com"),
            ("Origin", "http://evil.example"),
        ],
        [
            ("Host", "oss.example.com"),
            ("Referer", "http://oss.example.com/a"),
            ("Referer", "http://evil.example/b"),
        ],
        [
            ("Host", "oss.example.com"),
            ("Host", "evil.example"),
            ("Origin", "http://oss.example.com"),
        ],
        # Userinfo / path injection in Origin, Referer, or X-Forwarded-Host
        [
            ("Host", "oss.example.com"),
            ("Origin", "http://user@oss.example.com"),
        ],
        [
            ("Host", "oss.example.com"),
            ("Origin", "http://oss.example.com/path"),
        ],
        [
            ("Host", "oss.example.com"),
            ("Referer", "http://user@oss.example.com/page"),
        ],
        [
            ("Host", "oss.example.com"),
            ("X-Forwarded-Host", "user@oss.example.com"),
            ("Origin", "http://oss.example.com"),
        ],
        [
            ("Host", "oss.example.com"),
            ("X-Forwarded-Host", "oss.example.com/injected"),
            ("Origin", "http://oss.example.com"),
        ],
    ]
    for hdrs in malicious_header_sets:
        with pytest.raises(HTTPException) as exc:
            verify_same_origin(_make_request(client_host="172.18.0.5", headers=hdrs))
        assert exc.value.status_code == 403, f"Expected 403 for headers: {hdrs!r}"


@pytest.mark.asyncio
async def test_same_origin_middleware_blocks_all_unsafe_api_routes(oss_client) -> None:
    client, _app = oss_client
    bad_origin = {"Origin": "https://evil.example"}
    bad_fetch_site = {"Sec-Fetch-Site": "cross-site"}

    unsafe_requests = [
        ("POST", f"/api/blocks/{TEST_BLOCK_ID}/rows", {"offset": 0, "limit": 10, "filters": {}}),
        ("POST", f"/api/blocks/{TEST_BLOCK_ID}/export/xlsx", {"filters": {}}),
        ("POST", f"/api/blocks/{TEST_BLOCK_ID}/facets/operator", {"offset": 0, "limit": 10, "filters": {}}),
        ("POST", f"/api/blocks/{TEST_BLOCK_ID}/actions/ping", {"payload": {}}),
        ("PUT", "/api/block-groups/nonexistent/settings", {"values": {}}),
        ("POST", "/api/block-groups/nonexistent/settings/test-connection/noop", {"values": {}}),
        ("POST", "/api/auth/login", {"username": "admin", "password": "Password123"}),
        ("POST", "/api/auth/logout", None),
        ("POST", "/api/auth/setup", {"username": "admin", "password": "Password123"}),
    ]

    for method, url, payload in unsafe_requests:
        res_origin = await client.request(method, url, json=payload, headers=bad_origin)
        assert res_origin.status_code == 403, f"{method} {url} should block cross-origin Origin"
        assert "detail" in res_origin.json()

        res_fetch = await client.request(method, url, json=payload, headers=bad_fetch_site)
        assert res_fetch.status_code == 403, f"{method} {url} should block Sec-Fetch-Site: cross-site"

    # Multipart XLSX import also rejected by middleware before reading upload body
    res_import = await client.post(
        f"/api/blocks/{TEST_BLOCK_ID}/import/xlsx",
        files={"file": ("test.xlsx", b"PK\x03\x04", "application/octet-stream")},
        headers=bad_origin,
    )
    assert res_import.status_code == 403

    # Legitimate same-origin HTTPS request behind trusted proxy succeeds
    res_ok = await client.post(
        f"/api/blocks/{TEST_BLOCK_ID}/rows",
        json={"offset": 0, "limit": 5, "filters": {}},
        headers={
            "Host": "oss.example.com",
            "X-Forwarded-Proto": "https",
            "Origin": "https://oss.example.com",
            "Sec-Fetch-Site": "same-origin",
        },
    )
    assert res_ok.status_code == 200
    assert len(res_ok.json()["rows"]) == 5


@pytest.mark.asyncio
async def test_sse_headers_are_http2_compliant_and_disable_proxy_buffering(oss_client) -> None:
    """SSE endpoints must emit Cache-Control + X-Accel-Buffering: no and NEVER Connection (forbidden in HTTP/2)."""
    _client, app = oss_client

    for path in ("/api/blocks/events", f"/api/blocks/{TEST_BLOCK_ID}/events"):
        captured_status: int | None = None
        captured_headers: dict[str, str] = {}
        first_chunk_seen = asyncio.Event()

        async def fake_receive() -> dict[str, object]:
            await first_chunk_seen.wait()
            return {"type": "http.disconnect"}

        async def fake_send(message: dict[str, object]) -> None:
            nonlocal captured_status
            if message["type"] == "http.response.start":
                captured_status = int(message["status"])  # type: ignore[arg-type]
                for k, v in message.get("headers", []):  # type: ignore[union-attr]
                    captured_headers[k.decode("latin-1").lower()] = v.decode("latin-1")
            elif message["type"] == "http.response.body":
                if message.get("body"):
                    first_chunk_seen.set()

        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "GET",
            "scheme": "http",
            "path": path,
            "raw_path": path.encode("ascii"),
            "query_string": b"",
            "headers": [(b"host", b"oss.example.com")],
            "client": ("172.18.0.5", 54321),
            "server": ("oss.example.com", 80),
        }
        await asyncio.wait_for(app(scope, fake_receive, fake_send), timeout=5.0)

        assert captured_status == 200
        assert captured_headers.get("content-type", "").startswith("text/event-stream")
        assert captured_headers.get("cache-control") == "no-cache, no-transform"
        assert captured_headers.get("x-accel-buffering") == "no"
        # RFC 9113 §8.2.2: hop-by-hop Connection header is forbidden in HTTP/2 responses
        assert "connection" not in captured_headers


@pytest.mark.asyncio
async def test_worker_backoff_caps_and_resets_on_settings_and_manual_sync() -> None:
    """Fast collectors cap retry backoff cleanly; settings save and manual sync_now reset backoff & wake scheduler."""
    from app.core.block_contract import BlockDefinition, CollectorSpec, ColumnSpec
    from app.worker import BlockWorker

    worker = BlockWorker()
    assert worker._max_error_backoff_seconds(60.0) == 120.0
    assert worker._max_error_backoff_seconds(120.0) == 240.0
    assert worker._max_error_backoff_seconds(300.0) == 300.0
    assert worker._max_error_backoff_seconds(3600.0) == 1800.0

    async def _noop_collector(_ctx) -> int:
        return 7

    blk = BlockDefinition(
        id="test_rtu_sched",
        title="Test RTU Sched",
        group_id="rtu_test",
        table_name="dummy",
        columns=(ColumnSpec(key="id", label="ID", type="integer"),),
        collector=CollectorSpec(handler=_noop_collector, interval_seconds=60.0, align_to_minute=True),
    )
    worker.registry.register(blk)

    # 1) settings_updated clears error backoff and wakes group scheduler
    sched_ev = worker._schedule_event_for(blk.id)
    sched_ev.clear()
    worker._error_backoffs[blk.id] = 120.0
    worker._wake_group_schedulers("rtu_test")
    assert blk.id not in worker._error_backoffs
    assert sched_ev.is_set() is True

    # 2) Successful manual sync_now (wake_scheduler=True) resets backoff and wakes scheduler
    await worker.db.connect()
    try:
        pool = worker.db.require_pool()
        async with pool.acquire() as conn:
            await conn.execute(
                "INSERT INTO core.block_state (block_id) VALUES ($1) ON CONFLICT DO NOTHING",
                blk.id,
            )
        sched_ev.clear()
        worker._error_backoffs[blk.id] = 120.0
        res = await worker.run_collector_once(blk, wait_if_running=True, wake_scheduler=True)
        assert res["status"] == "ok"
        assert blk.id not in worker._error_backoffs
        assert sched_ev.is_set() is True
    finally:
        if worker.db.pool is not None:
            async with worker.db.pool.acquire() as conn:
                await conn.execute("DELETE FROM core.block_state WHERE block_id = $1", blk.id)
        await worker.db.close()


def test_zeep_async_runtime_dependencies_are_declared_and_pinned() -> None:
    """Guard against runtime image regressions where dev-only pytest hid missing zeep[async] deps."""
    from pathlib import Path

    import zeep.transports as zt

    backend_dir = Path(__file__).resolve().parents[1]
    pyproject_text = (backend_dir / "pyproject.toml").read_text(encoding="utf-8")
    lock_text = (backend_dir / "requirements.lock").read_text(encoding="utf-8")

    assert "zeep[async]" in pyproject_text
    assert any(line.startswith("packaging==") for line in lock_text.splitlines())
    assert zt.HTTPX_PROXY_KWARG_NAME is not None
    transport = zt.AsyncTransport()
    assert transport is not None
