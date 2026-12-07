#!/usr/bin/env python3
"""%(prog)s [OPTIONS] SOURCE_DIRECTORY [...] DESTINATION_DIRECTORY

Link all files in SOURCE_DIRECTORY [SOURCE_DIRECTORY...] to
DESTINATION_DIRECTORY, creating the destination directory hierarchy where
necessary.

Exclusions:
  Ignore patterns follow .gitignore syntax and are matched against paths
  relative to each SOURCE_DIRECTORY (when linking) and DESTINATION_DIRECTORY
  (when checking or deleting unexpected files).  Patterns never match
  components of the source or destination directory arguments themselves.

  Pattern syntax:
    - Basename patterns (no '/', or only a trailing '/') match at any depth
      (e.g., '*.spl', '.git', 'cache/').
    - Patterns containing a non-trailing '/' are anchored to the root
      directory (e.g., 'foo/bar' matches only at the root; use '**/foo/bar'
      to match at any depth).
    - A trailing '/' matches only directories, not files with the same name.
    - Wildcards '*', '?', '[...]', and '**' (zero or more directory levels)
      are supported.

  Re-including paths inside ignored directories:
    - Prefix a pattern with '!' to re-include files or subdirectories matched
      by an earlier ignore pattern.
    - Unlike git, re-including a path inside an ignored directory works
      directly without manually un-ignoring intermediate parent directories:

        .config/app/
        !.config/app/settings.toml
        !.config/app/themes/dark.toml

    - Re-including a subdirectory (e.g., '!.config/app/plugins/') includes its
      contents; later patterns can re-exclude specific entries inside it.
    - Ignored ancestor directories are only created in DESTINATION_DIRECTORY
      (with permissions synced from SOURCE_DIRECTORY) if they contain at least
      one re-included file or subdirectory.
    - Unrelated ignored directories (such as '.git/') are still pruned during
      traversal unless an unanchored negation pattern (e.g., '!keep.conf' or
      '!**/keep.conf') is used.

  Rule precedence and ignore files:
    - Patterns are evaluated in order: default patterns, then --ignore_pattern
      arguments (in order), then --ignore_file files (in file and line order).
      Later matching patterns override earlier ones.
    - Ignore files contain one pattern per line.  Leading and trailing
      whitespace is stripped; blank lines and lines starting with '#' are
      ignored.

  Interaction with unexpected files and debugging:
    - Ignored paths in DESTINATION_DIRECTORY are never reported or deleted as
      unexpected.  Re-included files inside ignored directories are checked,
      while the ignored parent directories themselves are not reported as
      unexpected.
    - With --ignore_unexpected_children, a top-level directory in
      DESTINATION_DIRECTORY that has no linked entries from any
      SOURCE_DIRECTORY is still skipped.
    - Use --debug_file_exclusion to see which ignore or negation pattern
      matched each path (and which ignored directories are traversed).
"""

from __future__ import annotations

import argparse
import dataclasses
import difflib
import filecmp
import os
import pprint
import shlex
import shutil
import stat
import subprocess
import sys
import textwrap
import time
import typing
from pathlib import Path

import pathspec

__author__ = "johntobin@johntobin.ie (John Tobin)"

# Type definitions.
# A list of directories, filenames, or paths.
Paths = list[Path]
# Diffs between files.
Diffs = list[str]
# Messages to print.
Messages = list[str]


class Error(Exception):
    """Base class for exceptions."""


@dataclasses.dataclass
class UnexpectedPaths:
    """Container for unexpected paths.

    Attributes:
        files: unexpected files.
        directories: unexpected directories.
    """

    files: Paths
    directories: Paths


@dataclasses.dataclass(frozen=True)
class NegatedPattern:
    """A compiled negated ignore pattern for checking ancestor directories.

    Attributes:
        unanchored: True if the pattern can match inside any directory.
        segment_matchers: per-segment GitIgnoreSpec matchers, or None for '**'.
    """

    unanchored: bool
    segment_matchers: tuple[pathspec.GitIgnoreSpec | None, ...]


@dataclasses.dataclass
class FilteredSubdirs:
    """Result of filtering subdirectories against ignore patterns.

    Attributes:
        included: subdirectories that are not ignored.
        traversed_ignored: ignored subdirectories that may contain re-included
            entries and must still be traversed.
    """

    included: list[str]
    traversed_ignored: list[str]


@dataclasses.dataclass
class LinkResults:
    """Container for the results of linking files and directories.

    Attributes:
        expected_files: files and directories that should exist in the destination.
        diffs: diffs between source and destination files.
        errors: error messages.
    """

    expected_files: Paths
    diffs: Diffs
    errors: Messages

    def extend(self, other: LinkResults) -> None:
        """Extend self with the data from other.

        Args:
            other: LinkResults, data to append.
        """
        self.expected_files.extend(other.expected_files)
        self.diffs.extend(other.diffs)
        self.errors.extend(other.errors)


