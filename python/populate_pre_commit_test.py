"""Tests for populate_pre_commit.py."""

import os
import pathlib
import subprocess
import sys
import textwrap
import unittest
from typing import cast, override
from unittest import mock

import pyfakefs.fake_filesystem_unittest

import get_git_root
import populate_pre_commit


def _create_file(file_path: pathlib.Path | str, contents: str | bytes = "") -> None:
    """Creates a file and any missing parent directories.

    Args:
        file_path: Path of the file to create.
        contents: String or bytes contents to write to the file.
    """
    path = pathlib.Path(os.fspath(file_path))
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(contents, bytes):
        path.write_bytes(contents)
    else:
        path.write_text(contents, encoding="utf-8")


class TestShouldInclude(pyfakefs.fake_filesystem_unittest.TestCase):
    """Tests for the should_include_* detection functions."""

    @override
    def setUp(self) -> None:
        self.setUpPyfakefs()

    def create_file(
        self, file_path: pathlib.Path | str, contents: str | bytes = ""
    ) -> None:
        _create_file(file_path, contents=contents)

    def test_should_include_actionlint(self) -> None:
        self.assertFalse(
            populate_pre_commit.should_include_actionlint(frozenset[str]())
        )
        self.assertTrue(
            populate_pre_commit.should_include_actionlint(
                frozenset[str]({".github/workflows/ci.yaml"})
            )
        )

    def test_should_include_actionlint_yml(self) -> None:
        """Tests should_include_actionlint with .yml files."""
        self.assertTrue(
            populate_pre_commit.should_include_actionlint(
                frozenset[str]({".github/workflows/ci.yml"})
            )
        )

    def test_has_extension(self) -> None:
        """Tests the has_extension function."""
        self.assertFalse(populate_pre_commit.has_extension(frozenset[str](), ".md"))
        self.assertTrue(
            populate_pre_commit.has_extension(frozenset[str]({"README.md"}), ".md")
        )
        self.assertFalse(
            populate_pre_commit.has_extension(frozenset[str]({"README.txt"}), ".md")
        )
        self.assertTrue(
            populate_pre_commit.has_extension(frozenset[str]({"main.py"}), ".py")
        )
        self.assertTrue(
            populate_pre_commit.has_extension(frozenset[str]({"data.json"}), ".json")
        )
        self.assertTrue(
            populate_pre_commit.has_extension(frozenset[str]({"config.toml"}), ".toml")
        )
        self.assertTrue(
            populate_pre_commit.has_extension(
                frozenset[str]({"main_test.py"}), "_test.py"
            )
        )
        self.assertFalse(
            populate_pre_commit.has_extension(frozenset[str]({"main.py"}), "_test.py")
        )

    def test_should_include_shellcheck(self) -> None:
        self.assertFalse(
            populate_pre_commit.should_include_shellcheck(frozenset[str]())
        )
        self.assertTrue(
            populate_pre_commit.should_include_shellcheck(frozenset[str]({"script.sh"}))
        )

    def test_should_include_shellcheck_shebang(self) -> None:
        """Tests should_include_shellcheck with extension-less shell scripts."""
        self.create_file("deploy", contents="#!/bin/bash\necho hello\n")
        self.assertTrue(
            populate_pre_commit.should_include_shellcheck(frozenset[str]({"deploy"}))
        )

    def test_should_include_shellcheck_non_shell_shebang(self) -> None:
        """Tests should_include_shellcheck with non-shell shebang."""
        self.create_file("main", contents="#!/usr/bin/env python3\nprint('hi')\n")
        self.assertFalse(
            populate_pre_commit.should_include_shellcheck(frozenset[str]({"main"}))
        )

    def test_is_shell_script_not_file(self) -> None:
        """Tests is_shell_script with a directory path."""
        pathlib.Path("dir").mkdir()
        self.assertFalse(populate_pre_commit.is_shell_script(pathlib.Path("dir")))

    def test_is_shell_script_no_shebang(self) -> None:
        """Tests is_shell_script with a file that has no shebang."""
        self.create_file("plain", contents="no shebang here\n")
        self.assertFalse(populate_pre_commit.is_shell_script(pathlib.Path("plain")))

    def test_is_shell_script_unicode_error(self) -> None:
        """Tests is_shell_script with a binary file that triggers UnicodeDecodeError."""
        self.create_file("binary", contents=b"\xff\xfe\xfd")
        self.assertFalse(populate_pre_commit.is_shell_script(pathlib.Path("binary")))

    def test_shebang_present_but_dot_in_filename(self) -> None:
        """Tests should_include_shellcheck with non-shell shebang."""
        self.create_file("main.txt", contents="#!/bin/sh\necho foo\n")
        self.assertFalse(
            populate_pre_commit.should_include_shellcheck(frozenset[str]({"main.txt"}))
        )

    def test_should_include_golang_files(self) -> None:
        self.assertFalse(populate_pre_commit.should_include_golang(frozenset[str]()))
        self.assertTrue(
            populate_pre_commit.should_include_golang(frozenset[str]({"main.go"}))
        )

    def test_should_include_golang_mod(self) -> None:
        self.assertFalse(populate_pre_commit.should_include_golang(frozenset[str]()))
        self.assertTrue(
            populate_pre_commit.should_include_golang(frozenset[str]({"go.mod"}))
        )

    def test_should_include_json(self) -> None:
        """Tests the should_include_json function."""
        self.assertFalse(populate_pre_commit.should_include_json(frozenset[str]()))
        self.assertTrue(
            populate_pre_commit.should_include_json(frozenset[str]({"data.json"}))
        )
        self.assertFalse(
            populate_pre_commit.should_include_json(
                frozenset[str]({".vscode/settings.json"})
            )
        )
        self.assertTrue(
            populate_pre_commit.should_include_json(
                frozenset[str]({"data.json", ".vscode/settings.json"})
            )
        )

    def test_should_include_markdown_to_html(self) -> None:
        """Tests the should_include_markdown_to_html function."""
        self.assertFalse(
            populate_pre_commit.should_include_markdown_to_html(frozenset[str]())
        )
        self.assertFalse(
            populate_pre_commit.should_include_markdown_to_html(
                frozenset[str]({"foo.md"})
            )
        )
        self.assertFalse(
            populate_pre_commit.should_include_markdown_to_html(
                frozenset[str]({"foo.html"})
            )
        )
        self.assertFalse(
            populate_pre_commit.should_include_markdown_to_html(
                frozenset[str]({"foo.md", "bar.html"})
            )
        )
        self.assertTrue(
            populate_pre_commit.should_include_markdown_to_html(
                frozenset[str]({"foo.md", "foo.html"})
            )
        )
        self.assertTrue(
            populate_pre_commit.should_include_markdown_to_html(
                frozenset[str]({"dir/foo.md", "dir/foo.html"})
            )
        )
        self.assertFalse(
            populate_pre_commit.should_include_markdown_to_html(
                frozenset[str]({"dir1/foo.md", "dir2/foo.html"})
            )
        )

    def test_should_include_mdformat(self) -> None:
        """Tests the should_include_mdformat function."""
        self.assertFalse(populate_pre_commit.should_include_mdformat(frozenset[str]()))
        self.assertFalse(
            populate_pre_commit.should_include_mdformat(frozenset[str]({"README.md"}))
        )
        self.assertFalse(
            populate_pre_commit.should_include_mdformat(
                frozenset[str]({"CODE_OF_CONDUCT.md"})
            )
        )
        self.assertFalse(
            populate_pre_commit.should_include_mdformat(
                frozenset[str]({"README.md", "CODE_OF_CONDUCT.md"})
            )
        )
        self.assertFalse(
            populate_pre_commit.should_include_mdformat(
                frozenset[str]({"main.py", "README.txt"})
            )
        )
        self.assertTrue(
            populate_pre_commit.should_include_mdformat(frozenset[str]({"foo.md"}))
        )
        self.assertTrue(
            populate_pre_commit.should_include_mdformat(
                frozenset[str]({"README.md", "foo.md"})
            )
        )
        self.assertTrue(
            populate_pre_commit.should_include_mdformat(
                frozenset[str]({"CODE_OF_CONDUCT.md", "docs/guide.md"})
            )
        )
        self.assertTrue(
            populate_pre_commit.should_include_mdformat(
                frozenset[str]({"dir/README.md"})
            )
        )
        self.assertTrue(
            populate_pre_commit.should_include_mdformat(
                frozenset[str]({"dir/CODE_OF_CONDUCT.md"})
            )
        )

    def test_should_include_python_requirements(self) -> None:
        """Tests the should_include_python_requirements function."""
        self.assertFalse(
            populate_pre_commit.should_include_python_requirements(frozenset[str]())
        )
        self.assertTrue(
            populate_pre_commit.should_include_python_requirements(
                frozenset[str]({"requirements.in"})
            )
        )
        self.assertTrue(
            populate_pre_commit.should_include_python_requirements(
                frozenset[str]({"requirements.txt"})
            )
        )

    def test_should_include_readme_toc(self) -> None:
        """Tests the should_include_readme_toc function."""
        self.assertFalse(
            populate_pre_commit.should_include_readme_toc(frozenset[str]())
        )
        self.create_file("README.md", contents="# Title\n")
        self.assertTrue(
            populate_pre_commit.should_include_readme_toc(frozenset[str]({"README.md"}))
        )
        self.assertFalse(
            populate_pre_commit.should_include_readme_toc(
                frozenset[str]({"subdir/README.md"})
            )
        )

    def test_should_include_readme_toc_disabled(self) -> None:
        """Tests should_include_readme_toc when disabled via comment."""
        self.create_file(
            "README.md", contents="# Title\n<!-- doctoc-disable -->\nSome text\n"
        )
        self.assertFalse(
            populate_pre_commit.should_include_readme_toc(frozenset[str]({"README.md"}))
        )

    def test_should_include_rust_files(self) -> None:
        self.assertFalse(populate_pre_commit.should_include_rust(frozenset[str]()))
        self.assertTrue(
            populate_pre_commit.should_include_rust(frozenset[str]({"src/main.rs"}))
        )

    def test_should_include_rust_toml(self) -> None:
        self.assertFalse(populate_pre_commit.should_include_rust(frozenset[str]()))
        self.assertTrue(
            populate_pre_commit.should_include_rust(frozenset[str]({"Cargo.toml"}))
        )


