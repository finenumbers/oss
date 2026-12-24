from __future__ import annotations

from blocks.numbering.free_block import NUMBERING_FREE_BLOCK
from blocks.numbering.purchased_block import NUMBERING_PURCHASED_BLOCK
from blocks.numbering.settings import NUMBERING_SETTINGS
from blocks.numbering.sync_block import NUMBERING_SYNC_BLOCK

GROUP_SETTINGS = NUMBERING_SETTINGS

BLOCKS = (
    NUMBERING_FREE_BLOCK,
    NUMBERING_PURCHASED_BLOCK,
    NUMBERING_SYNC_BLOCK,
)

__all__ = [
    "BLOCKS",
    "GROUP_SETTINGS",
    "NUMBERING_FREE_BLOCK",
    "NUMBERING_PURCHASED_BLOCK",
    "NUMBERING_SETTINGS",
    "NUMBERING_SYNC_BLOCK",
]
