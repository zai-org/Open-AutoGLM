"""Repetition and stagnation detection for PhoneAgent and IOSPhoneAgent.

Detects execution stalls (such as repeatedly swiping past the bottom of a list,
tapping unresponsive buttons, or oscillating in A->B->A page loops) by reusing
the existing per-step screenshot without extra device I/O or extra model calls.
"""

from __future__ import annotations

import base64
from collections import deque
from dataclasses import dataclass
from io import BytesIO
from typing import Any, Literal

from PIL import Image, ImageChops, ImageFilter

_PIXEL_DIFF_LUT = [0 if i < 14 else 255 for i in range(256)]
_EDGE_ACTIVE_LUT = [0 if i < 12 else 255 for i in range(256)]

_EXEMPT_ACTIONS = frozenset({"Take_over", "Interact", "Note", "Call_API"})
_MUTATING_ACTIONS = frozenset(
    {
        "Swipe",
        "Tap",
        "Double Tap",
        "Long Press",
        "Back",
        "Home",
        "Launch",
        "Type",
        "Type_Name",
    }
)


@dataclass
class StagnationConfig:
    """Configuration for screen-state and action stagnation detection.

    Attributes:
        enabled: Whether stagnation detection is active. Set False to disable completely.
        mode: Action when stagnation is detected:
            - "stop": Stop immediately before the next model request (zero prompt change).
            - "hint_then_stop": Inject one observation hint into screen_info one step
              before stopping, giving the model one chance to recover (e.g., press Back).
        max_stagnant_steps: Consecutive mutating actions with visually unchanged
            active screen bands before triggering stagnation.
        max_cycle_repeats: Consecutive repetitions of a multi-step state-action
            cycle (e.g., A->B->A or Type->Tap) before triggering stagnation.
        max_cycle_period: Maximum cycle period length to check (2..max_cycle_period).
        max_consecutive_waits: Maximum consecutive Wait actions before assuming
            an infinite loading state. Set 0 to disable Wait limit.
        max_consecutive_same_swipes: Safety ceiling for consecutive same-direction
            Swipes on the same app (guards wrong-path infinite feeds and full-screen
            media swipe failures). Set 0 to disable.
        static_ratio_threshold: Minimum fraction of active horizontal screen bands
            that must remain static to consider two screenshots visually equivalent.
        tile_mad_threshold: Per-cell Mean Absolute Difference (0-255) tolerance
            for static classification (absorbs HarmonyOS JPEG compression noise).
        tile_changed_ratio_threshold: Per-cell fraction of significantly changed
            pixels (|diff| >= 14) tolerance for static classification.
        top_crop: Fraction of top screen height excluded (status bar clock/battery).
        bottom_crop: Fraction of bottom screen height included (excludes nav/tab bar).
        grid_cols: Number of horizontal columns per band.
        grid_rows: Number of vertical bands.
        thumb_width: Canonical thumbnail width in pixels.
        thumb_height: Canonical thumbnail height in pixels.
        coord_bucket: Coordinate quantization bucket size in [0, 999] relative space.
        history_window: Maximum number of recent compressed thumbnails retained.
    """

    enabled: bool = True
    mode: Literal["stop", "hint_then_stop"] = "stop"
    max_stagnant_steps: int = 3
    max_cycle_repeats: int = 2
    max_cycle_period: int = 4
    max_consecutive_waits: int = 4
    max_consecutive_same_swipes: int = 12
    static_ratio_threshold: float = 0.55
    tile_mad_threshold: float = 4.0
    tile_changed_ratio_threshold: float = 0.035
    top_crop: float = 0.06
    bottom_crop: float = 0.90
    grid_cols: int = 4
    grid_rows: int = 8
    thumb_width: int = 96
    thumb_height: int = 160
    coord_bucket: int = 80
    history_window: int = 12


@dataclass
class StagnationDecision:
    """Result of evaluating the current screen state before model inference."""

    should_stop: bool = False
    should_warn: bool = False
    code: str = "ok"
    reason: str = ""
    warning_message: str | None = None


@dataclass
class _BandCompareResult:
    static_active_ratio: float
    changed_bands: int
    changed_band_mask: tuple[bool, ...]


@dataclass
class _StateRecord:
    app: str
    thumb: Image.Image
    action_sig: tuple[Any, ...] | None = None


