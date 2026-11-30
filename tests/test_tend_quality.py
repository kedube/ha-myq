"""The picture a TC camera is asked for, and the quality steps during its stream."""

import pytest

from custom_components.myq.api.tend_quality import (
    COUNT_SECONDS,
    FIXED_SETTINGS,
    PICTURE_ADJUST,
    PICTURE_APP,
    PICTURE_CAMERA,
    PICTURE_CHOICES,
    PICTURE_FIXED,
    QualityStepper,
    StartSettings,
    camera_model,
    picture_size,
    start_settings,
    video_capabilities,
)

SIZES = [
    {"id": "r0", "w": 1920, "h": 1080, "descr": "1080p"},
    {"id": "r1", "w": 1280, "h": 720, "descr": "720p"},
    {"id": "r2", "w": 640, "h": 360, "descr": "360p"},
]


def details(model, *, auto=True, caps=None, **settings):
    cam_caps = {
        "resList": SIZES,
        "qualityMin": 1,
        "qualityMax": 5,
        "fpsMin": 5,
        "fpsMax": 20,
        "videoAutoAdjust": True,
        **(caps or {}),
    }
    return {
        "hw": {"platform": f"MyQ:{model}"},
        "cap": {"cam": cam_caps},
        "settings": {"cam": {"videoAutoAdjust": auto, **settings}},
    }


OPENER = "Chicony-SAV520-I"
FALCON = "Alpha-RTL8715AQD-I"


def test_the_model_is_the_platforms_second_part():
    assert camera_model({"hw": {"platform": "MyQ:Chicony-SAV520-I"}}) == OPENER
    assert camera_model({"hw": {"platform": "Chicony-SAV520-I"}}) is None
    assert camera_model({"hw": {"platform": 7}}) is None
    assert camera_model({}) is None


@pytest.mark.parametrize(
    "camera",
    [
        {},
        {"hw": {"platform": f"MyQ:{OPENER}"}},  # No cap.cam: the details say nothing.
        {"cap": {"cam": {}}, "settings": {"cam": {}}},  # No setting either way.
        {"cap": {"cam": {}}, "settings": {"cam": {"videoAutoAdjust": "yes"}}},
    ],
)
def test_details_that_do_not_say_keep_the_settings_always_asked_for(camera):
    assert start_settings(camera, 9) == StartSettings(FIXED_SETTINGS, None)
    assert FIXED_SETTINGS == "QTY=3+FPS=20+SIZE=0+SAVE=0"


def test_a_camera_set_not_to_adjust_is_asked_for_nothing():
    assert start_settings(details(OPENER, auto=False), 0) == StartSettings(None, None)


@pytest.mark.parametrize(
    "model,mode,expected",
    [
        # Built into an opener: 20 frames a second straight from the camera, 15 otherwise.
        (OPENER, 9, "QTY=3+FPS=20+SIZE=1+SAVE=0"),
        (OPENER, 10, "QTY=3+FPS=15+SIZE=1+SAVE=0"),
        (OPENER, 0, "QTY=3+FPS=15+SIZE=1+SAVE=0"),
        # Falcon and its family: 20 frames a second always, a step less quality off UDP.
        (FALCON, 9, "QTY=3+FPS=20+SIZE=1+SAVE=0"),
        (FALCON, 0, "QTY=2+FPS=20+SIZE=1+SAVE=0"),
        # Any other model, as the app's high-definition default.
        ("Unknown-Model", 8, "QTY=2+FPS=20+SIZE=1+SAVE=0"),
        ("Unknown-Model", 11, "QTY=2+FPS=12+SIZE=1+SAVE=0"),
        ("Unknown-Model", 0, "QTY=1+FPS=12+SIZE=1+SAVE=0"),
        ("Imogen-A5", 0, "QTY=2+FPS=15+SIZE=1+SAVE=0"),
        # A 320-wide picture is not listed, so no size is asked for.
        ("Imogen-II", 9, "QTY=5+FPS=20+SAVE=0"),
        ("GT-RTL8735BDM-II", 9, "QTY=1+FPS=5+SAVE=0"),
    ],
)
def test_each_model_starts_on_the_apps_picture_for_its_route(model, mode, expected):
    start = start_settings(details(model), mode)
    assert start.command == expected
    assert start.quality == int(expected.split("+")[0].removeprefix("QTY="))


@pytest.mark.parametrize("model", ["Imogen-I", "PMX-SAV524MT7686-STM-II"])
def test_models_the_app_leaves_alone_are_asked_for_nothing(model):
    assert start_settings(details(model), 9).command is None


def test_the_cameras_listed_limits_bound_what_it_is_asked_for():
    camera = details(OPENER, caps={"qualityMax": 2, "fpsMin": 18, "fpsMax": 25})
    assert start_settings(camera, 0).command == "QTY=2+FPS=18+SIZE=1+SAVE=0"
    fractional = details(OPENER, caps={"fpsMin": 1, "fpsMax": 7.5})
    assert start_settings(fractional, 9).command == "QTY=3+FPS=7.5+SIZE=1+SAVE=0"
    # Limits that are missing or make no sense bound nothing.
    loose = details(OPENER, caps={"qualityMin": None, "qualityMax": "5", "fpsMin": 30})
    assert start_settings(loose, 9).command == "QTY=3+FPS=20+SIZE=1+SAVE=0"


