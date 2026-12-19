"""Unit and integration tests for repetition and stagnation detection."""

from __future__ import annotations

import base64
from dataclasses import dataclass
from io import BytesIO
from typing import Any
from unittest.mock import patch

from PIL import Image, ImageDraw

from phone_agent.agent import AgentConfig, PhoneAgent
from phone_agent.agent_ios import IOSAgentConfig, IOSPhoneAgent
from phone_agent.model.client import ModelConfig, ModelResponse
from phone_agent.stagnation import (
    StagnationConfig,
    StagnationDetector,
    canonicalize_action,
)


def _encode_png(img: Image.Image) -> str:
    buf = BytesIO()
    img.save(buf, format="PNG")
    return base64.b64encode(buf.getvalue()).decode("utf-8")


def _encode_harmony_jpeg_roundtrip(img: Image.Image, quality: int = 80) -> str:
    jbuf = BytesIO()
    img.save(jbuf, format="JPEG", quality=quality)
    jbuf.seek(0)
    reloaded = Image.open(jbuf).convert("RGB")
    return _encode_png(reloaded)


def _make_list_screen(
    scroll: int = 0,
    clock_tick: int = 0,
    ad_tick: int | None = None,
    w: int = 360,
    h: int = 800,
) -> Image.Image:
    img = Image.new("RGB", (w, h), (248, 249, 252))
    draw = ImageDraw.Draw(img)
    # Status bar (top 5%)
    draw.rectangle([0, 0, w, int(h * 0.05)], fill=(255, 255, 255))
    draw.text((12, 8), f"12:{clock_tick:02d}", fill=(20, 20, 20))
    # Header
    draw.rectangle([0, int(h * 0.05), w, int(h * 0.11)], fill=(240, 242, 246))
    draw.text((20, int(h * 0.07)), "Catalog", fill=(20, 20, 20))

    y = int(h * 0.12)
    if ad_tick is not None:
        colors = [(220, 50, 60), (40, 120, 230), (35, 175, 105), (150, 60, 200)]
        draw.rectangle(
            [12, y, w - 12, int(h * 0.30)], fill=colors[ad_tick % len(colors)]
        )
        draw.ellipse(
            [30 + (ad_tick * 45) % 180, y + 20, 90 + (ad_tick * 45) % 180, y + 80],
            fill=(255, 240, 90),
        )
        y = int(h * 0.32)

    card_h = 95
    for slot in range(6):
        cy0 = y + slot * (card_h + 10)
        cy1 = cy0 + card_h
        if cy1 > int(h * 0.89):
            break
        idx = scroll * 2 + slot + 1
        c = ((idx * 67) % 200 + 30, (idx * 97) % 200 + 30, (idx * 43) % 200 + 30)
        draw.rectangle(
            [14, cy0, w - 14, cy1], fill=(255, 255, 255), outline=(220, 224, 230)
        )
        draw.rectangle([22, cy0 + 12, 92, cy1 - 12], fill=c)
        draw.text((104, cy0 + 20), f"Item #{idx:03d}", fill=(25, 28, 35))
        draw.text((104, cy0 + 50), f"Price {(idx * 29) % 300}", fill=(210, 50, 50))

    # Bottom tabs + nav pill
    draw.rectangle([0, int(h * 0.90), w, h], fill=(255, 255, 255))
    return img


def _make_detail_screen(detail_id: int, w: int = 360, h: int = 800) -> Image.Image:
    img = Image.new("RGB", (w, h), (245, 246, 250))
    draw = ImageDraw.Draw(img)
    c = (
        (detail_id * 71) % 200 + 30,
        (detail_id * 53) % 200 + 30,
        (detail_id * 89) % 200 + 30,
    )
    draw.rectangle([16, int(h * 0.12), w - 16, int(h * 0.55)], fill=c)
    draw.text((36, int(h * 0.30)), f"DETAIL {detail_id}", fill=(255, 255, 255))
    draw.rectangle([16, int(h * 0.62), w - 16, int(h * 0.82)], fill=(255, 255, 255))
    draw.text(
        (30, int(h * 0.68)), f"Description for item {detail_id}", fill=(30, 30, 35)
    )
    return img


