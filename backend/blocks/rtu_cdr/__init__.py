from __future__ import annotations

from blocks.rtu_cdr.details_block import RTU_CDR_DETAILS_BLOCK
from blocks.rtu_cdr.marking_block import RTU_CDR_MARKING_BLOCK
from blocks.rtu_cdr.raw_block import RTU_CDR_RAW_BLOCK
from blocks.rtu_cdr.settings import RTU_CDR_SETTINGS

GROUP_SETTINGS = RTU_CDR_SETTINGS
BLOCKS = (RTU_CDR_DETAILS_BLOCK, RTU_CDR_MARKING_BLOCK, RTU_CDR_RAW_BLOCK)