def stepper(mode=0, quality=3, low=1, high=5):
    camera = details(OPENER, caps={"qualityMin": low, "qualityMax": high})
    found = QualityStepper.for_camera(camera, StartSettings("x", quality), mode)
    assert found is not None
    return found


def run(found, frames_per_second, camera_fps=20.0):
    for _ in range(int(frames_per_second * COUNT_SECONDS)):
        found.frame()
    return found.tick(camera_fps)


def test_only_an_opener_camera_asked_for_its_start_is_stepped():
    asked = StartSettings("x", 3)
    assert QualityStepper.for_camera(details(FALCON), asked, 0) is None
    unasked = StartSettings(FIXED_SETTINGS, None)
    assert QualityStepper.for_camera(details(OPENER), unasked, 0) is None
    no_limits = details(OPENER, caps={"qualityMin": None})
    assert QualityStepper.for_camera(no_limits, asked, 0) is None


def test_a_relayed_stream_steps_down_when_a_quarter_of_its_frames_go_missing():
    found = stepper(mode=0)
    # Counted every 5 seconds; a step is considered every second count.
    assert run(found, 10) is None
    assert found.received_fps == 10
    assert run(found, 10) == "QTY=2+SAVE=0"
    assert run(found, 10) is None
    assert run(found, 10) == "QTY=1+SAVE=0"
    # At its lowest it stays there.
    assert run(found, 0) is None and run(found, 0) is None
    assert found.quality == 1


def test_small_shortfalls_change_nothing_and_a_surplus_steps_up():
    found = stepper(mode=10, quality=4)
    assert [run(found, 17) for _ in range(2)] == [None, None]  # 15% short: steady.
    assert [run(found, 16) for _ in range(2)] == [None, None]  # 20% short: steady.
    assert [run(found, 15.4) for _ in range(2)] == [None, None]  # 23% short: no step.
    assert [run(found, 24) for _ in range(2)] == [None, "QTY=5+SAVE=0"]
    assert [run(found, 24) for _ in range(2)] == [None, None]  # At its highest.


def test_a_direct_stream_is_considered_every_third_count():
    found = stepper(mode=9)
    assert [run(found, 0) for _ in range(3)] == [None, None, "QTY=2+SAVE=0"]


def test_no_step_without_the_cameras_own_frame_rate():
    found = stepper()
    assert [found.tick(None), found.tick(0)] == [None, None]
    assert found.quality == 3


def test_a_header_size_index_names_the_listed_picture():
    camera = details(OPENER)
    assert picture_size(camera, 1) == "1280x720"
    assert picture_size(camera, 3) is None and picture_size(camera, None) is None
    assert picture_size({}, 0) is None


def test_diagnostics_describe_the_cameras_video_without_identifiers():
    camera = details(OPENER, quality=3, fps=15, res="r1")
    camera["cap"]["cam"]["resList"] = [*SIZES, {"id": "bad", "w": "wide"}]
    assert video_capabilities(camera) == {
        "model": OPENER,
        "auto_adjust": True,
        "auto_adjust_listed": True,
        "resolutions": ["1920x1080", "1280x720", "640x360", "invalid"],
        "quality_range": [1.0, 5.0],
        "fps_range": [5.0, 20.0],
        "quality": 3.0,
        "fps": 15.0,
        "resolution": "1280x720",
    }
    assert video_capabilities({}) == {
        "model": None,
        "auto_adjust": None,
        "auto_adjust_listed": None,
        "resolutions": [],
        "quality_range": None,
        "fps_range": None,
        "quality": None,
        "fps": None,
        "resolution": None,
    }


def test_the_options_choice_overrides_the_cameras_own_setting():
    # Adjusting whatever the camera's setting: the app's choice, and its steps.
    off = details(OPENER, auto=False)
    adjusted = start_settings(off, 0, PICTURE_ADJUST)
    assert adjusted == StartSettings("QTY=3+FPS=15+SIZE=1+SAVE=0", 3)
    assert QualityStepper.for_camera(off, adjusted, 0) is not None
    # Without the camera's listed limits and sizes, the app's choice goes unbounded.
    bare = {"hw": {"platform": f"MyQ:{OPENER}"}}
    assert start_settings(bare, 9, PICTURE_ADJUST).command == "QTY=3+FPS=20+SAVE=0"
    # The camera's own settings: nothing is asked for, nothing is stepped.
    own = start_settings(details(OPENER), 0, PICTURE_CAMERA)
    assert own == StartSettings(None, None)
    # Earlier releases' settings, whatever the camera says, and no steps.
    fixed = start_settings(details(OPENER), 0, PICTURE_FIXED)
    assert fixed == StartSettings(FIXED_SETTINGS, None)
    assert QualityStepper.for_camera(details(OPENER), fixed, 0) is None
    # As the MyQ app, which is also what an unknown choice means.
    assert start_settings(off, 0, PICTURE_APP) == start_settings(off, 0, "unknown")
    assert PICTURE_CHOICES == ("app", "adjust", "camera", "fixed")
