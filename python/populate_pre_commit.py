#!/usr/bin/env python3
"""Populates .pre-commit-config.yaml with managed snippets.

This script detects the types of files in the current repository and includes
corresponding pre-commit hooks from a central snippets directory. It uses
markers to identify and update managed sections in .pre-commit-config.yaml.

The generated .pre-commit-config.yaml is marked executable (0755) and begins
with a #!/usr/bin/env -S shebang that records all --extra-arg and
--ignored-files flags, allowing the config to be regenerated with the same
options by running ./.pre-commit-config.yaml directly.
"""

import argparse
import collections.abc
import functools
import io
import os
import pathlib
import subprocess
import textwrap
from typing import TypedDict, cast

import pathspec
import yaml

import get_git_root

# Path to the directory containing pre-commit snippets.
SNIPPETS_DIR = pathlib.Path(__file__).resolve().parent / "pre-commit-snippets"
# The pre-commit configuration file to update.
CONFIG_FILE = pathlib.Path(".pre-commit-config.yaml")
# Fixed header block to insert before the repos: block.
FIXED_HEADER: str = textwrap.dedent("""\
    # Install all the hook types I use rather than just pre-commit.
    default_install_hook_types: [pre-commit, pre-push, commit-msg]

    # https://prek.j178.dev/benchmark/?h=priority#3-priority
    priorities:
        generator: 10
        formatter: 20
        formatter-late: 25
        linter: 30
        tests: 40
        coverage: 50
""")


class Hook(TypedDict):
    """Represents a single hook in a config snippet."""

    id: str
    stages: list[str]
    args: list[str]


class RepoEntry(TypedDict):
    """Represents a single repo entry from a config snippet."""

    repo: str
    rev: str
    hooks: list[Hook]


# A full config snippet.
PreCommitConfig = list[RepoEntry]


class Args(argparse.Namespace):
    """Arguments for the pre-commit population script."""

    ignored_filename: str | None
    extra_args: list[str]
    ignored_files: list[str]

    def __init__(
        self,
        ignored_filename: str | None = None,
        extra_args: list[str] | None = None,
        ignored_files: list[str] | None = None,
    ) -> None:
        """Initializes the arguments.

        Args:
            ignored_filename: An optional filename that is ignored.
            extra_args: Extra arguments for a hook, in the format 'hook_id=args'.
            ignored_files: Gitignore-style patterns of files or directories to
                ignore when checking which snippets to include.
        """
        super().__init__()
        self.ignored_filename = ignored_filename
        self.extra_args = list(extra_args) if extra_args is not None else []
        self.ignored_files = list(ignored_files) if ignored_files is not None else []


def escape_for_env_s(text: str) -> str:
    r"""Escapes a string for use within an env -S shebang.

    Replace spaces with \_ for env -S compatibility in shebangs.
    env -S will treat \_ as a space when inside quotes.
    We also need to escape double quotes and backslashes.

    Args:
        text: The string to escape.

    Returns:
        The escaped string.
    """
    return text.replace("\\", "\\\\").replace(" ", r"\_").replace('"', r"\"")


def build_shebang_args(
    extra_args: dict[str, str],
    ignored_files: collections.abc.Sequence[str] = (),
) -> str:
    """Builds the argument string for the shebang.

    Args:
        extra_args: The dictionary of extra arguments.
        ignored_files: Gitignore-style patterns of files or directories to ignore.

    Returns:
        The string of arguments formatted for the shebang.
    """
    args_str = ""
    for cmd, args in sorted(extra_args.items()):
        escaped_cmd = escape_for_env_s(cmd)
        escaped_args = escape_for_env_s(args)
        args_str += f'\\_--extra-arg\\_"{escaped_cmd}={escaped_args}"'
    for pattern in ignored_files:
        escaped_pattern = escape_for_env_s(pattern)
        args_str += f'\\_--ignored-files="{escaped_pattern}"'
    return args_str


