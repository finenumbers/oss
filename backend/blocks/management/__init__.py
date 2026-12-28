from __future__ import annotations

from blocks.management.rtu_actions_block import MANAGEMENT_RTU_ACTIONS_BLOCK
from blocks.management.rtu_descriptions_block import MANAGEMENT_DESCRIPTION_BLOCK
from blocks.management.rtu_numbers_block import MANAGEMENT_RTU_NUMBERS_BLOCK
from blocks.management.settings import MANAGEMENT_SETTINGS

BLOCKS = [
    MANAGEMENT_RTU_NUMBERS_BLOCK,
    MANAGEMENT_DESCRIPTION_BLOCK,
    MANAGEMENT_RTU_ACTIONS_BLOCK,
]
GROUP_SETTINGS = MANAGEMENT_SETTINGS
