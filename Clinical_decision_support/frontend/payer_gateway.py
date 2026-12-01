"""Compatibility alias: this module moved to ``app.rcm.gateway`` (the RCM domain package).

``frontend.payer_gateway`` and ``app.rcm.gateway`` are the same module object, so existing imports,
attributes and monkeypatches keep working. New code imports from ``app.rcm``.
"""

import sys

from app.rcm import gateway as _module

sys.modules[__name__] = _module
