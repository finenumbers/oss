from __future__ import annotations

import zipfile
from pathlib import Path

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient

from app.main import create_app
from tests.conftest import bypass_auth_for_test
from blocks.directories.grchc_block import GRCHC_IP_BLOCK
from blocks.directories.grchc_collector import (
    flatten_cidr_asn_intervals,
    load_grchc_zips_into_db,
)


def test_flatten_cidr_asn_intervals_longest_prefix_match() -> None:
    idx = flatten_cidr_asn_intervals(
        [
            (0, 100, 1),
            (20, 40, 2),
            (30, 35, 3),
            (60, 80, 4),
            (120, 130, 5),
        ]
    )
    assert idx.lookup(0) == 1
    assert idx.lookup(19) == 1
    assert idx.lookup(20) == 2
    assert idx.lookup(29) == 2
    assert idx.lookup(30) == 3
    assert idx.lookup(35) == 3
    assert idx.lookup(36) == 2
    assert idx.lookup(41) == 1
    assert idx.lookup(60) == 4
    assert idx.lookup(81) == 1
    assert idx.lookup(101) is None
    assert idx.lookup(125) == 5
    # Out-of-order lookup still uses bisect cleanly
    assert idx.lookup(32) == 3
    assert idx.lookup(5) == 1


def test_grchc_block_meta_columns_and_toolbar() -> None:
    meta = GRCHC_IP_BLOCK.to_meta()
    assert meta["id"] == "directories_grchc_ip"
    assert meta["group_id"] == "directories"
    assert meta["group"] == "Справочники"
    assert meta["title"] == "IP-адреса"
    assert [c["label"] for c in meta["columns"]] == [
        "Подсеть",
        "IP",
        "Код",
        "Страна",
        "Регион",
        "Город",
        "AS",
        "Организация AS",
    ]
    assert meta["toolbar_controls"][0]["id"] == "ip_lookup"
    assert meta["toolbar_controls"][0]["kind"] == "ip_lookup"
    assert meta["global_search_enabled"] is False
    cols = {c["key"]: c for c in meta["columns"]}
    assert cols["network"]["align"] == "right"


def _build_sample_zips(tmp_path: Path) -> tuple[Path, Path]:
    city_zip = tmp_path / "RU-GeoIP-City-CSV_test.zip"
    asn_zip = tmp_path / "RU-GeoIP-ASN-CSV_test.zip"

    locations_ru = (
        "geoname_id,locale_code,continent_code,continent_name,country_iso_code,country_name,"
        "subdivision_1_iso_code,subdivision_1_name,subdivision_2_iso_code,subdivision_2_name,"
        "city_name,metro_code,time_zone,is_in_european_union\n"
        '524901,ru,EU,"Европа",RU,"Российская Федерация",MOW,"Москва",,,"Москва",,Europe/Moscow,0\n'
        '2673730,ru,EU,"Европа",SE,"Швеция",AB,"Stockholm County",,,"Стокгольм",,Europe/Stockholm,1\n'
        '2017370,ru,EU,"Европа",RU,"Российская Федерация",,,,,,,0\n'
    )
    city_v4 = (
        "network,geoname_id,registered_country_geoname_id,represented_country_geoname_id,"
        "is_anonymous_proxy,is_satellite_provider,postal_code,latitude,longitude,accuracy_radius,is_anycast\n"
        "198.51.100.0/25,524901,2017370,,0,0,,55.75,37.61,1000,\n"
        "198.51.100.128/25,,2017370,,0,0,,55.75,37.61,1000,\n"
        "203.0.113.0/24,2673730,2673730,,0,0,,59.32,18.06,1000,\n"
    )
    city_v6 = (
        "network,geoname_id,registered_country_geoname_id,represented_country_geoname_id,"
        "is_anonymous_proxy,is_satellite_provider,postal_code,latitude,longitude,accuracy_radius,is_anycast\n"
        "2001:db8:1::/48,524901,2017370,,0,0,,55.75,37.61,1000,\n"
    )
    with zipfile.ZipFile(city_zip, "w") as zf:
        zf.writestr("RU-GeoIP-City-CSV_test/RU-GeoIP-City-Locations-ru.csv", locations_ru)
        zf.writestr("RU-GeoIP-City-CSV_test/RU-GeoIP-City-Blocks-IPv4.csv", city_v4)
        zf.writestr("RU-GeoIP-City-CSV_test/RU-GeoIP-City-Blocks-IPv6.csv", city_v6)

    asn_v4 = (
        "network,autonomous_system_number,autonomous_system_organization\n"
        '198.51.100.0/24,64500,"TEST-ISP-1"\n'
        '198.51.100.128/25,64501,"TEST-ISP-SPECIAL"\n'
        '203.0.113.0/24,64502,"TEST-ISP-SE"\n'
    )
    asn_v6 = (
        "network,autonomous_system_number,autonomous_system_organization\n"
        '2001:db8::/32,64500,"TEST-ISP-1"\n'
        '2001:db8:1::/48,64503,"TEST-ISP-V6"\n'
    )
    with zipfile.ZipFile(asn_zip, "w") as zf:
        zf.writestr("RU-GeoIP-ASN-CSV_test/RU-GeoIP-ASN-Blocks-IPv4.csv", asn_v4)
        zf.writestr("RU-GeoIP-ASN-CSV_test/RU-GeoIP-ASN-Blocks-IPv6.csv", asn_v6)

    return city_zip, asn_zip


