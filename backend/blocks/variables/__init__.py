from blocks.variables.marking_block import VARIABLES_MARKING_BLOCK
from blocks.variables.masks_block import VARIABLES_MASKS_BLOCK
from blocks.variables.oprs_networks_block import VARIABLES_OPRS_NETWORKS_BLOCK
from blocks.variables.settings import VARIABLES_SETTINGS
from blocks.variables.tariffs_block import VARIABLES_TARIFFS_BLOCK

# Isolated data block "Переменные" — sections live under schema block_variables.
BLOCKS = [
    VARIABLES_MARKING_BLOCK,
    VARIABLES_MASKS_BLOCK,
    VARIABLES_TARIFFS_BLOCK,
    VARIABLES_OPRS_NETWORKS_BLOCK,
]

GROUP_SETTINGS = VARIABLES_SETTINGS
