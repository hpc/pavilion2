"""Provides utility functions for deleting Pavilion working_dir files."""
import os
from pathlib import Path
from typing import List, Tuple

from pavilion import dir_db
from pavilion import groups
from pavilion.build_store import BuildStore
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
    for path in builds_dir.iterdir():
        if not path.is_dir() or not BuildStore.valid_name(path.name):
            continue
        store = BuildStore(path)
        with store.lock():
            if not path.is_dir():
                continue
            if path.name in _get_used_build_paths(pav_cfg, tests_dir):
                continue
            try:
                store.remove()
            except OSError as err:
                msgs.append("Could not remove build {}: {}".format(path, err))
                continue
            count += 1
            if verbose:
                msgs.append('Removed build {}.'.format(path.name))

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


def _get_used_build_paths(pav_cfg, tests_dir: Path) -> set:
    """Generate a set of all build paths currently used by one or more test
    runs."""

    used_builds = set()

    for path in dir_db.select(pav_cfg, tests_dir).paths:
        build_name = TestAttributes(path).build_name
        if build_name is not None:
            used_builds.add(build_name)
        link = path/'build_origin'
        if link.is_symlink():
            try:
                used_builds.add(Path(os.readlink(str(link))).name)
            except FileNotFoundError:
                pass

    return used_builds


def delete_lingering_build_files(pav_cfg, build_dir: Path, tests_dir: Path,
                                 verbose: bool = False):
    """
    Delete any lingering build related files that don't get handled in
    delete_builds. Remove unused temporary build logs. Lock files are managed
    by the locking library and must not be removed here.

    :param pav_cfg: The pavilion config.
    :param build_dir:  Path to the pavilion builds directory.
    :param tests_dir: Path to the pavilion test_runs directory.
    :param verbose: Print output
    """

    msgs = []
    for path in build_dir.iterdir():
        # Lock files are managed by flufl.lock; unlinking one could break an
        # active build's exclusion. Only clean up temporary build logs.
        if not path.name.endswith('.log') or path.is_dir():
            continue
        store = BuildStore(path.with_suffix(''))
        with store.lock():
            if store.path.name in _get_used_build_paths(pav_cfg, tests_dir):
                continue
            try:
                path.unlink()
            except FileNotFoundError:
                continue
            if verbose:
                msgs.append("Removed lingering build file {}."
                            .format(path.name))

    return msgs
