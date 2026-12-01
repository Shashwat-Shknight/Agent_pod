"""Compatibility alias: this module moved to ``app.rcm.bundling`` (the RCM domain package).

``frontend.bundling`` and ``app.rcm.bundling`` are the same module object, so existing imports,
attributes and monkeypatches keep working. New code imports from ``app.rcm``.
"""

import sys

from app.rcm import bundling as _module

sys.modules[__name__] = _module