@pytest_asyncio.fixture
async def grchc_client(tmp_path: Path):
    app = create_app(discover_blocks=True)
    bypass_auth_for_test(app)
    async with app.router.lifespan_context(app):
        pool = app.state.db.require_pool()
        async with pool.acquire() as conn:
            existing = await conn.fetchval("SELECT COUNT(*) FROM block_directories.grchc_ip_blocks")
        if existing > 0:
            pytest.skip("Skipping destructive GRCHC seed test because live IP rows are already loaded")

        city_zip, asn_zip = _build_sample_zips(tmp_path)
        # Run twice to verify atomic blue-green staging swap + index rename is repeatable
        count1 = await load_grchc_zips_into_db(
            pool, city_zip, asn_zip, city_filename="test-city.zip", asn_filename="test-asn.zip"
        )
        assert count1 == 4
        count2 = await load_grchc_zips_into_db(
            pool, city_zip, asn_zip, city_filename="test-city.zip", asn_filename="test-asn.zip"
        )
        assert count2 == 4
        await app.state.db.bump_block_version("directories_grchc_ip", row_count_estimate=count2)

        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            try:
                yield client
            finally:
                async with pool.acquire() as conn:
                    await conn.execute(
                        """
                        TRUNCATE TABLE
                            block_directories.grchc_ip_blocks,
                            block_directories.grchc_locations,
                            block_directories.grchc_asns,
                            block_directories.grchc_unfiltered_facets,
                            block_directories.grchc_sync_meta
                        """
                    )
                    await conn.execute(
                        "UPDATE core.block_state SET row_count_estimate = 0, data_version = 0 WHERE block_id = 'directories_grchc_ip'"
                    )


