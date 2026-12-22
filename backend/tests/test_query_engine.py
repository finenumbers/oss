from __future__ import annotations

import pytest

from tests.conftest import TEST_BLOCK_ID


@pytest.mark.asyncio
async def test_health_and_block_meta(oss_client) -> None:
    client, _ = oss_client

    h = await client.get("/api/health")
    assert h.status_code == 200
    assert h.json() == {"status": "ok"}

    lst = await client.get("/api/blocks")
    assert lst.status_code == 200
    ids = [b["id"] for b in lst.json()["blocks"]]
    assert TEST_BLOCK_ID in ids

    meta = await client.get(f"/api/blocks/{TEST_BLOCK_ID}/meta")
    assert meta.status_code == 200
    payload = meta.json()
    assert payload["pk_column"] == "id"
    assert payload["page_size"] == 100
    assert len(payload["columns"]) == 9
    assert payload["actions"][0]["id"] == "ping"

    act = await client.post(
        f"/api/blocks/{TEST_BLOCK_ID}/actions/ping",
        json={"payload": {"hello": "oss"}},
    )
    assert act.status_code == 200
    assert act.json()["result"] == {"pong": True, "echo": {"hello": "oss"}}


@pytest.mark.asyncio
async def test_infinite_scroll_chunks_of_100_no_dupes_no_skips(oss_client) -> None:
    client, _ = oss_client

    collected_ids: list[int] = []
    offset = 0
    pages = 0

    while True:
        res = await client.post(
            f"/api/blocks/{TEST_BLOCK_ID}/rows",
            json={"offset": offset, "limit": 100},
        )
        assert res.status_code == 200
        body = res.json()
        assert body["table_total"] == 255
        assert body["filtered_total"] == 255
        collected_ids.extend(r["id"] for r in body["rows"])
        pages += 1
        if not body["has_more"]:
            break
        offset += len(body["rows"])

    assert pages == 3
    assert collected_ids == list(range(1, 256))


@pytest.mark.asyncio
async def test_server_global_search_and_like_escaping(oss_client) -> None:
    client, _ = oss_client

    # Global search finds prefix across entire table (including rows beyond first 100)
    res = await client.post(
        f"/api/blocks/{TEST_BLOCK_ID}/rows",
        json={"global_search": "749502", "offset": 0, "limit": 100},
    )
    assert res.status_code == 200
    body = res.json()
    assert body["filtered_total"] > 0
    assert body["table_total"] == 255
    assert all("749502" in r["prefix"] for r in body["rows"])

    # Escaped % and _ must match literal characters, not act as SQL wildcards
    esc = await client.post(
        f"/api/blocks/{TEST_BLOCK_ID}/rows",
        json={"filters": {"note": {"contains": "100%_check"}}, "offset": 0, "limit": 100},
    )
    assert esc.status_code == 200
    esc_body = esc.json()
    assert esc_body["filtered_total"] == 1
    assert esc_body["rows"][0]["id"] == 42


