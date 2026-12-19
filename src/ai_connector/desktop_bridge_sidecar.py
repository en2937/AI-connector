"""Compatibility entry point; implementation lives in ai_connector.antigravity.desktop_bridge_sidecar. """
from importlib import import_module
import sys

if __name__ == "__main__":
    from pathlib import Path
    from runpy import run_path
    run_path(str(Path(__file__).resolve().parent / 'antigravity' / 'desktop_bridge_sidecar.py'), run_name="__main__")
else:
    sys.modules[__name__] = import_module('ai_connector.antigravity.desktop_bridge_sidecar')
