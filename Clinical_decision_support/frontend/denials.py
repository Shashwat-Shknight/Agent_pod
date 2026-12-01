"""Compatibility alias: this module moved to ``app.rcm.denials`` (the RCM domain package).

``frontend.denials`` and ``app.rcm.denials`` are the same module object, so existing imports,
attributes and monkeypatches keep working. New code imports from ``app.rcm``.
"""

import sys

from app.rcm import denials as _module

sys.modules[__name__] = _module
