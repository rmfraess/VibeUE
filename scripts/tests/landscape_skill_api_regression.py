"""Regression check: the landscape skills call each UE 5.9 landscape method on the object that has it.

UE 5.9's LandscapeEditorSubsystem creates, deletes, imports and exports landscapes; target layers and edit layers
are methods of the Landscape actor (add_target_layer, get_target_layer_names, get_target_layer_info,
set_target_layer_info, get_edit_layers, create_edit_layer). There is no call for the active edit layer or for the
component count. Skill recipes that called those on the subsystem raised AttributeError, and recipes that passed 0
as create_landscape's World Partition grid size raised in a World Partition level.

Two parts:
  1. Static scans of every Skills/**/*.md and *.txt, each with a self-test on a fixed input:
     - subsystem_calls(): `<var>.<method>(` where <var> is bound to the subsystem (`x = unreal.get_editor_subsystem(
       unreal.LandscapeEditorSubsystem)`, or an alias of such a variable) earlier in the same markdown section
       (heading to heading: fenced code, and inline code spans in prose and tables except the first column of a
       "wrong -> right" table, which quotes the old calls on purpose), or `LandscapeEditorSubsystem.<method>(` on
       the class itself. Comments and string contents are ignored; statements spanning lines are joined. Each
       method must exist on the subsystem, and a call on the class must be a static method.

     - create_landscape_grid_args(): every create_landscape(...) call, parsed with ast, must pass a World Partition
       grid size that is an integer literal from 1 to 16.
  2. api_*: the UE 5.9 calls the corrected recipes use, run on real landscapes. These are the test's own copies
     of the calls, not the skill text, so they pass on the old skills too; the scans are what fail there. A
     3 x 2-component, 2-section landscape in a new World Partition level (created with the recipes' grid size 2,
     after recording that 0 raises there): target layers added, listed, read and reassigned on the actor; the
     bottom edit layer's name for imports, with heightmap and weightmap export/import round trips; the component
     count from the resolution (LandscapeService.get_landscape_info's num_components is 0 for a World Partition
     landscape, recorded as a characterization check); the spline edit layer recipe, also next to an ordinary
     layer named "Splines". Then grid size 2 in a level without World Partition.

Run from an execute_python script with top-level await in a DISPOSABLE editor session with a renderer
(scripts/run_isolated_editor.py, -RenderOffscreen). It creates two levels and layer info assets under a new
/Game/VibeUETests/LandscapeSkillApi_<ms>_<random> folder and writes files under
Saved/VibeUE/Tests/LandscapeSkillApi_<ms>_<random> (refused if either exists); it then deletes the Saved folder,
opens /Engine/Maps/Templates/Template_Default and deletes the /Game folder:

    import sys
    sys.path.insert(0, r"<VibeUE>/scripts/tests")
    import landscape_skill_api_regression as t
    await t.run()

Returns {"passed": [...], "failed": [...], "details": {...}}.
"""

import ast
import asyncio
import os
import pathlib
import re
import shutil
import tempfile
import time
import uuid

import unreal

SKILLS = pathlib.Path(__file__).resolve().parents[2] / "Skills"
ROOT_RE = re.compile(r"/Game/VibeUETests/LandscapeSkillApi_\d+_[0-9a-f]{8}")
SUBSYSTEM = r"unreal\.get_editor_subsystem\(\s*unreal\.LandscapeEditorSubsystem\s*\)"
BIND_RE = re.compile(r"^\s*(\w+)\s*=\s*" + SUBSYSTEM + r"\s*(?:#.*)?$")
ALIAS_RE = re.compile(r"^\s*(\w+)\s*=\s*(\w+)\s*(?:#.*)?$")
ASSIGN_RE = re.compile(r"^\s*(\w+)\s*=(?!=)")
CLASS_CALL_RE = re.compile(r"(?<![.\w])(?:unreal\.)?LandscapeEditorSubsystem\.(\w+)\(")
INLINE_CALL_RE = re.compile(SUBSYSTEM + r"\.(\w+)\(")
# 3 x 2 components of 2 sections of 7 quads: 43 x 29 vertices
COMPONENTS_X, COMPONENTS_Y, QUADS, SECTIONS = 3, 2, 7, 2
RES_X, RES_Y = COMPONENTS_X * QUADS * SECTIONS + 1, COMPONENTS_Y * QUADS * SECTIONS + 1


