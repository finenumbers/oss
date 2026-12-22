from __future__ import annotations

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient

from app.main import create_app
from tests.conftest import bypass_auth_for_test
from blocks.directories.numbering_block import NUMBERING_RESOURCE_BLOCK, build_phone_mask_where
from blocks.directories.numbering_collector import parse_numbering_csv, replace_numbering_table

SAMPLE_8COL_CSV = """\ufeffАВС/ DEF;От;До;Емкость;Оператор;Регион;Территория ГАР;ИНН
495;0000000;0061999;62000;ПАО "МТС";-;г. Москва;7740000076
495;0062080;0062099;20;АО "ВымпелКом";-;г. Москва;7713076301
495;0062980;0063076;97;ПАО "МегаФон";-;г. Москва;7812014560
916;0000000;0999999;1000000;ПАО "МТС";г. Москва и Московская область;-;7740000076
999;1200000;1200099;100;ООО "Т2 МОБАЙЛ";-;г. Санкт-Петербург;7743895280
""".encode("utf-8")

SAMPLE_7COL_CSV = """АВС/ DEF;От;До;Емкость;Оператор;Территория ГАР;ИНН
383;2000000;2009999;10000;ПАО "Ростелеком";Новосибирская область;7707049388
800;1000000;1000500;501;ООО "Файннамберс";Российская Федерация;7700000001
""".encode("utf-8")


def test_parse_numbering_csv_both_formats_and_leading_zeros() -> None:
    recs8 = parse_numbering_csv(SAMPLE_8COL_CSV, "ABC-4xx.csv")
    assert len(recs8) == 5
    # Verify leading zeros preserved and fallback to Region when GAR is '-'
    assert recs8[0][:7] == ("495", "0000000", "0061999", 62000, 'ПАО "МТС"', "г. Москва", "7740000076")
    assert recs8[0][7:9] == (4950000000, 4950061999)
    assert recs8[3][5] == "г. Москва и Московская область"

    recs7 = parse_numbering_csv(SAMPLE_7COL_CSV, "ABC-3xx.csv")
    assert len(recs7) == 2
    assert recs7[0][:7] == ("383", "2000000", "2009999", 10000, 'ПАО "Ростелеком"', "Новосибирская область", "7707049388")


def test_numbering_block_meta_exposes_row_gap_rule() -> None:
    meta = NUMBERING_RESOURCE_BLOCK.to_meta()
    assert meta["global_search_enabled"] is False
    assert meta["row_gap"] == {
        "kind": "numeric_range",
        "prefix_column": "code",
        "from_column": "range_from",
        "to_column": "range_to",
        "label": "Разрыв нумерации",
    }
    cols = {c["key"]: c for c in meta["columns"]}
    assert cols["range_from"]["format"] == "phone_local_7_bold"
    assert cols["range_to"]["format"] == "phone_local_7_bold"
    assert cols["capacity"]["format"] == "thousands"
    assert cols["inn"]["link_template"] == "https://dadata.ru/find/party/{value}/"


