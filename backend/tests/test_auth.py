from __future__ import annotations

import asyncio
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import AsyncIterator

import pytest
import pytest_asyncio
from fastapi import Depends
from fastapi.responses import FileResponse
from httpx import ASGITransport, AsyncClient
from starlette.requests import Request

from app.auth import (
    Actor,
    AuthInvalidCredentialsError,
    AuthValidationError,
    LoginRateLimiter,
    change_user_password,
    extract_client_ip,
    get_current_actor,
    hash_password,
    hash_password_async,
    hash_session_token,
    revoke_all_sessions,
    should_use_secure_cookie,
    upsert_single_user,
    validate_password,
    validate_username,
    verify_password,
    verify_password_async,
)
from app.config import settings
from app.main import create_app


def test_password_hashing_and_validation_unit() -> None:
    h1 = hash_password("StrongPass123!")
    h2 = hash_password("StrongPass123!")
    assert h1.startswith("scrypt$")
    assert h1 != h2  # unique random salt per hash
    assert verify_password("StrongPass123!", h1) is True
    assert verify_password("WrongPass123!", h1) is False
    assert verify_password("StrongPass123!", "invalid-format") is False

    assert validate_username("  admin  ") == "admin"
    with pytest.raises(AuthValidationError):
        validate_username("a")
    with pytest.raises(AuthValidationError):
        validate_username("bad user")

    assert validate_password("12345678") == "12345678"
    with pytest.raises(AuthValidationError):
        validate_password("short")


def test_login_rate_limiter_sliding_window() -> None:
    limiter = LoginRateLimiter(max_attempts=3, window_seconds=60.0)
    assert limiter.check("10.0.0.1") is None
    limiter.record_failure("10.0.0.1")
    limiter.record_failure("10.0.0.1")
    assert limiter.check("10.0.0.1") is None
    limiter.record_failure("10.0.0.1")
    retry_after = limiter.check("10.0.0.1")
    assert retry_after is not None and retry_after >= 1
    assert limiter.check("10.0.0.2") is None
    limiter.reset("10.0.0.1")
    assert limiter.check("10.0.0.1") is None


@pytest_asyncio.fixture
async def auth_app() -> AsyncIterator[object]:
    """Spin up a real auth-enforced app while snapshotting and restoring live core.auth_* rows."""
    app = create_app(discover_blocks=True)
    async with app.router.lifespan_context(app):
        pool = app.state.db.require_pool()
        async with pool.acquire() as conn:
            saved_users = await conn.fetch(
                "SELECT id, username, password_hash, created_at, updated_at FROM core.auth_users"
            )
            saved_sessions = await conn.fetch(
                "SELECT token_hash, user_id, created_at, last_seen_at, expires_at, ip_address, user_agent "
                "FROM core.auth_sessions"
            )
            await conn.execute("DELETE FROM core.auth_sessions")
            await conn.execute("DELETE FROM core.auth_users")
        try:
            yield app
        finally:
            async with pool.acquire() as conn:
                async with conn.transaction():
                    await conn.execute("DELETE FROM core.auth_sessions")
                    await conn.execute("DELETE FROM core.auth_users")
                    for u in saved_users:
                        await conn.execute(
                            """
                            INSERT INTO core.auth_users (id, username, password_hash, created_at, updated_at)
                            VALUES ($1, $2, $3, $4, $5)
                            """,
                            u["id"],
                            u["username"],
                            u["password_hash"],
                            u["created_at"],
                            u["updated_at"],
                        )
                    for s in saved_sessions:
                        await conn.execute(
                            """
                            INSERT INTO core.auth_sessions
                                (token_hash, user_id, created_at, last_seen_at, expires_at, ip_address, user_agent)
                            VALUES ($1, $2, $3, $4, $5, $6, $7)
                            """,
                            s["token_hash"],
                            s["user_id"],
                            s["created_at"],
                            s["last_seen_at"],
                            s["expires_at"],
                            s["ip_address"],
                            s["user_agent"],
                        )


