import os
import subprocess
import sys
from pathlib import Path

import pytest

REPOSITORY_ROOT = Path(__file__).resolve().parents[1]


def run_cli(device_type: str, *args: str) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["PHONE_AGENT_DEVICE_TYPE"] = device_type
    return subprocess.run(
        [sys.executable, "main.py", *args, "--list-apps"],
        cwd=REPOSITORY_ROOT,
        env=env,
        capture_output=True,
        check=False,
        text=True,
        timeout=30,
    )


@pytest.mark.parametrize("device_type", ["invalid", ""])
def test_invalid_device_type_environment_value_is_rejected(device_type: str) -> None:
    result = run_cli(device_type)

    assert result.returncode == 2
    assert "PHONE_AGENT_DEVICE_TYPE" in result.stderr
    assert "Supported iOS apps:" not in result.stdout


def test_explicit_device_type_overrides_invalid_environment_value() -> None:
    result = run_cli("invalid", "--device-type", "adb")

    assert result.returncode == 0
    assert "Supported Android apps:" in result.stdout
    assert "Supported iOS apps:" not in result.stdout