def _make_toggle_screen(mask: int, w: int = 360, h: int = 800) -> Image.Image:
    img = Image.new("RGB", (w, h), (248, 249, 252))
    draw = ImageDraw.Draw(img)
    for i in range(5):
        ry0 = int(h * (0.14 + i * 0.14))
        ry1 = ry0 + int(h * 0.11)
        draw.rectangle(
            [16, ry0, w - 16, ry1], fill=(255, 255, 255), outline=(220, 224, 230)
        )
        on = bool((mask >> i) & 1)
        draw.rectangle(
            [w - 92, ry0 + 18, w - 26, ry1 - 18],
            fill=(40, 180, 90) if on else (190, 195, 205),
        )
    return img


@dataclass
class _FakeShot:
    base64_data: str
    width: int
    height: int
    is_sensitive: bool = False


class _FakeDeviceFactory:
    def __init__(
        self, frames: list[str], app: str = "DemoShop", w: int = 360, h: int = 800
    ):
        self.frames = frames
        self.app = app
        self.w = w
        self.h = h
        self.idx = 0
        self.screenshot_calls = 0
        self.action_calls = 0

    def get_screenshot(
        self, device_id: str | None = None, timeout: int = 10
    ) -> _FakeShot:
        self.screenshot_calls += 1
        b64 = self.frames[min(self.idx, len(self.frames) - 1)]
        return _FakeShot(base64_data=b64, width=self.w, height=self.h)

    def get_current_app(self, device_id: str | None = None) -> str:
        return self.app

    def swipe(self, *args: Any, **kwargs: Any) -> None:
        self.action_calls += 1
        self.idx += 1

    def tap(self, *args: Any, **kwargs: Any) -> None:
        self.action_calls += 1
        self.idx += 1

    def back(self, *args: Any, **kwargs: Any) -> None:
        self.action_calls += 1
        self.idx += 1


def test_canonicalize_action_absorbs_jitter() -> None:
    s1 = canonicalize_action(
        {"_metadata": "do", "action": "Swipe", "start": [500, 780], "end": [495, 240]}
    )
    s2 = canonicalize_action(
        {"_metadata": "do", "action": "Swipe", "start": [518, 765], "end": [488, 255]}
    )
    assert s1 == s2 == ("Swipe", "UP")

    t1 = canonicalize_action(
        {"_metadata": "do", "action": "Tap", "element": [505, 690]}
    )
    t2 = canonicalize_action(
        {"_metadata": "do", "action": "Tap", "element": [515, 700]}
    )
    assert t1 == t2


def test_normal_continuous_scrolling_no_false_positive() -> None:
    det = StagnationDetector(StagnationConfig(max_stagnant_steps=3))
    swipe = {
        "_metadata": "do",
        "action": "Swipe",
        "start": [500, 780],
        "end": [500, 240],
    }
    for step in range(8):
        b64 = _encode_png(_make_list_screen(scroll=step, clock_tick=step))
        decision = det.observe_screen(b64, current_app="Shop")
        assert not decision.should_stop, (
            f"False positive at step {step}: {decision.reason}"
        )
        det.record_action(swipe)


def test_bottom_of_list_with_clock_and_dynamic_ad_detected() -> None:
    det = StagnationDetector(StagnationConfig(max_stagnant_steps=3))
    swipe = {
        "_metadata": "do",
        "action": "Swipe",
        "start": [500, 780],
        "end": [500, 240],
    }
    stopped_step = None
    for step in range(10):
        # Scroll hits bottom at step 2; clock & top ad banner keep changing every step
        scroll_pos = min(step, 2)
        b64 = _encode_png(
            _make_list_screen(scroll=scroll_pos, clock_tick=step, ad_tick=step)
        )
        decision = det.observe_screen(b64, current_app="Shop")
        if decision.should_stop:
            stopped_step = step
            assert decision.code == "visual_action_stagnant"
            break
        det.record_action(swipe)
    assert stopped_step == 5  # 2 normal scrolls + 3 stagnant swipes


def test_harmonyos_jpeg_noise_still_detects_stall() -> None:
    det = StagnationDetector(StagnationConfig(max_stagnant_steps=3))
    swipe = {
        "_metadata": "do",
        "action": "Swipe",
        "start": [500, 780],
        "end": [500, 240],
    }
    base_img = _make_list_screen(scroll=2)
    stopped = False
    for step in range(6):
        b64 = _encode_harmony_jpeg_roundtrip(base_img, quality=76 + (step % 5))
        decision = det.observe_screen(b64, current_app="HarmonyApp")
        if decision.should_stop:
            stopped = True
            break
        det.record_action(swipe)
    assert stopped


