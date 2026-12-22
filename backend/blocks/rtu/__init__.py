from blocks.rtu.calls_block import RTU_CALLS_BLOCK
from blocks.rtu.equipment_block import RTU_EQUIPMENT_BLOCK
from blocks.rtu.registrations_block import RTU_REGISTRATIONS_BLOCK
from blocks.rtu.settings import RTU_SETTINGS

# Isolated data block "Софтсвитч РТУ" — sections live under schema block_rtu.
BLOCKS = [
    RTU_EQUIPMENT_BLOCK,
    RTU_REGISTRATIONS_BLOCK,
    RTU_CALLS_BLOCK,
]

GROUP_SETTINGS = RTU_SETTINGS