@pytest.mark.asyncio
async def test_mutual_disjunctive_faceted_filtering(oss_client) -> None:
    client, _ = oss_client

    # 1. Filtering region=Moscow must eliminate Tele2 from operator facets (mutual filtering)
    f_op_moscow = await client.post(
        f"/api/blocks/{TEST_BLOCK_ID}/facets/operator",
        json={"filters": {"region": {"values": ["Moscow"]}}},
    )
    assert f_op_moscow.status_code == 200
    op_values = {item["value"] for item in f_op_moscow.json()["items"]}
    assert "Tele2" not in op_values
    assert "MTS" in op_values
    assert None in op_values  # NULL rows exist in Moscow

    # 2. Disjunctive faceting: selecting operator=["MTS"] + region=["Moscow"]
    #    - operator facets MUST still show Beeline/MegaFon in Moscow (so user can multi-select)
    #    - region facets MUST reflect operator=["MTS"] (so Novosibirsk is excluded!)
    active_filters = {
        "region": {"values": ["Moscow"]},
        "operator": {"values": ["MTS"]},
    }
    f_op_self = await client.post(
        f"/api/blocks/{TEST_BLOCK_ID}/facets/operator",
        json={"filters": active_filters},
    )
    assert f_op_self.status_code == 200
    self_vals = {item["value"] for item in f_op_self.json()["items"]}
    assert "MTS" in self_vals
    assert "Beeline" in self_vals

    f_reg_mutual = await client.post(
        f"/api/blocks/{TEST_BLOCK_ID}/facets/region",
        json={"filters": active_filters},
    )
    assert f_reg_mutual.status_code == 200
    reg_vals = {item["value"] for item in f_reg_mutual.json()["items"]}
    assert "Novosibirsk" not in reg_vals
    assert "Moscow" in reg_vals
    assert "SPb" in reg_vals

    # 3. NULL checkbox filter works alone and combined with values
    null_only = await client.post(
        f"/api/blocks/{TEST_BLOCK_ID}/rows",
        json={"filters": {"operator": {"include_null": True}}},
    )
    assert null_only.status_code == 200
    assert null_only.json()["filtered_total"] == 10  # 25, 50, ..., 250
    assert all(r["operator"] is None for r in null_only.json()["rows"])


@pytest.mark.asyncio
async def test_numeric_and_date_ranges_and_bounds(oss_client) -> None:
    client, _ = oss_client

    facets_asr = await client.post(
        f"/api/blocks/{TEST_BLOCK_ID}/facets/asr",
        json={"filters": {"region": {"values": ["Novosibirsk"]}}},
    )
    assert facets_asr.status_code == 200
    bounds = facets_asr.json()["bounds"]
    assert bounds is not None
    assert bounds["min"] is not None and bounds["max"] is not None

    filtered = await client.post(
        f"/api/blocks/{TEST_BLOCK_ID}/rows",
        json={
            "filters": {
                "asr": {"min_value": 80, "max_value": 90},
                "active_date": {"min_value": "2026-01-05", "max_value": "2026-01-15"},
            },
            "sort": {"column": "asr", "direction": "desc"},
        },
    )
    assert filtered.status_code == 200
    rows = filtered.json()["rows"]
    assert len(rows) > 0
    for row in rows:
        assert 80.0 <= row["asr"] <= 90.0
        assert "2026-01-05" <= row["active_date"] <= "2026-01-15"
    asrs = [r["asr"] for r in rows]
    assert asrs == sorted(asrs, reverse=True)


@pytest.mark.asyncio
async def test_validation_rejects_unknown_columns_and_bad_bounds(oss_client) -> None:
    client, _ = oss_client

    bad_col = await client.post(
        f"/api/blocks/{TEST_BLOCK_ID}/rows",
        json={"filters": {"nonexistent_col": {"contains": "x"}}},
    )
    assert bad_col.status_code == 400

    bad_bound = await client.post(
        f"/api/blocks/{TEST_BLOCK_ID}/rows",
        json={"filters": {"asr": {"min_value": "not-a-number"}}},
    )
    assert bad_bound.status_code == 400

    # Stage 2A: non-finite floats, 64-bit integer overflow, and excessive offsets
    for bad_num in ("nan", "NaN", "inf", "-Infinity"):
        res = await client.post(
            f"/api/blocks/{TEST_BLOCK_ID}/rows",
            json={"filters": {"asr": {"min_value": bad_num}}},
        )
        assert res.status_code == 400

    bigint_overflow = await client.post(
        f"/api/blocks/{TEST_BLOCK_ID}/rows",
        json={"filters": {"id": {"min_value": "999999999999999999999999"}}},
    )
    assert bigint_overflow.status_code == 400

    bigint_values_overflow = await client.post(
        f"/api/blocks/{TEST_BLOCK_ID}/rows",
        json={"filters": {"id": {"values": ["999999999999999999999999"]}}},
    )
    assert bigint_values_overflow.status_code == 400

    huge_offset = await client.post(
        f"/api/blocks/{TEST_BLOCK_ID}/rows",
        json={"offset": 999_999_999_999, "limit": 100},
    )
    assert huge_offset.status_code == 422


