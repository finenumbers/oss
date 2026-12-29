from __future__ import annotations

import functools
import inspect
import re
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Awaitable, Callable, Literal

import asyncpg

IDENTIFIER_RE = re.compile(r"^[a-z_][a-z0-9_]{0,62}$")

ColumnType = Literal["text", "integer", "number", "boolean", "date", "datetime", "enum", "cidr"]
AlignType = Literal["left", "right", "center"]
SortDirection = Literal["asc", "desc"]
ActionKind = Literal["button", "upload"]
SettingFieldType = Literal[
    "text", "password", "url", "number", "boolean", "textarea", "select", "time", "items_list"
]


def validate_identifier(name: str, label: str = "identifier") -> str:
    if not IDENTIFIER_RE.match(name):
        raise ValueError(f"Invalid SQL {label}: {name!r} (expected lowercase snake_case)")
    return name


def quote_ident(name: str) -> str:
    validate_identifier(name)
    return f'"{name}"'


@dataclass(frozen=True, slots=True)
class ColumnSpec:
    key: str
    label: str
    type: ColumnType = "text"
    width: int | None = None
    min_width: int = 80
    align: AlignType | None = None
    searchable: bool = True
    filterable: bool = True
    facetable: bool = True
    sortable: bool = True
    format: str | None = None
    link_template: str | None = None
    cell_action: str | None = None
    tz_aware: bool = False
    export_xlsx: bool = True
    import_xlsx_editable: bool = False

    def __post_init__(self) -> None:
        validate_identifier(self.key, "column key")
        if self.cell_action is not None:
            validate_identifier(self.cell_action, "column cell_action")

    @property
    def effective_align(self) -> AlignType:
        if self.align is not None:
            return self.align
        if self.type in ("integer", "number"):
            return "right"
        if self.type == "boolean":
            return "center"
        return "left"

    def to_meta(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "label": self.label,
            "type": self.type,
            "width": self.width,
            "min_width": self.min_width,
            "align": self.effective_align,
            "searchable": self.searchable,
            "filterable": self.filterable,
            "facetable": self.facetable,
            "sortable": self.sortable,
            "format": self.format,
            "link_template": self.link_template,
            "cell_action": self.cell_action,
        }


@dataclass(frozen=True, slots=True)
class ActionSpec:
    id: str
    label: str
    kind: ActionKind = "button"
    description: str | None = None
    confirm: str | None = None
    run_in_worker: bool = False

    def __post_init__(self) -> None:
        validate_identifier(self.id, "action id")

    def to_meta(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "label": self.label,
            "kind": self.kind,
            "description": self.description,
            "confirm": self.confirm,
        }


@dataclass(frozen=True, slots=True)
class ToolbarControlSpec:
    """Declarative custom filter/search widget rendered in the fixed top toolbar."""

    id: str
    kind: str
    label: str
    placeholder: str | None = None
    tone: Literal["default", "danger", "warning"] | None = None
    is_scope: bool = False

    def __post_init__(self) -> None:
        validate_identifier(self.id, "toolbar control id")

    def to_meta(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "kind": self.kind,
            "label": self.label,
            "placeholder": self.placeholder,
            "tone": self.tone,
            "is_scope": self.is_scope,
        }


@dataclass(frozen=True, slots=True)
class RowHighlightSpec:
    """Declarative rule for visually highlighting rows matching a column value."""

    column: str
    equals: str
    tone: Literal[
        "critical", "danger", "warning", "info", "success", "muted", "neutral", "dark"
    ] = "danger"
    case_insensitive: bool = False

    def __post_init__(self) -> None:
        validate_identifier(self.column, "row_highlight column")

    def to_meta(self) -> dict[str, Any]:
        meta: dict[str, Any] = {
            "column": self.column,
            "equals": self.equals,
            "tone": self.tone,
        }
        if self.case_insensitive:
            meta["case_insensitive"] = True
        return meta


@dataclass(frozen=True, slots=True)
class RowGapSpec:
    """Declarative rule for rendering a visual divider between non-contiguous adjacent rows."""

    kind: str
    from_column: str
    to_column: str
    prefix_column: str | None = None
    label: str | None = None

    def __post_init__(self) -> None:
        validate_identifier(self.from_column, "row_gap from_column")
        validate_identifier(self.to_column, "row_gap to_column")
        if self.prefix_column is not None:
            validate_identifier(self.prefix_column, "row_gap prefix_column")

    def to_meta(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "from_column": self.from_column,
            "to_column": self.to_column,
            "prefix_column": self.prefix_column,
            "label": self.label,
        }