DEFAULT_IGNORE_PATTERNS = [
    ".git",
    ".gitignore",
    ".gitmodules",
    ".jj",
    "*.spl",
]


@typing.final
class Options(argparse.Namespace):
    """Command line options."""

    def __init__(
        self,
        *,
        # MacOS Python 3.9 doesn't support 'foo | None' so I need to use
        # typing.Optional.
        args: list[str] | None = None,
        debug_file_exclusion: bool = False,
        delete_unexpected_files: bool = False,
        diff_tool: str | None = None,
        dryrun: bool = False,
        dump_config: bool = False,
        force: bool = False,
        ignore_file: list[str] | None = None,
        ignore_pattern: list[str] | None = None,
        ignore_symlinks: bool = False,
        ignore_unexpected_children: bool = False,
        report_unexpected_files: bool = False,
    ):
        """Initialize Options with instance-specific ignore patterns.

        Args:
            args: Positional arguments (directories).
            debug_file_exclusion: Print debug output for file exclusion.
            delete_unexpected_files: Delete unexpected files.
            diff_tool: Command to run to resolve diffs between files.
            dryrun: Perform a trial run.
            dump_config: Dump parsed options.
            force: Remove existing files if necessary.
            ignore_file: File containing gitignore patterns to ignore.
            ignore_pattern: Extra gitignore patterns to ignore.
            ignore_symlinks: Ignore symlinks.
            ignore_unexpected_children: Ignore unexpected child directories.
            report_unexpected_files: Report unexpected files.
        """
        super().__init__()
        self.args = list(args) if args is not None else []
        self.debug_file_exclusion = debug_file_exclusion
        self.delete_unexpected_files = delete_unexpected_files
        self.diff_tool = diff_tool
        self.dryrun = dryrun
        self.dump_config = dump_config
        self.force = force
        self.ignore_file = list(ignore_file) if ignore_file is not None else []
        self.ignore_pattern = (
            list(ignore_pattern)
            if ignore_pattern is not None
            else list(DEFAULT_IGNORE_PATTERNS)
        )
        self.ignore_symlinks = ignore_symlinks
        self.ignore_unexpected_children = ignore_unexpected_children
        self.report_unexpected_files = report_unexpected_files

        self.ignore_files: list[Path] = []
        self.ignore_patterns: list[str] = []
        self.ignore_spec: pathspec.GitIgnoreSpec = pathspec.GitIgnoreSpec.from_lines([])
        self.negated_patterns: list[NegatedPattern] = []


def options_from_args(args: Options) -> Options:
    """Finish parsing command line arguments into an Args object.

    Args:
        args: parsed command line arguments.

    Returns:
        Args.
    """
    args.ignore_files = [Path(x) for x in args.ignore_file]
    args.ignore_patterns = list(args.ignore_pattern)
    args.ignore_spec = pathspec.GitIgnoreSpec.from_lines([])
    args.negated_patterns = []
    return args


def safe_unlink(*, unlink_me: Path, dryrun: bool) -> None:
    """Remove a file or directory, or print shell commands that would do so.

    Args:
        unlink_me: the file or directory to be removed.
        dryrun:    if True, shell commands are printed; if False, unlink_me is
                              removed.

    Raises:
        OSError: there was a problem removing unlink_me.
    """

    if unlink_me.is_symlink() or not unlink_me.is_dir():
        if dryrun:
            print(f"rm {shlex.quote(str(unlink_me))}")
        else:
            try:
                unlink_me.unlink()
            except FileNotFoundError:
                #  Something else deleted the file, don't die.
                pass
    else:
        if dryrun:
            print(f"rm -r {shlex.quote(str(unlink_me))}")
        else:
            shutil.rmtree(unlink_me)


def safe_link(*, source_filename: Path, dest_filename: Path, dryrun: bool) -> None:
    """Link one file to another, or print shell commands that would do so.

    Args:
        source_filename: existing filename.
        dest_filename:   new filename.
        dryrun:          if True, shell commands are printed; if False, files are
                                          linked.
    Raises:
        OSError: there was a problem linking files.
    """

    if dryrun:
        print(
            f"ln {shlex.quote(str(source_filename))} {shlex.quote(str(dest_filename))}"
        )
    else:
        os.link(source_filename, dest_filename)


