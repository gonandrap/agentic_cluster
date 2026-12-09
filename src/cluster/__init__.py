# cluster hook protocol 1
"""cluster: one order, one cluster of Claude Code background sessions (docs/design.md)"""

__version__ = "0.1.0"

#: The contract version every payload carries (design section 2)
CONTRACT = 1

#: This module's last line: a copy cut short (an upgrade replacing the package) lacks it,
#: and the PreToolUse hook then allows nothing (`hook.complete`)
END_OF_MODULE = True
