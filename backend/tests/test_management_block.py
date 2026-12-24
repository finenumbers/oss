from __future__ import annotations

import io
from typing import Any

import pytest
import pytest_asyncio
import xlsxwriter
from httpx import ASGITransport, AsyncClient

from app.main import create_app
from blocks.directories.numbering_collector import replace_numbering_table
from blocks.management.rtu_numbers_block import MANAGEMENT_RTU_NUMBERS_BLOCK
from blocks.management.rtu_numbers_service import (
    MISSING_MINTSIFRY_LABEL,
    compute_canonical_mask,
    format_abc_and_local,
    format_local_number_dashes,
    map_tariff_type_to_mask_category,
    resolve_effective_region,
    resolve_tariff_city_region,
)
from blocks.rtu.equipment_collector import load_rtu_equipment_into_db
from blocks.variables.masks_service import generate_masks_for_length
from tests.conftest import bypass_auth_for_test


def _make_xlsx_bytes(headers: list[str], rows: list[list[Any]], sheet_name: str = "Sheet1") -> bytes:
    buf = io.BytesIO()
    wb = xlsxwriter.Workbook(buf, {"in_memory": True})
    ws = wb.add_worksheet(sheet_name)
    for c_idx, h in enumerate(headers):
        ws.write(0, c_idx, h)
    for r_idx, row in enumerate(rows, start=1):
        for c_idx, val in enumerate(row):
            if val is not None:
                ws.write(r_idx, c_idx, val)
    wb.close()
    return buf.getvalue()


def test_management_rtu_numbers_pure_helpers() -> None:
    # Local number dash formatting
    assert format_local_number_dashes("2003443") == "200-34-43"
    assert format_local_number_dashes("220000") == "22-00-00"
    assert format_local_number_dashes("70150") == "7-01-50"
    assert format_local_number_dashes("1234") == "12-34"

    # Canonical mask computation matches Bell-number generator alphabet
    assert compute_canonical_mask("2003443") == "X00YZZY"
    assert compute_canonical_mask("2220000") == "XXX0000"
    assert compute_canonical_mask("1112331") == "XXXYZZX"
    assert compute_canonical_mask("70150") == "X0YZ0"
    assert compute_canonical_mask("00000") == "00000"
    assert compute_canonical_mask("1234567") == "XYZABCD"
    assert compute_canonical_mask("2003443") in set(generate_masks_for_length(7))
    assert compute_canonical_mask("220000") in set(generate_masks_for_length(6))
    assert compute_canonical_mask("70150") in set(generate_masks_for_length(5))

    # ABC + local splitting for 7-, 6-, 5-digit, mobile, and 800 numbers
    assert format_abc_and_local("73832003443", 7, "Междугородный") == (
        "+7 (383)",
        "2003443",
        "200-34-43",
        "383",
    )
    assert format_abc_and_local("73842220000", 6, "Междугородный") == (
        "+7 (3842)",
        "220000",
        "22-00-00",
        "3842",
    )
    assert format_abc_and_local("73655412345", 5, "Междугородный") == (
        "+7 (36554)",
        "12345",
        "1-23-45",
        "36554",
    )
    assert format_abc_and_local("79000123456", 7, "Мобильный") == (
        "+7 (900)",
        "0123456",
        "012-34-56",
        "900",
    )
    assert format_abc_and_local("78001112331", 7, "Бесплатный вызов") == (
        "+7 (800)",
        "1112331",
        "111-23-31",
        "800",
    )
    # Fallback when numbering is None for Бесплатный вызов
    assert format_abc_and_local("78001112331", None, "Бесплатный вызов") == (
        "+7 (800)",
        "1112331",
        "111-23-31",
        "800",
    )

    assert map_tariff_type_to_mask_category("Междугородный") == "Городской"
    assert map_tariff_type_to_mask_category("Мобильный") == "Мобильный"
    assert map_tariff_type_to_mask_category("Бесплатный вызов") == "Бесплатный вызов"
    assert resolve_tariff_city_region("г. Новосибирск", "Новосибирская область") == (
        "г. Новосибирск",
        "Новосибирская область",
    )
    assert resolve_tariff_city_region("Новосибирская область", None) == (
        None,
        "Новосибирская область",
    )
    assert (
        resolve_effective_region("Мобильные РФ", "Российская Федерация", "Новосибирская область")
        == "Новосибирская область"
    )
    assert (
        resolve_effective_region("  мобильные рф ", "Российская Федерация", "  г. Москва  ")
        == "г. Москва"
    )
    assert (
        resolve_effective_region(
            "Мобильные РФ",
            "Российская Федерация",
            "Московская область, Город Москва",
        )
        == "Московская область"
    )
    assert (
        resolve_effective_region(
            "Мобильные РФ",
            "Российская Федерация",
            "Город Москва, Московская область",
        )
        == "Московская область"
    )
    assert (
        resolve_effective_region(
            "Мобильные РФ",
            "Российская Федерация",
            "Ленинградская область, Город Санкт-Петербург",
        )
        == "Ленинградская область"
    )
    assert (
        resolve_effective_region(
            "Мобильные РФ",
            "Российская Федерация",
            "Город Санкт-Петербург, Ленинградская область",
        )
        == "Ленинградская область"
    )
    assert (
        resolve_effective_region(
            "Мобильные РФ",
            "Российская Федерация",
            "  город  москва ,  московская область  ",
        )
        == "Московская область"
    )
    assert (
        resolve_effective_region("Мобильные РФ", "Российская Федерация", None)
        == "Российская Федерация"
    )
    assert (
        resolve_effective_region("г. Новосибирск", "Новосибирская область", "Другая география")
        == "Новосибирская область"
    )
    assert (
        resolve_effective_region(
            "г. Москва",
            "Московская область, Город Москва",
            "Московская область, Город Москва",
        )
        == "Московская область, Город Москва"
    )

    assert MANAGEMENT_RTU_NUMBERS_BLOCK.group_id == "management"
    assert MANAGEMENT_RTU_NUMBERS_BLOCK.group == "Управление"
    assert MANAGEMENT_RTU_NUMBERS_BLOCK.group_order == 10
    assert MANAGEMENT_RTU_NUMBERS_BLOCK.default_sort_column == "abc"
    assert MANAGEMENT_RTU_NUMBERS_BLOCK.default_sort_dir == "asc"