def diff(*, old_filename: Path, new_filename: Path) -> Diffs:
    """Return a diff between old and new files.

    Args:
        old_filename: the original file.
        new_filename: the new file.

    Returns:
        An array of strings, possibly empty.

    Raises:
        OSError: an error occurred reading one of the files.
    """

    # pyfakefs doesn't seem to validate the mode, so stop mutating it.
    old_timestamp = time.ctime(old_filename.stat().st_mtime)
    new_timestamp = time.ctime(new_filename.stat().st_mtime)
    with (
        old_filename.open(encoding="utf8") as old_fh,
        new_filename.open(encoding="utf8") as new_fh,
    ):
        old_contents = old_fh.readlines()
        new_contents = new_fh.readlines()
        diff_generator = difflib.unified_diff(
            new_contents,
            old_contents,
            str(new_filename),
            str(old_filename),
            new_timestamp,
            old_timestamp,
        )
        # Strip the newline here because one will be added later when printing the
        # messages.
        return [d.rstrip("\n") for d in diff_generator]  # pragma: no mutate


def format_diff_tool_command(
    *, diff_tool: str, source_path: Path, dest_path: Path
) -> list[str]:
    """Format the diff tool command line with source and destination paths.

    If {source} and {dest} placeholders are present in the command string, they
    will be replaced with the actual paths. Otherwise, the paths will be
    appended to the command.

    Args:
        diff_tool: The diff tool command string.
        source_path: The path to the source file.
        dest_path: The path to the destination file.

    Returns:
        A list of command line arguments for subprocess.run.
    """
    tokens = shlex.split(diff_tool)
    has_source = any("{source}" in token for token in tokens)
    has_dest = any("{dest}" in token for token in tokens)
    if has_source or has_dest:
        return [
            token.replace("{source}", str(source_path)).replace(
                "{dest}", str(dest_path)
            )
            for token in tokens
        ]
    return tokens + [str(source_path), str(dest_path)]


def resolve_diff_with_tool(
    *,
    source_path: Path,
    dest_path: Path,
    options: Options,
    results: LinkResults,
) -> bool:
    """Run the diff tool to resolve differences between source and destination.

    Args:
        source_path: Path to the source file.
        dest_path: Path to the destination file.
        options: Options requested by the user.
        results: LinkResults to record errors into.

    Returns:
        True if the diff was handled (resolved and linked, or tool failed),
        False if files still differ or in dryrun mode (caller should generate diff).

    Raises:
        OSError: A filesystem error occurred while unlinking or linking.
    """
    assert options.diff_tool is not None
    cmd = format_diff_tool_command(
        diff_tool=options.diff_tool,
        source_path=source_path,
        dest_path=dest_path,
    )
    if options.dryrun:
        print(shlex.join(cmd))
        return False

    try:
        proc = subprocess.run(cmd, check=False)
        if proc.returncode != 0:
            results.errors.append(
                f"Diff tool failed with exit code {proc.returncode}: {shlex.join(cmd)}"
            )
            return True
    except OSError as e:
        results.errors.append(f"Failed to execute diff tool ({e}): {shlex.join(cmd)}")
        return True

    try:
        files_identical = filecmp.cmp(source_path, dest_path, shallow=False)
    except OSError as e:
        results.errors.append(
            f"Error comparing {source_path} and {dest_path} after running diff tool: {e}"
        )
        return True

    if files_identical:
        print(
            f"{source_path} and {dest_path} are different files but"
            + " have the same contents; deleting and linking"
        )
        safe_unlink(unlink_me=dest_path, dryrun=options.dryrun)
        safe_link(
            source_filename=source_path,
            dest_filename=dest_path,
            dryrun=options.dryrun,
        )
        return True

    return False


def build_negated_patterns(
    *, patterns: list[str], ignore_spec: pathspec.GitIgnoreSpec
) -> list[NegatedPattern]:
    """Extract negated patterns for deciding which ignored directories to traverse.

    Args:
        patterns: raw gitignore pattern lines passed to ignore_spec.
        ignore_spec: the compiled GitIgnoreSpec.

    Returns:
        A list of NegatedPattern objects.
    """
    negated: list[NegatedPattern] = []
    for raw_pattern, compiled in zip(patterns, ignore_spec.patterns):
        if compiled.include is not False:
            continue
        # Strip the leading '!' and any trailing directory slash.
        inner = raw_pattern[1:].rstrip("/")
        if "/" not in inner:
            # Unanchored basename pattern (e.g. '!keep.conf' or '!sub/') can
            # match inside any directory.
            negated.append(NegatedPattern(unanchored=True, segment_matchers=()))
            continue
        parts = inner.lstrip("/").split("/")
        if parts[0] == "**":
            negated.append(NegatedPattern(unanchored=True, segment_matchers=()))
            continue
        if len(parts) < 2:
            # Anchored to root with a single component (e.g. '!/foo'), so it
            # cannot match inside a subdirectory.
            continue
        matchers: list[pathspec.GitIgnoreSpec | None] = []
        # Only need parent segments (all segments before the last one, or up to '**').
        for segment in parts[:-1]:
            if segment == "**":
                matchers.append(None)
                break
            matchers.append(pathspec.GitIgnoreSpec.from_lines([f"/{segment}"]))
        negated.append(
            NegatedPattern(unanchored=False, segment_matchers=tuple(matchers))
        )
    return negated