@pytest.mark.asyncio
async def test_include_totals_false_skips_count_queries(oss_client) -> None:
    client, _ = oss_client

    res = await client.post(
        f"/api/blocks/{TEST_BLOCK_ID}/rows",
        json={"offset": 100, "limit": 100, "include_totals": False},
    )
    assert res.status_code == 200
    body = res.json()
    assert len(body["rows"]) == 100
    assert body["has_more"] is True
    assert body["filtered_total"] is None
    assert body["table_total"] is None
    assert body["toolbar_badges"] is None


@pytest.mark.asyncio
async def test_single_pass_facets_distinct_total_including_empty_and_past_end(oss_client) -> None:
    client, _ = oss_client

    # Page 1 with limit=2: distinct_total comes from COUNT(*) OVER() in a single query
    page1 = await client.post(
        f"/api/blocks/{TEST_BLOCK_ID}/facets/operator",
        json={"offset": 0, "limit": 2},
    )
    assert page1.status_code == 200
    p1 = page1.json()
    assert len(p1["items"]) == 2
    assert p1["has_more"] is True
    assert p1["distinct_total"] == 5  # MTS, Beeline, MegaFon, Tele2, NULL

    # Empty search at offset=0 -> distinct_total == 0
    empty = await client.post(
        f"/api/blocks/{TEST_BLOCK_ID}/facets/operator",
        json={"facet_search": "___no_such_operator___", "offset": 0, "limit": 50},
    )
    assert empty.status_code == 200
    assert empty.json()["items"] == []
    assert empty.json()["distinct_total"] == 0

    # Request past the end (offset=100) still reports exact distinct_total via fallback
    past_end = await client.post(
        f"/api/blocks/{TEST_BLOCK_ID}/facets/operator",
        json={"offset": 100, "limit": 50},
    )
    assert past_end.status_code == 200
    assert past_end.json()["items"] == []
    assert past_end.json()["distinct_total"] == 5


@pytest.mark.asyncio
async def test_boolean_column_russian_search_and_facets(oss_client) -> None:
    from app.core.block_contract import BlockDefinition, ColumnSpec

    client, app = oss_client
    pool = app.state.db.require_pool()
    schema = "block_test_bool_search"
    block_id = "test_bool_search_block"
    block = BlockDefinition(
        id=block_id,
        title="Bool Test",
        schema_name=schema,
        table_name="items",
        pk_column="id",
        columns=(
            ColumnSpec(key="id", label="ID", type="integer"),
            ColumnSpec(key="active", label="Активен", type="boolean"),
        ),
    )

    try:
        async with pool.acquire() as conn:
            await conn.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
            await conn.execute(f'CREATE SCHEMA "{schema}"')
            await conn.execute(
                f'CREATE TABLE "{schema}".items (id INT PRIMARY KEY, active BOOLEAN)'
            )
            await conn.executemany(
                f'INSERT INTO "{schema}".items (id, active) VALUES ($1, $2)',
                [(1, True), (2, True), (3, False), (4, None)],
            )
        app.state.registry.register(block)

        res_yes = await client.post(
            f"/api/blocks/{block_id}/rows",
            json={"filters": {"active": {"contains": "Да"}}},
        )
        assert res_yes.status_code == 200
        assert [r["id"] for r in res_yes.json()["rows"]] == [1, 2]

        res_no = await client.post(
            f"/api/blocks/{block_id}/rows",
            json={"filters": {"active": {"contains": "нет"}}},
        )
        assert res_no.status_code == 200
        assert [r["id"] for r in res_no.json()["rows"]] == [3]

        res_val = await client.post(
            f"/api/blocks/{block_id}/rows",
            json={"filters": {"active": {"values": ["false"]}}},
        )
        assert res_val.status_code == 200
        assert [r["id"] for r in res_val.json()["rows"]] == [3]

        res_bad_val = await client.post(
            f"/api/blocks/{block_id}/rows",
            json={"filters": {"active": {"values": ["maybe"]}}},
        )
        assert res_bad_val.status_code == 400

        facets_yes = await client.post(
            f"/api/blocks/{block_id}/facets/active",
            json={"facet_search": "да"},
        )
        assert facets_yes.status_code == 200
        assert facets_yes.json()["items"] == [{"value": "true", "is_null": False, "count": 2}]
    finally:
        app.state.registry.unregister(block_id)
        async with pool.acquire() as conn:
            await conn.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
            await conn.execute("DELETE FROM core.block_state WHERE block_id = $1", block_id)