def _check(results, name, ok, detail=None):
    (results["passed"] if ok else results["failed"]).append(name)
    if detail is not None:
        results["details"][name] = detail


# ------------------------------------------------------------------------------------------- static scans
TRIPLE = ("'" * 3, '"' * 3)


def _sanitize(line):
    """Python code with its comment removed and string contents blanked (quotes kept), so a '#', ')' or call inside
    a comment or string is not read as code. An f-string's {expressions} are kept: they are code."""
    out, quote, fmt, depth, inner, i = [], None, False, 0, None, 0
    while i < len(line):
        ch = line[i]
        if quote and fmt and depth:   # inside an f-string's {expression}: code, with its own strings blanked
            if inner:
                out.append(ch if ch == inner else " ")
                inner = None if ch == inner else inner
            elif ch in "'\"":
                inner = ch
                out.append(ch)
            else:
                depth += (ch == "{") - (ch == "}")
                out.append(ch)
            i += 1
            continue
        if quote and fmt and ch == "{":
            if line.startswith("{{", i):
                out.append("  ")
                i += 2
                continue
            depth = 1
            out.append(ch)
            i += 1
            continue
        if quote:
            if ch == "\\":
                out.append("  ")
                i += 2
                continue
            if line.startswith(quote, i):
                out.append(quote)
                i += len(quote)
                quote = None
                continue
            out.append(" ")
        elif ch == "#":
            break
        elif ch in "'\"":
            fmt = bool(re.search(r"(?<![\w])[rRbB]?[fF][rR]?$", "".join(out)))
            quote = line[i:i + 3] if line[i:i + 3] in TRIPLE else ch
            out.append(quote)
            i += len(quote)
            continue
        else:
            out.append(ch)
        i += 1
    return "".join(out)


def _sections(path):
    """[(code items)] per section; an item is (line number, sanitized code, is_span). A .txt file is one section of
    code. A .md file is split at headings and holds its fenced code lines and the inline code spans of prose and
    tables; in a table whose first header cell says wrong (a skill's "wrong -> right" table) the first column is
    skipped, since it quotes the old calls on purpose."""
    text = path.read_text(encoding="utf-8")
    if path.suffix == ".txt":
        return [[(i, _sanitize(line), False) for i, line in enumerate(text.split("\n"), 1)]]
    sections, cur, fence, table, wrong_table = [], [], False, False, False
    for i, line in enumerate(text.split("\n"), 1):
        stripped = line.lstrip()
        is_row = stripped.startswith("|") and not fence
        if stripped.startswith("```") or stripped.startswith("~~~"):
            fence = not fence
        elif fence:
            cur.append((i, _sanitize(line), False))
        elif re.match(r"#{1,6}\s", stripped):
            sections.append(cur)
            cur = []
        elif is_row and not table:   # header row
            wrong_table = bool(re.search(r"wrong|mistake|don.?t|avoid", stripped.strip("|").split("|")[0], re.I))
        elif is_row and re.fullmatch(r"[\s|:\-]+", stripped):
            pass
        elif is_row:
            cells = stripped.strip().strip("|").split("|")
            for cell in cells[1:] if wrong_table else cells:
                cur += [(i, _sanitize(span), True) for span in re.findall(r"`([^`]+)`", cell)]
        else:
            cur += [(i, _sanitize(span), True) for span in re.findall(r"`([^`]+)`", line)]
        table = is_row
    sections.append(cur)
    return sections


def _statements(section):
    """(line number, statement): code lines joined while brackets are open, then split at ';'. The inline code spans
    of one prose or table line are taken with their bindings first: prose often names the binding after the call
    ("`ls.x(L)` (`ls = unreal.get_editor_subsystem(...)`)")."""
    out, buf, start, depth = [], [], None, 0
    spans = {}
    for i, code, is_span in section:
        if is_span:
            spans.setdefault(i, []).append(code.split(";"))
    for i, code, is_span in section:
        if is_span:
            if i in spans:   # spans holding a binding first; the statements inside a span keep their order
                ordered = sorted(spans.pop(i), key=lambda parts: not any(BIND_RE.match(x) for x in parts))
                out += [(i, part) for parts in ordered for part in parts]
            continue
        if not buf:
            start = i
        buf.append(code)
        depth += sum(code.count(c) for c in "([{") - sum(code.count(c) for c in ")]}")
        if depth <= 0:
            out += [(start, part) for part in " ".join(buf).split(";")]
            buf, depth = [], 0
    if buf:
        out += [(start, part) for part in " ".join(buf).split(";")]
    return out


