"""Provides utility functions for deleting Pavilion working_dir files."""
import os
import shutil
from functools import partial
from pathlib import Path
from typing import List, Tuple

from flufl.lock import LockError

from pavilion import dir_db
from pavilion import groups
from pavilion.builder import (TestBuilder, _build_file_lock,
                              _build_reference_lock_path)
from pavilion.errors import LockfileError, TestRunError
from pavilion.test_run import TestAttributes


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
    used_build_paths = _get_used_build_paths(pav_cfg, tests_dir)
    filter_builds = partial(_filter_unused_builds, used_build_paths)

    for path in dir_db.select(pav_cfg, builds_dir, filter_builds)[0]:
        try:
            with _build_file_lock(_build_reference_lock_path(path), timeout=0), \
                    _build_file_lock(path.with_suffix('.lock'), timeout=0):
                if _has_live_build_references(builds_dir, path.name, tests_dir):
                    continue
                shutil.rmtree(path.as_posix())
                path.with_suffix(TestBuilder.FINISHED_SUFFIX).unlink()
        except (TimeoutError, LockfileError):
            continue
        except (OSError, LockError) as err:
            msgs.append("Could not remove build {}: {}"
                        .format(path, err))
            continue
        count += 1
        if verbose:
            msgs.append('Removed build {}.'.format(path.name))

    # Spack install trees outlive their corresponding build directories.
    # Sweep them separately, because a failed build can be moved into a
    # test run or a completed shared build can be removed before cleanup.
    spack_installs_dir = builds_dir.parent/'spack_installs'
    if spack_installs_dir.exists():
        for path in spack_installs_dir.iterdir():
            if path.name in used_build_paths or not path.is_dir():
                continue

            build_path = builds_dir/path.name
            try:
                with _build_file_lock(_build_reference_lock_path(build_path),
                                      timeout=0), \
                        _build_file_lock(build_path.with_suffix('.lock'),
                                         timeout=0):
                    if _has_live_build_references(builds_dir, path.name, tests_dir):
                        continue
                    if build_path.exists():
                        shutil.rmtree(build_path.as_posix())
                        if verbose:
                            msgs.append('Removed build {}.'
                                        .format(build_path.name))
                    try:
                        build_path.with_suffix(
                            TestBuilder.FINISHED_SUFFIX).unlink()
                    except FileNotFoundError:
                        pass
                    shutil.rmtree(path.as_posix())
            except (TimeoutError, LockfileError):
                continue
            except (OSError, LockError) as err:
                msgs.append("Could not remove build or Spack install "
                            "tree {}: {}".format(path, err))
                continue

            count += 1
            if verbose:
                msgs.append('Removed Spack install tree {}.'
                            .format(path.name))

    refs_dir = builds_dir.parent/'build_refs'
    if refs_dir.exists():
        for refs in refs_dir.iterdir():
            if not refs.is_dir():
                continue
            try:
                with _build_file_lock(
                        _build_reference_lock_path(builds_dir/refs.name),
                        timeout=0):
                    _has_live_build_references(builds_dir, refs.name, tests_dir)
            except (TimeoutError, LockfileError, FileNotFoundError):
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


def _filter_unused_builds(used_build_paths: List[Path], build_path: Path) -> bool:
    """Return whether a build is not used."""
    return build_path.name not in used_build_paths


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
        test_path = tests_dir/ref.name
        if test_path.is_dir():
            # A missing or unreadable attributes file may indicate an
            # interrupted publication; retain it until it can be inspected.
            if not (test_path/TestAttributes.ATTR_FILE_NAME).is_file():
                live = True
                continue
            try:
                if TestAttributes(test_path).build_name == name:
                    live = True
                    continue
            except (OSError, TestRunError, ValueError):
                live = True
                continue
        try:
            ref.unlink()
        except FileNotFoundError:
            pass
    if not live:
        try:
            refs.rmdir()
        except FileNotFoundError:
            pass
    return live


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
            with _build_file_lock(_build_reference_lock_path(build_path),
                                  timeout=0), \
                    _build_file_lock(path.with_suffix('.lock'), timeout=0):
                if _has_live_build_references(build_dir, path.stem, tests_dir):
                    continue
                path.unlink()
                if verbose:
                    msgs.append("Removed lingering build file {}."
                                .format(path.name))
        except (TimeoutError, LockfileError, FileNotFoundError):
            continue
        except (OSError, LockError) as err:
            msgs.append("Could not remove lingering build file {}: {}"
                        .format(path, err))


    return msgs