@pytest.mark.asyncio
async def test_phone_mask_optimized_sql_matches_ground_truth_across_all_shapes() -> None:
    """Non-destructive verification against live (or synthetic) rows across every mask strategy."""
    app = create_app(discover_blocks=True)
    test_masks = [
        "___77777__",  # Case A: contiguous local prefix, wildcard code
        "91677777__",  # Case A: exact code + contiguous local prefix
        "_9577777__",  # Case A: 1-wild code + contiguous local prefix
        "_9_77777__",  # Case A: 2-wild code + contiguous local prefix
        "____7777__",  # Case B: 1 leading wildcard in core (int4multirange)
        "_____777__",  # Case B: 2 leading wildcards in core (int4multirange)
        "___7_777__",  # Case B: 1 internal wildcard in core (int4multirange)
        "___7_7_7__",  # Case B: 2 internal wildcards in core (int4multirange)
        "______7777",  # Case C: pure suffix >=3 wildcards (O(1) modular)
        "________77",  # Case C: pure 2-digit suffix (O(1) modular)
        "____7_____",  # Case C: single fixed digit (O(1) modular)
        "___1____77",  # Case C: prefix + wildcards + suffix (clipped GiST + modular)
        "____2___5_",  # Case D: scattered holes >=3 wildcards
        "___1_3_5_7",  # Case D: leading digit + 3 scattered wildcards
        "9___2___5_",  # Case D + prefix code 9__
        "9160543210",  # Exact 10 digits
    ]
    async with app.router.lifespan_context(app):
        pool = app.state.db.require_pool()
        async with pool.acquire() as conn:
            row_count = await conn.fetchval("SELECT COUNT(*) FROM block_directories.numbering_resource")
            if row_count == 0:
                pytest.skip("No live rows in numbering_resource for equivalence test")

            for mask in test_masks:
                params: list[object] = []

                def add_param(val: object) -> str:
                    params.append(val)
                    return f"${len(params)}"

                clauses = build_phone_mask_where({"phone_mask": mask}, add_param)
                where_sql = " AND ".join(clauses)
                opt_count = await conn.fetchval(
                    f"SELECT COUNT(*) FROM block_directories.numbering_resource WHERE {where_sql}",
                    *params,
                )
                ref_count = await conn.fetchval(
                    """
                    SELECT COUNT(*)
                    FROM block_directories.numbering_resource
                    WHERE block_directories.range_matches_mask(full_from, full_to, $1)
                    """,
                    mask,
                )
                assert opt_count == ref_count, f"Mismatch for mask {mask!r}: opt={opt_count}, ref={ref_count}"

            # Also verify no false positives / false negatives on a tricky scattered mask
            for mask in ("___77777__", "____7777__", "___1____77", "____2___5_"):
                params = []

                def add_p(val: object) -> str:
                    params.append(val)
                    return f"${len(params)}"

                clauses = build_phone_mask_where({"phone_mask": mask}, add_p)
                where_sql = " AND ".join(clauses)
                p_ref = add_p(mask)
                diff_count = await conn.fetchval(
                    f"""
                    SELECT COUNT(*)
                    FROM block_directories.numbering_resource
                    WHERE ({where_sql})
                       IS DISTINCT FROM block_directories.range_matches_mask(full_from, full_to, {p_ref})
                    """,
                    *params,
                )
                assert diff_count == 0, f"Row-level mismatch for mask {mask!r}: {diff_count} rows differ"


@pytest_asyncio.fixture
async def numbering_client():
    app = create_app(discover_blocks=True)
    bypass_auth_for_test(app)
    async with app.router.lifespan_context(app):
        pool = app.state.db.require_pool()
        # Preserve any existing rows if database already has live data?
        # Tests run against isolated ephemeral copy only when table is empty,
        # otherwise save/restore snapshot cleanly.
        async with pool.acquire() as conn:
            existing = await conn.fetchval("SELECT COUNT(*) FROM block_directories.numbering_resource")
        if existing > 0:
            pytest.skip("Skipping destructive numbering seed test because live numbering rows are already loaded")

        records = parse_numbering_csv(SAMPLE_8COL_CSV, "ABC-4xx.csv") + parse_numbering_csv(
            SAMPLE_7COL_CSV, "ABC-3xx.csv"
        )
        await replace_numbering_table(pool, records)

        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            try:
                yield client
            finally:
                async with pool.acquire() as conn:
                    await conn.execute("TRUNCATE TABLE block_directories.numbering_resource RESTART IDENTITY")


