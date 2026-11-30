"""The picture a TC camera is asked for, as the app's VideoBitRateManager chooses it.

When the camera's own setting allows it (``settings.cam.videoAutoAdjust``), the app asks
the camera for settings chosen by its model and by the way its video came, once the
first keyframe arrives: modes 8 and 9 straight from the camera ("direct"), 10 and 11
through Tend's UDP relay, 0 over Tend's TLS channel. With the setting off it asks for
nothing, and the camera keeps the quality, frame rate and size it was set to.

During the stream, the cameras built into openers (Chicony models) are then moved one
quality step at a time: down when markedly fewer frames arrive than the camera says it
sends, up when markedly more do. The app leaves other TC models as they started.

Details that do not say whether the camera allows it (no ``cap.cam``, or no setting)
get the settings this integration has always asked for.

The integration's option chooses otherwise (``PICTURE_*``): adjust as above whatever
the camera's setting, ask for nothing, or always ask for those earlier settings.
Every request carries SAVE=0, so it lasts for the session alone; the camera's saved
settings, which the MyQ app also sees, stay as they were.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .models import nested

# What this integration asks for when the camera's details do not say.
FIXED_SETTINGS = "QTY=3+FPS=20+SIZE=0+SAVE=0"
# The option's choices: as the app, adjusting whatever the camera's own setting, the
# camera's own settings, or FIXED_SETTINGS always.
PICTURE_APP = "app"
PICTURE_ADJUST = "adjust"
PICTURE_CAMERA = "camera"
PICTURE_FIXED = "fixed"
PICTURE_CHOICES = (PICTURE_APP, PICTURE_ADJUST, PICTURE_CAMERA, PICTURE_FIXED)
DIRECT_MODES = frozenset({8, 9})
RELAY_MODES = frozenset({10, 11})
# Received frames are counted over this many seconds at a time; a quality step is
# considered after every second count, or every third when the video comes direct.
COUNT_SECONDS = 5
# How far the received frame rate may fall short of the camera's before anything changes,
# and how far it must miss, or exceed, it for a step down or up.
STEADY_SHORTFALL = 0.2
STEP_DOWN_SHORTFALL = 0.25
STEP_UP_EXCESS = 0.2
MAX_RESOLUTIONS = 16  # Listed sizes kept for diagnostics.

# Built-in opener cameras: the only TC family the app steps during the stream.
_STEPPED = frozenset(
    {"Chicony-MSC528-I", "Chicony-MSC528-II", "Chicony-SAV520-I", "Chicony-SAV520-II"}
)
# Cameras that keep 20 frames a second over every route, a step less quality off it.
_TWENTY_FPS = frozenset(
    {
        "Alpha-RTL8715AQD-I",
        "PMX-RTL8735BDM-I",
        "PMX-RTL8735BDM-II",
        "ATEK-RTL8735BM-AL4-III",
        "ATEK-RTL8735BM-AL4-IV",
        "ATEK-RTL8735BM-AL4-V",
        "ATEK-RTL8735BM-AL4-VI",
        "SPTEK-RTL8735BM-AL4-V",
        "USI-RTL8735BM-AL4-VI",
        "PMX-RTL8735BM-AL4-VII",
        "PMX-RTL8735BM-AL4-VIII",
        "PMX-RTL8735BM-AL4-IX",
    }
)
_KEYPADS = frozenset(
    {"GT-RTL8735BDM-II", "GT-RTL8735BDM-III", "USI-RTL8735BM-AL4-I", "USI-RTL8735BM-AL4-II"}
)
# Asked for nothing: the oldest model, and battery cameras.
_UNCHANGED = frozenset(
    {
        "Imogen-I",
        "PMX-SAV524MT7686-STM-I",
        "PMX-SAV524MT7686-STM-II",
        "PMX-SAV524MT7686-STM-III",
        "PMX-SAV524MT7686-STM-IV",
        "KDS-SAV524MT7686-CYPHS-I",
        "KDS-SAV524MT7686-CYPHS-II",
    }
)
_HD = frozenset(
    {
        "Imogen-A5",
        "Imogen-A51",
        "Imogen-X860-I",
        "Imogen-X860-IV",
        "Imogen-AIT8328-I",
        "Imogen-AIT8328-II",
        "Imogen-AIT8328-III",
        "Imogen-AIT8328-IV",
    }
)


def camera_model(details: Any) -> str | None:
    """The model from ``hw.platform`` ("<maker>:<model>"), as the app reads it."""
    platform = nested(details, "hw", "platform")
    if not isinstance(platform, str):
        return None
    parts = [part for part in platform.split(":") if part]
    model = parts[1].strip() if len(parts) == 2 else ""
    return model if 0 < len(model) <= 64 and model.isprintable() else None


def _number(value: Any) -> float | None:
    if type(value) in (int, float) and value == value and abs(value) < 1e6:
        return float(value)
    return None


def _resolutions(caps: dict) -> list[tuple[int, int, Any]]:
    """The camera's listed picture sizes, in its order: (width, height, id)."""
    listed = caps.get("resList")
    if not isinstance(listed, list):
        return []
    sizes = []
    for item in listed[:64]:
        width = item.get("w") if isinstance(item, dict) else None
        height = item.get("h") if isinstance(item, dict) else None
        if type(width) is int and type(height) is int and 0 < width < 10000 and 0 < height < 10000:
            sizes.append((width, height, item.get("id")))
        else:
            sizes.append((0, 0, None))  # Kept, so positions still match the camera's.
    return sizes


