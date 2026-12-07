"""Tests for linkdirs."""

from __future__ import annotations

import filecmp
import io
import os
import re
import stat
import subprocess
import sys
import textwrap
import unittest
from pathlib import Path
from typing import TYPE_CHECKING, cast
from unittest import mock

import pathspec
from pyfakefs import fake_filesystem_unittest

import linkdirs

if TYPE_CHECKING:
    from typing import override
else:
    try:
        from typing import override
    except ImportError:
        from typing import TypeVar

        _F = TypeVar("_F")

        def override(method: _F, /) -> _F:
            """Fallback no-op @override decorator for Python < 3.12.

            Args:
                method: The method being decorated.

            Returns:
                The method unchanged.
            """
            return method


class TestMain(unittest.TestCase):
    """Tests for main()."""

    @mock.patch.object(linkdirs, "real_main", return_value=[])
    def test_success(self, _unused_mock_real_main: mock.Mock) -> None:
        """Successful run."""
        with mock.patch.object(sys, "stderr", new_callable=io.StringIO) as mock_stderr:
            exit_code = linkdirs.main(argv=[])
            warnings = mock_stderr.getvalue()
            self.assertEqual("", warnings)
        self.assertEqual(0, exit_code)

    @mock.patch.object(sys, "stdout", new_callable=io.StringIO)
    @mock.patch.object(linkdirs, "real_main", return_value=["a message"])
    def test_failure(
        self,
        _unused_mock_real_main: mock.Mock,
        mock_stdout: io.StringIO,
    ) -> None:
        """Failed run."""
        exit_code = linkdirs.main(argv=[])
        self.assertEqual("a message\n", mock_stdout.getvalue())
        self.assertEqual(1, exit_code)


