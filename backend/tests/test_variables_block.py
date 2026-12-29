from __future__ import annotations

import io
from decimal import Decimal
from typing import Any

import pytest
import pytest_asyncio
import xlsxwriter
from httpx import ASGITransport, AsyncClient

from app.main import create_app
from blocks.directories.numbering_collector import replace_numbering_table
from blocks.rtu.equipment_collector import load_rtu_equipment_into_db
from blocks.variables.marking_block import VARIABLES_MARKING_BLOCK
from blocks.variables.marking_service import sync_marking_from_rtu
from blocks.variables.masks_block import VARIABLES_MASKS_BLOCK
from blocks.variables.masks_service import (
    generate_all_mask_records,
    generate_masks_for_length,
)
from blocks.variables.oprs_networks_block import VARIABLES_OPRS_NETWORKS_BLOCK
from blocks.variables.tariffs_block import VARIABLES_TARIFFS_BLOCK
from blocks.variables.tariffs_seed import INITIAL_TARIFF_RECORDS
from blocks.variables.tariffs_service import (
    build_tariff_lookup_index,
    match_tariff_by_number,
    parse_tariff_digits_spec,
)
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


def test_masks_combinatorics_exact_bell_numbers_and_clean_fields() -> None:
    m5 = generate_masks_for_length(5)
    m6 = generate_masks_for_length(6)
    m7 = generate_masks_for_length(7)

    # Bell numbers B_6=203, B_7=877, B_8=4140
    assert len(m5) == 203
    assert len(m6) == 877
    assert len(m7) == 4140
    assert len(set(m5)) == 203
    assert len(set(m6)) == 877
    assert len(set(m7)) == 4140

    # Verify both halves of the canonical space are present (including XY* missing from truncated sample)
    assert "00000" in m5 and "XYZAB" in m5 and "XYZZZ" in m5
    assert "000000" in m6 and "XYXYXY" in m6 and "XYZXYZ" in m6
    assert "0000000" in m7 and "XXYZY00" in m7 and "XYZABCD" in m7 and "XYZZZZZ" in m7

    all_rows = generate_all_mask_records()
    assert len(all_rows) == 203 + 877 + 4140 * 3  # 13,500
    assert all_rows[0] == (5, "Городской", None, "00000", None, None, None)
    assert all_rows[-1] == (7, "Мобильный", None, "XYZZZZZ", None, None, None)
    # Row 7142 in 1-based Excel (index 7140) is (7, "Бесплатный вызов", ..., "XXYZY00"), followed by Городской & Мобильный
    assert all_rows[7140][3] == "XXYZY00"
    assert [r[1] for r in all_rows[7140:7143]] == ["Бесплатный вызов", "Городской", "Мобильный"]
    # All Тип / Покупка / Премиум / ABC are cleared initially
    assert all(r[2] is None and r[4] is None and r[5] is None and r[6] is None for r in all_rows)


def test_tariffs_seed_integrity_and_block_contracts() -> None:
    assert len(INITIAL_TARIFF_RECORDS) == 282
    assert INITIAL_TARIFF_RECORDS[0] == (
        "Мобильные РФ",
        "Российская Федерация",
        "79",
        "11",
        7,
        "Мобильный",
        Decimal("1.8"),
    )
    assert INITIAL_TARIFF_RECORDS[-1] == (
        "Узбекистан",
        None,
        "998",
        "12",
        None,
        "Международный",
        Decimal("8"),
    )
    # Multi-length international formats preserved as text
    uk = next(r for r in INITIAL_TARIFF_RECORDS if r[0] == "Великобритания")
    assert uk[3] == "11/12"
    # Duplicate prefix 7818 preserved (Архангельская область + Ненецкий автономный округ)
    p7818 = [r for r in INITIAL_TARIFF_RECORDS if r[2] == "7818"]
    assert len(p7818) == 2

    for blk, expected_title in (
        (VARIABLES_MARKING_BLOCK, "Маркировка"),
        (VARIABLES_MASKS_BLOCK, "Маски и типы"),
        (VARIABLES_TARIFFS_BLOCK, "Тарификация"),
        (VARIABLES_OPRS_NETWORKS_BLOCK, "Сети ОПРС"),
    ):
        assert blk.group_id == "variables"
        assert blk.group == "Переменные"
        assert blk.export_xlsx_enabled is True
        assert blk.import_xlsx_enabled is True
        assert blk.title == expected_title

    assert VARIABLES_OPRS_NETWORKS_BLOCK.order == 40
    assert [c.label for c in VARIABLES_OPRS_NETWORKS_BLOCK.columns] == [
        "Сеть",
        "ИНН",
        "Оператор связи",
    ]
    assert [c.import_xlsx_editable for c in VARIABLES_OPRS_NETWORKS_BLOCK.columns] == [
        True,
        True,
        False,
    ]
    assert (
        VARIABLES_OPRS_NETWORKS_BLOCK.columns[1].link_template
        == "https://dadata.ru/find/party/{value}/"
    )

    assert VARIABLES_MARKING_BLOCK.default_sort_column == "phone_number"
    assert VARIABLES_MARKING_BLOCK.default_sort_dir == "asc"
    assert VARIABLES_TARIFFS_BLOCK.columns[0].key == "direction"
    assert VARIABLES_TARIFFS_BLOCK.columns[0].label == "Направление"


