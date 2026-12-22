from __future__ import annotations

from datetime import datetime, timezone

import httpx
import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient

from app.config import settings
from app.core.block_contract import (
    BlockDefinition,
    CollectorSpec,
    ColumnSpec,
    ConnectionTestResult,
    ConnectionTestSpec,
    GroupSettingsSpec,
    SettingFieldSpec,
)
from app.core.schedule_settings import (
    compute_next_run_at,
    resolve_block_schedule,
    schedule_keys_for_block,
)
from app.core.secrets_crypto import (
    SECRET_ENC_PREFIX,
    SecretDecryptionError,
    decrypt_secret,
    encrypt_secret,
    generate_encryption_key,
    migrate_plaintext_secrets_in_db,
)
from app.core.settings_store import get_group_settings_raw
from app.main import create_app
from tests.conftest import bypass_auth_for_test
from blocks.directories.connection_checks import (
    check_dadata_api_connection,
    check_geoip_noc_connection,
)


SYNTHETIC_GROUP_ID = "test_settings_group"
SYNTHETIC_EMPTY_GROUP_ID = "test_empty_settings_group"


@pytest_asyncio.fixture
async def settings_client():
    app = create_app(discover_blocks=True)
    bypass_auth_for_test(app)
    async with app.router.lifespan_context(app):
        async def _synthetic_conn_test(effective: dict[str, str]) -> ConnectionTestResult:
            login = effective.get("api_login", "")
            password = effective.get("api_password", "")
            if not login or not password:
                return ConnectionTestResult(ok=False, message="Не заданы логин или пароль")
            if password == "super-secret-value" or password == "draft-secret":
                return ConnectionTestResult(
                    ok=True,
                    message=f"Успешный вход для {login}",
                    details={"login": login, "used_draft": password == "draft-secret"},
                )
            return ConnectionTestResult(ok=False, message="Неверный пароль")

        app.state.registry.register_group_settings(
            GroupSettingsSpec(
                group_id=SYNTHETIC_GROUP_ID,
                group_title="Тестовый блок",
                description="Тестовые настройки",
                fields=(
                    SettingFieldSpec(
                        key="api_login",
                        label="Логин",
                        type="text",
                        section="Авторизация",
                        section_url="https://example.invalid/personal",
                    ),
                    SettingFieldSpec(
                        key="api_password",
                        label="Пароль",
                        type="password",
                        secret=True,
                        section="Авторизация",
                    ),
                ),
                connection_tests=(
                    ConnectionTestSpec(
                        id="synthetic_auth",
                        section="Авторизация",
                        handler=_synthetic_conn_test,
                    ),
                ),
            )
        )
        async def _dummy_collector(_ctx):
            return 0

        app.state.registry.register(
            BlockDefinition(
                id="test_sched_section",
                title="Тестовая секция с автозагрузкой",
                group_id=SYNTHETIC_GROUP_ID,
                group="Тестовый блок",
                table_name="dummy_sched_tbl",
                columns=(ColumnSpec(key="name", label="Имя"),),
                collector=CollectorSpec(
                    handler=_dummy_collector,
                    interval_seconds=43_200.0,
                    run_on_start=True,
                ),
            )
        )
        app.state.registry.register(
            BlockDefinition(
                id="test_empty_section",
                title="Пустая секция",
                group_id=SYNTHETIC_EMPTY_GROUP_ID,
                group="Блок без полей",
                table_name="dummy_tbl",
                columns=(ColumnSpec(key="name", label="Имя"),),
            )
        )

        pool = app.state.db.require_pool()
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            try:
                yield client, pool
            finally:
                async with pool.acquire() as conn:
                    await conn.execute(
                        "DELETE FROM core.block_group_settings WHERE group_id IN ($1, $2)",
                        SYNTHETIC_GROUP_ID,
                        SYNTHETIC_EMPTY_GROUP_ID,
                    )


@pytest.mark.asyncio
async def test_directories_group_exposes_geoip_noc_settings_and_group_id(settings_client) -> None:
    client, _pool = settings_client

    blocks_res = await client.get("/api/blocks")
    assert blocks_res.status_code == 200
    numbering = next(b for b in blocks_res.json()["blocks"] if b["id"] == "directories_numbering")
    assert numbering["group_id"] == "directories"
    assert numbering["group"] == "Справочники"

    res = await client.get("/api/block-groups/directories/settings")
    assert res.status_code == 200
    body = res.json()
    assert body["group_id"] == "directories"
    assert body["group_title"] == "Справочники"
    by_key = {f["key"]: f for f in body["fields"]}
    assert {
        "geoip_noc_login",
        "geoip_noc_password",
        "dadata_api_key",
        "dadata_secret_key",
    }.issubset(by_key.keys())
    # Auto-download timing fields are exposed for both collector sections in "Справочники"
    for block_id in ("directories_numbering", "directories_grchc_ip"):
        skeys = schedule_keys_for_block(block_id)
        for key in skeys.values():
            assert key in by_key, f"Missing schedule setting {key!r} for {block_id}"
    assert [s["block_id"] for s in body["schedules"]] == [
        "directories_numbering",
        "directories_grchc_ip",
    ]
    assert by_key["geoip_noc_login"]["secret"] is False
    assert by_key["geoip_noc_login"]["section_url"] == "https://geoip.noc.gov.ru/personal"
    assert by_key["geoip_noc_password"]["secret"] is True
    assert by_key["geoip_noc_password"]["type"] == "password"
    # Secret must never be echoed back over GET
    assert by_key["geoip_noc_password"]["value"] == ""
    for dadata_key in ("dadata_api_key", "dadata_secret_key"):
        assert by_key[dadata_key]["secret"] is True
        assert by_key[dadata_key]["type"] == "password"
        assert by_key[dadata_key]["section_url"] == "https://dadata.ru/profile/#info"
        assert by_key[dadata_key]["value"] == ""