_EXPECTED_HEADER = (
    "\n"
    "# managed-by-populate-pre-commit start: header\n"
    f"{populate_pre_commit.FIXED_HEADER}"
    "# managed-by-populate-pre-commit end: header\n"
    "\n"
)

_EXPECTED_ALWAYS_ENABLED = """\
  # managed-by-populate-pre-commit start: always_enabled.yaml
  - repo: meta
    hooks:
    - id: check-hooks-apply
      priority: linter
  - repo: https://github.com/compilerla/conventional-pre-commit
    rev: v4.5.0
    hooks:
    - id: conventional-pre-commit
      priority: linter
      stages:
      - commit-msg
      args:
      - --verbose
  - repo: https://github.com/pre-commit/pre-commit-hooks
    rev: v6.0.0
    hooks:
    - id: check-case-conflict
      priority: linter
    - id: check-executables-have-shebangs
      priority: linter
    - id: check-illegal-windows-names
      priority: linter
    - id: check-merge-conflict
      priority: linter
    - id: check-vcs-permalinks
      priority: linter
    - id: check-yaml
      priority: linter
    - id: destroyed-symlinks
      priority: linter
    - id: fix-byte-order-marker
      priority: linter
    - id: mixed-line-ending
      priority: linter
  - repo: local
    hooks:
    - id: make_github_workflows
      name: Run `make_github_workflows`
      priority: generator
      language: system
      always_run: true
      pass_filenames: false
      entry: env ./.github/dependabot.yml
  - repo: local
    hooks:
    - id: populate_pre_commit
      name: Run `populate_pre_commit`
      priority: generator
      language: system
      always_run: true
      pass_filenames: false
      entry: env ./.pre-commit-config.yaml
  - repo: local
    hooks:
    - id: spellcheck
      stages:
      - commit-msg
      name: Check spelling
      priority: linter
      language: system
      verbose: true
      entry: spell-check-wrapper
  # managed-by-populate-pre-commit end: always_enabled.yaml
"""

