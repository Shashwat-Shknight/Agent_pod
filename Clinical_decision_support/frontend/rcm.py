"""Compatibility alias: this module moved to ``app.rcm.engine`` (the RCM domain package).

``frontend.rcm`` and ``app.rcm.engine`` are the same module object, so existing imports,
attributes and monkeypatches keep working. New code imports from ``app.rcm``.
"""

import sys

from app.rcm import engine as _module

sys.modules[__name__] = _module