def apply_extra_args(content: str, extra_args: dict[str, str]) -> str:
    """Appends extra arguments to specific hooks in the snippet content.

    Args:
        content: The YAML content of the snippet.
        extra_args: A dictionary mapping hook IDs to extra argument strings.

    Returns:
        The modified YAML content.
    """
    config_snippet = cast(PreCommitConfig, yaml.safe_load(content))
    for repo in config_snippet:
        for hook in repo["hooks"]:
            hook_id = hook["id"]
            if hook_id in extra_args:
                # Append extra flags so they can override existing flags.
                if "args" not in hook:
                    hook["args"] = []
                hook["args"].extend(extra_args[hook_id].split())
    # Drive SafeDumper directly because types-PyYAML's dump/safe_dump signatures
    # contain partially unknown parameter types.
    stream = io.StringIO()
    dumper = yaml.SafeDumper(stream, sort_keys=False, default_flow_style=False)
    try:
        dumper.open()
        dumper.serialize(dumper.represent_list(config_snippet))
        dumper.close()
    finally:
        dumper.dispose()
    return stream.getvalue()


def get_non_ignored_files() -> frozenset[str]:
    """Returns a set of all non-ignored files in the repository.

    Reads from local and global .gitignore files and prunes ignored
    directories efficiently.

    Returns:
        A set of relative file paths.
    """
    patterns: list[str] = []

    # Local ignores
    gitignore = pathlib.Path(".gitignore")
    if gitignore.exists():
        with gitignore.open("r", encoding="utf-8") as f:
            patterns.extend(f.readlines())
    exclude = pathlib.Path(".git/info/exclude")
    if exclude.exists():
        with exclude.open("r", encoding="utf-8") as f:
            patterns.extend(f.readlines())

    # Global ignores
    try:
        ret = subprocess.run(
            ["git", "config", "--get", "core.excludesfile"],
            capture_output=True,
            text=True,
            check=True,
        )
    except (subprocess.CalledProcessError, FileNotFoundError):
        global_ignore_path = pathlib.Path("~/.config/git/ignore").expanduser()
    else:
        assert ret.stdout is not None
        global_ignore_path = pathlib.Path(ret.stdout.strip()).expanduser()

    if global_ignore_path.exists():
        with global_ignore_path.open("r", encoding="utf-8") as f:
            patterns.extend(f.readlines())

    spec = pathspec.PathSpec.from_lines("gitignore", patterns)
    all_files: set[str] = set()

    for root, dirs, files in pathlib.Path(".").walk():
        # Prune ignored directories in-place
        dirs_to_keep: list[str] = []
        for d in dirs:
            if d == ".git":
                continue
            rel_dir = (root / d).as_posix()
            # Check directory against pathspec (trailing slash required for some
            # director patterns)
            if not spec.match_file(rel_dir) and not spec.match_file(rel_dir + "/"):
                dirs_to_keep.append(d)
        dirs[:] = dirs_to_keep

        # Add non-ignored files
        for filename in files:
            rel_file = (root / filename).as_posix()
            if not spec.match_file(rel_file):
                all_files.add(rel_file)

    return frozenset(all_files)


def filter_ignored_files(
    files: frozenset[str], ignored_patterns: collections.abc.Sequence[str]
) -> frozenset[str]:
    """Filters out files matching any of the given gitignore-style patterns.

    Args:
        files: A set of relative POSIX file paths.
        ignored_patterns: Gitignore-style patterns of files or directories to
            ignore.

    Returns:
        A frozenset of file paths that do not match the ignored patterns.
    """
    if not ignored_patterns:
        return files
    spec = pathspec.GitIgnoreSpec.from_lines(ignored_patterns)
    return frozenset(f for f in files if not spec.match_file(f))


@functools.cache
def has_extension(files: frozenset[str], extension: str) -> bool:
    """Checks if any file in the set has the given extension.

    Args:
        files: A set of relative file paths.
        extension: The extension to check for (e.g., '.py').

    Returns:
        True if any file ends with the extension.
    """
    return any(f.endswith(extension) for f in files)


def is_shell_script(filepath: pathlib.Path) -> bool:
    """Checks if a file is a shell script by inspecting its shebang.

    Args:
        filepath: The path to the file to check.

    Returns:
        True if the file starts with a shell shebang.
    """
    if not filepath.is_file():
        return False
    try:
        with filepath.open("r", encoding="utf-8") as f:
            first_line = f.readline()
    except (UnicodeDecodeError, PermissionError, OSError):
        return False

    if not first_line.startswith("#!"):
        return False
    # Common shell shebangs
    return any(
        shell in first_line
        for shell in [
            "/bin/sh",
            "/bin/bash",
            "/bin/dash",
            "/bin/ksh",
            "/bin/zsh",
        ]
    )