@dataclass(frozen=True, slots=True)
class SettingListColumnSpec:
    """Column specification for an `items_list` structured setting field."""

    key: str
    label: str
    type: Literal["text", "select"] = "text"
    placeholder: str | None = None
    required: bool = True
    unique: bool = False
    unique_case_insensitive: bool = False
    default: str | None = None
    options: tuple[tuple[str, str], ...] = ()
    width: str | None = None

    def __post_init__(self) -> None:
        validate_identifier(self.key, "setting list column key")

    def to_meta(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "label": self.label,
            "type": self.type,
            "placeholder": self.placeholder,
            "required": self.required,
            "unique": self.unique,
            "default": self.default,
            "options": [{"value": v, "label": lbl} for v, lbl in self.options],
            "width": self.width,
        }


@dataclass(frozen=True, slots=True)
class SettingFieldSpec:
    """Declarative setting field belonging to a data block group."""

    key: str
    label: str
    type: SettingFieldType = "text"
    secret: bool = False
    placeholder: str | None = None
    description: str | None = None
    required: bool = False
    default: str | int | float | bool | None = None
    section: str | None = None
    section_url: str | None = None
    section_description: str | None = None
    options: tuple[tuple[str, str], ...] = ()
    min_value: float | None = None
    max_value: float | None = None
    step: float | None = None
    visible_when: tuple[str, str] | None = None
    layout: str | None = None
    affects_section_secrets: bool = False
    list_columns: tuple[SettingListColumnSpec, ...] = ()
    add_button_label: str | None = None
    empty_list_text: str | None = None

    def __post_init__(self) -> None:
        validate_identifier(self.key, "setting key")
        if self.type == "items_list":
            if not self.list_columns:
                raise ValueError(f"SettingFieldSpec {self.key!r} of type 'items_list' requires list_columns")
            col_keys = [c.key for c in self.list_columns]
            if len(col_keys) != len(set(col_keys)):
                raise ValueError(f"SettingFieldSpec {self.key!r} has duplicate list_columns keys")

    @property
    def is_secret(self) -> bool:
        return self.secret or self.type == "password"

    def to_meta(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "label": self.label,
            "type": self.type,
            "secret": self.is_secret,
            "placeholder": self.placeholder,
            "description": self.description,
            "required": self.required,
            "default": self.default,
            "section": self.section,
            "section_url": self.section_url,
            "section_description": self.section_description,
            "options": [{"value": v, "label": lbl} for v, lbl in self.options],
            "min_value": self.min_value,
            "max_value": self.max_value,
            "step": self.step,
            "visible_when": (
                {"key": self.visible_when[0], "value": self.visible_when[1]}
                if self.visible_when is not None
                else None
            ),
            "layout": self.layout,
            "list_columns": [c.to_meta() for c in self.list_columns],
            "add_button_label": self.add_button_label,
            "empty_list_text": self.empty_list_text,
        }


@dataclass(frozen=True, slots=True)
class ConnectionTestResult:
    """Structured outcome of a strictly read-only connectivity & auth check."""

    ok: bool
    message: str
    details: dict[str, Any] = field(default_factory=dict)


ConnectionTestHandler = Callable[..., Awaitable[ConnectionTestResult]]


@functools.lru_cache(maxsize=128)
def _connection_test_accepts_pool(handler: ConnectionTestHandler) -> bool:
    sig = inspect.signature(handler)
    if "pool" in sig.parameters:
        return True
    params = list(sig.parameters.values())
    return any(p.kind in (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD) for p in params)


async def invoke_connection_test_handler(
    handler: ConnectionTestHandler,
    effective: dict[str, str],
    pool: asyncpg.Pool,
) -> ConnectionTestResult:
    """Invoke a 1-arg `(effective)` or DB-aware `(effective, pool=pool)` connection test handler."""
    if _connection_test_accepts_pool(handler):
        return await handler(effective, pool=pool)
    return await handler(effective)


@dataclass(frozen=True, slots=True)
class ConnectionTestSpec:
    """Declarative read-only connectivity & authentication check attached to a settings section."""

    id: str
    section: str
    handler: ConnectionTestHandler
    label: str = "Проверить связь"
    description: str | None = None

    def __post_init__(self) -> None:
        validate_identifier(self.id, "connection test id")

    def to_meta(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "section": self.section,
            "label": self.label,
            "description": self.description,
        }