@pytest.mark.asyncio
async def test_group_settings_save_redact_preserve_and_clear_secret(settings_client) -> None:
    client, pool = settings_client

    # Save login and secret password
    save_res = await client.put(
        f"/api/block-groups/{SYNTHETIC_GROUP_ID}/settings",
        json={"values": {"api_login": "operator@example.com", "api_password": "super-secret-value"}},
    )
    assert save_res.status_code == 200
    saved = {f["key"]: f for f in save_res.json()["fields"]}
    assert saved["api_login"]["value"] == "operator@example.com"
    assert saved["api_login"]["has_value"] is True
    assert saved["api_password"]["value"] == ""
    assert saved["api_password"]["has_value"] is True

    # Worker/collector raw helper reads actual plaintext values
    raw = await get_group_settings_raw(pool, SYNTHETIC_GROUP_ID)
    assert raw == {
        "api_login": "operator@example.com",
        "api_password": "super-secret-value",
    }

    # Updating login with blank password preserves existing saved password
    update_res = await client.put(
        f"/api/block-groups/{SYNTHETIC_GROUP_ID}/settings",
        json={"values": {"api_login": "new-login", "api_password": ""}},
    )
    assert update_res.status_code == 200
    updated = {f["key"]: f for f in update_res.json()["fields"]}
    assert updated["api_login"]["value"] == "new-login"
    assert updated["api_password"]["has_value"] is True
    assert (await get_group_settings_raw(pool, SYNTHETIC_GROUP_ID))["api_password"] == "super-secret-value"

    # Explicit clear_keys removes saved secret
    clear_res = await client.put(
        f"/api/block-groups/{SYNTHETIC_GROUP_ID}/settings",
        json={"values": {}, "clear_keys": ["api_password"]},
    )
    assert clear_res.status_code == 200
    cleared = {f["key"]: f for f in clear_res.json()["fields"]}
    assert cleared["api_password"]["has_value"] is False
    assert "api_password" not in (await get_group_settings_raw(pool, SYNTHETIC_GROUP_ID))

    # Reject unknown key with 400 and unknown group with 404
    bad_key = await client.put(
        f"/api/block-groups/{SYNTHETIC_GROUP_ID}/settings",
        json={"values": {"nonexistent_key": "x"}},
    )
    assert bad_key.status_code == 400

    missing_group = await client.get("/api/block-groups/does_not_exist/settings")
    assert missing_group.status_code == 404

    # Any data block without explicit GROUP_SETTINGS still gets synthesized settings endpoint
    empty_res = await client.get(f"/api/block-groups/{SYNTHETIC_EMPTY_GROUP_ID}/settings")
    assert empty_res.status_code == 200
    assert empty_res.json()["group_title"] == "Блок без полей"
    assert empty_res.json()["fields"] == []


