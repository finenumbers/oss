from __future__ import annotations

import ipaddress
from pathlib import Path
from typing import Any

from app.core.block_contract import (
    ActionSpec,
    AddParamFn,
    BlockDefinition,
    CollectorSpec,
    ColumnSpec,
    ToolbarControlSpec,
)
from app.core.query_engine import QueryValidationError
from blocks.directories.grchc_collector import collect_grchc_ips


def build_grchc_ip_where(
    custom_filters: dict[str, Any],
    add_param: AddParamFn,
) -> list[str]:
    """Translate toolbar IP / CIDR lookup into SP-GiST indexed PostgreSQL inet/cidr containment SQL."""
    raw = custom_filters.get("ip_lookup")
    if raw is None:
        return []
    val = str(raw).strip()
    if not val:
        return []

    if "/" in val:
        try:
            net = ipaddress.ip_network(val, strict=False)
        except ValueError as exc:
            raise QueryValidationError(
                f"Некорректная подсеть CIDR: {val!r} (пример: 77.88.8.0/22 или 2001:4860::/32)"
            ) from exc
        p = add_param(str(net))
        return [f'("network" <<= {p}::cidr OR "network" >>= {p}::cidr)']

    try:
        ip = ipaddress.ip_address(val)
    except ValueError as exc:
        raise QueryValidationError(
            f"Некорректный IP-адрес: {val!r} (пример: 77.88.8.8 или 2001:4860:4860::8888)"
        ) from exc

    p = add_param(str(ip))
    return [f'"network" >>= {p}::inet']


MIGRATIONS_DIR = Path(__file__).resolve().parent / "migrations"

GRCHC_IP_BLOCK = BlockDefinition(
    id="directories_grchc_ip",
    title="IP-адреса",
    group_id="directories",
    group="Справочники",
    group_order=30,
    order=20,
    icon="network",
    description="Официальный справочник ИС «GeoIP» ГРЧЦ / ЦМУ ССОП (RU-GeoIP-City + RU-GeoIP-ASN, IPv4 и IPv6)",
    schema_name="block_directories",
    table_name="grchc_ip_view",
    pk_column="id",
    default_sort_column=None,
    default_sort_dir="asc",
    page_size=100,
    global_search_enabled=False,
    export_xlsx_enabled=True,
    use_cached_total_count=True,
    unfiltered_facets_table="grchc_unfiltered_facets",
    null_predicate_overrides={
        # Avoid PostgreSQL's rows=1 planner underestimation for LEFT JOIN a.as_org IS NULL
        # when grchc_asns.as_org has 0% NULLs; resolves via indexed b.asn IS NULL in ~4 ms.
        "as_org": (
            '("asn" IS NULL OR "asn" = ANY('
            'ARRAY(SELECT _a.asn FROM block_directories.grchc_asns _a WHERE _a.as_org IS NULL)'
            "))"
        ),
    },
    columns=(
        ColumnSpec(
            key="network",
            label="Подсеть",
            type="cidr",
            width=165,
            min_width=130,
            align="right",
            format="mono_bold",
            facetable=False,
        ),
        ColumnSpec(
            key="ip_version",
            label="IP",
            type="enum",
            width=58,
            min_width=52,
            align="center",
            format="mono",
        ),
        ColumnSpec(
            key="country_iso_code",
            label="Код",
            type="text",
            width=54,
            min_width=48,
            align="center",
            format="mono",
        ),
        ColumnSpec(
            key="country_name",
            label="Страна",
            type="text",
            min_width=155,
        ),
        ColumnSpec(
            key="region_name",
            label="Регион",
            type="text",
            min_width=165,
        ),
        ColumnSpec(
            key="city_name",
            label="Город",
            type="text",
            min_width=145,
        ),
        ColumnSpec(
            key="asn",
            label="AS",
            type="integer",
            width=84,
            min_width=72,
            align="right",
        ),
        ColumnSpec(
            key="as_org",
            label="Организация AS",
            type="text",
            min_width=210,
        ),
    ),
    toolbar_controls=(
        ToolbarControlSpec(
            id="ip_lookup",
            kind="ip_lookup",
            label="IP / CIDR",
            placeholder="77.88.8.8 или 77.88.8.0/22",
        ),
    ),
    extra_where_builder=build_grchc_ip_where,
    actions=(
        ActionSpec(
            id="sync_now",
            label="Обновить данные",
            kind="button",
            description="Проверить и загрузить актуальные RU-GeoIP-City и RU-GeoIP-ASN с geoip.noc.gov.ru",
        ),
    ),
    collector=CollectorSpec(
        handler=collect_grchc_ips,
        interval_seconds=86_400.0,
        run_on_start=True,
    ),
    migrations_dir=MIGRATIONS_DIR,
    migrations_scope="block:directories",
)
