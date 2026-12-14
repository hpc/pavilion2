"""This module contains a variety of helper functions that implement
common tasks, like command-line output and date formatting. These should
generally be used to help make Pavilion consistent across its code and
plugins.
"""

import argparse
import datetime as dt
import multiprocessing.pool
import os
import re
import shutil
import subprocess
import textwrap
import zipfile
import string
from pathlib import Path
from typing import Iterator, Union, TextIO, List, Dict, Optional, Iterable


class WrappedFormatter(argparse.HelpFormatter):

    def _split_lines(self, text: str, width: int):
        """Preserve newlines when splitting lines."""
        all_lines = []

        lines = text.split('\n')
        for line in lines:
            all_lines.extend(textwrap.wrap(line, width))
        return all_lines

    def _fill_text(self, text: str, width: int, indent: int):
        """Preserve newlines when filling text."""

        all_lines = []

        for line in text.split('\n'):
            all_lines.extend(textwrap.wrap(line, width,
                                           initial_indent=indent,
                                           subsequent_indent=indent))
        return '\n'.join(all_lines)


DIGITS = string.digits + string.ascii_letters

def int_to_base(val: int, base: int) -> str:
    """Convert an integer to an arbitrary base."""

    if base > len(DIGITS):
        raise ValueError(f"Unsupported base: {base}.")

    digits = []

    if val < 0:
        sign = "-"
    else:
        sign = ""

    while val > 0:
        val, digit = divmod(val, base)
        digits.append(DIGITS[digit])

    digits.append(sign)
    digits.reverse()

    return "".join(digits)

def glob_to_re(glob):
    """Translate the given glob to one that is compatible with (extended) grep.
    Note that the given RE, in order to be completely correct, must be bounded by
    '^', '$', or other characters."""

    glob = glob.replace('.', '\\.')
    glob = glob.replace('?', '.')
    glob = glob.replace('*', '.*')
    # Glob sequences are the same, except the inversion characters is different.
    glob = glob.replace('[!', '[^')
    # TODO: If there's a dash in a glob sequence, that will break

    return glob


def is_int(val: str):
    """Return true if the given string value is an integer."""

    # isdigit, isnumeric and similar accept all kinds of weird unicode, like roman numerals.

    # An empty string is not an int
    if not val:
        return False

    for char in val:
        if char not in '0123456789':
            return False

    return True

def is_hash(val: str, hash_len: int) -> bool:
    """Return true if the given string value is a hexidecimal hash."""

    try:
        int(val, 16)
    except ValueError:
        return False

    return len(val) == hash_len

def str_bool(val):
    """Returns true if the string value is the string 'true' with allowances
    for capitalization."""

    if isinstance(val, str) and val.lower() == 'true':
        return True
    elif isinstance(val, bool):
        return val
    else:
        return False


def dir_contains(file, directory, symlink_ok: bool = False):
    """Check if 'file' is or is contained by 'directory'. Both file and directory
    are first resolved to their true path.

    :
    param file: The file to check.
    :param directory: The directory the file must be in.
    :param symlink_ok: Allow the final path component to be a symlink, regardless
        of where it points.
    """

    file = Path(file)
    try:
        if file.is_symlink() and symlink_ok:
            file = file.parent.resolve() / file.name
        else:
            file = file.resolve()
    except OSError:
        return False

    try:
        directory = Path(directory).resolve()
    except OSError:
        return False

    while file.parent != file:
        if file == directory:
            return True
        file = file.parent
    return False


def owner(path: Path) -> str:
    """Safely get the owner of a file, even if that user isn't known."""

    try:
        return path.owner()
    except KeyError:
        try:
            uid = path.stat().st_uid
        except OSError:
            uid = 'no_uid'
        return "<unknown user '{}'>".format(uid)


def make_umask_filtered_copystat(umask: int):
    """Create a 'copystat' function that first applies a umask to any permissions."""

    def copystat(src, dst, *, follow_symlinks=True):
        """Simplified python3.6 shutil that assumes Linux.  Doesn't copy xattrs,
        and masks permissions with the umask."""

        # follow symlinks (aka don't not follow symlinks)
        follow = follow_symlinks or not (os.path.islink(src) and os.path.islink(dst))

        stat = os.stat(src, follow_symlinks=follow)
        mode = stat.st_mode & 0o777 & ~umask
        os.utime(dst, ns=(stat.st_atime_ns, stat.st_mtime_ns), follow_symlinks=follow)
        try:
            os.chmod(dst, mode, follow_symlinks=follow)
        except NotImplementedError:
            pass

    return copystat