@pytest.mark.asyncio
async def test_collector_schedule_settings_save_validation_and_next_run(settings_client) -> None:
    client, pool = settings_client
    skeys = schedule_keys_for_block("test_sched_section")

    # Defaults derive from CollectorSpec (43200s -> 12h, enabled=True, run_on_start=True)
    init_res = await client.get(f"/api/block-groups/{SYNTHETIC_GROUP_ID}/settings")
    assert init_res.status_code == 200
    init_body = init_res.json()
    init_fields = {f["key"]: f for f in init_body["fields"]}
    assert init_fields[skeys["enabled"]]["value"] is True
    assert init_fields[skeys["mode"]]["value"] == "interval"
    assert init_fields[skeys["interval_hours"]]["value"] == 12
    assert init_fields[skeys["run_on_start"]]["value"] is True
    assert len(init_body["schedules"]) == 1
    assert init_body["schedules"][0]["next_run_at"] is not None

    # Save daily schedule at 04:30 Asia/Novosibirsk
    save_res = await client.put(
        f"/api/block-groups/{SYNTHETIC_GROUP_ID}/settings",
        json={
            "values": {
                skeys["enabled"]: True,
                skeys["mode"]: "daily",
                skeys["daily_time"]: "04:30",
                skeys["timezone"]: "Asia/Novosibirsk",
                skeys["run_on_start"]: False,
            }
        },
    )
    assert save_res.status_code == 200
    saved_sched = save_res.json()["schedules"][0]
    assert saved_sched["enabled"] is True
    assert saved_sched["mode"] == "daily"
    assert saved_sched["daily_time"] == "04:30"
    assert saved_sched["timezone"] == "Asia/Novosibirsk"
    assert saved_sched["run_on_start"] is False

    # Pure next-run math verification for daily mode (04:30 UTC+7 == 21:30 UTC previous day)
    raw = await get_group_settings_raw(pool, SYNTHETIC_GROUP_ID)
    dummy_block = BlockDefinition(
        id="test_sched_section",
        title="Тест",
        group_id=SYNTHETIC_GROUP_ID,
        table_name="dummy_sched_tbl",
        columns=(ColumnSpec(key="name", label="Имя"),),
    )
    resolved = resolve_block_schedule(dummy_block, raw)
    # 2026-12-20 18:00 UTC = 2026-12-21 01:00 UTC+7 -> next 04:30 UTC+7 is 2026-12-20 21:30 UTC
    next_run = compute_next_run_at(resolved, now_utc=datetime(2026, 12, 20, 18, 0, tzinfo=timezone.utc))
    assert next_run == datetime(2026, 12, 20, 21, 30, tzinfo=timezone.utc)

    # Disable auto-sync -> next_run_at becomes None
    dis_res = await client.put(
        f"/api/block-groups/{SYNTHETIC_GROUP_ID}/settings",
        json={"values": {skeys["enabled"]: False}},
    )
    assert dis_res.status_code == 200
    assert dis_res.json()["schedules"][0]["enabled"] is False
    assert dis_res.json()["schedules"][0]["next_run_at"] is None

    # Invalid time / interval / mode rejected with 400
    bad_time = await client.put(
        f"/api/block-groups/{SYNTHETIC_GROUP_ID}/settings",
        json={"values": {skeys["daily_time"]: "25:99"}},
    )
    assert bad_time.status_code == 400

    bad_hours = await client.put(
        f"/api/block-groups/{SYNTHETIC_GROUP_ID}/settings",
        json={"values": {skeys["interval_hours"]: "0.01"}},
    )
    assert bad_hours.status_code == 400

    bad_mode = await client.put(
        f"/api/block-groups/{SYNTHETIC_GROUP_ID}/settings",
        json={"values": {skeys["mode"]: "weekly"}},
    )
    assert bad_mode.status_code == 400


@pytest.mark.asyncio
async def test_every_auth_section_in_all_blocks_has_connection_test(settings_client) -> None:
    """Platform invariant: every settings section with secret/auth fields MUST expose a connection test."""
    client, _pool = settings_client

    blocks_res = await client.get("/api/blocks")
    assert blocks_res.status_code == 200
    groups = blocks_res.json()["groups"]
    assert groups

    for grp in groups:
        gid = grp["id"]
        sres = await client.get(f"/api/block-groups/{gid}/settings")
        assert sres.status_code == 200
        body = sres.json()
        secret_sections = {
            f.get("section") or "Основные настройки"
            for f in body["fields"]
            if f.get("secret")
        }
        tested_sections = {ct["section"] for ct in body.get("connection_tests", [])}
        missing = secret_sections - tested_sections
        assert not missing, (
            f"Block group {gid!r} has auth/secret section(s) without ConnectionTestSpec: {sorted(missing)}"
        )

    # Specifically confirm directories exposes both geoip_noc and dadata_api checks
    dir_res = await client.get("/api/block-groups/directories/settings")
    assert {ct["id"] for ct in dir_res.json()["connection_tests"]} == {"geoip_noc", "dadata_api"}


@pytest.mark.asyncio
async def test_connection_test_endpoint_uses_draft_without_modifying_db(settings_client) -> None:
    client, pool = settings_client

    # Persist initial credentials
    await client.put(
        f"/api/block-groups/{SYNTHETIC_GROUP_ID}/settings",
        json={"values": {"api_login": "saved_user", "api_password": "super-secret-value"}},
    )
    before_raw = await get_group_settings_raw(pool, SYNTHETIC_GROUP_ID)

    # 1. Test using stored secret (blank password in draft -> preserves stored secret)
    res_saved = await client.post(
        f"/api/block-groups/{SYNTHETIC_GROUP_ID}/settings/test-connection/synthetic_auth",
        json={"values": {"api_login": "saved_user", "api_password": ""}},
    )
    assert res_saved.status_code == 200
    body_saved = res_saved.json()
    assert body_saved["ok"] is True
    assert body_saved["details"]["login"] == "saved_user"
    assert body_saved["details"]["used_draft"] is False

    # 2. Test using unsaved draft values (must NOT persist to DB)
    res_draft = await client.post(
        f"/api/block-groups/{SYNTHETIC_GROUP_ID}/settings/test-connection/synthetic_auth",
        json={"values": {"api_login": "draft_user", "api_password": "draft-secret"}},
    )
    assert res_draft.status_code == 200
    assert res_draft.json()["ok"] is True
    assert res_draft.json()["details"] == {"login": "draft_user", "used_draft": True}

    # 3. Test with clear_keys in memory (must NOT delete stored secret from DB)
    res_cleared = await client.post(
        f"/api/block-groups/{SYNTHETIC_GROUP_ID}/settings/test-connection/synthetic_auth",
        json={"values": {"api_login": "saved_user"}, "clear_keys": ["api_password"]},
    )
    assert res_cleared.status_code == 200
    assert res_cleared.json()["ok"] is False

    # Confirm DB remained 100% untouched by all connection checks
    assert await get_group_settings_raw(pool, SYNTHETIC_GROUP_ID) == before_raw

    # 4. Unknown test_id -> 404, unknown setting key -> 400
    missing_test = await client.post(
        f"/api/block-groups/{SYNTHETIC_GROUP_ID}/settings/test-connection/unknown_probe",
        json={},
    )
    assert missing_test.status_code == 404

    bad_key = await client.post(
        f"/api/block-groups/{SYNTHETIC_GROUP_ID}/settings/test-connection/synthetic_auth",
        json={"values": {"not_a_real_key": "123"}},
    )
    assert bad_key.status_code == 400


