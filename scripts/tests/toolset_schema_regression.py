"""Regression checks for how vibeue looks up a tool's schema: get_toolset_schema(), exec_tool(), exec_tool_await().

Each of them used to serialise and parse the schemas of every registered toolset (0.2-0.4 s per call); now they ask
the registry for the one toolset. The checks: no full read for a full toolset name, the same schema and results as from
the full read, and no stale answer when a toolset is registered, changed or removed.

Offline, against a stand-in registry (no editor):

    python scripts/tests/toolset_schema_regression.py

Live (a --commandlet is enough; run it with scripts/run_isolated_editor.py):

    import sys
    sys.path.insert(0, r"<VibeUE>/scripts/tests")
    import toolset_schema_regression as t
    await t.run()      # {"passed": [...], "failed": [...], "details": {...}}; writes nothing

run(module) checks another copy of vibeue.py, e.g. one loaded with importlib from a worktree.
"""

import asyncio
import contextlib
import json
import os
import statistics
import sys
import time
import types

HERE = os.path.dirname(os.path.abspath(__file__))
FAST_MS = 50.0       # a full read takes 200-400 ms in a project with the engine's toolsets


def _check(results, name, expected, actual):
    ok = expected == actual
    (results["passed"] if ok else results["failed"]).append(name)
    results["details"][name] = actual if ok else {"expected": expected, "actual": actual}
    return ok


class _CountFullReads(object):
    """Counts the reads of every toolset's schema while it is open."""

    def __init__(self, module):
        self.module, self.count = module, 0

    def __enter__(self):
        self.real = self.module._all_schema_entries

        def counted():
            self.count += 1
            return self.real()
        self.module._all_schema_entries = counted
        return self

    def __exit__(self, *exc_info):
        self.module._all_schema_entries = self.real


_ABSENT = object()


@contextlib.contextmanager
def _restored_module(name):
    """sys.modules[name] is afterwards the same object as before, or absent again, however the block ends."""
    before = sys.modules.get(name, _ABSENT)
    try:
        yield
    finally:
        if before is _ABSENT:
            sys.modules.pop(name, None)
        else:
            sys.modules[name] = before


def _raises_key_error(call):
    try:
        call()
    except KeyError:
        return True
    return False


# --- live ------------------------------------------------------------------------------------------

TOOLSET_SOURCE = '''
import unreal
import toolset_registry

@unreal.uclass()
class SchemaProbe(unreal.ToolsetDefinition):
    """Probe of toolset_schema_regression.py."""

    @toolset_registry.tool_call(mode=unreal.ToolAccessMode.READ)
    @staticmethod
    def echo({params}) -> str:
        """Returns its arguments.

        Args:
{docs}

        Returns:
            The arguments.
        """
        return str([{names}])
'''


def _define_probe(name, params):
    """(Re)define module `name` with a toolset whose tool takes `params` (int, no default)."""
    module = sys.modules.setdefault(name, types.ModuleType(name))
    source = TOOLSET_SOURCE.format(params=", ".join(p + ": int" for p in params), names=", ".join(params),
                                   docs="\n".join("            {}: A number.".format(p) for p in params))
    exec(compile(source, name + ".py", "exec"), module.__dict__)
    return module.SchemaProbe


def _probe_params(vibeue, toolset):
    schema = vibeue._find_tool_schema(vibeue.get_toolset_schema(toolset), "echo")
    return sorted((schema.get("inputSchema") or {}).get("properties") or {})


async def _probe_checks(vibeue, registry, results, before):
    """A Python toolset registered, removed and registered again with another parameter between calls."""
    module = "vibeue_schema_probe_{}".format(os.getpid())
    with contextlib.ExitStack() as restore:
        restore.enter_context(_restored_module(module))
        probe = _define_probe(module, ["a"])
        registry.register_toolset_class(probe)
        restore.callback(lambda: registry.unregister_toolset_class(probe))      # whichever class `probe` is by then
        added = sorted(set(vibeue.list_toolset_names()) - before)
        _check(results, "the probe toolset registered", 1, len(added))
        # A class from a module with no file is named PythonTypes.<class>_<hash>: put it where that name points, as a
        # toolset's real module would be, so the lookup asks for it alone.
        shown, _, class_name = added[0].rpartition(".")
        restore.enter_context(_restored_module(shown))
        sys.modules[shown] = types.SimpleNamespace(**{class_name: probe})
        with _CountFullReads(vibeue) as reads:
            _check(results, "a toolset registered since the last call is found", ["a"], _probe_params(vibeue, added[0]))
        _check(results, "and asked for alone", 0, reads.count)
        registry.unregister_toolset_class(probe)
        _check(results, "a toolset removed since the last call raises KeyError", True,
               _raises_key_error(lambda: vibeue.get_toolset_schema(added[0])))
        probe = _define_probe(module, ["a", "b"])
        registry.register_toolset_class(probe)
        setattr(sys.modules[shown], class_name, probe)
        with _CountFullReads(vibeue) as reads:
            _check(results, "a toolset registered again with another parameter shows it", ["a", "b"],
                   _probe_params(vibeue, added[0]))
        _check(results, "and asked for alone too", 0, reads.count)
        _check(results, "and is called with it", [1, 0],
               await vibeue.exec_tool_await(added[0], "echo", {"a": 1}))