def _auto_adjust(details: Any) -> bool | None:
    """The camera's own setting; None when its details do not carry one."""
    if not isinstance(nested(details, "cap", "cam"), dict):
        return None
    value = nested(details, "settings", "cam", "videoAutoAdjust")
    return value if isinstance(value, bool) else None


def _plan(model: str | None, mode: int) -> tuple[int, float, int] | None:
    """(quality, frames a second, picture width) the app starts a model on, or None."""
    direct, relay = mode in DIRECT_MODES, mode in RELAY_MODES
    if model in _UNCHANGED:
        return None
    if model in _STEPPED:
        return 3, 20.0 if direct else 15.0, 1280
    if model in _TWENTY_FPS:
        return 3 if direct else 2, 20.0, 1280
    if model in _KEYPADS:
        return 1, 5.0, 1152
    if model == "Imogen-II":
        return 5, 20.0 if direct else 15.0, 320
    if model in _HD:
        return 2, 20.0 if direct else 15.0, 1280
    # Any other camera, as the app's high-definition default.
    if direct:
        return 2, 20.0, 1280
    return (2 if relay else 1), 12.0, 1280


def _bounded(value: float, low: Any, high: Any) -> float:
    low, high = _number(low), _number(high)
    if low is not None and high is not None and low <= high:
        return min(max(value, low), high)
    return value


def _fps_text(fps: float) -> str:
    return f"{fps:.0f}" if fps == int(fps) else f"{fps:.1f}"


@dataclass(slots=True)
class StartSettings:
    """What to ask the camera for once its video comes, and from what."""

    command: str | None  # modify-device's values; None asks for nothing.
    quality: int | None  # The quality asked for, which a step starts from.


def start_settings(details: Any, mode: int, picture: str = PICTURE_APP) -> StartSettings:
    """The modify-device values for a session's first video in ``mode``."""
    if picture == PICTURE_FIXED:
        return StartSettings(FIXED_SETTINGS, None)
    if picture == PICTURE_CAMERA:
        return StartSettings(None, None)
    if picture != PICTURE_ADJUST:
        allowed = _auto_adjust(details)
        if allowed is None:
            return StartSettings(FIXED_SETTINGS, None)
        if not allowed:
            return StartSettings(None, None)
    plan = _plan(camera_model(details), mode)
    if plan is None:
        return StartSettings(None, None)
    caps = nested(details, "cap", "cam")
    caps = caps if isinstance(caps, dict) else {}
    quality, fps, width = plan
    quality = int(_bounded(quality, caps.get("qualityMin"), caps.get("qualityMax")))
    fps = _bounded(fps, caps.get("fpsMin"), caps.get("fpsMax"))
    parts = [f"QTY={quality}", f"FPS={_fps_text(fps)}"]
    sizes = [size[0] for size in _resolutions(caps)]
    if width in sizes:
        parts.append(f"SIZE={sizes.index(width)}")
    parts.append("SAVE=0")
    return StartSettings("+".join(parts), quality)


