import platform

# BB AI-64 is 64-bit, BBB is 32-bit.
_BOARD = "ai64" if platform.machine() == "aarch64" else "bbb"
DEFAULT_CONFIG = "driver/pin_switching_mappings.%s.json" % _BOARD