async def run(vibeue=None):
    import unreal
    if vibeue is None:
        import vibeue
    results = {"passed": [], "failed": [], "details": {}}
    registry = unreal.ToolsetRegistry
    entries = vibeue._all_schema_entries()

    # Every registered toolset: the same schema as in the full read.
    slow, wrong = [], []
    for entry in entries:
        with _CountFullReads(vibeue) as reads:
            if vibeue.get_toolset_schema(entry["name"]) != entry:
                wrong.append(entry["name"])
        if reads.count:
            slow.append(entry["name"])
    _check(results, "every toolset: the schema equals the full read's", [], wrong)
    results["details"]["toolsets"] = len(entries)
    results["details"]["still read in full"] = slow
    _check(results, "C++ and Python toolsets are asked for alone", [],
           [n for n in ("ToolsetRegistry.AgentSkillToolset", "VibeUE.WorkflowService",
                        "editor_toolset.toolsets.python_scripting.PythonScriptingTools") if n in slow])

    # The same result as the raw call, and fast.
    toolset, tool = "VibeUE.WorkflowService", "GetEnvironment"
    raw = vibeue._decode_stable(registry.execute_tool(toolset, tool, "{}").get_value_as_json_string())
    _check(results, "exec_tool_await and exec_tool: the raw call's result", (True, True),
           (await vibeue.exec_tool_await(toolset, tool, unwrap=False) == raw,
            vibeue.exec_tool(toolset, tool, unwrap=False) == raw))
    times = {"alone": [], "full read": []}
    for _ in range(10):
        t0 = time.perf_counter()
        vibeue.get_toolset_schema(toolset)
        t1 = time.perf_counter()
        vibeue._all_schema_entries()
        times["alone"].append((t1 - t0) * 1000.0)
        times["full read"].append((time.perf_counter() - t1) * 1000.0)
    results["details"]["median ms"] = {k: round(statistics.median(v), 2) for k, v in times.items()}
    _check(results, "schema lookup under {:g} ms (median)".format(FAST_MS), True,
           statistics.median(times["alone"]) < FAST_MS)

    # Suffix names still resolve, unknown ones still raise.
    _check(results, "a name without its module still resolves", "VibeUE.WorkflowService",
           vibeue.get_toolset_schema("workflowservice")["name"])
    _check(results, "an unknown toolset raises KeyError", True,
           _raises_key_error(lambda: vibeue.get_toolset_schema("VibeUE.NoSuchService")))

    # Registered, changed and removed between calls.
    registry.unregister_toolset_class(unreal.WorkflowService)
    try:
        _check(results, "a C++ toolset removed since the last call raises KeyError", True,
               _raises_key_error(lambda: vibeue.get_toolset_schema(toolset)))
    finally:
        registry.register_toolset_class(unreal.WorkflowService)
    _check(results, "and is found once registered again", toolset, vibeue.get_toolset_schema(toolset)["name"])
    before, modules = set(vibeue.list_toolset_names()), dict(sys.modules)
    await _probe_checks(vibeue, registry, results, before)
    _check(results, "sys.modules has the same objects as before", [],
           [n for n in modules if sys.modules.get(n) is not modules[n]]
           + [n for n in sys.modules if n not in modules and (n == "PythonTypes" or "schema_probe" in n)])
    _check(results, "the registry is as it was", before, set(vibeue.list_toolset_names()))
    results["details"]["the registry is as it was"] = len(before)
    return results


# --- offline ---------------------------------------------------------------------------------------

class _Object(object):
    @classmethod
    def static_class(cls):
        return cls


class _Result(object):
    error, is_complete = "", True

    def __init__(self, value):
        self.value = value

    def get_value_as_json_string(self):
        return json.dumps({"returnValue": self.value})


