from __future__ import annotations

import io
from typing import Any

import httpx
import pytest
import pytest_asyncio
import xlsxwriter
from httpx import ASGITransport, AsyncClient
from lxml import etree

from app.main import create_app
from blocks.directories.numbering_collector import replace_numbering_table
from blocks.management.rtu_actions_block import MANAGEMENT_RTU_ACTIONS_BLOCK
from blocks.management.rtu_descriptions_block import MANAGEMENT_DESCRIPTION_BLOCK
from blocks.management.rtu_descriptions_service import (
    ITOOLABS_ENABLED_LABEL,
    MANUAL_SOURCE_LABEL,
    extract_full_number_from_xlsx_row,
    rebuild_rtu_descriptions_and_notify,
)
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
from blocks.management.rtu_toggle_service import toggle_rtu_terminal_equipment_status
from blocks.rtu.client import (
    RtuMttConfig,
    RtuReadOnlyViolation,
    _AllowedEquipmentEnableUpdate,
    _EquipmentEnableOnlySoapGuardPlugin,
    _RtuEquipmentToggleSoapClient,
    _prepare_soap_filter,
    agg_filter,
    cond_filter,
    set_rtu_terminal_equipment_enabled,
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
            saved_desc_manual = await conn.fetch("SELECT * FROM block_management.rtu_description_manual")
            saved_desc = await conn.fetch("SELECT * FROM block_management.rtu_descriptions")
            saved_actions = await conn.fetch("SELECT * FROM block_management.rtu_actions ORDER BY id ASC")
            saved_regs = await conn.fetch("SELECT * FROM block_rtu.registrations")
            saved_purchased = await conn.fetch("SELECT * FROM block_numbering.purchased_numbers")
            saved_itoolabs_numbers = await conn.fetch("SELECT * FROM block_itoolabs.numbers")
            saved_rtu_settings = await conn.fetch(
                "SELECT group_id, setting_key, value, is_secret FROM core.block_group_settings WHERE group_id = 'rtu'"
            )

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

                        await conn.execute("TRUNCATE TABLE block_management.rtu_actions RESTART IDENTITY")
                        if saved_actions:
                            cols = [c for c in saved_actions[0].keys() if c != "id"]
                            await conn.copy_records_to_table(
                                "rtu_actions",
                                schema_name="block_management",
                                records=[tuple(r[c] for c in cols) for r in saved_actions],
                                columns=cols,
                            )

                        await conn.execute("DELETE FROM block_rtu.registrations")
                        if saved_regs:
                            cols = list(saved_regs[0].keys())
                            await conn.copy_records_to_table(
                                "registrations",
                                schema_name="block_rtu",
                                records=[tuple(r[c] for c in cols) for r in saved_regs],
                                columns=cols,
                            )

                        await conn.execute("DELETE FROM block_numbering.purchased_numbers")
                        if saved_purchased:
                            cols = list(saved_purchased[0].keys())
                            await conn.copy_records_to_table(
                                "purchased_numbers",
                                schema_name="block_numbering",
                                records=[tuple(r[c] for c in cols) for r in saved_purchased],
                                columns=cols,
                            )

                        await conn.execute("DELETE FROM block_itoolabs.numbers")
                        if saved_itoolabs_numbers:
                            cols = list(saved_itoolabs_numbers[0].keys())
                            await conn.copy_records_to_table(
                                "numbers",
                                schema_name="block_itoolabs",
                                records=[tuple(r[c] for c in cols) for r in saved_itoolabs_numbers],
                                columns=cols,
                            )

                        await conn.execute("DELETE FROM core.block_group_settings WHERE group_id = 'rtu'")
                        for r in saved_rtu_settings:
                            await conn.execute(
                                """
                                INSERT INTO core.block_group_settings (group_id, setting_key, value, is_secret)
                                VALUES ($1, $2, $3, $4)
                                """,
                                r["group_id"],
                                r["setting_key"],
                                r["value"],
                                r["is_secret"],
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
    assert cols_by_key["status"]["cell_action"] == "toggle_rtu_status"
    assert meta["toolbar_controls"] == [
        {
            "id": "inactive_only",
            "kind": "checkbox_toggle",
            "label": "Неактивные",
            "placeholder": None,
            "tone": "default",
            "is_scope": False,
        }
    ]
    assert meta["row_highlights"] == [
        {"column": "operator", "equals": MISSING_MINTSIFRY_LABEL, "tone": "critical"},
        {"column": "geography", "equals": MISSING_MINTSIFRY_LABEL, "tone": "critical"},
        {"column": "status", "equals": "Неактивно", "tone": "dark"},
    ]

    # Verify new "Описание" and "Действия" sections are registered in exact order under Управление
    blocks_list = (await client.get("/api/blocks")).json()["blocks"]
    mgmt_blocks = [b for b in blocks_list if b["group_id"] == "management"]
    assert [(b["id"], b["title"], b["order"]) for b in mgmt_blocks] == [
        ("management_rtu_numbers", "Номера РТУ", 10),
        ("management_description", "Описание", 15),
        ("management_rtu_actions", "Действия", 20),
    ]

    assert MANAGEMENT_DESCRIPTION_BLOCK.group_id == "management"
    desc_meta = (await client.get("/api/blocks/management_description/meta")).json()
    assert desc_meta["title"] == "Описание"
    assert desc_meta["group"] == "Управление"
    assert desc_meta["order"] == 15
    assert desc_meta["export_xlsx_enabled"] is True
    assert desc_meta["import_xlsx_enabled"] is True
    assert [c["label"] for c in desc_meta["columns"]] == [
        "Категория",
        "Поставщик",
        "Источник",
        "Город",
        "Регион",
        "ABC",
        "Номер",
        "Клиент",
        "Канальность",
        "Оператор связи",
        "География",
        "Название",
        "iTooLabs",
    ]
    assert desc_meta["columns"][-1]["key"] == "itoolabs"
    assert desc_meta["columns"][-1]["type"] == "enum"
    assert desc_meta["columns"][-1]["align"] == "left"
    assert desc_meta["row_highlights"] == [
        {"column": "operator", "equals": MISSING_MINTSIFRY_LABEL, "tone": "critical"},
        {"column": "geography", "equals": MISSING_MINTSIFRY_LABEL, "tone": "critical"},
        {"column": "status", "equals": "Неактивно", "tone": "dark"},
    ]

    assert MANAGEMENT_RTU_ACTIONS_BLOCK.group_id == "management"
    actions_meta = (await client.get("/api/blocks/management_rtu_actions/meta")).json()
    assert actions_meta["title"] == "Действия"
    assert actions_meta["group"] == "Управление"
    assert actions_meta["order"] == 20
    assert actions_meta["default_sort"] == {"column": "created_at", "direction": "desc"}

    # Verify bold key-column formats across all configured sections
    expected_bold: list[tuple[str, str | None, tuple[str, ...]]] = [
        ("management_rtu_numbers", None, ("abc", "local_number")),
        ("management_description", None, ("abc", "local_number")),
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

    # 6b. Verify toolbar checkbox "Неактивные" badge count and custom_filters filtering
    expected_inactive_keys = {r["sort_key"] for r in rows if r["status"] == "Неактивно"}
    assert len(expected_inactive_keys) > 0
    assert resp["toolbar_badges"] == {"inactive_only": len(expected_inactive_keys)}

    inactive_only_resp = (
        await client.post(
            "/api/blocks/management_rtu_numbers/rows",
            json={"custom_filters": {"inactive_only": "1"}},
        )
    ).json()
    assert inactive_only_resp["filtered_total"] == len(expected_inactive_keys)
    assert inactive_only_resp["table_total"] == 8
    assert inactive_only_resp["toolbar_badges"] == {"inactive_only": len(expected_inactive_keys)}
    assert {r["sort_key"] for r in inactive_only_resp["rows"]} == expected_inactive_keys
    assert all(r["status"] == "Неактивно" for r in inactive_only_resp["rows"])

    # 7. Verify XLSX export works and rows include extra equipment_id & full_number metadata
    assert all(isinstance(r.get("equipment_id"), int) and isinstance(r.get("full_number"), str) for r in rows)
    exp = await client.post("/api/blocks/management_rtu_numbers/export/xlsx", json={})
    assert exp.status_code == 200
    assert int(exp.headers["x-export-row-count"]) == 8


MOCK_RTU_TOGGLE_WSDL_V2 = b"""<?xml version="1.0" encoding="UTF-8"?>
<definitions name="RtuApiV2"
    targetNamespace="http://satel.org/voip/service/soap"
    xmlns:tns="http://satel.org/voip/service/soap"
    xmlns:soap="http://schemas.xmlsoap.org/wsdl/soap/"
    xmlns:s="http://www.w3.org/2001/XMLSchema"
    xmlns="http://schemas.xmlsoap.org/wsdl/">
  <types>
    <s:schema targetNamespace="http://satel.org/voip/service/soap">
      <s:complexType name="object_descriptor">
        <s:sequence>
          <s:element name="object_id" type="s:string" minOccurs="0"/>
          <s:element name="title" type="s:string" minOccurs="0"/>
          <s:element name="path" type="s:string" minOccurs="0"/>
          <s:element name="type" type="s:string" minOccurs="0"/>
        </s:sequence>
      </s:complexType>
      <s:complexType name="object_list">
        <s:sequence>
          <s:element name="item" type="tns:object_descriptor" minOccurs="0" maxOccurs="unbounded"/>
        </s:sequence>
      </s:complexType>
      <s:complexType name="column">
        <s:all>
          <s:element name="name" type="s:string"/>
          <s:element name="value" type="s:string"/>
        </s:all>
      </s:complexType>
      <s:complexType name="row">
        <s:sequence>
          <s:element name="item" type="tns:column" maxOccurs="unbounded"/>
        </s:sequence>
      </s:complexType>
      <s:complexType name="rowset">
        <s:sequence>
          <s:element name="item" type="tns:row" maxOccurs="unbounded"/>
        </s:sequence>
      </s:complexType>
      <s:complexType name="filter_childs_arr">
        <s:sequence>
          <s:element name="item" type="tns:filter" maxOccurs="unbounded"/>
        </s:sequence>
      </s:complexType>
      <s:complexType name="filter">
        <s:all>
          <s:element name="type" type="s:string"/>
          <s:element name="column" type="s:string" nillable="true"/>
          <s:element name="operator" type="s:string" nillable="true"/>
          <s:element name="value" type="s:string" nillable="true"/>
          <s:element name="childs" type="tns:filter_childs_arr" nillable="true"/>
        </s:all>
      </s:complexType>
    </s:schema>
  </types>

  <message name="getObjectsRequest">
    <part name="p_types" type="s:anyType"/>
    <part name="p_parent_id" type="s:string"/>
  </message>
  <message name="getObjectsResponse">
    <part name="return" type="tns:object_list"/>
  </message>

  <message name="selectRowsetRequest">
    <part name="p_table_hi" type="s:string"/>
    <part name="p_filter" type="tns:filter"/>
    <part name="p_sort" type="s:anyType"/>
    <part name="p_limit" type="s:int"/>
    <part name="p_offset" type="s:int"/>
    <part name="p_columns" type="s:anyType"/>
  </message>
  <message name="selectRowsetResponse">
    <part name="return" type="tns:rowset"/>
  </message>

  <message name="updateRowsetRequest">
    <part name="p_table_hi" type="s:string"/>
    <part name="p_rowset" type="tns:rowset"/>
    <part name="p_filter" type="tns:filter"/>
  </message>
  <message name="updateRowsetResponse">
    <part name="result" type="s:integer"/>
  </message>

  <message name="deleteRowsetRequest">
    <part name="p_table_hi" type="s:string"/>
    <part name="p_filter" type="tns:filter"/>
  </message>
  <message name="deleteRowsetResponse">
    <part name="result" type="s:integer"/>
  </message>

  <portType name="RtuPortType">
    <operation name="getObjects">
      <input message="tns:getObjectsRequest"/>
      <output message="tns:getObjectsResponse"/>
    </operation>
    <operation name="selectRowset">
      <input message="tns:selectRowsetRequest"/>
      <output message="tns:selectRowsetResponse"/>
    </operation>
    <operation name="updateRowset">
      <input message="tns:updateRowsetRequest"/>
      <output message="tns:updateRowsetResponse"/>
    </operation>
    <operation name="deleteRowset">
      <input message="tns:deleteRowsetRequest"/>
      <output message="tns:deleteRowsetResponse"/>
    </operation>
  </portType>

  <binding name="RtuBinding" type="tns:RtuPortType">
    <soap:binding style="rpc" transport="http://schemas.xmlsoap.org/soap/http"/>
    <operation name="getObjects">
      <soap:operation soapAction=""/>
      <input><soap:body use="encoded" encodingStyle="http://schemas.xmlsoap.org/soap/encoding/" namespace="http://satel.org/soap"/></input>
      <output><soap:body use="encoded" encodingStyle="http://schemas.xmlsoap.org/soap/encoding/" namespace="http://satel.org/soap"/></output>
    </operation>
    <operation name="selectRowset">
      <soap:operation soapAction=""/>
      <input><soap:body use="encoded" encodingStyle="http://schemas.xmlsoap.org/soap/encoding/" namespace="http://satel.org/soap"/></input>
      <output><soap:body use="encoded" encodingStyle="http://schemas.xmlsoap.org/soap/encoding/" namespace="http://satel.org/soap"/></output>
    </operation>
    <operation name="updateRowset">
      <soap:operation soapAction=""/>
      <input><soap:body use="encoded" encodingStyle="http://schemas.xmlsoap.org/soap/encoding/" namespace="http://satel.org/soap"/></input>
      <output><soap:body use="encoded" encodingStyle="http://schemas.xmlsoap.org/soap/encoding/" namespace="http://satel.org/soap"/></output>
    </operation>
    <operation name="deleteRowset">
      <soap:operation soapAction=""/>
      <input><soap:body use="encoded" encodingStyle="http://schemas.xmlsoap.org/soap/encoding/" namespace="http://satel.org/soap"/></input>
      <output><soap:body use="encoded" encodingStyle="http://schemas.xmlsoap.org/soap/encoding/" namespace="http://satel.org/soap"/></output>
    </operation>
  </binding>

  <service name="RtuService">
    <port name="RtuPort" binding="tns:RtuBinding">
      <soap:address location="https://rtu.local:8445/service/service.php?soap_v2"/>
    </port>
  </service>
</definitions>
"""


def _soap_resp(body_xml: str) -> bytes:
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<SOAP-ENV:Envelope xmlns:SOAP-ENV="http://schemas.xmlsoap.org/soap/envelope/" '
        'xmlns:ns1="http://satel.org/voip/service/soap">'
        f"<SOAP-ENV:Body>{body_xml}</SOAP-ENV:Body>"
        "</SOAP-ENV:Envelope>"
    ).encode("utf-8")


@pytest.mark.asyncio
async def test_rtu_equipment_enable_xml_guard_strictly_blocks_deletes_and_unauthorized_updates() -> None:
    cfg = RtuMttConfig(
        api_url="https://rtu.local:8445",
        wsdl_url="https://rtu.local:8445/service/?wsdl_v2",
        login="test_user",
        password="test_password",
        verify_ssl=True,
    )
    called_ops: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, content=MOCK_RTU_TOGGLE_WSDL_V2)
        root = etree.fromstring(request.content)
        body = root.find("{http://schemas.xmlsoap.org/soap/envelope/}Body")
        assert body is not None and len(body) > 0
        called_ops.append(etree.QName(body[0]).localname)
        return httpx.Response(200, content=_soap_resp("<ns1:updateRowsetResponse><result>1</result></ns1:updateRowsetResponse>"))

    transport = httpx.MockTransport(handler)

    async with _RtuEquipmentToggleSoapClient(cfg, transport=transport) as client:
        service = client._require_soap_service()

        # 1. deleteRowset is unconditionally blocked even inside the toggle client
        with pytest.raises(RtuReadOnlyViolation):
            await service.deleteRowset("02.2201.01", _prepare_soap_filter(cond_filter("gateway_id", "=", "11")))

        # 2. Unarmed updateRowset is blocked
        valid_filter = _prepare_soap_filter(
            agg_filter(
                "and",
                [
                    cond_filter("gateway_id", "=", "11"),
                    cond_filter("equipment_type", "=", "6"),
                    cond_filter("endpoint_number", "=", "73832003444"),
                ],
            )
        )
        with pytest.raises(RtuReadOnlyViolation):
            await service.updateRowset(
                "02.2201.01",
                {"item": [{"item": [{"name": "enable", "value": "0"}]}]},
                valid_filter,
            )

        # 3. Armed for specific row, but attempting extra column (description) is blocked at XML egress
        client._toggle_guard.arm(
            _AllowedEquipmentEnableUpdate(
                table_hi="02.2201.01",
                equipment_id=11,
                endpoint_number="73832003444",
                target_value="0",
            )
        )
        try:
            with pytest.raises(RtuReadOnlyViolation):
                await service.updateRowset(
                    "02.2201.01",
                    {
                        "item": [
                            {
                                "item": [
                                    {"name": "enable", "value": "0"},
                                    {"name": "description", "value": "HACKED"},
                                ]
                            }
                        ]
                    },
                    valid_filter,
                )

            # 4. Wrong table is blocked
            with pytest.raises(RtuReadOnlyViolation):
                await service.updateRowset(
                    "99.9999.99",
                    {"item": [{"item": [{"name": "enable", "value": "0"}]}]},
                    valid_filter,
                )

            # 5. Incomplete filter (missing equipment_type=6) is blocked
            with pytest.raises(RtuReadOnlyViolation):
                await service.updateRowset(
                    "02.2201.01",
                    {"item": [{"item": [{"name": "enable", "value": "0"}]}]},
                    _prepare_soap_filter(
                        agg_filter(
                            "and",
                            [
                                cond_filter("gateway_id", "=", "11"),
                                cond_filter("endpoint_number", "=", "73832003444"),
                            ],
                        )
                    ),
                )
        finally:
            client._toggle_guard.disarm()

    assert called_ops == []


@pytest.mark.asyncio
async def test_management_rtu_status_toggle_end_to_end_verification_cascade_and_actions_log(
    management_client,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, app = management_client
    pool = app.state.db.require_pool()

    # Configure synthetic RTU settings in DB
    async with pool.acquire() as conn:
        await conn.execute("DELETE FROM core.block_group_settings WHERE group_id = 'rtu'")
        for k, v, is_sec in (
            ("rtu_api_url", "https://rtu.local:8445", False),
            ("rtu_api_login", "test_rtu_user", False),
            ("rtu_api_password", "test_rtu_secret", True),
            ("rtu_verify_ssl", "true", False),
        ):
            await conn.execute(
                """
                INSERT INTO core.block_group_settings (group_id, setting_key, value, is_secret)
                VALUES ('rtu', $1, $2, $3)
                """,
                k,
                v,
                is_sec,
            )

    def _eq_row(eq_id: int, enabled: bool, name: str, desc: str | None, eq_type: int, ep: str | None):
        return (
            eq_id, enabled, name, desc, eq_type, "Оконечное оборудование" if eq_type == 6 else "Шлюз",
            ep, True, True, 1, "SIP", True, "external", None, None, None, None, None,
            None, None, None, 4, ep, "pw", None, "2026-10-10 10:00:00",
        )

    await load_rtu_equipment_into_db(
        pool,
        incoming_group_records=[],
        equipment_records=[
            _eq_row(1, True, "GW_CORE", "Шлюз", 1, None),
            _eq_row(21, True, "PBX_74951234567_MAIN", "Основной клиент", 6, "74951234567"),
            _eq_row(22, False, "PBX_74951234567_BACKUP", "Резервный клиент", 6, "74951234567"),
        ],
    )

    # Seed registration + purchased_numbers row for cascade verification
    async with pool.acquire() as conn:
        await conn.execute(
            """
            INSERT INTO block_rtu.registrations (
                row_key, gateway_id, phone_number, capacity, description, state, enabled
            )
            VALUES ('gw:21', 21, '74951234567', 4, 'Основной клиент', 'Зарегистрирован', TRUE)
            ON CONFLICT (row_key) DO UPDATE SET enabled = EXCLUDED.enabled
            """
        )
        await conn.execute(
            """
            INSERT INTO block_numbering.purchased_numbers (
                sort_key, source, full_number, client, local_number
            )
            VALUES ('TestSrc|74951234567', 'TestSrc', '74951234567', 'Основной клиент', '123-45-67')
            ON CONFLICT (sort_key) DO UPDATE SET client = EXCLUDED.client
            """
        )

    # Simulated live RTU state
    rtu_state: dict[int, dict[str, str]] = {
        21: {
            "gateway_id": "21",
            "enable": "1",
            "equipment_type": "6",
            "endpoint_number": "74951234567",
            "gateway_name": "PBX_74951234567_MAIN",
            "description": "Основной клиент",
            "ts": "2026-10-10 10:00:00",
        },
        22: {
            "gateway_id": "22",
            "enable": "0",
            "equipment_type": "6",
            "endpoint_number": "74951234567",
            "gateway_name": "PBX_74951234567_BACKUP",
            "description": "Резервный клиент",
            "ts": "2026-10-10 10:00:00",
        },
    }
    soap_trace: list[str] = []
    simulate_verify_mismatch = {"enabled": False}

    def rtu_mock_handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, content=MOCK_RTU_TOGGLE_WSDL_V2)
        root = etree.fromstring(request.content)
        body = root.find("{http://schemas.xmlsoap.org/soap/envelope/}Body")
        assert body is not None and len(body) > 0
        op_el = body[0]
        op_name = etree.QName(op_el).localname
        soap_trace.append(op_name)

        if op_name == "getObjects":
            return httpx.Response(
                200,
                content=_soap_resp(
                    "<ns1:getObjectsResponse><return>"
                    "<item><object_id>02.2201.01</object_id><title>Оборудование</title>"
                    "<path>Оборудование;Оборудование</path><type>table</type></item>"
                    "</return></ns1:getObjectsResponse>"
                ),
            )

        if op_name == "selectRowset":
            val_els = [el for el in op_el.iter() if etree.QName(el).localname == "value"]
            gw_id = int((val_els[0].text or "0").strip())
            row = rtu_state.get(gw_id)
            if row is None:
                return httpx.Response(200, content=_soap_resp("<ns1:selectRowsetResponse><return/></ns1:selectRowsetResponse>"))
            cells = "".join(f"<item><name>{k}</name><value>{v}</value></item>" for k, v in row.items())
            return httpx.Response(
                200,
                content=_soap_resp(f"<ns1:selectRowsetResponse><return><item>{cells}</item></return></ns1:selectRowsetResponse>"),
            )

        if op_name == "updateRowset":
            # Verify strictly single column 'enable'
            col_names = [el.text for el in op_el.iter() if etree.QName(el).localname == "name"]
            assert col_names == ["enable"]
            rowset_el = next(ch for ch in op_el if etree.QName(ch).localname == "p_rowset")
            new_val = next(el.text for el in rowset_el.iter() if etree.QName(el).localname == "value")
            flt_el = next(ch for ch in op_el if etree.QName(ch).localname == "p_filter")
            conds = {}
            for item_el in flt_el.iter():
                if etree.QName(item_el).localname == "item":
                    col_n = next((c.text for c in item_el if etree.QName(c).localname == "column"), None)
                    val_n = next((c.text for c in item_el if etree.QName(c).localname == "value"), None)
                    if col_n:
                        conds[col_n] = val_n
            gw_id = int(conds["gateway_id"])
            assert conds["equipment_type"] == "6"
            assert conds["endpoint_number"] == rtu_state[gw_id]["endpoint_number"]
            if not simulate_verify_mismatch["enabled"]:
                rtu_state[gw_id]["enable"] = str(new_val)
                rtu_state[gw_id]["ts"] = "2026-10-10 12:34:56"
            return httpx.Response(
                200,
                content=_soap_resp("<ns1:updateRowsetResponse><result>1</result></ns1:updateRowsetResponse>"),
            )

        raise AssertionError(f"Unexpected SOAP op: {op_name}")

    mock_transport = httpx.MockTransport(rtu_mock_handler)

    async def _patched_set_enabled(cfg, **kwargs):
        kwargs["transport"] = mock_transport
        return await set_rtu_terminal_equipment_enabled(cfg, **kwargs)

    monkeypatch.setattr(
        "blocks.management.rtu_toggle_service.set_rtu_terminal_equipment_enabled",
        _patched_set_enabled,
    )

    # 1. Gateway (type 1) is rejected with 403 without calling RTU
    gw_res = await client.post(
        "/api/management/rtu-numbers/1/status",
        json={"target_enabled": False, "expected_enabled": True, "confirm_number": "74951234567"},
    )
    assert gw_res.status_code == 403
    assert soap_trace == []

    # 2. Strict Variant B: formatted phone number (+7 (495) 123-45-67) is rejected with 400
    bad_confirm = await client.post(
        "/api/management/rtu-numbers/21/status",
        json={"target_enabled": False, "expected_enabled": True, "confirm_number": "+7 (495) 123-45-67"},
    )
    assert bad_confirm.status_code == 400
    assert soap_trace == []

    # 3. Disable equipment 21 with exact 11 digits -> pre-flight, updateRowset, control selectRowset
    disable_res = await client.post(
        "/api/management/rtu-numbers/21/status",
        json={"target_enabled": False, "expected_enabled": True, "confirm_number": "74951234567"},
    )
    assert disable_res.status_code == 200
    dbody = disable_res.json()
    assert dbody["verified"] is True
    assert dbody["enabled"] is False
    assert dbody["status_before"] == "Активно"
    assert dbody["status_after"] == "Неактивно"
    assert soap_trace == ["getObjects", "selectRowset", "updateRowset", "selectRowset"]

    # Local tables updated immediately
    async with pool.acquire() as conn:
        assert await conn.fetchval("SELECT enabled FROM block_rtu.equipment WHERE id = 21") is False
        assert await conn.fetchval("SELECT status FROM block_management.rtu_numbers WHERE equipment_id = 21") == "Неактивно"
        assert await conn.fetchval("SELECT status FROM block_management.rtu_descriptions WHERE equipment_id = 21") == "Неактивно"
        assert await conn.fetchval("SELECT enabled FROM block_variables.marking WHERE phone_number = '74951234567'") is False
        assert await conn.fetchval("SELECT enabled FROM block_rtu.registrations WHERE gateway_id = 21") is False

    # 4. Re-enable equipment 22 -> purchased_numbers.client switches to enabled equipment 22!
    soap_trace.clear()
    enable22_res = await client.post(
        "/api/management/rtu-numbers/22/status",
        json={"target_enabled": True, "expected_enabled": False, "confirm_number": "74951234567"},
    )
    assert enable22_res.status_code == 200
    assert enable22_res.json()["status_after"] == "Активно"
    assert soap_trace == ["getObjects", "selectRowset", "updateRowset", "selectRowset"]

    async with pool.acquire() as conn:
        assert (
            await conn.fetchval(
                "SELECT client FROM block_numbering.purchased_numbers WHERE sort_key = 'TestSrc|74951234567'"
            )
            == "Резервный клиент"
        )

    # 5. Control read mismatch -> returns 502, records error in actions table, keeps actual RTU state in DB
    soap_trace.clear()
    simulate_verify_mismatch["enabled"] = True
    mismatch_res = await client.post(
        "/api/management/rtu-numbers/22/status",
        json={"target_enabled": False, "expected_enabled": True, "confirm_number": "74951234567"},
    )
    assert mismatch_res.status_code == 502
    assert soap_trace == ["getObjects", "selectRowset", "updateRowset", "selectRowset"]
    async with pool.acquire() as conn:
        assert await conn.fetchval("SELECT status FROM block_management.rtu_numbers WHERE equipment_id = 22") == "Активно"

    # 6. Verify all 3 attempts are recorded in "Управление -> Действия" (newest first)
    actions_rows_res = await client.post(
        "/api/blocks/management_rtu_actions/rows",
        json={"filters": {}, "offset": 0, "limit": 20},
    )
    assert actions_rows_res.status_code == 200
    actions_rows = actions_rows_res.json()["rows"]
    assert len(actions_rows) == 3
    assert [r["result"] for r in actions_rows] == ["Ошибка", "Выполнено", "Выполнено"]
    assert [r["action"] for r in actions_rows] == ["Выключение", "Включение", "Выключение"]
    assert actions_rows[0]["status_after"] == "Активно"
    assert actions_rows[1]["equipment_id"] == 22
    assert actions_rows[2]["equipment_id"] == 21
    assert all(r["full_number"] == "74951234567" for r in actions_rows)
    assert all(r["actor"] for r in actions_rows)


def test_extract_full_number_from_xlsx_row() -> None:
    assert extract_full_number_from_xlsx_row("+7 (383)", "200-34-43") == "73832003443"
    assert extract_full_number_from_xlsx_row("+7 (3842)", "22-00-00") == "73842220000"
    assert extract_full_number_from_xlsx_row("+7 (36554)", "1-23-45") == "73655412345"
    assert extract_full_number_from_xlsx_row("383", "200-34-43") == "73832003443"
    assert extract_full_number_from_xlsx_row("8 (495)", "123-45-67") == "74951234567"
    assert extract_full_number_from_xlsx_row(None, "74951234567") == "74951234567"
    assert extract_full_number_from_xlsx_row(None, "+7 (495) 123-45-67") == "74951234567"
    assert extract_full_number_from_xlsx_row(None, "8 (495) 123-45-67") == "74951234567"
    assert extract_full_number_from_xlsx_row(None, "4951234567") == "74951234567"
    assert extract_full_number_from_xlsx_row("+7 (495)", "74951234567") == "74951234567"
    assert extract_full_number_from_xlsx_row(None, "375291234567") == "375291234567"
    assert extract_full_number_from_xlsx_row(None, None) is None
    assert extract_full_number_from_xlsx_row("+7 (495)", "   ") is None


@pytest.mark.asyncio
async def test_management_description_e2e_xlsx_source_and_marking_sync(
    management_client: tuple[AsyncClient, Any],
) -> None:
    """Verify «Управление -> Описание» end-to-end:
    - All 12 columns, source lookup from purchased_numbers (+ dedup & 'Вручную' fallback).
    - Highlights (critical for missing Mintsifry, dark for disabled RTU numbers).
    - Initial backfill of Поставщик from Переменные -> Маркировка.
    - XLSX export -> edit -> import cycle (both ABC+Номер and 11-digit Номер),
      blank clearing, unknown number skipping, partial-column update.
    - Bidirectional synchronization of Поставщик with Переменные -> Маркировка.
    - Preservation of manual Категория and Поставщик across RTU deletion & re-creation.
    """
    from openpyxl import load_workbook

    client, app = management_client
    pool = app.state.db.require_pool()

    # 1. Seed Tariffs + Mintsifry directory
    tariffs_xlsx = _make_xlsx_bytes(
        ["Направление", "Регион", "ABC", "Значность", "Нумерация", "Тип", "Цена"],
        [
            ["г. Москва", "Москва", "7495", "11", 7, "Междугородный", 1.5],
            ["Мобильные РФ", "Россия", "7900", "11", 7, "Мобильный", 2.0],
        ],
    )
    t_res = await client.post(
        "/api/blocks/variables_tariffs/import/xlsx",
        files={"file": ("tariffs.xlsx", tariffs_xlsx, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
        data={"mode": "replace"},
    )
    assert t_res.status_code == 200

    await replace_numbering_table(
        pool,
        [
            ("495", "1000000", "1999999", 1000000, "ООО ТестТел-МСК", "Город Москва", "0000000001", 4951000000, 4951999999, "ABC-4xx.csv"),
            ("900", "2000000", "2999999", 1000000, "ООО ТестМоб", "Московская область, Город Москва", "0000000002", 9002000000, 9002999999, "DEF-9xx.csv"),
        ],
    )

    # 2. Seed purchased_numbers & block_itoolabs.numbers:
    # - 74951112233 in 1 source and present in TWO iTooLabs domains (dedup check, Active + Disabled)
    # - 79002223344 in 2 sources (dedup test) and present in iTooLabs as Free with formatted phone
    # - 74959998877 absent from both purchased_numbers ('Вручную') and iTooLabs (NULL)
    async with pool.acquire() as conn:
        await conn.execute("DELETE FROM block_numbering.purchased_numbers")
        await conn.execute(
            """
            INSERT INTO block_numbering.purchased_numbers (
                sort_key, source, full_number, city, region, abc, local_number
            ) VALUES
                ('TestProviderA|74951112233', 'TestProviderA', '74951112233', 'г. Москва', 'Москва', '+7 (495)', '111-22-33'),
                ('TestProviderB|79002223344', 'TestProviderB', '79002223344', 'Мобильные РФ', 'Московская область', '+7 (900)', '222-33-44'),
                ('TestProviderA|79002223344', 'TestProviderA', '79002223344', 'Мобильные РФ', 'Московская область', '+7 (900)', '222-33-44')
            """
        )
        await conn.execute("DELETE FROM block_itoolabs.numbers")
        await conn.execute(
            """
            INSERT INTO block_itoolabs.numbers (
                row_key, telnum, domain, client, status
            ) VALUES
                ('74951112233|alpha.pbx.example.com', '74951112233', 'alpha.pbx.example.com', 'Клиент Альфа', 'Активен'),
                ('74951112233|beta.pbx.example.com', '74951112233', 'beta.pbx.example.com', 'Клиент Бета', 'Выключен'),
                ('+7 (900) 222-33-44|', '+7 (900) 222-33-44', NULL, NULL, 'Свободен')
            """
        )

    # 3. Load RTU equipment (2 active, 1 disabled & unlisted in Mintsifry)
    def _eq_row(eq_id: int, enabled: bool, name: str, desc: str | None, ep: str, cap: int | None):
        return (
            eq_id, enabled, name, desc, 6, "Оконечное оборудование",
            ep, True, True, 1, "SIP", True, "external", None, None, None, None, None,
            None, None, None, cap, ep, "pw", None, None,
        )

    await load_rtu_equipment_into_db(
        pool,
        incoming_group_records=[],
        equipment_records=[
            _eq_row(301, True, "Term_Active_MSK", "Клиент Альфа", "74951112233", 10),
            _eq_row(302, True, "Term_Active_Mob", "Клиент Бета", "79002223344", 5),
            _eq_row(303, False, "Term_Disabled_Unlisted", "Клиент Гамма", "74959998877", 2),
        ],
    )

    # 4. Simulate pre-existing supplier in Переменные -> Маркировка (e.g. prod migration scenario)
    async with pool.acquire() as conn:
        await conn.execute("DELETE FROM block_management.rtu_description_manual")
        await conn.execute(
            "UPDATE block_variables.marking SET supplier = 'Поставщик Из Маркировки' WHERE phone_number = '74951112233'"
        )

    await rebuild_rtu_descriptions_and_notify(pool)

    rows_resp = (await client.post("/api/blocks/management_description/rows", json={})).json()
    assert rows_resp["filtered_total"] == 3
    by_name = {r["equipment_name"]: r for r in rows_resp["rows"]}

    # Verify backfilled supplier, source resolution, mobile region normalization, and highlights
    r1 = by_name["Term_Active_MSK"]
    assert r1["category"] is None
    assert r1["supplier"] == "Поставщик Из Маркировки"
    assert r1["source"] == "TestProviderA"
    assert r1["city"] == "г. Москва"
    assert r1["abc"] == "+7 (495)"
    assert r1["local_number"] == "111-22-33"
    assert r1["client"] == "Клиент Альфа"
    assert r1["channels"] == 10
    assert r1["operator"] == "ООО ТестТел-МСК"
    assert r1["geography"] == "Город Москва"
    assert r1["status"] == "Активно"
    assert r1["itoolabs"] == ITOOLABS_ENABLED_LABEL

    r2 = by_name["Term_Active_Mob"]
    assert r2["source"] == "TestProviderA, TestProviderB"
    assert r2["region"] == "Московская область"  # normalized MO+Moscow
    assert r2["itoolabs"] == ITOOLABS_ENABLED_LABEL

    r3 = by_name["Term_Disabled_Unlisted"]
    assert r3["source"] == MANUAL_SOURCE_LABEL
    assert r3["operator"] == MISSING_MINTSIFRY_LABEL
    assert r3["geography"] == MISSING_MINTSIFRY_LABEL
    assert r3["status"] == "Неактивно"
    assert r3["itoolabs"] is None

    # Verify enum filtering on `itoolabs` ("Включено" vs empty/NULL)
    itl_on = (
        await client.post(
            "/api/blocks/management_description/rows",
            json={"filters": {"itoolabs": {"values": [ITOOLABS_ENABLED_LABEL]}}},
        )
    ).json()
    assert itl_on["filtered_total"] == 2
    assert {r["equipment_name"] for r in itl_on["rows"]} == {"Term_Active_MSK", "Term_Active_Mob"}

    itl_empty = (
        await client.post(
            "/api/blocks/management_description/rows",
            json={"filters": {"itoolabs": {"include_null": True}}},
        )
    ).json()
    assert itl_empty["filtered_total"] == 1
    assert itl_empty["rows"][0]["equipment_name"] == "Term_Disabled_Unlisted"

    # 5. Export XLSX and verify exact 13 headers (status must NOT be exported)
    #    and visual header highlight for editable columns (Категория, Поставщик) vs reference columns
    exp_resp = await client.post("/api/blocks/management_description/export/xlsx", json={})
    assert exp_resp.status_code == 200
    assert exp_resp.headers.get("X-Export-Row-Count") == "3"
    wb = load_workbook(io.BytesIO(exp_resp.content), read_only=False, data_only=True)
    ws = wb[wb.sheetnames[0]]
    exported_rows = list(ws.iter_rows(values_only=True))
    header_cells = [ws.cell(row=1, column=idx) for idx in range(1, 14)]
    wb.close()
    assert list(exported_rows[0]) == [
        "Категория",
        "Поставщик",
        "Источник",
        "Город",
        "Регион",
        "ABC",
        "Номер",
        "Клиент",
        "Канальность",
        "Оператор связи",
        "География",
        "Название",
        "iTooLabs",
    ]
    assert len(exported_rows) == 4  # header + 3 rows
    exported_by_name = {row[11]: row[12] for row in exported_rows[1:]}
    assert exported_by_name == {
        "Term_Active_MSK": ITOOLABS_ENABLED_LABEL,
        "Term_Active_Mob": ITOOLABS_ENABLED_LABEL,
        "Term_Disabled_Unlisted": None,
    }
    for cell in header_cells[:2]:  # Категория, Поставщик -> highlighted editable headers
        assert cell.fill.fgColor.rgb == "FFDCFCE7"
        assert cell.font.color.rgb == "FF14532D"
    for cell in header_cells[2:]:  # Reference / key columns -> neutral header style
        assert cell.fill.fgColor.rgb == "FFF1F5F9"
        assert cell.font.color.rgb == "FF0F172A"

    # 6. Import edited full 13-column XLSX into Описание:
    # - 74951112233: set Category='Золотой', clear Supplier (empty cell) -> must clear in Marking too!
    # - 79002223344: set Category='Серебряный', Supplier='Новый Поставщик' -> must sync to Marking!
    # - 74950000000: unknown number -> must be skipped!
    # - Modified reference columns (Источник/Город/Клиент/Канальность/Оператор/География/Название/iTooLabs)
    #   must be completely ignored, and a summary footer row with values ONLY in reference columns
    #   must NOT break the import!
    import_xlsx = _make_xlsx_bytes(
        [
            "Категория",
            "Поставщик",
            "Источник",
            "Город",
            "Регион",
            "ABC",
            "Номер",
            "Клиент",
            "Канальность",
            "Оператор связи",
            "География",
            "Название",
            "iTooLabs",
        ],
        [
            [
                "Золотой",
                "",
                "Подменённый источник",
                "Другой город",
                "Другой регион",
                "+7 (495)",
                "111-22-33",
                "Подменённый клиент",
                999,
                "Подменённый оператор",
                "Подменённая география",
                "Подменённое название",
                "",
            ],
            [
                "Серебряный",
                "Новый Поставщик",
                "Подменённый источник 2",
                "Другой город 2",
                "Другой регион 2",
                "+7 (900)",
                "222-33-44",
                "Подменённый клиент 2",
                888,
                "Подменённый оператор 2",
                "Подменённая география 2",
                "Подменённое название 2",
                "Подменённый iTooLabs",
            ],
            [
                "Лишний",
                "Неизвестный",
                "Вручную",
                None,
                None,
                "+7 (495)",
                "000-00-00",
                None,
                None,
                None,
                None,
                None,
                "Включено",
            ],
            [
                None,
                None,
                None,
                None,
                None,
                None,
                None,
                "Итого (примечание в справочной колонке)",
                15,
                None,
                None,
                "Footer note",
                None,
            ],
        ],
    )
    imp_res = await client.post(
        "/api/blocks/management_description/import/xlsx",
        files={"file": ("desc.xlsx", import_xlsx, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
        data={"mode": "merge"},
    )
    assert imp_res.status_code == 200
    imp_body = imp_res.json()
    assert imp_body["updated"] == 2
    assert imp_body["skipped"] == 1
    assert imp_body["row_count"] == 3

    # Verify Описание updated ONLY Категория/Поставщик (reference columns untouched!)
    # and Маркировка synced (both update & clear!)
    rows_after = {
        r["equipment_name"]: r
        for r in (await client.post("/api/blocks/management_description/rows", json={})).json()["rows"]
    }
    assert rows_after["Term_Active_MSK"]["category"] == "Золотой"
    assert rows_after["Term_Active_MSK"]["supplier"] is None
    assert rows_after["Term_Active_MSK"]["source"] == "TestProviderA"
    assert rows_after["Term_Active_MSK"]["city"] == "г. Москва"
    assert rows_after["Term_Active_MSK"]["client"] == "Клиент Альфа"
    assert rows_after["Term_Active_MSK"]["channels"] == 10
    assert rows_after["Term_Active_MSK"]["operator"] == "ООО ТестТел-МСК"
    assert rows_after["Term_Active_MSK"]["geography"] == "Город Москва"
    assert rows_after["Term_Active_MSK"]["itoolabs"] == ITOOLABS_ENABLED_LABEL
    assert rows_after["Term_Active_Mob"]["category"] == "Серебряный"
    assert rows_after["Term_Active_Mob"]["supplier"] == "Новый Поставщик"
    assert rows_after["Term_Active_Mob"]["source"] == "TestProviderA, TestProviderB"
    assert rows_after["Term_Active_Mob"]["client"] == "Клиент Бета"
    assert rows_after["Term_Active_Mob"]["channels"] == 5
    assert rows_after["Term_Active_Mob"]["itoolabs"] == ITOOLABS_ENABLED_LABEL
    assert rows_after["Term_Disabled_Unlisted"]["itoolabs"] is None

    async with pool.acquire() as conn:
        m_sup_1 = await conn.fetchval(
            "SELECT supplier FROM block_variables.marking WHERE phone_number = '74951112233'"
        )
        m_sup_2 = await conn.fetchval(
            "SELECT supplier FROM block_variables.marking WHERE phone_number = '79002223344'"
        )
        assert m_sup_1 is None
        assert m_sup_2 == "Новый Поставщик"

    # 7. Partial-column import with 11-digit Номер (only Категория, no ABC, no Поставщик)
    # must update Категория while preserving Поставщик!
    partial_xlsx = _make_xlsx_bytes(
        ["Номер", "Категория"],
        [["79002223344", "Бронзовый"]],
    )
    p_res = await client.post(
        "/api/blocks/management_description/import/xlsx",
        files={"file": ("partial.xlsx", partial_xlsx, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
        data={"mode": "merge"},
    )
    assert p_res.status_code == 200
    rows_partial = {
        r["equipment_name"]: r
        for r in (await client.post("/api/blocks/management_description/rows", json={})).json()["rows"]
    }
    assert rows_partial["Term_Active_Mob"]["category"] == "Бронзовый"
    assert rows_partial["Term_Active_Mob"]["supplier"] == "Новый Поставщик"

    # 8. Marking XLSX import ignores Поставщик (supplier is managed strictly from Описание!),
    # while still updating Маркировка МТС; updating supplier in Описание propagates to Маркировка!
    marking_xlsx = _make_xlsx_bytes(
        ["Номер", "Поставщик", "Маркировка МТС"],
        [
            ["74951112233", "Игнорируемый Поставщик", "Да"],
            ["79002223344", "", "Нет"],
        ],
    )
    m_imp = await client.post(
        "/api/blocks/variables_marking/import/xlsx",
        files={"file": ("marking.xlsx", marking_xlsx, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
        data={"mode": "merge"},
    )
    assert m_imp.status_code == 200

    rows_rev = {
        r["equipment_name"]: r
        for r in (await client.post("/api/blocks/management_description/rows", json={})).json()["rows"]
    }
    assert rows_rev["Term_Active_MSK"]["category"] == "Золотой"
    assert rows_rev["Term_Active_MSK"]["supplier"] is None
    assert rows_rev["Term_Active_Mob"]["category"] == "Бронзовый"
    assert rows_rev["Term_Active_Mob"]["supplier"] == "Новый Поставщик"

    async with pool.acquire() as conn:
        assert (
            await conn.fetchval(
                "SELECT marking_mts FROM block_variables.marking WHERE phone_number = '74951112233'"
            )
            == "Да"
        )
        assert (
            await conn.fetchval(
                "SELECT supplier FROM block_variables.marking WHERE phone_number = '74951112233'"
            )
            is None
        )
        assert (
            await conn.fetchval(
                "SELECT supplier FROM block_variables.marking WHERE phone_number = '79002223344'"
            )
            == "Новый Поставщик"
        )

    # Set supplier via Описание so step 9 verifies survival across RTU delete/re-create
    sup_update_xlsx = _make_xlsx_bytes(
        ["Номер", "Поставщик"],
        [["74951112233", "Поставщик Из Описания-2"]],
    )
    assert (
        await client.post(
            "/api/blocks/management_description/import/xlsx",
            files={"file": ("sup2.xlsx", sup_update_xlsx, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
            data={"mode": "merge"},
        )
    ).status_code == 200

    # 9. Remove 74951112233 from RTU, then re-add under a new equipment_id & name:
    # manual Категория + Поставщик must survive in Описание AND Поставщик must restore in Маркировка!
    await load_rtu_equipment_into_db(
        pool,
        incoming_group_records=[],
        equipment_records=[
            _eq_row(302, True, "Term_Active_Mob", "Клиент Бета", "79002223344", 5),
        ],
    )
    assert (await client.post("/api/blocks/management_description/rows", json={})).json()["filtered_total"] == 1

    await load_rtu_equipment_into_db(
        pool,
        incoming_group_records=[],
        equipment_records=[
            _eq_row(399, True, "Term_Recreated_MSK", "Клиент Альфа Новый", "74951112233", 12),
        ],
    )
    rows_restored = (await client.post("/api/blocks/management_description/rows", json={})).json()["rows"]
    assert len(rows_restored) == 1
    assert rows_restored[0]["equipment_name"] == "Term_Recreated_MSK"
    assert rows_restored[0]["category"] == "Золотой"
    assert rows_restored[0]["supplier"] == "Поставщик Из Описания-2"
    async with pool.acquire() as conn:
        assert (
            await conn.fetchval(
                "SELECT supplier FROM block_variables.marking WHERE phone_number = '74951112233'"
            )
            == "Поставщик Из Описания-2"
        )

    # 10. Validation error when neither Категория nor Поставщик is present in uploaded XLSX
    bad_xlsx = _make_xlsx_bytes(["ABC", "Номер"], [["+7 (495)", "111-22-33"]])
    bad_res = await client.post(
        "/api/blocks/management_description/import/xlsx",
        files={"file": ("bad.xlsx", bad_xlsx, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
        data={"mode": "merge"},
    )
    assert bad_res.status_code == 400

    # 11. Raw fallback match for a non-standard 10-digit RTU endpoint_number (ABC is blank)
    await load_rtu_equipment_into_db(
        pool,
        incoming_group_records=[],
        equipment_records=[
            _eq_row(401, True, "Term_Raw10", "Клиент Raw10", "9991234567", 1),
        ],
    )
    raw10_xlsx = _make_xlsx_bytes(
        ["Категория", "Поставщик", "ABC", "Номер"],
        [["Спец", "Провайдер-Raw10", None, "9991234567"]],
    )
    raw10_res = await client.post(
        "/api/blocks/management_description/import/xlsx",
        files={"file": ("raw10.xlsx", raw10_xlsx, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
        data={"mode": "merge"},
    )
    assert raw10_res.status_code == 200
    assert raw10_res.json()["updated"] == 1
    assert raw10_res.json()["skipped"] == 0
    raw10_rows = (await client.post("/api/blocks/management_description/rows", json={})).json()["rows"]
    assert raw10_rows[0]["category"] == "Спец"
    assert raw10_rows[0]["supplier"] == "Провайдер-Raw10"