@pytest.mark.asyncio
async def test_grchc_ip_lookup_lpm_asn_and_facets(grchc_client) -> None:
    client = grchc_client

    # 1. Exact IPv4 lookup inside 198.51.100.0/25 -> AS64500
    r_v4 = await client.post(
        "/api/blocks/directories_grchc_ip/rows",
        json={"custom_filters": {"ip_lookup": "198.51.100.8"}},
    )
    assert r_v4.status_code == 200
    rows_v4 = r_v4.json()["rows"]
    assert len(rows_v4) == 1
    assert rows_v4[0]["network"] == "198.51.100.0/25"
    assert rows_v4[0]["ip_version"] == "IPv4"
    assert rows_v4[0]["country_iso_code"] == "RU"
    assert rows_v4[0]["city_name"] == "Москва"
    assert rows_v4[0]["asn"] == 64500
    assert rows_v4[0]["as_org"] == "TEST-ISP-1"

    # 2. Nested more-specific IPv4 ASN override (198.51.100.128/25 inside 198.51.100.0/24)
    r_nested = await client.post(
        "/api/blocks/directories_grchc_ip/rows",
        json={"custom_filters": {"ip_lookup": "198.51.100.133"}},
    )
    assert r_nested.status_code == 200
    assert r_nested.json()["rows"][0]["asn"] == 64501
    assert r_nested.json()["rows"][0]["as_org"] == "TEST-ISP-SPECIAL"
    assert r_nested.json()["rows"][0]["country_iso_code"] == "RU"
    assert r_nested.json()["rows"][0]["city_name"] is None

    # 3. IPv6 lookup with nested more-specific ASN
    r_v6 = await client.post(
        "/api/blocks/directories_grchc_ip/rows",
        json={"custom_filters": {"ip_lookup": "2001:db8:1::42"}},
    )
    assert r_v6.status_code == 200
    assert len(r_v6.json()["rows"]) == 1
    assert r_v6.json()["rows"][0]["ip_version"] == "IPv6"
    assert r_v6.json()["rows"][0]["asn"] == 64503

    # 4. CIDR supernet lookup matches both 198.51.100.0/25 and 198.51.100.128/25
    r_cidr = await client.post(
        "/api/blocks/directories_grchc_ip/rows",
        json={"custom_filters": {"ip_lookup": "198.51.100.0/24"}},
    )
    assert r_cidr.status_code == 200
    assert r_cidr.json()["filtered_total"] == 2

    # 5. Unfiltered facets served from pre-aggregated cache
    f_country = await client.post("/api/blocks/directories_grchc_ip/facets/country_iso_code", json={})
    assert f_country.status_code == 200
    counts = {item["value"]: item["count"] for item in f_country.json()["items"]}
    assert counts == {"RU": 3, "SE": 1}

    # 6. Invalid IP rejected with 400
    bad = await client.post(
        "/api/blocks/directories_grchc_ip/rows",
        json={"custom_filters": {"ip_lookup": "999.999.999.999"}},
    )
    assert bad.status_code == 400


@pytest.mark.asyncio
async def test_grchc_live_null_filters_and_cached_single_column_counts() -> None:
    """Non-destructive regression test on live 26M GRCHC rows for LEFT JOIN IS NULL filters."""
    app = create_app(discover_blocks=True)
    bypass_auth_for_test(app)
    async with app.router.lifespan_context(app):
        pool = app.state.db.require_pool()
        async with pool.acquire() as conn:
            has_rows = await conn.fetchval(
                "SELECT EXISTS(SELECT 1 FROM block_directories.grchc_ip_blocks LIMIT 1)"
            )
        if not has_rows:
            pytest.skip("Live GRCHC IP rows not loaded")

        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            # Fetch exact facet counts for as_org from pre-aggregated table
            f_org = await client.post("/api/blocks/directories_grchc_ip/facets/as_org", json={})
            assert f_org.status_code == 200
            items = f_org.json()["items"]
            null_item = next(i for i in items if i["is_null"])
            top_non_null = next(i for i in items if not i["is_null"])

            # 1. Filter as_org IS NULL -> fast, exact total, every row genuinely has as_org=None
            r_null = await client.post(
                "/api/blocks/directories_grchc_ip/rows",
                json={"filters": {"as_org": {"include_null": True}}, "limit": 50},
            )
            assert r_null.status_code == 200
            body_null = r_null.json()
            assert body_null["filtered_total"] == null_item["count"]
            assert len(body_null["rows"]) == 50
            assert all(row["as_org"] is None for row in body_null["rows"])

            # 2. Mixed filter: top organization + (Пусто)
            r_mix = await client.post(
                "/api/blocks/directories_grchc_ip/rows",
                json={
                    "filters": {
                        "as_org": {
                            "values": [top_non_null["value"]],
                            "include_null": True,
                        }
                    },
                    "limit": 50,
                },
            )
            assert r_mix.status_code == 200
            body_mix = r_mix.json()
            assert body_mix["filtered_total"] == top_non_null["count"] + null_item["count"]
            assert all(
                row["as_org"] in (top_non_null["value"], None) for row in body_mix["rows"]
            )

            # 3. region_name IS NULL -> fast, exact total, every row has region_name=None
            f_reg = await client.post("/api/blocks/directories_grchc_ip/facets/region_name", json={})
            assert f_reg.status_code == 200
            reg_null = next(i for i in f_reg.json()["items"] if i["is_null"])
            r_reg = await client.post(
                "/api/blocks/directories_grchc_ip/rows",
                json={"filters": {"region_name": {"include_null": True}}, "limit": 50},
            )
            assert r_reg.status_code == 200
            body_reg = r_reg.json()
            assert body_reg["filtered_total"] == reg_null["count"]
            assert all(row["region_name"] is None for row in body_reg["rows"])