class TestIntegration(fake_filesystem_unittest.TestCase):
    """Integration tests: exercise as much code as possible.

    Use cases to test:
    - Nothing needs to be done.
    - Missing file gets created.
    - File with same contents is replaced with link.
    - Excluded files/dirs are ignored.
    - Report unexpected files.
    - Delete unexpected files.
    - Report diffs.
    - Bad arguments are caught.
    - Force deletes existing files and directories.
    - Dry-run.
    """

    def assert_files_are_linked(self, file1: str, file2: str):
        """Assert that two files are linked."""
        self.assertTrue(os.path.samefile(file1, file2))

    @override
    def setUp(self) -> None:
        # Do not truncate diffs.
        self.maxDiff: int | None = 1000000
        self.setUpPyfakefs()

    def create_file(self, filename: str | Path, contents: str = "") -> None:
        """Create a file and any missing parent directories."""
        path = Path(os.fspath(filename))
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(contents, encoding="utf-8")

    def create_files(self, string: str):
        """Create files in a newline-separated string of files.

        Format:
        - # Comments and empty lines are ignored.
        - file1=file2 => make file2 a hard link to file1.
        - file1->file2 => make file1 a symbolic link to file2.
        - file1 => create file1 with no contents.
        - file1:foo bar baz => create file1 containing "foo bar baz".
        - directory/ => filenames ending in a / create directories.
        It is safe to repeat files, but existing files will not be changed in any
        way so you can't replace the contents of a file.

        Args:
            string: str, string listing files as described above.
        """
        for line in string.split("\n"):
            line = line.strip()
            if not line or line.startswith("#"):
                continue

            if "=" in line:
                # Hard link.
                src, dest = line.split("=")
                # This allows creating a file with specific contents and then linking it
                # later.
                if not os.path.exists(src):
                    self.create_file(src)
                directory = os.path.dirname(dest)
                if not os.path.exists(directory):
                    os.makedirs(directory)
                os.link(src, dest)
                continue

            if "->" in line:
                # Symbolic link.
                link, target = line.split("->")
                directory = os.path.dirname(link)
                if not os.path.exists(directory):
                    os.makedirs(directory)
                os.symlink(target, link)
                continue

            if ":" in line:
                filename, contents = line.split(":")
            else:
                filename, contents = (line, "")
            if os.path.exists(filename):
                continue
            if filename.endswith(os.sep):
                os.makedirs(filename)
            else:
                self.create_file(filename, contents=contents)

    def test_nothing_changes(self):
        """Nothing needs to be done."""
        src_file = "/a/b/c/file"
        dest_file = "/z/y/x/file"
        self.create_files(f"{src_file}={dest_file}")
        self.assert_files_are_linked(src_file, dest_file)

        linkdirs.real_main(
            argv=["linkdirs", os.path.dirname(src_file), os.path.dirname(dest_file)]
        )
        self.assert_files_are_linked(src_file, dest_file)

    def test_git_subdirectory_is_ignored(self):
        """.git isn't linked, testing that --ignore_pattern works."""
        src_dir = "/a/b/c/dir"
        dest_dir = "/z/y/x/dir"
        files_to_create = f"""
        {src_dir}/.git/config:pretend config
        {dest_dir}/
        """
        self.create_files(files_to_create)

        linkdirs.real_main(argv=["linkdirs", src_dir, dest_dir])
        self.assertFalse(os.path.exists(os.path.join(dest_dir, ".git", "config")))

    def test_dest_perms_unchanged(self):
        """Destination directory perms don't change unnecessarily."""
        src_dir = "/a/b/c/dir"
        dest_dir = "/z/y/x/dir"
        files_to_create = f"""
        {src_dir}/
        {dest_dir}/
        """
        self.create_files(files_to_create)
        mode = int("0755", base=8)
        os.chmod(src_dir, mode)
        os.chmod(dest_dir, mode)

        with mock.patch.object(os, "chmod") as fake_chmod:
            linkdirs.real_main(
                argv=["linkdirs", os.path.dirname(src_dir), os.path.dirname(dest_dir)]
            )
            fake_chmod.assert_not_called()

    def test_dest_perms_are_changed(self):
        """Destination directory perms change if necessary."""
        src_dir = "/a/b/c/dir"
        dest_dir = "/z/y/x/dir"
        src_mode = int("0755", base=8)
        dest_mode = int("0700", base=8)
        os.makedirs(src_dir)
        os.makedirs(dest_dir)
        os.chmod(src_dir, src_mode)
        os.chmod(dest_dir, src_mode)
        subdirs = ["1", "2", "3", "4"]
        for subdir in subdirs:
            s_dir = os.path.join(src_dir, subdir)
            d_dir = os.path.join(dest_dir, subdir)
            os.makedirs(s_dir)
            os.chmod(s_dir, src_mode)
            os.makedirs(d_dir)
            if int(subdir) % 2 == 0:
                os.chmod(d_dir, dest_mode)
            else:
                os.chmod(d_dir, src_mode)

        linkdirs.real_main(
            argv=["linkdirs", os.path.dirname(src_dir), os.path.dirname(dest_dir)]
        )
        self.assertEqual(src_mode, stat.S_IMODE(os.stat(dest_dir).st_mode))
        for subdir in subdirs:
            d_dir = os.path.join(dest_dir, subdir)
            self.assertEqual(src_mode, stat.S_IMODE(os.stat(d_dir).st_mode))

    def test_missing_file_is_created(self):
        """Missing file gets created."""
        src_file = "/a/b/c/file"
        self.create_files(f"{src_file}:qwerty")

        dest_file = "/z/y/x/file"
        linkdirs.real_main(
            argv=["linkdirs", os.path.dirname(src_file), os.path.dirname(dest_file)]
        )
        self.assert_files_are_linked(src_file, dest_file)

    def test_source_dir_replaced_once(self):
        """/src/foo/src/bar => /dest/foo/src/bar, not /dest/foo/dest/bar."""
        src_file = "/a/b/foo/a/b/file"
        self.create_files(f"{src_file}:qwerty")

        dest_file = "/z/y/foo/a/b/file"
        linkdirs.real_main(argv=["linkdirs", "/a/b", "/z/y"])
        self.assert_files_are_linked(src_file, dest_file)

    def test_replace_same_contents(self):
        """File with same contents is replaced with link."""
        src_file = "/a/b/c/file"
        dest_file = "/z/y/x/file"
        self.create_files(f"{src_file}:qwerty")
        self.create_files(f"{dest_file}:qwerty")

        with mock.patch.object(sys, "stdout", new_callable=io.StringIO) as mock_stdout:
            linkdirs.real_main(
                argv=["linkdirs", os.path.dirname(src_file), os.path.dirname(dest_file)]
            )
            self.assert_files_are_linked(src_file, dest_file)
            expected = (
                "/a/b/c/file and /z/y/x/file are different files but have the"
                " same contents; deleting and linking\n"
            )
            self.assertMultiLineEqual(expected, mock_stdout.getvalue())

    def test_ignoring_symlinks(self):
        """Symlinks are ignored when requested."""
        src_dir = "/a/b/c"
        dest_dir = "/z/y/x"
        os.makedirs(src_dir)
        os.makedirs(dest_dir)
        os.symlink(
            os.path.join(src_dir, "sym-source"), os.path.join(src_dir, "sym-dest")
        )

        with mock.patch.object(sys, "stdout", new_callable=io.StringIO) as mock_stdout:
            linkdirs.real_main(
                argv=["linkdirs", "--ignore_symlinks", src_dir, dest_dir]
            )
            actual = mock_stdout.getvalue()
            self.assertFalse("Ignoring symbolic link" in actual)

    def test_report_unexpected_files(self):
        """Report unexpected files."""
        src_dir = "/a/b/c"
        dest_dir = "/z/y/x"
        files_to_create = f"""
        {src_dir}/file
        # 'asdf' subdir exists here, so it will be checked in dest_dir.
        {src_dir}/asdf/file
        {src_dir}/asdf/ignore-some/dont-ignore
        {dest_dir}/asdf/ignore-some/dont-ignore
        {dest_dir}/pinky
        {dest_dir}/the_brain
        # Ensure there is a subdir that should not be reported.
        {dest_dir}/subdir/
        # And also a subdir that will be reported.
        {dest_dir}/asdf/report_me/
        # Ignore this file and directory.
        {dest_dir}/asdf/ignore-some/should-be-ignored/a-file
        {dest_dir}/asdf/delete dir with spaces/delete file with spaces
        # Symlink that should be ignored
        {dest_dir}/symlink-to-ignore -> /tmp/foo
        # Symlink that should be reported
        {dest_dir}/asdf/symlink-to-report->/tmp/foo
        """
        self.create_files(files_to_create)

        ignore_patterns_filename = "ignore_patterns"
        ignore_patterns_contents = """
        **/ignore-some/should-be-ignored
        """
        with open(ignore_patterns_filename, "w", encoding="utf8") as ignore_patterns_fh:
            ignore_patterns_fh.write(ignore_patterns_contents)

        actual = linkdirs.real_main(
            argv=[
                "linkdirs",
                "--report_unexpected_files",
                "--ignore_unexpected_children",
                f"--ignore_file={ignore_patterns_filename}",
                src_dir,
                dest_dir,
            ]
        )
        expected = [
            "Unexpected directory: /z/y/x/asdf/delete dir with spaces",
            "Unexpected directory: /z/y/x/asdf/report_me",
            "Unexpected file: /z/y/x/asdf/delete dir with spaces/delete "
            + "file with spaces",
            "Unexpected file: /z/y/x/asdf/symlink-to-report",
            "Unexpected file: /z/y/x/pinky",
            "Unexpected file: /z/y/x/the_brain",
            "rm '/z/y/x/asdf/delete dir with spaces/delete file with spaces' "
            + "/z/y/x/asdf/symlink-to-report /z/y/x/pinky /z/y/x/the_brain",
            "rmdir '/z/y/x/asdf/delete dir with spaces' /z/y/x/asdf/report_me",
        ]
        self.assertEqual(expected, actual)
        # Unexpected files should not be deleted.
        self.assertTrue(os.path.exists("/z/y/x/the_brain"))

    def test_delete_unexpected_files(self):
        """Delete unexpected files."""
        src_dir = "/a/b/c"
        dest_dir = "/z/y/x"
        files_to_create = f"""
        {src_dir}/file
        # 'asdf' subdir exists here, so it will be checked in dest_dir.
        {src_dir}/asdf/file
        {dest_dir}/pinky
        {dest_dir}/the_brain
        # Ensure there is a subdir that should not be reported.
        {dest_dir}/subdir/
        # Symlink that should be ignored
        {dest_dir}/symlink-to-ignore->/tmp/foo
        # Symlink that should be deleted
        {dest_dir}/asdf/symlink-to-delete->/tmp/foo
        """
        self.create_files(files_to_create)

        actual = linkdirs.real_main(
            argv=[
                "linkdirs",
                "--delete_unexpected_files",
                "--ignore_unexpected_children",
                src_dir,
                dest_dir,
            ]
        )
        self.assertEqual([], actual)
        # Unexpected files should be deleted.
        self.assertFalse(os.path.exists("/z/y/x/the_brain"))
        self.assertFalse(os.path.exists("/z/y/x/pinky"))
        self.assertTrue(os.path.lexists("/z/y/x/symlink-to-ignore"))
        self.assertFalse(os.path.lexists("/z/y/x/asdf/symlink-to-delete"))

    def test_delete_unexp_keeps_dirs(self):
        """Delete unexpected files but not directories."""
        src_dir = "/a/b/c"
        dest_dir = "/z/y/x"
        files_to_create = f"""
        {src_dir}/file
        # 'asdf' subdir exists here, so it will be checked in dest_dir.
        {src_dir}/asdf/file
        {dest_dir}/pinky
        {dest_dir}/the_brain
        # Ensure there is a subdir that should not be reported.
        {dest_dir}/subdir/
        # And also subdirs that will be reported.
        {dest_dir}/asdf/report_me/
        {dest_dir}/asdf/report_me_too/
        """
        self.create_files(files_to_create)

        actual = linkdirs.real_main(
            argv=[
                "linkdirs",
                "--delete_unexpected_files",
                "--ignore_unexpected_children",
                src_dir,
                dest_dir,
            ]
        )
        expected = [
            "Refusing to delete directories without --force/-f:"
            + " /z/y/x/asdf/report_me /z/y/x/asdf/report_me_too",
            "Unexpected directory: /z/y/x/asdf/report_me",
            "Unexpected directory: /z/y/x/asdf/report_me_too",
            "rmdir /z/y/x/asdf/report_me_too /z/y/x/asdf/report_me",
        ]
        self.assertEqual(expected, actual)
        # Unexpected files should be deleted.
        self.assertFalse(os.path.exists("/z/y/x/the_brain"))
        self.assertFalse(os.path.exists("/z/y/x/pinky"))
        # But not unexpected directories.
        self.assertTrue(os.path.exists("/z/y/x/asdf/report_me"))

    def test_force_removes_unexp_dirs(self):
        """Delete unexpected files and directories with --force."""
        src_dir = "/a/b/c"
        dest_dir = "/z/y/x"
        files_to_create = f"""
        {src_dir}/file
        # 'asdf' subdir exists here, so it will be checked in dest_dir.
        {src_dir}/asdf/file
        {dest_dir}/pinky
        {dest_dir}/the_brain
        # Ensure there is a subdir that should not be reported.
        {dest_dir}/subdir/
        # And also a subdir that will be removed.
        {dest_dir}/asdf/delete_me/
        # And create a nested subdir that will be removed.  This ensures that nested
        # subdirs are handled correctly, i.e. we don't delete the parent and then
        # fail to delete the child.
        {dest_dir}/asdf/delete_me/delete_me_too/
        """
        self.create_files(files_to_create)

        actual = linkdirs.real_main(
            argv=[
                "linkdirs",
                "--delete_unexpected_files",
                "--ignore_unexpected_children",
                "--force",
                src_dir,
                dest_dir,
            ]
        )
        self.assertEqual([], actual)
        # Unexpected files should be deleted.
        self.assertFalse(os.path.exists("/z/y/x/the_brain"))
        self.assertFalse(os.path.exists("/z/y/x/pinky"))
        # And unexpected directories.
        self.assertFalse(os.path.exists("/z/y/x/asdf/delete_me"))

    def test_exclusions_are_ignored(self):
        """Excluded files/dirs are ignored."""
        src_dir = "/a/b/c"
        files_to_create = f"""
        {src_dir}/harry/link_me
        {src_dir}/harry/me_too
        {src_dir}/murphy/link_me
        {src_dir}/murphy/me_too
        {src_dir}/ignore/subdir-link/test3
        # Everything below here is excluded so should not be linked.
        # Ignored by ignore-me*
        {src_dir}/harry/ignore-me1
        {src_dir}/harry/ignore-me2
        {src_dir}/harry/ignore-me3
        # Ignored by pinky
        {src_dir}/harry/pinky
        # Ignored by the_brain
        {src_dir}/harry/the_brain
        # Ignored by loki
        {src_dir}/loki/link_me
        {src_dir}/loki/me_too
        {src_dir}/loki/pinky
        {src_dir}/loki/the_brain
        # Ignored by molly
        {src_dir}/molly/link_me
        {src_dir}/molly/me_too
        {src_dir}/molly/pinky
        {src_dir}/molly/the_brain
        # Ignored by pinky
        {src_dir}/murphy/pinky
        # Ignored by the_brain
        {src_dir}/murphy/the_brain
        # Ignored by ignore/subdir
        {src_dir}/ignore/subdir/test1
        {src_dir}/ignore/subdir/test2
        """
        self.create_files(files_to_create)

        ignore_patterns_filename = "ignore_patterns"
        ignore_patterns_contents = """
        # Files to ignore.
        pinky
        the_brain
        # Directories to ignore.
        loki
        molly
        # Patterns to ignore.
        ignore-me*
        ignore/subdir
        """
        with open(ignore_patterns_filename, "w", encoding="utf8") as ignore_patterns_fh:
            ignore_patterns_fh.write(ignore_patterns_contents)

        dest_dir = "/z/y/x"
        linkdirs.real_main(
            argv=[
                "linkdirs",
                f"--ignore_file={ignore_patterns_filename}",
                "--ignore_unexpected_children",
                src_dir,
                dest_dir,
            ]
        )

        found_files: list[str] = []
        for dirpath, _unused_x, filenames in os.walk(dest_dir):
            for filename in filenames:
                found_files.append(os.path.join(dirpath, filename))
        expected = [
            "harry/link_me",
            "harry/me_too",
            "ignore/subdir-link/test3",
            "murphy/link_me",
            "murphy/me_too",
        ]
        expected = [os.path.join(dest_dir, x) for x in expected]
        self.assertCountEqual(expected, found_files)

    def test_directory_only_ignore_pattern(self):
        """A pattern with a trailing slash ignores directories but not files."""
        src_dir = "/a/b/c"
        dest_dir = "/z/y/x"
        files_to_create = f"""
        {src_dir}/only_dir/should_be_ignored
        {src_dir}/sub/only_dir
        {dest_dir}/sub/nested/only_dir/ignored_unexpected
        """
        self.create_files(files_to_create)

        actual = linkdirs.real_main(
            argv=[
                "linkdirs",
                "--ignore_pattern=only_dir/",
                "--report_unexpected_files",
                "--ignore_unexpected_children",
                src_dir,
                dest_dir,
            ]
        )
        self.assertEqual(
            [
                "Unexpected directory: /z/y/x/sub/nested",
                "rmdir /z/y/x/sub/nested",
            ],
            actual,
        )
        self.assertFalse(os.path.exists(os.path.join(dest_dir, "only_dir")))
        self.assert_files_are_linked(
            os.path.join(src_dir, "sub", "only_dir"),
            os.path.join(dest_dir, "sub", "only_dir"),
        )

    def test_reinclude_files_in_ignored_directories(self):
        """Specific files inside ignored directories can be re-included."""
        src_dir = "/a/b/c"
        dest_dir = "/z/y/x"
        files_to_create = f"""
        {src_dir}/foo/keep.conf:keep1
        {src_dir}/foo/ignored.txt:ignore1
        {src_dir}/foo/sub/nested_keep.conf:keep2
        {src_dir}/foo/sub/ignored2.txt:ignore2
        {src_dir}/foo/other_sub/ignored3.txt:ignore3
        {src_dir}/bar/a/b.txt:keep3
        {src_dir}/bar/ignored.txt:ignore4
        {src_dir}/empty_ignored/ignored.txt:ignore5
        """
        self.create_files(files_to_create)
        os.chmod(os.path.join(src_dir, "foo"), 0o700)
        os.chmod(os.path.join(src_dir, "foo", "sub"), 0o750)

        ignore_patterns_filename = "ignore_patterns"
        ignore_patterns_contents = """
        foo/
        !foo/keep.conf
        !foo/sub/nested_keep.conf
        bar
        !bar/a/b.txt
        empty_ignored/
        !empty_ignored/nonexistent.conf
        """
        with open(ignore_patterns_filename, "w", encoding="utf8") as fh:
            fh.write(ignore_patterns_contents)

        actual = linkdirs.real_main(
            argv=[
                "linkdirs",
                f"--ignore_file={ignore_patterns_filename}",
                src_dir,
                dest_dir,
            ]
        )
        self.assertEqual([], actual)

        found_files: list[str] = []
        for dirpath, _unused_dirs, filenames in os.walk(dest_dir):
            for filename in filenames:
                found_files.append(os.path.join(dirpath, filename))
        expected = [
            os.path.join(dest_dir, "foo", "keep.conf"),
            os.path.join(dest_dir, "foo", "sub", "nested_keep.conf"),
            os.path.join(dest_dir, "bar", "a", "b.txt"),
        ]
        self.assertCountEqual(expected, found_files)
        self.assertEqual(
            0o700, stat.S_IMODE(os.stat(os.path.join(dest_dir, "foo")).st_mode)
        )
        self.assertEqual(
            0o750, stat.S_IMODE(os.stat(os.path.join(dest_dir, "foo", "sub")).st_mode)
        )
        self.assertFalse(os.path.exists(os.path.join(dest_dir, "foo", "other_sub")))
        self.assertFalse(os.path.exists(os.path.join(dest_dir, "empty_ignored")))

    def test_reinclude_subdirectory_in_ignored_directory(self):
        """A subdirectory inside an ignored directory can be re-included."""
        src_dir = "/a/b/c"
        dest_dir = "/z/y/x"
        files_to_create = f"""
        {src_dir}/foo/ignored.txt
        {src_dir}/foo/sub/keep.txt
        {src_dir}/foo/sub/secret.txt
        {src_dir}/foo/empty_sub/
        """
        self.create_files(files_to_create)

        ignore_patterns_filename = "ignore_patterns"
        ignore_patterns_contents = """
        foo/
        !foo/sub/
        foo/sub/secret.txt
        !foo/empty_sub/
        """
        with open(ignore_patterns_filename, "w", encoding="utf8") as fh:
            fh.write(ignore_patterns_contents)

        actual = linkdirs.real_main(
            argv=[
                "linkdirs",
                f"--ignore_file={ignore_patterns_filename}",
                src_dir,
                dest_dir,
            ]
        )
        self.assertEqual([], actual)
        self.assert_files_are_linked(
            os.path.join(src_dir, "foo", "sub", "keep.txt"),
            os.path.join(dest_dir, "foo", "sub", "keep.txt"),
        )
        self.assertFalse(os.path.exists(os.path.join(dest_dir, "foo", "ignored.txt")))
        self.assertFalse(
            os.path.exists(os.path.join(dest_dir, "foo", "sub", "secret.txt"))
        )
        self.assertTrue(os.path.isdir(os.path.join(dest_dir, "foo", "empty_sub")))

    def test_reinclude_wildcards_and_double_star(self):
        """Wildcard, double-star, unanchored, and root-anchored negations work."""
        src_dir = "/a/b/c"
        dest_dir = "/z/y/x"
        files_to_create = f"""
        {src_dir}/root_only.txt
        {src_dir}/glob_dir/a.conf
        {src_dir}/glob_dir/a.txt
        {src_dir}/glob_dir/sub/b.conf
        {src_dir}/deep/keep.txt
        {src_dir}/deep/a/b/keep.txt
        {src_dir}/deep/a/b/other.txt
        {src_dir}/deep_anywhere/x/y/anywhere.txt
        {src_dir}/deep_anywhere/x/y/ignored.txt
        {src_dir}/unanchored_dir/unanchored.txt
        {src_dir}/unanchored_dir/ignored.txt
        """
        self.create_files(files_to_create)

        # First test anchored wildcards and mid-pattern '**' (no unanchored
        # negations so unrelated ignored subdirs get pruned).
        ignore_patterns_filename = "ignore_patterns"
        ignore_patterns_contents = """
        root_only.txt
        !/root_only.txt
        glob_dir/
        !glob_dir/*.conf
        deep/
        !deep/**/keep.txt
        deep_anywhere/
        unanchored_dir/
        """
        with open(ignore_patterns_filename, "w", encoding="utf8") as fh:
            fh.write(ignore_patterns_contents)

        actual = linkdirs.real_main(
            argv=[
                "linkdirs",
                f"--ignore_file={ignore_patterns_filename}",
                src_dir,
                dest_dir,
            ]
        )
        self.assertEqual([], actual)
        self.assert_files_are_linked(
            os.path.join(src_dir, "root_only.txt"),
            os.path.join(dest_dir, "root_only.txt"),
        )
        self.assert_files_are_linked(
            os.path.join(src_dir, "glob_dir", "a.conf"),
            os.path.join(dest_dir, "glob_dir", "a.conf"),
        )
        self.assertFalse(os.path.exists(os.path.join(dest_dir, "glob_dir", "a.txt")))
        self.assertFalse(os.path.exists(os.path.join(dest_dir, "glob_dir", "sub")))
        self.assert_files_are_linked(
            os.path.join(src_dir, "deep", "keep.txt"),
            os.path.join(dest_dir, "deep", "keep.txt"),
        )
        self.assert_files_are_linked(
            os.path.join(src_dir, "deep", "a", "b", "keep.txt"),
            os.path.join(dest_dir, "deep", "a", "b", "keep.txt"),
        )
        self.assertFalse(
            os.path.exists(os.path.join(dest_dir, "deep", "a", "b", "other.txt"))
        )
        self.assertFalse(os.path.exists(os.path.join(dest_dir, "deep_anywhere")))
        self.assertFalse(os.path.exists(os.path.join(dest_dir, "unanchored_dir")))

        # Next test leading '**/' and unanchored basename negation patterns.
        ignore_patterns_contents_2 = """
        deep_anywhere/
        !**/anywhere.txt
        """
        with open(ignore_patterns_filename, "w", encoding="utf8") as fh:
            fh.write(ignore_patterns_contents_2)
        dest_dir_2 = "/z/y/x2"
        actual = linkdirs.real_main(
            argv=[
                "linkdirs",
                f"--ignore_file={ignore_patterns_filename}",
                src_dir,
                dest_dir_2,
            ]
        )
        self.assertEqual([], actual)
        self.assert_files_are_linked(
            os.path.join(src_dir, "deep_anywhere", "x", "y", "anywhere.txt"),
            os.path.join(dest_dir_2, "deep_anywhere", "x", "y", "anywhere.txt"),
        )
        self.assertFalse(
            os.path.exists(
                os.path.join(dest_dir_2, "deep_anywhere", "x", "y", "ignored.txt")
            )
        )

        ignore_patterns_contents_3 = """
        unanchored_dir/
        !unanchored.txt
        """
        with open(ignore_patterns_filename, "w", encoding="utf8") as fh:
            fh.write(ignore_patterns_contents_3)
        dest_dir_3 = "/z/y/x3"
        actual = linkdirs.real_main(
            argv=[
                "linkdirs",
                f"--ignore_file={ignore_patterns_filename}",
                src_dir,
                dest_dir_3,
            ]
        )
        self.assertEqual([], actual)
        self.assert_files_are_linked(
            os.path.join(src_dir, "unanchored_dir", "unanchored.txt"),
            os.path.join(dest_dir_3, "unanchored_dir", "unanchored.txt"),
        )
        self.assertFalse(
            os.path.exists(os.path.join(dest_dir_3, "unanchored_dir", "ignored.txt"))
        )

    def test_reinclude_report_unexpected_files(self):
        """Unexpected re-included files are reported while ignored siblings are not."""
        src_dir = "/a/b/c"
        dest_dir = "/z/y/x"
        files_to_create = f"""
        {src_dir}/foo/keep1.conf
        {src_dir}/parent/normal.txt
        {dest_dir}/foo/keep1.conf
        {dest_dir}/foo/keep2.conf
        {dest_dir}/foo/extra_ignored.txt
        {dest_dir}/foo/extra_ignored_dir/file
        {dest_dir}/parent/ignored_dir/stale.conf
        {dest_dir}/parent/ignored_dir/ignored_sibling.txt
        """
        self.create_files(files_to_create)

        ignore_patterns_filename = "ignore_patterns"
        ignore_patterns_contents = """
        foo/
        !foo/*.conf
        parent/ignored_dir/
        !parent/ignored_dir/stale.conf
        """
        with open(ignore_patterns_filename, "w", encoding="utf8") as fh:
            fh.write(ignore_patterns_contents)

        actual = linkdirs.real_main(
            argv=[
                "linkdirs",
                "--report_unexpected_files",
                "--ignore_unexpected_children",
                f"--ignore_file={ignore_patterns_filename}",
                src_dir,
                dest_dir,
            ]
        )
        expected = [
            "Unexpected file: /z/y/x/foo/keep2.conf",
            "Unexpected file: /z/y/x/parent/ignored_dir/stale.conf",
            "rm /z/y/x/foo/keep2.conf /z/y/x/parent/ignored_dir/stale.conf",
        ]
        self.assertEqual(expected, actual)

    def test_debug_file_exclusion_with_reinclusion(self):
        """Debug output logs traversed ignored dirs and negation matches."""
        src_dir = "/a/b/c"
        dest_dir = "/z/y/x"
        files_to_create = f"""
        {src_dir}/.git/config
        {src_dir}/foo/keep.conf
        {src_dir}/foo/ignored.txt
        {dest_dir}/
        """
        self.create_files(files_to_create)

        ignore_patterns_filename = "ignore_patterns"
        ignore_patterns_contents = """
        foo/
        !foo/keep.conf
        """
        with open(ignore_patterns_filename, "w", encoding="utf8") as fh:
            fh.write(ignore_patterns_contents)

        with mock.patch.object(sys, "stdout", new_callable=io.StringIO) as mock_stdout:
            linkdirs.real_main(
                argv=[
                    "linkdirs",
                    "--debug_file_exclusion",
                    f"--ignore_file={ignore_patterns_filename}",
                    src_dir,
                    dest_dir,
                ]
            )
            output = mock_stdout.getvalue()
            self.assertIn(
                f"DEBUG: Excluding {Path(src_dir) / '.git'}: matched ignore pattern .git",
                output,
            )
            self.assertNotIn(".git/config", output)
            self.assertIn(
                f"DEBUG: Traversing ignored directory {Path(src_dir) / 'foo'}: "
                + "matched ignore pattern foo/, but may contain re-included entries",
                output,
            )
            self.assertIn(
                f"DEBUG: Including {Path(src_dir) / 'foo' / 'keep.conf'}: "
                + "matched negation pattern !foo/keep.conf",
                output,
            )
            self.assertIn(
                f"DEBUG: Excluding {Path(src_dir) / 'foo' / 'ignored.txt'}: "
                + "matched ignore pattern foo/",
                output,
            )

    def test_exclusions_do_not_match_cli_arguments(self):
        """Excluding `src` shouldn't exclude cli arguments that include `src`"""
        src_dir = "/a/b/c"
        files_to_create = f"""
        {src_dir}/harry/link_me
        """
        self.create_files(files_to_create)

        ignore_patterns_filename = "ignore_patterns"
        ignore_patterns_contents = """
        # This shouldn't have any effect on linking because it's only found in src_dir.
        b
        """
        with open(ignore_patterns_filename, "w", encoding="utf8") as ignore_patterns_fh:
            ignore_patterns_fh.write(ignore_patterns_contents)

        dest_dir = "/z/y/x"
        linkdirs.real_main(
            argv=[
                "linkdirs",
                f"--ignore_file={ignore_patterns_filename}",
                # Report unexpected files because it exercises more code
                # paths.
                "--report_unexpected_files",
                "--ignore_unexpected_children",
                src_dir,
                dest_dir,
            ]
        )

        files: list[str] = []
        for dirpath, _unused_x, filenames in os.walk(dest_dir):
            for filename in filenames:
                files.append(os.path.join(dirpath, filename))
        files.sort()
        expected = [
            "harry/link_me",
        ]
        expected = [os.path.join(dest_dir, x) for x in expected]
        self.assertEqual(expected, files)

    def test_report_diffs(self):
        """Report diffs."""
        src_file = "/a/b/c/file"
        dest_file = "/z/y/x/file"
        files_to_create = f"""
        {src_file}:qwerty
        {dest_file}:asdf
        """
        self.create_files(files_to_create)

        # Test without --force to generate diffs.
        actual = linkdirs.real_main(
            argv=["linkdirs", os.path.dirname(src_file), os.path.dirname(dest_file)]
        )
        # Strip off timestamps.
        actual = [re.sub(r"\t.*$", "\t", x) for x in actual]
        expected = [
            f"--- {dest_file}\t",
            f"+++ {src_file}\t",
            "@@ -1 +1 @@",
            "-asdf",
            "+qwerty",
        ]
        self.assertEqual(expected, actual)

        # Test with --force to overwrite.
        actual = linkdirs.real_main(
            argv=[
                "linkdirs",
                "--force",
                os.path.dirname(src_file),
                os.path.dirname(dest_file),
            ]
        )
        self.assertEqual([], actual)
        self.assert_files_are_linked(src_file, dest_file)

    def test_diff_tool_dryrun(self):
        """Test diff_tool in dryrun mode."""
        src_file = "/a/b/c/file"
        dest_file = "/z/y/x/file"
        files_to_create = f"""
        {src_file}:qwerty
        {dest_file}:asdf
        """
        self.create_files(files_to_create)

        with (
            mock.patch.object(sys, "stdout", new_callable=io.StringIO) as mock_stdout,
            mock.patch.object(subprocess, "run") as mock_run,
        ):
            actual = linkdirs.real_main(
                argv=[
                    "linkdirs",
                    "--diff_tool",
                    "vimdiff",
                    "--dryrun",
                    os.path.dirname(src_file),
                    os.path.dirname(dest_file),
                ]
            )
            mock_run.assert_not_called()
            actual = [re.sub(r"\t.*$", "\t", x) for x in actual]
            expected = [
                f"--- {dest_file}\t",
                f"+++ {src_file}\t",
                "@@ -1 +1 @@",
                "-asdf",
                "+qwerty",
            ]
            self.assertEqual(expected, actual)
            self.assertIn(f"vimdiff {src_file} {dest_file}\n", mock_stdout.getvalue())

    def test_diff_tool_resolves_diff(self):
        """Test diff_tool resolves diff and links files."""
        src_file = "/a/b/c/file"
        dest_file = "/z/y/x/file"
        files_to_create = f"""
        {src_file}:qwerty
        {dest_file}:asdf
        """
        self.create_files(files_to_create)

        def resolve_diff(
            _cmd: list[str], **_kwargs: object
        ) -> subprocess.CompletedProcess[str]:
            with open(dest_file, "w", encoding="utf8") as fh:
                fh.write("qwerty")
            mock_proc = cast(
                subprocess.CompletedProcess[str],
                mock.create_autospec(subprocess.CompletedProcess, instance=True),
            )
            mock_proc.returncode = 0
            return mock_proc

        with (
            mock.patch.object(subprocess, "run", side_effect=resolve_diff) as mock_run,
            mock.patch.object(sys, "stdout", new_callable=io.StringIO) as mock_stdout,
        ):
            actual = linkdirs.real_main(
                argv=[
                    "linkdirs",
                    "--diff_tool",
                    "vimdiff",
                    os.path.dirname(src_file),
                    os.path.dirname(dest_file),
                ]
            )
            self.assertEqual([], actual)
            self.assert_files_are_linked(src_file, dest_file)
            mock_run.assert_called_once_with(
                ["vimdiff", src_file, dest_file], check=False
            )
            self.assertIn(
                f"{src_file} and {dest_file} are different files but have the"
                + " same contents; deleting and linking\n",
                mock_stdout.getvalue(),
            )

    def test_diff_tool_with_placeholders(self):
        """Test diff_tool with {dest} and {source} placeholders."""
        src_file = "/a/b/c/file"
        dest_file = "/z/y/x/file"
        files_to_create = f"""
        {src_file}:qwerty
        {dest_file}:asdf
        """
        self.create_files(files_to_create)

        def resolve_diff(
            _cmd: list[str], **_kwargs: object
        ) -> subprocess.CompletedProcess[str]:
            with open(dest_file, "w", encoding="utf8") as fh:
                fh.write("qwerty")
            mock_proc = cast(
                subprocess.CompletedProcess[str],
                mock.create_autospec(subprocess.CompletedProcess, instance=True),
            )
            mock_proc.returncode = 0
            return mock_proc

        with mock.patch.object(subprocess, "run", side_effect=resolve_diff) as mock_run:
            actual = linkdirs.real_main(
                argv=[
                    "linkdirs",
                    "--difftool",
                    "nvim -d {dest} {source}",
                    os.path.dirname(src_file),
                    os.path.dirname(dest_file),
                ]
            )
            self.assertEqual([], actual)
            self.assert_files_are_linked(src_file, dest_file)
            mock_run.assert_called_once_with(
                ["nvim", "-d", dest_file, src_file], check=False
            )

    def test_diff_tool_unresolved_diff(self):
        """Test diff_tool when diff is not resolved."""
        src_file = "/a/b/c/file"
        dest_file = "/z/y/x/file"
        files_to_create = f"""
        {src_file}:qwerty
        {dest_file}:asdf
        """
        self.create_files(files_to_create)

        mock_proc = cast(
            subprocess.CompletedProcess[str],
            mock.create_autospec(subprocess.CompletedProcess, instance=True),
        )
        mock_proc.returncode = 0
        with mock.patch.object(subprocess, "run", return_value=mock_proc) as mock_run:
            actual = linkdirs.real_main(
                argv=[
                    "linkdirs",
                    "--diff_tool",
                    "vimdiff",
                    os.path.dirname(src_file),
                    os.path.dirname(dest_file),
                ]
            )
            actual = [re.sub(r"\t.*$", "\t", x) for x in actual]
            expected = [
                f"--- {dest_file}\t",
                f"+++ {src_file}\t",
                "@@ -1 +1 @@",
                "-asdf",
                "+qwerty",
            ]
            self.assertEqual(expected, actual)
            self.assertFalse(os.path.samefile(src_file, dest_file))
            mock_run.assert_called_once_with(
                ["vimdiff", src_file, dest_file], check=False
            )

    def test_diff_tool_fails_returncode(self):
        """Test diff_tool when command exits with non-zero status."""
        src_file = "/a/b/c/file"
        dest_file = "/z/y/x/file"
        files_to_create = f"""
        {src_file}:qwerty
        {dest_file}:asdf
        """
        self.create_files(files_to_create)

        mock_proc = cast(
            subprocess.CompletedProcess[str],
            mock.create_autospec(subprocess.CompletedProcess, instance=True),
        )
        mock_proc.returncode = 2
        with mock.patch.object(subprocess, "run", return_value=mock_proc) as mock_run:
            actual = linkdirs.real_main(
                argv=[
                    "linkdirs",
                    "--diff_tool",
                    "vimdiff",
                    os.path.dirname(src_file),
                    os.path.dirname(dest_file),
                ]
            )
            self.assertEqual(
                [f"Diff tool failed with exit code 2: vimdiff {src_file} {dest_file}"],
                actual,
            )
            self.assertFalse(os.path.samefile(src_file, dest_file))
            mock_run.assert_called_once_with(
                ["vimdiff", src_file, dest_file], check=False
            )

    def test_diff_tool_raises_oserror(self):
        """Test diff_tool when subprocess.run raises OSError."""
        src_file = "/a/b/c/file"
        dest_file = "/z/y/x/file"
        files_to_create = f"""
        {src_file}:qwerty
        {dest_file}:asdf
        """
        self.create_files(files_to_create)

        with mock.patch.object(
            subprocess,
            "run",
            side_effect=FileNotFoundError("No such file or directory: 'nonexistent'"),
        ):
            actual = linkdirs.real_main(
                argv=[
                    "linkdirs",
                    "--diff_tool",
                    "nonexistent",
                    os.path.dirname(src_file),
                    os.path.dirname(dest_file),
                ]
            )
            self.assertEqual(
                [
                    (
                        "Failed to execute diff tool (No such file or directory:"
                        f" 'nonexistent'): nonexistent {src_file} {dest_file}"
                    )
                ],
                actual,
            )
            self.assertFalse(os.path.samefile(src_file, dest_file))

    def test_diff_tool_post_run_compare_error(self):
        """Test diff_tool handling when filecmp.cmp raises OSError after tool runs."""
        src_file = "/a/b/c/file"
        dest_file = "/z/y/x/file"
        files_to_create = f"""
        {src_file}:qwerty
        {dest_file}:asdf
        """
        self.create_files(files_to_create)

        mock_proc = cast(
            subprocess.CompletedProcess[str],
            mock.create_autospec(subprocess.CompletedProcess, instance=True),
        )
        mock_proc.returncode = 0
        call_count = [0]

        def fake_cmp(
            f1: Path | str,
            f2: Path | str,
            shallow: bool = False,
        ) -> bool:
            del f1, f2, shallow
            if call_count[0] == 0:
                call_count[0] += 1
                return False
            raise OSError("Fake disk error")

        with (
            mock.patch.object(subprocess, "run", return_value=mock_proc),
            mock.patch.object(filecmp, "cmp", side_effect=fake_cmp),
        ):
            actual = linkdirs.real_main(
                argv=[
                    "linkdirs",
                    "--diff_tool",
                    "vimdiff",
                    os.path.dirname(src_file),
                    os.path.dirname(dest_file),
                ]
            )
            self.assertEqual(
                [
                    (
                        f"Error comparing {src_file} and {dest_file} after running"
                        " diff tool: Fake disk error"
                    )
                ],
                actual,
            )

    def test_argument_handling(self):
        """Bad arguments are caught."""
        self.assertEqual(
            ["linkdirs [OPTIONS] SOURCE_DIRECTORY [...] DESTINATION_DIRECTORY"],
            linkdirs.real_main(argv=["linkdirs", "--force", "/asdf"]),
        )
        expected = [
            "Cannot enable --delete_unexpected_files without "
            + "--ignore_unexpected_children"
        ]
        actual = linkdirs.real_main(
            argv=["linkdirs", "--delete_unexpected_files", "/asdf", "/qwerty"]
        )
        self.assertEqual(expected, actual)
        self.assertEqual(
            ["--diff_tool cannot be empty"],
            linkdirs.real_main(
                argv=["linkdirs", "--diff_tool", "   ", "/asdf", "/qwerty"]
            ),
        )
        self.assertEqual(
            [
                "Both {source} and {dest} must be specified if either is used in "
                + "--diff_tool"
            ],
            linkdirs.real_main(
                argv=[
                    "linkdirs",
                    "--diff_tool",
                    "vimdiff {source}",
                    "/asdf",
                    "/qwerty",
                ]
            ),
        )
        self.assertEqual(
            [
                "Both {source} and {dest} must be specified if either is used in "
                + "--diff_tool"
            ],
            linkdirs.real_main(
                argv=[
                    "linkdirs",
                    "--difftool",
                    "vimdiff {dest}",
                    "/asdf",
                    "/qwerty",
                ]
            ),
        )

    def test_force_deletes_dest(self):
        """Force deletes existing files and directories."""
        src_dir = "/a/b/c"
        dest_dir = "/z/y/x"
        files_to_create = f"""
        {src_dir}/file1:qwerty
        {src_dir}/file2:asdf
        {src_dir}/file3:pinky
        {src_dir}/dir1/file4
        {dest_dir}/file1:12345
        {dest_dir}/file2/
        {dest_dir}/file3:pinky
        # Subdir in src, file in dest.
        {dest_dir}/dir1:pinky
        """
        self.create_files(files_to_create)

        with mock.patch.object(sys, "stdout", new_callable=io.StringIO) as mock_stdout:
            messages = linkdirs.real_main(
                argv=["linkdirs", "--force", src_dir, dest_dir]
            )
            self.assertEqual([], messages)
            self.assertEqual("", mock_stdout.getvalue())
            for filename in ["file1", "file2", "file3", "dir1/file4"]:
                self.assert_files_are_linked(
                    os.path.join(src_dir, filename), os.path.join(dest_dir, filename)
                )

    def test_dryrun(self):
        """Dry-run."""
        src_dir = "/a/b/c"
        dest_dir = "/z/y/x"
        files_to_create = f"""
        {src_dir}/file1:qwerty
        {src_dir}/file2:asdf
        {src_dir}/file3:pinky
        {src_dir}/file4:brain
        {src_dir}/file5:3 links
        # Test handling a subdir that exists in dest_dir.
        {src_dir}/dir1/file1
        # Test handling a subdir that does not exist in dest_dir.
        {src_dir}/dir2/file1
        # Test handling a destination that isn't a subdir in dest_dir.
        {src_dir}/dir3/file1
        {src_dir}/dir4/file1
        # Test handling a file that is already linked.
        {src_dir}/already-linked={dest_dir}/already-linked

        {dest_dir}/file1:12345
        {dest_dir}/file3:pinky
        # Test handling a destination that isn't a file.
        {dest_dir}/file4/
        # Test handling of multiply linked destination files.
        {dest_dir}/file5:3 links
        {dest_dir}/file5={dest_dir}/file5-file5
        # Test handling of subdirectories.
        {dest_dir}/dir1/
        # Test handling a destination that isn't a subdir.
        {dest_dir}/dir3
        {dest_dir}/dir4
        """
        self.create_files(files_to_create)
        # Set permissions on source directory so they differ from destination directory
        # to check that permissions are reset correctly.
        os.chmod(f"{src_dir}/dir1", 0o700)
        # Test handling of source symlinks - not supported by create_files().
        os.symlink(os.path.join(src_dir, "file5"), os.path.join(src_dir, "file6"))
        os.symlink(os.path.join(src_dir, "file7"), os.path.join(src_dir, "file8"))

        with mock.patch.object(sys, "stdout", new_callable=io.StringIO) as mock_stdout:
            messages = linkdirs.real_main(
                argv=["linkdirs", "--dryrun", src_dir, dest_dir]
            )
            # Strip off timestamps.
            messages = [re.sub(r"\t.*$", "\t", x) for x in messages]
            expected = [
                "--- /z/y/x/file1\t",
                "+++ /a/b/c/file1\t",
                "@@ -1 +1 @@",
                "-12345",
                "+qwerty",
                "/z/y/x/dir3 is not a directory",
                "/z/y/x/dir4 is not a directory",
                "/z/y/x/file4: is not a file",
                "/z/y/x/file5: link count is 2; is this file present in multiple "
                + "source directories?",
                "Ignoring symbolic link /a/b/c/file6",
                "Ignoring symbolic link /a/b/c/file8",
            ]
            self.assertEqual(expected, messages)
            self.assertFalse(
                os.path.samefile(
                    os.path.join(src_dir, "file1"), os.path.join(dest_dir, "file1")
                )
            )
            self.assertTrue(os.path.exists(os.path.join(dest_dir, "file1")))
            self.assertFalse(os.path.exists(os.path.join(dest_dir, "file2")))
            self.assertTrue(os.path.exists(os.path.join(dest_dir, "file3")))
            self.assertFalse(os.path.isdir(os.path.join(dest_dir, "dir2")))
            stdout = "\n".join(
                [
                    "chmod 0700 /z/y/x/dir1",
                    "mkdir /z/y/x/dir2",
                    "ln /a/b/c/file2 /z/y/x/file2",
                    "/a/b/c/file3 and /z/y/x/file3 are different files but have the"
                    + " same contents; deleting and linking",
                    "rm /z/y/x/file3",
                    "ln /a/b/c/file3 /z/y/x/file3",
                    "ln /a/b/c/dir1/file1 /z/y/x/dir1/file1",
                    "ln /a/b/c/dir2/file1 /z/y/x/dir2/file1",
                    "",
                ]
            )
            self.assertMultiLineEqual(stdout, mock_stdout.getvalue())

    def test_dump_config_output(self):
        """Test that --dump_config prints the parsed options."""
        src_dir = "/a/b/c"
        dest_dir = "/z/y/x"
        os.makedirs(src_dir)
        os.makedirs(dest_dir)

        with mock.patch.object(sys, "stdout", new_callable=io.StringIO) as mock_stdout:
            linkdirs.real_main(argv=["linkdirs", "--dump_config", src_dir, dest_dir])
            output = mock_stdout.getvalue()
            self.assertIn("DEBUG: options:", output)
            self.assertIn("'dump_config': True", output)

    def test_debug_file_exclusion_output(self):
        """Test that --debug_file_exclusion prints exclusion debug info."""
        src_dir = "/a/b/c"
        dest_dir = "/z/y/x"
        os.makedirs(os.path.join(src_dir, ".git"))
        os.makedirs(os.path.join(src_dir, "subdir"))
        with open(os.path.join(src_dir, "test.spl"), "w") as f:
            f.write("spell")
        with open(os.path.join(src_dir, "file1"), "w") as f:
            f.write("hello")
        with open(os.path.join(src_dir, "subdir", "ignored_path"), "w") as f:
            f.write("nested")
        os.symlink(
            os.path.join(src_dir, "file1"), os.path.join(src_dir, "symlink_file")
        )
        os.makedirs(dest_dir)
        with open(os.path.join(dest_dir, "dest_file"), "w") as f:
            f.write("dest")
        os.makedirs(os.path.join(dest_dir, "unexpected_dir"))
        os.symlink(
            os.path.join(dest_dir, "dest_file"),
            os.path.join(dest_dir, "unexpected_symlink"),
        )

        with mock.patch.object(sys, "stdout", new_callable=io.StringIO) as mock_stdout:
            linkdirs.real_main(
                argv=[
                    "linkdirs",
                    "--debug_file_exclusion",
                    "--ignore_pattern",
                    "subdir/ignored_path",
                    "--report_unexpected_files",
                    "--ignore_unexpected_children",
                    "--ignore_symlinks",
                    src_dir,
                    dest_dir,
                ]
            )
            output = mock_stdout.getvalue()
            self.assertIn(
                f"DEBUG: Excluding {Path(src_dir) / '.git'}: matched ignore pattern .git",
                output,
            )
            self.assertIn(
                f"DEBUG: Excluding {Path(src_dir) / 'test.spl'}: matched ignore pattern *.spl",
                output,
            )
            self.assertIn(
                f"DEBUG: Excluding {Path(src_dir) / 'subdir' / 'ignored_path'}: matched ignore pattern subdir/ignored_path",
                output,
            )
            self.assertIn(
                f"DEBUG: Excluding {Path(src_dir) / 'symlink_file'}: is a symbolic link",
                output,
            )
            self.assertIn(
                f"DEBUG: Excluding unexpected top-level directory {Path(dest_dir) / 'unexpected_dir'}: ignore_unexpected_children is set",
                output,
            )
            self.assertIn(
                f"DEBUG: Excluding unexpected top-level symlink {Path(dest_dir) / 'unexpected_symlink'}: ignore_unexpected_children is set",
                output,
            )

    def test_two_ignore_files_and_two_source_dirs_reinclusion(self):
        """Filtering and re-inclusion work across two ignore files and two sources."""
        personal_dir = "/src/personal"
        work_dir = "/src/work"
        dest_dir = "/dest"
        files_to_create = f"""
        {personal_dir}/personal_top:p_top
        {personal_dir}/dir/excluded_personal:p_excl
        {personal_dir}/dir/subdir1/excluded_sibling:p_sib
        {personal_dir}/dir/subdir1/subdir2/keep_personal:p_keep
        {personal_dir}/dir/subdir1/subdir2/nested/keep_nested_personal:p_nested
        {personal_dir}/dir/subdir1/subdir2/secret_at_work:p_secret
        {personal_dir}/dir/subdir3/excluded_subdir3:p_sub3
        {work_dir}/work_top:w_top
        {work_dir}/dir/excluded_work:w_excl
        {work_dir}/dir/subdir4/excluded_work_sibling:w_sib
        {work_dir}/dir/subdir4/subdir5/keep_work:w_keep
        {work_dir}/dir/subdir4/subdir5/nested/keep_nested_work:w_nested
        {work_dir}/dir/subdir1/subdir2/work_in_personal_subdir:w_in_p
        {work_dir}/dir/subdir6/excluded_subdir6:w_sub6
        """
        self.create_files(files_to_create)

        personal_ignore = "/etc/personal_ignore"
        work_ignore = "/etc/work_ignore"
        self.create_file(
            personal_ignore,
            textwrap.dedent("""
                # Exclude dir except subdir1/subdir2.
                dir
                !dir/subdir1/subdir2
            """),
        )
        self.create_file(
            work_ignore,
            textwrap.dedent("""
                # Re-include work subdirectories and re-exclude one personal file.
                !dir/subdir4/subdir5
                dir/subdir1/subdir2/secret_at_work
            """),
        )

        actual = linkdirs.real_main(
            argv=[
                "linkdirs",
                f"--ignore_file={personal_ignore}",
                f"--ignore_file={work_ignore}",
                personal_dir,
                work_dir,
                dest_dir,
            ]
        )
        self.assertEqual([], actual)

        found_files: list[str] = []
        for dirpath, _unused_dirs, filenames in os.walk(dest_dir):
            for filename in filenames:
                found_files.append(os.path.join(dirpath, filename))
        expected_personal = [
            "personal_top",
            "dir/subdir1/subdir2/keep_personal",
            "dir/subdir1/subdir2/nested/keep_nested_personal",
        ]
        expected_work = [
            "work_top",
            "dir/subdir1/subdir2/work_in_personal_subdir",
            "dir/subdir4/subdir5/keep_work",
            "dir/subdir4/subdir5/nested/keep_nested_work",
        ]
        expected_all = [
            os.path.join(dest_dir, rel) for rel in expected_personal + expected_work
        ]
        self.assertCountEqual(expected_all, found_files)
        for rel in expected_personal:
            self.assert_files_are_linked(
                os.path.join(personal_dir, rel), os.path.join(dest_dir, rel)
            )
        for rel in expected_work:
            self.assert_files_are_linked(
                os.path.join(work_dir, rel), os.path.join(dest_dir, rel)
            )
        for excluded in [
            "dir/excluded_personal",
            "dir/excluded_work",
            "dir/subdir1/excluded_sibling",
            "dir/subdir1/subdir2/secret_at_work",
            "dir/subdir3",
            "dir/subdir4/excluded_work_sibling",
            "dir/subdir6",
        ]:
            self.assertFalse(os.path.exists(os.path.join(dest_dir, excluded)))

        # Verify unexpected-file reporting respects re-inclusions from both
        # ignore files while ignoring excluded siblings.
        self.create_files(f"""
        {dest_dir}/dir/ignored_extra
        {dest_dir}/dir/subdir4/ignored_sibling_extra
        {dest_dir}/dir/subdir1/subdir2/stale_personal
        {dest_dir}/dir/subdir4/subdir5/stale_work
        """)
        with mock.patch.object(sys, "stdout", new_callable=io.StringIO) as mock_stdout:
            unexpected = linkdirs.real_main(
                argv=[
                    "linkdirs",
                    "--debug_file_exclusion",
                    f"--ignore_file={personal_ignore}",
                    f"--ignore_file={work_ignore}",
                    "--report_unexpected_files",
                    "--ignore_unexpected_children",
                    personal_dir,
                    work_dir,
                    dest_dir,
                ]
            )
            debug_output = mock_stdout.getvalue()
        self.assertEqual(
            [
                f"Unexpected file: {dest_dir}/dir/subdir1/subdir2/stale_personal",
                f"Unexpected file: {dest_dir}/dir/subdir4/subdir5/stale_work",
                f"rm {dest_dir}/dir/subdir1/subdir2/stale_personal"
                + f" {dest_dir}/dir/subdir4/subdir5/stale_work",
            ],
            unexpected,
        )
        self.assertIn(
            f"DEBUG: Traversing ignored directory {Path(work_dir) / 'dir'}: "
            + "matched ignore pattern dir, but may contain re-included entries",
            debug_output,
        )
        self.assertIn(
            f"DEBUG: Including {Path(work_dir) / 'dir' / 'subdir4' / 'subdir5'}: "
            + "matched negation pattern !dir/subdir4/subdir5",
            debug_output,
        )
        self.assertIn(
            f"DEBUG: Excluding {Path(personal_dir) / 'dir' / 'subdir1' / 'subdir2' / 'secret_at_work'}: "
            + "matched ignore pattern dir/subdir1/subdir2/secret_at_work",
            debug_output,
        )

    def test_two_ignore_files_with_trailing_slashes_and_two_sources(self):
        """Trailing-slash directory patterns and negations work across two ignore files."""
        personal_dir = "/src/personal"
        work_dir = "/src/work"
        dest_dir = "/dest"
        self.create_files(f"""
        {personal_dir}/dir/excluded_personal
        {personal_dir}/dir/subdir1/subdir2/keep_personal
        {personal_dir}/dir/subdir1/subdir2/nested/deep_personal
        {work_dir}/dir/excluded_work
        {work_dir}/dir/subdir4/subdir5/keep_work
        {work_dir}/dir/subdir4/subdir5/nested/deep_work
        {work_dir}/.config/app/ignored_work
        {work_dir}/.config/app/sub1/sub2/keep_dotdir
        """)
        personal_ignore = "/etc/personal_ignore"
        work_ignore = "/etc/work_ignore"
        self.create_file(
            personal_ignore,
            textwrap.dedent("""
                dir/
                !dir/subdir1/subdir2/
                .config/app/
            """),
        )
        self.create_file(
            work_ignore,
            textwrap.dedent("""
                !dir/subdir4/subdir5/
                !.config/app/sub1/sub2/
            """),
        )

        # Pass work_dir before personal_dir to verify source directory order
        # does not affect ignore-file filtering.
        actual = linkdirs.real_main(
            argv=[
                "linkdirs",
                f"--ignore_file={personal_ignore}",
                f"--ignore_file={work_ignore}",
                work_dir,
                personal_dir,
                dest_dir,
            ]
        )
        self.assertEqual([], actual)

        found_files: list[str] = []
        for dirpath, _unused_dirs, filenames in os.walk(dest_dir):
            for filename in filenames:
                found_files.append(os.path.join(dirpath, filename))
        expected = [
            os.path.join(dest_dir, "dir/subdir1/subdir2/keep_personal"),
            os.path.join(dest_dir, "dir/subdir1/subdir2/nested/deep_personal"),
            os.path.join(dest_dir, "dir/subdir4/subdir5/keep_work"),
            os.path.join(dest_dir, "dir/subdir4/subdir5/nested/deep_work"),
            os.path.join(dest_dir, ".config/app/sub1/sub2/keep_dotdir"),
        ]
        self.assertCountEqual(expected, found_files)

    def test_two_ignore_files_order_precedence(self):
        """Later --ignore_file entries override earlier ones."""
        personal_dir = "/src/personal"
        work_dir = "/src/work"
        self.create_files(f"""
        {personal_dir}/dir/excluded_personal
        {personal_dir}/dir/subdir1/subdir2/keep_personal
        {work_dir}/dir/excluded_work
        {work_dir}/dir/subdir4/subdir5/keep_work
        """)
        personal_ignore = "/etc/personal_ignore"
        work_ignore = "/etc/work_ignore"
        self.create_file(
            personal_ignore,
            textwrap.dedent("""
                dir
                !dir/subdir1/subdir2
            """),
        )
        self.create_file(
            work_ignore,
            textwrap.dedent("""
                !dir/subdir4/subdir5
            """),
        )

        # When work_ignore comes BEFORE personal_ignore, 'dir' in personal_ignore
        # appears after '!dir/subdir4/subdir5' and re-excludes it.
        dest_work_first = "/dest_work_first"
        actual = linkdirs.real_main(
            argv=[
                "linkdirs",
                f"--ignore_file={work_ignore}",
                f"--ignore_file={personal_ignore}",
                personal_dir,
                work_dir,
                dest_work_first,
            ]
        )
        self.assertEqual([], actual)
        self.assert_files_are_linked(
            os.path.join(personal_dir, "dir/subdir1/subdir2/keep_personal"),
            os.path.join(dest_work_first, "dir/subdir1/subdir2/keep_personal"),
        )
        self.assertFalse(
            os.path.exists(
                os.path.join(dest_work_first, "dir/subdir4/subdir5/keep_work")
            )
        )

        # When personal_ignore comes BEFORE work_ignore, '!dir/subdir4/subdir5'
        # appears after 'dir' and re-includes it.
        dest_personal_first = "/dest_personal_first"
        actual = linkdirs.real_main(
            argv=[
                "linkdirs",
                f"--ignore_file={personal_ignore}",
                f"--ignore_file={work_ignore}",
                personal_dir,
                work_dir,
                dest_personal_first,
            ]
        )
        self.assertEqual([], actual)
        self.assert_files_are_linked(
            os.path.join(personal_dir, "dir/subdir1/subdir2/keep_personal"),
            os.path.join(dest_personal_first, "dir/subdir1/subdir2/keep_personal"),
        )
        self.assert_files_are_linked(
            os.path.join(work_dir, "dir/subdir4/subdir5/keep_work"),
            os.path.join(dest_personal_first, "dir/subdir4/subdir5/keep_work"),
        )

    def test_two_source_dirs_disjoint_and_merged_subdirs(self):
        """Two source directories link disjoint files and merge shared subdirs."""
        src1 = "/src/one"
        src2 = "/src/two"
        dest_dir = "/dest"
        self.create_files(f"""
        {src1}/only_in_1:from1
        {src1}/dir1/file_a:a
        {src1}/shared/from_1:s1
        {src1}/shared/nested/file_1:n1
        {src1}/empty_in_1/
        {src2}/only_in_2:from2
        {src2}/dir2/file_b:b
        {src2}/shared/from_2:s2
        {src2}/shared/nested/file_2:n2
        {src2}/empty_in_2/
        """)

        actual = linkdirs.real_main(
            argv=["linkdirs", f"{src1}/", f"{src2}/", f"{dest_dir}/"]
        )
        self.assertEqual([], actual)

        for rel in [
            "only_in_1",
            "dir1/file_a",
            "shared/from_1",
            "shared/nested/file_1",
        ]:
            self.assert_files_are_linked(
                os.path.join(src1, rel), os.path.join(dest_dir, rel)
            )
        for rel in [
            "only_in_2",
            "dir2/file_b",
            "shared/from_2",
            "shared/nested/file_2",
        ]:
            self.assert_files_are_linked(
                os.path.join(src2, rel), os.path.join(dest_dir, rel)
            )
        self.assertTrue(os.path.isdir(os.path.join(dest_dir, "empty_in_1")))
        self.assertTrue(os.path.isdir(os.path.join(dest_dir, "empty_in_2")))

    def test_two_source_dirs_duplicate_file_conflict(self):
        """A file present in both source directories reports an error unless --force."""
        src1 = "/src/one"
        src2 = "/src/two"
        dest_dir = "/dest"
        self.create_files(f"""
        {src1}/conflict_diff:from_src1
        {src2}/conflict_diff:from_src2
        {src1}/conflict_same:identical
        {src2}/conflict_same:identical
        {src1}/unique1:u1
        {src2}/unique2:u2
        """)

        actual = linkdirs.real_main(argv=["linkdirs", src1, src2, dest_dir])
        self.assertEqual(
            [
                f"{dest_dir}/conflict_diff: link count is 2; is this file present in"
                + " multiple source directories?",
                f"{dest_dir}/conflict_same: link count is 2; is this file present in"
                + " multiple source directories?",
            ],
            actual,
        )
        # First source directory's files remain linked without --force.
        self.assert_files_are_linked(
            os.path.join(src1, "conflict_diff"),
            os.path.join(dest_dir, "conflict_diff"),
        )
        self.assert_files_are_linked(
            os.path.join(src1, "conflict_same"),
            os.path.join(dest_dir, "conflict_same"),
        )
        self.assert_files_are_linked(
            os.path.join(src1, "unique1"), os.path.join(dest_dir, "unique1")
        )
        self.assert_files_are_linked(
            os.path.join(src2, "unique2"), os.path.join(dest_dir, "unique2")
        )

        # With --force, the later source directory overwrites the destination link.
        actual_force = linkdirs.real_main(
            argv=["linkdirs", "--force", src1, src2, dest_dir]
        )
        self.assertEqual([], actual_force)
        self.assert_files_are_linked(
            os.path.join(src2, "conflict_diff"),
            os.path.join(dest_dir, "conflict_diff"),
        )
        self.assert_files_are_linked(
            os.path.join(src2, "conflict_same"),
            os.path.join(dest_dir, "conflict_same"),
        )

    def test_two_source_dirs_report_and_delete_unexpected_files(self):
        """Unexpected files checks account for expected files from all sources."""
        src1 = "/src/one"
        src2 = "/src/two"
        dest_dir = "/dest"
        self.create_files(f"""
        {src1}/top1
        {src1}/dir1/f1
        {src1}/shared/s1
        {src2}/top2
        {src2}/dir2/f2
        {src2}/shared/s2
        {dest_dir}/unexpected_top
        {dest_dir}/dir1/unexpected_in_1
        {dest_dir}/dir2/unexpected_in_2
        {dest_dir}/shared/unexpected_in_shared
        {dest_dir}/shared/unexpected_subdir/
        {dest_dir}/unmanaged_top_dir/keep_me
        {dest_dir}/top_symlink->/tmp/target
        """)

        reported = linkdirs.real_main(
            argv=[
                "linkdirs",
                "--report_unexpected_files",
                "--ignore_unexpected_children",
                src1,
                src2,
                dest_dir,
            ]
        )
        self.assertEqual(
            [
                f"Unexpected directory: {dest_dir}/shared/unexpected_subdir",
                f"Unexpected file: {dest_dir}/dir1/unexpected_in_1",
                f"Unexpected file: {dest_dir}/dir2/unexpected_in_2",
                f"Unexpected file: {dest_dir}/shared/unexpected_in_shared",
                f"Unexpected file: {dest_dir}/unexpected_top",
                f"rm {dest_dir}/dir1/unexpected_in_1"
                + f" {dest_dir}/dir2/unexpected_in_2"
                + f" {dest_dir}/shared/unexpected_in_shared"
                + f" {dest_dir}/unexpected_top",
                f"rmdir {dest_dir}/shared/unexpected_subdir",
            ],
            reported,
        )

        # Delete unexpected files and directories with --force, keeping all
        # linked files from both sources and ignored top-level entries.
        deleted = linkdirs.real_main(
            argv=[
                "linkdirs",
                "--delete_unexpected_files",
                "--ignore_unexpected_children",
                "--force",
                src1,
                src2,
                dest_dir,
            ]
        )
        self.assertEqual([], deleted)
        self.assert_files_are_linked(
            os.path.join(src1, "top1"), os.path.join(dest_dir, "top1")
        )
        self.assert_files_are_linked(
            os.path.join(src1, "dir1/f1"), os.path.join(dest_dir, "dir1/f1")
        )
        self.assert_files_are_linked(
            os.path.join(src1, "shared/s1"), os.path.join(dest_dir, "shared/s1")
        )
        self.assert_files_are_linked(
            os.path.join(src2, "top2"), os.path.join(dest_dir, "top2")
        )
        self.assert_files_are_linked(
            os.path.join(src2, "dir2/f2"), os.path.join(dest_dir, "dir2/f2")
        )
        self.assert_files_are_linked(
            os.path.join(src2, "shared/s2"), os.path.join(dest_dir, "shared/s2")
        )
        self.assertFalse(os.path.exists(os.path.join(dest_dir, "unexpected_top")))
        self.assertFalse(os.path.exists(os.path.join(dest_dir, "dir1/unexpected_in_1")))
        self.assertFalse(os.path.exists(os.path.join(dest_dir, "dir2/unexpected_in_2")))
        self.assertFalse(
            os.path.exists(os.path.join(dest_dir, "shared/unexpected_in_shared"))
        )
        self.assertFalse(
            os.path.exists(os.path.join(dest_dir, "shared/unexpected_subdir"))
        )
        self.assertTrue(
            os.path.exists(os.path.join(dest_dir, "unmanaged_top_dir/keep_me"))
        )
        self.assertTrue(os.path.lexists(os.path.join(dest_dir, "top_symlink")))

    def test_two_source_dirs_diffs_errors_and_permissions(self):
        """Diffs, identical-content replacement, errors, and perms work across sources."""
        src1 = "/src/one"
        src2 = "/src/two"
        dest_dir = "/dest"
        self.create_files(f"""
        {src1}/diff1:src1_val
        {dest_dir}/diff1:dest1_val
        {src2}/diff2:src2_val
        {dest_dir}/diff2:dest2_val
        {src1}/same1:same_content_1
        {dest_dir}/same1:same_content_1
        {src2}/same2:same_content_2
        {dest_dir}/same2:same_content_2
        {src1}/shared/file1:1
        {src2}/shared/file2:2
        {src1}/cross_conflict/in_dir:from_dir
        {src2}/cross_conflict:from_file
        {src2}/dir_conflict/file:x
        {dest_dir}/dir_conflict:not_a_dir
        """)
        os.chmod(os.path.join(src1, "shared"), 0o755)
        os.chmod(os.path.join(src2, "shared"), 0o700)
        os.symlink(os.path.join(src1, "diff1"), os.path.join(src1, "sym1"))
        os.symlink(os.path.join(src2, "diff2"), os.path.join(src2, "sym2"))

        with mock.patch.object(sys, "stdout", new_callable=io.StringIO) as mock_stdout:
            actual = linkdirs.real_main(argv=["linkdirs", src1, src2, dest_dir])
            stdout = mock_stdout.getvalue()

        actual = [re.sub(r"\t.*$", "\t", line) for line in actual]
        expected = [
            f"--- {dest_dir}/diff1\t",
            f"+++ {src1}/diff1\t",
            "@@ -1 +1 @@",
            "-dest1_val",
            "+src1_val",
            f"--- {dest_dir}/diff2\t",
            f"+++ {src2}/diff2\t",
            "@@ -1 +1 @@",
            "-dest2_val",
            "+src2_val",
            f"Ignoring symbolic link {src1}/sym1",
            f"{dest_dir}/dir_conflict is not a directory",
            f"{dest_dir}/cross_conflict: is not a file",
            f"Ignoring symbolic link {src2}/sym2",
        ]
        self.assertEqual(expected, actual)
        self.assert_files_are_linked(
            os.path.join(src1, "same1"), os.path.join(dest_dir, "same1")
        )
        self.assert_files_are_linked(
            os.path.join(src2, "same2"), os.path.join(dest_dir, "same2")
        )
        self.assertIn(f"{src1}/same1 and {dest_dir}/same1", stdout)
        self.assertIn(f"{src2}/same2 and {dest_dir}/same2", stdout)
        self.assertEqual(
            0o700,
            stat.S_IMODE(os.stat(os.path.join(dest_dir, "shared")).st_mode),
        )

    def test_two_source_dirs_dryrun(self):
        """Dry-run across two source directories prints actions without modifying dest."""
        src1 = "/src/one"
        src2 = "/src/two"
        dest_dir = "/dest"
        self.create_files(f"""
        {src1}/a/file1:one
        {src2}/b/file2:two
        {dest_dir}/
        """)

        with mock.patch.object(sys, "stdout", new_callable=io.StringIO) as mock_stdout:
            actual = linkdirs.real_main(
                argv=["linkdirs", "--dryrun", src1, src2, dest_dir]
            )
            output = mock_stdout.getvalue()

        self.assertEqual([], actual)
        self.assertEqual(
            "\n".join(
                [
                    f"mkdir {dest_dir}/a",
                    f"ln {src1}/a/file1 {dest_dir}/a/file1",
                    f"mkdir {dest_dir}/b",
                    f"ln {src2}/b/file2 {dest_dir}/b/file2",
                    "",
                ]
            ),
            output,
        )
        self.assertFalse(os.path.exists(os.path.join(dest_dir, "a")))
        self.assertFalse(os.path.exists(os.path.join(dest_dir, "b")))

    def test_dest_is_not_a_directory_non_empty_source_dir(self):
        """Non-directory dest conflicts report errors without crashing into children."""
        src_dir = "/src"
        dest_dir = "/dest"
        self.create_files(f"""
        {src_dir}/dir_file/file1:one
        {src_dir}/dir_file/nested/file2:two
        {src_dir}/dir_dangling/file3:three
        {src_dir}/ok/good_file:good
        {dest_dir}/dir_file:blocking_file
        {dest_dir}/dir_dangling->/nonexistent/target
        """)

        actual = linkdirs.real_main(argv=["linkdirs", src_dir, dest_dir])
        self.assertEqual(
            [
                f"{dest_dir}/dir_dangling is not a directory",
                f"{dest_dir}/dir_file is not a directory",
            ],
            actual,
        )
        self.assert_files_are_linked(
            os.path.join(src_dir, "ok/good_file"),
            os.path.join(dest_dir, "ok/good_file"),
        )
        self.assertTrue(os.path.isfile(os.path.join(dest_dir, "dir_file")))
        self.assertTrue(os.path.islink(os.path.join(dest_dir, "dir_dangling")))

        # --force --dryrun reports the unlink/mkdir/ln plan without mutating dest.
        with mock.patch.object(sys, "stdout", new_callable=io.StringIO) as mock_stdout:
            actual_dryrun = linkdirs.real_main(
                argv=["linkdirs", "--force", "--dryrun", src_dir, dest_dir]
            )
            dryrun_output = mock_stdout.getvalue()
        self.assertEqual([], actual_dryrun)
        self.assertEqual(
            "\n".join(
                [
                    f"rm {dest_dir}/dir_dangling",
                    f"mkdir {dest_dir}/dir_dangling",
                    f"rm {dest_dir}/dir_file",
                    f"mkdir {dest_dir}/dir_file",
                    f"ln {src_dir}/dir_dangling/file3 {dest_dir}/dir_dangling/file3",
                    f"mkdir {dest_dir}/dir_file/nested",
                    f"ln {src_dir}/dir_file/file1 {dest_dir}/dir_file/file1",
                    f"ln {src_dir}/dir_file/nested/file2"
                    + f" {dest_dir}/dir_file/nested/file2",
                    "",
                ]
            ),
            dryrun_output,
        )
        self.assertTrue(os.path.isfile(os.path.join(dest_dir, "dir_file")))
        self.assertTrue(os.path.islink(os.path.join(dest_dir, "dir_dangling")))

        # --force replaces non-directories and links all nested files.
        actual_force = linkdirs.real_main(
            argv=["linkdirs", "--force", src_dir, dest_dir]
        )
        self.assertEqual([], actual_force)
        for rel in ["dir_file/file1", "dir_file/nested/file2", "dir_dangling/file3"]:
            self.assert_files_are_linked(
                os.path.join(src_dir, rel), os.path.join(dest_dir, rel)
            )

    def test_dest_is_not_a_directory_ignored_ancestor_with_reincluded_entries(self):
        """A non-directory ignored ancestor reports one error and skips children."""
        src_dir = "/src"
        dest_dir = "/dest"
        self.create_files(f"""
        {src_dir}/foo/sub1/keep1.txt:one
        {src_dir}/foo/sub2/keep2.txt:two
        {src_dir}/foo/sub3/keep3.txt:three
        {src_dir}/ok.txt:ok
        {dest_dir}/foo:blocking_file
        """)
        ignore_file = "/etc/ignore"
        self.create_file(
            ignore_file,
            textwrap.dedent("""
                foo/
                !foo/sub1/keep1.txt
                !foo/sub2/keep2.txt
                !foo/sub3/
            """),
        )

        actual = linkdirs.real_main(
            argv=["linkdirs", f"--ignore_file={ignore_file}", src_dir, dest_dir]
        )
        self.assertEqual([f"{dest_dir}/foo is not a directory"], actual)
        self.assert_files_are_linked(
            os.path.join(src_dir, "ok.txt"), os.path.join(dest_dir, "ok.txt")
        )
        self.assertTrue(os.path.isfile(os.path.join(dest_dir, "foo")))

        actual_force = linkdirs.real_main(
            argv=[
                "linkdirs",
                "--force",
                f"--ignore_file={ignore_file}",
                src_dir,
                dest_dir,
            ]
        )
        self.assertEqual([], actual_force)
        for rel in ["foo/sub1/keep1.txt", "foo/sub2/keep2.txt", "foo/sub3/keep3.txt"]:
            self.assert_files_are_linked(
                os.path.join(src_dir, rel), os.path.join(dest_dir, rel)
            )

    def test_two_source_dirs_file_vs_non_empty_dir_conflict(self):
        """A file in source 1 conflicting with a non-empty dir in source 2 does not crash."""
        src1 = "/src/one"
        src2 = "/src/two"
        dest_dir = "/dest"
        self.create_files(f"""
        {src1}/conflict:from_file
        {src2}/conflict/nested/from_dir:from_dir
        {src2}/other:other
        """)

        actual = linkdirs.real_main(argv=["linkdirs", src1, src2, dest_dir])
        self.assertEqual([f"{dest_dir}/conflict is not a directory"], actual)
        self.assert_files_are_linked(
            os.path.join(src1, "conflict"), os.path.join(dest_dir, "conflict")
        )
        self.assert_files_are_linked(
            os.path.join(src2, "other"), os.path.join(dest_dir, "other")
        )

        actual_force = linkdirs.real_main(
            argv=["linkdirs", "--force", src1, src2, dest_dir]
        )
        self.assertEqual([], actual_force)
        self.assert_files_are_linked(
            os.path.join(src2, "conflict/nested/from_dir"),
            os.path.join(dest_dir, "conflict/nested/from_dir"),
        )


