"""Regression checks: capture_game() captures a new engine frame with Slate throttling off (held until the last waiting
capture ends), two calls on one world are never made in the same frame, and a call costs no wait only when throttling
is already off and a frame has passed. No editor needed.

    python scripts/tests/capture_game_new_frame_regression.py [--json <report path>]

Loads Content/Python/vibeue.py against a stand-in `unreal` module that models the UE 5.9 order: a script resumes several
times within one engine loop; GFrameCounter goes up once per loop; the game viewport is drawn once per loop, except
while Slate throttles with Slate.bAllowThrottling on (EditorEngine.cpp), when the counter still goes up.
CaptureGameViewport completes at once and returns the last drawn image. The stand-in draws whenever it is not
throttled; it is no evidence that a real viewport redraws.
"""

import asyncio
import base64
import importlib.util
import json
import os
import shutil
import sys
import tempfile
import time
import types

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from capture_fixtures import Results, make_old, marker, png  # noqa: E402

VIBEUE_PY = os.path.normpath(os.path.join(HERE, "..", "..", "Content", "Python", "vibeue.py"))
CVAR = "Slate.bAllowThrottling"
R = Results()


class Engine(object):
    def __init__(self, throttled=False, allow_throttling=1, ticking=True):
        self.frame, self.drawn = 100, 100
        self.throttled, self.ticking = throttled, ticking
        self.base, self.temp = allow_throttling, {}     # the variable: its own value, and Temp settings by tag
        self.console = []
        self.capture_frames = []
        self.readable, self.readback = True, True      # the variable can be read / can be read after a SetCVar
        self.unset_failures = 0                        # how many UnsetCVarTag calls raise
        self.pinned = False                            # set at Console priority: a Temp SetCVar is ignored

    def allow_throttling(self):
        return list(self.temp.values())[-1] if self.temp else self.base

    async def run(self):
        while True:
            for _ in range(3):              # a script is resumed several times within one engine loop
                await asyncio.sleep(0)
            if self.ticking:
                self.frame += 1
                if not (self.throttled and self.allow_throttling()):
                    self.drawn = self.frame


ENGINE = Engine()


class SystemLibrary(object):
    @staticmethod
    def get_frame_count():
        return ENGINE.frame

    @staticmethod
    def get_console_variable_int_value(name):
        if not ENGINE.readable or (ENGINE.temp and not ENGINE.readback):
            raise RuntimeError("cannot read " + name)
        return ENGINE.allow_throttling()

    @staticmethod
    def get_console_variable_float_value(name):
        return float(ENGINE.allow_throttling())

    @staticmethod
    def execute_console_command(world, command):
        ENGINE.console.append(command)
        words = command.split()
        if words[0] == "SetCVar":
            if not ENGINE.pinned:
                ENGINE.temp[words[-1]] = int(words[2])
        elif words[0] == "UnsetCVarTag":
            if ENGINE.unset_failures:
                ENGINE.unset_failures -= 1
                raise RuntimeError("UnsetCVarTag failed")
            ENGINE.temp.pop("-tag=" + words[1], None)
        elif words[0] == CVAR:
            ENGINE.base = int(words[1])


class World(object):
    def __init__(self, client=0):
        self.client = client

    def get_path_name(self):
        return "/Game/UEDPIE_{}_Map.Map".format(self.client)


def load_vibeue():
    stand_in = types.ModuleType("unreal")
    stand_in.SystemLibrary = SystemLibrary
    stand_in.log = stand_in.log_warning = stand_in.log_error = lambda text: None
    real = sys.modules.get("unreal")
    sys.modules["unreal"] = stand_in
    try:
        spec = importlib.util.spec_from_file_location("vibeue_new_frame_under_test", VIBEUE_PY)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    finally:
        if real is None:
            del sys.modules["unreal"]
        else:
            sys.modules["unreal"] = real

    async def capture_tool(toolset, tool, args=None, unwrap=True):
        ENGINE.capture_frames.append(ENGINE.frame)
        data = png(8, 8, "drawn {}".format(ENGINE.drawn))
        return {"image": {"data": base64.b64encode(data).decode("ascii")}}

    module.exec_tool_await = capture_tool
    return module


async def with_engine(vibeue, engine, body):
    global ENGINE
    ENGINE = engine
    getattr(vibeue, "_LAST_CAPTURE_FRAME", {}).clear()      # each case is its own editor
    ticker = asyncio.ensure_future(engine.run())
    try:
        return await asyncio.wait_for(body(), 10.0)
    finally:
        ticker.cancel()