def test_aba_cycle_detected_without_breaking_hub_and_spoke() -> None:
    list_b64 = _encode_png(_make_list_screen(scroll=0))
    detail1 = _encode_png(_make_detail_screen(1))
    detail2 = _encode_png(_make_detail_screen(2))
    detail3 = _encode_png(_make_detail_screen(3))

    # 1. Legitimate hub-and-spoke browsing (different tap targets on List) -> NO stop
    det = StagnationDetector()
    hub_steps = [
        (list_b64, {"_metadata": "do", "action": "Tap", "element": [500, 200]}),
        (detail1, {"_metadata": "do", "action": "Back"}),
        (list_b64, {"_metadata": "do", "action": "Tap", "element": [500, 450]}),
        (detail2, {"_metadata": "do", "action": "Back"}),
        (list_b64, {"_metadata": "do", "action": "Tap", "element": [500, 700]}),
        (detail3, {"_metadata": "finish", "message": "Found"}),
    ]
    for b64, act in hub_steps:
        assert not det.observe_screen(b64, current_app="Shop").should_stop
        det.record_action(act)

    # 2. True A->B->A->B oscillation (same tap target repeating) -> MUST stop
    det.reset()
    aba_steps = [
        (list_b64, {"_metadata": "do", "action": "Tap", "element": [500, 200]}),
        (detail1, {"_metadata": "do", "action": "Back"}),
        (list_b64, {"_metadata": "do", "action": "Tap", "element": [504, 205]}),
        (detail1, {"_metadata": "do", "action": "Back"}),
        (list_b64, {"_metadata": "do", "action": "Tap", "element": [498, 198]}),
    ]
    triggered = False
    for b64, act in aba_steps:
        dec = det.observe_screen(b64, current_app="Shop")
        if dec.should_stop:
            triggered = True
            assert dec.code == "state_action_cycle_p2"
            break
        det.record_action(act)
    assert triggered


def test_local_checkbox_toggles_not_false_positive() -> None:
    det = StagnationDetector(StagnationConfig(max_stagnant_steps=3))
    mask = 0
    for i in range(4):
        b64 = _encode_png(_make_toggle_screen(mask))
        dec = det.observe_screen(b64, current_app="Settings")
        assert not dec.should_stop
        y_rel = int((0.19 + i * 0.14) * 1000)
        det.record_action({"_metadata": "do", "action": "Tap", "element": [820, y_rel]})
        mask ^= 1 << i


def test_wait_budget_allows_short_async_load_and_stops_infinite_wait() -> None:
    det = StagnationDetector(StagnationConfig(max_consecutive_waits=4))
    static_b64 = _encode_png(_make_list_screen(scroll=0))
    wait_act = {"_metadata": "do", "action": "Wait", "duration": "1 seconds"}

    for _ in range(3):
        assert not det.observe_screen(static_b64, current_app="App").should_stop
        det.record_action(wait_act)

    # 4th consecutive wait triggers wait_limit_exceeded
    assert not det.observe_screen(static_b64, current_app="App").should_stop
    det.record_action(wait_act)
    dec = det.observe_screen(static_b64, current_app="App")
    assert dec.should_stop
    assert dec.code == "wait_limit_exceeded"


def test_disabled_config_and_graceful_decode_degradation() -> None:
    det_off = StagnationDetector(StagnationConfig(enabled=False))
    static_b64 = _encode_png(_make_list_screen(scroll=0))
    swipe = {
        "_metadata": "do",
        "action": "Swipe",
        "start": [500, 780],
        "end": [500, 240],
    }
    for _ in range(10):
        assert not det_off.observe_screen(static_b64, current_app="Shop").should_stop
        det_off.record_action(swipe)

    # Invalid base64 placeholder in unit test mocks never raises
    det_on = StagnationDetector()
    assert (
        det_on.observe_screen("not-a-valid-image", current_app="Shop").code
        == "decode_skip"
    )
    assert (
        det_on.observe_screen(static_b64, current_app="Shop", is_sensitive=True).code
        == "sensitive_skip"
    )