class TestUsage(unittest.TestCase):
    """Tests for usage messages."""

    @mock.patch.object(sys, "exit")
    @mock.patch.object(sys, "stdout", new_callable=io.StringIO)
    @mock.patch.object(sys, "stderr", new_callable=io.StringIO)
    def test_no_args(
        self,
        mock_stderr: io.StringIO,
        mock_stdout: io.StringIO,
        _unused_mock_exit: mock.Mock,
    ):
        """Test no args."""
        linkdirs.real_main(argv=["argv0"])
        self.assertEqual("", mock_stdout.getvalue())
        # The name of the program is pytest when running tests.
        expected = (
            "usage: pytest [OPTIONS] SOURCE_DIRECTORY [...] DESTINATION_DIRECTORY\n"
            "pytest: error: the following arguments are required: DIRECTORIES\n"
        )
        self.assertEqual(
            expected,
            mock_stderr.getvalue()
            .replace("pytest-3", "pytest")
            .replace("linkdirs_test.py", "pytest"),
        )

    @mock.patch.object(sys, "exit")
    @mock.patch.object(sys, "stdout", new_callable=io.StringIO)
    def test_help(self, mock_stdout: io.StringIO, _unused_mock_exit: mock.Mock):
        """Test --help to ensure that the description is correctly set up."""
        linkdirs.real_main(argv=["argv0", "--help"])
        stdout = mock_stdout.getvalue()
        self.assertIn("[OPTIONS] SOURCE_DIRECTORY [...] ", stdout)
        self.assertIn("Exclusions:", stdout)
        self.assertIn("Re-including paths inside ignored directories:", stdout)


