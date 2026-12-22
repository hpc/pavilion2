"""Provides utility functions for deleting Pavilion working_dir files."""
import errno
import os
import shutil
import time
import uuid
from bisect import bisect_right
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import List, Tuple

from flufl.lock import LockError
from flufl.lock._lockfile import CLOCK_SLOP

from pavilion import dir_db
from pavilion import groups
from pavilion import utils
from pavilion.builder import (TestBuilder, _build_file_lock,
                              _build_reference_lock_path)
from pavilion.errors import LockfileError, LockTimeoutError, TestRunError
from pavilion.test_run import TestAttributes
from pavilion.test_ids import TestID

_STAGING_PREFIX = '.pav-clean-'
_REFERENCE_SWEEP_BATCH_SIZE = 32


@contextmanager
def _cleanup_file_lock(path: Path):
    """Try a build lock and diagnose a lease that appears expired."""
    with ExitStack() as stack:
        try:
            stack.enter_context(_build_file_lock(path, timeout=0))
        except LockTimeoutError as err:
            try:
                expired = (path.stat().st_mtime + CLOCK_SLOP.total_seconds()
                           < time.time())
            except FileNotFoundError:
                expired = False
            if expired:
                raise LockfileError(
                    "Build lock {} appears expired but may still be in use. "
                    "Verify its owner has stopped before removing the lock "
                    "and its claim file.".format(path)) from err
            raise
        yield


def _report_expired_lock(msgs: List[str], err: LockfileError) -> None:
    """Report each blocked lock once per cleanup pass."""
    message = str(err)
    if message not in msgs:
        msgs.append(message)


def _stage_build_artifacts(build_path: Path, spack_path: Path = None):
    """Move unused artifacts aside while their build locks are held."""
    marker = build_path.with_suffix(TestBuilder.FINISHED_SUFFIX)
    paths = [marker, build_path]
    if spack_path is not None:
        paths.append(spack_path)
    staged = []
    try:
        for path in paths:
            dest = path.parent/(_STAGING_PREFIX + build_path.name + '--' +
                                uuid.uuid4().hex)
            try:
                path.rename(dest)
            except FileNotFoundError:
                continue
            staged.append((path, dest))
    except OSError as err:
        build_restore_failed = False
        rollback_errors = []
        for original, dest in reversed(staged):
            if original == marker and build_restore_failed:
                continue
            try:
                dest.rename(original)
            except OSError as rollback_err:
                rollback_errors.append(str(rollback_err))
                if original == build_path:
                    build_restore_failed = True
        if rollback_errors:
            raise OSError("{}; rollback failed: {}"
                          .format(err, '; '.join(rollback_errors))) from err
        raise
    return [dest for _, dest in staged]


def _remove_staged(paths, msgs) -> bool:
    """Remove staged artifacts safely alongside another cleaner."""
    def ignore_missing(_function, _path, exc_info):
        # Another cleaner may have removed this child since it was scanned.
        if not isinstance(exc_info[1], FileNotFoundError):
            raise exc_info[1]

    removed = True
    for path in paths:
        try:
            if path.is_dir() and not path.is_symlink():
                shutil.rmtree(path.as_posix(), onerror=ignore_missing)
            else:
                path.unlink()
            # An ignored missing entry is success only when the root is gone.
            if path.exists() or path.is_symlink():
                raise OSError("staged artifact remains after removal")
        except FileNotFoundError as err:
            try:
                path.lstat()
            except FileNotFoundError:
                continue
            except OSError as stat_err:
                msgs.append("Could not inspect staged build artifact {}: {}"
                            .format(path, stat_err))
                removed = False
                continue
            msgs.append("Could not remove staged build artifact {}: {}"
                        .format(path, err))
            removed = False
        except OSError as err:
            msgs.append("Could not remove staged build artifact {}: {}"
                        .format(path, err))
            removed = False
    return removed