GroupSettingsValidator = Callable[[asyncpg.Connection, dict[str, str]], Awaitable[None]]
GroupSettingsAfterSaveHook = Callable[[asyncpg.Connection, dict[str, str]], Awaitable[None]]


@dataclass(frozen=True, slots=True)
class GroupSettingsSpec:
    """Settings schema for an entire data block group (e.g. 'directories' / 'Справочники')."""

    group_id: str
    group_title: str
    description: str | None = None
    group_order: int = 100
    fields: tuple[SettingFieldSpec, ...] = ()
    connection_tests: tuple[ConnectionTestSpec, ...] = ()
    custom_validator: GroupSettingsValidator | None = None
    after_save_hook: GroupSettingsAfterSaveHook | None = None

    def __post_init__(self) -> None:
        validate_identifier(self.group_id, "group_id")
        keys = [f.key for f in self.fields]
        if len(keys) != len(set(keys)):
            raise ValueError(f"GroupSettingsSpec {self.group_id!r} has duplicate setting keys")

        test_ids = [ct.id for ct in self.connection_tests]
        if len(test_ids) != len(set(test_ids)):
            raise ValueError(f"GroupSettingsSpec {self.group_id!r} has duplicate connection test ids")

        known_sections = {f.section or "Основные настройки" for f in self.fields}
        for ct in self.connection_tests:
            if ct.section not in known_sections:
                raise ValueError(
                    f"ConnectionTestSpec {ct.id!r} in group {self.group_id!r} references "
                    f"unknown section {ct.section!r}"
                )

    def field_map(self) -> dict[str, SettingFieldSpec]:
        return {f.key: f for f in self.fields}

    def connection_test_map(self) -> dict[str, ConnectionTestSpec]:
        return {ct.id: ct for ct in self.connection_tests}


@dataclass(slots=True)
class CollectorContext:
    block_id: str
    schema_name: str
    pool: asyncpg.Pool
    notify_updated: Callable[..., Awaitable[int]]
    live_cache: dict[str, Any] | None = None
    data_changed: bool = True


CollectorHandler = Callable[[CollectorContext], Awaitable[int | None]]
ActionHandler = Callable[[dict[str, Any], CollectorContext], Awaitable[dict[str, Any]]]
AddParamFn = Callable[[Any], str]
ExtraWhereBuilder = Callable[[dict[str, Any], AddParamFn], list[str]]
CustomXlsxExporter = Callable[
    [asyncpg.Pool, "BlockDefinition", Any],
    Awaitable[tuple[Path, str, str, int]],
]
CustomXlsxImporter = Callable[
    [asyncpg.Pool, "BlockDefinition", bytes, str],
    Awaitable[dict[str, Any]],
]
StartupHook = Callable[
    [asyncpg.Pool],
    Awaitable[int | None],
]
ToolbarBadgesLoader = Callable[
    [asyncpg.Pool, "BlockDefinition"],
    Awaitable[dict[str, int]],
]
ToolbarOptionsLoader = Callable[..., Awaitable[dict[str, list[dict[str, Any]]]]]
ScopedTotalCountLoader = Callable[
    [asyncpg.Connection, "BlockDefinition", dict[str, Any]],
    Awaitable[int | None],
]


@functools.lru_cache(maxsize=128)
def _loader_accepts_filters(loader: ToolbarOptionsLoader) -> bool:
    sig = inspect.signature(loader)
    params = list(sig.parameters.values())
    return len(params) >= 3 or any(
        p.kind == inspect.Parameter.VAR_POSITIONAL for p in params
    )


async def invoke_toolbar_options_loader(
    loader: ToolbarOptionsLoader | None,
    pool: asyncpg.Pool,
    block: "BlockDefinition",
    custom_filters: dict[str, Any] | None = None,
) -> dict[str, list[dict[str, Any]]] | None:
    """Invoke a 2-arg `(pool, block)` or 3-arg `(pool, block, custom_filters)` toolbar options loader."""
    if loader is None:
        return None
    if _loader_accepts_filters(loader):
        return await loader(pool, block, custom_filters or {})
    return await loader(pool, block)
