from __future__ import annotations

import importlib
import logging
import pkgutil
from pathlib import Path
from typing import Any, Iterable

from app.core.block_contract import BlockDefinition, GroupSettingsSpec, SettingFieldSpec
from app.core.schedule_settings import build_collector_schedule_fields

logger = logging.getLogger(__name__)


class BlockRegistry:
    """Registry and auto-discovery loader for isolated data block packages under backend/blocks/."""

    def __init__(self) -> None:
        self._blocks: dict[str, BlockDefinition] = {}
        self._group_settings: dict[str, GroupSettingsSpec] = {}

    def register(self, block: BlockDefinition) -> None:
        if block.id in self._blocks:
            raise ValueError(f"Duplicate block registration for id={block.id!r}")
        self._blocks[block.id] = block
        logger.info(
            "Registered section %r (group=%r, schema=%s, table=%s)",
            block.id,
            block.group,
            block.resolved_schema,
            block.table_name,
        )

    def register_many(self, blocks: Iterable[BlockDefinition]) -> None:
        for block in blocks:
            self.register(block)

    def register_group_settings(self, spec: GroupSettingsSpec) -> None:
        self._group_settings[spec.group_id] = spec
        logger.info(
            "Registered group settings for %r (%s, %d field(s))",
            spec.group_id,
            spec.group_title,
            len(spec.fields),
        )

    def get_group_blocks(self, group_id: str) -> list[BlockDefinition]:
        return [b for b in self.list_blocks() if b.resolved_group_id == group_id]

    def get_group_settings(self, group_id: str) -> GroupSettingsSpec | None:
        explicit = self._group_settings.get(group_id)
        group_blocks = self.get_group_blocks(group_id)
        if explicit is None and not group_blocks:
            return None

        base_fields: list[SettingFieldSpec] = list(explicit.fields) if explicit is not None else []
        existing_keys = {f.key for f in base_fields}

        # Automatically expose auto-download timing settings for every collector section in the group
        for block in group_blocks:
            for field in build_collector_schedule_fields(block):
                if field.key not in existing_keys:
                    base_fields.append(field)
                    existing_keys.add(field.key)

        if explicit is not None:
            return GroupSettingsSpec(
                group_id=explicit.group_id,
                group_title=explicit.group_title,
                description=explicit.description,
                group_order=explicit.group_order,
                fields=tuple(base_fields),
                connection_tests=explicit.connection_tests,
                custom_validator=explicit.custom_validator,
                after_save_hook=explicit.after_save_hook,
            )

        first = group_blocks[0]
        return GroupSettingsSpec(
            group_id=group_id,
            group_title=first.group or first.title,
            group_order=first.group_order,
            fields=tuple(base_fields),
        )

    def list_groups(self) -> list[dict[str, Any]]:
        """Return all registered data block groups (including settings-only groups with no sections yet)."""
        by_id: dict[str, dict[str, Any]] = {}
        for spec in self._group_settings.values():
            by_id[spec.group_id] = {
                "id": spec.group_id,
                "title": spec.group_title,
                "order": spec.group_order,
                "description": spec.description,
            }
        for block in self.list_blocks():
            gid = block.resolved_group_id
            if gid not in by_id:
                by_id[gid] = {
                    "id": gid,
                    "title": block.group or block.title,
                    "order": block.group_order,
                    "description": None,
                }
            else:
                if block.group_order < by_id[gid]["order"]:
                    by_id[gid]["order"] = block.group_order
                if block.group and not by_id[gid]["title"]:
                    by_id[gid]["title"] = block.group
        return sorted(
            by_id.values(),
            key=lambda g: (g["order"], (g["title"] or "").lower(), g["id"]),
        )

    def unregister(self, block_id: str) -> None:
        self._blocks.pop(block_id, None)

    def get(self, block_id: str) -> BlockDefinition | None:
        return self._blocks.get(block_id)

    def list_blocks(self) -> list[BlockDefinition]:
        return sorted(
            self._blocks.values(),
            key=lambda b: (b.group_order, (b.group or "").lower(), b.order, b.title.lower(), b.id),
        )

    def _register_from_module(self, module: object) -> bool:
        settings_obj = getattr(module, "GROUP_SETTINGS", None)
        if isinstance(settings_obj, GroupSettingsSpec):
            self.register_group_settings(settings_obj)
        else:
            settings_fn = getattr(module, "register_group_settings", None)
            if callable(settings_fn):
                produced_settings = settings_fn()
                if isinstance(produced_settings, GroupSettingsSpec):
                    self.register_group_settings(produced_settings)

        blocks_list = getattr(module, "BLOCKS", None)
        if isinstance(blocks_list, (list, tuple)):
            registered = False
            for item in blocks_list:
                if isinstance(item, BlockDefinition):
                    self.register(item)
                    registered = True
            if registered:
                return True

        register_many_fn = getattr(module, "register_blocks", None)
        if callable(register_many_fn):
            produced = register_many_fn()
            if isinstance(produced, (list, tuple)):
                for item in produced:
                    if isinstance(item, BlockDefinition):
                        self.register(item)
                return True

        block_obj = getattr(module, "BLOCK", None)
        if isinstance(block_obj, BlockDefinition):
            self.register(block_obj)
            return True

        register_fn = getattr(module, "register_block", None)
        if callable(register_fn):
            produced = register_fn()
            if isinstance(produced, BlockDefinition):
                self.register(produced)
                return True

        return False

    def discover(self, package_name: str = "blocks") -> None:
        """Auto-import subpackages in backend/blocks/ exposing BLOCKS, BLOCK, or register_block(s)."""
        try:
            pkg = importlib.import_module(package_name)
        except ModuleNotFoundError:
            logger.info("Blocks package %r not found; starting with empty registry", package_name)
            return

        pkg_paths = getattr(pkg, "__path__", None)
        if not pkg_paths:
            return

        for module_info in pkgutil.iter_modules(pkg_paths):
            if module_info.name.startswith("_"):
                continue
            full_name = f"{package_name}.{module_info.name}"
            module = importlib.import_module(full_name)

            if self._register_from_module(module):
                continue

            # Also support `<block_pkg>/block.py` convention
            block_submodule_path = Path(pkg_paths[0]) / module_info.name / "block.py"
            if block_submodule_path.exists():
                sub = importlib.import_module(f"{full_name}.block")
                self._register_from_module(sub)


registry = BlockRegistry()