_EXPECTED_PYTHON = """\
  # managed-by-populate-pre-commit start: python.yaml
  - repo: local
    hooks:
    - id: basedpyright
      name: Run `basedpyright`
      priority: linter
      language: system
      types:
      - python
      entry: basedpyright
  - repo: local
    hooks:
    - id: black
      name: Run `black`
      priority: formatter
      language: system
      types:
      - python
      entry: black
  - repo: local
    hooks:
    - id: mypy
      name: Run `mypy`
      priority: linter
      language: system
      types:
      - python
      entry: mypy --ignore-missing-imports --scripts-are-modules
  - repo: local
    hooks:
    - id: ruff
      name: Run `ruff`
      priority: linter
      language: system
      types:
      - python
      entry: ruff check --fix
  - repo: https://github.com/pre-commit/pygrep-hooks
    rev: v1.10.0
    hooks:
    - id: python-check-blanket-noqa
      priority: linter
    - id: python-check-blanket-type-ignore
      priority: linter
    - id: python-check-mock-methods
      priority: linter
    - id: python-no-eval
      priority: linter
    - id: python-no-log-warn
      priority: linter
    - id: python-use-type-annotations
      priority: linter
  - repo: https://github.com/facebook/pyrefly-pre-commit
    rev: 1.4.0
    hooks:
    - id: pyrefly-check
      name: Pyrefly (type checking)
      priority: linter
      pass_filenames: false
      language: system
  - repo: https://github.com/pre-commit/pre-commit-hooks
    rev: v6.0.0
    hooks:
    - id: debug-statements
      priority: linter
  # managed-by-populate-pre-commit end: python.yaml
"""