def copytree(src, dst, symlinks=False, ignore=None, copy_function=shutil.copy2,
             ignore_dangling_symlinks=False, copystat=shutil.copystat):
    """This is identical to the python 3.6 copytree, except the user can provide
    a copystat function."""
    names = os.listdir(src)
    if ignore is not None:
        ignored_names = ignore(src, names)
    else:
        ignored_names = set()

    os.makedirs(dst)
    errors = []
    for name in names:
        if name in ignored_names:
            continue
        srcname = os.path.join(src, name)
        dstname = os.path.join(dst, name)
        try:
            if os.path.islink(srcname):
                linkto = os.readlink(srcname)
                if symlinks:
                    # We can't just leave it to `copy_function` because legacy
                    # code with a custom `copy_function` may rely on copytree
                    # doing the right thing.
                    os.symlink(linkto, dstname)
                    copystat(srcname, dstname, follow_symlinks=not symlinks)
                else:
                    # ignore dangling symlink if the flag is on
                    if not os.path.exists(linkto) and ignore_dangling_symlinks:
                        continue
                    # otherwise let the copy occurs. copy2 will raise an error
                    if os.path.isdir(srcname):
                        copytree(srcname, dstname, symlinks, ignore,
                                 copy_function, ignore_dangling_symlinks, copystat)
                    else:
                        copy_function(srcname, dstname)
                        copystat(srcname, dstname)
            elif os.path.isdir(srcname):
                copytree(srcname, dstname, symlinks, ignore, copy_function,
                         ignore_dangling_symlinks, copystat)
            else:
                # Will raise a SpecialFileError for unsupported file types
                copy_function(srcname, dstname)
                copystat(srcname, dstname)
        # catch the Error from the recursive copytree so that we can
        # continue with other files
        except shutil.Error as err:
            errors.extend(str(err))
        except OSError as why:
            errors.append((srcname, dstname, str(why)))
    try:
        copystat(src, dst)
    except OSError as why:
        # Copying file access times may fail on Windows
        if getattr(why, 'winerror', None) is None:
            errors.append((src, dst, str(why)))
    if errors:
        raise shutil.Error(errors)
    return dst

def copytree_resolved(
                src: Path,
                dest: Path,
                src_root: Optional[Path] = None,
                dest_root: Optional[Path] = None,
                symlinks: Optional[Dict[Path, Path]] = None,
                ignore_files: Optional[Iterable[str]] = None) -> None:
    """Copy a directory tree to another location, such that the only symlinks that remain are
    symlinks internal to the directory."""

    src_root = src_root or src
    dest_root = dest_root or dest
    ignore_files = ignore_files or []

    if symlinks is None:
        symlinks = {}

    if src.name in ignore_files:
        return

    if src.is_symlink():
        try:
            resolved = src.resolve()
        except RuntimeError:
            # There is a circular symlink
            return

        if resolved in symlinks:
            # Create a relative symlink
            dest.symlink_to(
                        Path(
                            os.path.relpath(
                                symlinks.get(resolved),
                                dest.resolve().parent)))
        else:
            # Only recreate symlinks if they are internal to the source directory
            target_in_tree = True

            try:
                rel_target = resolved.relative_to(src_root)
            except ValueError:
                target_in_tree = False

            if target_in_tree:
                # Don't create the symlink if it points inside a directory we're ignoring
                skip_link = False

                for part in rel_target.parts:
                    if part in ignore_files:
                        skip_link = True
                        break

                if not skip_link:
                    # Create a relative symlink
                    dest.symlink_to(
                                Path(
                                    os.path.relpath(
                                        dest_root / rel_target,
                                        dest.resolve().parent)))
                    symlinks[resolved] = dest_root / rel_target
            else:
                symlinks[resolved] = dest
                copytree_resolved(resolved, dest, src_root, dest_root, symlinks, ignore_files)

        return

    elif src.is_file():
        shutil.copy(src, dest)

        return
    elif src.is_dir():
        dest.mkdir(exist_ok=True)

        # Sort for reproduceability
        files = sorted(src.iterdir(), key=lambda p: p.name)

        for fname in files:
            copytree_resolved(fname, dest / fname.name, src_root, dest_root,
                                symlinks, ignore_files)

        return

def path_is_external(path: Path):
    """Returns True if a path contains enough back 'up-references' to escape
    the base directory."""

    up_refs = path.parts.count('..')
    not_up_refs = len([part for part in path.parts if part != '..'])
    return not_up_refs - up_refs <= 0