def may_contain_reincluded_files(
    *, rel_dir: str, negated_patterns: list[NegatedPattern]
) -> bool:
    """Return True if any negated pattern could match a path inside rel_dir.

    Args:
        rel_dir: POSIX path of a directory relative to the walk root.
        negated_patterns: compiled negated patterns.

    Returns:
        True if rel_dir may contain a re-included file or subdirectory.
    """
    dir_parts = rel_dir.split("/")
    for pattern in negated_patterns:
        if pattern.unanchored:
            return True
        for index, dir_part in enumerate(dir_parts):
            if index >= len(pattern.segment_matchers):
                break
            matcher = pattern.segment_matchers[index]
            if matcher is None:
                return True
            if not matcher.match_file(dir_part):
                break
        else:
            return True
    return False


def _matched_ignore_pattern(
    *,
    full_path: Path,
    rel_path: str,
    is_dir: bool,
    options: Options,
) -> str | None:
    """Check if an entry matches ignore_spec and log debug info for included entries.

    Args:
        full_path: full path to the entry (used for debug output).
        rel_path: POSIX path relative to the walk root.
        is_dir: True if the entry is a directory.
        options: options requested by the user.

    Returns:
        The matching ignore pattern string if the entry is ignored, or None if
        the entry is included.
    """
    check_path = f"{rel_path}/" if is_dir else rel_path
    result = options.ignore_spec.check_file(check_path)
    if result.include:
        assert result.index is not None
        return options.ignore_patterns[result.index]
    if options.debug_file_exclusion:
        if result.include is False:
            assert result.index is not None
            pattern = options.ignore_patterns[result.index]
            print(f"DEBUG: Including {full_path}: matched negation pattern {pattern}")
        else:
            print(f"DEBUG: Including {full_path}: did not match ignore patterns")
    return None


def filter_ignored_subdirs(
    *,
    root: Path,
    directory: Path,
    subdirs: list[str],
    options: Options,
) -> FilteredSubdirs:
    """Partition subdirectories into included and ignored-but-traversed lists.

    Ignored subdirectories that cannot contain any re-included entries are
    dropped so callers can prune them from directory traversal.

    Args:
        root: the top-level root directory (source or dest).
        directory: the directory containing subdirs.
        subdirs: a list of subdirectory names inside directory.
        options: options requested by the user.

    Returns:
        FilteredSubdirs with included and traversed_ignored lists.
    """
    included: list[str] = []
    traversed_ignored: list[str] = []
    for subdir in subdirs:
        full_path = directory / subdir
        rel_path = full_path.relative_to(root).as_posix()
        matched_pattern = _matched_ignore_pattern(
            full_path=full_path,
            rel_path=rel_path,
            is_dir=True,
            options=options,
        )
        if matched_pattern is None:
            included.append(subdir)
            continue
        if may_contain_reincluded_files(
            rel_dir=rel_path, negated_patterns=options.negated_patterns
        ):
            if options.debug_file_exclusion:
                print(
                    f"DEBUG: Traversing ignored directory {full_path}: "
                    + f"matched ignore pattern {matched_pattern}, "
                    + "but may contain re-included entries"
                )
            traversed_ignored.append(subdir)
        elif options.debug_file_exclusion:
            print(
                f"DEBUG: Excluding {full_path}: matched ignore pattern {matched_pattern}"
            )
    return FilteredSubdirs(included=included, traversed_ignored=traversed_ignored)


def remove_ignored_files(
    *,
    root: Path,
    directory: Path,
    files: list[str],
    options: Options,
) -> list[str]:
    """Remove any files matching ignore patterns.

    Args:
        root: the top-level root directory (source or dest).
        directory: the directory containing files.
        files: a list of filenames inside directory.
        options: options requested by the user.

    Returns:
        A list of filenames that are not ignored.
    """
    unmatched: list[str] = []
    for filename in files:
        full_path = directory / filename
        rel_path = full_path.relative_to(root).as_posix()
        matched_pattern = _matched_ignore_pattern(
            full_path=full_path,
            rel_path=rel_path,
            is_dir=False,
            options=options,
        )
        if matched_pattern is None:
            unmatched.append(filename)
        elif options.debug_file_exclusion:
            print(
                f"DEBUG: Excluding {full_path}: matched ignore pattern {matched_pattern}"
            )
    return unmatched