def _skill_files(root):
    return sorted(list(root.rglob("*.md")) + list(root.rglob("*.txt")))


def subsystem_calls(root=SKILLS):
    """Every (file, line, method, on_class) the skills call on LandscapeEditorSubsystem."""
    calls = []
    for path in _skill_files(root):
        rel = str(path.relative_to(root)).replace("\\", "/")
        for section in _sections(path):
            bound = set()
            for i, stmt in _statements(section):
                if bound:   # calls first: `ls = ls.method()` calls the subsystem, then rebinds ls
                    pat = r"(?<![.\w])(?:%s)\s*\.\s*(\w+)\s*\(" % "|".join(re.escape(n) for n in sorted(bound))
                    calls += [(rel, i, meth, False) for meth in re.findall(pat, stmt)]
                calls += [(rel, i, meth, False) for meth in INLINE_CALL_RE.findall(stmt)]
                calls += [(rel, i, meth, True) for meth in CLASS_CALL_RE.findall(stmt)]
                m, alias, assign = BIND_RE.match(stmt), ALIAS_RE.match(stmt), ASSIGN_RE.match(stmt)
                if m:
                    bound.add(m.group(1))
                elif alias and alias.group(2) in bound:
                    bound.add(alias.group(1))
                elif assign:
                    bound.discard(assign.group(1))
    return calls


def _is_static(name):
    """A method callable on the class itself. Read from the class, the unreal module's static UFUNCTIONs are bound
    built-in methods ("builtin_function_or_method_with_closure" in 5.9), instance ones unbound method descriptors."""
    return type(getattr(unreal.LandscapeEditorSubsystem, name, None)).__name__.startswith("builtin_function")


def bad_subsystem_calls(calls):
    out = []
    for rel, i, meth, on_class in calls:
        if not callable(getattr(unreal.LandscapeEditorSubsystem, meth, None)):
            out.append((rel, i, meth, "no such method"))
        elif on_class and not _is_static(meth):
            out.append((rel, i, meth, "instance method called on the class"))
    return out


def create_landscape_grid_args(root=SKILLS):
    """(file, line, grid size or a reason) of every create_landscape(...) call in the skills' code. The recipes pass
    the grid size explicitly, so an omitted one is reported as "missing"."""
    found = []
    for path in _skill_files(root):
        rel = str(path.relative_to(root)).replace("\\", "/")
        for section in _sections(path):
            for line, stmt in _statements(section):
                for m in re.finditer(r"(?<![\w])create_landscape\s*\(", stmt):
                    depth, j = 1, m.end()
                    while j < len(stmt) and depth:
                        depth += stmt[j] in "([{"
                        depth -= stmt[j] in ")]}"
                        j += 1
                    try:
                        call = ast.parse("f(%s)" % stmt[m.end():j - 1], mode="eval").body if depth == 0 else None
                    except SyntaxError:
                        call = None
                    if call is None:
                        found.append((rel, line, "unparsed"))
                        continue
                    kw = [k.value for k in call.keywords if k.arg == "world_partition_grid_size"]
                    node = kw[0] if kw else (call.args[7] if len(call.args) >= 8 else None)
                    if node is None:
                        found.append((rel, line, "missing"))
                    elif isinstance(node, ast.Constant) and type(node.value) is int:
                        found.append((rel, line, node.value))
                    else:
                        found.append((rel, line, "not an int literal: " + ast.unparse(node)))
    return found