class TestPopulatePreCommit(pyfakefs.fake_filesystem_unittest.TestCase):
    """Tests for the main populate_pre_commit function."""

    def __init__(self, methodName: str = "runTest") -> None:
        super().__init__(methodName=methodName)
        self.mock_snippets: list[tuple[str, bool]] = []

    @override
    def setUp(self) -> None:
        snippet_files = {
            str(path): path.read_bytes()
            for path in populate_pre_commit.SNIPPETS_DIR.rglob("*")
            if path.is_file()
        }
        self.setUpPyfakefs()
        # Copy the real snippets directory into the fake filesystem.
        os.makedirs(populate_pre_commit.SNIPPETS_DIR, exist_ok=True)
        for path, content in snippet_files.items():
            _create_file(path, contents=content)

        # Patch the module-level constants and functions
        self.enterContext(
            mock.patch.object(
                populate_pre_commit,
                "get_non_ignored_files",
                return_value=frozenset[str](),
            )
        )
        self.enterContext(
            mock.patch.object(
                get_git_root,
                "get_git_root",
                return_value=".",
            )
        )
        self.enterContext(
            mock.patch.object(
                os,
                "chdir",
            )
        )

        self.mock_snippets = [
            # keep-sorted start
            ("always_enabled.yaml", True),
            ("ignored.yaml", False),
            ("python.yaml", True),
            # keep-sorted end
        ]

    def create_file(self, file_path: pathlib.Path | str, contents: str = "") -> None:
        _create_file(file_path, contents=contents)

    def test_creates_new_file(self) -> None:
        self.assertFalse(pathlib.Path(".pre-commit-config.yaml").exists())
        populate_pre_commit.populate_pre_commit(
            extra_args={},
            script_file="populate_pre_commit_test",
            snippets=self.mock_snippets,
        )
        self.assertTrue(pathlib.Path(".pre-commit-config.yaml").exists())

        with open(".pre-commit-config.yaml", "r") as f:
            content = f.read()

        expected = (
            '#!/usr/bin/env -S "populate_pre_commit_test"\n'
            f"{_EXPECTED_HEADER}"
            "repos:\n"
            f"{_EXPECTED_ALWAYS_ENABLED}"
            f"{_EXPECTED_PYTHON}"
        )
        self.assertEqual(content, expected)

    def test_updates_existing_file_preserves_custom(self) -> None:
        initial_content = textwrap.dedent("""\
            repos:
              - repo: custom-repo
                hooks:
                  - id: custom-hook
            """)
        self.create_file(".pre-commit-config.yaml", contents=initial_content)

        populate_pre_commit.populate_pre_commit(
            extra_args={},
            script_file="populate_pre_commit_test",
            snippets=[("always_enabled.yaml", True)],
        )

        with open(".pre-commit-config.yaml", "r") as f:
            content = f.read()

        expected = (
            '#!/usr/bin/env -S "populate_pre_commit_test"\n'
            f"{_EXPECTED_HEADER}"
            "repos:\n"
            f"{_EXPECTED_ALWAYS_ENABLED}"
            "  - repo: custom-repo\n"
            "    hooks:\n"
            "      - id: custom-hook\n"
        )
        self.assertEqual(content, expected)

    def test_replaces_existing_managed_blocks(self) -> None:
        initial_content = textwrap.dedent("""\
            repos:
              # managed-by-populate-pre-commit start: always_enabled.yaml
              - repo: old-meta-stuff
              # managed-by-populate-pre-commit end: always_enabled.yaml
              - repo: custom-repo
            """)
        self.create_file(".pre-commit-config.yaml", contents=initial_content)

        populate_pre_commit.populate_pre_commit(
            extra_args={},
            script_file="populate_pre_commit_test",
            snippets=[("always_enabled.yaml", True)],
        )

        with open(".pre-commit-config.yaml", "r") as f:
            content = f.read()

        expected = (
            '#!/usr/bin/env -S "populate_pre_commit_test"\n'
            f"{_EXPECTED_HEADER}"
            "repos:\n"
            f"{_EXPECTED_ALWAYS_ENABLED}"
            "  - repo: custom-repo\n"
        )
        self.assertEqual(content, expected)

    def test_replaces_existing_header_block(self) -> None:
        """Tests that an existing managed header block is replaced."""
        initial_content = textwrap.dedent("""\
            # managed-by-populate-pre-commit start: header
            # Old header content
            # managed-by-populate-pre-commit end: header
            repos:
              - repo: custom-repo
            """)
        self.create_file(".pre-commit-config.yaml", contents=initial_content)

        populate_pre_commit.populate_pre_commit(
            extra_args={},
            script_file="populate_pre_commit_test",
            snippets=[("always_enabled.yaml", True)],
        )

        with open(".pre-commit-config.yaml", "r") as f:
            content = f.read()

        expected = (
            '#!/usr/bin/env -S "populate_pre_commit_test"\n'
            f"{_EXPECTED_HEADER}"
            "repos:\n"
            f"{_EXPECTED_ALWAYS_ENABLED}"
            "  - repo: custom-repo\n"
        )
        self.assertEqual(content, expected)

    def test_empty_fixed_header(self) -> None:
        """Tests that an empty fixed header does not insert header markers."""
        populate_pre_commit.populate_pre_commit(
            extra_args={},
            script_file="populate_pre_commit_test",
            snippets=[("always_enabled.yaml", True)],
            fixed_header="",
        )

        with open(".pre-commit-config.yaml", "r") as f:
            content = f.read()

        expected = (
            '#!/usr/bin/env -S "populate_pre_commit_test"\n'
            "repos:\n"
            f"{_EXPECTED_ALWAYS_ENABLED}"
        )
        self.assertEqual(content, expected)

    def test_idempotent_runs_preserve_blank_lines(self) -> None:
        """Tests that running populate_pre_commit repeatedly does not accumulate blank lines."""
        initial_content = textwrap.dedent("""\
            # Top comment
            repos:
              - repo: custom-repo
            """)
        self.create_file(".pre-commit-config.yaml", contents=initial_content)

        populate_pre_commit.populate_pre_commit(
            extra_args={},
            script_file="populate_pre_commit_test",
            snippets=[("always_enabled.yaml", True)],
        )
        with open(".pre-commit-config.yaml", "r") as f:
            first_run_content = f.read()

        populate_pre_commit.populate_pre_commit(
            extra_args={},
            script_file="populate_pre_commit_test",
            snippets=[("always_enabled.yaml", True)],
        )
        with open(".pre-commit-config.yaml", "r") as f:
            second_run_content = f.read()

        self.assertEqual(first_run_content, second_run_content)

    def test_adds_repos_if_missing(self) -> None:
        self.create_file(".pre-commit-config.yaml", contents="# Just a comment\n")

        populate_pre_commit.populate_pre_commit(
            extra_args={},
            script_file="populate_pre_commit_test",
            snippets=[("always_enabled.yaml", True)],
        )

        with open(".pre-commit-config.yaml", "r") as f:
            content = f.read()

        expected = (
            '#!/usr/bin/env -S "populate_pre_commit_test"\n'
            "# Just a comment\n"
            f"{_EXPECTED_HEADER}"
            "repos:\n"
            f"{_EXPECTED_ALWAYS_ENABLED}"
        )
        self.assertEqual(content, expected)

    def test_empty_snippet_file_crashes(self) -> None:
        """Tests that an empty snippet file crashes the program."""
        self.create_file(".pre-commit-config.yaml", contents="repos:\n")

        empty_path = populate_pre_commit.SNIPPETS_DIR / "empty.yaml"
        self.create_file(empty_path, contents="")
        with self.assertRaisesRegex(
            ValueError, f"config snippet {empty_path} is empty"
        ):
            populate_pre_commit.populate_pre_commit(
                extra_args={},
                script_file="populate_pre_commit_test",
                snippets=[("empty.yaml", True)],
            )

    def test_missing_snippet_file_crashes(self) -> None:
        """Tests that a missing snippet file crashes the program."""
        self.create_file(".pre-commit-config.yaml", contents="repos:\n")

        with self.assertRaisesRegex(OSError, "really_missing.yaml"):
            populate_pre_commit.populate_pre_commit(
                extra_args={},
                script_file="populate_pre_commit_test",
                snippets=[("really_missing.yaml", True)],
            )

    def test_extra_args_injection(self) -> None:
        """Tests that extra arguments are correctly injected into snippets."""
        extra_args = {"debug-statements": "--flag1 --flag2"}
        populate_pre_commit.populate_pre_commit(
            extra_args=extra_args,
            script_file="populate_pre_commit_test",
            snippets=self.mock_snippets,
        )

        with open(".pre-commit-config.yaml", "r") as f:
            content = f.read()

        self.assertIn("- id: debug-statements", content)
        self.assertIn("args:", content)
        self.assertIn("- --flag1", content)
        self.assertIn("- --flag2", content)

    def test_shebang_generation(self) -> None:
        """Tests that the shebang line is correctly generated."""
        extra_args = {"hook1": "val1"}
        populate_pre_commit.populate_pre_commit(
            extra_args=extra_args,
            script_file="populate_pre_commit.py",
            snippets=self.mock_snippets,
        )

        with open(".pre-commit-config.yaml", "r") as f:
            lines = f.readlines()

        self.assertTrue(lines[0].startswith("#!/usr/bin/env -S"))
        self.assertIn('--extra-arg\\_"hook1=val1"', lines[0])

    def test_shebang_escaping(self) -> None:
        """Tests that spaces in extra arguments are correctly escaped in the shebang."""
        extra_args = {"hook 1": "val 1"}
        populate_pre_commit.populate_pre_commit(
            extra_args=extra_args,
            script_file="populate_pre_commit.py",
            snippets=self.mock_snippets,
        )
        with open(".pre-commit-config.yaml", "r") as f:
            shebang = f.readline()
        self.assertIn("hook\\_1=val\\_1", shebang)

    def test_executable_bit(self) -> None:
        """Tests that the generated file is marked as executable."""
        populate_pre_commit.populate_pre_commit(
            extra_args={},
            script_file="populate_pre_commit.py",
            snippets=self.mock_snippets,
        )
        mode = pathlib.Path(".pre-commit-config.yaml").stat().st_mode
        self.assertTrue(bool(mode & 0o111))

    def test_markdown_to_html_snippet(self) -> None:
        """Tests that markdown_to_html snippet is populated correctly."""
        populate_pre_commit.populate_pre_commit(
            extra_args={},
            script_file="populate_pre_commit_test",
            snippets=[("markdown_to_html.yaml", True)],
        )
        with open(".pre-commit-config.yaml", "r", encoding="utf-8") as f:
            content = f.read()

        self.assertIn(
            "managed-by-populate-pre-commit start: markdown_to_html.yaml",
            content,
        )
        self.assertIn("- id: markdown_to_html", content)

    def test_mdformat_snippet(self) -> None:
        """Tests that mdformat snippet is populated correctly."""
        populate_pre_commit.populate_pre_commit(
            extra_args={},
            script_file="populate_pre_commit_test",
            snippets=[("mdformat.yaml", True)],
        )
        with open(".pre-commit-config.yaml", "r", encoding="utf-8") as f:
            content = f.read()

        self.assertIn(
            "managed-by-populate-pre-commit start: mdformat.yaml",
            content,
        )
        self.assertIn("- id: mdformat", content)

    def test_main_success(self) -> None:
        """Tests the main function with arguments."""
        with (
            mock.patch.object(
                sys, "argv", ["populate_pre_commit.py", "--extra-arg", "hook1=args"]
            ),
            mock.patch.object(
                populate_pre_commit, "populate_pre_commit"
            ) as mock_populate,
        ):
            populate_pre_commit.main()
            mock_populate.assert_called_once_with(
                extra_args={"hook1": "args"},
                ignored_files=[],
                script_file=mock.ANY,
                snippets=mock.ANY,
            )

    def test_args_init(self) -> None:
        """Tests Args initialization with explicit and default values."""
        default_args = populate_pre_commit.Args()
        self.assertIsNone(default_args.ignored_filename)
        self.assertEqual(default_args.extra_args, [])
        self.assertEqual(default_args.ignored_files, [])

        extra = ["hook=arg"]
        ignored = [".gemini/jetski/plugins"]
        explicit_args = populate_pre_commit.Args(
            ignored_filename="config.yaml",
            extra_args=extra,
            ignored_files=ignored,
        )
        self.assertEqual(explicit_args.ignored_filename, "config.yaml")
        self.assertEqual(explicit_args.extra_args, ["hook=arg"])
        self.assertEqual(explicit_args.ignored_files, [".gemini/jetski/plugins"])
        extra.append("other=arg")
        ignored.append("vendor")
        self.assertEqual(explicit_args.extra_args, ["hook=arg"])
        self.assertEqual(explicit_args.ignored_files, [".gemini/jetski/plugins"])

    def test_help_includes_examples(self) -> None:
        """Tests that the CLI help output includes usage examples and notes."""
        help_text = populate_pre_commit.create_argument_parser().format_help()
        self.assertIn("HOOK_ID=ARGS", help_text)
        self.assertIn("Examples:", help_text)
        self.assertIn(
            "populate_pre_commit --extra-arg 'ruff=--select=E,F --line-length=100'",
            help_text,
        )
        self.assertIn("Shebang:", help_text)
        self.assertIn(
            '#!/usr/bin/env -S "populate_pre_commit"\\_--extra-arg\\_"pytest=-v\\_-x"',
            help_text,
        )
        self.assertIn("overwrites earlier values", help_text)
        self.assertIn("--ignored-files", help_text)

    def test_main_ignored_files_directory(self) -> None:
        """Tests main filters out files in an ignored directory before snippet detection."""
        with (
            mock.patch.object(
                sys,
                "argv",
                [
                    "populate_pre_commit.py",
                    "--ignored-files=.gemini/jetski/plugins",
                ],
            ),
            mock.patch.object(
                populate_pre_commit,
                "get_non_ignored_files",
                return_value=frozenset[str](
                    {
                        ".gemini/jetski/plugins/plugin.py",
                        ".gemini/jetski/plugins/sub/helper.py",
                        "notes.md",
                    }
                ),
            ),
            mock.patch.object(
                populate_pre_commit, "populate_pre_commit"
            ) as mock_populate,
        ):
            populate_pre_commit.main()
            mock_populate.assert_called_once_with(
                extra_args={},
                ignored_files=[".gemini/jetski/plugins"],
                script_file=mock.ANY,
                snippets=mock.ANY,
            )
            snippets = dict(
                cast(list[tuple[str, bool]], mock_populate.call_args.kwargs["snippets"])
            )
            self.assertFalse(snippets["python.yaml"])
            self.assertTrue(snippets["markdown.yaml"])

    def test_main_ignored_files_glob_and_repeatable(self) -> None:
        """Tests main with repeated --ignored-files flags including glob patterns."""
        with (
            mock.patch.object(
                sys,
                "argv",
                [
                    "populate_pre_commit.py",
                    "--ignored-files=.gemini/jetski/plugins/**/*.py",
                    "--ignored-files",
                    "vendor",
                ],
            ),
            mock.patch.object(
                populate_pre_commit,
                "get_non_ignored_files",
                return_value=frozenset[str](
                    {
                        ".gemini/jetski/plugins/plugin.py",
                        ".gemini/jetski/plugins/sub/helper.py",
                        ".gemini/jetski/plugins/notes.md",
                        "vendor/main.go",
                    }
                ),
            ),
            mock.patch.object(
                populate_pre_commit, "populate_pre_commit"
            ) as mock_populate,
        ):
            populate_pre_commit.main()
            mock_populate.assert_called_once_with(
                extra_args={},
                ignored_files=[".gemini/jetski/plugins/**/*.py", "vendor"],
                script_file=mock.ANY,
                snippets=mock.ANY,
            )
            snippets = dict(
                cast(list[tuple[str, bool]], mock_populate.call_args.kwargs["snippets"])
            )
            self.assertFalse(snippets["python.yaml"])
            self.assertFalse(snippets["golang.yaml"])
            self.assertTrue(snippets["markdown.yaml"])

    def test_main_invalid_extra_arg(self) -> None:
        """Tests the main function with invalid --extra-arg format."""
        with (
            mock.patch.object(
                sys, "argv", ["populate_pre_commit.py", "--extra-arg", "invalid"]
            ),
            self.assertRaises(ValueError),
        ):
            populate_pre_commit.main()

    def test_escape_for_env_s(self) -> None:
        """Tests the escape_for_env_s function."""
        self.assertEqual(populate_pre_commit.escape_for_env_s("\\"), "\\\\")
        self.assertEqual(populate_pre_commit.escape_for_env_s('"'), '\\"')
        self.assertEqual(populate_pre_commit.escape_for_env_s(" "), r"\_")

    def test_populate_pre_commit_no_config_with_script(self) -> None:
        """Tests populate_pre_commit when no config exists but script_file is provided."""
        config_path = pathlib.Path(".pre-commit-config.yaml")
        if config_path.exists():
            config_path.unlink()
        populate_pre_commit.populate_pre_commit(
            extra_args={}, script_file="script.py", snippets=self.mock_snippets
        )
        self.assertTrue(config_path.exists())
        with config_path.open("r", encoding="utf-8") as f:
            self.assertTrue(f.readline().startswith("#!"))

    def test_replaces_existing_shebang(self) -> None:
        """Tests that an existing shebang line is replaced."""
        initial_content = "#!/old/shebang\nrepos:\n"
        self.create_file(".pre-commit-config.yaml", contents=initial_content)
        populate_pre_commit.populate_pre_commit(
            extra_args={}, script_file="new_script.py", snippets=self.mock_snippets
        )
        with open(".pre-commit-config.yaml", "r") as f:
            first_line = f.readline()
        self.assertIn("new_script", first_line)
        self.assertNotIn("old/shebang", first_line)

    def test_build_shebang_args_multiple(self) -> None:
        """Tests build_shebang_args with multiple arguments."""
        extra_args = {"b": "2", "a": "1"}
        result = populate_pre_commit.build_shebang_args(extra_args)
        # Should be sorted by key
        self.assertEqual(result, '\\_--extra-arg\\_"a=1"\\_--extra-arg\\_"b=2"')

    def test_build_shebang_args_with_ignored_files(self) -> None:
        """Tests build_shebang_args with ignored_files patterns."""
        result = populate_pre_commit.build_shebang_args(
            {"hook1": "val1"},
            ignored_files=[
                ".gemini/jetski/plugins/**/*.py",
                "my dir/file.txt",
            ],
        )
        self.assertEqual(
            result,
            '\\_--extra-arg\\_"hook1=val1"'
            + '\\_--ignored-files=".gemini/jetski/plugins/**/*.py"'
            + '\\_--ignored-files="my\\_dir/file.txt"',
        )

    def test_shebang_generation_with_ignored_files(self) -> None:
        """Tests that --ignored-files flags are preserved in the generated shebang."""
        populate_pre_commit.populate_pre_commit(
            extra_args={},
            ignored_files=[".gemini/jetski/plugins", ".gemini/jetski/plugins/**/*.py"],
            script_file="populate_pre_commit.py",
            snippets=self.mock_snippets,
        )

        with open(".pre-commit-config.yaml", "r", encoding="utf-8") as f:
            shebang = f.readline()

        self.assertEqual(
            shebang,
            '#!/usr/bin/env -S "populate_pre_commit"'
            + '\\_--ignored-files=".gemini/jetski/plugins"'
            + '\\_--ignored-files=".gemini/jetski/plugins/**/*.py"\n',
        )

    def test_apply_extra_args_hook_not_found(self) -> None:
        """Tests apply_extra_args when the hook ID is not found in the content."""
        content = "- repo: local\n  hooks:\n  - id: hook1\n"
        self.assertEqual(
            populate_pre_commit.apply_extra_args(content, {"hook2": "args"}), content
        )

    def test_apply_extra_args_hook_with_existing_args(self) -> None:
        """Tests apply_extra_args when the hook ID is found and has existing 'args'."""
        content = textwrap.dedent("""\
            - repo: local
              hooks:
              - id: hook1
                args:
                - --existing
            """)
        expected = textwrap.dedent("""\
            - repo: local
              hooks:
              - id: hook1
                args:
                - --existing
                - --flag1
                - --flag2
            """)
        self.assertEqual(
            populate_pre_commit.apply_extra_args(content, {"hook1": "--flag1 --flag2"}),
            expected,
        )

    def test_apply_extra_args_hook_no_existing_args(self) -> None:
        """Tests apply_extra_args when the hook ID is found but does not have 'args'."""
        content = textwrap.dedent("""\
            - repo: local
              hooks:
              - id: hook1
            """)
        expected = textwrap.dedent("""\
            - repo: local
              hooks:
              - id: hook1
                args:
                - --flag1
                - --flag2
            """)
        self.assertEqual(
            populate_pre_commit.apply_extra_args(content, {"hook1": "--flag1 --flag2"}),
            expected,
        )

    def test_multiple_snippets_with_extra_args(self) -> None:
        """Tests multiple snippets with extra arguments."""
        mock_snippets = [
            # keep-sorted start
            ("always_enabled.yaml", True),
            ("python.yaml", True),
            # keep-sorted end
        ]
        extra_args = {"debug-statements": "--flag1", "check-hooks-apply": "--flag2"}
        populate_pre_commit.populate_pre_commit(
            extra_args=extra_args,
            script_file="populate_pre_commit_test",
            snippets=mock_snippets,
        )

        with open(".pre-commit-config.yaml", "r") as f:
            content = f.read()

        # Check that flags are in the YAML content (indented)
        self.assertIn("- --flag1", content)
        self.assertIn("- --flag2", content)
        # Check that they are also in the shebang
        self.assertIn("debug-statements=--flag1", content)
        self.assertIn("check-hooks-apply=--flag2", content)

    def test_main_no_extra_args(self) -> None:
        """Tests the main function without extra arguments."""
        with (
            mock.patch.object(sys, "argv", ["populate_pre_commit.py"]),
            mock.patch.object(
                populate_pre_commit, "populate_pre_commit"
            ) as mock_populate,
        ):
            populate_pre_commit.main()
            mock_populate.assert_called_once_with(
                extra_args={},
                ignored_files=[],
                script_file=mock.ANY,
                snippets=mock.ANY,
            )

    def test_build_shebang_args_empty_dict(self) -> None:
        """Tests build_shebang_args with an empty dictionary."""
        self.assertEqual(populate_pre_commit.build_shebang_args({}), "")

    def test_custom_content_preservation(self) -> None:
        """Tests that custom content before and after managed blocks is preserved."""
        initial_content = textwrap.dedent("""\
            # Top comment
            repos:
              # managed-by-populate-pre-commit start: always_enabled.yaml
              - repo: meta
              # managed-by-populate-pre-commit end: always_enabled.yaml
            # Bottom comment
            """)
        self.create_file(".pre-commit-config.yaml", contents=initial_content)
        populate_pre_commit.populate_pre_commit(
            extra_args={},
            script_file="populate_pre_commit_test",
            snippets=[("always_enabled.yaml", True)],
        )
        with open(".pre-commit-config.yaml", "r") as f:
            content = f.read()
        self.assertIn("# Top comment", content)
        self.assertIn("# Bottom comment", content)