@functools.cache
def should_include_actionlint(files: frozenset[str]) -> bool:
    """Checks if GitHub Actions workflows exist.

    Args:
        files: A set of all non-ignored file paths in the repository.

    Returns:
        True if any .yaml or .yml files exist in .github/workflows/.
    """
    return any(
        f.startswith(".github/workflows/") and f.endswith((".yaml", ".yml"))
        for f in files
    )


@functools.cache
def should_include_golang(files: frozenset[str]) -> bool:
    """Checks if Go files or a go.mod file exist.

    Args:
        files: A set of all non-ignored file paths in the repository.

    Returns:
        True if any .go files or a go.mod file exist.
    """
    return "go.mod" in files or has_extension(files, ".go")


@functools.cache
def should_include_json(files: frozenset[str]) -> bool:
    """Checks if JSON files exist, excluding .vscode/settings.json.

    Args:
        files: A set of all non-ignored file paths in the repository.

    Returns:
        True if any .json files exist, excluding .vscode/settings.json.
    """
    return any(f.endswith(".json") and f != ".vscode/settings.json" for f in files)


@functools.cache
def should_include_markdown_to_html(files: frozenset[str]) -> bool:
    """Checks if any markdown file has a corresponding HTML file.

    Args:
        files: A set of all non-ignored file paths in the repository.

    Returns:
        True if the repository contains foo.md and foo.html for any value of foo.md.
    """
    return any(
        f.endswith(".md") and f.removesuffix(".md") + ".html" in files for f in files
    )


@functools.cache
def should_include_mdformat(files: frozenset[str]) -> bool:
    """Checks if markdown files other than CODE_OF_CONDUCT.md and README.md exist.

    Args:
        files: A set of all non-ignored file paths in the repository.

    Returns:
        True if any markdown files exist besides CODE_OF_CONDUCT.md and README.md.
    """
    excluded = {"CODE_OF_CONDUCT.md", "README.md"}
    return any(f.endswith(".md") and f not in excluded for f in files)


def should_include_python_requirements(files: frozenset[str]) -> bool:
    """Checks if requirements.in or requirements.txt exist at the root.

    Args:
        files: A set of all non-ignored file paths in the repository.

    Returns:
        True if either requirements.in or requirements.txt exists at the root of the
        repository.
    """
    return "requirements.in" in files or "requirements.txt" in files


def should_include_readme_toc(files: frozenset[str]) -> bool:
    """Checks if a README.md file exists at the root and doesn't disable TOC.

    Args:
        files: A set of all non-ignored file paths in the repository.

    Returns:
        True if a README.md file exists at the root of the repository and does
        not contain a comment to disable TOC generation.
    """
    if "README.md" not in files:
        return False
    content = pathlib.Path("README.md").read_text(encoding="utf-8")
    return "<!-- doctoc-disable -->" not in content


@functools.cache
def should_include_rust(files: frozenset[str]) -> bool:
    """Checks if Rust files or a Cargo.toml file exist.

    Args:
        files: A set of all non-ignored file paths in the repository.

    Returns:
        True if any .rs files or a Cargo.toml file exist.
    """
    return "Cargo.toml" in files or has_extension(files, ".rs")


@functools.cache
def should_include_shellcheck(files: frozenset[str]) -> bool:
    """Checks if Shell scripts exist.

    Args:
        files: A set of all non-ignored file paths in the repository.

    Returns:
        True if any .sh files exist or any extension-less files are shell scripts.
    """

    return has_extension(files, ".sh") or any(
        "." not in pathlib.Path(f).name and is_shell_script(pathlib.Path(f))
        for f in files
    )