def test_phone_agent_integration_zero_extra_calls_and_safety_preserved() -> None:
    static_b64 = _encode_png(_make_list_screen(scroll=3))
    factory = _FakeDeviceFactory(frames=[static_b64] * 10)
    model_calls = 0

    def fake_request(_messages: list[dict[str, Any]]) -> ModelResponse:
        nonlocal model_calls
        model_calls += 1
        return ModelResponse(
            thinking="Still searching, swiping up.",
            action='do(action="Swipe", start=[500, 780], end=[500, 240])',
            raw_content='<think>Still searching</think><answer>do(action="Swipe", start=[500, 780], end=[500, 240])</answer>',
        )

    agent = PhoneAgent(
        model_config=ModelConfig(base_url="http://localhost:0/v1"),
        agent_config=AgentConfig(
            max_steps=20,
            verbose=False,
            lang="en",
            stagnation_config=StagnationConfig(max_stagnant_steps=3),
        ),
    )

    with (
        patch("phone_agent.agent.get_device_factory", return_value=factory),
        patch("phone_agent.actions.handler.get_device_factory", return_value=factory),
        patch.object(agent.model_client, "request", side_effect=fake_request),
    ):
        result = agent.run("Find nonexistent contact")

    assert "stagnation" in result.lower()
    # Steps 1, 2, 3 invoke model & swipe; step 4 captures screenshot & stops BEFORE model call!
    assert model_calls == 3
    assert factory.screenshot_calls == 4  # 1 per step, ZERO extra screenshots
    assert factory.action_calls == 3


def test_phone_agent_preserves_takeover_and_confirmation_callbacks() -> None:
    static_b64 = _encode_png(_make_list_screen(scroll=0))
    factory = _FakeDeviceFactory(frames=[static_b64] * 6)
    takeover_msgs: list[str] = []
    confirm_msgs: list[str] = []

    actions = [
        'do(action="Take_over", message="Enter OTP")',
        'do(action="Take_over", message="Complete captcha")',
        'do(action="Tap", element=[500, 500], message="Confirm payment")',
    ]
    call_idx = 0

    def fake_request(_messages: list[dict[str, Any]]) -> ModelResponse:
        nonlocal call_idx
        act = actions[min(call_idx, len(actions) - 1)]
        call_idx += 1
        return ModelResponse(thinking="ok", action=act, raw_content=act)

    def confirm_cb(msg: str) -> bool:
        confirm_msgs.append(msg)
        return False  # User rejects sensitive action -> must stop via original handler

    agent = PhoneAgent(
        model_config=ModelConfig(base_url="http://localhost:0/v1"),
        agent_config=AgentConfig(max_steps=10, verbose=False, lang="en"),
        confirmation_callback=confirm_cb,
        takeover_callback=takeover_msgs.append,
    )

    with (
        patch("phone_agent.agent.get_device_factory", return_value=factory),
        patch("phone_agent.actions.handler.get_device_factory", return_value=factory),
        patch.object(agent.model_client, "request", side_effect=fake_request),
    ):
        result = agent.run("Complete login and pay")

    assert takeover_msgs == ["Enter OTP", "Complete captcha"]
    assert confirm_msgs == ["Confirm payment"]
    assert "cancelled" in result.lower()


def test_hint_then_stop_mode_and_ios_agent_parity() -> None:
    static_b64 = _encode_png(_make_list_screen(scroll=0))
    seen_warnings: list[str] = []
    model_calls = 0

    def fake_request(messages: list[dict[str, Any]]) -> ModelResponse:
        nonlocal model_calls
        model_calls += 1
        last_user = messages[-1]["content"]
        for item in last_user:
            if item.get("type") == "text" and "stagnation_warning" in item.get(
                "text", ""
            ):
                seen_warnings.append(item["text"])
        return ModelResponse(
            thinking="Keep swiping",
            action='do(action="Swipe", start=[500, 780], end=[500, 240])',
            raw_content="",
        )

    with (
        patch(
            "phone_agent.agent_ios.XCTestConnection.start_wda_session",
            return_value=(True, "mock-sid"),
        ),
        patch(
            "phone_agent.agent_ios.get_screenshot",
            return_value=_FakeShot(static_b64, 360, 800),
        ),
        patch("phone_agent.agent_ios.get_current_app", return_value="Safari"),
        patch("phone_agent.actions.handler_ios.swipe", return_value=None),
    ):
        ios_agent = IOSPhoneAgent(
            model_config=ModelConfig(base_url="http://localhost:0/v1"),
            agent_config=IOSAgentConfig(
                max_steps=10,
                verbose=False,
                lang="en",
                stagnation_config=StagnationConfig(
                    mode="hint_then_stop", max_stagnant_steps=3
                ),
            ),
        )
        with patch.object(ios_agent.model_client, "request", side_effect=fake_request):
            result = ios_agent.run("Scroll Safari forever")

    assert len(seen_warnings) == 1
    assert model_calls == 3
    assert "stagnation" in result.lower()