class TestFilterIgnoredFiles(unittest.TestCase):
    """Tests for filter_ignored_files."""

    def test_empty_patterns_returns_unchanged(self) -> None:
        """Tests that empty ignored_patterns leaves the file set unchanged."""
        files = frozenset[str]({"main.py", "README.md"})
        self.assertEqual(populate_pre_commit.filter_ignored_files(files, []), files)

    def test_ignore_directory(self) -> None:
        """Tests ignoring all files within a directory."""
        files = frozenset[str](
            {
                ".gemini/jetski/plugins/foo.py",
                ".gemini/jetski/plugins/sub/bar.py",
                ".gemini/jetski/plugins/README.md",
                ".gemini/jetski/plugins_other/baz.py",
                "other/.gemini/jetski/plugins/qux.py",
                "main.py",
            }
        )
        result = populate_pre_commit.filter_ignored_files(
            files, [".gemini/jetski/plugins"]
        )
        self.assertEqual(
            result,
            frozenset[str](
                {
                    ".gemini/jetski/plugins_other/baz.py",
                    "other/.gemini/jetski/plugins/qux.py",
                    "main.py",
                }
            ),
        )

    def test_ignore_directory_trailing_slash(self) -> None:
        """Tests ignoring a directory pattern with a trailing slash."""
        files = frozenset[str](
            {
                ".gemini/jetski/plugins/foo.py",
                ".gemini/jetski/plugins/sub/bar.py",
                "main.py",
            }
        )
        result = populate_pre_commit.filter_ignored_files(
            files, [".gemini/jetski/plugins/"]
        )
        self.assertEqual(result, frozenset[str]({"main.py"}))

    def test_ignore_globstar_pattern(self) -> None:
        """Tests ignoring matching files recursively with a globstar pattern."""
        files = frozenset[str](
            {
                ".gemini/jetski/plugins/foo.py",
                ".gemini/jetski/plugins/sub/bar.py",
                ".gemini/jetski/plugins/sub/deep/baz.py",
                ".gemini/jetski/plugins/README.md",
                ".gemini/jetski/other.py",
                "main.py",
            }
        )
        result = populate_pre_commit.filter_ignored_files(
            files, [".gemini/jetski/plugins/**/*.py"]
        )
        self.assertEqual(
            result,
            frozenset[str](
                {
                    ".gemini/jetski/plugins/README.md",
                    ".gemini/jetski/other.py",
                    "main.py",
                }
            ),
        )

    def test_multiple_patterns(self) -> None:
        """Tests filtering with multiple patterns."""
        files = frozenset[str](
            {
                ".gemini/jetski/plugins/foo.py",
                ".gemini/jetski/plugins/README.md",
                "vendor/pkg/main.go",
                "src/app.py",
            }
        )
        result = populate_pre_commit.filter_ignored_files(
            files, [".gemini/jetski/plugins/**/*.py", "vendor"]
        )
        self.assertEqual(
            result,
            frozenset[str]({".gemini/jetski/plugins/README.md", "src/app.py"}),
        )

    def test_negation_pattern(self) -> None:
        """Tests that a later negated pattern re-includes a matching file."""
        files = frozenset[str](
            {
                ".gemini/jetski/plugins/ignore.py",
                ".gemini/jetski/plugins/keep.py",
            }
        )
        result = populate_pre_commit.filter_ignored_files(
            files,
            [".gemini/jetski/plugins", "!.gemini/jetski/plugins/keep.py"],
        )
        self.assertEqual(result, frozenset[str]({".gemini/jetski/plugins/keep.py"}))

    def test_basename_wildcard(self) -> None:
        """Tests an unanchored wildcard pattern matches at any depth."""
        files = frozenset[str]({"data.json", "nested/config.json", "main.py"})
        result = populate_pre_commit.filter_ignored_files(files, ["*.json"])
        self.assertEqual(result, frozenset[str]({"main.py"}))