SELF_TEST_MD = """# Title

Prose: `LandscapeEditorSubsystem.prose_call(L)` and `ls.unbound_call()`.

```python
ls = unreal.get_editor_subsystem(unreal.LandscapeEditorSubsystem)
ls.block_call(L, 1)
foo.ls.chain_call()
```

Later prose: `ls.inline_after_binding(L)`.

Before its binding: `ms.call_before_binding(L)` (`ms = unreal.get_editor_subsystem(unreal.LandscapeEditorSubsystem)`).
`ns = unreal.get_editor_subsystem(unreal.LandscapeEditorSubsystem); ns = None; ns.after_rebind_in_span(L)`

| WRONG | CORRECT |
|---|---|
| `ls.wrong_column(L)` | `LandscapeEditorSubsystem.right_column(L)` |

```python
ls.next_fence_call()   # ls.commented_call()
print("ls.in_string()")
print(f"{ls.in_fstring(L)} {{ls.escaped_braces()}} {labels.get('ls.in_inner_string()')}")
alias = ls
alias.alias_call()
ls = ls.rebind_from_call(L)
ls.after_rebind()
ls2 = unreal.get_editor_subsystem(unreal.LandscapeEditorSubsystem).get_landscapes()
ls2.not_a_binding()
unreal.get_editor_subsystem(unreal.LandscapeEditorSubsystem).inline_call()
L = sub.create_landscape(a, b, c, d, 1, 63, None, 0,)
L = sub.create_landscape(a, b, c, d, 1, 63, None, world_partition_grid_size=17)
L = sub.create_landscape(a, b, c, d, 1, 63, None, True)
```

## Next section

```python
ls.new_section_call()
ms = unreal.get_editor_subsystem(
    unreal.LandscapeEditorSubsystem)
ms.after_multiline_binding(); ms.after_semicolon()
L = ms.create_landscape(a, b, c, d, 1, 63,   # comment with ) in it
                        None, 2)
```
"""
SELF_TEST_TXT = """sub = unreal.get_editor_subsystem(unreal.LandscapeEditorSubsystem)
sub.txt_call(L)
L = sub.create_landscape(a, b, c,
                         d, 1, 63, None, n)
"""
SELF_TEST_CALLS = [("a.md", 3, "prose_call", True), ("a.md", 7, "block_call", False),
                   ("a.md", 11, "inline_after_binding", False),
                   ("a.md", 13, "call_before_binding", False), ("a.md", 18, "right_column", True),
                   ("a.md", 21, "next_fence_call", False), ("a.md", 23, "in_fstring", False),
                   ("a.md", 25, "alias_call", False),
                   ("a.md", 26, "rebind_from_call", False), ("a.md", 28, "get_landscapes", False),
                   ("a.md", 30, "inline_call", False), ("a.md", 42, "after_multiline_binding", False),
                   ("a.md", 42, "after_semicolon", False), ("a.md", 43, "create_landscape", False),
                   ("b.txt", 2, "txt_call", False), ("b.txt", 3, "create_landscape", False)]
SELF_TEST_GRIDS = [("a.md", 31, 0), ("a.md", 32, 17), ("a.md", 33, "not an int literal: True"), ("a.md", 43, 2),
                   ("b.txt", 3, "not an int literal: n")]


def scan_skills(results):
    with tempfile.TemporaryDirectory() as tmp:
        (pathlib.Path(tmp) / "a.md").write_text(SELF_TEST_MD, encoding="utf-8")
        (pathlib.Path(tmp) / "b.txt").write_text(SELF_TEST_TXT, encoding="utf-8")
        seen = subsystem_calls(pathlib.Path(tmp))
        grids = create_landscape_grid_args(pathlib.Path(tmp))
    _check(results, "scanner_self_test", seen == SELF_TEST_CALLS, {"seen": seen, "expected": SELF_TEST_CALLS})
    _check(results, "grid_scanner_self_test", grids == SELF_TEST_GRIDS, {"seen": grids, "expected": SELF_TEST_GRIDS})
    statics = [_is_static("retrieve_target_layer_names_from_material"), _is_static("delete_landscape")]
    _check(results, "static_method_detection_self_test", statics == [True, False], statics)

    calls = subsystem_calls()
    methods = {c[2] for c in calls}
    expected = {"get_landscapes", "create_landscape", "create_target_layer_info", "import_heightmap_from_file"}
    _check(results, "scan_finds_known_subsystem_calls", expected <= methods,
           {"calls": len(calls), "missing_expected": sorted(expected - methods)})
    bad = bad_subsystem_calls(calls)
    _check(results, "skills_call_only_subsystem_methods", not bad, {"bad": bad})

    grids = create_landscape_grid_args()
    wrong = [g for g in grids if not (type(g[2]) is int and 1 <= g[2] <= 16)]
    _check(results, "scan_finds_create_landscape_calls", len(grids) >= 5, {"calls": grids})
    _check(results, "skills_create_landscape_grid_in_range", not wrong, {"wrong": wrong})


# ------------------------------------------------------------------------------------------- live API checks
async def _settle(frames=3):
    for _ in range(frames):
        await asyncio.sleep(0)


def _landscape(ls, label):
    found = [l for l in ls.get_landscapes() if l.get_actor_label() == label]
    return found[0] if len(found) == 1 else None