DynamicColumnsResolver = Callable[
    [asyncpg.Pool, "BlockDefinition", str | None],
    Awaitable[tuple[ColumnSpec, ...] | None],
]


@dataclass(frozen=True, slots=True)
class BlockViewSpec:
    """Declarative logical view (switched via toolbar dropdown) inside a single section."""

    id: str
    label: str
    table_name: str
    columns: tuple[ColumnSpec, ...]
    pk_column: str = "id"
    default_sort_column: str | None = None
    default_sort_dir: SortDirection = "asc"
    default: bool = False
    description: str | None = None
    row_highlights: tuple[RowHighlightSpec, ...] | None = None
    scope_where_builder: ExtraWhereBuilder | None = None
    scoped_total_count_loader: ScopedTotalCountLoader | None = None
    toolbar_options_loader: ToolbarOptionsLoader | None = None
    global_search_columns: tuple[str, ...] | None = None
    global_search_extra_columns: tuple[str, ...] | None = None
    global_search_placeholder: str | None = None

    def __post_init__(self) -> None:
        validate_identifier(self.id, "view id")
        validate_identifier(self.table_name, "view table name")
        validate_identifier(self.pk_column, "view pk column")
        if not self.columns:
            raise ValueError(f"View {self.id!r} must define at least one column")
        keys = [c.key for c in self.columns]
        if len(keys) != len(set(keys)):
            raise ValueError(f"View {self.id!r} has duplicate column keys")
        if self.default_sort_column is not None and self.default_sort_column not in keys:
            raise ValueError(
                f"View {self.id!r} default_sort_column {self.default_sort_column!r} not in columns"
            )
        if self.global_search_columns is not None:
            for col_name in self.global_search_columns:
                if col_name not in keys:
                    raise ValueError(
                        f"View {self.id!r} global_search_columns column {col_name!r} not in columns"
                    )
        if self.global_search_extra_columns is not None:
            for col_name in self.global_search_extra_columns:
                validate_identifier(col_name, "view global_search_extra_columns")

    def to_meta(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "label": self.label,
            "default": self.default,
            "description": self.description,
        }


@dataclass(frozen=True, slots=True)
class CollectorSpec:
    handler: CollectorHandler
    interval_seconds: float | None = None
    run_on_start: bool = False
    align_to_minute: bool = False
    on_demand_interval_seconds: float | None = None

    @property
    def is_on_demand_only(self) -> bool:
        return (
            self.interval_seconds is None
            and self.on_demand_interval_seconds is not None
            and self.on_demand_interval_seconds > 0
        )


