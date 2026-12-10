# cluster hook protocol 1
import sys

from .cli import main

#: This module's last line: a copy cut short (an upgrade replacing the package) lacks it,
#: and the PreToolUse hook then allows nothing (`hook.complete`)
END_OF_MODULE = True

sys.exit(main())
