from blocks.itoolabs.domains_block import ITOOLABS_DOMAINS_BLOCK
from blocks.itoolabs.numbers_block import ITOOLABS_NUMBERS_BLOCK
from blocks.itoolabs.settings import ITOOLABS_SETTINGS

# Isolated data block "iTooLabs" — sections live under schema block_itoolabs.
BLOCKS = [
    ITOOLABS_DOMAINS_BLOCK,
    ITOOLABS_NUMBERS_BLOCK,
]

GROUP_SETTINGS = ITOOLABS_SETTINGS
