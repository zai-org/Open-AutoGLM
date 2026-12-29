"""Check device routing without a connected phone or a model server."""

from unittest.mock import ANY, Mock, patch

import pytest

from phone_agent import PhoneAgent, adb, hdc
from phone_agent.adb.screenshot import Screenshot
from phone_agent.agent import AgentConfig
from phone_agent.device_factory import DeviceType, get_device_factory, set_device_type
from phone_agent.model.client import ModelResponse


@pytest.mark.parametrize("explicit", [False, True], ids=["default", "explicit"])
@patch("phone_agent.device_factory._device_factory", None)
@patch("phone_agent.agent.ModelClient")
def test_agents_keep_their_initial_backend(model_client, monkeypatch, explicit):
    model_client.return_value.request.return_value = ModelResponse(
        thinking="", action='do(action="Home")', raw_content=""
    )
    for backend in (adb, hdc):
        monkeypatch.setattr(
            backend, "get_screenshot", Mock(return_value=Screenshot("", 100, 200))
        )
        monkeypatch.setattr(backend, "get_current_app", Mock(return_value="Notes"))
        monkeypatch.setattr(backend, "home", Mock())

    set_device_type(DeviceType.ADB)
    android = PhoneAgent(agent_config=AgentConfig(device_id="android"))
    if explicit:
        config = AgentConfig(device_id="harmony", device_type=DeviceType.HDC)
    else:
        set_device_type(DeviceType.HDC)
        config = AgentConfig(device_id="harmony")
    harmony = PhoneAgent(agent_config=config)

    assert android.step("Go home").success
    assert harmony.step("Go home").success
    if explicit:
        assert get_device_factory().device_type == DeviceType.ADB
    for backend, device_id in ((adb, "android"), (hdc, "harmony")):
        backend.get_screenshot.assert_called_once_with(device_id, ANY)
        backend.get_current_app.assert_called_once_with(device_id)
        backend.home.assert_called_once_with(device_id, ANY)
