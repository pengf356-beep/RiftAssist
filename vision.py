"""OpenCV screen capture and health-bar / tower / minimap perception for Coop vs AI."""

from __future__ import annotations

from dataclasses import dataclass
from functools import cached_property
import threading
from typing import Optional

import cv2
import numpy as np

try:
    import mss
except ImportError:
    mss = None  # type: ignore

from PIL import ImageGrab

from input_driver import Rect


@dataclass(frozen=True)
class Target:
    """Detected enemy target in window-relative pixel coordinates."""

    x: int
    y: int
    kind: str  # "champion", "minion" or "turret"
    bar_width: int
    distance_sq: float


_MSS_LOCAL = threading.local()


def _get_mss():
    if mss is None:
        return None
    inst = getattr(_MSS_LOCAL, "inst", None)
    if inst is None:
        factory = getattr(mss, "MSS", None) or mss.mss
        inst = factory()
        _MSS_LOCAL.inst = inst
    return inst


def capture_window(rect: Rect) -> Optional[np.ndarray]:
    """Capture game client area as BGR numpy array using thread-local mss (fallback to PIL)."""
    bgr: Optional[np.ndarray] = None
    try:
        sct = _get_mss()
    except Exception:
        # Initialization can also fail when the display is temporarily unavailable.
        sct = None
    if sct is not None:
        try:
            mon = {
                "left": rect.left,
                "top": rect.top,
                "width": rect.width,
                "height": rect.height,
            }
            shot = sct.grab(mon)
            arr = np.asarray(shot)
            if arr.size > 0:
                bgr = cv2.cvtColor(arr, cv2.COLOR_BGRA2BGR)
        except Exception:
            # Drop stale GDI DC on display mode change so next capture re-initializes cleanly
            _MSS_LOCAL.inst = None

    if bgr is None:
        try:
            img = ImageGrab.grab(
                bbox=(rect.left, rect.top, rect.right, rect.bottom), all_screens=True
            )
            arr = np.asarray(img)
            if arr.size > 0:
                bgr = cv2.cvtColor(arr, cv2.COLOR_RGB2BGR)
        except Exception:
            return None

    if bgr is None or float(bgr.mean()) < 2.0:
        return None
    return bgr


def _hud_exclusion_rects(
    w: int, h: int, minimap_scale: float = 1.5
) -> list[tuple[int, int, int, int]]:
    """Return (x1, y1, x2, y2) HUD boxes excluded from enemy/minion/turret vision."""
    ml, mt, _ms = _minimap_box(Rect(0, 0, w, h), minimap_scale)
    pad = max(18, int(24 * (w / 1280.0)))
    mm_x1 = max(0, ml - pad)
    mm_y1 = max(0, mt - int(h * 0.14))  # covers minimap + ally portraits directly above it
    return [
        (mm_x1, mm_y1, w, h),  # bottom-right minimap + ally portraits
        (0, int(h * 0.80), w, h),  # bottom skill/item HUD
        (int(w * 0.78), 0, w, int(h * 0.16)),  # top-right scoreboard / killfeed
        (0, 0, int(w * 0.19), int(h * 0.14)),  # top-left selected target unit frame
        (0, 0, int(w * 0.145), int(h * 0.35)),  # top-left Death Recap damage panel (V4.8)
        (0, int(h * 0.56), int(w * 0.21), h),  # bottom-left chat killfeed red text (V4.8)
        (0, int(h * 0.72), int(w * 0.24), h),  # bottom-left chat / unit info
    ]


def is_in_minimap_or_hud(
    x: int, y: int, w: int, h: int, minimap_scale: float = 1.5
) -> bool:
    """Return True if window-relative point (x, y) lands inside minimap or bottom HUD."""
    ml, mt, _ms = _minimap_box(Rect(0, 0, w, h), minimap_scale)
    pad = max(18, int(24 * (w / 1280.0)))
    if x >= ml - pad and y >= mt - pad:
        return True
    if y >= int(h * 0.82):
        return True
    if x <= int(w * 0.22) and y >= int(h * 0.76):
        return True
    if x >= int(w * 0.80) and y <= int(h * 0.14):
        return True
    return False


def _mask_out_hud(
    mask: np.ndarray, y_offset: int, w: int, h: int, minimap_scale: float = 1.5
) -> None:
    """Zero out HUD/minimap regions inside an ROI binary mask (in-place)."""
    mh, mw = mask.shape[:2]
    for x1, y1, x2, y2 in _hud_exclusion_rects(w, h, minimap_scale):
        ry1 = max(0, y1 - y_offset)
        ry2 = min(mh, y2 - y_offset)
        rx1 = max(0, x1)
        rx2 = min(mw, x2)
        if ry2 > ry1 and rx2 > rx1:
            mask[ry1:ry2, rx1:rx2] = 0


@dataclass(frozen=True)
class LaneView:
    """Frame-local results. No global cache or references to the image buffer."""

    ally_count: int
    tower_visible: bool
    targets: tuple[Target, ...]
    shop_open: bool

    def combat_targets(self, width: int, height: int) -> list[Target]:
        if self.shop_open:
            return []
        return _central_targets(self.targets, width, height)


def _lane_hsv(frame: np.ndarray) -> tuple[np.ndarray, int]:
    h = frame.shape[0]
    offset = int(h * 0.02)
    return cv2.cvtColor(frame[offset:int(h * 0.80)], cv2.COLOR_BGR2HSV), offset


def analyze_lane_frame(
    frame_bgr: np.ndarray, minimap_scale: float = 1.5, *, shop_open: Optional[bool] = None
) -> LaneView:
    """Share HSV conversion across all three detectors, with separate color thresholds."""
    h, w = frame_bgr.shape[:2]
    if w < 300 or h < 200:
        return LaneView(0, False, (), False)
    if shop_open is None:
        shop_open = is_shop_open(frame_bgr)
    if shop_open:
        return LaneView(0, False, (), True)
    hsv, offset = _lane_hsv(frame_bgr)
    targets, tower = _enemy_bars(hsv, offset, w, h, minimap_scale)
    ally_start = int(h * 0.05)
    allies = _count_allies(hsv[ally_start - offset:], ally_start, w, h, minimap_scale)
    return LaneView(allies, tower, tuple(targets), False)