class _Registry(object):
    """Named schemas, as ToolsetRegistry holds them; the class call answers for the name, whatever the class object."""

    def __init__(self):
        self.schemas, self.full_reads = {}, 0
        self.replies = {}        # what the class call answers instead, by toolset name

    def set(self, name, *params):
        self.schemas[name] = {"name": name, "tools": [{"name": name + ".Echo", "inputSchema": {
            "properties": {p: {"type": "array", "default": []} for p in params}, "required": []}}]}

    def is_toolset_registered(self, name):
        return name.lower() in (n.lower() for n in self.schemas)

    def get_toolset_json_schema(self, cls):
        if cls.toolset in self.replies:
            return self.replies[cls.toolset]
        return json.dumps(self.schemas[cls.toolset]) if cls.toolset in self.schemas else ""

    def get_all_toolset_json_schemas(self):
        self.full_reads += 1
        return json.dumps(list(self.schemas.values()))

    def execute_tool(self, toolset, tool, arguments):
        return _Result([toolset, tool, json.loads(arguments)])


def _load_offline(registry, classes):
    import importlib.util
    from unittest import mock
    fake = mock.MagicMock(name="unreal")
    fake.ToolsetRegistry, fake.Object = registry, _Object
    fake.find_object = lambda outer, path: classes.get(path)
    path = os.path.join(HERE, "..", "..", "Content", "Python", "vibeue.py")
    spec = importlib.util.spec_from_file_location("vibeue_offline", path)
    module = importlib.util.module_from_spec(spec)
    real = sys.modules.get("unreal")
    sys.modules["unreal"] = fake
    try:
        spec.loader.exec_module(module)
    finally:
        if real is None:
            del sys.modules["unreal"]
        else:
            sys.modules["unreal"] = real
    return module


def _module_restore_checks(results):
    """The live probe's clean-up: the same module objects back, or absent again, also after an exception."""
    name = "vibeue_restore_probe"
    for label, before in (("an existing entry", types.ModuleType(name)), ("an absent entry", _ABSENT)):
        for raises in (False, True):
            if before is not _ABSENT:
                sys.modules[name] = before
            try:
                with _restored_module(name):
                    sys.modules[name] = types.SimpleNamespace()
                    if raises:
                        raise RuntimeError("probe")
            except RuntimeError:
                pass
            _check(results, "sys.modules restored: {}{}".format(label, ", after an exception" if raises else ""), True,
                   sys.modules.pop(name, _ABSENT) is before)

    # _probe_checks() itself, failing after it replaced a PythonTypes that was there.
    names = []
    registry = types.SimpleNamespace(register_toolset_class=lambda cls: names.append("PythonTypes.SchemaProbe_1"),
                                     unregister_toolset_class=lambda cls: names.clear())
    broken = types.SimpleNamespace(list_toolset_names=lambda: list(names), _all_schema_entries=None,
                                   _find_tool_schema=None)
    replaced = []

    def fail(toolset):
        replaced.append(sys.modules["PythonTypes"] is not original)
        raise RuntimeError("probe")
    broken.get_toolset_schema = fail
    real_define, original = _define_probe, types.ModuleType("PythonTypes")
    globals()["_define_probe"] = lambda module, params: sys.modules.setdefault(module, types.ModuleType(module))
    try:
        with _restored_module("PythonTypes"):
            sys.modules["PythonTypes"] = original
            try:
                asyncio.run(_probe_checks(broken, registry, {"passed": [], "failed": [], "details": {}}, set()))
            except RuntimeError:
                pass
            got = (replaced, sys.modules["PythonTypes"] is original,
                   [n for n in sys.modules if n.startswith("vibeue_schema_probe_")], names)
    finally:
        globals()["_define_probe"] = real_define
    _check(results, "the live probe failing half-way: modules and registry as before", ([True], True, [], []), got)