async def shot(vibeue, path, client=0):
    return marker(await vibeue.capture_game(path, max_res=8, world=World(client)))


async def burst(vibeue, folder, count):
    return [await shot(vibeue, os.path.join(folder, "{:02d}.png".format(i))) for i in range(count)]


async def outcome(vibeue, path, client=0):
    """The image's marker, or the RuntimeError's text."""
    try:
        return await shot(vibeue, path, client)
    except RuntimeError as exc:
        return "refused" if "could not be put back" in str(exc) else str(exc)


async def yields(count=20):
    for _ in range(count):
        await asyncio.sleep(0)


def cvar(engine):
    return (engine.base, engine.temp)


async def cases(vibeue, root):
    def path(*parts):
        return os.path.join(root, *parts)

    for label, engine_args in (("back-to-back", {}), ("while Slate throttles", {"throttled": True})):
        with R.case(label, "each call in a later frame", "every image differs",
                    "Slate.bAllowThrottling as before") as case:
            engine = Engine(**engine_args)
            images = await with_engine(vibeue, engine, lambda: burst(vibeue, path(label), 10))
            frames = engine.capture_frames
            case.check("each call in a later frame", True, all(a < b for a, b in zip(frames, frames[1:])))
            case.check("every image differs", 10, len(set(images)))
            case.check("Slate.bAllowThrottling as before", (1, {}), cvar(engine))

    with R.case("first call, throttling on", "waits for a new frame", "cvar as before") as case:
        engine = Engine(throttled=True)
        image = await with_engine(vibeue, engine, lambda: shot(vibeue, path("first-on", "a.png")))
        case.check("waits for a new frame", ("drawn 101", [101]), (image, engine.capture_frames))
        case.check("cvar as before", (1, {}), cvar(engine))

    with R.case("first call, throttling off", "no wait, no console command") as case:
        engine = Engine(allow_throttling=0)
        await with_engine(vibeue, engine, lambda: shot(vibeue, path("first-off", "a.png")))
        case.check("no wait, no console command", ([100], []), (engine.capture_frames, engine.console))

    async def stepped(engine, folder):
        images = []
        for i in range(3):
            images.append(await shot(vibeue, path(folder, "{}.png".format(i))))
            start = engine.frame
            while engine.frame < start + 3:
                await asyncio.sleep(0)
        return images

    with R.case("stepped, throttling on", "each call waits for a new frame", "cvar as before") as case:
        engine = Engine(throttled=True)
        images = await with_engine(vibeue, engine, lambda: stepped(engine, "stepped-on"))
        case.check("each call waits for a new frame",
                   (["drawn 101", "drawn 105", "drawn 109"], [101, 105, 109]), (images, engine.capture_frames))
        case.check("cvar as before", (1, {}), cvar(engine))

    with R.case("stepped, throttling off", "captured in the calling frame, no console command") as case:
        engine = Engine(throttled=True, allow_throttling=0)
        images = await with_engine(vibeue, engine, lambda: stepped(engine, "stepped-off"))
        case.check("captured in the calling frame, no console command",
                   (["drawn 100", "drawn 103", "drawn 106"], [100, 103, 106], []),
                   (images, engine.capture_frames, engine.console))

    with R.case("another capture's hold", "both wait for a new frame", "cvar as before") as case:
        engine = Engine(throttled=True, ticking=False)

        async def held():
            a = asyncio.ensure_future(shot(vibeue, path("held", "a.png"), 0))
            await yields()
            b = asyncio.ensure_future(shot(vibeue, path("held", "b.png"), 1))      # reads the override's 0
            await yields()
            engine.ticking = True
            return await asyncio.gather(a, b)

        images = await with_engine(vibeue, engine, held)
        case.check("both wait for a new frame", (["drawn 101", "drawn 101"], [101, 101]),
                   (images, engine.capture_frames))
        case.check("cvar as before", (1, {}), cvar(engine))

    with R.case("overlap on one world", "one capture per frame", "cvar as before") as case:
        engine = Engine(throttled=True)

        async def overlap():
            return await asyncio.gather(*[shot(vibeue, path("overlap", "{}.png".format(i))) for i in range(3)])

        await with_engine(vibeue, engine, overlap)
        case.check("one capture per frame", [101, 102, 103], engine.capture_frames)
        case.check("cvar as before", (1, {}), cvar(engine))

    with R.case("two client worlds, throttling off", "one shared frame, then each waits for itself") as case:
        engine = Engine(allow_throttling=0)

        async def alternate():
            for i, client in enumerate((0, 1, 0, 1)):
                await shot(vibeue, path("clients", "{}.png".format(i)), client)

        await with_engine(vibeue, engine, alternate)
        case.check("one shared frame, then each waits for itself", [100, 100, 101, 101], engine.capture_frames)

    for cancel_all in (False, True):
        label = "every waiter cancelled" if cancel_all else "A cancelled while B waits"
        names = ["both were waiting with throttling off", "A is cancelled"]
        names += (["no capture, cvar as before"] if cancel_all else
                  ["B still waits with throttling off", "B gets the new frame's image",
                   "cvar as before"])
        with R.case(label, *names) as case:
            engine = Engine(throttled=True, ticking=False)
            seen = {}

            async def two_waiters():
                a = asyncio.ensure_future(shot(vibeue, path(label, "a.png")))
                b = asyncio.ensure_future(shot(vibeue, path(label, "b.png")))
                await yields()
                seen["waiting"] = (a.done(), b.done(), engine.allow_throttling())
                a.cancel()
                if cancel_all:
                    b.cancel()
                await asyncio.gather(a, *([b] if cancel_all else []), return_exceptions=True)
                seen["a"] = a.cancelled()
                if not cancel_all:
                    await yields()
                    seen["b waits"] = (b.done(), engine.allow_throttling())
                    engine.ticking = True
                    seen["b"] = await b

            await with_engine(vibeue, engine, two_waiters)
            case.check("both were waiting with throttling off", (False, False, 0), seen["waiting"])
            case.check("A is cancelled", True, seen["a"])
            if cancel_all:
                case.check("no capture, cvar as before", ([], 1, {}),
                           (engine.capture_frames, engine.base, engine.temp))
            else:
                case.check("B still waits with throttling off", (False, 0), seen["b waits"])
                case.check("B gets the new frame's image", ("drawn 101", [101]),
                           (seen["b"], engine.capture_frames))
                case.check("cvar as before", (1, {}), cvar(engine))

    with R.case("throttling already off", "the console variable is left alone", "every image differs") as case:
        engine = Engine(throttled=True, allow_throttling=0)
        images = await with_engine(vibeue, engine, lambda: burst(vibeue, path("off"), 3))
        case.check("the console variable is left alone", [], engine.console)
        case.check("every image differs", 3, len(set(images)))

    async def refused(engine, target, meanwhile=None):
        """A capture that has to wait: the RuntimeError's text, or None."""
        make_old(target, "old hud")

        async def body():
            task = asyncio.ensure_future(shot(vibeue, target))
            if meanwhile:
                await yields()
                meanwhile()
            try:
                await task
            except RuntimeError as exc:
                return str(exc)

        return await with_engine(vibeue, engine, body)

    for label, timeout_s, engine_args, late, expected in (
            ("no frame comes", 0.2, {"ticking": False}, False, "no new frame"),
            ("the frame comes after the deadline", 0.05, {"ticking": False}, True, "no new frame"),
            ("unreadable console variable", 30.0, {}, False, "could not read"),
            ("setting it fails", 30.0, {}, False, "could not read it back")):
        names = ["RuntimeError, old PNG kept, no capture", "cvar as before"]
        with R.case(label, *names) as case:
            engine = Engine(**engine_args)
            engine.readable = label != "unreadable console variable"
            engine.readback = label != "setting it fails"
            target = path(label, "hud.png")
            vibeue._NEW_FRAME_TIMEOUT_S = timeout_s

            def hitch():
                time.sleep(0.2)             # the script is not resumed for longer than the deadline
                engine.frame += 1

            try:
                error = await refused(engine, target, hitch if late else None)
            finally:
                vibeue._NEW_FRAME_TIMEOUT_S = 30.0
            case.check(names[0], (True, "old hud", 0),
                       (expected in (error or ""), marker(target), len(engine.capture_frames)))
            case.check(names[1], (1, {}), cvar(engine))

    # A restore that fails must not leave throttling off unnoticed.
    with R.case("one failed unset", "captured, cvar as before") as case:
        engine = Engine(throttled=True)
        engine.unset_failures = 1
        image = await with_engine(vibeue, engine, lambda: outcome(vibeue, path("unset-once", "a.png")))
        case.check("captured, cvar as before", ("drawn 101", 1, {}), (image, engine.base, engine.temp))

    with R.case("one failed unset while cancelled", "still cancelled, cvar as before") as case:
        engine = Engine(throttled=True, ticking=False)
        engine.unset_failures = 1

        async def cancelled():
            task = asyncio.ensure_future(shot(vibeue, path("unset-cancel", "a.png")))
            await yields()
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            return task.cancelled()

        case.check("still cancelled, cvar as before", (True, 1, {}),
                   (await with_engine(vibeue, engine, cancelled), engine.base, engine.temp))

    with R.case("unset keeps failing", "refused while it fails, no capture", "recovers on the next call") as case:
        engine = Engine(throttled=True)
        engine.unset_failures = 1000

        async def persistent():
            first = [await outcome(vibeue, path("unset", "{}.png".format(i))) for i in range(2)]
            seen = (first, list(engine.capture_frames))
            engine.unset_failures = 0
            return seen, await outcome(vibeue, path("unset", "2.png"))

        seen, image = await with_engine(vibeue, engine, persistent)
        case.check("refused while it fails, no capture", (["refused", "refused"], []), seen)
        case.check("recovers on the next call", (True, 1, 1, {}),
                   (image.startswith("drawn"), len(engine.capture_frames), engine.base, engine.temp))

    for theirs in (None, 2):
        label = "console restore cannot read" + ("" if theirs is None else ", then someone sets it")
        with R.case(label, "refused while unreadable, no capture", "recovers on the next call") as case:
            engine = Engine(throttled=True, ticking=False)
            engine.pinned = True

            async def unreadable():
                task = asyncio.ensure_future(outcome(vibeue, path(label, "a.png")))
                await yields()
                engine.readable, engine.ticking = False, True
                first = [await task, await outcome(vibeue, path(label, "b.png"))]
                seen = (first, list(engine.capture_frames), engine.base)
                engine.readable = True
                if theirs is not None:
                    engine.base = theirs
                return seen, await outcome(vibeue, path(label, "c.png"))

            seen, image = await with_engine(vibeue, engine, unreadable)
            case.check("refused while unreadable, no capture", (["refused", "refused"], [], 0), seen)
            case.check("recovers on the next call", (True, 1 if theirs is None else theirs),
                       (image.startswith("drawn"), engine.base))

    with R.case("failed setting, failed rollback", "the setting error, then refused", "recovers on the next call") as case:
        engine = Engine(throttled=True)
        engine.readback, engine.unset_failures = False, 1000

        async def rollback():
            first = [await outcome(vibeue, path("rollback", "{}.png".format(i))) for i in range(2)]
            seen = ("could not read it back" in first[0], first[1], list(engine.capture_frames))
            engine.readback, engine.unset_failures = True, 0
            return seen, await outcome(vibeue, path("rollback", "2.png"))

        seen, image = await with_engine(vibeue, engine, rollback)
        case.check("the setting error, then refused", (True, "refused", []), seen)
        case.check("recovers on the next call", (True, 1, {}), (image.startswith("drawn"), engine.base, engine.temp))

    # A waiter that found throttling off must not stop a later one from turning it off again.
    with R.case("turned on again during another world's wait", "throttling off before the frame",
                "both get the new frame, then on again") as case:
        engine = Engine(throttled=True, allow_throttling=0, ticking=False)

        async def turned_on():
            await shot(vibeue, path("on-again", "first.png"), 0)
            a = asyncio.ensure_future(shot(vibeue, path("on-again", "a.png"), 0))
            await yields()
            engine.base = 1
            b = asyncio.ensure_future(shot(vibeue, path("on-again", "b.png"), 1))
            await yields()
            during = engine.allow_throttling()
            engine.ticking = True
            return during, await asyncio.gather(a, b)

        during, images = await with_engine(vibeue, engine, turned_on)
        case.check("throttling off before the frame", 0, during)
        case.check("both get the new frame, then on again", (["drawn 101", "drawn 101"], 1, {}),
                   (images, engine.base, engine.temp))


def main():
    root = tempfile.mkdtemp(prefix="vibeue-new-frame-")
    try:
        asyncio.run(cases(load_vibeue(), root))
    finally:
        shutil.rmtree(root, ignore_errors=True)
    if "--json" in sys.argv:
        with open(sys.argv[sys.argv.index("--json") + 1], "w", encoding="utf-8") as handle:
            json.dump(R.as_dict(), handle, indent=1)
    print("{} passed, {} failed, {} not run".format(len(R.passed), len(R.failed), len(R.not_run)))
    return 1 if R.failed or R.not_run else 0


if __name__ == "__main__":
    sys.exit(main())