def ensure_dest_dir(
    *,
    source_dir: Path,
    dest_dir: Path,
    options: Options,
    results: LinkResults,
) -> bool:
    """Ensure dest_dir exists with the same permissions as source_dir.

    Args:
        source_dir: the source directory.
        dest_dir: the destination directory to create or update.
        options: options requested by the user.
        results: LinkResults to record expected files and errors into.

    Returns:
        True if dest_dir exists as a directory (or would be created in dryrun
        mode), False if dest_dir is a non-directory and --force is not set.

    Raises:
        OSError: a filesystem operation failed.
    """
    results.expected_files.append(dest_dir)
    source_mode = stat.S_IMODE(source_dir.stat().st_mode)

    if dest_dir.is_dir():
        dest_mode = stat.S_IMODE(dest_dir.stat().st_mode)
        if dest_mode == source_mode:
            return True
        if not options.dryrun:
            dest_dir.chmod(source_mode)
        else:
            mode = oct(source_mode).replace("o", "")
            print(f"chmod {mode} {shlex.quote(str(dest_dir))}")
        return True

    if dest_dir.exists() or dest_dir.is_symlink():
        # Destination isn't a directory.
        if options.force:
            safe_unlink(unlink_me=dest_dir, dryrun=options.dryrun)
        else:
            results.errors.append(f"{dest_dir} is not a directory")
            return False

    if options.dryrun:
        print(f"mkdir {shlex.quote(str(dest_dir))}")
    else:
        dest_dir.mkdir(mode=source_mode)
        dest_dir.chmod(source_mode)
    return True


def ensure_dest_ancestors(
    *,
    source: Path,
    dest: Path,
    directory: Path,
    ensured_dirs: set[Path],
    failed_dirs: set[Path],
    options: Options,
    results: LinkResults,
) -> bool:
    """Ensure all ancestor directories from source to directory exist in dest.

    Args:
        source: the top-level source directory.
        dest: the top-level destination directory.
        directory: the source directory whose ancestors must exist in dest.
        ensured_dirs: set of source directories already ensured in dest.
        failed_dirs: set of source directories that could not be created in dest.
        options: options requested by the user.
        results: LinkResults to record expected files and errors into.

    Returns:
        True if directory and all its ancestors exist (or would be created in
        dryrun mode), False if any ancestor could not be created.

    Raises:
        OSError: a filesystem operation failed.
    """
    missing: list[Path] = []
    current = directory
    while current not in ensured_dirs:
        if current in failed_dirs:
            return False
        missing.append(current)
        current = current.parent
    for source_dir in reversed(missing):
        dest_dir = dest / source_dir.relative_to(source)
        if not ensure_dest_dir(
            source_dir=source_dir,
            dest_dir=dest_dir,
            options=options,
            results=results,
        ):
            failed_dirs.add(source_dir)
            return False
        ensured_dirs.add(source_dir)
    return True


def link_dir(*, source: Path, dest: Path, options: Options) -> LinkResults:
    """Recursively link files in source directory to dest directory.

    Args:
        source:  the source directory
        dest:    the destination directory
        options: options requested by the user.

    Returns:
        LinkResults.

    Raises:
        OSError: a filesystem operation failed.
    """

    results = LinkResults(expected_files=[], diffs=[], errors=[])
    ensured_dirs: set[Path] = {source}
    failed_dirs: set[Path] = set()
    for directory_str, subdirs, files in os.walk(source):
        directory = Path(directory_str)
        # Remove ignored subdirs, keeping any that may contain re-included entries.
        # Assigning to the slice prevents os.walk from descending into pruned subdirs.
        filtered_subdirs = filter_ignored_subdirs(
            root=source,
            directory=directory,
            subdirs=subdirs,
            options=options,
        )
        filtered_subdirs.included.sort()
        subdirs[:] = sorted(
            filtered_subdirs.included + filtered_subdirs.traversed_ignored
        )

        for subdir in filtered_subdirs.included:
            if not ensure_dest_ancestors(
                source=source,
                dest=dest,
                directory=directory / subdir,
                ensured_dirs=ensured_dirs,
                failed_dirs=failed_dirs,
                options=options,
                results=results,
            ):
                subdirs.remove(subdir)

        filtered_files = remove_ignored_files(
            root=source,
            directory=directory,
            files=files,
            options=options,
        )
        if filtered_files:
            if ensure_dest_ancestors(
                source=source,
                dest=dest,
                directory=directory,
                ensured_dirs=ensured_dirs,
                failed_dirs=failed_dirs,
                options=options,
                results=results,
            ):
                results.extend(
                    link_files(
                        source=source,
                        dest=dest,
                        directory=directory,
                        files=filtered_files,
                        options=options,
                    )
                )
            else:
                subdirs[:] = []

    return results