def populate_pre_commit(
    *,
    extra_args: dict[str, str],
    script_file: str,
    snippets: list[tuple[str, bool]],
    ignored_files: collections.abc.Sequence[str] = (),
    fixed_header: str = FIXED_HEADER,
) -> None:
    """Updates .pre-commit-config.yaml with detected snippets.

    Args:
        extra_args: A dictionary mapping hook IDs to extra arguments.
        script_file: The path to the script calling this function (used for shebang).
        snippets: A list of snippets and whether they should be included.
        ignored_files: Gitignore-style patterns of files or directories to ignore.
        fixed_header: The fixed header block to insert before the repos: block.

    Raises:
        ValueError: If a config snippet is empty.
        OSError: If a config snippet cannot be read.
    """
    lines: list[str] = []
    if CONFIG_FILE.exists():
        with CONFIG_FILE.open("r", encoding="utf-8") as f:
            lines = f.readlines()
    else:
        lines = ["repos:\n"]

    # Determine which snippets to include.
    to_include: list[str] = []
    for snippet_name, should_include in snippets:
        if should_include:
            to_include.append(snippet_name)

    # 1. Remove all existing managed blocks AND the shebang.
    new_lines: list[str] = []
    skip: bool = False
    for i, line in enumerate(lines):
        if i == 0 and line.startswith("#!"):
            continue
        if line.strip().startswith("# managed-by-populate-pre-commit start:"):
            skip = True
            continue
        if line.strip().startswith("# managed-by-populate-pre-commit end:"):
            skip = False
            continue
        if not skip:
            new_lines.append(line)

    # 2. Find where to insert. Ideally immediately after 'repos:'.
    repos_idx: int = -1
    for i, line in enumerate(new_lines):
        if line.strip().startswith("repos:"):
            repos_idx = i
            break

    if repos_idx == -1:
        # If 'repos:' is missing, add it.
        new_lines.append("repos:\n")
        repos_idx = len(new_lines) - 1

    # Strip any trailing blank lines before repos: to ensure idempotency across runs.
    while repos_idx > 0 and new_lines[repos_idx - 1].strip() == "":
        del new_lines[repos_idx - 1]
        repos_idx -= 1

    # 3. Prepare header lines.
    header_lines: list[str] = []
    if fixed_header.strip():
        header_lines.append("\n")
        header_lines.append("# managed-by-populate-pre-commit start: header\n")
        for line in fixed_header.splitlines():
            header_lines.append(f"{line}\n")
        header_lines.append("# managed-by-populate-pre-commit end: header\n")
        header_lines.append("\n")

    # 4. Prepare snippet lines.
    snippet_lines: list[str] = []
    for snippet_name in to_include:
        snippet_path = SNIPPETS_DIR / snippet_name
        content = snippet_path.read_text(encoding="utf-8")
        if not content.strip():
            raise ValueError(f"config snippet {snippet_path} is empty")

        snippet_lines.append(
            f"  # managed-by-populate-pre-commit start: {snippet_name}\n"
        )
        snippet_content = apply_extra_args(content, extra_args)
        for line in snippet_content.splitlines():
            snippet_lines.append(f"  {line}\n")
        snippet_lines.append(
            f"  # managed-by-populate-pre-commit end: {snippet_name}\n"
        )

    # 5. Insert header and snippets.
    final_lines: list[str] = (
        new_lines[:repos_idx]
        + header_lines
        + new_lines[repos_idx : repos_idx + 1]
        + snippet_lines
        + new_lines[repos_idx + 1 :]
    )

    # 6. Write back to file with shebang.
    shebang_args = build_shebang_args(extra_args, ignored_files)
    # Remove ".py" because the wrapper is named populate_pre_commit but the program is
    # invoked as populate_pre_commit.py, which 1) isn't in $PATH and 2) needs to be
    # invoked by the wrapper.
    script_name = escape_for_env_s(pathlib.Path(script_file).name.removesuffix(".py"))
    shebang = f'#!/usr/bin/env -S "{script_name}"{shebang_args}\n'

    with CONFIG_FILE.open("w", encoding="utf-8") as f:
        f.write(shebang)
        f.writelines(final_lines)
    CONFIG_FILE.chmod(0o755)

    print(f"Updated {CONFIG_FILE} with {len(to_include)} snippets.")