def _create(ls, grid):
    half_x, half_y = (RES_X - 1) * 100 / 2, (RES_Y - 1) * 100 / 2
    return ls.create_landscape(unreal.Vector(half_x, half_y, 0), unreal.Rotator(0, 0, 0), unreal.Vector(100, 100, 100),
                               unreal.IntPoint(COMPONENTS_X, COMPONENTS_Y), SECTIONS, QUADS, None, grid)


def _spline_layer(L):
    """The landscape skill's spline edit layer recipe."""
    ex = [e for e in L.get_edit_layers() if isinstance(e, unreal.LandscapeEditLayerSplines)]
    taken = {str(e.get_layer_name()).lower() for e in L.get_edit_layers()}
    free = 'Splines' if 'splines' not in taken else 'None'   # 'None': the engine picks a unique name
    layer = ex[0] if ex else L.create_edit_layer(free, unreal.LandscapeEditLayerSplines)
    name = layer.get_layer_name()
    idx = list(L.get_edit_layers()).index(layer)   # 0 is the bottom of the stack
    return str(name), idx, len(ex)


async def run_api(results, root, out, state):
    ls = unreal.get_editor_subsystem(unreal.LandscapeEditorSubsystem)
    les = unreal.get_editor_subsystem(unreal.LevelEditorSubsystem)
    made = les.new_level(root + "/L_SkillApiWP", True)
    state["level_made"] = state["level_made"] or bool(made)
    _check(results, "fixture_world_partition_level", made)
    if not made:
        return
    await _settle()
    try:
        _create(ls, 0)
        zero_error = None
    except Exception as exc:  # noqa: BLE001 - the engine's refusal is what is recorded
        zero_error = str(exc)
    _check(results, "engine_world_partition_grid_zero_raises",
           zero_error is not None and "grid size 0 is out of range" in zero_error and not ls.get_landscapes(),
           zero_error)
    label = "VibeUESkillApiLandscape"
    L = _create(ls, 2)   # the recipes' value
    L.set_actor_label(label)
    await _settle()
    res = ls.get_landscape_resolution(L)
    _check(results, "fixture_landscape", _landscape(ls, label) == L and (res.x, res.y) == (RES_X, RES_Y), str(res))

    li = ls.create_target_layer_info("Grass", root)
    # a project's default landscape material can add target layers to a new landscape (material None)
    before = {str(n).lower() for n in L.get_target_layer_names()}
    if "grass" in before:
        L.set_target_layer_info("Grass", li)
    else:
        L.add_target_layer(li.get_layer_name(), li)
    names = [str(n) for n in L.get_target_layer_names()]
    _check(results, "api_add_and_list_target_layer",
           "grass" in [n.lower() for n in names] and L.get_target_layer_info("Grass") == li
           and unreal.Name("Grass") in L.get_target_layer_names(), {"names": names, "before": sorted(before)})
    li2 = ls.create_target_layer_info("Grass", root + "/Second")
    L.set_target_layer_info(unreal.Name("Grass"), li2)
    now = L.get_target_layer_info("Grass")
    _check(results, "api_set_target_layer_info", now == li2, now.get_path_name() if now else None)
    layers = [(str(n), L.get_target_layer_info(n)) for n in L.get_target_layer_names()]
    _check(results, "api_copy_layers_list", ("grass", li2) in [(n.lower(), i) for n, i in layers]
           and len(layers) == len(names),
           [(n, str(i)) for n, i in layers])

    edit_layers = list(L.get_edit_layers())
    layer_name = L.get_edit_layers()[0].get_layer_name()
    _check(results, "api_bottom_edit_layer_name", len(edit_layers) == 1 and str(layer_name) == "Layer",
           [str(e.get_layer_name()) for e in edit_layers])

    height_png, weight_png = os.path.join(out, "height.png"), os.path.join(out, "weight.png")
    heights = [100.0 * x - 50.0 * y for y in range(RES_Y) for x in range(RES_X)]
    ls.set_heightmap_data(L, layer_name, heights)
    ls.export_heightmap_to_file(L, layer_name, height_png)
    ls.set_heightmap_data(L, layer_name, [0.0] * (RES_X * RES_Y))
    ls.import_heightmap_from_file(L, L.get_edit_layers()[0].get_layer_name(), height_png, False, False)
    back = ls.get_heightmap_data(L, layer_name)
    err = max(abs(a - b) for a, b in zip(back, heights)) if len(back) == len(heights) else None
    _check(results, "api_import_heightmap_into_named_layer", err is not None and err < 1.0, {"max_error_cm": err})

    weights = [1.0 if x < RES_X // 2 else 0.0 for y in range(RES_Y) for x in range(RES_X)]
    ls.set_weightmap_data(L, layer_name, "Grass", weights)
    ls.export_weightmap_to_file(L, layer_name, "Grass", weight_png)
    ls.set_weightmap_data(L, layer_name, "Grass", [0.0] * (RES_X * RES_Y))
    ls.import_weightmap_from_file(L, L.get_edit_layers()[0].get_layer_name(), unreal.Name("Grass"), weight_png,
                                  False, False)
    wback = ls.get_weightmap_data(L, layer_name, "Grass")
    werr = max(abs(a - b) for a, b in zip(wback, weights)) if len(wback) == len(weights) else None
    _check(results, "api_import_weightmap_into_named_layer", werr is not None and werr < 0.01, {"max_error": werr})

    r, q = ls.get_landscape_resolution(L), L.component_size_quads
    n = (max(r.x - 1, 0) // q) * (max(r.y - 1, 0) // q) if q else 0
    _check(results, "api_component_count", n == COMPONENTS_X * COMPONENTS_Y, {"count": n, "component_quads": q})
    info = unreal.LandscapeService.get_landscape_info(label)
    _check(results, "characterize_landscape_service_num_components_0_on_world_partition",
           info.actor_label == label and info.num_components == 0, [info.actor_label, info.num_components])

    found = [_spline_layer(L), _spline_layer(L)]
    _check(results, "api_spline_edit_layer", found == [("Splines", 1, 0), ("Splines", 1, 1)]
           and isinstance(L.get_edit_layer("Splines"), unreal.LandscapeEditLayerSplines), found)

    # grid size 2 where World Partition is off; the spline recipe next to an ordinary layer named "Splines"
    made = les.new_level(root + "/L_SkillApiPlain", False)
    state["level_made"] = state["level_made"] or bool(made)
    _check(results, "fixture_plain_level", made)
    if not made:
        return
    await _settle()
    P = _create(ls, 2)
    _check(results, "api_grid_2_without_world_partition", P is not None and len(ls.get_landscapes()) == 1,
           len(ls.get_landscapes()))
    P.create_edit_layer("Splines")
    name, idx, existing = _spline_layer(P)
    kinds = [(str(e.get_layer_name()), type(e).__name__) for e in P.get_edit_layers()]
    _check(results, "api_spline_edit_layer_next_to_ordinary_splines_layer",
           existing == 0 and name.lower() != "splines" and kinds[idx] == (name, "LandscapeEditLayerSplines")
           and kinds[1] == ("Splines", "LandscapeEditLayer"), kinds)


async def run():
    results = {"passed": [], "failed": [], "details": {}}
    run_id = "%d_%s" % (int(time.time() * 1000), uuid.uuid4().hex[:8])
    root = "/Game/VibeUETests/LandscapeSkillApi_" + run_id
    out = os.path.join(unreal.Paths.project_saved_dir(), "VibeUE", "Tests", "LandscapeSkillApi_" + run_id)
    results["details"]["root"] = root
    state = {"level_made": False, "out_made": False}
    owned = (ROOT_RE.fullmatch(root) is not None and not unreal.EditorAssetLibrary.does_directory_exist(root)
             and not os.path.exists(out))
    _check(results, "fixture_folders_are_new", owned, [root, out])
    try:
        scan_skills(results)
        if owned:
            os.makedirs(out)
            state["out_made"] = True
            try:
                await run_api(results, root, out, state)
            except Exception as exc:  # noqa: BLE001 - report, then clean up
                _check(results, "api_checks_ran", False, repr(exc))
    finally:
        # delete only what this run made: its Saved folder, and its /Game folder after leaving its level
        if state["out_made"]:
            shutil.rmtree(out, ignore_errors=True)
        if state["level_made"]:
            left_level = unreal.get_editor_subsystem(unreal.LevelEditorSubsystem).load_level(
                "/Engine/Maps/Templates/Template_Default")
            deleted = bool(left_level) and unreal.EditorAssetLibrary.delete_directory(root)
            _check(results, "cleanup", bool(left_level) and bool(deleted) and not os.path.exists(out)
                   and not unreal.EditorAssetLibrary.does_directory_exist(root),
                   {"left_level": bool(left_level), "deleted": bool(deleted)})
    return results