def _reply_checks(results, registry, vibeue):
    """What the call for one class may answer; the full read stays valid throughout."""
    name = "Mod.CppTools"
    good = {"name": name, "version": "1", "description": "d", "tools": [
        {"name": name + ".Echo", "description": "e", "inputSchema": {
            "type": "object", "properties": {"x": {"type": "array", "default": []}}, "required": []}}]}
    registry.schemas[name] = good

    def ask(reply):
        registry.full_reads = 0
        registry.replies[name] = reply if isinstance(reply, str) else json.dumps(reply)
        try:
            return vibeue.get_toolset_schema(name), registry.full_reads
        except ValueError as exc:
            return "ValueError naming the toolset" if name in str(exc) else str(exc), registry.full_reads
        finally:
            del registry.replies[name]

    _check(results, "a valid reply: exactly that dict, as in the full read", ((good, 0), good),
           (ask(good), [e for e in vibeue._all_schema_entries() if e["name"] == name][0]))
    _check(results, "a valid reply with no visible tool: that dict", (dict(good, tools=[]), 0),
           ask(dict(good, tools=[])))
    for label, reply in (("broken JSON", "{bad"), ("a list", [good]), ("null", "null"), ("an empty object", {}),
                         ("no name", {"tools": good["tools"]}), ("only the name", {"name": name}),
                         ("tools not a list", dict(good, tools={})),
                         ("a tool that is a string", dict(good, tools=["Echo"])),
                         ("a tool without a name", dict(good, tools=[{"inputSchema": {}}]))):
        _check(results, "malformed reply, {}: ValueError, no full read".format(label),
               ("ValueError naming the toolset", 0), ask(reply))
    _check(results, "an empty reply: the full read", (good, 1), ask(""))
    _check(results, "a reply for another toolset's name: the full read", (good, 1), ask(dict(good, name="Mod.Other")))
    registry.replies[name] = "{bad"
    raised = []
    for call in (lambda: vibeue.exec_tool(name, "Echo"), lambda: asyncio.run(vibeue.exec_tool_await(name, "Echo")),
                 lambda: vibeue.exec_tool_async(name, "Echo")):
        try:
            call()
        except ValueError as exc:
            raised.append(name in str(exc))
    del registry.replies[name]
    _check(results, "exec_tool, exec_tool_await and exec_tool_async pass that ValueError on", [True] * 3, raised)


def offline():
    results = {"passed": [], "failed": [], "details": {}}
    _module_restore_checks(results)
    registry = _Registry()
    registry.set("Mod.CppTools", "x")
    registry.set("probe_pkg.tools.PyTools", "y")
    registry.set("Content.BP_Tools_C", "z")
    package = types.ModuleType("probe_pkg.tools")
    package.PyTools = type("PyTools", (_Object,), {"toolset": "probe_pkg.tools.PyTools"})
    classes = {"/Script/Mod.CppTools": type("CppTools", (_Object,), {"toolset": "Mod.CppTools"})}
    vibeue = _load_offline(registry, classes)
    sys.modules["probe_pkg.tools"] = package

    def call(toolset, args=None):
        registry.full_reads = 0
        return asyncio.run(vibeue.exec_tool_await(toolset, "Echo", args)), registry.full_reads

    try:
        _check(results, "C++ toolset: arguments filled, no full read",
               (["Mod.CppTools", "Echo", {"x": []}], 0), call("Mod.CppTools"))
        _check(results, "Python toolset: arguments filled, no full read",
               (["probe_pkg.tools.PyTools", "Echo", {"y": []}], 0), call("probe_pkg.tools.PyTools"))
        _check(results, "a toolset whose class cannot be found: the full read",
               (["Content.BP_Tools_C", "Echo", {"z": []}], 1), call("Content.BP_Tools_C"))
        vibeue.get_toolset_schema("Mod.CppTools")["tools"][0]["inputSchema"]["properties"].clear()
        _check(results, "a caller that edits the returned schema changes no later call",
               (["Mod.CppTools", "Echo", {"x": []}], 0), call("Mod.CppTools"))
        registry.set("Mod.CppTools", "x", "new")
        _check(results, "a changed toolset: the new parameters", (["Mod.CppTools", "Echo", {"x": [], "new": []}], 0),
               call("Mod.CppTools"))
        _reply_checks(results, registry, vibeue)
        del registry.schemas["Mod.CppTools"]
        _check(results, "a removed toolset: KeyError, though its class is still loaded", True,
               _raises_key_error(lambda: vibeue.get_toolset_schema("Mod.CppTools")))
        _check(results, "a name without its module: the suffix match", "probe_pkg.tools.PyTools",
               vibeue.get_toolset_schema("pytools")["name"])
    finally:
        del sys.modules["probe_pkg.tools"]
    return results


if __name__ == "__main__":
    outcome = offline()
    for check_name in outcome["passed"]:
        print("PASS " + check_name)
    for check_name in outcome["failed"]:
        print("FAIL {}: {}".format(check_name, outcome["details"][check_name]))
    print("{} passed, {} failed".format(len(outcome["passed"]), len(outcome["failed"])))
    sys.exit(1 if outcome["failed"] else 0)
