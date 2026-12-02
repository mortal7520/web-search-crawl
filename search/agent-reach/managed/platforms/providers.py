"""Compatibility import; implementation lives in Agent Reach's installed package."""
import importlib
from pathlib import Path
import sys

_source = Path(__file__).resolve().parents[2]
if (_source / 'agent_reach/reading/__init__.py').is_file():
    sys.path.insert(0, str(_source))
_module = importlib.import_module('agent_reach.reading.providers')
sys.modules[__name__] = _module