def _damaged_tower_center(
    hsv: np.ndarray, x: int, y: int, width: int, height: int, scale: float
) -> Optional[int]:
    """Find a dark neutral extension bounded vertically by the background.

    A short red rectangle on flat black terrain is insufficient evidence.
    Measure the edge of the empty segment to center on the whole bar.
    """
    if not (int(62 * scale) <= width < int(118 * scale)
            and int(10 * scale) <= height <= int(22 * scale)):
        return None
    start = x + width
    stop = min(hsv.shape[1], x + int(175 * scale))
    minimum = max(4, int(45 * scale))
    if stop - start < minimum:
        return None
    band = hsv[y:y + height, start:stop]
    dark = (band[:, :, 2] < 45) & (band[:, :, 1] < 90)
    cols = dark.mean(axis=0) >= 0.60
    if cols[:minimum].mean() < 0.80:
        return None
    # Allow small gaps from separators inside a bar, but stop at a sustained gap.
    gap = max(2, int(4 * scale))
    gaps = np.flatnonzero(np.convolve(cols.astype(np.int32), np.ones(gap, np.int32), 'valid') == 0)
    length = int(gaps[0]) if gaps.size else len(cols)
    if length < minimum or width + length < int(130 * scale):
        return None
    pad = max(2, int(4 * scale))
    surround = hsv[max(0, y - pad):y + height + pad, start:start + length]
    edges = np.concatenate((surround[:pad], surround[-pad:]), axis=0)
    if np.mean((edges[:, :, 2] < 45) & (edges[:, :, 1] < 90)) > 0.85:
        return None
    return x + (width + length) // 2


def detect_enemy_targets(
    frame_bgr: np.ndarray, minimap_scale: float = 1.5
) -> list[Target]:
    h, w = frame_bgr.shape[:2]
    if w < 300 or h < 200:
        return []
    hsv, offset = _lane_hsv(frame_bgr)
    return _enemy_bars(hsv, offset, w, h, minimap_scale)[0]


def _has_level_badge(hsv: np.ndarray, x: int, y: int, bh: int, scale: float) -> bool:
    if bh < max(5, int(6 * scale)) or x < 4:
        return False
    pad = int(4 * scale)
    left = max(0, x - max(8, int(16 * scale)))
    badge = hsv[max(0, y - pad):y + bh + pad, left:x, 2]
    return bool((badge < 55).mean() >= 0.35 and (badge > 165).mean() >= 0.08)


def _tower_bars(
    hsv: np.ndarray, offset: int, w: int, h: int, minimap_scale: float
) -> list[tuple[int, int, int, int, int]]:
    """Use stricter colors so adjacent reddish terrain cannot enlarge a turret bar."""
    scale = w / 1280.0
    mask = cv2.inRange(hsv, (0, 145, 110), (7, 255, 255))
    cv2.bitwise_or(mask, cv2.inRange(hsv, (173, 145, 110), (180, 255, 255)), dst=mask)
    _mask_out_hud(mask, offset, w, h, minimap_scale)
    kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (11, 3))
    closed = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, kernel)
    contours, _ = cv2.findContours(closed, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    bars = []
    for cnt in contours:
        x, y, bw, bh = cv2.boundingRect(cnt)
        if not (int(62 * scale) <= bw <= int(220 * scale)
                and int(8 * scale) <= bh <= int(22 * scale)):
            continue
        if cv2.contourArea(cnt) < 0.55 * bw * bh:
            continue
        if bw >= int(118 * scale) and bw / bh >= 5.5:
            center = x + bw // 2
        elif not _has_level_badge(hsv, x, y, bh, scale):
            center = _damaged_tower_center(hsv, x, y, bw, bh, scale)
        else:
            center = None
        if center is not None:
            bars.append((x, y, bw, bh, center))
    return bars


def _enemy_bars(
    hsv: np.ndarray, y_offset: int, w: int, h: int, minimap_scale: float
) -> tuple[list[Target], bool]:
    towers = _tower_bars(hsv, y_offset, w, h, minimap_scale)
    tower_visible = bool(towers)
    # Calibrated on real LoL enemy minion/champion bars (crimson-rose H=165..180 & 0..9, S>=105, V>=100)
    mask1 = cv2.inRange(hsv, np.array([0, 105, 100]), np.array([9, 255, 255]))
    mask2 = cv2.inRange(hsv, np.array([165, 105, 100]), np.array([180, 255, 255]))
    mask = cv2.bitwise_or(mask1, mask2)
    _mask_out_hud(mask, y_offset, w, h, minimap_scale)

    # Already-classified bars must never reappear as champions or minions.
    for x, y, bw, bh, _ in towers:
        mask[y:y + bh, x:x + bw] = 0

    kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (7, 2))
    closed = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, kernel)

    contours, _ = cv2.findContours(closed, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)

    cx_screen = w * 0.5
    cy_screen = h * 0.48
    scale = w / 1280.0
    min_bar_w = int(16 * scale)
    max_bar_w = int(220 * scale)
    min_bar_h = max(2, int(3 * scale))
    max_bar_h = int(24 * scale)
    champ_bar_w = int(68 * scale)
    turret_bar_w = int(118 * scale)

    targets: list[Target] = []

    def add_target(tx: int, by: int, bw: int, bh: int, kind: str, body_offset: int) -> None:
        if by + y_offset < int(h * 0.05):
            return
        ty = min(h - 10, by + y_offset + bh + int(body_offset * scale))
        if is_in_minimap_or_hud(tx, ty, w, h, minimap_scale):
            return
        dist_sq = (tx - cx_screen) ** 2 + (ty - cy_screen) ** 2
        targets.append(Target(tx, ty, kind, bw, dist_sq))

    for _, by, bw, bh, center in towers:
        add_target(center, by, bw, bh, "turret", 92)

    for cnt in contours:
        bx, by, bw, bh = cv2.boundingRect(cnt)
        # The even 2-row closing kernel translates a bar down by one row.
        by = max(0, by - 1)
        if bw < min_bar_w or bw > max_bar_w or bh < min_bar_h or bh > max_bar_h:
            continue
        aspect = bw / float(max(1, bh))
        if aspect < 2.0:
            continue
        fill = cv2.contourArea(cnt) / float(bw * bh)
        if fill < 0.42:
            continue

        tx = bx + bw // 2
        # Retain recognition of wider, less saturated tower bars from the broad mask.
        if bw >= turret_bar_w and bh >= int(8 * scale) and aspect >= 5.5:
            tower_visible = True
            add_target(tx, by, bw, bh, "turret", 92)
        elif bw >= champ_bar_w or _has_level_badge(hsv, bx, by, bh, scale):
            add_target(tx, by, bw, bh, "champion", 48)
        else:
            add_target(tx, by, bw, bh, "minion", 28)

    # Priority: champions (0.60) > minions (1.0) > turrets (1.25, so we hit turret cleanly once minions clear)
    weight = {"champion": 0.60, "minion": 1.0, "turret": 1.25}
    targets.sort(key=lambda t: t.distance_sq * weight.get(t.kind, 1.0))
    return targets, tower_visible