@pytest_asyncio.fixture
async def management_client():
    app = create_app(discover_blocks=True, run_startup_hooks=True)
    bypass_auth_for_test(app)
    async with app.router.lifespan_context(app):
        pool = app.state.db.require_pool()
        async with pool.acquire() as conn:
            saved_eq = await conn.fetch("SELECT * FROM block_rtu.equipment")
            saved_grp = await conn.fetch("SELECT * FROM block_rtu.incoming_groups")
            saved_marking = await conn.fetch("SELECT * FROM block_variables.marking")
            saved_masks = await conn.fetch("SELECT * FROM block_variables.masks ORDER BY id ASC")
            saved_tariffs = await conn.fetch("SELECT * FROM block_variables.tariffs ORDER BY id ASC")
            saved_nr = await conn.fetch("SELECT * FROM block_directories.numbering_resource ORDER BY id ASC")
            saved_mgmt = await conn.fetch("SELECT * FROM block_management.rtu_numbers")

        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            try:
                yield client, app
            finally:
                async with pool.acquire() as conn:
                    async with conn.transaction():
                        await conn.execute("TRUNCATE TABLE block_rtu.incoming_groups, block_rtu.equipment")
                        if saved_grp:
                            cols = list(saved_grp[0].keys())
                            await conn.copy_records_to_table(
                                "incoming_groups",
                                schema_name="block_rtu",
                                records=[tuple(r[c] for c in cols) for r in saved_grp],
                                columns=cols,
                            )
                        if saved_eq:
                            cols = list(saved_eq[0].keys())
                            await conn.copy_records_to_table(
                                "equipment",
                                schema_name="block_rtu",
                                records=[tuple(r[c] for c in cols) for r in saved_eq],
                                columns=cols,
                            )

                        await conn.execute("DELETE FROM block_variables.marking")
                        if saved_marking:
                            cols = list(saved_marking[0].keys())
                            await conn.copy_records_to_table(
                                "marking",
                                schema_name="block_variables",
                                records=[tuple(r[c] for c in cols) for r in saved_marking],
                                columns=cols,
                            )

                        await conn.execute("DELETE FROM block_variables.masks")
                        if saved_masks:
                            cols = [c for c in saved_masks[0].keys() if c != "id"]
                            await conn.copy_records_to_table(
                                "masks",
                                schema_name="block_variables",
                                records=[tuple(r[c] for c in cols) for r in saved_masks],
                                columns=cols,
                            )

                        await conn.execute("DELETE FROM block_variables.tariffs")
                        if saved_tariffs:
                            cols = [c for c in saved_tariffs[0].keys() if c != "id"]
                            await conn.copy_records_to_table(
                                "tariffs",
                                schema_name="block_variables",
                                records=[tuple(r[c] for c in cols) for r in saved_tariffs],
                                columns=cols,
                            )

                        await conn.execute("TRUNCATE TABLE block_directories.numbering_resource RESTART IDENTITY")
                        if saved_nr:
                            cols = [c for c in saved_nr[0].keys() if c != "id"]
                            await conn.copy_records_to_table(
                                "numbering_resource",
                                schema_name="block_directories",
                                records=[tuple(r[c] for c in cols) for r in saved_nr],
                                columns=cols,
                            )

                        await conn.execute("DELETE FROM block_management.rtu_numbers")
                        if saved_mgmt:
                            cols = list(saved_mgmt[0].keys())
                            await conn.copy_records_to_table(
                                "rtu_numbers",
                                schema_name="block_management",
                                records=[tuple(r[c] for c in cols) for r in saved_mgmt],
                                columns=cols,
                            )