def _remove_abandoned_staged(parent: Path, builds_dir: Path, msgs):
    """Remove artifacts left staged by an interrupted cleanup."""
    try:
        paths = list(parent.iterdir())
    except FileNotFoundError:
        return
    for path in paths:
        if not path.name.startswith(_STAGING_PREFIX):
            continue
        name, separator, token = path.name[len(_STAGING_PREFIX):].rpartition('--')
        if not separator or len(token) != 32 or not name:
            continue
        if any(char not in '0123456789abcdef' for char in token):
            continue
        build_path = builds_dir/name
        try:
            # A cleaner still staging or rolling back holds these locks.
            with _cleanup_file_lock(_build_reference_lock_path(build_path)), \
                    _cleanup_file_lock(build_path.with_suffix('.lock')):
                pass
        except (LockTimeoutError, FileNotFoundError):
            continue
        except LockfileError as err:
            _report_expired_lock(msgs, err)
            continue
        except (OSError, LockError) as err:
            msgs.append("Could not check staged build artifact {}: {}"
                        .format(path, err))
            continue
        _remove_staged([path], msgs)


def delete_tests(pav_cfg, id_dir: Path, filter_func, verbose: bool = False):
    """Delete tests using the dir_db 'filter' function"""

    if filter_func is None:
        filter_func = dir_db.default_filter
    return dir_db.delete(pav_cfg, id_dir, filter_func,
                         transform=TestAttributes,
                         verbose=verbose)


def _delete_series_filter(path: Path) -> bool:
    """True if the series does not have any valid symlinked tests."""

    for test_path in path.iterdir():
        if (test_path.is_symlink() and
                test_path.exists() and
                test_path.resolve().exists()):
            return False

    return True


def delete_series(pav_cfg, id_dir: Path, verbose: bool = False) -> int:
    """Delete series if all associated tests have been deleted."""

    return dir_db.delete(pav_cfg, id_dir, _delete_series_filter, verbose=verbose)


def delete_unused_builds(pav_cfg, builds_dir: Path, tests_dir: Path, verbose: bool = False):
    """Delete all build directories that are unused by any test run.

    :param pav_cfg: The pavilion config.
    :param builds_dir: Path to the pavilion builds directory.
    :param tests_dir: Path to the pavilion test_runs directory.
    :param verbose: Bool to determine if verbose output or not.
    """

    count = 0
    msgs = []
    spack_installs_dir = builds_dir.parent/'spack_installs'
    _remove_abandoned_staged(builds_dir, builds_dir, msgs)
    _remove_abandoned_staged(spack_installs_dir, builds_dir, msgs)
    used_build_paths = _get_used_build_paths(pav_cfg, tests_dir)

    for path in builds_dir.iterdir():
        # Build hashes are shorter than test IDs. Keep selecting legacy
        # test-ID-shaped build names as well.
        if (not path.is_dir() or path.name in used_build_paths or
                not (utils.is_hash(path.name, TestBuilder.BUILD_HASH_BYTES * 2)
                     or TestID.is_valid_id(path.name))):
            continue
        try:
            with _cleanup_file_lock(_build_reference_lock_path(path)), \
                    _cleanup_file_lock(path.with_suffix('.lock')):
                if not path.is_dir():
                    continue
                if _has_live_build_references(builds_dir, path.name, tests_dir):
                    continue
                staged = _stage_build_artifacts(
                    path, spack_installs_dir/path.name)
        except LockTimeoutError:
            continue
        except LockfileError as err:
            _report_expired_lock(msgs, err)
            continue
        except (OSError, LockError) as err:
            msgs.append("Could not remove build {}: {}"
                        .format(path, err))
            continue
        if not _remove_staged(staged, msgs):
            continue
        count += 1
        if verbose:
            msgs.append('Removed build {}.'.format(path.name))

    # Spack install trees outlive their corresponding build directories.
    # Sweep them separately, because a failed build can be moved into a
    # test run or a completed shared build can be removed before cleanup.
    if spack_installs_dir.exists():
        for path in spack_installs_dir.iterdir():
            if (path.name.startswith(_STAGING_PREFIX) or path.name in used_build_paths
                    or not path.is_dir()):
                continue

            build_path = builds_dir/path.name
            try:
                with _cleanup_file_lock(_build_reference_lock_path(build_path)), \
                        _cleanup_file_lock(build_path.with_suffix('.lock')):
                    if not path.is_dir():
                        continue
                    if _has_live_build_references(builds_dir, path.name, tests_dir):
                        continue
                    had_build = build_path.exists()
                    staged = _stage_build_artifacts(build_path, path)
            except LockTimeoutError:
                continue
            except LockfileError as err:
                _report_expired_lock(msgs, err)
                continue
            except (OSError, LockError) as err:
                msgs.append("Could not remove build or Spack install "
                            "tree {}: {}".format(path, err))
                continue

            if not _remove_staged(staged, msgs):
                continue
            count += 1
            if verbose:
                if had_build:
                    msgs.append('Removed build {}.'.format(build_path.name))
                msgs.append('Removed Spack install tree {}.'
                            .format(path.name))

    refs_dir = builds_dir.parent/'build_refs'
    if refs_dir.exists():
        for refs in refs_dir.iterdir():
            if not refs.is_dir():
                continue
            try:
                _prune_build_references(builds_dir, refs, tests_dir)
            except (LockTimeoutError, FileNotFoundError):
                continue
            except LockfileError as err:
                _report_expired_lock(msgs, err)
                continue
            except (OSError, LockError) as err:
                msgs.append("Could not clean build references {}: {}"
                            .format(refs, err))

    return count, msgs