def flat_walk(path, *args, **kwargs) -> Iterator[Path]:
    """Perform an os.walk on path, but simply generate each item walked over.

:param Path path: The path to walk with os.walk.
:param args: Any additional positional args for os.walk.
:param kwargs: Any additional kwargs for os.walk.
"""

    for directory, dirnames, filenames in os.walk(str(path), *args, **kwargs):
        directory = Path(directory)
        for dirname in dirnames:
            yield directory / dirname

        for filename in filenames:
            yield directory / filename


def get_mime_type(path):
    """Use the filemagic command to get the mime type of a file. Returned as a
    tuple of category and subtype.

    :param Path path: The path to the file to examine.
    :rtype: (str, str)
    :returns: category, subtype"""

    ftype = subprocess.check_output(['file',
                                     # Don't print the filename
                                     '-b',
                                     # Mime types are more sane to deal with
                                     '--mime-type',
                                     str(path)])

    # Get rid of whitespace and convert to unicode, and split
    parts = ftype.strip().decode().split('/', 2)

    category = parts[0]
    subtype = parts[1] if len(parts) > 1 else None

    return category, subtype


def deserialize_datetime(when) -> float:
    """Return a datetime object from a serialized representation produced
    by serialize_datetime()."""

    if isinstance(when, float):
        return when

    if isinstance(when, str):
        when = dt.datetime.strptime(when, "%Y-%m-%d %H:%M:%S.%f")
        return when.timestamp()

    return 0


def get_login():
    """Get the current user's login, either through os.getlogin or
    the environment, or the id command."""

    # We've found this to be generally more reliable in sudo situations
    # than getlogin.
    if 'USER' in os.environ:
        return os.environ['USER']

    try:
        return os.getlogin()
    except OSError:
        pass

    try:
        name = subprocess.check_output(['id', '-un'],
                                       stderr=subprocess.DEVNULL)
        return name.decode('utf8').strip()
    except Exception:
        raise RuntimeError(
            "Could not get the name of the current user.")

def get_user_id():
    """Get the current user's id, either through os.getuid or the id command."""

    try:
        return os.getuid()
    except OSError:
        pass

    try:
        name = subprocess.check_output(['id', '-u'], stderr=subprocess.DEVNULL)
        return name.decode('utf8').strip()
    except Exception:
        raise RuntimeError(
            "Could not get the id of the current user.")

class ZipFileFixed(zipfile.ZipFile):
    """Overrides the default behavior in ZipFile to preserve execute permissions."""
    def _extract_member(self, member, targetpath, pwd):

        ret = super()._extract_member(member, targetpath, pwd)

        if not isinstance(member, zipfile.ZipInfo):
            member = self.getinfo(member)

        perms = member.external_attr >> 16

        file_path = os.path.join(targetpath, member.filename)
        if perms != 0:
            try:
                os.chmod(file_path, perms)
            except OSError:
                pass

        return ret


def human_readable_size(size: int):
    """Convert the given raw size in bytes to a human readable size."""

    sizes = ['P', 'T', 'G', 'M', 'K']

    unit = None
    while size > 1024 and sizes:
        unit = sizes.pop()
        size = size/1024.0

    if unit is None:
        return '{}'.format(size)
    else:
        return '{:0.1f}{}'.format(size, unit)


def relative_to(other: Path, base: Path) -> Path:
    """Get a relative path from base to other, even if other isn't contained
    in base."""

    if not base.is_dir():
        raise ValueError(
            "The base '{}' must be a directory."
            .format(base))

    base = base.resolve()
    other = other.resolve()

    bparts = base.parts
    oparts = other.parts

    i = 0
    for i in range(min([len(bparts), len(oparts)])):
        if bparts[i] != oparts[i]:
            if i <= 1:
                # The paths have nothing in common, just return the other path.
                return other
            else:
                o_steps = i
                up_dirs = len(bparts) - i
                break
    else:
        o_steps = i + 1
        up_dirs = 0

    ref = ('..',) * up_dirs + oparts[o_steps:]
    return Path(*ref)


def repair_symlinks(base: Path) -> None:
    """Makes all symlinks under the path 'base' relative."""

    base = base.resolve()

    for file in flat_walk(base):

        if file.is_symlink():
            # Found a second thing that pathlib doesn't do (though a requst
            # for Path.readlink has already been merged in the Python develop
            # branch)
            target = Path(os.readlink(file.as_posix())).resolve()
            sym_dir = file.parent
            if target.is_absolute() and dir_contains(target, base):
                rel_target = relative_to(target, sym_dir)
                file.unlink()
                file.symlink_to(rel_target)