class QualityStepper:
    """Steps a built-in opener camera's quality from the frames that arrive.

    ``frame`` counts each video record; ``tick`` runs every COUNT_SECONDS with the frame
    rate the camera says it sends, and gives the modify-device values for a step, if
    one is due.
    """

    def __init__(self, quality: int, minimum: int, maximum: int, mode: int) -> None:
        self.quality = quality
        self._minimum, self._maximum = minimum, maximum
        self._every = 3 if mode in DIRECT_MODES else 2
        self._ticks = 0
        self._frames = 0
        self.received_fps: float | None = None

    @classmethod
    def for_camera(cls, details: Any, start: StartSettings, mode: int) -> QualityStepper | None:
        """A stepper for a camera the app steps, started as it was asked to; else None."""
        if start.quality is None or camera_model(details) not in _STEPPED:
            return None
        caps = nested(details, "cap", "cam")
        low = caps.get("qualityMin") if isinstance(caps, dict) else None
        high = caps.get("qualityMax") if isinstance(caps, dict) else None
        if type(low) is not int or type(high) is not int or not 0 <= low <= high <= 10:
            return None
        return cls(start.quality, low, high, mode)

    def frame(self) -> None:
        self._frames += 1

    def tick(self, camera_fps: float | None) -> str | None:
        self._ticks += 1
        self.received_fps, self._frames = self._frames / COUNT_SECONDS, 0
        if self._ticks % self._every or not camera_fps or camera_fps <= 0:
            return None
        shortfall = (camera_fps - self.received_fps) / camera_fps
        if 0 <= shortfall <= STEADY_SHORTFALL:
            return None
        if shortfall >= STEP_DOWN_SHORTFALL and self.quality > self._minimum:
            self.quality -= 1
        elif shortfall <= -STEP_UP_EXCESS and self.quality < self._maximum:
            self.quality += 1
        else:
            return None
        return f"QTY={self.quality}+SAVE=0"


def picture_size(details: Any, index: int | None) -> str | None:
    """The listed size at a frame header's size index, as "<width>x<height>"."""
    caps = nested(details, "cap", "cam")
    if index is None or not isinstance(caps, dict):
        return None
    sizes = _resolutions(caps)
    if not 0 <= index < len(sizes) or not sizes[index][0]:
        return None
    return f"{sizes[index][0]}x{sizes[index][1]}"


def video_capabilities(details: Any) -> dict[str, Any]:
    """The camera's listed video limits and its own settings, for diagnostics."""
    caps = nested(details, "cap", "cam")
    settings = nested(details, "settings", "cam")
    caps = caps if isinstance(caps, dict) else {}
    settings = settings if isinstance(settings, dict) else {}
    sizes = _resolutions(caps)
    current = settings.get("res")
    matched = [f"{w}x{h}" for w, h, ident in sizes if w and ident is not None and ident == current]

    def flag(value: Any) -> bool | None:
        return value if isinstance(value, bool) else None

    def pair(low: Any, high: Any) -> list[float] | None:
        low, high = _number(low), _number(high)
        return None if low is None or high is None else [low, high]

    return {
        "model": camera_model(details),
        "auto_adjust": flag(settings.get("videoAutoAdjust")),
        "auto_adjust_listed": flag(caps.get("videoAutoAdjust")),
        "resolutions": [f"{w}x{h}" if w else "invalid" for w, h, _ in sizes][:MAX_RESOLUTIONS],
        "quality_range": pair(caps.get("qualityMin"), caps.get("qualityMax")),
        "fps_range": pair(caps.get("fpsMin"), caps.get("fpsMax")),
        "quality": _number(settings.get("quality")),
        "fps": _number(settings.get("fps")),
        "resolution": matched[0] if matched else None,
    }