def clean_groups(pav_cfg) -> Tuple[int, List[str]]:
    """Remove members that no longer exist from groups, and delete empty groups.
    Returns the number of groups deleted and a list of error messages."""

    groups_dir = pav_cfg.working_dir/groups.TestGroup.GROUPS_DIR

    if not groups_dir.exists():
        return 0, []

    msgs = []
    deleted = 0
    for group_path in groups_dir.iterdir():
        group = groups.TestGroup(pav_cfg, group_path.name)
        for error in group.clean():
            msgs.append(error.pformat())
        if not group.exists():
            deleted += 1

    return deleted, msgs


def _has_live_build_references(builds_dir: Path, name: str,
                               tests_dir: Path) -> bool:
    """Check references under their reference lock; prune stale ones."""
    refs = builds_dir.parent/'build_refs'/name
    try:
        entries = list(refs.iterdir())
    except FileNotFoundError:
        return False

    live = False
    for ref in entries:
        if _reference_is_live(ref, name, tests_dir):
            live = True
    if not live:
        try:
            refs.rmdir()
        except FileNotFoundError:
            pass
        _remove_reference_cursor(builds_dir, name)
    return live


def _reference_is_live(ref: Path, name: str, tests_dir: Path) -> bool:
    """Check one reference under its lock and remove it if stale."""
    test_path = tests_dir/ref.name
    if test_path.is_dir():
        # Unreadable attributes may indicate an interrupted publication.
        if not (test_path/TestAttributes.ATTR_FILE_NAME).is_file():
            return True
        try:
            if TestAttributes(test_path).build_name == name:
                return True
        except (OSError, TestRunError, ValueError):
            return True
    try:
        ref.unlink()
    except FileNotFoundError:
        pass
    return False


def _reference_cursor_path(builds_dir: Path, name: str) -> Path:
    """Return the sweep cursor protected by the build's reference lock."""
    return builds_dir/(name + '.refs.cursor')


def _remove_reference_cursor(builds_dir: Path, name: str) -> None:
    """Discard the sweep cursor when the reference directory is gone."""
    try:
        _reference_cursor_path(builds_dir, name).unlink()
    except FileNotFoundError:
        pass