def hr_cutoff_to_ts(cutoff_time: str,
                    _now: dt.datetime = None) -> Union[float, None]:
    """Convert a human readable datetime string to an actual datetime. The
    string can come in two forms:

    1. An ISO-8601 like timestamp (YYYY-MM-DD.HH:MM:SS), where the
       sep can be any non-digit. This can be partial; components may be left
       off from right to left. So '2019-3' is valid, but '3-12' is not.
    2. As an amount of time before the current time, expressed as an
       number followed by a unit. Valid units are seconds, minutes, hours,
       days, weeks, months (approximate), and years (or the singular form of
       those words). The value and unit may be separated by whitespace.
    3. An empty string, which implies no time (returns None).

    :param cutoff_time: The string time to parse.
    :param _now: For testing purposes. The current time.
    """

    if cutoff_time == '':
        return None

    if _now is None:
        now = dt.datetime.now()
    else:
        now = _now

    rel_time_regex = re.compile(r'^(\d+(?:\.\d+)?)\s*([a-z]+)$')
    ts_regex = re.compile(r'^(\d{4})'
                          r'(?:-(\d{1,2})'
                          r'(?:-(\d{1,2})'
                          r'(?:[T ](\d{1,2})'
                          r'(?::(\d{1,2})'
                          r'(?::(\d{1,2})?)?)?)?)?)?$')

    match = rel_time_regex.match(cutoff_time)
    if match is not None:
        time_amount = float(match.groups()[0])
        time_unit = match.groups()[1]

        # Convert time into hours.
        if time_unit == 'second' or time_unit == 'seconds':
            delta = dt.timedelta(seconds=time_amount)
        elif time_unit == 'minute' or time_unit == 'minutes':
            delta = dt.timedelta(minutes=time_amount)
        elif time_unit == 'hour' or time_unit == 'hours':
            delta = dt.timedelta(hours=time_amount)
        elif time_unit == 'day' or time_unit == 'days':
            delta = dt.timedelta(days=time_amount)
        elif time_unit == 'week' or time_unit == 'weeks':
            delta = dt.timedelta(weeks=time_amount)
        elif time_unit == 'month' or time_unit == 'months':
            delta = dt.timedelta(days=time_amount*365.25/12)
        elif time_unit == 'year' or time_unit == 'years':
            delta = dt.timedelta(days=time_amount*365.25)
        else:
            raise ValueError("Invalid unit time unit '{}'".format(time_unit))

        try:
            return (now - delta).timestamp()
        except OverflowError:
            # Make the assumption if the user asks for tests in the last
            # 10,000 year we just return the oldest possible datetime obj.
            return dt.datetime(1, 1, 1).timestamp()

    match = ts_regex.match(cutoff_time)
    if match is not None:

        parts = [part if part is None else int(part)
                 for part in match.groups()]
        # Set defaults for missing parts
        defaults = (1, 1, 1, 0, 0, 0)
        for i in (1, 2, 3, 4, 5):
            if parts[i] is None:
                parts[i] = defaults[i]

        try:
            return dt.datetime(*parts).timestamp()
        except ValueError as err:
            raise ValueError(
                "Invalid time '{}':\n{}".format(cutoff_time, err)
            )

    raise ValueError("Invalid cutoff value '{}'".format(cutoff_time))


def union_dictionary(dict1, dict2):
    """Combines two dictionaries with nested lists."""

    for key in dict2.keys():
        dict1[key] = dict1.get(key, []) + dict2[key]

    return dict1


def flatten_nested_dict(dict_in, keycollect='', new_d=None, keysplit='.'):
    """ Takes a nested dictionary and concatenates its nested keys
    in a single key at the top level.

    Remove keys whose value evaluates to False.
    If dict_in has only one key and it's not the final key, discard it.
    Remove key concatenator from front/back of key string.
    """

    knew = keycollect
    if new_d is None:
        new_d = dict()

    for key, val in dict_in.items():
        if not val:
            continue
        if len(dict_in.keys()) > 1 or not isinstance(val, dict):
            knew = keysplit.join([keycollect,key])
        if not isinstance(val, dict):
            knew = knew.strip(keysplit)
            new_d[knew] = val
        else:
            new_d = flatten_nested_dict(val, knew, new_d.copy())

    return new_d