class TestMisc(fake_filesystem_unittest.TestCase):
    """Tests for code that can't otherwise be tested."""

    @override
    def setUp(self) -> None:
        self.setUpPyfakefs()

    @mock.patch.object(sys, "stdout", new_callable=io.StringIO)
    def test_safe_unlink_prints(self, mock_stdout: io.StringIO):
        """Integration tests cannot make safe_unlink print for directories."""
        test_dir = Path("/a/b/c")
        os.makedirs(test_dir)
        linkdirs.safe_unlink(unlink_me=test_dir, dryrun=True)
        self.assertEqual(f"rm -r {test_dir}\n", mock_stdout.getvalue())

    @mock.patch.object(os.path, "islink")
    def test_safe_unlink_race_condition(self, mock_islink: mock.Mock):
        """Pretend a file exists to test deletion race condition handling."""
        mock_islink.return_value = True
        # An exception will be raised if the code doesn't handle the missing file
        # correctly.
        linkdirs.safe_unlink(unlink_me=Path("/does-not-exist"), dryrun=False)

    def test_read_ignore_patterns(self):
        """Test that patterns are read correctly."""
        filename = Path("ignore-file")
        contents = textwrap.dedent("""
        # Comments should be ignored.
        foo
        bar*baz
        dir/subdir
        # Empty lines should be ignored


        """).strip() + "\n\n"
        filename.write_text(contents, encoding="utf-8")
        expected = ["foo", "bar*baz", "dir/subdir"]
        actual = linkdirs.read_ignore_patterns_from_file(filename=filename)
        self.assertEqual(expected, actual)

    def test_format_diff_tool_command(self):
        """Test formatting of diff tool commands."""
        source = Path("/path/to/source")
        dest = Path("/path/to/dest")
        self.assertEqual(
            ["vimdiff", "/path/to/source", "/path/to/dest"],
            linkdirs.format_diff_tool_command(
                diff_tool="vimdiff", source_path=source, dest_path=dest
            ),
        )
        self.assertEqual(
            ["nvim", "-d", "/path/to/source", "/path/to/dest"],
            linkdirs.format_diff_tool_command(
                diff_tool="nvim -d", source_path=source, dest_path=dest
            ),
        )
        self.assertEqual(
            ["nvim", "-d", "/path/to/dest", "/path/to/source"],
            linkdirs.format_diff_tool_command(
                diff_tool="nvim -d {dest} {source}", source_path=source, dest_path=dest
            ),
        )
        self.assertEqual(
            ["diff", "--from=/path/to/source", "--to=/path/to/dest"],
            linkdirs.format_diff_tool_command(
                diff_tool="diff --from={source} --to={dest}",
                source_path=source,
                dest_path=dest,
            ),
        )


