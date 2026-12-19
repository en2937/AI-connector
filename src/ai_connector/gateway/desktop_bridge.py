"""Compatibility entry point; implementation lives in ai_connector.antigravity.desktop_bridge. """
from importlib import import_module
import sys

sys.modules[__name__] = import_module('ai_connector.antigravity.desktop_bridge')