def flatten_dictionary(nested_dict: Dict) -> Dict:
    """ Takes a (possibly nested) dictionary (key: value) pairs
    by merging nested keys.

    Remove keys whose value evaluates to False.
    When when flattening a sub dictionary, check that the resulting
    keys are not already in the main dict to be overwritten when
    the flattened key:values are added. If the key is present,
    append the parent dictionary key referring to the sub dictionary
    to the flattened key and add to the flattened dictionary.
    """
    if not isinstance(nested_dict, dict):
        raise ValueError(
            "Input to utils.flatten_dictionaries is not dict it is:\n"
            "{}.".format(type(nested_dict)))

    flat_dict = dict()
    ndkeys = list(nested_dict.keys())
    for key, val in nested_dict.items():
        if not val:
            continue
        elif isinstance(val, dict):
            flatv = flatten_nested_dict(val)
            for keyf, valf in flatv.items():
                kfa = keyf
                if keyf in ndkeys:
                    kfa = ".".join([key,keyf])
                flat_dict[kfa] = valf
        else:
            flat_dict[key] = val

    return flat_dict


def auto_type_convert(value):
    """Try to convert 'value' to a int, float, or bool. Otherwise leave
    as a string. This is done recursively with complex values."""

    if value is None:
        return None

    if isinstance(value, list):
        return [auto_type_convert(item) for item in value]
    elif isinstance(value, dict):
        return {key: auto_type_convert(val) for key, val in value.items()}

    if isinstance(value, (int, float, bool)):
        return value

    if '_' in value:
        # Don't allow underscores in numeric literals like python does.
        return value

    # Probably a string?
    try:
        return int(value)
    except ValueError:
        pass

    try:
        return float(value)
    except ValueError:
        pass

    if value in ('True', 'False'):
        return value == 'True'

    return value

def sort_table(sort_key, table_rows: List[dict]) -> List[dict]:
    """Same basic operation as pavilion.filters.get_sort_opts except
    here the sort operation is performed on the results array rather
    than stored as a function and called later.

    If the sort-by key is present in the test object, the
    sort will be performed in dir_db.select or select_from.
    Otherwise the default sort will be performed in dir_db and here the
    results dict will be sorted according to the key for output.

    Results dicts without the key will be skipped with dummy value dval.
    Thus the user may sort the results of incomplete series, by result keys specific to
    a particular test in a series, or by keys that are not being displayed.
    If the key is not in any of the results dicts, it simply returns a copy of
    the results dict.

    :param sort_key: Command line sort_by argument.
    :param results: A list of flattened result dicts.
    :returns: The sorted (or copied) list of results dicts.
    """

    dval = None

    sort_ascending = True
    if sort_key.startswith('-'):
        sort_ascending = False
        sort_key = sort_key[1:]

    for row in table_rows:
        if sort_key in row.keys():
            if isinstance(row[sort_key], str):
                dval = " "
            else:
                dval = float("-inf")
            break

    if not dval:
        return table_rows.copy()

    sorted_rows = sorted(table_rows,
                         key=lambda d: d.get(sort_key, dval),
                         reverse=not sort_ascending)

    return sorted_rows


def create_fork_pool(processes: int) -> multiprocessing.pool.Pool:
    """Return a multiprocessing Pool using the ``fork`` start method.

    Python 3.14+ defaults to the forkserver start method on Linux. Forkserver
    child processes re-import modules, so they start with an empty plugin
    registry and plugin ``get_plugin`` calls raise ``KeyError`` in the child.
    Use fork so children inherit the parent's registered plugins (this was the
    implicit default on Python <=3.13). Pavilion only targets Linux, where
    fork is always available, so no fallback is provided; an error raised by
    ``multiprocessing.get_context`` indicates a non-Linux platform.

    :param processes: Number of worker processes in the pool.
    :return: The fork-context multiprocessing Pool.
    """

    return multiprocessing.get_context("fork").Pool(processes=processes)


class IndentedLog:
    """A logging object for writing indented, easy to follow logs."""

    INDENT = '  '

    def __init__(self):

        self.lines = []

    def __call__(self, msg):
        """Write the message to log with the set indentation level."""

        self.lines.append(msg)

    def save(self, file: TextIO):
        """Save the log to the given path."""

        for line in self.lines:
            file.write(line)
            file.write('\n')

    def indent(self, log: Union['IndentedLog', List[str], str]):
        """Extend the log with the given lines, indenting them one level."""

        if isinstance(log, IndentedLog):
            lines = log.lines
        elif isinstance(log, list):
            lines = log
        elif isinstance(log, str):
            lines = log.split('\n')
        else:
            raise TypeError("The 'log' argument must be a string, list of strings, or "
                            "an IndentedLog object.")

        for line in lines:
            for part in line.split('\n'):
                self.lines.append(self.INDENT + part)
