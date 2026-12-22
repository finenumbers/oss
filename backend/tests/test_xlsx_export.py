from __future__ import annotations

import io
import re
import xml.etree.ElementTree as ET
import zipfile

import pytest
from httpx import ASGITransport, AsyncClient

from app.core.block_contract import BlockDefinition, ColumnSpec
from app.main import create_app
from tests.conftest import bypass_auth_for_test

NS_MAIN = {"x": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
NS_REL = {"r": "http://schemas.openxmlformats.org/package/2006/relationships"}
PHONE_LOCAL_RE = re.compile(r"^\d{3}-\d{2}-\d{2}$")


def _parse_xlsx_package(raw_bytes: bytes) -> dict:
    with zipfile.ZipFile(io.BytesIO(raw_bytes)) as zf:
        names = set(zf.namelist())
        assert "xl/worksheets/sheet1.xml" in names
        assert "xl/styles.xml" in names

        shared_strings: list[str] = []
        if "xl/sharedStrings.xml" in names:
            ss_root = ET.fromstring(zf.read("xl/sharedStrings.xml"))
            for si in ss_root.findall("x:si", NS_MAIN):
                parts = [t.text or "" for t in si.findall(".//x:t", NS_MAIN)]
                shared_strings.append("".join(parts))

        styles_root = ET.fromstring(zf.read("xl/styles.xml"))
        borders = styles_root.findall("x:borders/x:border", NS_MAIN)
        bordered_ids: set[int] = set()
        for idx, b in enumerate(borders):
            sides = [b.find(f"x:{side}", NS_MAIN) for side in ("left", "right", "top", "bottom")]
            if all(s is not None and s.attrib.get("style") == "thin" for s in sides):
                bordered_ids.add(idx)

        fonts = styles_root.findall("x:fonts/x:font", NS_MAIN)
        bold_black_font_ids: set[int] = set()
        for idx, f in enumerate(fonts):
            is_bold = f.find("x:b", NS_MAIN) is not None
            color_el = f.find("x:color", NS_MAIN)
            rgb = (color_el.attrib.get("rgb") or "").upper() if color_el is not None else ""
            if is_bold and rgb.endswith("000000"):
                bold_black_font_ids.add(idx)

        num_fmt_by_id: dict[int, str] = {}
        for nf in styles_root.findall("x:numFmts/x:numFmt", NS_MAIN):
            num_fmt_by_id[int(nf.attrib["numFmtId"])] = nf.attrib.get("formatCode", "")

        xfs = styles_root.findall("x:cellXfs/x:xf", NS_MAIN)

        sheet_root = ET.fromstring(zf.read("xl/worksheets/sheet1.xml"))
        rels_by_id: dict[str, str] = {}
        if "xl/worksheets/_rels/sheet1.xml.rels" in names:
            rels_root = ET.fromstring(zf.read("xl/worksheets/_rels/sheet1.xml.rels"))
            for rel in rels_root.findall("r:Relationship", NS_REL):
                rels_by_id[rel.attrib["Id"]] = rel.attrib["Target"]

        hyperlinks: dict[str, str] = {}
        for hl in sheet_root.findall("x:hyperlinks/x:hyperlink", NS_MAIN):
            ref = hl.attrib["ref"]
            rid = hl.attrib.get("{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id")
            if rid and rid in rels_by_id:
                hyperlinks[ref] = rels_by_id[rid]

        rows_data: list[list[dict]] = []
        for row_el in sheet_root.findall("x:sheetData/x:row", NS_MAIN):
            cells: list[dict] = []
            for c_el in row_el.findall("x:c", NS_MAIN):
                c_type = c_el.attrib.get("t")
                style_idx = int(c_el.attrib.get("s", "0"))
                val: str | None = None
                if c_type == "inlineStr":
                    is_el = c_el.find("x:is", NS_MAIN)
                    val = "".join(t.text or "" for t in is_el.findall(".//x:t", NS_MAIN)) if is_el is not None else ""
                elif c_type == "s":
                    v_el = c_el.find("x:v", NS_MAIN)
                    val = shared_strings[int(v_el.text)] if v_el is not None and v_el.text is not None else ""
                else:
                    v_el = c_el.find("x:v", NS_MAIN)
                    val = v_el.text if v_el is not None else None
                cells.append({"ref": c_el.attrib.get("r", ""), "type": c_type, "style": style_idx, "value": val})
            rows_data.append(cells)

        has_freeze = sheet_root.find(".//x:sheetView/x:pane[@ySplit='1']", NS_MAIN) is not None
        has_autofilter = sheet_root.find("x:autoFilter", NS_MAIN) is not None

        return {
            "rows": rows_data,
            "xfs": xfs,
            "bordered_ids": bordered_ids,
            "bold_black_font_ids": bold_black_font_ids,
            "num_fmt_by_id": num_fmt_by_id,
            "hyperlinks": hyperlinks,
            "has_freeze": has_freeze,
            "has_autofilter": has_autofilter,
        }


@pytest.mark.asyncio
async def test_xlsx_export_numbering_and_grchc_filtered_with_borders_and_formats() -> None:
    app = create_app(discover_blocks=True)
    bypass_auth_for_test(app)
    async with app.router.lifespan_context(app):
        pool = app.state.db.require_pool()
        async with pool.acquire() as conn:
            has_num = await conn.fetchval(
                "SELECT EXISTS(SELECT 1 FROM block_directories.numbering_resource LIMIT 1)"
            )
            has_ip = await conn.fetchval(
                "SELECT EXISTS(SELECT 1 FROM block_directories.grchc_ip_blocks LIMIT 1)"
            )

        # Register a block with export disabled to verify enforcement
        app.state.registry.register(
            BlockDefinition(
                id="test_no_export",
                title="No Export",
                table_name="dummy_no_export",
                columns=(ColumnSpec(key="name", label="Name"),),
                export_xlsx_enabled=False,
            )
        )

        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            # 1. Both directories blocks advertise export_xlsx_enabled=True
            for bid in ("directories_numbering", "directories_grchc_ip"):
                meta_res = await client.get(f"/api/blocks/{bid}/meta")
                assert meta_res.status_code == 200
                assert meta_res.json()["export_xlsx_enabled"] is True

            # 2. Block with export disabled returns 400
            dis_res = await client.post("/api/blocks/test_no_export/export/xlsx", json={})
            assert dis_res.status_code == 400

            # 3. Export filtered "Нумерация" (phone mask ___77777__)
            if has_num:
                rows_res = await client.post(
                    "/api/blocks/directories_numbering/rows",
                    json={"custom_filters": {"phone_mask": "___77777__"}, "limit": 5},
                )
                assert rows_res.status_code == 200
                expected_total = rows_res.json()["filtered_total"]
                assert expected_total > 0

                exp_res = await client.post(
                    "/api/blocks/directories_numbering/export/xlsx",
                    json={"custom_filters": {"phone_mask": "___77777__"}},
                )
                assert exp_res.status_code == 200
                assert "spreadsheetml.sheet" in exp_res.headers["content-type"]
                assert ".xlsx" in exp_res.headers["content-disposition"]
                assert int(exp_res.headers["x-export-row-count"]) == expected_total

                parsed = _parse_xlsx_package(exp_res.content)
                assert parsed["has_freeze"] is True
                assert parsed["has_autofilter"] is True
                assert len(parsed["rows"]) == expected_total + 1

                header_labels = [c["value"] for c in parsed["rows"][0]]
                assert header_labels == [
                    "Код",
                    "Начало",
                    "Конец",
                    "Емкость",
                    "Оператор связи",
                    "Территория ГАР",
                    "ИНН",
                ]

                # Every header and data cell must have thin borders
                xfs = parsed["xfs"]
                bordered_ids = parsed["bordered_ids"]
                for row_cells in parsed["rows"]:
                    assert len(row_cells) == 7
                    for cell in row_cells:
                        border_id = int(xfs[cell["style"]].attrib.get("borderId", "0"))
                        assert border_id in bordered_ids, f"Cell {cell['ref']} missing thin border"

                # Check row 1 formats: bold black XXX-XX-XX for Начало/Конец, #,##0 for Емкость, DaData link for ИНН
                first_data = parsed["rows"][1]
                assert PHONE_LOCAL_RE.match(first_data[1]["value"] or "")
                assert PHONE_LOCAL_RE.match(first_data[2]["value"] or "")
                for col_i in (1, 2):
                    font_id = int(xfs[first_data[col_i]["style"]].attrib.get("fontId", "0"))
                    assert font_id in parsed["bold_black_font_ids"]

                cap_xf = xfs[first_data[3]["style"]]
                cap_nf_id = int(cap_xf.attrib.get("numFmtId", "0"))
                assert parsed["num_fmt_by_id"].get(cap_nf_id) == "#,##0"

                inn_cell = first_data[6]
                if inn_cell["value"]:
                    assert parsed["hyperlinks"].get(inn_cell["ref"]) == (
                        f"https://dadata.ru/find/party/{inn_cell['value']}/"
                    )

            # 4. Export filtered "IP-адреса" using an existing IPv4 network + guard against 26M unfiltered export
            if has_ip:
                async with pool.acquire() as conn:
                    sample_net = await conn.fetchval(
                        "SELECT network::text FROM block_directories.grchc_ip_blocks WHERE family(network) = 4 LIMIT 1"
                    )
                assert sample_net

                unfiltered_res = await client.post("/api/blocks/directories_grchc_ip/export/xlsx", json={})
                assert unfiltered_res.status_code == 400
                assert "Слишком много строк" in unfiltered_res.json()["detail"]

                ip_rows_res = await client.post(
                    "/api/blocks/directories_grchc_ip/rows",
                    json={"custom_filters": {"ip_lookup": sample_net}, "limit": 5},
                )
                assert ip_rows_res.status_code == 200
                ip_expected = ip_rows_res.json()["filtered_total"]
                assert ip_expected > 0

                ip_exp = await client.post(
                    "/api/blocks/directories_grchc_ip/export/xlsx",
                    json={"custom_filters": {"ip_lookup": sample_net}},
                )
                assert ip_exp.status_code == 200
                assert int(ip_exp.headers["x-export-row-count"]) == ip_expected

                parsed_ip = _parse_xlsx_package(ip_exp.content)
                assert len(parsed_ip["rows"]) == ip_expected + 1
                assert [c["value"] for c in parsed_ip["rows"][0]] == [
                    "Подсеть",
                    "IP",
                    "Код",
                    "Страна",
                    "Регион",
                    "Город",
                    "AS",
                    "Организация AS",
                ]
                # Check Подсеть right alignment and thin borders on all cells (including blanks)
                xfs = parsed_ip["xfs"]
                bordered_ids = parsed_ip["bordered_ids"]
                for row_cells in parsed_ip["rows"]:
                    assert len(row_cells) == 8
                    for cell in row_cells:
                        border_id = int(xfs[cell["style"]].attrib.get("borderId", "0"))
                        assert border_id in bordered_ids
                net_xf = xfs[parsed_ip["rows"][1][0]["style"]]
                align_el = net_xf.find("x:alignment", NS_MAIN)
                assert align_el is not None and align_el.attrib.get("horizontal") == "right"