def link_files(
    *,
    source: Path,
    dest: Path,
    directory: Path,
    files: list[str],
    options: Options,
) -> LinkResults:
    """Link files from source to dest.

    Args:
        source:    the toplevel source directory.
        dest:      the toplevel dest directory.
        directory: the directory containing the files to link.
        files:     the non-ignored filenames in directory.
        options:   options requested by the user.

    Returns:
        LinkResults.
    """

    results = LinkResults(expected_files=[], diffs=[], errors=[])
    paths = sorted(directory / filename for filename in files)
    for source_path in paths:
        dest_path = dest / source_path.relative_to(source)
        results.expected_files.append(dest_path)

        if source_path.is_symlink():
            # Ignore source symlinks.
            if options.debug_file_exclusion:
                print(f"DEBUG: Excluding {source_path}: is a symbolic link")
            if not options.ignore_symlinks:
                results.errors.append(f"Ignoring symbolic link {source_path}")
            continue

        if not dest_path.exists() and not dest_path.is_symlink():
            # Destination doesn't already exist, and it's not a dangling symlink, so
            # just link it.
            safe_link(
                source_filename=source_path,
                dest_filename=dest_path,
                dryrun=options.dryrun,
            )
            continue

        if dest_path.is_symlink() or not dest_path.is_file():
            # Destination exists and is not a file.
            if options.force:
                safe_unlink(unlink_me=dest_path, dryrun=options.dryrun)
                safe_link(
                    source_filename=source_path,
                    dest_filename=dest_path,
                    dryrun=options.dryrun,
                )
            else:
                results.errors.append(f"{dest_path}: is not a file")
            continue

        if source_path.samefile(dest_path):
            # The file is correctly linked.
            continue

        if options.force:
            # Don't bother checking anything if --force was used.
            safe_unlink(unlink_me=dest_path, dryrun=options.dryrun)
            safe_link(
                source_filename=source_path,
                dest_filename=dest_path,
                dryrun=options.dryrun,
            )
            continue

        # If the destination is already linked don't change it without --force.
        num_links = dest_path.stat().st_nlink
        if num_links != 1:
            results.errors.append(
                f"{dest_path}: link count is {num_links}; is this file present "
                + "in multiple source directories?"
            )
            continue

        # Check for diffs.
        if filecmp.cmp(source_path, dest_path, shallow=False):
            print(
                f"{source_path} and {dest_path} are different files but"
                + " have the same contents; deleting and linking"
            )
            safe_unlink(unlink_me=dest_path, dryrun=options.dryrun)
            safe_link(
                source_filename=source_path,
                dest_filename=dest_path,
                dryrun=options.dryrun,
            )
            continue

        if options.diff_tool and resolve_diff_with_tool(
            source_path=source_path,
            dest_path=dest_path,
            options=options,
            results=results,
        ):
            continue

        results.diffs.extend(diff(old_filename=source_path, new_filename=dest_path))

    return results


def report_unexpected_files(
    *, dest_dir: Path, expected_files_list: Paths, options: Options
) -> Messages:
    """Check for and maybe delete files in destdir that aren't in source_dir.

    Args:
        dest_dir: the destination directory.
        expected_files_list: files expected to exist in the destination.
        options: options requested by the user.

    Returns:
        Messages to print.
    """

    expected_files = set(expected_files_list)
    expected_files.add(dest_dir)

    unexpected_paths = UnexpectedPaths(files=[], directories=[])
    for directory_str, subdirs, files in os.walk(dest_dir):
        directory = Path(directory_str)
        # Don't recurse into ignored subdirs unless they may contain re-included
        # entries.
        filtered_subdirs = filter_ignored_subdirs(
            root=dest_dir,
            directory=directory,
            subdirs=subdirs,
            options=options,
        )
        subdirs[:] = sorted(
            filtered_subdirs.included + filtered_subdirs.traversed_ignored
        )
        filtered_files = remove_ignored_files(
            root=dest_dir,
            directory=directory,
            files=files,
            options=options,
        )
        filtered_files.sort()

        included_subdirs = filtered_subdirs.included
        if directory == dest_dir and options.ignore_unexpected_children:
            # Remove unexpected top-level directories.
            unexpected = [
                subdir
                for subdir in subdirs
                if (directory / subdir) not in expected_files
            ]
            for subdir in unexpected:
                if options.debug_file_exclusion:
                    print(
                        f"DEBUG: Excluding unexpected top-level directory {directory / subdir}: ignore_unexpected_children is set"
                    )
                subdirs.remove(subdir)
            included_subdirs = [
                subdir for subdir in included_subdirs if subdir in subdirs
            ]

        filtered_file_paths = [directory / entry for entry in filtered_files]
        if directory == dest_dir and options.ignore_unexpected_children:
            # Remove unexpected top-level symlinks.
            if options.debug_file_exclusion:
                for file_path in filtered_file_paths:
                    if file_path.is_symlink():
                        print(
                            f"DEBUG: Excluding unexpected top-level symlink {file_path}: ignore_unexpected_children is set"
                        )
            filtered_file_paths = [
                file_path
                for file_path in filtered_file_paths
                if not file_path.is_symlink()
            ]

        unexpected_paths.directories.extend(
            sorted({directory / subdir for subdir in included_subdirs} - expected_files)
        )
        unexpected_paths.files.extend(sorted(set(filtered_file_paths) - expected_files))

    msgs: Messages = []
    if options.delete_unexpected_files:
        msgs.extend(
            delete_unexpected_files(unexpected_paths=unexpected_paths, options=options)
        )
    msgs.extend(format_unexpected_files(unexpected_paths=unexpected_paths))
    return msgs


