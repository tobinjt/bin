"""Unit tests for the shell reimplementation of autossh and its use in assh."""

import dataclasses
import os
import pathlib
import shutil
import signal
import subprocess
import tempfile
import textwrap
import time
import unittest
from typing import override

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
AUTOSSH_SCRIPT = REPO_ROOT / "autossh"
ASSH_SCRIPT = REPO_ROOT / "assh"


@dataclasses.dataclass(frozen=True)
class SshAttempt:
    """Behavior of a single mocked ssh invocation.

    Attributes:
        exit_code: Process exit status returned by the mocked ssh.
        elapsed_seconds: Seconds to add to the fake clock before exiting.
    """

    exit_code: int
    elapsed_seconds: int = 0


class TestAutossh(unittest.TestCase):
    """Tests for autossh flag parsing, starting gate, backoff, and signals."""

    tmp_dir: pathlib.Path = pathlib.Path()
    mock_bin: pathlib.Path = pathlib.Path()
    real_sleep: str = ""
    clock_file: pathlib.Path = pathlib.Path()
    sleep_log: pathlib.Path = pathlib.Path()
    args_log: pathlib.Path = pathlib.Path()
    count_file: pathlib.Path = pathlib.Path()

    @override
    def setUp(self) -> None:
        """Creates an isolated temp directory with fake date and sleep binaries."""
        super().setUp()
        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)

        self.tmp_dir = pathlib.Path(temp_dir.name)
        self.mock_bin = self.tmp_dir / "bin"
        self.mock_bin.mkdir()

        real_sleep = shutil.which("sleep")
        if real_sleep is None:
            self.fail("Could not find sleep binary in PATH")
        self.real_sleep = real_sleep

        self.clock_file = self.tmp_dir / "clock.txt"
        self.clock_file.write_text("1000\n", encoding="utf-8")
        self.sleep_log = self.tmp_dir / "sleep.log"
        self.args_log = self.tmp_dir / "args.log"
        self.count_file = self.tmp_dir / "count.txt"

        self._write_executable(
            self.mock_bin / "date",
            textwrap.dedent(f"""\
                #!/bin/bash
                if [[ "${{1:-}}" == "+%s" ]]; then
                  cat "{self.clock_file}"
                else
                  printf "2026-11-30 12:00:00\\n"
                fi
                """),
        )
        self._write_executable(
            self.mock_bin / "sleep",
            textwrap.dedent(f"""\
                #!/bin/bash
                printf "%s\\n" "$1" >> "{self.sleep_log}"
                """),
        )

    def _write_executable(self, path: pathlib.Path, content: str) -> pathlib.Path:
        """Writes an executable script to disk.

        Args:
            path: Destination file path.
            content: Script contents to write.

        Returns:
            The path to the created executable script.
        """
        path.write_text(content, encoding="utf-8")
        path.chmod(0o755)
        return path

    def _write_mock_ssh(self, attempts: list[SshAttempt]) -> pathlib.Path:
        """Creates a mock ssh executable that replays scripted attempts.

        Each invocation records its arguments, advances the fake clock by the
        attempt's elapsed_seconds, and exits with exit_code. Any extra
        invocation beyond the script exits 0 to prevent runaway loops.

        Args:
            attempts: Ordered list of scripted ssh attempt outcomes.

        Returns:
            Path to the executable mock ssh script.
        """
        plan_file = self.tmp_dir / "ssh_plan.txt"
        plan_lines = [
            f"{attempt.elapsed_seconds} {attempt.exit_code}" for attempt in attempts
        ]
        plan_file.write_text("\n".join(plan_lines) + "\n", encoding="utf-8")

        return self._write_executable(
            self.tmp_dir / "mock_ssh",
            textwrap.dedent(f"""\
                #!/bin/bash
                set -e -f -u -o pipefail
                printf "%s\\n" "$@" > "{self.args_log}"
                count=0
                if [[ -f "{self.count_file}" ]]; then
                  count="$(cat "{self.count_file}")"
                fi
                count=$((count + 1))
                printf "%s\\n" "${{count}}" > "{self.count_file}"

                line="$(awk -v n="${{count}}" 'NR == n {{ print }}' "{plan_file}")"
                if [[ -z "${{line}}" ]]; then
                  exit 0
                fi
                read -r delta code <<< "${{line}}"
                now="$(cat "{self.clock_file}")"
                printf "%s\\n" "$((now + delta))" > "{self.clock_file}"
                exit "${{code}}"
                """),
        )

    def _build_env(
        self,
        mock_ssh: pathlib.Path | None = None,
        extra_env: dict[str, str] | None = None,
        prepend_paths: list[pathlib.Path] | None = None,
    ) -> dict[str, str]:
        """Builds a clean subprocess environment for running autossh.

        Args:
            mock_ssh: Optional mock ssh binary to set via AUTOSSH_PATH.
            extra_env: Optional additional environment variables.
            prepend_paths: Directories to prepend to PATH (defaults to mock_bin).

        Returns:
            Environment variable mapping for subprocess execution.
        """
        env = os.environ.copy()
        for key in ("AUTOSSH_GATETIME", "AUTOSSH_PATH", "AUTOSSH_PORT"):
            env.pop(key, None)

        paths = prepend_paths if prepend_paths is not None else [self.mock_bin]
        existing_path = env.get("PATH", "")
        prefix = os.pathsep.join(str(p) for p in paths)
        env["PATH"] = (
            f"{prefix}{os.pathsep}{existing_path}" if existing_path else prefix
        )

        if mock_ssh is not None:
            env["AUTOSSH_PATH"] = str(mock_ssh)
        if extra_env is not None:
            env.update(extra_env)
        return env

    def _run_autossh(
        self,
        args: list[str],
        mock_ssh: pathlib.Path | None = None,
        extra_env: dict[str, str] | None = None,
        prepend_paths: list[pathlib.Path] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        """Executes the autossh script synchronously and captures its output.

        Args:
            args: Command-line arguments to pass to autossh.
            mock_ssh: Optional mock ssh binary to set via AUTOSSH_PATH.
            extra_env: Optional additional environment variables.
            prepend_paths: Directories to prepend to PATH.

        Returns:
            The CompletedProcess result from running autossh.
        """
        env = self._build_env(
            mock_ssh=mock_ssh,
            extra_env=extra_env,
            prepend_paths=prepend_paths,
        )
        return subprocess.run(
            [str(AUTOSSH_SCRIPT), *args],
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=5,
        )

    def _read_recorded_sleeps(self) -> list[int]:
        """Returns the list of sleep durations recorded by the mock sleep.

        Returns:
            List of sleep durations in seconds.
        """
        if not self.sleep_log.exists():
            return []
        content = self.sleep_log.read_text(encoding="utf-8").strip()
        if not content:
            return []
        return [int(line) for line in content.splitlines()]

    def _read_attempt_count(self) -> int:
        """Returns the number of times the mocked ssh was invoked.

        Returns:
            Invocation count.
        """
        if not self.count_file.exists():
            return 0
        return int(self.count_file.read_text(encoding="utf-8").strip())

    def _wait_for_file(self, path: pathlib.Path, timeout: float = 3.0) -> str:
        """Polls until a file exists and contains non-empty text.

        Args:
            path: File path to wait for.
            timeout: Maximum seconds to wait before failing the test.

        Returns:
            The stripped file contents.
        """
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if path.exists():
                text = path.read_text(encoding="utf-8").strip()
                if text:
                    return text
            time.sleep(0.01)
        self.fail(f"Timed out waiting for non-empty file: {path}")

    def _assert_process_exited(self, pid: int, timeout: float = 2.0) -> None:
        """Asserts that a given process ID terminates within timeout.

        Args:
            pid: Process ID to check.
            timeout: Maximum seconds to wait before failing the test.
        """
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return
            time.sleep(0.01)
        self.fail(f"Process {pid} was still running after {timeout}s")

    # --- Flag and environment variable validation ---

    def test_no_args_exits_with_error(self) -> None:
        """Tests that invoking autossh with no arguments fails with usage."""
        result = self._run_autossh([])
        self.assertEqual(result.returncode, 1)
        self.assertIn("-M 0", result.stderr)

    def test_help_flags_print_usage_and_exit_zero(self) -> None:
        """Tests that -h and --help print usage to stdout and exit 0."""
        for flag in ("-h", "--help"):
            with self.subTest(flag=flag):
                result = self._run_autossh([flag])
                self.assertEqual(result.returncode, 0)
                self.assertIn("Usage:", result.stdout)

    def test_missing_monitor_port_argument_fails(self) -> None:
        """Tests that -M without a following argument exits 1."""
        result = self._run_autossh(["-M"])
        self.assertEqual(result.returncode, 1)
        self.assertIn("-M requires an argument", result.stderr)

    def test_nonzero_monitor_port_rejected(self) -> None:
        """Tests that non-zero monitor ports are rejected in all forms."""
        for args in (
            ["-M", "20000", "host"],
            ["-M20000", "host"],
            ["-M", "20000:7", "host"],
        ):
            with self.subTest(args=args):
                result = self._run_autossh(args)
                self.assertEqual(result.returncode, 1)
                self.assertIn("only monitor port 0 is supported", result.stderr)

    def test_missing_ssh_arguments_fails(self) -> None:
        """Tests that -M 0 with no SSH arguments exits 1."""
        result = self._run_autossh(["-M", "0"])
        self.assertEqual(result.returncode, 1)
        self.assertIn("missing ssh arguments", result.stderr)

    def test_missing_monitor_port_flag_and_env_fails(self) -> None:
        """Tests that omitting both -M 0 and AUTOSSH_PORT=0 exits 1."""
        result = self._run_autossh(["-t", "host"])
        self.assertEqual(result.returncode, 1)
        self.assertIn("-M 0 (or AUTOSSH_PORT=0) is required", result.stderr)

    def test_unsupported_autossh_flags_rejected(self) -> None:
        """Tests that unsupported real autossh flags (-f, -V) are rejected."""
        for args in (
            ["-f", "-M", "0", "host"],
            ["-M", "0", "-f", "host"],
            ["-V"],
            ["-M", "0", "-V"],
        ):
            with self.subTest(args=args):
                result = self._run_autossh(args)
                self.assertEqual(result.returncode, 1)
                self.assertIn("not supported", result.stderr)

    def test_autossh_port_env_overrides_flag(self) -> None:
        """Tests that AUTOSSH_PORT overrides -M in both valid and invalid cases."""
        mock_ssh = self._write_mock_ssh([SshAttempt(exit_code=0)])

        result_env_only = self._run_autossh(
            ["-t", "host"],
            mock_ssh=mock_ssh,
            extra_env={"AUTOSSH_PORT": "0"},
        )
        self.assertEqual(result_env_only.returncode, 0)
        self.assertEqual(
            self.args_log.read_text(encoding="utf-8").splitlines(),
            ["-t", "host"],
        )

        result_env_overrides_nonzero = self._run_autossh(
            ["-M", "20000", "-t", "host"],
            mock_ssh=mock_ssh,
            extra_env={"AUTOSSH_PORT": "0"},
        )
        self.assertEqual(result_env_overrides_nonzero.returncode, 0)

        result_nonzero_env_overrides_m0 = self._run_autossh(
            ["-M", "0", "-t", "host"],
            mock_ssh=mock_ssh,
            extra_env={"AUTOSSH_PORT": "20000"},
        )
        self.assertEqual(result_nonzero_env_overrides_m0.returncode, 1)
        self.assertIn(
            "only monitor port 0 is supported",
            result_nonzero_env_overrides_m0.stderr,
        )

    def test_invalid_gatetime_rejected(self) -> None:
        """Tests that non-integer or negative AUTOSSH_GATETIME values exit 1."""
        for value in ("abc", "-1", "1.5"):
            with self.subTest(gatetime=value):
                result = self._run_autossh(
                    ["-M", "0", "host"],
                    extra_env={"AUTOSSH_GATETIME": value},
                )
                self.assertEqual(result.returncode, 1)
                self.assertIn("AUTOSSH_GATETIME", result.stderr)

    def test_leading_zero_gatetime_parsed_as_base_10(self) -> None:
        """Tests that AUTOSSH_GATETIME=08 is parsed as decimal 8, not octal."""
        mock_ssh = self._write_mock_ssh([SshAttempt(exit_code=255, elapsed_seconds=7)])
        result = self._run_autossh(
            ["-M", "0", "host"],
            mock_ssh=mock_ssh,
            extra_env={"AUTOSSH_GATETIME": "08"},
        )
        self.assertEqual(result.returncode, 255)
        self.assertIn("before gatetime of 8s", result.stderr)

    def test_nonexistent_ssh_path_exits_127(self) -> None:
        """Tests that an invalid AUTOSSH_PATH fails fast with exit status 127."""
        result = self._run_autossh(
            ["-M", "0", "host"],
            extra_env={
                "AUTOSSH_GATETIME": "0",
                "AUTOSSH_PATH": "/nonexistent/ssh_binary",
            },
        )
        self.assertEqual(result.returncode, 127)
        self.assertIn("ssh executable not found", result.stderr)

    # --- Argument forwarding and assh integration ---

    def test_assh_forwards_exact_arguments(self) -> None:
        """Tests that assh invokes autossh and preserves spaces and '${SHELL}'."""
        mock_ssh = self._write_mock_ssh([SshAttempt(exit_code=0)])
        env = self._build_env(
            mock_ssh=mock_ssh,
            prepend_paths=[REPO_ROOT, self.mock_bin],
        )
        result = subprocess.run(
            [str(ASSH_SCRIPT), "-p", "2222", "user@host with space"],
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=5,
        )
        self.assertEqual(result.returncode, 0)
        self.assertEqual(
            self.args_log.read_text(encoding="utf-8").splitlines(),
            [
                "-t",
                "-p",
                "2222",
                "user@host with space",
                "${SHELL}",
                "-l",
                "-c",
                "tmux_attach",
            ],
        )

    def test_joined_m0_and_trailing_flags_forwarded_verbatim(self) -> None:
        """Tests that -M0 is consumed and all later flags pass straight to ssh."""
        mock_ssh = self._write_mock_ssh([SshAttempt(exit_code=0)])
        result = self._run_autossh(
            ["-M0", "-t", "-M", "host", "cmd", "-f", "-V", "-h"],
            mock_ssh=mock_ssh,
        )
        self.assertEqual(result.returncode, 0)
        self.assertEqual(
            self.args_log.read_text(encoding="utf-8").splitlines(),
            ["-t", "-M", "host", "cmd", "-f", "-V", "-h"],
        )

    # --- Exit status and starting gate behavior ---

    def test_normal_exit_zero_does_not_retry(self) -> None:
        """Tests that ssh exiting 0 terminates autossh immediately with 0."""
        mock_ssh = self._write_mock_ssh([SshAttempt(exit_code=0, elapsed_seconds=0)])
        result = self._run_autossh(["-M", "0", "host"], mock_ssh=mock_ssh)
        self.assertEqual(result.returncode, 0)
        self.assertEqual(self._read_attempt_count(), 1)
        self.assertEqual(self._read_recorded_sleeps(), [])

    def test_first_attempt_failure_before_default_gatetime_exits(self) -> None:
        """Tests that failing at 29s (< 30s default gatetime) exits without retry."""
        mock_ssh = self._write_mock_ssh([SshAttempt(exit_code=255, elapsed_seconds=29)])
        result = self._run_autossh(["-M", "0", "host"], mock_ssh=mock_ssh)
        self.assertEqual(result.returncode, 255)
        self.assertEqual(self._read_attempt_count(), 1)
        self.assertEqual(self._read_recorded_sleeps(), [])
        self.assertIn("before gatetime of 30s", result.stderr)

    def test_first_attempt_failure_at_default_gatetime_retries(self) -> None:
        """Tests that failing at exactly 30s passes the starting gate and retries."""
        mock_ssh = self._write_mock_ssh(
            [
                SshAttempt(exit_code=255, elapsed_seconds=30),
                SshAttempt(exit_code=0, elapsed_seconds=5),
            ]
        )
        result = self._run_autossh(["-M", "0", "host"], mock_ssh=mock_ssh)
        self.assertEqual(result.returncode, 0)
        self.assertEqual(self._read_attempt_count(), 2)
        self.assertEqual(self._read_recorded_sleeps(), [1])

    def test_first_attempt_exit_1_exits_even_after_gatetime(self) -> None:
        """Tests that exit code 1 on the first attempt does not retry."""
        mock_ssh = self._write_mock_ssh([SshAttempt(exit_code=1, elapsed_seconds=35)])
        result = self._run_autossh(["-M", "0", "host"], mock_ssh=mock_ssh)
        self.assertEqual(result.returncode, 1)
        self.assertEqual(self._read_attempt_count(), 1)
        self.assertEqual(self._read_recorded_sleeps(), [])
        self.assertIn("status 1 on first attempt", result.stderr)

    def test_gatetime_zero_disables_starting_gate_and_exit_1_check(self) -> None:
        """Tests that AUTOSSH_GATETIME=0 retries immediately even on exit 1."""
        mock_ssh = self._write_mock_ssh(
            [
                SshAttempt(exit_code=1, elapsed_seconds=0),
                SshAttempt(exit_code=0, elapsed_seconds=0),
            ]
        )
        result = self._run_autossh(
            ["-M", "0", "host"],
            mock_ssh=mock_ssh,
            extra_env={"AUTOSSH_GATETIME": "0"},
        )
        self.assertEqual(result.returncode, 0)
        self.assertEqual(self._read_attempt_count(), 2)
        self.assertEqual(self._read_recorded_sleeps(), [1])

    def test_backward_clock_jump_clamped_to_zero(self) -> None:
        """Tests that a negative clock delta is clamped to 0s elapsed."""
        mock_ssh = self._write_mock_ssh(
            [SshAttempt(exit_code=255, elapsed_seconds=-10)]
        )
        result = self._run_autossh(["-M", "0", "host"], mock_ssh=mock_ssh)
        self.assertEqual(result.returncode, 255)
        self.assertIn("after 0s", result.stderr)

    # --- Bounded exponential backoff ---

    def test_exponential_backoff_doubles_and_caps_at_60_seconds(self) -> None:
        """Tests that consecutive quick failures back off 1,2,4,8,16,32,60,60,60."""
        attempts = [SshAttempt(exit_code=255, elapsed_seconds=0) for _ in range(9)]
        attempts.append(SshAttempt(exit_code=0, elapsed_seconds=0))
        mock_ssh = self._write_mock_ssh(attempts)

        result = self._run_autossh(
            ["-M", "0", "host"],
            mock_ssh=mock_ssh,
            extra_env={"AUTOSSH_GATETIME": "0"},
        )
        self.assertEqual(result.returncode, 0)
        self.assertEqual(self._read_attempt_count(), 10)
        self.assertEqual(
            self._read_recorded_sleeps(),
            [1, 2, 4, 8, 16, 32, 60, 60, 60],
        )

    def test_backoff_resets_only_after_30_seconds_uptime(self) -> None:
        """Tests that backoff keeps doubling at 29s uptime and resets at 30s."""
        mock_ssh = self._write_mock_ssh(
            [
                SshAttempt(exit_code=255, elapsed_seconds=0),
                SshAttempt(exit_code=255, elapsed_seconds=0),
                SshAttempt(exit_code=255, elapsed_seconds=29),
                SshAttempt(exit_code=255, elapsed_seconds=30),
                SshAttempt(exit_code=255, elapsed_seconds=0),
                SshAttempt(exit_code=0, elapsed_seconds=0),
            ]
        )
        result = self._run_autossh(
            ["-M", "0", "host"],
            mock_ssh=mock_ssh,
            extra_env={"AUTOSSH_GATETIME": "0"},
        )
        self.assertEqual(result.returncode, 0)
        self.assertEqual(self._read_attempt_count(), 6)
        self.assertEqual(self._read_recorded_sleeps(), [1, 2, 4, 1, 2])

    # --- Signal handling ---

    def test_signals_during_backoff_sleep_terminate_promptly(self) -> None:
        """Tests that SIGTERM, SIGINT, and SIGHUP cancel backoff sleep and exit."""
        blocking_bin = self.tmp_dir / "blocking_bin"
        blocking_bin.mkdir()
        shutil.copy2(self.mock_bin / "date", blocking_bin / "date")

        mock_ssh = self._write_executable(
            self.tmp_dir / "always_fail_ssh",
            textwrap.dedent("""\
                #!/bin/bash
                exit 255
                """),
        )

        for sig, expected_rc in (
            (signal.SIGTERM, 143),
            (signal.SIGINT, 130),
            (signal.SIGHUP, 129),
        ):
            with self.subTest(signal=sig.name):
                sleep_pid_file = self.tmp_dir / f"sleep_{sig.name}.pid"
                self._write_executable(
                    blocking_bin / "sleep",
                    textwrap.dedent(f"""\
                        #!/bin/bash
                        printf "%s\\n" "$$" > "{sleep_pid_file}"
                        exec "{self.real_sleep}" 30
                        """),
                )
                env = self._build_env(
                    mock_ssh=mock_ssh,
                    extra_env={"AUTOSSH_GATETIME": "0"},
                    prepend_paths=[blocking_bin],
                )
                proc = subprocess.Popen(
                    [str(AUTOSSH_SCRIPT), "-M", "0", "host"],
                    env=env,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    start_new_session=True,
                )
                try:
                    sleep_pid = int(self._wait_for_file(sleep_pid_file))
                    start = time.monotonic()
                    proc.send_signal(sig)
                    rc = proc.wait(timeout=2)
                    elapsed = time.monotonic() - start
                finally:
                    if proc.poll() is None:
                        proc.kill()
                        proc.wait(timeout=2)

                self.assertEqual(rc, expected_rc)
                self.assertLess(elapsed, 1.0)
                self._assert_process_exited(sleep_pid)

    def test_sigint_to_process_group_during_ssh_exits_without_retrying(self) -> None:
        """Tests that Ctrl-C during ssh connect exits 130 without reconnecting."""
        ready_file = self.tmp_dir / "ssh_ready.txt"
        mock_slow_ssh = self._write_executable(
            self.tmp_dir / "mock_slow_ssh",
            textwrap.dedent(f"""\
                #!/bin/bash
                count=0
                if [[ -f "{self.count_file}" ]]; then
                  count="$(cat "{self.count_file}")"
                fi
                count=$((count + 1))
                printf "%s\\n" "${{count}}" > "{self.count_file}"
                pid=""
                trap 'kill "${{pid}}" 2>/dev/null || true; exit 255' INT
                printf "ready\\n" > "{ready_file}"
                "{self.real_sleep}" 30 &
                pid="$!"
                wait "${{pid}}" || true
                """),
        )
        env = self._build_env(
            mock_ssh=mock_slow_ssh,
            extra_env={"AUTOSSH_GATETIME": "0"},
        )
        proc = subprocess.Popen(
            [str(AUTOSSH_SCRIPT), "-M", "0", "host"],
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        try:
            self._wait_for_file(ready_file)
            start = time.monotonic()
            os.killpg(proc.pid, signal.SIGINT)
            rc = proc.wait(timeout=2)
            elapsed = time.monotonic() - start
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=2)

        self.assertEqual(rc, 130)
        self.assertLess(elapsed, 1.0)
        self.assertEqual(self._read_attempt_count(), 1)
        self.assertEqual(self._read_recorded_sleeps(), [])


if __name__ == "__main__":
    unittest.main()