def count_ally_minions(
    frame_bgr: np.ndarray, minimap_scale: float = 1.5
) -> int:
    """Count allied blue/cyan minion health-bar contours on screen (immune to Winter Rift snow & HUD)."""
    h, w = frame_bgr.shape[:2]
    if w < 300 or h < 200:
        return 0
    y_offset = int(h * 0.05)
    hsv = cv2.cvtColor(frame_bgr[y_offset:int(h * 0.80)], cv2.COLOR_BGR2HSV)
    return _count_allies(hsv, y_offset, w, h, minimap_scale)


def _count_allies(
    hsv: np.ndarray, y_offset: int, w: int, h: int, minimap_scale: float
) -> int:
    scale = w / 1280.0
    # Allied minion bars are crisp cyan/light-blue horizontal strips
    mask = cv2.inRange(hsv, np.array([92, 130, 145]), np.array([116, 255, 255]))
    _mask_out_hud(mask, y_offset, w, h, minimap_scale)
    kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (5, 2))
    closed = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, kernel)
    contours, _ = cv2.findContours(closed, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)

    min_w = max(12, int(14 * scale))
    max_w = int(80 * scale)
    min_h = max(2, int(2.5 * scale))
    max_h = int(10 * scale)

    minion_bars = 0
    for cnt in contours:
        bx, by, bw, bh = cv2.boundingRect(cnt)
        if bw < min_w or bw > max_w or bh < min_h or bh > max_h:
            continue
        if (bw / float(max(1, bh))) < 2.2:
            continue
        if (cv2.contourArea(cnt) / float(bw * bh)) < 0.42:
            continue
        # Exclude own champion's central mana/health area
        cx_rel = (bx + bw * 0.5) / float(w)
        cy_rel = (by + y_offset + bh * 0.5) / float(h)
        if 0.40 <= cx_rel <= 0.60 and 0.30 <= cy_rel <= 0.58:
            continue
        minion_bars += 1
    return minion_bars


def detect_ally_minions_present(
    frame_bgr: np.ndarray, minimap_scale: float = 1.5
) -> bool:
    """Check if >= 2 allied blue/cyan minion health-bar contours are visible (ignores HUD & own mana)."""
    return count_ally_minions(frame_bgr, minimap_scale) >= 2


def detect_enemy_tower_visible(
    frame_bgr: np.ndarray, minimap_scale: float = 1.5
) -> bool:
    """Return True if an enemy turret health bar (full or damaged) is visible on screen."""
    h, w = frame_bgr.shape[:2]
    if w < 300 or h < 200:
        return False
    hsv, offset = _lane_hsv(frame_bgr)
    return _enemy_bars(hsv, offset, w, h, minimap_scale)[1]


def detect_enemy_tower_danger(
    frame_bgr: np.ndarray, allies_near: bool, minimap_scale: float = 1.5
) -> bool:
    """Return True if an enemy turret health bar is visible on screen without allied minions."""
    if allies_near:
        return False
    return detect_enemy_tower_visible(frame_bgr, minimap_scale)