@pytest.mark.asyncio
async def test_geoip_noc_and_dadata_read_only_connection_probes() -> None:
    # --- GeoIP NOC ---
    missing_geoip = await check_geoip_noc_connection({})
    assert missing_geoip.ok is False

    geoip_calls: list[tuple[str, str]] = []

    def geoip_handler(request: httpx.Request) -> httpx.Response:
        geoip_calls.append((request.method, request.url.path))
        if request.url.path == "/api/auth/login":
            if b"badpass" in request.content:
                return httpx.Response(401, json={"error": "unauthorized"})
            return httpx.Response(200, json={"ok": True})
        if request.url.path == "/api/files":
            return httpx.Response(
                200,
                json={
                    "city": {"csv": {"filename": "city.zip", "filedate": "2026-12-20"}},
                    "asn": {"csv": {"filename": "asn.zip", "filedate": "2026-12-20"}},
                },
            )
        if request.url.path == "/api/auth/logout":
            return httpx.Response(200, json={"ok": True})
        raise AssertionError(f"Unexpected GeoIP request: {request.method} {request.url}")

    bad_geoip = await check_geoip_noc_connection(
        {"geoip_noc_login": "user", "geoip_noc_password": "badpass"},
        transport=httpx.MockTransport(geoip_handler),
    )
    assert bad_geoip.ok is False

    geoip_calls.clear()
    ok_geoip = await check_geoip_noc_connection(
        {"geoip_noc_login": "user", "geoip_noc_password": "goodpass"},
        transport=httpx.MockTransport(geoip_handler),
    )
    assert ok_geoip.ok is True
    assert ok_geoip.details["city_filedate"] == "2026-12-20"
    assert geoip_calls == [
        ("POST", "/api/auth/login"),
        ("GET", "/api/files"),
        ("POST", "/api/auth/logout"),
    ]

    # --- DaData API ---
    missing_dadata = await check_dadata_api_connection({})
    assert missing_dadata.ok is False

    dadata_calls: list[tuple[str, str]] = []

    def dadata_handler(request: httpx.Request) -> httpx.Response:
        dadata_calls.append((request.method, str(request.url)))
        auth = request.headers.get("Authorization")
        secret = request.headers.get("X-Secret")
        if request.url.path.endswith("/status/address"):
            if auth != "Token valid-token":
                return httpx.Response(403, json={"message": "Forbidden"})
            return httpx.Response(200, json={"state": "ENABLED"})
        if request.url.path.endswith("/profile/balance"):
            if auth != "Token valid-token" or secret != "valid-secret":
                return httpx.Response(403, json={"message": "Bad secret"})
            return httpx.Response(200, json={"balance": 123.45})
        raise AssertionError(f"Unexpected DaData request: {request.method} {request.url}")

    bad_token = await check_dadata_api_connection(
        {"dadata_api_key": "wrong-token"},
        transport=httpx.MockTransport(dadata_handler),
    )
    assert bad_token.ok is False

    dadata_calls.clear()
    token_only_ok = await check_dadata_api_connection(
        {"dadata_api_key": "valid-token"},
        transport=httpx.MockTransport(dadata_handler),
    )
    assert token_only_ok.ok is True
    assert len(dadata_calls) == 1 and dadata_calls[0][0] == "GET"

    bad_secret = await check_dadata_api_connection(
        {"dadata_api_key": "valid-token", "dadata_secret_key": "wrong-secret"},
        transport=httpx.MockTransport(dadata_handler),
    )
    assert bad_secret.ok is False
    assert "X-Secret" in bad_secret.message

    both_ok = await check_dadata_api_connection(
        {"dadata_api_key": "valid-token", "dadata_secret_key": "valid-secret"},
        transport=httpx.MockTransport(dadata_handler),
    )
    assert both_ok.ok is True
    assert both_ok.details["balance"] == 123.45
    assert "123.45" in both_ok.message