@pytest.mark.asyncio
async def test_first_run_setup_login_logout_and_route_protection(auth_app) -> None:
    transport = ASGITransport(app=auth_app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        # Health stays public for Docker healthcheck
        health = await client.get("/api/health")
        assert health.status_code == 200

        # Empty DB -> needs_setup=True, protected endpoints blocked with 401
        status = await client.get("/api/auth/status")
        assert status.status_code == 200
        assert status.json() == {
            "authenticated": False,
            "needs_setup": True,
            "username": None,
            "setup_token_required": False,
        }

        blocked = await client.get("/api/blocks")
        assert blocked.status_code == 401

        login_before_setup = await client.post(
            "/api/auth/login",
            json={"username": "admin", "password": "InitialPassword1"},
        )
        assert login_before_setup.status_code == 409

        # Setup validation checks
        bad_pw = await client.post(
            "/api/auth/setup",
            json={"username": "admin", "password": "123", "confirm_password": "123"},
        )
        assert bad_pw.status_code == 400

        mismatch = await client.post(
            "/api/auth/setup",
            json={"username": "admin", "password": "InitialPassword1", "confirm_password": "OtherPassword1"},
        )
        assert mismatch.status_code == 400

        # First-run setup creates single user and signs in via HttpOnly cookie
        setup_res = await client.post(
            "/api/auth/setup",
            json={
                "username": "operator",
                "password": "InitialPassword1",
                "confirm_password": "InitialPassword1",
            },
        )
        assert setup_res.status_code == 200
        assert setup_res.json() == {
            "authenticated": True,
            "needs_setup": False,
            "username": "operator",
        }
        set_cookie = setup_res.headers.get("set-cookie", "")
        assert f"{settings.oss_session_cookie_name}=" in set_cookie
        assert "HttpOnly" in set_cookie
        assert "SameSite=lax" in set_cookie or "samesite=lax" in set_cookie.lower()
        first_token = client.cookies.get(settings.oss_session_cookie_name)
        assert first_token

        # Second setup attempt is permanently rejected with 409
        setup_again = await client.post(
            "/api/auth/setup",
            json={
                "username": "hacker",
                "password": "AnotherPassword1",
                "confirm_password": "AnotherPassword1",
            },
        )
        assert setup_again.status_code == 409

        # Authenticated access to protected APIs succeeds
        blocks_ok = await client.get("/api/blocks")
        assert blocks_ok.status_code == 200
        assert len(blocks_ok.json()["blocks"]) >= 1

        status_ok = await client.get("/api/auth/status")
        assert status_ok.status_code == 200
        assert status_ok.json() == {
            "authenticated": True,
            "needs_setup": False,
            "username": "operator",
        }

        # Logout revokes DB session and clears cookie
        logout_res = await client.post("/api/auth/logout")
        assert logout_res.status_code == 200
        assert (await client.get("/api/blocks")).status_code == 401

        # Replaying revoked cookie manually still fails with 401
        replay = await client.get(
            "/api/blocks",
            cookies={settings.oss_session_cookie_name: first_token},
        )
        assert replay.status_code == 401

        # Wrong password -> 401; correct credentials -> 200
        wrong = await client.post(
            "/api/auth/login",
            json={"username": "operator", "password": "WrongPassword1"},
        )
        assert wrong.status_code == 401

        login_ok = await client.post(
            "/api/auth/login",
            json={"username": "operator", "password": "InitialPassword1"},
        )
        assert login_ok.status_code == 200
        assert login_ok.json()["authenticated"] is True
        assert (await client.get("/api/blocks")).status_code == 200


@pytest.mark.asyncio
async def test_change_password_revokes_other_sessions_and_rotates_token(auth_app) -> None:
    transport = ASGITransport(app=auth_app)
    async with AsyncClient(transport=transport, base_url="http://test") as client1:
        async with AsyncClient(transport=transport, base_url="http://test") as client2:
            r = await client1.post(
                "/api/auth/setup",
                json={
                    "username": "admin",
                    "password": "OldPassword123",
                    "confirm_password": "OldPassword123",
                },
            )
            assert r.status_code == 200

            r2 = await client2.post(
                "/api/auth/login",
                json={"username": "admin", "password": "OldPassword123"},
            )
            assert r2.status_code == 200
            assert (await client2.get("/api/blocks")).status_code == 200

            old_token_1 = client1.cookies.get(settings.oss_session_cookie_name)

            # Wrong current password rejected
            bad_cur = await client1.post(
                "/api/auth/change-password",
                json={
                    "current_password": "WrongCurrent1",
                    "new_password": "NewPassword456",
                    "confirm_password": "NewPassword456",
                },
            )
            assert bad_cur.status_code == 400

            # Same password rejected
            same_pw = await client1.post(
                "/api/auth/change-password",
                json={
                    "current_password": "OldPassword123",
                    "new_password": "OldPassword123",
                    "confirm_password": "OldPassword123",
                },
            )
            assert same_pw.status_code == 400

            # Valid password change rotates client1 session and revokes client2
            changed = await client1.post(
                "/api/auth/change-password",
                json={
                    "current_password": "OldPassword123",
                    "new_password": "NewPassword456",
                    "confirm_password": "NewPassword456",
                },
            )
            assert changed.status_code == 200
            new_token_1 = client1.cookies.get(settings.oss_session_cookie_name)
            assert new_token_1 and new_token_1 != old_token_1

            assert (await client1.get("/api/blocks")).status_code == 200
            assert (await client2.get("/api/blocks")).status_code == 401

            # Old password no longer works, new password works
            assert (
                await client2.post(
                    "/api/auth/login",
                    json={"username": "admin", "password": "OldPassword123"},
                )
            ).status_code == 401
            assert (
                await client2.post(
                    "/api/auth/login",
                    json={"username": "admin", "password": "NewPassword456"},
                )
            ).status_code == 200


@pytest.mark.asyncio
async def test_session_sliding_refresh_expiration_rate_limit_and_cli_helpers(auth_app) -> None:
    pool = auth_app.state.db.require_pool()
    transport = ASGITransport(app=auth_app)

    # CLI helper creates single user
    user, created = await upsert_single_user(pool, username="noc_admin", password="CliPassword123")
    assert created is True
    assert user["username"] == "noc_admin"

    async with AsyncClient(transport=transport, base_url="http://test") as client:
        # Sliding expiration refresh when last_seen_at is older than refresh window
        login = await client.post(
            "/api/auth/login",
            json={"username": "noc_admin", "password": "CliPassword123"},
        )
        assert login.status_code == 200
        raw_token = client.cookies.get(settings.oss_session_cookie_name)
        assert raw_token
        token_hash = hash_session_token(raw_token)

        old_seen = datetime.now(timezone.utc) - timedelta(hours=2)
        old_exp = datetime.now(timezone.utc) + timedelta(days=5)
        async with pool.acquire() as conn:
            await conn.execute(
                "UPDATE core.auth_sessions SET last_seen_at = $1, expires_at = $2 WHERE token_hash = $3",
                old_seen,
                old_exp,
                token_hash,
            )

        refreshed = await client.get("/api/blocks")
        assert refreshed.status_code == 200
        assert f"{settings.oss_session_cookie_name}=" in refreshed.headers.get("set-cookie", "")

        async with pool.acquire() as conn:
            new_exp = await conn.fetchval(
                "SELECT expires_at FROM core.auth_sessions WHERE token_hash = $1",
                token_hash,
            )
        assert new_exp > old_exp + timedelta(days=1)

        # Expired session rejected with 401 and removed from DB
        async with pool.acquire() as conn:
            await conn.execute(
                "UPDATE core.auth_sessions SET expires_at = $1 WHERE token_hash = $2",
                datetime.now(timezone.utc) - timedelta(seconds=5),
                token_hash,
            )
        assert (await client.get("/api/blocks")).status_code == 401

        # CLI upsert updates credentials and revokes active sessions
        login2 = await client.post(
            "/api/auth/login",
            json={"username": "noc_admin", "password": "CliPassword123"},
        )
        assert login2.status_code == 200
        user2, created2 = await upsert_single_user(
            pool, username="noc_root", password="UpdatedCliPassword9"
        )
        assert created2 is False
        assert user2["username"] == "noc_root"
        assert (await client.get("/api/blocks")).status_code == 401

        # Rate limiter locks out after 10 failed attempts from same IP
        for _ in range(10):
            fail = await client.post(
                "/api/auth/login",
                json={"username": "noc_root", "password": "BadPassword1"},
                headers={"X-Real-IP": "198.51.100.77"},
            )
            assert fail.status_code == 401

        limited = await client.post(
            "/api/auth/login",
            json={"username": "noc_root", "password": "UpdatedCliPassword9"},
            headers={"X-Real-IP": "198.51.100.77"},
        )
        assert limited.status_code == 429
        assert int(limited.headers.get("Retry-After", "0")) >= 1

        # Revoke helper works cleanly
        revoked = await revoke_all_sessions(pool)
        assert revoked == 0


def _make_scope_request(
    *,
    client_host: str,
    headers: dict[str, str] | None = None,
    scheme: str = "http",
) -> Request:
    raw_headers = [
        (k.lower().encode("latin-1"), v.encode("latin-1"))
        for k, v in (headers or {}).items()
    ]
    scope = {
        "type": "http",
        "method": "POST",
        "scheme": scheme,
        "path": "/api/auth/login",
        "query_string": b"",
        "headers": raw_headers,
        "client": (client_host, 54321),
        "server": ("test", 80),
    }
    return Request(scope)


def test_extract_client_ip_trusted_proxies_and_spoof_resistance() -> None:
    # Untrusted peer cannot spoof X-Forwarded-For or X-Real-IP
    req_untrusted = _make_scope_request(
        client_host="203.0.113.5",
        headers={
            "X-Forwarded-For": "192.0.2.1",
            "X-Real-IP": "192.0.2.2",
            "X-Forwarded-Proto": "https",
        },
    )
    assert extract_client_ip(req_untrusted) == "203.0.113.5"
    assert should_use_secure_cookie(req_untrusted) is False

    # Trusted web Nginx -> external NPM -> real client with attacker-spoofed leftmost XFF
    req_behind_npm = _make_scope_request(
        client_host="172.18.0.5",
        headers={
            "X-Forwarded-For": "203.0.113.99, 198.51.100.42, 192.168.1.10",
            "X-Real-IP": "192.168.1.10",
            "X-Forwarded-Proto": "https",
        },
    )
    assert extract_client_ip(req_behind_npm) == "198.51.100.42"
    assert should_use_secure_cookie(req_behind_npm) is True

    # Malformed X-Forwarded-For never leaks garbage into IP field
    req_garbage = _make_scope_request(
        client_host="172.18.0.5",
        headers={
            "X-Forwarded-For": "not-an-ip-spoofed-" + ("x" * 200),
            "X-Real-IP": "198.51.100.99",
        },
    )
    assert extract_client_ip(req_garbage) == "198.51.100.99"

    # IPv6 canonicalization & IPv4-mapped normalization prevent rate-limit splitting
    req_v6 = _make_scope_request(
        client_host="172.18.0.5",
        headers={"X-Forwarded-For": "2001:0db8:0000:0000::0001"},
    )
    assert extract_client_ip(req_v6) == "2001:db8::1"

    req_v4_mapped = _make_scope_request(
        client_host="172.18.0.5",
        headers={"X-Forwarded-For": "::ffff:198.51.100.9"},
    )
    assert extract_client_ip(req_v4_mapped) == "198.51.100.9"


def test_login_rate_limiter_oom_cap_and_eviction() -> None:
    limiter = LoginRateLimiter(
        max_attempts=3,
        window_seconds=60.0,
        max_keys=5,
        sweep_interval_seconds=0.0,
    )
    # Lock one IP completely
    for _ in range(3):
        limiter.record_failure("198.51.100.1")
    assert limiter.check("198.51.100.1") is not None

    # Flood 30 distinct IPs with single failures
    for i in range(30):
        limiter.record_failure(f"198.51.100.{10 + i}")

    # Hard memory cap strictly enforced, and locked IP was not evicted by single-attempt flood
    assert len(limiter._failures) <= 5
    assert limiter.check("198.51.100.1") is not None


@pytest.mark.asyncio
async def test_async_scrypt_does_not_block_event_loop() -> None:
    ticks = 0
    done = asyncio.Event()

    async def ticker() -> None:
        nonlocal ticks
        while not done.is_set():
            ticks += 1
            await asyncio.sleep(0.002)

    t = asyncio.create_task(ticker())
    try:
        hashes = await asyncio.gather(
            *(hash_password_async(f"AsyncPass{i}!") for i in range(3))
        )
        checks = await asyncio.gather(
            *(verify_password_async(f"AsyncPass{i}!", hashes[i]) for i in range(3))
        )
        assert all(checks)
        assert await verify_password_async("WrongPass!", hashes[0]) is False
    finally:
        done.set()
        await t

    assert ticks >= 2


@pytest.mark.asyncio
async def test_secure_cookie_origin_csrf_and_setup_guards(
    auth_app,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    transport = ASGITransport(app=auth_app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        # 1) Disable web setup -> 403
        monkeypatch.setattr(settings, "oss_allow_web_setup", False)
        disabled = await client.post(
            "/api/auth/setup",
            json={
                "username": "admin",
                "password": "InitialPassword1",
                "confirm_password": "InitialPassword1",
            },
        )
        assert disabled.status_code == 403

        # 2) Bootstrap setup token guard
        monkeypatch.setattr(settings, "oss_allow_web_setup", True)
        monkeypatch.setattr(settings, "oss_setup_token", "bootstrap-secret-42")
        status_with_token = await client.get("/api/auth/status")
        assert status_with_token.status_code == 200
        assert status_with_token.json() == {
            "authenticated": False,
            "needs_setup": True,
            "username": None,
            "setup_token_required": True,
        }
        no_tok = await client.post(
            "/api/auth/setup",
            json={
                "username": "admin",
                "password": "InitialPassword1",
                "confirm_password": "InitialPassword1",
            },
        )
        assert no_tok.status_code == 403

        bad_tok = await client.post(
            "/api/auth/setup",
            json={
                "username": "admin",
                "password": "InitialPassword1",
                "confirm_password": "InitialPassword1",
            },
            headers={"X-Setup-Token": "wrong-token"},
        )
        assert bad_tok.status_code == 403

        ok_setup = await client.post(
            "/api/auth/setup",
            json={
                "username": "admin",
                "password": "InitialPassword1",
                "confirm_password": "InitialPassword1",
            },
            headers={
                "X-Setup-Token": "bootstrap-secret-42",
                "X-Forwarded-Proto": "https",
                "Host": "oss.example.com",
                "Origin": "https://oss.example.com",
            },
        )
        assert ok_setup.status_code == 200
        set_cookie = ok_setup.headers.get("set-cookie", "")
        assert "Secure" in set_cookie or "secure" in set_cookie.lower()
        status_after = await client.get("/api/auth/status")
        assert status_after.status_code == 200
        assert "setup_token_required" not in status_after.json()

        # Login over plain http://test (no Secure flag so httpx sends cookie over http://test)
        http_login = await client.post(
            "/api/auth/login",
            json={"username": "admin", "password": "InitialPassword1"},
            headers={"Origin": "http://test"},
        )
        assert http_login.status_code == 200
        assert "secure" not in http_login.headers.get("set-cookie", "").lower()

        # 3) Logout CSRF protection (Origin / null / Referer / Sec-Fetch-Site)
        evil_origin = await client.post(
            "/api/auth/logout",
            headers={"Origin": "https://evil.example"},
        )
        assert evil_origin.status_code == 403
        assert (await client.get("/api/blocks")).status_code == 200

        null_origin = await client.post(
            "/api/auth/logout",
            headers={"Origin": "null"},
        )
        assert null_origin.status_code == 403
        assert (await client.get("/api/blocks")).status_code == 200

        evil_referer = await client.post(
            "/api/auth/logout",
            headers={"Referer": "http://sub.test/attack"},
        )
        assert evil_referer.status_code == 403
        assert (await client.get("/api/blocks")).status_code == 200

        cross_site = await client.post(
            "/api/auth/logout",
            headers={"Sec-Fetch-Site": "cross-site"},
        )
        assert cross_site.status_code == 403
        assert (await client.get("/api/blocks")).status_code == 200

        # Same-origin logout succeeds
        same_origin_logout = await client.post(
            "/api/auth/logout",
            headers={"Origin": "http://test"},
        )
        assert same_origin_logout.status_code == 200
        assert (await client.get("/api/blocks")).status_code == 401


@pytest.mark.asyncio
async def test_change_password_rate_limit_and_concurrent_toctou(auth_app) -> None:
    pool = auth_app.state.db.require_pool()
    await upsert_single_user(pool, username="admin", password="StartPassword123")

    # Concurrent password changes with the same old password: exactly one succeeds (FOR UPDATE)
    results = await asyncio.gather(
        change_user_password(
            pool,
            current_password="StartPassword123",
            new_password="WinnerPassword1!",
        ),
        change_user_password(
            pool,
            current_password="StartPassword123",
            new_password="LoserPassword2!",
        ),
        return_exceptions=True,
    )
    successes = [r for r in results if not isinstance(r, BaseException)]
    failures = [r for r in results if isinstance(r, AuthInvalidCredentialsError)]
    assert len(successes) == 1
    assert len(failures) == 1

    # Rate limit on POST /api/auth/change-password
    transport = ASGITransport(app=auth_app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        winner_pw = "WinnerPassword1!" if successes[0] else "LoserPassword2!"
        # Re-set known password cleanly for HTTP test
        await upsert_single_user(pool, username="admin", password="KnownPassword123")
        login = await client.post(
            "/api/auth/login",
            json={"username": "admin", "password": "KnownPassword123"},
            headers={"X-Real-IP": "198.51.100.88"},
        )
        assert login.status_code == 200

        for _ in range(10):
            bad = await client.post(
                "/api/auth/change-password",
                json={
                    "current_password": "WrongPassword999",
                    "new_password": "NextPassword456",
                    "confirm_password": "NextPassword456",
                },
                headers={"X-Real-IP": "198.51.100.88"},
            )
            assert bad.status_code == 400

        limited = await client.post(
            "/api/auth/change-password",
            json={
                "current_password": "KnownPassword123",
                "new_password": "NextPassword456",
                "confirm_password": "NextPassword456",
            },
            headers={"X-Real-IP": "198.51.100.88"},
        )
        assert limited.status_code == 429
        assert int(limited.headers.get("Retry-After", "0")) >= 1
        _ = winner_pw


@pytest.mark.asyncio
async def test_sliding_session_refresh_on_streaming_and_file_responses(auth_app) -> None:
    pool = auth_app.state.db.require_pool()
    await upsert_single_user(pool, username="stream_user", password="StreamPassword123")

    with tempfile.NamedTemporaryFile(suffix=".txt", delete=False) as tf:
        tf.write(b"ok")
        tmp_path = Path(tf.name)

    @auth_app.get("/api/_test_file_refresh")
    async def _test_file_route(_actor: Actor = Depends(get_current_actor)) -> FileResponse:
        return FileResponse(path=str(tmp_path), media_type="text/plain")

    try:
        transport = ASGITransport(app=auth_app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            login = await client.post(
                "/api/auth/login",
                json={"username": "stream_user", "password": "StreamPassword123"},
            )
            assert login.status_code == 200
            raw_token = client.cookies.get(settings.oss_session_cookie_name)
            assert raw_token
            token_hash = hash_session_token(raw_token)

            # 1) StreamingResponse (real SSE /events endpoint) delivers refreshed Set-Cookie
            old_seen = datetime.now(timezone.utc) - timedelta(hours=2)
            async with pool.acquire() as conn:
                await conn.execute(
                    "UPDATE core.auth_sessions SET last_seen_at = $1 WHERE token_hash = $2",
                    old_seen,
                    token_hash,
                )

            first_block_id = auth_app.state.registry.list_blocks()[0].id
            captured_status: int | None = None
            captured_headers: list[tuple[bytes, bytes]] = []
            first_chunk_seen = asyncio.Event()

            async def fake_receive() -> dict[str, object]:
                await first_chunk_seen.wait()
                return {"type": "http.disconnect"}

            async def fake_send(message: dict[str, object]) -> None:
                nonlocal captured_status
                if message["type"] == "http.response.start":
                    captured_status = int(message["status"])  # type: ignore[arg-type]
                    captured_headers.extend(message.get("headers", []))  # type: ignore[arg-type]
                elif message["type"] == "http.response.body":
                    if message.get("body"):
                        first_chunk_seen.set()

            sse_scope = {
                "type": "http",
                "asgi": {"version": "3.0"},
                "http_version": "1.1",
                "method": "GET",
                "scheme": "http",
                "path": f"/api/blocks/{first_block_id}/events",
                "raw_path": f"/api/blocks/{first_block_id}/events".encode("ascii"),
                "query_string": b"",
                "headers": [
                    (b"host", b"test"),
                    (b"cookie", f"{settings.oss_session_cookie_name}={raw_token}".encode("latin-1")),
                ],
                "client": ("127.0.0.1", 54321),
                "server": ("test", 80),
            }
            await asyncio.wait_for(auth_app(sse_scope, fake_receive, fake_send), timeout=5.0)
            assert captured_status == 200
            sse_set_cookies = [
                v.decode("latin-1")
                for k, v in captured_headers
                if k.lower() == b"set-cookie"
            ]
            assert any(f"{settings.oss_session_cookie_name}=" in sc for sc in sse_set_cookies)

            # 2) FileResponse delivers refreshed Set-Cookie
            async with pool.acquire() as conn:
                await conn.execute(
                    "UPDATE core.auth_sessions SET last_seen_at = $1 WHERE token_hash = $2",
                    old_seen,
                    token_hash,
                )

            file_res = await client.get("/api/_test_file_refresh")
            assert file_res.status_code == 200
            assert file_res.content == b"ok"
            assert f"{settings.oss_session_cookie_name}=" in file_res.headers.get("set-cookie", "")
    finally:
        tmp_path.unlink(missing_ok=True)


@pytest.mark.asyncio
async def test_setup_accepts_bootstrap_token_in_json_body(auth_app, monkeypatch) -> None:
    monkeypatch.setattr(settings, "oss_allow_web_setup", True)
    monkeypatch.setattr(settings, "oss_setup_token", "body-token-99")
    transport = ASGITransport(app=auth_app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        status = await client.get("/api/auth/status")
        assert status.status_code == 200
        assert status.json()["setup_token_required"] is True

        wrong = await client.post(
            "/api/auth/setup",
            json={
                "username": "noc",
                "password": "InitialPassword1",
                "confirm_password": "InitialPassword1",
                "setup_token": "wrong-body-token",
            },
        )
        assert wrong.status_code == 403

        ok = await client.post(
            "/api/auth/setup",
            json={
                "username": "noc",
                "password": "InitialPassword1",
                "confirm_password": "InitialPassword1",
                "setup_token": "body-token-99",
            },
        )
        assert ok.status_code == 200
        assert ok.json() == {
            "authenticated": True,
            "needs_setup": False,
            "username": "noc",
        }


@pytest.mark.asyncio
async def test_setup_fast_fails_before_scrypt_and_rate_limits_without_token(
    auth_app,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import app.auth as auth_mod

    monkeypatch.setattr(settings, "oss_allow_web_setup", True)
    monkeypatch.setattr(settings, "oss_setup_token", "")
    auth_app.state.login_rate_limiter = LoginRateLimiter(max_attempts=3, window_seconds=60.0)

    transport = ASGITransport(app=auth_app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        ok = await client.post(
            "/api/auth/setup",
            json={
                "username": "admin",
                "password": "InitialPassword1",
                "confirm_password": "InitialPassword1",
            },
        )
        assert ok.status_code == 200

        async def _forbid_scrypt(_password: str) -> str:
            raise AssertionError("hash_password_async must not run when user already exists")

        monkeypatch.setattr(auth_mod, "hash_password_async", _forbid_scrypt)

        for _ in range(3):
            dup = await client.post(
                "/api/auth/setup",
                json={
                    "username": "attacker",
                    "password": "AnotherPassword1",
                    "confirm_password": "AnotherPassword1",
                },
            )
            assert dup.status_code == 409

        throttled = await client.post(
            "/api/auth/setup",
            json={
                "username": "attacker",
                "password": "AnotherPassword1",
                "confirm_password": "AnotherPassword1",
            },
        )
        assert throttled.status_code == 429