@pytest.mark.asyncio
async def test_query_timeout_returns_http_504(oss_client, monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio
    import asyncpg
    from app.core.query_engine import query_engine

    client, _ = oss_client

    async def _raise_timeout(*_args, **_kwargs):
        raise asyncio.TimeoutError()

    async def _raise_canceled(*_args, **_kwargs):
        raise asyncpg.QueryCanceledError("canceling statement due to statement timeout")

    monkeypatch.setattr(query_engine, "query_rows", _raise_timeout)
    r1 = await client.post(f"/api/blocks/{TEST_BLOCK_ID}/rows", json={})
    assert r1.status_code == 504
    assert "слишком долго" in r1.json()["detail"]

    monkeypatch.setattr(query_engine, "query_facets", _raise_canceled)
    r2 = await client.post(f"/api/blocks/{TEST_BLOCK_ID}/facets/operator", json={})
    assert r2.status_code == 504
    assert "слишком долго" in r2.json()["detail"]


@pytest.mark.asyncio
async def test_targeted_global_search_columns_extra_columns_and_meta_contract(oss_client) -> None:
    from app.core.block_contract import BlockDefinition, ColumnSpec

    client, app = oss_client
    pool = app.state.db.require_pool()
    block_id = "test_targeted_search"
    schema = f"block_{block_id}"

    block = BlockDefinition(
        id=block_id,
        title="Targeted Search Test",
        schema_name=schema,
        table_name="items",
        pk_column="id",
        default_sort_column="id",
        global_search_enabled=True,
        global_search_columns=("abc", "local_number", "ip_address"),
        global_search_extra_columns=("full_number",),
        global_search_placeholder="Поиск: номер, ABC, IP...",
        columns=(
            ColumnSpec(key="id", label="ID", type="integer"),
            ColumnSpec(key="abc", label="ABC", type="text"),
            ColumnSpec(key="local_number", label="Номер", type="text"),
            ColumnSpec(key="ip_address", label="IP", type="text"),
            ColumnSpec(key="client_name", label="Клиент", type="text"),
            ColumnSpec(key="duration_sec", label="Секунды", type="integer"),
        ),
    )

    async with pool.acquire() as conn:
        await conn.execute(f'CREATE SCHEMA IF NOT EXISTS "{schema}"')
        await conn.execute(
            f"""
            CREATE TABLE "{schema}".items (
                id INTEGER PRIMARY KEY,
                full_number TEXT NOT NULL,
                abc TEXT,
                local_number TEXT,
                ip_address TEXT,
                client_name TEXT,
                duration_sec INTEGER
            )
            """
        )
        await conn.executemany(
            f'INSERT INTO "{schema}".items VALUES ($1, $2, $3, $4, $5, $6, $7)',
            [
                (1, "74951234567", "+7 (495)", "123-45-67", "192.0.2.10", "ООО 913000", 495),
                (2, "79139001122", "+7 (913)", "900-11-22", "198.51.100.20", "ИП Альфа", 1234),
            ],
        )

    app.state.registry.register(block)
    try:
        # 1. Meta exposes placeholder and marks strictly target columns as searchable=True
        meta_res = await client.get(f"/api/blocks/{block_id}/meta")
        assert meta_res.status_code == 200
        meta = meta_res.json()
        assert meta["global_search_placeholder"] == "Поиск: номер, ABC, IP..."
        searchable_map = {c["key"]: c["searchable"] for c in meta["columns"]}
        assert searchable_map == {
            "id": False,
            "abc": True,
            "local_number": True,
            "ip_address": True,
            "client_name": False,
            "duration_sec": False,
        }

        # 2. Non-target columns (client_name / duration_sec) MUST NOT match global search
        r_client = await client.post(
            f"/api/blocks/{block_id}/rows",
            json={"global_search": "Альфа"},
        )
        assert r_client.status_code == 200
        assert r_client.json()["filtered_total"] == 0

        r_dur = await client.post(
            f"/api/blocks/{block_id}/rows",
            json={"global_search": "1234"},
        )
        assert r_dur.status_code == 200
        # Row 1 matches via full_number ('74951234567'), row 2 (duration_sec=1234) MUST NOT match!
        assert [r["id"] for r in r_dur.json()["rows"]] == [1]

        # 3. Exact substring without normalization: 8913 does NOT match 7913
        r_no_norm = await client.post(
            f"/api/blocks/{block_id}/rows",
            json={"global_search": "8913900"},
        )
        assert r_no_norm.status_code == 200
        assert r_no_norm.json()["filtered_total"] == 0

        # 4. Contiguous number across ABC + local_number matches via extra full_number column
        r_full = await client.post(
            f"/api/blocks/{block_id}/rows",
            json={"global_search": "4951234"},
        )
        assert r_full.status_code == 200
        assert [r["id"] for r in r_full.json()["rows"]] == [1]

        # 5. IP address substring matches accurately
        r_ip = await client.post(
            f"/api/blocks/{block_id}/rows",
            json={"global_search": "198.51.100"},
        )
        assert r_ip.status_code == 200
        assert [r["id"] for r in r_ip.json()["rows"]] == [2]
    finally:
        app.state.registry.unregister(block_id)
        async with pool.acquire() as conn:
            await conn.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
            await conn.execute("DELETE FROM core.block_state WHERE block_id = $1", block_id)


def test_all_production_blocks_define_targeted_technical_search() -> None:
    from app.core.registry import BlockRegistry

    registry = BlockRegistry()
    registry.discover()

    blocks_by_id = {b.id: b for b in registry.list_blocks()}
    assert blocks_by_id["directories_numbering"].global_search_enabled is False
    assert blocks_by_id["directories_grchc_ip"].global_search_enabled is False

    for block in registry.list_blocks():
        if not block.global_search_enabled:
            continue
        views = block.views or (None,)
        for view in views:
            eff, _ = block.resolve_view(view.id if view is not None else None)
            assert eff.global_search_columns is not None and len(eff.global_search_columns) > 0, (
                f"Block {block.id!r} (view={view.id if view else None!r}) must define global_search_columns"
            )
            assert eff.global_search_placeholder, (
                f"Block {block.id!r} (view={view.id if view else None!r}) must define global_search_placeholder"
            )

    assert blocks_by_id["rtu_cdr_details"].global_search_columns == (
        "a_number",
        "b_number",
        "redirect_number",
    )
    assert blocks_by_id["smg_cdr_details"].global_search_columns == (
        "a_number",
        "b_number",
        "redirect_number",
    )
    assert blocks_by_id["itoolabs_domains"].global_search_columns == ("name",)
    assert blocks_by_id["itoolabs_numbers"].global_search_columns == ("telnum", "domain")
    assert blocks_by_id["management_rtu_numbers"].global_search_columns == (
        "abc",
        "local_number",
        "mask",
    )
    assert blocks_by_id["management_rtu_numbers"].global_search_extra_columns == ("full_number",)
    assert blocks_by_id["variables_marking"].global_search_columns == ("phone_number",)
    assert blocks_by_id["variables_masks"].global_search_columns == ("abc", "mask")
    assert blocks_by_id["variables_tariffs"].global_search_columns == ("abc",)
    assert blocks_by_id["rtu_registrations"].global_search_columns == ("phone_number", "ip_address")
    assert blocks_by_id["rtu_calls"].global_search_columns == (
        "a_number",
        "b_number",
        "initiator_addr",
        "terminator_addr",
    )