if __name__ == "__main__":  # pragma: no mutate
    unittest.main()


class TestOptions(unittest.TestCase):
    """Tests for the Options class."""

    def test_options_init(self):
        """Test Options initialization with and without arguments."""
        # Test defaults
        opts = linkdirs.Options()
        self.assertEqual(opts.args, [])
        self.assertFalse(opts.debug_file_exclusion)
        self.assertFalse(opts.delete_unexpected_files)
        self.assertIsNone(opts.diff_tool)
        self.assertFalse(opts.dryrun)
        self.assertFalse(opts.dump_config)
        self.assertFalse(opts.force)
        self.assertEqual(opts.ignore_file, [])
        self.assertEqual(
            opts.ignore_pattern,
            [
                ".git",
                ".gitignore",
                ".gitmodules",
                ".jj",
                "*.spl",
            ],
        )
        self.assertFalse(opts.ignore_symlinks)
        self.assertFalse(opts.ignore_unexpected_children)
        self.assertFalse(opts.report_unexpected_files)

        self.assertEqual(opts.ignore_files, [])
        self.assertEqual(opts.ignore_patterns, [])
        self.assertIsInstance(opts.ignore_spec, pathspec.GitIgnoreSpec)
        self.assertEqual(opts.ignore_spec.patterns, [])
        self.assertEqual(opts.negated_patterns, [])

        # Test setting values
        opts2 = linkdirs.Options(
            args=["a"],
            debug_file_exclusion=True,
            delete_unexpected_files=True,
            diff_tool="vimdiff",
            dryrun=True,
            dump_config=True,
            force=True,
            ignore_file=["b"],
            ignore_pattern=["c"],
            ignore_symlinks=True,
            ignore_unexpected_children=True,
            report_unexpected_files=True,
        )
        self.assertEqual(opts2.args, ["a"])
        self.assertTrue(opts2.debug_file_exclusion)
        self.assertTrue(opts2.delete_unexpected_files)
        self.assertEqual(opts2.diff_tool, "vimdiff")
        self.assertTrue(opts2.dryrun)
        self.assertTrue(opts2.dump_config)
        self.assertTrue(opts2.force)
        self.assertEqual(opts2.ignore_file, ["b"])
        self.assertEqual(opts2.ignore_pattern, ["c"])
        self.assertTrue(opts2.ignore_symlinks)
        self.assertTrue(opts2.ignore_unexpected_children)
        self.assertTrue(opts2.report_unexpected_files)
