from blocks.directories.grchc_block import GRCHC_IP_BLOCK
from blocks.directories.numbering_block import NUMBERING_RESOURCE_BLOCK
from blocks.directories.settings import DIRECTORIES_SETTINGS

# Isolated data block "Справочники" — sections (tables) under schema block_directories.
BLOCKS = [
    NUMBERING_RESOURCE_BLOCK,
    GRCHC_IP_BLOCK,
]

GROUP_SETTINGS = DIRECTORIES_SETTINGS