def test_tariff_digits_and_prefix_matcher() -> None:
    assert parse_tariff_digits_spec(None) is None
    assert parse_tariff_digits_spec("  ") is None
    assert parse_tariff_digits_spec("11") == frozenset({11})
    assert parse_tariff_digits_spec("11/12") == frozenset({11, 12})
    assert parse_tariff_digits_spec("10/11/12") == frozenset({10, 11, 12})

    rows = [
        {"direction": r[0], "abc": r[2], "digits": r[3], "tariff_type": r[5], "price": r[6]}
        for r in INITIAL_TARIFF_RECORDS
    ]
    index = build_tariff_lookup_index(rows)

    # Longest prefix + exact length
    hit_mob = match_tariff_by_number("79000000033", index)
    assert (
        hit_mob is not None
        and hit_mob.direction == "Мобильные РФ"
        and hit_mob.tariff_type == "Мобильный"
        and hit_mob.price == Decimal("1.8")
    )

    hit_nsk = match_tariff_by_number("73832000001", index)
    assert (
        hit_nsk is not None
        and hit_nsk.direction == "г. Новосибирск"
        and hit_nsk.tariff_type == "Междугородный"
        and hit_nsk.price == Decimal("0.7")
    )

    # Regional fallback when city prefix doesn't match
    hit_nso = match_tariff_by_number("73835000001", index)
    assert hit_nso is not None and hit_nso.direction == "Новосибирская область" and hit_nso.price == Decimal("3")

    # Length fallback: 4420 requires 12 digits (London), 44 allows 11/12 (UK)
    hit_uk_london = match_tariff_by_number("442000000001", index)
    assert hit_uk_london is not None and hit_uk_london.direction == "Великобритания, Лондон"
    hit_uk_11 = match_tariff_by_number("44200000001", index)
    assert hit_uk_11 is not None and hit_uk_11.direction == "Великобритания"
    assert match_tariff_by_number("4420000001", index) is None  # 10 digits rejected

    # Multi-length 10/11/12 (South Korea)
    for kr in ("8200000001", "82000000001", "820000000001"):
        hit_kr = match_tariff_by_number(kr, index)
        assert hit_kr is not None and hit_kr.direction == "Южная Корея"
    assert match_tariff_by_number("820000001", index) is None

    # Wrong lengths and non-canonical 8-prefix rejected strictly as-is
    assert match_tariff_by_number("789000000033", index) is None  # 12 digits
    assert match_tariff_by_number("790000000331", index) is None  # 12 digits on 79
    assert match_tariff_by_number("8800000", index) is None
    assert match_tariff_by_number("999999", index) is None
    assert match_tariff_by_number("89000000033", index) is None  # no 8 -> 7 rewrite

    # Free call (price=0) and NULL price (Abkhazia)
    hit_800 = match_tariff_by_number("78000000001", index)
    assert hit_800 is not None and hit_800.direction == "Бесплатный вызов" and hit_800.price == Decimal("0")
    hit_abh = match_tariff_by_number("78400000001", index)
    assert hit_abh is not None and hit_abh.direction == "Абхазия" and hit_abh.price is None

    # Duplicate prefix 7818 resolves deterministically to first row (Архангельская область)
    hit_7818 = match_tariff_by_number("78180000022", index)
    assert hit_7818 is not None and hit_7818.direction == "Архангельская область"


