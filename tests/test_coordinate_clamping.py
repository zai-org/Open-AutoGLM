"""Unit tests verifying 0-1000 relative coordinates clamp within screen pixel bounds."""

from phone_agent.actions.handler import ActionHandler
from phone_agent.actions.handler_ios import IOSActionHandler


def test_android_handler_clamps_boundary_coordinates():
    h = ActionHandler.__new__(ActionHandler)
    assert h._convert_relative_to_absolute([0, 0], 1080, 2400) == (0, 0)
    assert h._convert_relative_to_absolute([500, 500], 1080, 2400) == (540, 1200)
    assert h._convert_relative_to_absolute([1000, 1000], 1080, 2400) == (1079, 2399)
    assert h._convert_relative_to_absolute([-10, 1050], 1080, 2400) == (0, 2399)


def test_ios_handler_clamps_boundary_coordinates():
    h = IOSActionHandler.__new__(IOSActionHandler)
    assert h._convert_relative_to_absolute([0, 0], 390, 844) == (0, 0)
    assert h._convert_relative_to_absolute([500, 500], 390, 844) == (195, 422)
    assert h._convert_relative_to_absolute([1000, 1000], 390, 844) == (389, 843)
    assert h._convert_relative_to_absolute([-5, 1200], 390, 844) == (0, 843)
