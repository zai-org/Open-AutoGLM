"""Regression tests for exit codes of device setup commands in main.py.

All device connections are mocked; no adb/hdc/idevice or network is touched.
"""

import types
from unittest.mock import patch

import pytest

import main


def _args(**overrides):
    values = {
        "device_type": "adb",
        "device_id": None,
        "list_devices": False,
        "connect": None,
        "disconnect": None,
        "enable_tcpip": None,
        "pair": False,
        "wda_status": False,
        "wda_url": "http://localhost:8100",
    }
    values.update(overrides)
    return types.SimpleNamespace(**values)


class _Connection:
    def __init__(self, connect_result, tcpip_result=None, ip=None):
        self.connect_result = connect_result
        self.tcpip_result = tcpip_result
        self.ip = ip
        self.connect_calls = []
        self.tcpip_calls = []

    def connect(self, address):
        self.connect_calls.append(address)
        return self.connect_result

    def enable_tcpip(self, port, device_id):
        self.tcpip_calls.append((port, device_id))
        return self.tcpip_result

    def get_device_ip(self, device_id):
        return self.ip


def _factory(connection):
    factory = types.SimpleNamespace()
    factory.get_connection_class = lambda: lambda: connection
    factory.list_devices = lambda: []
    return factory


def test_connect_failure_exits_nonzero(capsys):
    connection = _Connection(connect_result=(False, "unable to connect"))
    with patch.object(main, "get_device_factory", return_value=_factory(connection)):
        with pytest.raises(SystemExit) as exc_info:
            main.handle_device_commands(_args(connect="192.168.1.100:5555"))

    assert exc_info.value.code == 1
    assert connection.connect_calls == ["192.168.1.100:5555"]
    assert "unable to connect" in capsys.readouterr().out


def test_connect_success_keeps_running_with_device_id():
    address = "192.168.1.100:5555"
    connection = _Connection(connect_result=(True, "Connected"))
    args = _args(connect=address)

    with patch.object(main, "get_device_factory", return_value=_factory(connection)):
        assert main.handle_device_commands(args) is False

    assert args.device_id == address


def test_enable_tcpip_failure_exits_nonzero(capsys):
    connection = _Connection(
        connect_result=(False, ""),
        tcpip_result=(False, "error: no devices/emulators found"),
    )
    with patch.object(main, "get_device_factory", return_value=_factory(connection)):
        with pytest.raises(SystemExit) as exc_info:
            main.handle_device_commands(_args(enable_tcpip=5555, device_id="emulator-5554"))

    assert exc_info.value.code == 1
    assert connection.tcpip_calls == [(5555, "emulator-5554")]
    assert "no devices/emulators found" in capsys.readouterr().out


def test_enable_tcpip_success_prints_remote_connect_command(capsys):
    connection = _Connection(
        connect_result=(False, ""),
        tcpip_result=(True, "restarting in TCP mode port: 5555"),
        ip="192.168.1.100",
    )
    with patch.object(main, "get_device_factory", return_value=_factory(connection)):
        assert main.handle_device_commands(_args(enable_tcpip=5555)) is True

    output = capsys.readouterr().out
    assert "python main.py --connect 192.168.1.100:5555" in output
    assert "adb connect 192.168.1.100:5555" in output


class _XCTestConnection:
    def __init__(self, wda_url="http://localhost:8100"):
        self.wda_url = wda_url
        self.pair_calls = []
        self.pair_result = (False, "pairing failed")

    def pair_device(self, device_id):
        self.pair_calls.append(device_id)
        return self.pair_result


def test_ios_pair_failure_exits_nonzero(capsys):
    connections = []

    def make_connection(wda_url):
        connection = _XCTestConnection(wda_url)
        connections.append(connection)
        return connection

    with patch.object(main, "XCTestConnection", side_effect=make_connection):
        with pytest.raises(SystemExit) as exc_info:
            main.handle_device_commands(_args(device_type="ios", pair=True))

    assert exc_info.value.code == 1
    assert connections[0].pair_calls == [None]
    assert "pairing failed" in capsys.readouterr().out


def test_ios_pair_success_returns_normally():
    connection = _XCTestConnection()
    connection.pair_result = (True, "Device paired successfully")

    with patch.object(main, "XCTestConnection", return_value=connection):
        assert main.handle_device_commands(_args(device_type="ios", pair=True)) is True

    assert connection.pair_calls == [None]