def delete_unexpected_files(
    *, unexpected_paths: UnexpectedPaths, options: Options
) -> Messages:
    """Delete unexpected files, but not directories.

    Args:
        unexpected_paths: paths to process.
        options: options requested by the user.

    Returns:
        the messages to print.
    """

    for entry in unexpected_paths.files:
        safe_unlink(unlink_me=entry, dryrun=options.dryrun)
    # Don't report files that have been deleted.
    unexpected_paths.files[:] = []
    if not unexpected_paths.directories:
        return []
    if not options.force:
        return [
            "Refusing to delete directories without --force/-f: "
            + " ".join([str(d) for d in unexpected_paths.directories])
        ]
    # Descending sort by length, so that child directories are removed before
    # parent directories.
    unexpected_paths.directories.sort(key=lambda p: len(str(p)), reverse=True)
    for entry in unexpected_paths.directories:
        safe_unlink(unlink_me=entry, dryrun=options.dryrun)
    # Don't report directories that have been deleted.
    unexpected_paths.directories[:] = []
    return []


def format_unexpected_files(*, unexpected_paths: UnexpectedPaths) -> Messages:
    """Format unexpected files and directories for output.

    Args:
        unexpected_paths: paths to process.

    Returns:
        Messages to print.
    """

    unexpected_paths.directories.sort()
    unexpected_paths.files.sort()
    unexpected_msgs: Messages = []
    unexpected_msgs.extend(
        [f"Unexpected directory: {path}" for path in unexpected_paths.directories]
    )
    unexpected_msgs.extend(
        [f"Unexpected file: {path}" for path in unexpected_paths.files]
    )
    if unexpected_paths.files:
        unexpected_msgs.append(
            "rm " + " ".join([shlex.quote(str(f)) for f in unexpected_paths.files])
        )
    if unexpected_paths.directories:
        # Descending sort by length, so that child directories are removed before
        # parent directories.
        unexpected_paths.directories.sort(key=lambda p: len(str(p)), reverse=True)
        unexpected_msgs.append(
            "rmdir "
            + " ".join([shlex.quote(str(d)) for d in unexpected_paths.directories])
        )
    return unexpected_msgs


def read_ignore_patterns_from_file(*, filename: Path) -> list[str]:
    """Read ignore patterns from filename, handling comments and empty lines."""
    patterns: list[str] = []
    with filename.open(encoding="utf8") as pfh:
        for line in pfh.readlines():
            line = line.strip()
            if line and not line.startswith("#"):
                patterns.append(line)
    return patterns


