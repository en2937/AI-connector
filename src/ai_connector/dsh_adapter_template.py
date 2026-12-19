"""Compatibility entry point; implementation lives in ai_connector.deepseek_harness.dsh_adapter_template. """
from importlib import import_module
import sys

sys.modules[__name__] = import_module('ai_connector.deepseek_harness.dsh_adapter_template')
