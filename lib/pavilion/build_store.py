"""Filesystem protocol for shared builds.

A build's lock protects its directory, completion marker, and publication of
references from test attributes. Locks are per build name and shared across
processes and hosts. Callers must not remove lock files themselves.
"""

import re
import shutil
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from flufl.lock import Lock


_LOCKS = {}
_LOCKS_GUARD = threading.Lock()


class BuildStore:
    """Manage the durable files for one shared build."""

    FINISHED_SUFFIX = '.finished'
    NAME_PATTERN = re.compile(r'[0-9a-f]{16}\Z')

    @classmethod
    def valid_name(cls, name: str) -> bool:
        """Return whether a name identifies a shared build."""
        return cls.NAME_PATTERN.fullmatch(name) is not None

    def __init__(self, path: Path) -> None:
        self.path = path
        self.finished_path = path.with_suffix(self.FINISHED_SUFFIX)
        self.lock_path = path.parent / (path.name + '.lock')

    @contextmanager
    def lock(self) -> Iterator[None]:
        """Serialize operations on this build and renew long-lived locks."""
        key = str(self.lock_path.absolute())
        with _LOCKS_GUARD:
            local_lock = _LOCKS.setdefault(key, threading.Lock())
        with local_lock:
            with Lock(self.lock_path, lifetime=60) as file_lock:
                stop = threading.Event()

                def refresh():
                    while not stop.wait(10):
                        file_lock.refresh()

                thread = threading.Thread(target=refresh, daemon=True)
                thread.start()
                try:
                    yield
                finally:
                    stop.set()
                    thread.join()

    def is_finished(self) -> bool:
        """Return whether both the marker and build directory exist."""
        return self.finished_path.exists() and self.path.is_dir()

    def clear_marker(self) -> None:
        """Remove the completion marker if it exists."""
        try:
            self.finished_path.unlink()
        except FileNotFoundError:
            pass

    def publish(self) -> None:
        """Mark a successfully completed build as available for reuse."""
        self.finished_path.touch()

    def remove(self) -> None:
        """Remove the marker before the build, preserving it on marker error."""
        self.clear_marker()
        if self.path.exists():
            shutil.rmtree(str(self.path))