@pytest.mark.asyncio
async def test_management_group_order_enrichment_sorting_and_auto_sync(management_client) -> None:
    client, app = management_client
    pool = app.state.db.require_pool()

    # 1. Verify exact sidebar block group order: Управление, Софтсвитч РТУ, Трафик РТУ, Трафик SMG, Нумерация, iTooLabs, Справочники, Переменные
    catalog = (await client.get("/api/blocks")).json()
    assert [g["id"] for g in catalog["groups"]] == [
        "management",
        "rtu",
        "rtu_cdr",
        "smg_cdr",
        "numbering",
        "itoolabs",
        "directories",
        "variables",
    ]
    assert [g["title"] for g in catalog["groups"]] == [
        "Управление",
        "Софтсвитч РТУ",
        "Трафик РТУ",
        "Трафик SMG",
        "Нумерация",
        "iTooLabs",
        "Справочники",
        "Переменные",
    ]
    mgmt_settings = await client.get("/api/block-groups/management/settings")
    assert mgmt_settings.status_code == 200
    assert mgmt_settings.json()["group_title"] == "Управление"

    # 2. Verify all 14 column labels and alignments
    meta = (await client.get("/api/blocks/management_rtu_numbers/meta")).json()
    assert [c["label"] for c in meta["columns"]] == [
        "Город",
        "Регион",
        "ABC",
        "Номер",
        "Клиент",
        "Канальность",
        "Маска",
        "Тип",
        "Продажа",
        "Премиум",
        "Оператор связи",
        "География",
        "Название",
        "Статус",
    ]
    cols_by_key = {c["key"]: c for c in meta["columns"]}
    assert cols_by_key["abc"]["align"] == "left"
    assert cols_by_key["abc"]["format"] == "mono_bold"
    assert cols_by_key["local_number"]["align"] == "right"
    assert cols_by_key["local_number"]["format"] == "mono_bold"
    assert cols_by_key["status"]["align"] == "center"
    assert meta["row_highlights"] == [
        {"column": "operator", "equals": MISSING_MINTSIFRY_LABEL, "tone": "critical"},
        {"column": "geography", "equals": MISSING_MINTSIFRY_LABEL, "tone": "critical"},
        {"column": "status", "equals": "Неактивно", "tone": "muted"},
    ]

    # Verify bold key-column formats across all 8 configured sections
    expected_bold: list[tuple[str, str | None, tuple[str, ...]]] = [
        ("management_rtu_numbers", None, ("abc", "local_number")),
        ("rtu_equipment", "reg_trunks", ("endpoint_number",)),
        ("rtu_equipment", "noreg_trunks", ("endpoint_number",)),
        ("rtu_registrations", None, ("phone_number",)),
        ("rtu_calls", None, ("a_number", "b_number")),
        ("directories_grchc_ip", None, ("network",)),
        ("variables_marking", None, ("phone_number",)),
        ("variables_masks", None, ("mask",)),
        ("variables_tariffs", None, ("abc",)),
    ]
    for block_id, view_id, bold_keys in expected_bold:
        url = f"/api/blocks/{block_id}/meta" + (f"?view={view_id}" if view_id else "")
        bmeta = (await client.get(url)).json()
        bcols = {c["key"]: c for c in bmeta["columns"]}
        for k in bold_keys:
            assert bcols[k]["format"] == "mono_bold", f"{block_id}({view_id}).{k} expected mono_bold"

    # 3. Seed Numbering directory rows covering test numbers
    await replace_numbering_table(
        pool,
        [
            ("365", "5410000", "5419999", 10000, "ООО ТестОператор-1", "Республика Крым", "0000000001", 3655410000, 3655419999, "ABC-3xx.csv"),
            ("383", "2000000", "2009999", 10000, "ООО ТестОператор-2", "Новосибирская область", "0000000002", 3832000000, 3832009999, "ABC-3xx.csv"),
            ("384", "2220000", "2229999", 10000, "ООО ТестОператор-3", "Кемеровская область - Кузбасс", "0000000003", 3842220000, 3842229999, "ABC-3xx.csv"),
            ("800", "1110000", "1119999", 10000, "ООО ТестОператор-4", "Российская Федерация", "0000000004", 8001110000, 8001119999, "ABC-8xx.csv"),
            ("900", "0120000", "0129999", 10000, "ООО ТестОператор-5", "Новосибирская область", "0000000005", 9000120000, 9000129999, "DEF-9xx.csv"),
        ],
    )

    # 4. Load RTU equipment (gateway ignored; 6 terminal numbers incl. disabled & out-of-order)
    def _eq_row(eq_id: int, enabled: bool, name: str, desc: str | None, eq_type: int, ep: str | None, cap: int | None):
        return (
            eq_id, enabled, name, desc, eq_type, "Оконечное оборудование" if eq_type == 6 else "Шлюз",
            ep, True, True, 1, "SIP", True, "external", None, None, None, None, None,
            None, None, None, cap, ep, "pw", None, None,
        )

    await load_rtu_equipment_into_db(
        pool,
        incoming_group_records=[],
        equipment_records=[
            _eq_row(1, True, "GW_TEST", "Шлюз", 1, None, 100),
            _eq_row(10, True, "PBX_79000123456", "Мобильный клиент", 6, "79000123456", 2),
            _eq_row(11, True, "PBX_73832003444", "Клиент НСК 2", 6, "73832003444", 4),
            _eq_row(12, False, "PBX_73832003443", "Клиент НСК 1", 6, "73832003443", 8),
            _eq_row(13, True, "PBX_73842220000", "Клиент Кемерово", 6, "73842220000", None),
            _eq_row(14, True, "PBX_73655412345", "Клиент Бахчисарай", 6, "73655412345", 2),
            _eq_row(15, True, "PBX_78001112331", "Клиент 800", 6, "78001112331", 16),
            _eq_row(16, True, "PBX_74701112233", "Клиент без МинЦифры", 6, "74701112233", 2),
            _eq_row(17, False, "PBX_79990001122", "Мобильный без МинЦифры", 6, "79990001122", 1),
        ],
    )

    # 5. Import mask pricing (base + ABC-specific override) -> auto-rebuilds management_rtu_numbers!
    masks_xlsx = _make_xlsx_bytes(
        ["Разрядность", "Категория", "ABC", "Маска", "Тип", "Продажа", "Премиум"],
        [
            [6, "Городской", None, "XX0000", "Четыре нуля", "По запросу", 9000],
            [7, "Городской", None, "X00YZZY", "Базовый НСК", "15000", 1500],
            [7, "Городской", "+7 (383)", "X00YZZY", "Новосибирск Спец", "25000", 2500],
            [7, "Бесплатный вызов", None, "XXXYZZX", "Красивый 800", "80000", 5000],
        ],
    )
    imp = await client.post(
        "/api/blocks/variables_masks/import/xlsx",
        files={"file": ("masks.xlsx", masks_xlsx, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
        data={"mode": "upsert"},
    )
    assert imp.status_code == 200

    # 6. Query management_rtu_numbers and verify sort order (ABC ASC, Номер ASC) + every column
    resp = (await client.post("/api/blocks/management_rtu_numbers/rows", json={})).json()
    assert resp["table_total"] == 8
    rows = resp["rows"]

    assert [(r["abc"], r["local_number"]) for r in rows] == [
        ("+7 (36554)", "1-23-45"),
        ("+7 (383)", "200-34-43"),
        ("+7 (383)", "200-34-44"),
        ("+7 (3842)", "22-00-00"),
        ("+7 (470)", "111-22-33"),
        ("+7 (800)", "111-23-31"),
        ("+7 (900)", "012-34-56"),
        ("+7 (999)", "000-11-22"),
    ]

    # 5-digit Бахчисарай
    assert rows[0]["city"] == "г. Бахчисарай"
    assert rows[0]["region"] == "Республика Крым"
    assert rows[0]["mask"] == "XYZAB"
    assert rows[0]["operator"] == "ООО ТестОператор-1"
    assert rows[0]["geography"] == "Республика Крым"
    assert rows[0]["status"] == "Активно"

    # 7-digit Новосибирск (disabled + ABC override matched over base mask!)
    assert rows[1]["city"] == "г. Новосибирск"
    assert rows[1]["region"] == "Новосибирская область"
    assert rows[1]["client"] == "Клиент НСК 1"
    assert rows[1]["channels"] == 8
    assert rows[1]["mask"] == "X00YZZY"
    assert rows[1]["mask_type"] == "Новосибирск Спец"
    assert rows[1]["sale_price"] == "25000"
    assert rows[1]["premium_price"] == 2500
    assert rows[1]["operator"] == "ООО ТестОператор-2"
    assert rows[1]["equipment_name"] == "PBX_73832003443"
    assert rows[1]["status"] == "Неактивно"

    # 6-digit Кемерово (base mask matched, null channels)
    assert rows[3]["city"] == "г. Кемерово"
    assert rows[3]["channels"] is None
    assert rows[3]["mask"] == "XX0000"
    assert rows[3]["mask_type"] == "Четыре нуля"
    assert rows[3]["sale_price"] == "По запросу"
    assert rows[3]["premium_price"] == 9000

    # 7-digit unlisted code 7470 (not covered by Mintsifry registry)
    assert rows[4]["operator"] == MISSING_MINTSIFRY_LABEL
    assert rows[4]["geography"] == MISSING_MINTSIFRY_LABEL
    assert rows[4]["status"] == "Активно"

    # 7-digit 800 (Бесплатный вызов)
    assert rows[5]["city"] == "Бесплатный вызов"
    assert rows[5]["region"] == "Российская Федерация"
    assert rows[5]["mask"] == "XXXYZZX"
    assert rows[5]["mask_type"] == "Красивый 800"
    assert rows[5]["sale_price"] == "80000"
    assert rows[5]["premium_price"] == 5000
    assert rows[5]["operator"] == "ООО ТестОператор-4"

    # 7-digit Мобильный (Город = Мобильные РФ -> Регион заполняется из Географии)
    assert rows[6]["city"] == "Мобильные РФ"
    assert rows[6]["geography"] == "Новосибирская область"
    assert rows[6]["region"] == "Новосибирская область"
    assert rows[6]["operator"] == "ООО ТестОператор-5"

    # 7-digit Мобильный not covered by Mintsifry -> sentinel in operator & geography, region stays tariff region
    assert rows[7]["city"] == "Мобильные РФ"
    assert rows[7]["region"] == "Российская Федерация"
    assert rows[7]["operator"] == MISSING_MINTSIFRY_LABEL
    assert rows[7]["geography"] == MISSING_MINTSIFRY_LABEL
    assert rows[7]["status"] == "Неактивно"

    # 7. Verify XLSX export works
    exp = await client.post("/api/blocks/management_rtu_numbers/export/xlsx", json={})
    assert exp.status_code == 200
    assert int(exp.headers["x-export-row-count"]) == 8