def canonicalize_action(
    action: dict[str, Any] | None,
    coord_bucket: int = 80,
) -> tuple[Any, ...]:
    """Normalize an action dictionary into a jitter-tolerant canonical signature."""
    if not action or action.get("_metadata") != "do":
        return ("non_do", action.get("_metadata") if action else None)

    name = str(action.get("action", "Unknown"))

    if name == "Swipe":
        start = action.get("start") or [0, 0]
        end = action.get("end") or [0, 0]
        dx = int(end[0]) - int(start[0])
        dy = int(end[1]) - int(start[1])
        if abs(dy) >= abs(dx):
            direction = "UP" if dy < 0 else "DOWN"
        else:
            direction = "LEFT" if dx < 0 else "RIGHT"
        return ("Swipe", direction)

    if name in ("Tap", "Double Tap", "Long Press"):
        el = action.get("element") or [0, 0]
        bx = int(el[0]) // max(1, coord_bucket)
        by = int(el[1]) // max(1, coord_bucket)
        has_msg = "message" in action
        return (name, bx, by, has_msg)

    if name in ("Type", "Type_Name"):
        return ("Type", str(action.get("text", "")).strip())

    if name == "Launch":
        return ("Launch", str(action.get("app", "")).strip())

    return (name,)


def _extract_content_thumbnail(
    screenshot_b64: str,
    config: StagnationConfig,
) -> Image.Image:
    """Decode base64 screenshot, crop status/nav bars, and downsample to grayscale."""
    raw = base64.b64decode(screenshot_b64)
    img = Image.open(BytesIO(raw))
    w, h = img.size
    y0 = int(h * config.top_crop)
    y1 = max(y0 + 1, int(h * config.bottom_crop))
    cropped = img.crop((0, y0, w, y1)).convert("L")
    return cropped.resize(
        (config.thumb_width, config.thumb_height),
        Image.Resampling.BILINEAR,
    )


def _compare_active_bands(
    thumb_a: Image.Image,
    thumb_b: Image.Image,
    config: StagnationConfig,
) -> _BandCompareResult:
    """Compare two canonical thumbnails via Pillow C-accelerated active horizontal bands."""
    cols, rows = config.grid_cols, config.grid_rows
    diff = ImageChops.difference(thumb_a, thumb_b)
    cell_mads = diff.resize((cols, rows), Image.Resampling.BOX).tobytes()
    cell_chg = (
        diff.point(_PIXEL_DIFF_LUT).resize((cols, rows), Image.Resampling.BOX).tobytes()
    )

    edges_a = (
        thumb_a.filter(ImageFilter.FIND_EDGES)
        .point(_EDGE_ACTIVE_LUT)
        .resize((cols, rows), Image.Resampling.BOX)
        .tobytes()
    )
    edges_b = (
        thumb_b.filter(ImageFilter.FIND_EDGES)
        .point(_EDGE_ACTIVE_LUT)
        .resize((cols, rows), Image.Resampling.BOX)
        .tobytes()
    )

    chg_thresh = config.tile_changed_ratio_threshold * 255.0
    active_bands = 0
    static_active = 0
    changed_bands = 0
    changed_mask: list[bool] = []

    for r in range(rows):
        s = r * cols
        e = s + cols
        row_mad = max(cell_mads[s:e])
        row_chg = max(cell_chg[s:e])
        row_edge = max(max(edges_a[s:e]), max(edges_b[s:e]))

        is_static = (row_mad <= config.tile_mad_threshold) and (row_chg <= chg_thresh)
        changed_mask.append(not is_static)
        if not is_static:
            changed_bands += 1

        if row_edge >= 4 or not is_static:
            active_bands += 1
            if is_static:
                static_active += 1

    if active_bands == 0:
        return _BandCompareResult(
            static_active_ratio=1.0,
            changed_bands=0,
            changed_band_mask=tuple(changed_mask),
        )

    return _BandCompareResult(
        static_active_ratio=static_active / active_bands,
        changed_bands=changed_bands,
        changed_band_mask=tuple(changed_mask),
    )