def test_grchc_archive_filename_path_traversal_blocked(tmp_path) -> None:
    from blocks.directories.grchc_collector import (
        safe_geoip_archive_dest,
        validate_geoip_archive_filename,
    )

    assert validate_geoip_archive_filename("geoip-city-2026_12_20.zip") == "geoip-city-2026_12_20.zip"
    fname, dest = safe_geoip_archive_dest(tmp_path, "asn_csv.zip")
    assert fname == "asn_csv.zip"
    assert dest.parent == tmp_path.resolve()

    for bad_name in (
        "",
        "   ",
        "../evil.zip",
        "../../etc/passwd.zip",
        "/app/app/worker.py",
        "/tmp/escape.zip",
        "subdir/file.zip",
        "subdir\\file.zip",
        ".hidden.zip",
        "a..b.zip",
        "archive.tar.gz",
        "city.zip?x=1",
        None,
        123,
    ):
        with pytest.raises(ValueError):
            safe_geoip_archive_dest(tmp_path, bad_name)


@pytest.mark.asyncio
async def test_grchc_collector_refuses_empty_data_swap(tmp_path: Path) -> None:
    class _FakeConn:
        def __init__(self) -> None:
            self.executed: list[str] = []

        async def execute(self, sql: str, *args, **kwargs) -> str:
            self.executed.append(sql)
            return "OK"

        async def copy_records_to_table(self, *args, **kwargs) -> str:
            return "COPY 1"

        async def copy_to_table(self, table_name, *, source, **kwargs) -> str:
            async for _chunk in source:
                pass
            return "COPY 0"

    class _FakePool:
        def __init__(self) -> None:
            self.conn = _FakeConn()

        def acquire(self):
            conn = self.conn

            class _Ctx:
                async def __aenter__(self):
                    return conn

                async def __aexit__(self, *exc):
                    return None

            return _Ctx()

    # 1) Empty locations CSV -> rejected before touching DB
    empty_loc_city = tmp_path / "empty_loc_city.zip"
    valid_asn = tmp_path / "valid_asn.zip"
    with zipfile.ZipFile(empty_loc_city, "w") as zf:
        zf.writestr("RU-GeoIP-City-Locations-ru.csv", "geoname_id,country_name\n")
        zf.writestr("RU-GeoIP-City-Blocks-IPv4.csv", "network,geoname_id,registered_country_geoname_id\n")
    with zipfile.ZipFile(valid_asn, "w") as zf:
        zf.writestr(
            "RU-GeoIP-ASN-Blocks-IPv4.csv",
            'network,autonomous_system_number,autonomous_system_organization\n77.88.0.0/16,13238,"YANDEX"\n',
        )

    pool1 = _FakePool()
    with pytest.raises(RuntimeError, match="локац"):
        await load_grchc_zips_into_db(pool1, empty_loc_city, valid_asn)  # type: ignore[arg-type]
    assert pool1.conn.executed == []

    # 2) Valid locations + ASN, but 0 IP blocks -> rejected BEFORE atomic swap (no RENAME TO)
    empty_blocks_city = tmp_path / "empty_blocks_city.zip"
    with zipfile.ZipFile(empty_blocks_city, "w") as zf:
        zf.writestr(
            "RU-GeoIP-City-Locations-ru.csv",
            'geoname_id,locale_code,continent_code,continent_name,country_iso_code,country_name,subdivision_1_iso_code,subdivision_1_name,subdivision_2_iso_code,subdivision_2_name,city_name\n'
            '524901,ru,EU,"Европа",RU,"Российская Федерация",MOW,"Москва",,,"Москва"\n',
        )
        zf.writestr("RU-GeoIP-City-Blocks-IPv4.csv", "network,geoname_id,registered_country_geoname_id\n")

    pool2 = _FakePool()
    with pytest.raises(RuntimeError, match="0 строк"):
        await load_grchc_zips_into_db(pool2, empty_blocks_city, valid_asn)  # type: ignore[arg-type]
    assert not any("RENAME TO" in sql for sql in pool2.conn.executed)
    assert any("DROP TABLE IF EXISTS" in sql for sql in pool2.conn.executed)