def is_own_champion_centered(frame_bgr: np.ndarray) -> bool:
    """Detect own bright-green (classic) or yellow-gold (colorblind) champion bar near center."""
    h, w = frame_bgr.shape[:2]
    if w < 300 or h < 200:
        return True
    scale = w / 1280.0
    x1, x2 = int(w * 0.28), int(w * 0.72)
    y1, y2 = int(h * 0.22), int(h * 0.68)
    roi = frame_bgr[y1:y2, x1:x2]
    hsv = cv2.cvtColor(roi, cv2.COLOR_BGR2HSV)
    # Classic bright green (H: 38..86) OR colorblind yellow-gold (H: 18..37, stricter width to avoid shop gold icons)
    green = cv2.inRange(hsv, np.array([38, 120, 125]), np.array([86, 255, 255]))
    yellow = cv2.inRange(hsv, np.array([18, 130, 140]), np.array([37, 255, 255]))
    kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (7, 2))
    for sub_mask, min_w_px in ((green, int(14 * scale)), (yellow, int(22 * scale))):
        closed = cv2.morphologyEx(sub_mask, cv2.MORPH_CLOSE, kernel)
        contours, _ = cv2.findContours(closed, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        for cnt in contours:
            _, _, bw, bh = cv2.boundingRect(cnt)
            if bw >= min_w_px and int(4 * scale) <= bh <= int(14 * scale):
                fill = cv2.contourArea(cnt) / float(max(1, bw * bh))
                if (bw / float(max(1, bh))) >= 1.8 and fill >= 0.58:
                    return True
    return False


def detect_combat_skill_targets(
    frame_bgr: np.ndarray, minimap_scale: float = 1.5
) -> list[Target]:
    """Strict central-screen enemy target detector used ONLY to gate & aim combat skills.

    Excludes outer borders, HUD, chat, killfeed, and minimap so spells are NEVER wasted
    when no real enemy champion or minion wave is on screen.
    """
    h, w = frame_bgr.shape[:2]
    if w < 300 or h < 200 or is_shop_open(frame_bgr):
        return []
    return _central_targets(detect_enemy_targets(frame_bgr, minimap_scale), w, h)


def _central_targets(targets: list[Target] | tuple[Target, ...], w: int, h: int) -> list[Target]:
    x_min, x_max = int(w * 0.14), int(w * 0.86)
    y_min_unit, y_min_turret, y_max = int(h * 0.12), int(h * 0.05), int(h * 0.74)
    return [
        t
        for t in targets
        if x_min <= t.x <= x_max
        and (y_min_turret if t.kind == "turret" else y_min_unit) <= t.y <= y_max
    ]


def detect_shop_bounds(frame_bgr: np.ndarray) -> Optional[tuple[int, int]]:
    """Pixel-accurate shop bounds (shop_left, shop_right) using vertical gold frame + dark interior.

    Never gated by is_own_champion_centered() because gold item icons inside the shop can match yellow bars.
    """
    h, w = frame_bgr.shape[:2]
    if w < 300 or h < 200:
        return None

    # The main shop window has crisp vertical bronze/gold borders running y=10..85% on left & right.
    strip = frame_bgr[int(h * 0.10):int(h * 0.85)]
    # Saturating uint8 subtraction preserves the original positive difference tests.
    gold = cv2.inRange(strip, (0, 58, 68), (92, 255, 255))
    b, g, r = cv2.split(strip)
    cv2.bitwise_and(gold, cv2.compare(cv2.subtract(r, b), 14, cv2.CMP_GE), dst=gold)
    cv2.bitwise_and(gold, cv2.compare(cv2.subtract(g, b), 8, cv2.CMP_GE), dst=gold)
    col_gold = cv2.reduce(gold, 0, cv2.REDUCE_SUM, dtype=cv2.CV_32S)[0] / (255 * len(strip))

    panel_w = int(w * 0.75)
    tol = int(w * 0.045)
    best_pair: Optional[tuple[int, int]] = None
    best_score = 0.0
    xs_r = np.where(col_gold >= 0.30)[0]
    for xr in xs_r:
        if xr < int(w * 0.65):
            continue
        l_lo = max(0, int(xr) - panel_w - tol)
        l_hi = min(w - 1, int(xr) - panel_w + tol)
        if l_hi <= l_lo:
            continue
        sub = col_gold[l_lo : l_hi + 1]
        best_l_rel = int(np.argmax(sub))
        if sub[best_l_rel] < 0.25:
            continue
        xl = l_lo + best_l_rel
        score = float(col_gold[xr] + sub[best_l_rel])
        if score > best_score:
            best_score = score
            best_pair = (int(xl), int(xr))

    if best_pair is None:
        # Fallback when the shop panel is dragged slightly past the right screen edge
        xl_lo = int(w * 0.08)
        xl_hi = int(w * 0.38)
        sub_l = col_gold[xl_lo : xl_hi + 1]
        if sub_l.size > 0:
            rel_l = int(np.argmax(sub_l))
            xl_cand = xl_lo + rel_l
            if sub_l[rel_l] >= 0.45 and xl_cand + panel_w >= int(w * 0.96):
                best_pair = (xl_cand, min(w - 1, xl_cand + panel_w))

    if best_pair is None:
        return None

    sl, sr = best_pair
    span = sr - sl
    top = frame_bgr[int(h * 0.03) : int(h * 0.09), sl:sr]
    body = frame_bgr[int(h * 0.22) : int(h * 0.72), sl + int(span * 0.05) : sl + int(span * 0.55)]
    bot = frame_bgr[int(h * 0.75) : int(h * 0.82), sl + int(span * 0.10) : sl + int(span * 0.60)]
    if top.size == 0 or body.size == 0 or bot.size == 0 or float(top.mean()) < 4.0:
        return None
    top_dark = float(np.count_nonzero((top[:, :, 0] < 65) & (top[:, :, 1] < 55) & (top[:, :, 2] < 42))) / float(top.shape[0] * top.shape[1])
    body_dark = float(np.count_nonzero((body[:, :, 0] < 65) & (body[:, :, 1] < 55) & (body[:, :, 2] < 42))) / float(body.shape[0] * body.shape[1])
    bot_dark = float(np.count_nonzero((bot[:, :, 0] < 65) & (bot[:, :, 1] < 55) & (bot[:, :, 2] < 42))) / float(bot.shape[0] * bot.shape[1])
    if top_dark < 0.65 or body_dark < 0.50 or bot_dark < 0.65:
        return None
    return sl, sr


def is_shop_open(frame_bgr: np.ndarray) -> bool:
    """Return True if the LoL item shop overlay is open at any horizontal position/size."""
    return detect_shop_bounds(frame_bgr) is not None


class FrameChecks:
    """Evaluate overlay prerequisites at most once for this specific capture."""

    def __init__(self, frame: np.ndarray) -> None:
        self.frame = frame

    @cached_property
    def shop_open(self) -> bool:
        return is_shop_open(self.frame)

    @cached_property
    def centered(self) -> bool:
        return is_own_champion_centered(self.frame)

    @cached_property
    def esc_open(self) -> bool:
        return not self.shop_open and not self.centered and _esc_panel(self.frame)

    @cached_property
    def reconnect_visible(self) -> bool:
        return not self.shop_open and _reconnect_banner(self.frame)

    def popup_button(self, rect: Rect) -> Optional[tuple[int, int]]:
        if self.shop_open or self.centered or self.esc_open:
            return None
        return _popup_button(self.frame, rect)


def is_esc_menu_open(frame_bgr: np.ndarray) -> bool:
    return FrameChecks(frame_bgr).esc_open


def _esc_panel(frame_bgr: np.ndarray) -> bool:
    """Detect whether the centered LoL ESC '选项' (Options) dialog is open on screen.

    Calibrated on 296 real captures (V4.8): requires BOTH dark interior AND the centered
    gold/brass 3-sided frame (real ESC >= 0.99 vs dark death/fog screens <= 0.06).
    """
    h, w = frame_bgr.shape[:2]
    if w < 300 or h < 200:
        return False
    box = frame_bgr[int(h * 0.22) : int(h * 0.74), int(w * 0.32) : int(w * 0.68)]
    hdr = frame_bgr[int(h * 0.20) : int(h * 0.25), int(w * 0.30) : int(w * 0.69)]
    box_dark = (box[:, :, 0] < 55) & (box[:, :, 1] < 50) & (box[:, :, 2] < 42)
    hdr_dark = (hdr[:, :, 0] < 55) & (hdr[:, :, 1] < 50) & (hdr[:, :, 2] < 42)
    box_ratio = float(np.count_nonzero(box_dark)) / float(max(1, box_dark.size))
    hdr_ratio = float(np.count_nonzero(hdr_dark)) / float(max(1, hdr_dark.size))
    if not (float(box.mean()) >= 4.0 and box_ratio >= 0.65 and hdr_ratio >= 0.45):
        return False

    # Require crisp bronze/gold ESC dialog left, right & top borders (eliminates gray death/fog FPs)
    vstrip = frame_bgr[int(h * 0.22) : int(h * 0.76), :].astype(np.int16)
    vb, vg, vr = vstrip[:, :, 0], vstrip[:, :, 1], vstrip[:, :, 2]
    vgold = (vr >= 62) & (vg >= 54) & (vb <= 90) & ((vr - vb) >= 12) & ((vg - vb) >= 6)
    col_gold = vgold.mean(axis=0)
    l_gold = float(col_gold[int(w * 0.26) : int(w * 0.33)].max())
    r_gold = float(col_gold[int(w * 0.67) : int(w * 0.74)].max())
    if l_gold < 0.45 or r_gold < 0.45:
        return False

    hstrip = frame_bgr[int(h * 0.17) : int(h * 0.24), int(w * 0.30) : int(w * 0.70)].astype(np.int16)
    hb, hg, hr = hstrip[:, :, 0], hstrip[:, :, 1], hstrip[:, :, 2]
    hgold = (hr >= 62) & (hg >= 54) & (hb <= 90) & ((hr - hb) >= 12) & ((hg - hb) >= 6)
    t_gold = float(hgold.mean(axis=1).max())
    return t_gold >= 0.45


def is_reconnect_banner_visible(frame_bgr: np.ndarray) -> bool:
    return FrameChecks(frame_bgr).reconnect_visible


def _reconnect_banner(frame_bgr: np.ndarray) -> bool:
    """Detect the top-center 'Attempting to Reconnect' ('重新连接中，请稍候。') dark banner + cyan bar."""
    h, w = frame_bgr.shape[:2]
    if w < 300 or h < 200:
        return False
    box = frame_bgr[int(h * 0.07) : int(h * 0.15), int(w * 0.425) : int(w * 0.575)]
    bar = frame_bgr[int(h * 0.115) : int(h * 0.128), int(w * 0.435) : int(w * 0.565)]
    if box.size == 0 or bar.size == 0 or float(box.mean()) < 4.0:
        return False
    dark = (box[:, :, 0] < 52) & (box[:, :, 1] < 50) & (box[:, :, 2] < 42)
    if float(dark.mean()) < 0.72:
        return False
    hsv = cv2.cvtColor(bar, cv2.COLOR_BGR2HSV)
    cyan = cv2.inRange(hsv, np.array([78, 80, 90]), np.array([105, 255, 255]))
    cyan_ratio = float(np.count_nonzero(cyan)) / float(max(1, cyan.size))
    return 0.06 <= cyan_ratio <= 0.65


def esc_menu_close_button(rect: Rect) -> tuple[int, int]:
    """Exact screen coordinate for the Options dialog top-right 'X' button (calibrated on 1280x720)."""
    return rect.rel(0.709, 0.208)


def detect_blocking_popup_button(
    frame_bgr: np.ndarray, rect: Rect
) -> Optional[tuple[int, int]]:
    return FrameChecks(frame_bgr).popup_button(rect)


def _popup_button(frame_bgr: np.ndarray, rect: Rect) -> Optional[tuple[int, int]]:
    """Detect a centered LeaverBuster / AFK / system confirmation modal dialog button.

    Strictly requires own champion NOT centered, NOT shop, NOT ESC menu, uniform dark modal
    box with brighter surrounding battlefield AND a distinct gold-rimmed confirm button.
    """
    h, w = frame_bgr.shape[:2]
    if w < 300 or h < 200:
        return None
    hsv = cv2.cvtColor(frame_bgr, cv2.COLOR_BGR2HSV)
    box = hsv[int(h * 0.36) : int(h * 0.60), int(w * 0.36) : int(w * 0.64)]
    left_bg = hsv[int(h * 0.25) : int(h * 0.65), int(w * 0.08) : int(w * 0.24)]
    right_bg = hsv[int(h * 0.25) : int(h * 0.65), int(w * 0.76) : int(w * 0.90)]
    box_v = float(np.mean(box[:, :, 2]))
    box_s = float(np.mean(box[:, :, 1]))
    box_std = float(np.std(box[:, :, 2]))
    bg_v = 0.5 * (float(np.mean(left_bg[:, :, 2])) + float(np.mean(right_bg[:, :, 2])))
    if not (10.0 <= box_v <= 42.0 and box_s < 65.0 and box_std < 26.0 and bg_v >= box_v + 32.0):
        return None
    # Require a warm gold border on the confirm button strip (y=0.53..0.64, x=0.42..0.58)
    btn = hsv[int(h * 0.53) : int(h * 0.64), int(w * 0.42) : int(w * 0.58)]
    gold_px = np.count_nonzero(
        (btn[:, :, 0] >= 14) & (btn[:, :, 0] <= 32) & (btn[:, :, 1] >= 75) & (btn[:, :, 2] >= 115)
    )
    if gold_px >= max(18, int(btn.shape[0] * btn.shape[1] * 0.04)):
        return rect.rel(0.50, 0.585)
    return None


def _minimap_box(rect: Rect, minimap_scale: float = 1.5) -> tuple[int, int, int]:
    """Calibrated LoL minimap bounding square for any MinimapScale (0.0..2.0)."""
    scale_clamped = max(0.0, min(2.5, float(minimap_scale)))
    map_size = int(rect.height * (0.194 + 0.064 * scale_clamped))
    map_size = min(map_size, int(rect.width * 0.24))
    margin_r = int(rect.width * 0.007)
    margin_b = int(rect.height * 0.011)
    map_left = rect.right - margin_r - map_size
    map_top = rect.bottom - margin_b - map_size
    return map_left, map_top, map_size


def analyze_minimap_frontline(
    frame_bgr: np.ndarray, rect: Rect, team: str, lane: str, minimap_scale: float = 1.5
) -> Optional[float]:
    """Estimate allied minion frontline strictly within the active lane corridor (0.36..0.84)."""
    h, w = frame_bgr.shape[:2]
    map_left, map_top, map_size = _minimap_box(rect, minimap_scale)
    rel_x = max(0, map_left - rect.left)
    rel_y = max(0, map_top - rect.top)
    if rel_x + map_size > w or rel_y + map_size > h or map_size < 40:
        return None

    mm = frame_bgr[rel_y : rel_y + map_size, rel_x : rel_x + map_size]
    hsv = cv2.cvtColor(mm, cv2.COLOR_BGR2HSV)
    blue_mask = cv2.inRange(hsv, np.array([95, 140, 140]), np.array([125, 255, 255]))
    ys, xs = np.nonzero(blue_mask)
    if len(xs) < 10:
        return None

    nx = xs.astype(np.float32) / float(map_size)
    ny = ys.astype(np.float32) / float(map_size)

    # Filter strictly to the chosen lane corridor so teammates in other lanes never inflate progress
    if lane == "top":
        in_lane = (nx <= 0.24) | (ny <= 0.24)
    elif lane == "bot":
        in_lane = (nx >= 0.76) | (ny >= 0.76)
    else:  # mid diagonal: nx + ny ≈ 1.0
        in_lane = np.abs((nx + ny) - 1.0) <= 0.13

    nx = nx[in_lane]
    ny = ny[in_lane]
    if nx.size < 8:
        return None

    if team.upper() == "CHAOS":
        prog = ((1.0 - nx) + ny) * 0.5
    else:
        prog = (nx + (1.0 - ny)) * 0.5

    # Ignore own fountain / inhibitor / Tier-2 static blue structures (< 0.36)
    active_prog = prog[prog >= 0.36]
    if active_prog.size < 6:
        return None

    front = float(np.percentile(active_prog, 80))
    return max(0.36, min(0.955, front))


def detect_minimap_gank_danger(frame_bgr: np.ndarray, rect: Rect) -> bool:
    """Deprecated minimap-wide red check (static enemy turrets caused false positives).
    Real danger is now handled via on-screen champion count + live HP-drop burst detection.
    """
    return False


def lane_point_on_minimap(team: str, lane: str, progress: float) -> tuple[float, float]:
    """Return normalized (nx, ny) in [0..1] along the chosen lane centerline.

    Progress <= 0.90 follows the standard outer lane waypoints; progress in (0.90, 0.98]
    interpolates directly onto the enemy Nexus safe center (staying clear of fountain laser).
    """
    raw_p = max(0.06, min(0.98, progress))
    p = min(0.90, raw_p)
    if lane == "top":
        pts = [(0.11, 0.88), (0.12, 0.16), (0.86, 0.13)]
    elif lane == "bot":
        pts = [(0.11, 0.88), (0.86, 0.87), (0.88, 0.15)]
    else:  # mid
        pts = [(0.11, 0.88), (0.50, 0.50), (0.88, 0.13)]

    is_chaos = team.upper() == "CHAOS"
    if is_chaos:
        pts = list(reversed(pts))

    if p <= 0.5:
        t = p / 0.5
        mx = pts[0][0] + (pts[1][0] - pts[0][0]) * t
        my = pts[0][1] + (pts[1][1] - pts[0][1]) * t
    else:
        t = (p - 0.5) / 0.5
        mx = pts[1][0] + (pts[2][0] - pts[1][0]) * t
        my = pts[1][1] + (pts[2][1] - pts[1][1]) * t

    if raw_p > 0.90:
        nexus_x, nexus_y = (0.152, 0.848) if is_chaos else (0.848, 0.152)
        u = min(1.0, (raw_p - 0.90) / 0.075)
        mx = mx + (nexus_x - mx) * u
        my = my + (nexus_y - my) * u
    return mx, my


def detect_own_minimap_pos(
    frame_bgr: np.ndarray, rect: Rect, minimap_scale: float = 1.5
) -> Optional[tuple[float, float]]:
    """Locate own champion normalized (mx, my) on the minimap via the white camera viewport box."""
    h, w = frame_bgr.shape[:2]
    map_left, map_top, map_size = _minimap_box(rect, minimap_scale)
    rel_x = max(0, map_left - rect.left)
    rel_y = max(0, map_top - rect.top)
    if rel_x + map_size > w or rel_y + map_size > h or map_size < 40:
        return None

    mm = frame_bgr[rel_y : rel_y + map_size, rel_x : rel_x + map_size]
    white = (mm[:, :, 0] >= 215) & (mm[:, :, 1] >= 215) & (mm[:, :, 2] >= 215)
    mask = white.astype(np.uint8) * 255
    border = max(4, int(map_size * 0.025))
    mask[:border, :] = 0
    mask[-border:, :] = 0
    mask[:, :border] = 0
    mask[:, -border:] = 0

    contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    best: Optional[tuple[float, float]] = None
    best_area = 0
    min_bw, max_bw = int(map_size * 0.14), int(map_size * 0.40)
    min_bh, max_bh = int(map_size * 0.09), int(map_size * 0.28)
    for cnt in contours:
        bx, by, bw, bh = cv2.boundingRect(cnt)
        if not (min_bw <= bw <= max_bw and min_bh <= bh <= max_bh):
            continue
        asp = bw / float(max(1, bh))
        if not (1.15 <= asp <= 2.40):
            continue
        area = bw * bh
        if area > best_area:
            best_area = area
            best = ((bx + bw * 0.5) / float(map_size), (by + bh * 0.5) / float(map_size))
    return best


def analyze_own_lane_state(
    mx: float, my: float, team: str, lane: str
) -> tuple[float, float]:
    """Return (lane_progress 0..1, perpendicular_lane_deviation 0..1) from minimap (mx, my)."""
    if team.upper() == "CHAOS":
        prog = ((1.0 - mx) + my) * 0.5
    else:
        prog = (mx + (1.0 - my)) * 0.5
    prog = max(0.0, min(1.0, prog))

    if lane == "top":
        # Top lane runs near left edge (mx~0.12) or top edge (my~0.14)
        dev = min(abs(mx - 0.12), abs(my - 0.14))
    elif lane == "bot":
        # Bot lane runs near bottom edge (my~0.87) or right edge (mx~0.87)
        dev = min(abs(1.0 - mx - 0.13), abs(1.0 - my - 0.13))
    else:  # mid diagonal: mx + my ≈ 1.0
        dev = abs((mx + my) - 1.0)
    return prog, dev


def gps_screen_step(
    rect: Rect,
    mx: float,
    my: float,
    team: str,
    lane: str,
    target_prog: float,
    minimap_scale: float = 1.5,
    cautious: bool = False,
) -> tuple[int, int]:
    """Compute a self-correcting main-screen walk point from current GPS (mx, my) toward lane centerline."""
    tmx, tmy = lane_point_on_minimap(team, lane, target_prog)
    vx = tmx - mx
    vy = tmy - my
    norm = float(np.hypot(vx, vy))
    if norm < 1e-4:
        return screen_lane_step(rect, team, lane, retreat=False, cautious=cautious)
    ux, uy = vx / norm, vy / norm
    # Aspect-corrected radius on 16:9 screen so 45-deg minimap diagonal maps cleanly to isometric lane
    rad_x = 0.14 if cautious else 0.18
    rad_y = 0.22 if cautious else 0.28
    rx = max(0.18, min(0.76, 0.50 + ux * rad_x))
    ry = max(0.18, min(0.74, 0.48 + uy * rad_y))
    px, py = rect.rel(rx, ry)
    if is_in_minimap_or_hud(px - rect.left, py - rect.top, rect.width, rect.height, minimap_scale):
        return screen_lane_step(rect, team, lane, retreat=False, cautious=cautious)
    return px, py


def minimap_waypoint(
    rect: Rect, team: str, lane: str, progress: float, minimap_scale: float = 1.5
) -> tuple[int, int]:
    """Compute a screen point on the bottom-right minimap along the chosen lane."""
    map_left, map_top, map_size = _minimap_box(rect, minimap_scale)
    mx, my = lane_point_on_minimap(team, lane, progress)
    return int(map_left + mx * map_size), int(map_top + my * map_size)


def screen_lane_step(
    rect: Rect, team: str, lane: str, retreat: bool = False, cautious: bool = False
) -> tuple[int, int]:
    """Return a safe on-screen click coordinate along the lane direction (true 16:9 isometric angle)."""
    is_red = team.upper() == "CHAOS"
    # Base forward/retreat points stay strictly inside safe playfield and follow true 16:9 isometric angle
    if lane == "top":
        fx, fy = (0.38, 0.24) if not is_red else (0.62, 0.68)
        rx, ry = (0.30, 0.70) if not is_red else (0.70, 0.24)
    elif lane == "bot":
        fx, fy = (0.68, 0.56) if not is_red else (0.30, 0.36)
        rx, ry = (0.28, 0.66) if not is_red else (0.70, 0.28)
    else:  # mid (true 16:9 isometric diagonal: dx/w ≈ 0.135, dy/h ≈ -0.225 -> steeper than before!)
        if cautious:
            fx, fy = (0.595, 0.320) if not is_red else (0.405, 0.630)
        else:
            fx, fy = (0.635, 0.255) if not is_red else (0.365, 0.695)
        rx, ry = (0.355, 0.705) if not is_red else (0.645, 0.255)
    return rect.rel(rx, ry) if retreat else rect.rel(fx, fy)


def is_in_own_fountain(mx: float, my: float, team: str) -> bool:
    """Return True if minimap camera position (mx, my) is strictly inside own fountain shop radius.

    Calibrated on 42 real base-zone captures (V4.8): true fountain clamps camera center to
    (0.154..0.173, 0.906..0.918) for ORDER, while walked-out-of-shop Nexus steps reach mx >= 0.209.
    """
    if team.upper() == "CHAOS":
        return mx >= 0.815 and my <= 0.115
    return mx <= 0.185 and my >= 0.885


def smart_retreat_step(
    rect: Rect,
    mx: Optional[float],
    my: Optional[float],
    team: str,
    lane: str,
    minimap_scale: float = 1.5,
) -> tuple[int, int]:
    """Retreat cleanly along the real L-shaped lane toward own fountain (never into walls)."""
    if mx is not None and my is not None:
        prog, _ = analyze_own_lane_state(mx, my, team, lane)
        target_p = max(0.08, prog - 0.18)
        return gps_screen_step(rect, mx, my, team, lane, target_p, minimap_scale, cautious=False)
    return screen_lane_step(rect, team, lane, retreat=True)


def screen_kite_step(
    rect: Rect,
    enemy_x: int,
    enemy_y: int,
    mx: Optional[float],
    my: Optional[float],
    team: str,
    lane: str,
    minimap_scale: float = 1.5,
) -> tuple[int, int]:
    """2D screen-space orbwalk kite vector: steps away from enemy while staying aligned with lane retreat."""
    cx = rect.width * 0.50
    cy = rect.height * 0.47
    ax = cx - float(enemy_x)
    ay = cy - float(enemy_y)
    anorm = float(np.hypot(ax, ay))
    lane_rx, lane_ry = smart_retreat_step(rect, mx, my, team, lane, minimap_scale)
    lx = float(lane_rx - rect.left) - cx
    ly = float(lane_ry - rect.top) - cy
    lnorm = float(np.hypot(lx, ly))

    if anorm < 1e-3 and lnorm < 1e-3:
        return lane_rx, lane_ry
    ux_a, uy_a = (ax / anorm, ay / anorm) if anorm >= 1e-3 else (0.0, 0.0)
    ux_l, uy_l = (lx / lnorm, ly / lnorm) if lnorm >= 1e-3 else (ux_a, uy_a)
    # Blend 55% directly opposite enemy + 45% lane-retreat corridor so we never kite into brush/tower
    bx = 0.55 * ux_a + 0.45 * ux_l
    by = 0.55 * uy_a + 0.45 * uy_l
    bnorm = float(np.hypot(bx, by))
    if bnorm < 1e-3:
        return lane_rx, lane_ry
    bx /= bnorm
    by /= bnorm

    tx_rel = max(0.18, min(0.75, 0.50 + bx * 0.16))
    ty_rel = max(0.18, min(0.71, 0.47 + by * 0.22))
    px, py = rect.rel(tx_rel, ty_rel)
    if is_in_minimap_or_hud(px - rect.left, py - rect.top, rect.width, rect.height, minimap_scale):
        return lane_rx, lane_ry
    return px, py


def shop_recommended_tab(
    rect: Rect, bounds: Optional[tuple[int, int]] = None
) -> tuple[int, int]:
    """Dynamic '推荐' (Recommended) tab coordinate adapting to any shop horizontal offset."""
    if bounds:
        sl, sr = bounds
        return rect.left + sl + int((sr - sl) * 0.105), rect.top + int(rect.height * 0.065)
    return rect.rel(0.148, 0.065)


def shop_starter_slots(
    rect: Rect, bounds: Optional[tuple[int, int]] = None
) -> list[tuple[int, int]]:
    """Dynamic 2-card starter shop coordinates (verified on Coop & Practice Tool)."""
    if bounds:
        sl, sr = bounds
        sw = sr - sl
        y = rect.top + int(rect.height * 0.378)
        return [
            (rect.left + sl + int(sw * 0.206), y),
            (rect.left + sl + int(sw * 0.400), y),
        ]
    return [
        rect.rel(0.224, 0.378),
        rect.rel(0.370, 0.378),
    ]


def shop_recommended_slots(
    rect: Rect, bounds: Optional[tuple[int, int]] = None
) -> list[tuple[int, int]]:
    """Dynamic recommended card coordinates covering both 2-card and 3-card layouts."""
    if bounds:
        sl, sr = bounds
        sw = sr - sl
        y = rect.top + int(rect.height * 0.378)
        return [
            (rect.left + sl + int(sw * 0.206), y),
            (rect.left + sl + int(sw * 0.400), y),
            (rect.left + sl + int(sw * 0.145), y),
            (rect.left + sl + int(sw * 0.305), y),
            (rect.left + sl + int(sw * 0.465), y),
        ]
    return [
        rect.rel(0.224, 0.378),
        rect.rel(0.370, 0.378),
        rect.rel(0.178, 0.378),
        rect.rel(0.298, 0.378),
        rect.rel(0.418, 0.378),
    ]


def shop_boots_slots(
    rect: Rect, bounds: Optional[tuple[int, int]] = None
) -> list[tuple[int, int]]:
    """Starred Tier-2 recommended boots & basic boots in the left boots sidebar."""
    if bounds:
        sl, sr = bounds
        sw = sr - sl
        bx = max(rect.left + 12, rect.left + sl - int(sw * 0.042))
        return [
            (bx, rect.top + int(rect.height * 0.650)),  # Starred Tier-2 recommended boots (1100G)
            (bx, rect.top + int(rect.height * 0.562)),  # Basic Boots (300G)
        ]
    return [
        rect.rel(0.038, 0.650),
        rect.rel(0.038, 0.562),
    ]


def shop_component_slots(
    rect: Rect, bounds: Optional[tuple[int, int]] = None
) -> list[tuple[int, int]]:
    """Right-hand synthesis tree component slots shown after left-clicking a recommended card."""
    if bounds:
        sl, sr = bounds
        sw = sr - sl
        return [
            (rect.left + sl + int(sw * 0.645), rect.top + int(rect.height * 0.465)),
            (rect.left + sl + int(sw * 0.745), rect.top + int(rect.height * 0.465)),
            (rect.left + sl + int(sw * 0.845), rect.top + int(rect.height * 0.465)),
            (rect.left + sl + int(sw * 0.645), rect.top + int(rect.height * 0.555)),
            (rect.left + sl + int(sw * 0.745), rect.top + int(rect.height * 0.555)),
            (rect.left + sl + int(sw * 0.845), rect.top + int(rect.height * 0.555)),
        ]
    return [
        rect.rel(0.552, 0.465),
        rect.rel(0.628, 0.465),
        rect.rel(0.703, 0.465),
    ]


def shop_close_button(
    rect: Rect, bounds: Optional[tuple[int, int]] = None
) -> tuple[int, int]:
    """Pixel-exact shop top-right 'X' close button (verified on Coop & Practice Tool)."""
    if bounds:
        sl, sr = bounds
        return min(rect.right - 10, rect.left + sr - int((sr - sl) * 0.020)), rect.top + int(rect.height * 0.061)
    return rect.rel(0.805, 0.061)


def skill_levelup_button(rect: Rect, key: str) -> Optional[tuple[int, int]]:
    """Exact screen coordinate for the golden '^' skill level-up arrow above Q/W/E/R."""
    coords = {
        "Q": (0.394, 0.822),
        "W": (0.428, 0.822),
        "E": (0.463, 0.822),
        "R": (0.498, 0.822),
    }
    rel = coords.get(key.upper())
    return rect.rel(rel[0], rel[1]) if rel else None