@pytest.mark.asyncio
async def test_secret_encryption_roundtrip_legacy_plaintext_and_scoped_migration(
    settings_client,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, pool = settings_client

    # 1) Opt-in mode (no key): plaintext stored and read back cleanly
    monkeypatch.setattr(settings, "oss_settings_encryption_key", "")
    assert encrypt_secret("legacy-secret") == "legacy-secret"
    assert decrypt_secret("legacy-secret") == "legacy-secret"

    save_plain = await client.put(
        f"/api/block-groups/{SYNTHETIC_GROUP_ID}/settings",
        json={"values": {"api_login": "enc_user", "api_password": "legacy-password"}},
    )
    assert save_plain.status_code == 200
    async with pool.acquire() as conn:
        stored_plain = await conn.fetchval(
            "SELECT value FROM core.block_group_settings WHERE group_id = $1 AND setting_key = 'api_password'",
            SYNTHETIC_GROUP_ID,
        )
    assert stored_plain == "legacy-password"

    # 2) Enable key: legacy plaintext still reads cleanly; scoped migration encrypts ONLY synthetic group
    key = generate_encryption_key()
    monkeypatch.setattr(settings, "oss_settings_encryption_key", key)
    assert (await get_group_settings_raw(pool, SYNTHETIC_GROUP_ID))["api_password"] == "legacy-password"

    migrated = await migrate_plaintext_secrets_in_db(pool, group_id=SYNTHETIC_GROUP_ID)
    assert migrated == 1
    # Idempotent second run
    assert await migrate_plaintext_secrets_in_db(pool, group_id=SYNTHETIC_GROUP_ID) == 0

    async with pool.acquire() as conn:
        stored_enc = await conn.fetchval(
            "SELECT value FROM core.block_group_settings WHERE group_id = $1 AND setting_key = 'api_password'",
            SYNTHETIC_GROUP_ID,
        )
    assert stored_enc.startswith(SECRET_ENC_PREFIX)
    assert "legacy-password" not in stored_enc
    assert (await get_group_settings_raw(pool, SYNTHETIC_GROUP_ID))["api_password"] == "legacy-password"

    # 3) Saving a new secret writes encrypted enc:v1:... directly
    save_enc = await client.put(
        f"/api/block-groups/{SYNTHETIC_GROUP_ID}/settings",
        json={"values": {"api_password": "fresh-secret-99"}},
    )
    assert save_enc.status_code == 200
    saved_fields = {f["key"]: f for f in save_enc.json()["fields"]}
    assert saved_fields["api_password"]["value"] == ""
    assert saved_fields["api_password"]["has_value"] is True
    async with pool.acquire() as conn:
        stored_enc2 = await conn.fetchval(
            "SELECT value FROM core.block_group_settings WHERE group_id = $1 AND setting_key = 'api_password'",
            SYNTHETIC_GROUP_ID,
        )
    assert stored_enc2.startswith(SECRET_ENC_PREFIX)
    assert (await get_group_settings_raw(pool, SYNTHETIC_GROUP_ID))["api_password"] == "fresh-secret-99"

    # 4) Wrong key raises SecretDecryptionError
    monkeypatch.setattr(settings, "oss_settings_encryption_key", generate_encryption_key())
    with pytest.raises(SecretDecryptionError):
        decrypt_secret(stored_enc2)


@pytest.mark.asyncio
async def test_url_change_blocks_stored_secret_exfiltration_and_sanitizes_errors() -> None:
    app = create_app(discover_blocks=False)
    bypass_auth_for_test(app)
    url_group_id = "test_ssrf_secret_guard"
    observed_secrets: list[str] = []

    async def _probe_handler(effective: dict[str, str]) -> ConnectionTestResult:
        if effective.get("server_url") == "https://crash.example":
            raise RuntimeError("internal-secret-leak=DO_NOT_EXPOSE")
        observed_secrets.append(effective.get("api_password", ""))
        return ConnectionTestResult(ok=bool(effective.get("api_password")), message="checked")

    async with app.router.lifespan_context(app):
        app.state.registry.register_group_settings(
            GroupSettingsSpec(
                group_id=url_group_id,
                group_title="SSRF Guard Test",
                fields=(
                    SettingFieldSpec(key="server_url", label="URL", type="url", section="SOAP"),
                    SettingFieldSpec(
                        key="api_password",
                        label="Пароль",
                        type="password",
                        secret=True,
                        section="SOAP",
                    ),
                ),
                connection_tests=(
                    ConnectionTestSpec(id="probe", section="SOAP", handler=_probe_handler),
                ),
            )
        )
        pool = app.state.db.require_pool()
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            try:
                r_save = await client.put(
                    f"/api/block-groups/{url_group_id}/settings",
                    json={"values": {"server_url": "https://rtu.corp:8445", "api_password": "real-rtu-pass"}},
                )
                assert r_save.status_code == 200

                # Same origin (path tweak only) -> stored secret IS reused
                observed_secrets.clear()
                r_same = await client.post(
                    f"/api/block-groups/{url_group_id}/settings/test-connection/probe",
                    json={"values": {"server_url": "https://rtu.corp:8445/service/?wsdl_v2", "api_password": ""}},
                )
                assert r_same.status_code == 200 and r_same.json()["ok"] is True
                assert observed_secrets == ["real-rtu-pass"]

                # Changed host/port/scheme with blank password -> stored secret MUST NOT be injected
                for evil_url in (
                    "https://attacker.evil:8445",
                    "https://rtu.corp:9445",
                    "http://rtu.corp:8445",
                ):
                    observed_secrets.clear()
                    r_evil = await client.post(
                        f"/api/block-groups/{url_group_id}/settings/test-connection/probe",
                        json={"values": {"server_url": evil_url, "api_password": ""}},
                    )
                    assert r_evil.status_code == 200 and r_evil.json()["ok"] is False
                    assert observed_secrets == [""]

                # Changed host WITH explicit new password -> uses new password only
                observed_secrets.clear()
                r_new = await client.post(
                    f"/api/block-groups/{url_group_id}/settings/test-connection/probe",
                    json={"values": {"server_url": "https://new-rtu.corp:8445", "api_password": "explicit-new"}},
                )
                assert r_new.status_code == 200 and r_new.json()["ok"] is True
                assert observed_secrets == ["explicit-new"]

                # Saving changed URL without re-entering or clearing secret -> rejected with 400
                r_save_change = await client.put(
                    f"/api/block-groups/{url_group_id}/settings",
                    json={"values": {"server_url": "https://attacker.evil:8445", "api_password": ""}},
                )
                assert r_save_change.status_code == 400

                # Unexpected exception in connection test is sanitized (no raw str(exc))
                r_crash = await client.post(
                    f"/api/block-groups/{url_group_id}/settings/test-connection/probe",
                    json={"values": {"server_url": "https://crash.example", "api_password": "x"}},
                )
                assert r_crash.status_code == 200
                assert r_crash.json()["ok"] is False
                assert "DO_NOT_EXPOSE" not in r_crash.json()["message"]
            finally:
                async with pool.acquire() as conn:
                    await conn.execute(
                        "DELETE FROM core.block_group_settings WHERE group_id = $1",
                        url_group_id,
                    )


@pytest.mark.asyncio
async def test_connection_checks_reject_redirects_html_200_and_non_ascii_keys() -> None:
    # GeoIP NOC: 302 redirect rejected (follow_redirects=False)
    redir_res = await check_geoip_noc_connection(
        {"geoip_noc_login": "u", "geoip_noc_password": "p"},
        transport=httpx.MockTransport(
            lambda _req: httpx.Response(302, headers={"Location": "https://evil.example/"})
        ),
    )
    assert redir_res.ok is False

    # GeoIP NOC: 200 HTML page on /api/files must NOT report ok=True
    def html_geoip_handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/api/auth/login":
            return httpx.Response(200, json={"ok": True})
        if req.url.path == "/api/files":
            return httpx.Response(200, text="<html><body>Portal Login</body></html>")
        return httpx.Response(200)

    html_res = await check_geoip_noc_connection(
        {"geoip_noc_login": "u", "geoip_noc_password": "p"},
        transport=httpx.MockTransport(html_geoip_handler),
    )
    assert html_res.ok is False

    # DaData: non-ASCII or newline keys rejected cleanly without UnicodeEncodeError
    non_ascii_res = await check_dadata_api_connection({"dadata_api_key": "ключ-не-ascii"})
    assert non_ascii_res.ok is False
    crlf_res = await check_dadata_api_connection(
        {"dadata_api_key": "valid-token", "dadata_secret_key": "bad\r\nheader"}
    )
    assert crlf_res.ok is False

    # DaData: 302 redirect & HTML-200 rejected
    dadata_redir = await check_dadata_api_connection(
        {"dadata_api_key": "valid-token"},
        transport=httpx.MockTransport(
            lambda _req: httpx.Response(302, headers={"Location": "https://evil.example/"})
        ),
    )
    assert dadata_redir.ok is False

    dadata_html = await check_dadata_api_connection(
        {"dadata_api_key": "valid-token"},
        transport=httpx.MockTransport(lambda _req: httpx.Response(200, text="<html>Oops</html>")),
    )
    assert dadata_html.ok is False


@pytest.mark.asyncio
async def test_schedule_minutes_mode_rtu_60s_isfinite_and_clamp_order(settings_client) -> None:
    from app.core.schedule_settings import (
        MAX_INTERVAL_HOURS,
        MAX_INTERVAL_MINUTES,
        MIN_INTERVAL_HOURS,
        MIN_INTERVAL_MINUTES,
        _default_interval_hours,
        _default_interval_minutes,
    )
    from blocks.rtu.registrations_block import RTU_REGISTRATIONS_BLOCK

    client, _pool = settings_client

    # 1) RTU registrations defaults to interval_minutes mode with 1 min = 60s
    rtu_res = await client.get("/api/block-groups/rtu/settings")
    assert rtu_res.status_code == 200
    rtu_body = rtu_res.json()
    reg_sched = next(s for s in rtu_body["schedules"] if s["block_id"] == "rtu_registrations")
    assert reg_sched["enabled"] is True
    assert reg_sched["mode"] == "interval_minutes"
    assert reg_sched["interval_minutes"] == 1.0
    assert reg_sched["interval_seconds"] == 60.0

    resolved_rtu = resolve_block_schedule(RTU_REGISTRATIONS_BLOCK, {})
    now = datetime(2026, 12, 20, 12, 0, 0, tzinfo=timezone.utc)
    assert compute_next_run_at(resolved_rtu, now_utc=now, last_synced_at_utc=now) == datetime(
        2026, 12, 20, 12, 1, 0, tzinfo=timezone.utc
    )

    # 2) Clamping MUST run BEFORE is_integer() for huge/tiny/non-finite CollectorSpec intervals
    async def _noop(_ctx):
        return 0

    def _blk(interval_s: float) -> BlockDefinition:
        return BlockDefinition(
            id="clamp_test",
            title="Clamp",
            table_name="clamp_tbl",
            columns=(ColumnSpec(key="id", label="ID"),),
            collector=CollectorSpec(handler=_noop, interval_seconds=interval_s),
        )

    assert _default_interval_hours(_blk(3600.0 * 1000)) == MAX_INTERVAL_HOURS
    assert _default_interval_hours(_blk(10.0)) == MIN_INTERVAL_HOURS
    assert _default_interval_hours(_blk(float("inf"))) == 24.0
    assert _default_interval_hours(_blk(float("nan"))) == 24.0

    assert _default_interval_minutes(_blk(60.0 * 100_000)) == MAX_INTERVAL_MINUTES
    assert _default_interval_minutes(_blk(5.0)) == MIN_INTERVAL_MINUTES
    assert _default_interval_minutes(_blk(float("inf"))) == 60.0
    assert _default_interval_minutes(_blk(float("nan"))) == 60.0

    # 3) Non-finite floats ("nan", "inf", "-inf") rejected by PUT settings (400) and ignored in resolve_block_schedule
    skeys = schedule_keys_for_block("test_sched_section")
    for bad_val in ("nan", "NaN", "inf", "-inf", "Infinity", "0.5"):
        res_bad_min = await client.put(
            f"/api/block-groups/{SYNTHETIC_GROUP_ID}/settings",
            json={"values": {skeys["interval_minutes"]: bad_val}},
        )
        assert res_bad_min.status_code == 400, f"Expected 400 for interval_minutes={bad_val!r}"

    for bad_val in ("nan", "inf", "-inf"):
        res_bad_hr = await client.put(
            f"/api/block-groups/{SYNTHETIC_GROUP_ID}/settings",
            json={"values": {skeys["interval_hours"]: bad_val}},
        )
        assert res_bad_hr.status_code == 400, f"Expected 400 for interval_hours={bad_val!r}"

    # Valid 1-minute interval saves cleanly
    ok_min = await client.put(
        f"/api/block-groups/{SYNTHETIC_GROUP_ID}/settings",
        json={
            "values": {
                skeys["enabled"]: True,
                skeys["mode"]: "interval_minutes",
                skeys["interval_minutes"]: "1",
            }
        },
    )
    assert ok_min.status_code == 200
    saved_sched = ok_min.json()["schedules"][0]
    assert saved_sched["mode"] == "interval_minutes"
    assert saved_sched["interval_minutes"] == 1.0
    assert saved_sched["interval_seconds"] == 60.0

    # Corrupt DB values (NaN / Inf) safely fall back to defaults in resolve_block_schedule
    fallback_sched = resolve_block_schedule(
        RTU_REGISTRATIONS_BLOCK,
        {
            schedule_keys_for_block("rtu_registrations")["interval_minutes"]: "nan",
            schedule_keys_for_block("rtu_registrations")["interval_hours"]: "inf",
        },
    )
    assert fallback_sched.interval_minutes == 1.0
    assert fallback_sched.interval_hours == MIN_INTERVAL_HOURS


@pytest.mark.asyncio
async def test_rtu_intervals_align_to_zero_seconds(settings_client) -> None:
    from blocks.directories.numbering_block import NUMBERING_RESOURCE_BLOCK
    from blocks.rtu.equipment_block import RTU_EQUIPMENT_BLOCK
    from blocks.rtu.registrations_block import RTU_REGISTRATIONS_BLOCK

    client, _pool = settings_client

    # Both RTU blocks opt into :00-second interval alignment; Directories stays unaligned
    reg_sched = resolve_block_schedule(RTU_REGISTRATIONS_BLOCK, {})
    eq_sched = resolve_block_schedule(RTU_EQUIPMENT_BLOCK, {})
    num_sched = resolve_block_schedule(NUMBERING_RESOURCE_BLOCK, {})
    assert reg_sched.align_to_minute is True
    assert eq_sched.align_to_minute is True
    assert num_sched.align_to_minute is False

    # 1) 1-minute registrations: sync finishes at :00.912 -> next run is exact :00 (zero drift)
    synced = datetime(2026, 12, 20, 17, 1, 0, 912345, tzinfo=timezone.utc)
    assert compute_next_run_at(reg_sched, now_utc=synced, last_synced_at_utc=synced) == datetime(
        2026, 12, 20, 17, 2, 0, tzinfo=timezone.utc
    )

    # 2) 3-minute equipment in interval_minutes mode: non-zero seconds floor to :00 + 3m
    eq_3m = resolve_block_schedule(
        RTU_EQUIPMENT_BLOCK,
        {
            schedule_keys_for_block("rtu_equipment")["mode"]: "interval_minutes",
            schedule_keys_for_block("rtu_equipment")["interval_minutes"]: "3",
        },
    )
    synced_eq = datetime(2026, 12, 20, 17, 4, 14, 500000, tzinfo=timezone.utc)
    assert compute_next_run_at(eq_3m, now_utc=synced_eq, last_synced_at_utc=synced_eq) == datetime(
        2026, 12, 20, 17, 7, 0, tzinfo=timezone.utc
    )

    # 3) 1-hour equipment in interval (hours) mode: 16:54:03.115 -> 17:54:00 (exact :00)
    synced_hr = datetime(2026, 12, 20, 16, 54, 3, 115306, tzinfo=timezone.utc)
    now_hr = datetime(2026, 12, 20, 17, 5, 22, tzinfo=timezone.utc)
    assert compute_next_run_at(eq_sched, now_utc=now_hr, last_synced_at_utc=synced_hr) == datetime(
        2026, 12, 20, 17, 54, 0, tzinfo=timezone.utc
    )

    # 4) Overdue RTU block aligns up to the next :00 boundary (or runs immediately if already :00.000)
    stale = datetime(2026, 12, 20, 16, 0, 15, tzinfo=timezone.utc)
    now_mid = datetime(2026, 12, 20, 17, 10, 25, 400000, tzinfo=timezone.utc)
    assert compute_next_run_at(reg_sched, now_utc=now_mid, last_synced_at_utc=stale) == datetime(
        2026, 12, 20, 17, 11, 0, tzinfo=timezone.utc
    )
    now_exact = datetime(2026, 12, 20, 17, 10, 0, 0, tzinfo=timezone.utc)
    assert compute_next_run_at(reg_sched, now_utc=now_exact, last_synced_at_utc=stale) == now_exact

    # 5) First run (last_synced_at=None) also snaps to :00
    assert compute_next_run_at(reg_sched, now_utc=now_mid, last_synced_at_utc=None) == datetime(
        2026, 12, 20, 17, 11, 0, tzinfo=timezone.utc
    )
    assert compute_next_run_at(eq_3m, now_utc=now_mid, last_synced_at_utc=None) == datetime(
        2026, 12, 20, 17, 13, 0, tzinfo=timezone.utc
    )

    # 6) Non-aligned block preserves exact last_synced_at + delta behavior
    assert compute_next_run_at(num_sched, now_utc=now_hr, last_synced_at_utc=synced_hr) == datetime(
        2026, 12, 21, 16, 54, 3, 115306, tzinfo=timezone.utc
    )

    # 7) Settings API returns :00-aligned next_run_at for both RTU blocks
    rtu_res = await client.get("/api/block-groups/rtu/settings")
    assert rtu_res.status_code == 200
    for sched in rtu_res.json()["schedules"]:
        assert sched["next_run_at"] is not None
        parsed_next = datetime.fromisoformat(sched["next_run_at"].replace("Z", "+00:00"))
        assert parsed_next.second == 0
        assert parsed_next.microsecond == 0


@pytest.mark.asyncio
async def test_enc_v1_prefix_collision_and_url_validation_on_test_connection(
    settings_client,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, pool = settings_client
    key = generate_encryption_key()
    monkeypatch.setattr(settings, "oss_settings_encryption_key", key)

    # 1) Literal password starting with enc:v1: AND non-secret field starting with enc:v1: both round-trip safely
    save_res = await client.put(
        f"/api/block-groups/{SYNTHETIC_GROUP_ID}/settings",
        json={
            "values": {
                "api_login": "enc:v1:not-a-secret-login",
                "api_password": "enc:v1:literal-user-password",
            }
        },
    )
    assert save_res.status_code == 200

    async with pool.acquire() as conn:
        stored_pw = await conn.fetchval(
            "SELECT value FROM core.block_group_settings WHERE group_id = $1 AND setting_key = 'api_password'",
            SYNTHETIC_GROUP_ID,
        )
    assert stored_pw != "enc:v1:literal-user-password"
    assert stored_pw.startswith(SECRET_ENC_PREFIX)

    raw = await get_group_settings_raw(pool, SYNTHETIC_GROUP_ID)
    assert raw["api_login"] == "enc:v1:not-a-secret-login"
    assert raw["api_password"] == "enc:v1:literal-user-password"

    # 2) Malformed URLs like http://:80 are rejected on BOTH save and test-connection
    bad_save = await client.put(
        "/api/block-groups/rtu/settings",
        json={"values": {"rtu_api_url": "http://:80"}},
    )
    assert bad_save.status_code == 400

    bad_test = await client.post(
        "/api/block-groups/rtu/settings/test-connection/rtu_soap_v2",
        json={"values": {"rtu_api_url": "http://:80"}},
    )
    assert bad_test.status_code == 400
