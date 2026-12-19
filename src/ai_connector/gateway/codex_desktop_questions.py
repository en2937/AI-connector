"""Compatibility entry point; implementation lives in ai_connector.codex.codex_desktop_questions. """
from importlib import import_module
import sys

sys.modules[__name__] = import_module('ai_connector.codex.codex_desktop_questions')
