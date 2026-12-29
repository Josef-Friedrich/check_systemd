"""Test the command line interface. The CLI interface is implemented with
argparse."""

from __future__ import annotations

import io
import re
import subprocess
from contextlib import redirect_stderr
from pathlib import Path

import pytest

from check_systemd import get_argparser
from tests.helper import execute_main


@pytest.fixture(scope="module")
def project_version() -> str:
    pyproject = (Path(__file__).resolve().parents[1] / "pyproject.toml").read_text(
        encoding="utf-8"
    )
    match = re.search(r'^version = "([^"]+)"$', pyproject, re.MULTILINE)
    assert match is not None
    return match.group(1)


class TestFromFunction:
    def test_default(self) -> None:
        opts = get_argparser().parse_args([])
        assert "cli" == opts.data_source

    def test_dbus(self) -> None:
        opts = get_argparser().parse_args(["--dbus"])
        assert "dbus" == opts.data_source

    def test_cli(self) -> None:
        opts = get_argparser().parse_args(["--cli"])
        assert "cli" == opts.data_source

    def test_exclusive_cli_dbus(self) -> None:
        dev_null = io.StringIO()
        with pytest.raises(SystemExit) as cm, redirect_stderr(dev_null):
            get_argparser().parse_args(["--cli", "--dbus"])
        assert cm.value.code == 2


class TestWithMocking:
    def test_without_arguments(self) -> None:
        result = execute_main()
        result.assert_ok()

    def test_help_short(self) -> None:
        result = execute_main(argv=["-h"])
        assert "usage: check_systemd" in result.output

    def test_help_long(self) -> None:
        result = execute_main(argv=["--help"])
        assert "usage: check_systemd" in result.output

    def test_version_short(self, project_version: str) -> None:
        result = execute_main(argv=["-V"])
        assert result.output.splitlines()[0] == "check_systemd " + project_version

    def test_version_long(self, project_version: str) -> None:
        result = execute_main(argv=["--version"])
        assert result.output.splitlines()[0] == "check_systemd " + project_version


class TestWithSubprocess:
    def test_help(self) -> None:
        process = subprocess.run(
            ["./src/check_systemd/__init__.py", "--help"],
            encoding="utf-8",
            check=False,
            stdout=subprocess.PIPE,
        )
        assert process.returncode == 0
        assert "usage: check_systemd" in process.stdout

    @pytest.mark.parametrize("flag", ["-V", "--version"])
    def test_version(self, flag: str, project_version: str) -> None:
        process = subprocess.run(
            ["./src/check_systemd/__init__.py", flag],
            encoding="utf-8",
            check=False,
            stdout=subprocess.PIPE,
        )
        assert process.returncode == 0
        assert process.stdout.strip() == "check_systemd " + project_version

    @pytest.mark.parametrize("flag", ["-V", "--version"])
    def test_entry_point_version(self, flag: str, project_version: str) -> None:
        process = subprocess.run(
            ["check_systemd", flag],
            encoding="utf-8",
            check=False,
            stdout=subprocess.PIPE,
        )
        assert process.returncode == 0
        assert process.stdout.strip() == "check_systemd " + project_version

    def test_exclusive_cli_dbus(self) -> None:
        process = subprocess.run(
            ["./src/check_systemd/__init__.py", "--cli", "--dbus"],
            encoding="utf-8",
            check=False,
            stderr=subprocess.PIPE,
        )
        assert process.returncode == 2
        assert (
            "error: argument --dbus: not allowed with argument --cli" in process.stderr
        )

    def test_entry_point(self) -> None:
        process = subprocess.run(
            ["check_systemd", "--help"],
            encoding="utf-8",
            check=False,
            stdout=subprocess.PIPE,
        )
        assert process.returncode == 0
        assert "check_systemd" in process.stdout
