"""Spawn-safe result parsing worker initialization."""

import importlib

_INITIALIZED = False


def process(args):
    """Initialize configured plugins once per worker and parse a file.

    Initialization happens inside the task so errors propagate through the
    pool instead of repeatedly restarting failed initializer processes.
    """
    global _INITIALIZED  # pylint: disable=global-statement
    pav_cfg, file_args = args
    if not _INITIALIZED:
        importlib.import_module('pavilion.plugins').initialize_plugins(pav_cfg)
        _INITIALIZED = True
    return importlib.import_module('pavilion.result.parse').process_file(file_args)