class StagnationDetector:
    """Platform-agnostic joint screen-state and action stagnation detector.

    Designed to hook cleanly into PhoneAgent._execute_step and
    IOSPhoneAgent._execute_step without altering ActionHandler safety callbacks
    (confirmation_callback / takeover_callback) or adding extra device/model calls.
    """

    def __init__(self, config: StagnationConfig | None = None) -> None:
        self.config = config or StagnationConfig()
        self._history: deque[_StateRecord] = deque(maxlen=self.config.history_window)
        self._no_change_streak = 0
        self._wait_streak = 0
        self._same_swipe_streak = 0
        self._last_swipe_dir: str | None = None
        self._pending_action: tuple[Any, ...] | None = None
        self._pending_raw_action: dict[str, Any] | None = None
        self._hint_emitted_for_streak = False

    def reset(self) -> None:
        """Reset detector state for a new task."""
        self._history.clear()
        self._no_change_streak = 0
        self._wait_streak = 0
        self._same_swipe_streak = 0
        self._last_swipe_dir = None
        self._pending_action = None
        self._pending_raw_action = None
        self._hint_emitted_for_streak = False

    def _screens_similar(
        self, t1: Image.Image, t2: Image.Image
    ) -> tuple[bool, _BandCompareResult]:
        res = _compare_active_bands(t1, t2, self.config)
        return res.static_active_ratio >= self.config.static_ratio_threshold, res

    def _tap_target_band_changed(
        self, raw_action: dict[str, Any] | None, res: _BandCompareResult
    ) -> bool:
        if not raw_action or not res.changed_band_mask:
            return False
        element = raw_action.get("element")
        if not element or len(element) < 2:
            return False
        y_norm = float(element[1]) / 1000.0
        span = self.config.bottom_crop - self.config.top_crop
        if span <= 0:
            return False
        rel_y = (y_norm - self.config.top_crop) / span
        if rel_y < 0.0 or rel_y > 1.0:
            return False
        n_rows = len(res.changed_band_mask)
        idx = min(n_rows - 1, max(0, int(rel_y * n_rows)))
        return bool(res.changed_band_mask[idx])

    def _detect_cycle(self, curr_app: str, curr_thumb: Image.Image) -> int | None:
        hist = list(self._history)
        n = len(hist)
        for p in range(2, self.config.max_cycle_period + 1):
            req = p * self.config.max_cycle_repeats
            if n < req:
                continue
            prev_phase = hist[-p]
            if prev_phase.app != curr_app:
                continue
            sim_curr, _ = self._screens_similar(curr_thumb, prev_phase.thumb)
            if not sim_curr:
                continue

            recent = hist[-req:]
            matched = True
            for offset in range(p):
                ref = recent[offset]
                if ref.action_sig is None or ref.action_sig[0] in _EXEMPT_ACTIONS:
                    matched = False
                    break
                for rep in range(1, self.config.max_cycle_repeats):
                    cmp_rec = recent[rep * p + offset]
                    if cmp_rec.action_sig != ref.action_sig or cmp_rec.app != ref.app:
                        matched = False
                        break
                    sim_step, _ = self._screens_similar(cmp_rec.thumb, ref.thumb)
                    if not sim_step:
                        matched = False
                        break
                if not matched:
                    break
            if matched:
                return p
        return None

    def observe_screen(
        self,
        screenshot_b64: str,
        current_app: str,
        is_sensitive: bool = False,
    ) -> StagnationDecision:
        """Evaluate newly captured screen BEFORE requesting the next model action."""
        if not self.config.enabled:
            return StagnationDecision(code="disabled")

        if is_sensitive or not screenshot_b64:
            self._no_change_streak = 0
            return StagnationDecision(code="sensitive_skip")

        try:
            thumb = _extract_content_thumbnail(screenshot_b64, self.config)
        except Exception:
            # Graceful degradation when mocks pass placeholder/invalid image strings
            return StagnationDecision(code="decode_skip")

        prev_action = self._pending_action
        prev_rec = self._history[-1] if self._history else None

        if prev_action is not None and prev_rec is not None:
            act_name = prev_action[0]

            # 1. Dedicated Wait budget (prevents false positives on short async loads)
            if act_name == "Wait":
                self._wait_streak += 1
                if (
                    self.config.max_consecutive_waits > 0
                    and self._wait_streak >= self.config.max_consecutive_waits
                ):
                    self._history.append(_StateRecord(app=current_app, thumb=thumb))
                    return StagnationDecision(
                        should_stop=True,
                        code="wait_limit_exceeded",
                        reason=(
                            f"Stopped after {self._wait_streak} consecutive Wait actions "
                            "without task progress."
                        ),
                    )
            else:
                self._wait_streak = 0

            # 2. Action-aware visual stagnation check
            if act_name in _MUTATING_ACTIONS:
                same_app = prev_rec.app == current_app
                similar, cmp_res = self._screens_similar(thumb, prev_rec.thumb)

                if act_name == "Type" and cmp_res.changed_bands >= 1:
                    similar = False
                elif (
                    similar
                    and act_name in ("Tap", "Double Tap", "Long Press")
                    and self._tap_target_band_changed(self._pending_raw_action, cmp_res)
                ):
                    similar = False

                if same_app and similar:
                    self._no_change_streak += 1
                else:
                    self._no_change_streak = 0
                    self._hint_emitted_for_streak = False

                if act_name == "Swipe" and same_app:
                    direction = prev_action[1]
                    if direction == self._last_swipe_dir:
                        self._same_swipe_streak += 1
                    else:
                        self._last_swipe_dir = direction
                        self._same_swipe_streak = 1
                else:
                    self._same_swipe_streak = 0
                    self._last_swipe_dir = None

                # Optional hint_then_stop mode: warn once at (max_stagnant_steps - 1)
                if (
                    self.config.mode == "hint_then_stop"
                    and not self._hint_emitted_for_streak
                    and self.config.max_stagnant_steps >= 2
                    and self._no_change_streak == self.config.max_stagnant_steps - 1
                ):
                    self._hint_emitted_for_streak = True
                    self._history.append(_StateRecord(app=current_app, thumb=thumb))
                    return StagnationDecision(
                        should_warn=True,
                        code="stagnation_warning",
                        warning_message=(
                            f"The last {self._no_change_streak} {act_name} action(s) caused no visible "
                            "screen change. You may have reached the end of the list or an "
                            "unresponsive page; consider going Back, trying another path, or finishing."
                        ),
                    )

                if self._no_change_streak >= self.config.max_stagnant_steps:
                    self._history.append(_StateRecord(app=current_app, thumb=thumb))
                    return StagnationDecision(
                        should_stop=True,
                        code="visual_action_stagnant",
                        reason=(
                            f"Screen remained visually unchanged ({cmp_res.static_active_ratio:.0%} "
                            f"active bands static) after {self._no_change_streak} consecutive UI actions."
                        ),
                    )

                if (
                    self.config.max_consecutive_same_swipes > 0
                    and self._same_swipe_streak
                    >= self.config.max_consecutive_same_swipes
                ):
                    self._history.append(_StateRecord(app=current_app, thumb=thumb))
                    return StagnationDecision(
                        should_stop=True,
                        code="unbounded_swipe_drift",
                        reason=(
                            f"Consecutive Swipe({self._last_swipe_dir}) reached limit "
                            f"({self._same_swipe_streak}) on '{current_app}' without target interaction."
                        ),
                    )

                # 3. Joint state-action cycle check (A->B->A, Type->Tap, etc.)
                cycle_period = self._detect_cycle(current_app, thumb)
                if cycle_period is not None:
                    self._history.append(_StateRecord(app=current_app, thumb=thumb))
                    return StagnationDecision(
                        should_stop=True,
                        code=f"state_action_cycle_p{cycle_period}",
                        reason=(
                            f"Detected repeating state-action cycle (period={cycle_period}, "
                            f"repeats={self.config.max_cycle_repeats})."
                        ),
                    )

        self._history.append(_StateRecord(app=current_app, thumb=thumb))
        return StagnationDecision()

    def record_action(self, action: dict[str, Any] | None) -> None:
        """Record the executed action to pair with the preceding screen state."""
        if not self.config.enabled:
            return
        sig = canonicalize_action(action, coord_bucket=self.config.coord_bucket)
        if self._history:
            self._history[-1].action_sig = sig

        # Protective and non-UI actions reset stagnation streaks cleanly
        if sig[0] in _EXEMPT_ACTIONS or sig[0] == "non_do":
            self._no_change_streak = 0
            self._wait_streak = 0
            self._same_swipe_streak = 0
            self._last_swipe_dir = None
            self._pending_action = None
            self._pending_raw_action = None
            self._hint_emitted_for_streak = False
            return

        self._pending_action = sig
        self._pending_raw_action = action
