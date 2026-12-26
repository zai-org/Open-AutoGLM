import subprocess
from unittest.mock import patch

import main
from phone_agent.device_factory import DeviceType
from phone_agent.hdc.connection import (
    ConnectionType,
    HDCConnection,
    parse_hdc_targets,
)


def _completed(stdout="", stderr="", returncode=0):
    return subprocess.CompletedProcess([], returncode, stdout=stdout, stderr=stderr)


def test_parse_hdc_targets_skips_empty_and_diagnostic_lines():
    output = (
        "[Fail]ExecuteCommand need connect-key? please confirm a device by help info\n"
        "[Info]HDC server started\n"
        "[Empty]\n"
    )
    assert parse_hdc_targets(output) == []


def test_parse_hdc_targets_keeps_device_ids_and_strips_whitespace():
    output = " FMR0223C13000649 \r\n192.168.1.100:5555\n\n"
    assert parse_hdc_targets(output) == ["FMR0223C13000649", "192.168.1.100:5555"]


def test_list_devices_returns_empty_when_hdc_reports_empty():
    with patch(
        "phone_agent.hdc.connection._run_hdc_command",
        return_value=_completed(stdout="[Empty]\n"),
    ):
        conn = HDCConnection()
        assert conn.list_devices() == []
        assert conn.is_connected() is False
        assert conn.get_device_info() is None


def test_list_devices_ignores_diagnostics_and_parses_devices():
    output = "[Warning]stale target\nFMR0223C13000649\r\n192.168.1.100:5555\n"
    with patch(
        "phone_agent.hdc.connection._run_hdc_command",
        return_value=_completed(stdout=output),
    ):
        devices = HDCConnection().list_devices()

    assert [d.device_id for d in devices] == [
        "FMR0223C13000649",
        "192.168.1.100:5555",
    ]
    assert [d.connection_type for d in devices] == [
        ConnectionType.USB,
        ConnectionType.REMOTE,
    ]
    assert all(d.status == "device" for d in devices)


def test_hdc_system_check_rejects_empty_target_list(capsys):
    def run(command, **kwargs):
        if command == ["hdc", "-v"]:
            return _completed(stdout="Ver: 3.1.0\n")
        if command == ["hdc", "list", "targets"]:
            return _completed(stdout="[Empty]\n")
        raise AssertionError(f"unexpected command: {command}")

    with patch("main.shutil.which", return_value="/usr/bin/hdc"), patch(
        "main.subprocess.run", side_effect=run
    ):
        assert main.check_system_requirements(DeviceType.HDC) is False

    output = capsys.readouterr().out
    assert "No devices connected." in output
    assert "[Empty]" not in output


def test_hdc_system_check_accepts_real_target():
    def run(command, **kwargs):
        if command == ["hdc", "-v"]:
            return _completed(stdout="Ver: 3.1.0\n")
        if command == ["hdc", "list", "targets"]:
            return _completed(stdout="FMR0223C13000649\n")
        raise AssertionError(f"unexpected command: {command}")

    with patch("main.shutil.which", return_value="/usr/bin/hdc"), patch(
        "main.subprocess.run", side_effect=run
    ):
        assert main.check_system_requirements(DeviceType.HDC) is True