def _prune_build_references(builds_dir: Path, refs: Path,
                            tests_dir: Path) -> None:
    """Prune references in batches, recording progress under their lock."""
    # Enumeration is outside the lock. Revalidate each entry under the lock.
    entries = sorted(ref.name for ref in refs.iterdir())
    lock_path = _build_reference_lock_path(builds_dir/refs.name)
    cursor_path = _reference_cursor_path(builds_dir, refs.name)
    offset = 0
    ordered = None
    while offset < len(entries):
        with _cleanup_file_lock(lock_path):
            if not refs.is_dir():
                return
            if ordered is None:
                try:
                    cursor = cursor_path.read_text()
                except FileNotFoundError:
                    cursor = ''
                start = bisect_right(entries, cursor)
                ordered = entries[start:] + entries[:start]
            batch = ordered[offset:offset + _REFERENCE_SWEEP_BATCH_SIZE]
            for name in batch:
                _reference_is_live(refs/name, refs.name, tests_dir)
            cursor_path.write_text(batch[-1])
            offset += len(batch)
    # Publishers hold the same lock while creating references.
    with _cleanup_file_lock(lock_path):
        try:
            refs.rmdir()
        except FileNotFoundError:
            _remove_reference_cursor(builds_dir, refs.name)
        except OSError as err:
            if err.errno not in (errno.ENOTEMPTY, errno.EEXIST):
                raise
        else:
            _remove_reference_cursor(builds_dir, refs.name)


def _get_used_build_paths(pav_cfg, tests_dir: Path) -> set:
    """Generate a set of all build paths currently used by one or more test
    runs."""

    used_builds = set()

    for path in dir_db.select(pav_cfg, tests_dir).paths:
        # The saved build name is available even if a build failed or the
        # shared build directory has since been removed.
        build_name = TestAttributes(path).build_name
        if build_name is not None:
            used_builds.add(build_name)
            continue

        # Retain compatibility with older test runs that only record their
        # builder through a build_origin symlink. Read the link itself so a
        # broken symlink still protects the associated Spack install tree.
        build_origin_symlink = path/'build_origin'
        if build_origin_symlink.is_symlink():
            try:
                used_builds.add(Path(os.readlink(
                    build_origin_symlink.as_posix())).name)
            except OSError:
                pass

    return used_builds


def delete_lingering_build_files(pav_cfg, build_dir: Path, tests_dir: Path,
                                 verbose: bool = False):
    """
    Delete any lingering build related files that don't get handled in
    delete_builds. Mainly used to remove .log files that are
    associated with build hash dirs that do not exist.

    :param pav_cfg: The pavilion config.
    :param build_dir:  Path to the pavilion builds directory.
    :param tests_dir: Path to the pavilion test_runs directory.
    :param verbose: Print output
    """

    msgs = []
    used_build_paths = _get_used_build_paths(pav_cfg, tests_dir)
    for path in build_dir.iterdir():
        # Not responsible for deleting build hash directories.
        if path.is_dir():
            continue
        # Don't remove anything associated with a used build hash.
        if path.stem in used_build_paths:
            continue

        # Lock files must only be removed by their owner. A snapshot of test
        # runs cannot establish that a lock is unused.
        if not path.name.endswith('.log'):
            continue
        try:
            build_path = build_dir/path.stem
            with _cleanup_file_lock(_build_reference_lock_path(build_path)), \
                    _cleanup_file_lock(path.with_suffix('.lock')):
                if _has_live_build_references(build_dir, path.stem, tests_dir):
                    continue
                path.unlink()
                if verbose:
                    msgs.append("Removed lingering build file {}."
                                .format(path.name))
        except (LockTimeoutError, FileNotFoundError):
            continue
        except LockfileError as err:
            _report_expired_lock(msgs, err)
            continue
        except (OSError, LockError) as err:
            msgs.append("Could not remove lingering build file {}: {}"
                        .format(path, err))


    return msgs
