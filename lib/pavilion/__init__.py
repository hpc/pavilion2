"""Perform basic module initialization tasks."""

import sys
from importlib.machinery import ModuleSpec
from pathlib import Path
from pkgutil import extend_path
from types import ModuleType

# Prefer Pavilion's bundled lock package while allowing other flufl namespace
# members to be discovered on the user's Python path.
if 'flufl' not in sys.modules:
    _flufl = ModuleType('flufl')
    _flufl.__path__ = extend_path(
        [str(Path(__file__).resolve().parent.parent/'flufl')], 'flufl')
    _flufl.__package__ = 'flufl'
    _flufl.__spec__ = ModuleSpec('flufl', loader=None, is_package=True)
    _flufl.__spec__.submodule_search_locations = _flufl.__path__
    sys.modules['flufl'] = _flufl

from .schedulers.config import ScheduleConfig as _ScheduleConfig
from .test_config import file_format as _file_format
from .config import PavConfig

# This only needs to be done once, and module load time is a reasonable time for it.

_file_format.TestConfigLoader.SCHEDULE_CLASS = _ScheduleConfig