def create_argument_parser() -> argparse.ArgumentParser:
    """Creates and configures the command-line argument parser.

    Returns:
        Configured argparse.ArgumentParser instance.
    """
    parser = argparse.ArgumentParser(
        description="Populate .pre-commit-config.yaml with managed snippets.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=textwrap.dedent("""\
            Examples:
              Pass a single extra flag to a hook:
                populate_pre_commit --extra-arg 'black=--line-length=100'

              Pass multiple extra flags to the same hook (space-separated in one value):
                populate_pre_commit --extra-arg 'ruff=--select=E,F --line-length=100'

              Pass extra flags to multiple different hooks:
                populate_pre_commit \\
                  --extra-arg 'black=--line-length=100' \\
                  --extra-arg 'shellcheck=-e SC2034 -e SC2086'

              Ignore files or directories when detecting which snippets to include:
                populate_pre_commit \\
                  --ignored-files 'vendor/' \\
                  --ignored-files 'docs/**/*.py'

            Shebang:
              .pre-commit-config.yaml is written as an executable file (0755) with a
              #!/usr/bin/env -S shebang that records all --extra-arg and --ignored-files
              flags (with spaces escaped as \\_ for env -S), for example:
                #!/usr/bin/env -S "populate_pre_commit"\\_--extra-arg\\_"pytest=-v\\_-x"

              Run ./.pre-commit-config.yaml directly to regenerate the file with the same
              options (the OS passes the filename as ignored_filename, which is ignored).
              Re-running populate_pre_commit replaces the shebang with the new flags; to
              tweak flags in place, you can edit the shebang line (using \\_ for spaces)
              and run ./.pre-commit-config.yaml.

            Note:
              Repeating --extra-arg for the same hook overwrites earlier values; pass
              all flags for a hook in one quoted value. Extra arguments are split on
              whitespace, so individual flag values cannot contain spaces.
        """),
    )
    parser.add_argument(
        "ignored_filename",
        nargs="?",
        help="An optional filename that is ignored (used when invoked via shebang).",
    )
    parser.add_argument(
        "--extra-arg",
        dest="extra_args",
        action="append",
        metavar="HOOK_ID=ARGS",
        help=(
            "Extra whitespace-separated arguments to append to a hook, in the "
            "format 'hook_id=args'. Pass multiple flags for the same hook in "
            "one quoted value (repeating for the same hook overwrites earlier "
            "values); repeat --extra-arg for different hooks."
        ),
    )
    parser.add_argument(
        "--ignored-files",
        dest="ignored_files",
        action="append",
        metavar="PATTERN",
        help=(
            "Gitignore-style pattern of files or directories to ignore when "
            "checking which snippets to include (can be repeated)."
        ),
    )
    return parser


def main() -> None:
    """Parses arguments and populates the pre-commit config.

    Raises:
        ValueError: If an extra argument is not formatted as 'hook_id=args'.
    """
    parser = create_argument_parser()
    args = parser.parse_args(namespace=Args())

    command_to_extra_args: dict[str, str] = {}
    for item in args.extra_args:
        if "=" not in item:
            raise ValueError(
                f"Invalid --extra-arg format: '{item}'. Expected 'hook_id=args'."
            )
        hook_id, extra = item.split("=", 1)
        command_to_extra_args[hook_id.strip()] = extra.strip()

    git_root = get_git_root.get_git_root()
    os.chdir(git_root)

    all_files = filter_ignored_files(get_non_ignored_files(), args.ignored_files)
    # Define snippets and their detection logic in the desired output order.
    snippets: list[tuple[str, bool]] = [
        # keep-sorted start
        ("actionlint.yaml", should_include_actionlint(all_files)),
        ("always_enabled.yaml", True),
        ("golang.yaml", should_include_golang(all_files)),
        ("json.yaml", should_include_json(all_files)),
        ("markdown.yaml", has_extension(all_files, ".md")),
        ("markdown_to_html.yaml", should_include_markdown_to_html(all_files)),
        ("mdformat.yaml", should_include_mdformat(all_files)),
        ("pytest.yaml", has_extension(all_files, "_test.py")),
        ("python-requirements.yaml", should_include_python_requirements(all_files)),
        ("python.yaml", has_extension(all_files, ".py")),
        ("readme-toc.yaml", should_include_readme_toc(all_files)),
        ("rust.yaml", should_include_rust(all_files)),
        ("shellcheck.yaml", should_include_shellcheck(all_files)),
        ("toml.yaml", has_extension(all_files, ".toml")),
        # keep-sorted end
    ]

    populate_pre_commit(
        extra_args=command_to_extra_args,
        ignored_files=args.ignored_files,
        script_file=__file__,
        snippets=snippets,
    )


if __name__ == "__main__":
    main()