def parse_arguments(*, argv: list[str]) -> tuple[Options, Messages]:
    """Parse the arguments provided by the user.

    Args:
        argv: the arguments to parse.
    Returns:
        argparse.Namespace, with attributes set based on the arguments.
    """
    # __doc__ is written to pass pylint checks, so it must be changed before being
    # used as a usage message.
    assert __doc__ is not None
    usage, description = __doc__.split("\n", maxsplit=1)
    argv_parser = argparse.ArgumentParser(
        description=description,
        usage=usage,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    argv_parser.add_argument(
        "--debug_file_exclusion",
        action=argparse.BooleanOptionalAction,
        dest="debug_file_exclusion",
        default=False,
        help=textwrap.fill(
            "Print debug output for file exclusion (default: %(default)s)"
        ),
    )
    argv_parser.add_argument(
        "--dump_config",
        action=argparse.BooleanOptionalAction,
        dest="dump_config",
        default=False,
        help=textwrap.fill("Dump parsed options (default: %(default)s)"),
    )
    argv_parser.add_argument(
        "--dryrun",
        action=argparse.BooleanOptionalAction,
        dest="dryrun",
        default=False,
        help=textwrap.fill(
            "Perform a trial run with no changes made (default: %(default)s)"
        ),
    )
    argv_parser.add_argument(
        "--force",
        action=argparse.BooleanOptionalAction,
        dest="force",
        default=False,
        help=textwrap.fill("Remove existing files if necessary (default: %(default)s)"),
    )
    argv_parser.add_argument(
        "--ignore_file",
        action="append",
        dest="ignore_file",
        metavar="FILENAME",
        default=[],
        help=textwrap.fill(
            """File containing gitignore patterns to ignore (appended after
            default and --ignore_pattern rules).  To specify multiple
            filenames, use this option multiple times."""
        ),
    )
    argv_parser.add_argument(
        "--ignore_pattern",
        action="append",
        dest="ignore_pattern",
        metavar="PATTERN",
        default=DEFAULT_IGNORE_PATTERNS,
        help=textwrap.fill("""Extra gitignore pattern to ignore (appended to defaults:
            %(default)s).  To specify multiple patterns, use this option
            multiple times."""),
    )
    argv_parser.add_argument(
        "--ignore_unexpected_children",
        action=argparse.BooleanOptionalAction,
        dest="ignore_unexpected_children",
        default=False,
        help=textwrap.fill("""When checking for unexpected files or directories,
               ignore unexpected child directories and symlinks in
               DESTINATION_DIRECTORY; unexpected grandchild
               directories of DESTINATION_DIRECTORY will not be
               ignored (default: %(default)s)"""),
    )
    argv_parser.add_argument(
        "--report_unexpected_files",
        action=argparse.BooleanOptionalAction,
        dest="report_unexpected_files",
        default=False,
        help=textwrap.fill(
            "Report unexpected files in DESTINATION_DIRECTORY (default: %(default)s)"
        ),
    )
    argv_parser.add_argument(
        "--delete_unexpected_files",
        action=argparse.BooleanOptionalAction,
        dest="delete_unexpected_files",
        default=False,
        help=textwrap.fill(
            "Delete unexpected files in DESTINATION_DIRECTORY (default: %(default)s)"
        ),
    )
    argv_parser.add_argument(
        "--ignore_symlinks",
        action=argparse.BooleanOptionalAction,
        dest="ignore_symlinks",
        default=False,
        help=textwrap.fill("""Ignore symlinks rather than reporting an error and failing
            (default: %(default)s)"""),
    )
    argv_parser.add_argument(
        "--diff_tool",
        "--difftool",
        action="store",
        dest="diff_tool",
        default=None,
        metavar="COMMAND",
        help=textwrap.fill(
            "Command to run to resolve diffs between files (default: %(default)s)"
        ),
    )
    argv_parser.add_argument(
        "args",
        nargs="+",
        metavar="DIRECTORIES",
        default=[],
        help="See usage for details",
    )

    options = options_from_args(
        argv_parser.parse_args(
            argv[1:],
            namespace=Options(),
        )
    )
    messages: Messages = []
    if len(options.args) < 2:
        messages.append(usage % {"prog": argv[0]})
    if options.delete_unexpected_files and not options.ignore_unexpected_children:
        messages.append(
            "Cannot enable --delete_unexpected_files without "
            + "--ignore_unexpected_children"
        )
    if options.diff_tool is not None:
        if not options.diff_tool.strip():
            messages.append("--diff_tool cannot be empty")
        else:
            has_source = "{source}" in options.diff_tool
            has_dest = "{dest}" in options.diff_tool
            if has_source != has_dest:
                messages.append(
                    "Both {source} and {dest} must be specified if either is used in "
                    + "--diff_tool"
                )
    return (options, messages)


def real_main(*, argv: list[str]) -> Messages:
    """The real main function, it just doesn't print anything or exit."""

    options, messages = parse_arguments(argv=argv)
    if messages:
        return messages

    # Set up ignore patterns.
    for filename in options.ignore_files:
        options.ignore_patterns.extend(
            read_ignore_patterns_from_file(filename=filename)
        )
    options.ignore_spec = pathspec.GitIgnoreSpec.from_lines(options.ignore_patterns)
    options.negated_patterns = build_negated_patterns(
        patterns=options.ignore_patterns,
        ignore_spec=options.ignore_spec,
    )

    if options.dump_config:
        print("DEBUG: options:")
        pprint.pprint(vars(options), indent=2, width=100)

    all_results = LinkResults(expected_files=[], diffs=[], errors=[])
    unexpected_msgs: Messages = []
    # When mutmut mutates these lines the tests take long enough for mutmut to
    # report them as suspicious, so disable mutations.
    dest = Path(options.args.pop().rstrip(os.sep))  # pragma: no mutate
    if not dest.is_dir():  # pragma: no mutate
        dest.mkdir(parents=True, exist_ok=True)

    for source in options.args:
        source_path = Path(source.rstrip(os.sep))
        all_results.extend(link_dir(source=source_path, dest=dest, options=options))
    if options.report_unexpected_files or options.delete_unexpected_files:
        unexpected_msgs.extend(
            report_unexpected_files(
                dest_dir=dest,
                expected_files_list=all_results.expected_files,
                options=options,
            )
        )

    return all_results.diffs + all_results.errors + unexpected_msgs


def main(*, argv: list[str]) -> int:
    """Print diffs and errors from linking directories.

    Args:
        argv: Command-line arguments.

    Returns:
        Exit code (0 for success, 1 for failure).
    """
    messages = real_main(argv=argv)
    for line in messages:
        print(line)
    if messages:
        return 1
    return 0


if __name__ == "__main__":  # pragma: no mutate
    sys.exit(main(argv=list[str](sys.argv)))