@pytest_asyncio.fixture
async def variables_client():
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
            saved_oprs = await conn.fetch("SELECT * FROM block_variables.oprs_networks ORDER BY id ASC")
            saved_dir_settings = await conn.fetch(
                "SELECT * FROM core.block_group_settings WHERE group_id = 'directories'"
            )
            saved_nr = await conn.fetch("SELECT * FROM block_directories.numbering_resource ORDER BY id ASC")
            saved_mgmt = await conn.fetch("SELECT * FROM block_management.rtu_numbers")
            saved_desc_manual = await conn.fetch("SELECT * FROM block_management.rtu_description_manual")
            saved_desc = await conn.fetch("SELECT * FROM block_management.rtu_descriptions")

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

                        await conn.execute("DELETE FROM block_variables.oprs_networks")
                        if saved_oprs:
                            cols = [c for c in saved_oprs[0].keys() if c != "id"]
                            await conn.copy_records_to_table(
                                "oprs_networks",
                                schema_name="block_variables",
                                records=[tuple(r[c] for c in cols) for r in saved_oprs],
                                columns=cols,
                            )

                        await conn.execute(
                            "DELETE FROM core.block_group_settings WHERE group_id = 'directories'"
                        )
                        if saved_dir_settings:
                            cols = list(saved_dir_settings[0].keys())
                            await conn.copy_records_to_table(
                                "block_group_settings",
                                schema_name="core",
                                records=[tuple(r[c] for c in cols) for r in saved_dir_settings],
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

                        await conn.execute("DELETE FROM block_management.rtu_description_manual")
                        if saved_desc_manual:
                            cols = list(saved_desc_manual[0].keys())
                            await conn.copy_records_to_table(
                                "rtu_description_manual",
                                schema_name="block_management",
                                records=[tuple(r[c] for c in cols) for r in saved_desc_manual],
                                columns=cols,
                            )

                        await conn.execute("DELETE FROM block_management.rtu_descriptions")
                        if saved_desc:
                            cols = list(saved_desc[0].keys())
                            await conn.copy_records_to_table(
                                "rtu_descriptions",
                                schema_name="block_management",
                                records=[tuple(r[c] for c in cols) for r in saved_desc],
                                columns=cols,
                            )


@pytest.mark.asyncio
async def test_variables_catalog_seeds_and_xlsx_roundtrip(variables_client) -> None:
    client, app = variables_client
    pool = app.state.db.require_pool()

    # 1. Verify group "Переменные" and all 4 sections in catalog
    catalog_resp = await client.get("/api/blocks")
    assert catalog_resp.status_code == 200
    catalog = catalog_resp.json()
    group_ids = [g["id"] for g in catalog["groups"]]
    assert "variables" in group_ids
    var_blocks = [b["id"] for b in catalog["blocks"] if b["group_id"] == "variables"]
    assert var_blocks == [
        "variables_marking",
        "variables_masks",
        "variables_tariffs",
        "variables_oprs_networks",
    ]

    # 2. Verify initial 13,500 masks seed + XLSX export/import (upsert + replace)
    masks_meta = (await client.get("/api/blocks/variables_masks/meta")).json()
    assert masks_meta["import_xlsx_enabled"] is True
    assert [c["label"] for c in masks_meta["columns"]] == [
        "Разрядность",
        "Категория",
        "ABC",
        "Маска",
        "Тип",
        "Продажа",
        "Премиум",
    ]
    masks_rows = (await client.post("/api/blocks/variables_masks/rows", json={"limit": 5})).json()
    assert masks_rows["table_total"] == 13500
    assert masks_rows["rows"][0]["mask"] == "00000"
    assert masks_rows["rows"][0]["mask_type"] is None

    # Upsert partial XLSX into masks using renamed "Продажа" header (keeps remaining 13,499 rows intact)
    masks_xlsx = _make_xlsx_bytes(
        ["Разрядность", "Категория", "ABC", "Маска", "Тип", "Продажа", "Премиум"],
        [
            [5, "Городской", None, "00000", "Одинаковые цифры", "По запросу", 12000],
            [7, "Городской", "7495", "XYXYXYX", "Рифма Москва", 150000, 6000],
        ],
    )
    imp_masks = await client.post(
        "/api/blocks/variables_masks/import/xlsx",
        files={"file": ("masks.xlsx", masks_xlsx, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
        data={"mode": "upsert"},
    )
    assert imp_masks.status_code == 200
    assert imp_masks.json()["row_count"] == 13501

    check_mask = (
        await client.post(
            "/api/blocks/variables_masks/rows",
            json={"filters": {"mask": {"values": ["00000"]}}},
        )
    ).json()
    assert check_mask["rows"][0]["mask_type"] == "Одинаковые цифры"
    assert check_mask["rows"][0]["purchase_price"] == "По запросу"
    assert check_mask["rows"][0]["premium_price"] == 12000

    # 3. Verify initial 282 tariffs seed + renamed header "Направление" + export/import roundtrip (new & legacy alias)
    tariffs_meta = (await client.get("/api/blocks/variables_tariffs/meta")).json()
    assert [c["label"] for c in tariffs_meta["columns"]] == [
        "Направление",
        "Регион",
        "ABC",
        "Разрядность",
        "Нумерация",
        "Тип",
        "Цена",
    ]
    tariffs_rows = (await client.post("/api/blocks/variables_tariffs/rows", json={"limit": 5})).json()
    assert tariffs_rows["table_total"] == 282
    assert tariffs_rows["rows"][0]["direction"] == "Мобильные РФ"
    assert tariffs_rows["rows"][0]["price"] == 1.8

    exp_tariffs = await client.post("/api/blocks/variables_tariffs/export/xlsx", json={})
    assert exp_tariffs.status_code == 200
    assert int(exp_tariffs.headers["x-export-row-count"]) == 282

    # Re-import the exported XLSX (with "Направление" header) in replace mode (full round-trip!)
    reimp_tariffs = await client.post(
        "/api/blocks/variables_tariffs/import/xlsx",
        files={
            "file": (
                "tariffs.xlsx",
                exp_tariffs.content,
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            )
        },
        data={"mode": "replace"},
    )
    assert reimp_tariffs.status_code == 200
    assert reimp_tariffs.json()["row_count"] == 282

    # Legacy header alias "Направления" also continues to import cleanly
    legacy_tariffs_xlsx = _make_xlsx_bytes(
        ["Направления", "Регион", "ABC", "Разрядность", "Нумерация", "Тип", "Цена"],
        [["Тест-Направление", "РФ", "7999", "11", 7, "Мобильный", 2.5]],
    )
    legacy_imp = await client.post(
        "/api/blocks/variables_tariffs/import/xlsx",
        files={
            "file": (
                "legacy_tariffs.xlsx",
                legacy_tariffs_xlsx,
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            )
        },
        data={"mode": "append"},
    )
    assert legacy_imp.status_code == 200
    assert legacy_imp.json()["row_count"] == 283

    # 4. Verify Marking syncs ALL RTU terminal equipment (including disabled), highlights missing
    #    Mintsifry (critical) and disabled rows (dark), loads Поставщик strictly from «Описание»
    #    (excluded from Marking XLSX export & ignored on Marking XLSX import), and preserves
    #    manual marking/MAV fields across RTU syncs.
    from openpyxl import load_workbook

    marking_meta = (await client.get("/api/blocks/variables_marking/meta")).json()
    assert marking_meta["row_highlights"] == [
        {"column": "missing_mintsifry", "equals": "true", "tone": "critical"},
        {"column": "enabled", "equals": "false", "tone": "dark"},
    ]

    await replace_numbering_table(
        pool,
        [
            ("343", "0000001", "0000001", 1, "ООО ТестОп-ЕКБ", "Свердловская область", "0000000001", 3430000001, 3430000001, "ABC-3xx.csv"),
        ],
    )

    def _eq_row(eq_id: int, enabled: bool, name: str, desc: str | None, eq_type: int, ep: str | None):
        return (
            eq_id, enabled, name, desc, eq_type, "Оконечное оборудование" if eq_type == 6 else "Шлюз",
            ep, True, True, 1, "SIP", True, "external", None, None, None, None, None,
            None, None, None, 2, ep, "pw", None, None,
        )

    await load_rtu_equipment_into_db(
        pool,
        incoming_group_records=[],
        equipment_records=[
            _eq_row(1, True, "GW_1", "Шлюз оператор", 1, None),
            _eq_row(10, True, "T_1", "ООО Тест-1", 6, "73430000001"),
            _eq_row(11, False, "T_2", "ООО Альфа (откл)", 6, "73430000002"),
        ],
    )

    marking_rows = (await client.post("/api/blocks/variables_marking/rows", json={})).json()
    assert marking_rows["table_total"] == 2
    # Default sort is by phone_number ASC (not client ASC)
    assert [r["phone_number"] for r in marking_rows["rows"]] == ["73430000001", "73430000002"]
    by_num = {r["phone_number"]: r for r in marking_rows["rows"]}
    assert by_num["73430000001"]["client"] == "ООО Тест-1"
    assert by_num["73430000001"]["enabled"] is True
    assert by_num["73430000001"]["missing_mintsifry"] is False
    assert by_num["73430000002"]["client"] == "ООО Альфа (откл)"
    assert by_num["73430000002"]["enabled"] is False
    assert by_num["73430000002"]["missing_mintsifry"] is True

    # Set Поставщик through «Управление -> Описание» (single source of truth for supplier)
    desc_sup_xlsx = _make_xlsx_bytes(
        ["Номер", "Поставщик"],
        [["73430000001", "Поставщик Из Описания"]],
    )
    desc_imp = await client.post(
        "/api/blocks/management_description/import/xlsx",
        files={"file": ("desc_sup.xlsx", desc_sup_xlsx, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
        data={"mode": "merge"},
    )
    assert desc_imp.status_code == 200

    # Export XLSX from Marking must NOT contain "Поставщик", and must highlight editable headers
    exp_marking = await client.post("/api/blocks/variables_marking/export/xlsx", json={})
    assert exp_marking.status_code == 200
    wb_m = load_workbook(io.BytesIO(exp_marking.content), read_only=False, data_only=True)
    ws_m = wb_m[wb_m.sheetnames[0]]
    exp_marking_headers = list(next(ws_m.iter_rows(values_only=True)))
    marking_header_cells = [ws_m.cell(row=1, column=idx) for idx in range(1, 11)]
    wb_m.close()
    assert "Поставщик" not in exp_marking_headers
    assert exp_marking_headers == [
        "Клиент",
        "Номер",
        "Маркировка МТС",
        "Маркировка Мегафон",
        "Маркировка Билайн",
        "Маркировка Т2",
        "МАВ МТС",
        "МАВ Мегафон",
        "МАВ Билайн",
        "МАВ Т2",
    ]
    for cell in marking_header_cells[:2]:  # Клиент, Номер -> neutral
        assert cell.fill.fgColor.rgb == "FFF1F5F9"
    for cell in marking_header_cells[2:]:  # Маркировка *, МАВ * -> highlighted editable
        assert cell.fill.fgColor.rgb == "FFDCFCE7"
        assert cell.font.color.rgb == "FF14532D"

    # Import XLSX into Marking: "Поставщик" (even if present in a legacy file) and footer notes
    # in reference columns ("Клиент"/"Поставщик") are ignored!
    marking_xlsx = _make_xlsx_bytes(
        [
            "Клиент",
            "Поставщик",
            "Номер",
            "Маркировка МТС",
            "Маркировка Мегафон",
            "Маркировка Билайн",
            "Маркировка Т2",
            "МАВ МТС",
            "МАВ Мегафон",
            "МАВ Билайн",
            "МАВ Т2",
        ],
        [
            ["Игнорируется", "Посторонний Поставщик", "73430000001", "Тест Бренд", "Альфа", "Альфа-Б", "Альфа Т2", "Да", "Нет", "Ок", "Коммент"],
            ["Несуществующий", "Другой", "79000009999", "Призрак", None, None, None, None, None, None, None],
            ["Итоговая строка", "Примечание", None, None, None, None, None, None, None, None, None],
        ],
    )
    imp_marking = await client.post(
        "/api/blocks/variables_marking/import/xlsx",
        files={"file": ("marking.xlsx", marking_xlsx, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
    )
    assert imp_marking.status_code == 200
    imp_data = imp_marking.json()
    assert imp_data["updated"] == 1
    assert imp_data["skipped"] == 1
    assert imp_data["row_count"] == 2

    # Now RTU updates: 73430000001 gets renamed client, 73430000002 is deleted from RTU, 73430000003 is added
    await load_rtu_equipment_into_db(
        pool,
        incoming_group_records=[],
        equipment_records=[
            _eq_row(10, True, "T_1", "ООО Альфа Новое", 6, "73430000001"),
            _eq_row(12, True, "T_3", "ООО Гамма", 6, "73430000003"),
        ],
    )
    stats = await sync_marking_from_rtu(pool, force_prune_on_empty=True)
    assert stats["total"] == 2

    marking_after = (await client.post("/api/blocks/variables_marking/rows", json={})).json()
    by_num_after = {r["phone_number"]: r for r in marking_after["rows"]}
    assert set(by_num_after.keys()) == {"73430000001", "73430000003"}
    # Client updated from RTU, supplier kept from Описание (ignoring Marking XLSX), manual marking/MAV preserved!
    assert by_num_after["73430000001"]["client"] == "ООО Альфа Новое"
    assert by_num_after["73430000001"]["supplier"] == "Поставщик Из Описания"
    assert by_num_after["73430000001"]["marking_mts"] == "Тест Бренд"
    assert by_num_after["73430000001"]["mav_t2"] == "Коммент"
    assert by_num_after["73430000001"]["missing_mintsifry"] is False
    assert by_num_after["73430000003"]["missing_mintsifry"] is True
    # Removed number 73430000002 is gone
    assert "73430000002" not in by_num_after

    # Partial upsert of masks (only Тип column present) MUST preserve existing Продажа and Премиум!
    partial_masks_xlsx = _make_xlsx_bytes(
        ["Разрядность", "Категория", "ABC", "Маска", "Тип"],
        [
            [5, "Городской", None, "00000", "Обновлённый тип"],
        ],
    )
    imp_partial = await client.post(
        "/api/blocks/variables_masks/import/xlsx",
        files={
            "file": (
                "masks_partial.xlsx",
                partial_masks_xlsx,
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            )
        },
        data={"mode": "upsert"},
    )
    assert imp_partial.status_code == 200
    check_partial = (
        await client.post(
            "/api/blocks/variables_masks/rows",
            json={"filters": {"mask": {"values": ["00000"]}}},
        )
    ).json()
    assert check_partial["rows"][0]["mask_type"] == "Обновлённый тип"
    assert check_partial["rows"][0]["purchase_price"] == "По запросу"
    assert check_partial["rows"][0]["premium_price"] == 12000

    # Reject non-XLSX upload cleanly with HTTP 400
    bad_upload = await client.post(
        "/api/blocks/variables_tariffs/import/xlsx",
        files={"file": ("not_excel.txt", b"hello", "text/plain")},
    )
    assert bad_upload.status_code == 400


def test_xlsx_zip_bomb_and_non_finite_guards() -> None:
    import zipfile

    from app.core.xlsx_import import (
        MAX_XLSX_ZIP_ENTRIES,
        XlsxImportError,
        clean_xlsx_decimal,
        clean_xlsx_int,
        parse_xlsx_table,
    )

    # Too many ZIP entries rejected before openpyxl loads workbook
    many_buf = io.BytesIO()
    with zipfile.ZipFile(many_buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for i in range(MAX_XLSX_ZIP_ENTRIES + 5):
            zf.writestr(f"entry_{i}.xml", b"<x/>")
    with pytest.raises(XlsxImportError, match="слишком много файлов"):
        parse_xlsx_table(many_buf.getvalue(), required_columns=("A",))

    # Non-finite float/Decimal rejected cleanly
    with pytest.raises(XlsxImportError):
        clean_xlsx_decimal(float("nan"), field_label="Цена", row_num=2)
    with pytest.raises(XlsxImportError):
        clean_xlsx_decimal(float("inf"), field_label="Цена", row_num=2)
    with pytest.raises(XlsxImportError):
        clean_xlsx_int(float("inf"), field_label="Премиум", row_num=2)


def test_oprs_networks_xlsx_parser_and_dadata_extractor() -> None:
    from app.core.xlsx_import import XlsxImportError
    from blocks.variables.oprs_networks_service import (
        extract_dadata_short_name,
        parse_oprs_networks_xlsx_rows,
    )

    # Reads strictly Сеть & ИНН, ignores Оператор связи & extra columns, supports multiple rows per network
    good_xlsx = _make_xlsx_bytes(
        ["Сеть", "ИНН", "Оператор связи", "Лишний столбец"],
        [
            ["Сеть Альфа", "0000000001", "Ручной текст который игнорируется", "foo"],
            ["Сеть Альфа", "0000000002", None, "bar"],
            ["Сеть Бета", "0000 0000 0003", "Тоже игнорируется", None],
            [None, None, "Только мусор в игнорируемом столбце", None],
        ],
    )
    rows = parse_oprs_networks_xlsx_rows(good_xlsx)
    assert rows == [
        ("Сеть Альфа", "0000000001"),
        ("Сеть Альфа", "0000000002"),
        ("Сеть Бета", "000000000003"),
    ]

    # Missing required column rejected
    missing_col_xlsx = _make_xlsx_bytes(["Сеть"], [["Сеть Альфа"]])
    with pytest.raises(XlsxImportError, match="ИНН"):
        parse_oprs_networks_xlsx_rows(missing_col_xlsx)

    # Blank Сеть or blank ИНН rejected
    blank_inn_xlsx = _make_xlsx_bytes(["Сеть", "ИНН"], [["Сеть Альфа", None]])
    with pytest.raises(XlsxImportError, match="ИНН"):
        parse_oprs_networks_xlsx_rows(blank_inn_xlsx)

    blank_net_xlsx = _make_xlsx_bytes(["Сеть", "ИНН"], [[None, "0000000001"]])
    with pytest.raises(XlsxImportError, match="Сеть"):
        parse_oprs_networks_xlsx_rows(blank_net_xlsx)

    # 9-digit INN (e.g. Excel stripped leading zero) gets helpful leading-zero hint
    lost_zero_xlsx = _make_xlsx_bytes(["Сеть", "ИНН"], [["Сеть Альфа", 123456789]])
    with pytest.raises(XlsxImportError, match="ведущий ноль"):
        parse_oprs_networks_xlsx_rows(lost_zero_xlsx)

    # Extractor prefers ACTIVE + MAIN short_with_opf
    legal_payload = {
        "suggestions": [
            {
                "value": 'ООО "СТАРОЕ"',
                "data": {
                    "branch_type": "MAIN",
                    "state": {"status": "LIQUIDATED"},
                    "name": {"short_with_opf": 'ООО "СТАРОЕ"'},
                },
            },
            {
                "value": 'ФИЛИАЛ ПАО "ТЕСТ"',
                "data": {
                    "branch_type": "BRANCH",
                    "state": {"status": "ACTIVE"},
                    "name": {"short_with_opf": 'ФИЛИАЛ ПАО "ТЕСТ"'},
                },
            },
            {
                "value": 'ПАО "ТЕСТ"',
                "data": {
                    "branch_type": "MAIN",
                    "state": {"status": "ACTIVE"},
                    "name": {
                        "short_with_opf": 'ПАО "ТЕСТ"',
                        "full_with_opf": 'ПУБЛИЧНОЕ АКЦИОНЕРНОЕ ОБЩЕСТВО "ТЕСТ"',
                    },
                },
            },
        ]
    }
    assert extract_dadata_short_name(legal_payload) == 'ПАО "ТЕСТ"'

    # Extractor falls back to value for ИП when short_with_opf is null
    ip_payload = {
        "suggestions": [
            {
                "value": "ИП Тестов Тест Тестович",
                "data": {
                    "type": "INDIVIDUAL",
                    "branch_type": "MAIN",
                    "state": {"status": "ACTIVE"},
                    "name": {"short_with_opf": None, "full_with_opf": None},
                },
            }
        ]
    }
    assert extract_dadata_short_name(ip_payload) == "ИП Тестов Тест Тестович"
    assert extract_dadata_short_name({"suggestions": []}) is None


@pytest.mark.asyncio
async def test_oprs_networks_dadata_lookup_unit() -> None:
    import json

    import httpx

    from app.core.xlsx_import import XlsxImportError
    from blocks.variables.oprs_networks_service import (
        DADATA_NOT_FOUND_LABEL,
        lookup_operators_by_inns_dadata,
    )

    calls: list[dict[str, Any]] = []
    retry_once = {"done": False}

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers.get("authorization") == "Token valid-test-token"
        payload = json.loads(request.content.decode("utf-8"))
        calls.append(payload)
        q = payload["query"]
        if q == "0000000001":
            if not retry_once["done"]:
                retry_once["done"] = True
                return httpx.Response(429, json={"detail": "rate limit"})
            assert payload.get("branch_type") == "MAIN"
            return httpx.Response(
                200,
                json={
                    "suggestions": [
                        {
                            "value": 'ООО "ПЕРВЫЙ ОПЕРАТОР"',
                            "data": {
                                "branch_type": "MAIN",
                                "state": {"status": "ACTIVE"},
                                "name": {"short_with_opf": 'ООО "ПЕРВЫЙ ОПЕРАТОР"'},
                            },
                        }
                    ]
                },
            )
        if q == "000000000002":
            assert "branch_type" not in payload
            return httpx.Response(
                200,
                json={
                    "suggestions": [
                        {
                            "value": "ИП Пример Примерович",
                            "data": {
                                "branch_type": "MAIN",
                                "state": {"status": "ACTIVE"},
                                "name": {"short_with_opf": None},
                            },
                        }
                    ]
                },
            )
        return httpx.Response(200, json={"suggestions": []})

    result = await lookup_operators_by_inns_dadata(
        ["0000000001", "0000000001", "000000000002", "0000000099"],
        "valid-test-token",
        transport=httpx.MockTransport(handler),
    )
    assert result == {
        "0000000001": 'ООО "ПЕРВЫЙ ОПЕРАТОР"',
        "000000000002": "ИП Пример Примерович",
        "0000000099": DADATA_NOT_FOUND_LABEL,
    }
    # 3 unique INNs + 1 retry on 429 = 4 requests (duplicate 0000000001 was deduplicated)
    assert len(calls) == 4

    with pytest.raises(XlsxImportError, match="Не задан API-ключ DaData"):
        await lookup_operators_by_inns_dadata(["0000000001"], "")

    with pytest.raises(XlsxImportError, match="HTTP 401"):
        await lookup_operators_by_inns_dadata(
            ["0000000001"],
            "bad-token",
            transport=httpx.MockTransport(lambda _req: httpx.Response(401, json={})),
        )


@pytest.mark.asyncio
async def test_oprs_networks_xlsx_import_export_roundtrip(
    variables_client,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import json

    import httpx
    from openpyxl import load_workbook

    from app.core.secrets_crypto import encrypt_secret
    from app.core.xlsx_export import XLSX_EDITABLE_HEADER_BG_COLOR, XLSX_HEADER_BG_COLOR
    from blocks.variables import oprs_networks_service
    from blocks.variables.oprs_networks_service import DADATA_NOT_FOUND_LABEL

    client, app = variables_client
    pool = app.state.db.require_pool()

    # Clear DaData key & OPRS table first
    async with pool.acquire() as conn:
        await conn.execute("DELETE FROM block_variables.oprs_networks")
        await conn.execute(
            """
            DELETE FROM core.block_group_settings
            WHERE group_id = 'directories' AND setting_key = 'dadata_api_key'
            """
        )

    # 1. Verify metadata
    meta_resp = await client.get("/api/blocks/variables_oprs_networks/meta")
    assert meta_resp.status_code == 200
    meta = meta_resp.json()
    assert meta["title"] == "Сети ОПРС"
    assert meta["export_xlsx_enabled"] is True
    assert meta["import_xlsx_enabled"] is True
    assert [c["label"] for c in meta["columns"]] == ["Сеть", "ИНН", "Оператор связи"]
    assert meta["columns"][1]["link_template"] == "https://dadata.ru/find/party/{value}/"
    assert meta["row_highlights"] == [
        {"column": "network", "equals": "Билайн", "tone": "warning", "case_insensitive": True},
        {"column": "network", "equals": "МТС", "tone": "danger", "case_insensitive": True},
        {"column": "network", "equals": "Мегафон", "tone": "success", "case_insensitive": True},
        {"column": "network", "equals": "Т2", "tone": "neutral", "case_insensitive": True},
        {"column": "network", "equals": "T2", "tone": "neutral", "case_insensitive": True},
    ]

    # 2. Import fails cleanly with HTTP 400 when DaData API key is not configured
    sample_xlsx = _make_xlsx_bytes(
        ["Сеть", "ИНН", "Оператор связи"],
        [
            ["Сеть-А", "0100000001", "Поддельный оператор из Excel"],
            ["Сеть-А", "0100000002", "Ещё один поддельный"],
            ["Сеть-Б", "0100000001", "Повтор ИНН в другой сети"],
            ["Сеть-В", "0100000099", "Несуществующий ИНН"],
        ],
    )
    no_key_resp = await client.post(
        "/api/blocks/variables_oprs_networks/import/xlsx",
        files={
            "file": (
                "oprs.xlsx",
                sample_xlsx,
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            )
        },
        data={"mode": "replace"},
    )
    assert no_key_resp.status_code == 400
    assert "DaData" in no_key_resp.json()["detail"]

    # 3. Configure DaData API key in directories settings & mock DaData HTTP transport
    async with pool.acquire() as conn:
        await conn.execute(
            """
            INSERT INTO core.block_group_settings (group_id, setting_key, value, is_secret)
            VALUES ('directories', 'dadata_api_key', $1, TRUE)
            ON CONFLICT (group_id, setting_key) DO UPDATE
            SET value = EXCLUDED.value, is_secret = TRUE
            """,
            encrypt_secret("test-dadata-token-123"),
        )

    dadata_queries: list[str] = []

    def mock_dadata(request: httpx.Request) -> httpx.Response:
        assert request.headers.get("authorization") == "Token test-dadata-token-123"
        q = json.loads(request.content.decode("utf-8"))["query"]
        dadata_queries.append(q)
        mapping = {
            "0100000001": 'ПАО "ТЕСТ ТЕЛЕКОМ"',
            "0100000002": 'ООО "ВТОРОЙ ОПЕРАТОР"',
            "010000000003": "ИП Тестовый Оператор",
        }
        if q in mapping:
            return httpx.Response(
                200,
                json={
                    "suggestions": [
                        {
                            "value": mapping[q],
                            "data": {
                                "branch_type": "MAIN",
                                "state": {"status": "ACTIVE"},
                                "name": {
                                    "short_with_opf": mapping[q] if len(q) == 10 else None
                                },
                            },
                        }
                    ]
                },
            )
        return httpx.Response(200, json={"suggestions": []})

    monkeypatch.setattr(
        oprs_networks_service,
        "_default_dadata_transport",
        lambda: httpx.MockTransport(mock_dadata),
    )

    # 4. Import in replace mode: ignores manual Оператор связи, fills from DaData, marks missing
    imp_replace = await client.post(
        "/api/blocks/variables_oprs_networks/import/xlsx",
        files={
            "file": (
                "oprs.xlsx",
                sample_xlsx,
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            )
        },
        data={"mode": "replace"},
    )
    assert imp_replace.status_code == 200, imp_replace.text
    imp_body = imp_replace.json()
    assert imp_body["row_count"] == 4
    assert imp_body["unique_inns"] == 3
    assert imp_body["not_found_inns"] == ["0100000099"]
    assert "не найдено в DaData: 1" in imp_body["summary"]
    assert len(dadata_queries) == 3  # 0100000001 queried only once across 2 rows

    rows_after_replace = (
        await client.post("/api/blocks/variables_oprs_networks/rows", json={"limit": 20})
    ).json()["rows"]
    assert [(r["network"], r["inn"], r["operator"]) for r in rows_after_replace] == [
        ("Сеть-А", "0100000001", 'ПАО "ТЕСТ ТЕЛЕКОМ"'),
        ("Сеть-А", "0100000002", 'ООО "ВТОРОЙ ОПЕРАТОР"'),
        ("Сеть-Б", "0100000001", 'ПАО "ТЕСТ ТЕЛЕКОМ"'),
        ("Сеть-В", "0100000099", DADATA_NOT_FOUND_LABEL),
    ]

    # 5. Append mode adds another INN (12-digit ИП) to existing network without deleting rows
    append_xlsx = _make_xlsx_bytes(
        ["Сеть", "ИНН"],
        [["Сеть-А", "010000000003"]],
    )
    imp_append = await client.post(
        "/api/blocks/variables_oprs_networks/import/xlsx",
        files={
            "file": (
                "oprs_append.xlsx",
                append_xlsx,
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            )
        },
        data={"mode": "append"},
    )
    assert imp_append.status_code == 200
    assert imp_append.json()["row_count"] == 5

    # Global search works by operator name as well as network & INN
    search_res = (
        await client.post(
            "/api/blocks/variables_oprs_networks/rows",
            json={"global_search": "Тестовый"},
        )
    ).json()
    assert search_res["filtered_total"] == 1
    assert search_res["table_total"] == 5
    assert search_res["rows"][0]["inn"] == "010000000003"
    assert search_res["rows"][0]["operator"] == "ИП Тестовый Оператор"

    # 6. Export XLSX highlights Сеть & ИНН headers green, keeps Оператор связи gray, preserves leading-zero INN text & link
    exp_resp = await client.post("/api/blocks/variables_oprs_networks/export/xlsx", json={})
    assert exp_resp.status_code == 200
    wb = load_workbook(io.BytesIO(exp_resp.content))
    try:
        ws = wb[wb.sheetnames[0]]
        headers = [ws.cell(1, c).value for c in range(1, 4)]
        assert headers == ["Сеть", "ИНН", "Оператор связи"]

        editable_rgb = XLSX_EDITABLE_HEADER_BG_COLOR.lstrip("#").upper()
        default_rgb = XLSX_HEADER_BG_COLOR.lstrip("#").upper()
        assert (ws.cell(1, 1).fill.fgColor.rgb or "").upper().endswith(editable_rgb)
        assert (ws.cell(1, 2).fill.fgColor.rgb or "").upper().endswith(editable_rgb)
        assert (ws.cell(1, 3).fill.fgColor.rgb or "").upper().endswith(default_rgb)

        inn_cell = ws.cell(2, 2)
        assert inn_cell.value == "0100000001"
        assert inn_cell.hyperlink is not None
        assert inn_cell.hyperlink.target == "https://dadata.ru/find/party/0100000001/"
    finally:
        wb.close()