@pytest.mark.asyncio
async def test_numbering_exact_10_digit_arbitrary_mask_and_mutual_facets(numbering_client) -> None:
    client = numbering_client

    # Verify block registered under group "Справочники" with 7 exact columns + phone_mask toolbar control
    meta_res = await client.get("/api/blocks/directories_numbering/meta")
    assert meta_res.status_code == 200
    meta = meta_res.json()
    assert meta["group"] == "Справочники"
    assert meta["title"] == "Нумерация"
    assert [c["label"] for c in meta["columns"]] == [
        "Код",
        "Начало",
        "Конец",
        "Емкость",
        "Оператор связи",
        "Территория ГАР",
        "ИНН",
    ]
    assert meta["toolbar_controls"][0]["id"] == "phone_mask"
    assert meta["toolbar_controls"][0]["kind"] == "phone_mask_10"

    # 1. Exact full 10-digit number inside 916 range
    r_full = await client.post(
        "/api/blocks/directories_numbering/rows",
        json={"custom_filters": {"phone_mask": "9160543210"}},
    )
    assert r_full.status_code == 200
    assert r_full.json()["filtered_total"] == 1
    assert r_full.json()["rows"][0]["code"] == "916"

    # 2. Arbitrary suffix-only mask (___) ___-__-77:
    #    - 495 0000000..0061999 MATCHES (contains 4950000077)
    #    - 495 0062080..0062099 MUST NOT match (ends at 99, starts at 80!)
    #    - 495 0062980..0063076 MUST NOT match (980..076 stops right before 077!)
    #    - 916, 999, 383, 800 all contain *77
    r_suffix = await client.post(
        "/api/blocks/directories_numbering/rows",
        json={"custom_filters": {"phone_mask": "________77"}},
    )
    assert r_suffix.status_code == 200
    matched_pairs = {(row["code"], row["range_from"]) for row in r_suffix.json()["rows"]}
    assert ("495", "0000000") in matched_pairs
    assert ("495", "0062080") not in matched_pairs
    assert ("495", "0062980") not in matched_pairs
    assert ("999", "1200000") in matched_pairs

    # 3. Scattered arbitrary holes: (9__) _2_-__-5_ -> only 999 1200000..1200099 and 916?
    #    916 is 0000000..0999999 (digit 4 is '2' -> 9160200050 is inside 916!)
    #    999 is 1200000..1200099 (digit 4 is '2' -> 9991200050 is inside 999!)
    r_holes = await client.post(
        "/api/blocks/directories_numbering/rows",
        json={"custom_filters": {"phone_mask": "9___2___5_"}},
    )
    assert r_holes.status_code == 200
    hole_codes = {row["code"] for row in r_holes.json()["rows"]}
    assert hole_codes == {"916", "999"}

    # 4. Scattered holes with middle digit 9: (_9_) 1__-__-__ -> matches only 999 (not 495 or 916)
    r_mid = await client.post(
        "/api/blocks/directories_numbering/rows",
        json={"custom_filters": {"phone_mask": "_9_1______"}},
    )
    assert r_mid.status_code == 200
    assert [row["code"] for row in r_mid.json()["rows"]] == ["999"]

    # 5. Mutual faceting with phone_mask: operator facets under mask "4950062___" must ONLY show
    #    ВымпелКом and МегаФон (NOT МТС whose range ends at 0061999!)
    f_op = await client.post(
        "/api/blocks/directories_numbering/facets/operator",
        json={"custom_filters": {"phone_mask": "4950062___"}},
    )
    assert f_op.status_code == 200
    ops = {item["value"] for item in f_op.json()["items"]}
    assert ops == {'АО "ВымпелКом"', 'ПАО "МегаФон"'}

    # 6. Invalid mask rejected with 400
    bad = await client.post(
        "/api/blocks/directories_numbering/rows",
        json={"custom_filters": {"phone_mask": "123"}},
    )
    assert bad.status_code == 400


@pytest.mark.asyncio
async def test_numbering_replace_refuses_empty_records_without_truncate() -> None:
    from blocks.directories.numbering_collector import replace_numbering_table

    class _NeverAcquirePool:
        def acquire(self):
            raise AssertionError("replace_numbering_table must fail BEFORE acquiring DB connection on empty records")

    with pytest.raises(ValueError, match="пуст"):
        await replace_numbering_table(_NeverAcquirePool(), [])  # type: ignore[arg-type]