@dataclass(frozen=True, slots=True)
class BlockDefinition:
    id: str
    title: str
    table_name: str
    columns: tuple[ColumnSpec, ...]
    pk_column: str = "id"
    schema_name: str | None = None
    group_id: str | None = None
    group: str | None = None
    group_order: int = 100
    icon: str = "table"
    order: int = 100
    description: str | None = None
    default_sort_column: str | None = None
    default_sort_dir: SortDirection = "asc"
    page_size: int = 100
    actions: tuple[ActionSpec, ...] = ()
    action_handlers: dict[str, ActionHandler] = field(default_factory=dict)
    internal_action_handlers: dict[str, ActionHandler] = field(default_factory=dict)
    toolbar_controls: tuple[ToolbarControlSpec, ...] = ()
    toolbar_badges_loader: ToolbarBadgesLoader | None = None
    toolbar_options_loader: ToolbarOptionsLoader | None = None
    row_gap: RowGapSpec | None = None
    row_highlights: tuple[RowHighlightSpec, ...] = ()
    extra_row_columns: tuple[str, ...] = ()
    scope_where_builder: ExtraWhereBuilder | None = None
    scoped_total_count_loader: ScopedTotalCountLoader | None = None
    extra_where_builder: ExtraWhereBuilder | None = None
    sort_column_overrides: dict[str, str] = field(default_factory=dict)
    collector: CollectorSpec | None = None
    migrations_dir: Path | None = None
    migrations_scope: str | None = None
    global_search_enabled: bool = True
    global_search_columns: tuple[str, ...] | None = None
    global_search_extra_columns: tuple[str, ...] = ()
    global_search_placeholder: str | None = None
    export_xlsx_enabled: bool = False
    import_xlsx_enabled: bool = False
    import_xlsx_modes: tuple[tuple[str, str], ...] = ()
    import_xlsx_hint: str | None = None
    use_cached_total_count: bool = False
    unfiltered_facets_table: str | None = None
    null_predicate_overrides: dict[str, str] = field(default_factory=dict)
    views: tuple[BlockViewSpec, ...] = ()
    custom_xlsx_exporter: CustomXlsxExporter | None = None
    import_xlsx_handler: CustomXlsxImporter | None = None
    startup_hook: StartupHook | None = None
    dynamic_columns_resolver: DynamicColumnsResolver | None = None

    def __post_init__(self) -> None:
        validate_identifier(self.id, "block id")
        validate_identifier(self.table_name, "table name")
        validate_identifier(self.pk_column, "pk column")
        if self.schema_name is not None:
            validate_identifier(self.schema_name, "schema name")
        if self.group_id is not None:
            validate_identifier(self.group_id, "group_id")
        if self.unfiltered_facets_table is not None:
            validate_identifier(self.unfiltered_facets_table, "unfiltered_facets_table")
        if not self.columns:
            raise ValueError(f"Block {self.id!r} must define at least one column")
        if self.page_size < 1:
            raise ValueError(f"Block {self.id!r} page_size must be >= 1, got {self.page_size}")

        action_ids = [a.id for a in self.actions]
        if len(action_ids) != len(set(action_ids)):
            raise ValueError(f"Block {self.id!r} has duplicate action ids")
        action_id_set = set(action_ids)
        for handler_action_id in self.action_handlers:
            if handler_action_id not in action_id_set:
                raise ValueError(
                    f"Block {self.id!r} action_handlers references unknown action {handler_action_id!r}"
                )
        for internal_action_id in self.internal_action_handlers:
            validate_identifier(internal_action_id, "internal action id")
            if internal_action_id in self.action_handlers or internal_action_id in action_id_set:
                raise ValueError(
                    f"Block {self.id!r} internal_action_handlers collides with public action {internal_action_id!r}"
                )

        control_ids = [tc.id for tc in self.toolbar_controls]
        if len(control_ids) != len(set(control_ids)):
            raise ValueError(f"Block {self.id!r} has duplicate toolbar_control ids")

        keys = [c.key for c in self.columns]
        if len(keys) != len(set(keys)):
            raise ValueError(f"Block {self.id!r} has duplicate column keys")
        if self.default_sort_column is not None and self.default_sort_column not in keys:
            raise ValueError(
                f"Block {self.id!r} default_sort_column {self.default_sort_column!r} not in columns"
            )
        if self.row_gap is not None:
            for col_name in (
                self.row_gap.from_column,
                self.row_gap.to_column,
                self.row_gap.prefix_column,
            ):
                if col_name is not None and col_name not in keys:
                    raise ValueError(
                        f"Block {self.id!r} row_gap column {col_name!r} not in columns"
                    )
        # Note: row_highlights may reference non-displayed table/view columns (e.g. `enabled`);
        # column identifier safety is enforced in RowHighlightSpec.__post_init__ via validate_identifier().
        for col_name in self.null_predicate_overrides:
            if col_name not in keys:
                raise ValueError(
                    f"Block {self.id!r} null_predicate_overrides column {col_name!r} not in columns"
                )
        for src_col, target_col in self.sort_column_overrides.items():
            if src_col not in keys:
                raise ValueError(
                    f"Block {self.id!r} sort_column_overrides column {src_col!r} not in columns"
                )
            validate_identifier(target_col, "sort_column_overrides target")
        if self.global_search_columns is not None:
            for col_name in self.global_search_columns:
                if col_name not in keys:
                    raise ValueError(
                        f"Block {self.id!r} global_search_columns column {col_name!r} not in columns"
                    )
        for col_name in self.global_search_extra_columns:
            validate_identifier(col_name, "global_search_extra_columns")
        for col_name in self.extra_row_columns:
            validate_identifier(col_name, "extra_row_columns")
        if self.views:
            view_ids = [v.id for v in self.views]
            if len(view_ids) != len(set(view_ids)):
                raise ValueError(f"Block {self.id!r} has duplicate view ids")

    @property
    def resolved_schema(self) -> str:
        return self.schema_name or f"block_{self.id}"

    @property
    def resolved_group_id(self) -> str:
        if self.group_id is not None:
            return self.group_id
        schema = self.resolved_schema
        return schema.removeprefix("block_") or self.id

    @property
    def resolved_migrations_scope(self) -> str:
        return self.migrations_scope or f"block:{self.resolved_schema}"

    @property
    def qualified_table(self) -> str:
        return f"{quote_ident(self.resolved_schema)}.{quote_ident(self.table_name)}"

    @property
    def qualified_unfiltered_facets_table(self) -> str | None:
        if self.unfiltered_facets_table is None:
            return None
        return f"{quote_ident(self.resolved_schema)}.{quote_ident(self.unfiltered_facets_table)}"

    def column_map(self) -> dict[str, ColumnSpec]:
        return {c.key: c for c in self.columns}

    def effective_searchable_columns(self) -> tuple[ColumnSpec, ...]:
        """Return visible columns participating in toolbar global search."""
        if not self.global_search_enabled:
            return ()
        if self.global_search_columns is not None:
            allowed = set(self.global_search_columns)
            return tuple(c for c in self.columns if c.key in allowed)
        return tuple(c for c in self.columns if c.searchable)

    def default_view(self) -> BlockViewSpec | None:
        if not self.views:
            return None
        for v in self.views:
            if v.default:
                return v
        return self.views[0]

    def resolve_view(self, view_id: str | None = None) -> tuple[BlockDefinition, BlockViewSpec | None]:
        """Resolve an optional logical view into an effective BlockDefinition for querying/export."""
        if not self.views:
            if view_id is not None and view_id.strip() != "":
                raise ValueError(f"Block {self.id!r} does not define logical views")
            return self, None

        if view_id is None or view_id.strip() == "":
            selected = self.default_view()
        else:
            target = view_id.strip()
            selected = next((v for v in self.views if v.id == target), None)
            if selected is None:
                allowed = ", ".join(v.id for v in self.views)
                raise ValueError(f"Unknown view {target!r} for block {self.id!r} (expected one of: {allowed})")

        assert selected is not None
        selected_col_keys = {c.key for c in selected.columns}
        same_table = selected.table_name == self.table_name
        effective_sort_overrides = {
            k: v for k, v in self.sort_column_overrides.items() if k in selected_col_keys
        }
        effective_null_overrides = (
            {k: v for k, v in self.null_predicate_overrides.items() if k in selected_col_keys}
            if same_table
            else {}
        )
        effective_row_gap = self.row_gap
        if effective_row_gap is not None:
            gap_cols = (
                effective_row_gap.from_column,
                effective_row_gap.to_column,
                effective_row_gap.prefix_column,
            )
            if not same_table or any(c is not None and c not in selected_col_keys for c in gap_cols):
                effective_row_gap = None
        if selected.global_search_columns is not None:
            effective_search_cols: tuple[str, ...] | None = selected.global_search_columns
        elif self.global_search_columns is not None:
            effective_search_cols = tuple(
                k for k in self.global_search_columns if k in selected_col_keys
            )
        else:
            effective_search_cols = None
        effective_search_extra = (
            selected.global_search_extra_columns
            if selected.global_search_extra_columns is not None
            else (
                self.global_search_extra_columns
                if same_table
                else ()
            )
        )
        effective_search_placeholder = (
            selected.global_search_placeholder
            if selected.global_search_placeholder is not None
            else self.global_search_placeholder
        )
        effective = replace(
            self,
            table_name=selected.table_name,
            columns=selected.columns,
            pk_column=selected.pk_column,
            default_sort_column=selected.default_sort_column,
            default_sort_dir=selected.default_sort_dir,
            sort_column_overrides=effective_sort_overrides,
            null_predicate_overrides=effective_null_overrides,
            row_gap=effective_row_gap,
            global_search_columns=effective_search_cols,
            global_search_extra_columns=effective_search_extra,
            global_search_placeholder=effective_search_placeholder,
            use_cached_total_count=(
                self.use_cached_total_count if same_table else False
            ),
            unfiltered_facets_table=(
                self.unfiltered_facets_table if same_table else None
            ),
            row_highlights=(
                selected.row_highlights
                if selected.row_highlights is not None
                else self.row_highlights
            ),
            extra_row_columns=self.extra_row_columns if same_table else (),
            scope_where_builder=(
                selected.scope_where_builder
                if selected.scope_where_builder is not None
                else self.scope_where_builder
            ),
            scoped_total_count_loader=(
                selected.scoped_total_count_loader
                if selected.scoped_total_count_loader is not None
                else (self.scoped_total_count_loader if same_table else None)
            ),
            toolbar_options_loader=(
                selected.toolbar_options_loader
                if selected.toolbar_options_loader is not None
                else self.toolbar_options_loader
            ),
        )
        return effective, selected

    async def resolve_effective(
        self,
        pool: asyncpg.Pool,
        view_id: str | None = None,
    ) -> tuple[BlockDefinition, BlockViewSpec | None]:
        """Resolve logical view plus any DB-backed dynamic columns for querying/meta/export."""
        effective, selected = self.resolve_view(view_id)
        if self.dynamic_columns_resolver is not None:
            resolved_cols = await self.dynamic_columns_resolver(
                pool,
                effective,
                selected.id if selected is not None else None,
            )
            if resolved_cols:
                col_keys = {c.key for c in resolved_cols}
                eff_sort = (
                    effective.default_sort_column
                    if effective.default_sort_column in col_keys
                    else None
                )
                eff_sort_overrides = {
                    k: v for k, v in effective.sort_column_overrides.items() if k in col_keys
                }
                eff_null_overrides = {
                    k: v for k, v in effective.null_predicate_overrides.items() if k in col_keys
                }
                eff_search_cols = (
                    tuple(k for k in effective.global_search_columns if k in col_keys)
                    if effective.global_search_columns is not None
                    else None
                )
                eff_row_gap = effective.row_gap
                if eff_row_gap is not None:
                    gap_cols = (
                        eff_row_gap.from_column,
                        eff_row_gap.to_column,
                        eff_row_gap.prefix_column,
                    )
                    if any(c is not None and c not in col_keys for c in gap_cols):
                        eff_row_gap = None
                effective = replace(
                    effective,
                    columns=resolved_cols,
                    default_sort_column=eff_sort,
                    sort_column_overrides=eff_sort_overrides,
                    null_predicate_overrides=eff_null_overrides,
                    global_search_columns=eff_search_cols,
                    row_gap=eff_row_gap,
                )
        return effective, selected

    def to_summary(self, state: dict[str, Any] | None = None) -> dict[str, Any]:
        st = state or {}
        return {
            "id": self.id,
            "title": self.title,
            "group_id": self.resolved_group_id,
            "group": self.group,
            "group_order": self.group_order,
            "icon": self.icon,
            "order": self.order,
            "description": self.description,
            "sync_status": st.get("sync_status", "idle"),
            "data_version": st.get("data_version", 0),
            "last_synced_at": st.get("last_synced_at"),
            "last_error": st.get("last_error"),
            "row_count_estimate": st.get("row_count_estimate", 0),
        }

    def to_meta(
        self,
        state: dict[str, Any] | None = None,
        *,
        view_id: str | None = None,
        resolved: tuple[BlockDefinition, BlockViewSpec | None] | None = None,
        toolbar_options: dict[str, list[dict[str, Any]]] | None = None,
    ) -> dict[str, Any]:
        effective, selected = resolved if resolved is not None else self.resolve_view(view_id)
        searchable_keys = {c.key for c in effective.effective_searchable_columns()}
        return {
            **self.to_summary(state),
            "pk_column": effective.pk_column,
            "page_size": effective.page_size,
            "default_sort": {
                "column": effective.default_sort_column or effective.pk_column,
                "direction": effective.default_sort_dir,
            },
            "columns": [
                {**c.to_meta(), "searchable": c.key in searchable_keys}
                for c in effective.columns
            ],
            "actions": [a.to_meta() for a in effective.actions],
            "toolbar_controls": [tc.to_meta() for tc in effective.toolbar_controls],
            "toolbar_options": toolbar_options or {},
            "row_gap": effective.row_gap.to_meta() if effective.row_gap is not None else None,
            "row_highlights": [rh.to_meta() for rh in effective.row_highlights],
            "global_search_enabled": effective.global_search_enabled,
            "global_search_placeholder": effective.global_search_placeholder,
            "export_xlsx_enabled": effective.export_xlsx_enabled,
            "import_xlsx_enabled": effective.import_xlsx_enabled,
            "import_xlsx_modes": [
                {"id": mode_id, "label": lbl} for mode_id, lbl in effective.import_xlsx_modes
            ],
            "import_xlsx_hint": effective.import_xlsx_hint,
            "active_view": selected.id if selected is not None else None,
            "views": [v.to_meta() for v in self.views],
            "dynamic_columns": self.dynamic_columns_resolver is not None,
        }