class TestGetNonIgnoredFiles(pyfakefs.fake_filesystem_unittest.TestCase):
    """Tests for get_non_ignored_files."""

    @override
    def setUp(self) -> None:
        self.setUpPyfakefs()
        pathlib.Path("/repo").mkdir()
        os.chdir("/repo")

    def create_file(self, file_path: pathlib.Path | str, contents: str = "") -> None:
        _create_file(file_path, contents=contents)

    def test_basic_files(self) -> None:
        self.create_file("file1.txt")
        self.create_file("dir1/file2.txt")
        with mock.patch.object(subprocess, "run") as mock_run:
            mock_run.side_effect = subprocess.CalledProcessError(1, "git")
            files = populate_pre_commit.get_non_ignored_files()
        self.assertEqual(files, frozenset[str]({"file1.txt", "dir1/file2.txt"}))

    def test_local_gitignore(self) -> None:
        self.create_file(".gitignore", contents="ignored.txt\n")
        self.create_file("file1.txt")
        self.create_file("ignored.txt")
        with mock.patch.object(subprocess, "run") as mock_run:
            mock_run.side_effect = FileNotFoundError()
            files = populate_pre_commit.get_non_ignored_files()
        self.assertEqual(files, frozenset[str]({".gitignore", "file1.txt"}))

    def test_git_info_exclude(self) -> None:
        self.create_file(".git/info/exclude", contents="*.log\n")
        self.create_file("test.log")
        self.create_file("test.txt")
        with mock.patch.object(subprocess, "run") as mock_run:
            mock_run.side_effect = FileNotFoundError()
            files = populate_pre_commit.get_non_ignored_files()
        self.assertEqual(files, frozenset[str]({"test.txt"}))

    def test_global_ignore(self) -> None:
        home_ignore = pathlib.Path("~/.gitignore.global").expanduser()
        self.create_file(home_ignore, contents="venv/\n")
        self.create_file("venv/bin/python")
        self.create_file("main.py")
        mock_ret = cast(
            mock.MagicMock,
            mock.create_autospec(subprocess.CompletedProcess, instance=True),
        )
        mock_ret.stdout = "~/.gitignore.global\n"
        with mock.patch.object(subprocess, "run") as mock_run:
            mock_run.return_value = mock_ret
            files = populate_pre_commit.get_non_ignored_files()
        self.assertIn("main.py", files)

    def test_global_ignore_fallback(self) -> None:
        home_ignore = pathlib.Path("~/.config/git/ignore").expanduser()
        self.create_file(home_ignore, contents="build/\n")
        self.create_file("build/output.o")
        self.create_file("src/main.c")
        with mock.patch.object(subprocess, "run") as mock_run:
            mock_run.side_effect = subprocess.CalledProcessError(1, "git")
            files = populate_pre_commit.get_non_ignored_files()
        self.assertIn("src/main.c", files)
        self.assertNotIn("build/output.o", files)

    def test_pruning_directories(self) -> None:
        self.create_file(".gitignore", contents="node_modules/\n")
        self.create_file("node_modules/pkg/index.js")
        self.create_file("src/index.js")
        with mock.patch.object(subprocess, "run") as mock_run:
            mock_run.side_effect = FileNotFoundError()
            files = populate_pre_commit.get_non_ignored_files()
        self.assertIn("src/index.js", files)
        self.assertNotIn("node_modules/pkg/index.js", files)


if __name__ == "__main__":
    unittest.main()
