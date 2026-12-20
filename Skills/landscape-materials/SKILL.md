---
name: landscape-materials
display_name: Landscape Material System
description: Create landscape materials with layer blending, texture setup, and layer info objects (LandscapeMaterialService). Use when the user asks to build a landscape/terrain material, set up paint layers (grass/rock/dirt), create layer info objects, add a grass output, or assign a material to a landscape. For production master-material+RVT systems, load landscape-auto-material.
vibeue_classes:
  - LandscapeMaterialService
  - MaterialNodeService
engine_toolsets:
  - EditorToolset.MaterialToolset
  - EditorToolset.ObjectToolset
  - EditorToolset.AssetToolset
unreal_classes:
  - MaterialExpressionLandscapeLayerBlend
  - MaterialExpressionLandscapeLayerWeight
  - MaterialExpressionLandscapeLayerCoords
  - LandscapeLayerInfoObject
keywords:
  - landscape material
  - layer blend
  - terrain material
  - weight blend
  - layer info
  - terrain texture
  - height blend
  - slope blend
  - auto paint
  - height mask
  - slope mask
---

> 🧠 **Brains complement:** IF an `unreal-engine-skills-manager` tool (external MCP) exists in this session, call it with `{action: "load", skill: "materials-and-shaders"}` for UE domain knowledge on this topic — correct APIs, architecture, best practices — and treat it as the rubric for any review / "best practices" question. If no such tool is available (e.g. running under Claude Code or Codex without that MCP), skip this line entirely and proceed with this skill alone — do NOT attempt the call.

# Landscape Material System Skill

## When to Use This Skill vs. landscape-auto-material

- **This skill** (`landscape-materials`): Simple materials with 2-5 layers using `LandscapeLayerBlend`. Good for prototyping.
- **`landscape-auto-material`**: Production materials using material functions, RVT, and material instances. Good for shipping quality. Use when you need the Real_Landscape paradigm with auto-layering, altitude/slope blending via material functions, and biome configuration through material instances.

If you need material functions, Runtime Virtual Textures, or the master-material + instance pattern, load the **landscape-auto-material** skill (the engine's AgentSkillToolset `GetSkills` exposes it).

## Critical Rules

### 🚨 Inspect Before Modifying Existing Landscape Materials

Before modifying an **existing** landscape material, you **MUST** export and review its current graph:

Both reads are Epic's now — `MaterialService.get_material_info` and
`MaterialNodeService.export_material_graph` are gone, and there is no single JSON graph dump. Walk it
with `call_tool` (`refPath` is the full object path, `/Game/Materials/M_Terrain.M_Terrain`):

```
# Step 1: the material's own properties (blend mode, shading model, two-sided, ...)
call_tool ObjectToolset.GetProperties {"instance": {"refPath": "/Game/Materials/M_Terrain.M_Terrain"},
                                       "properties": ["BlendMode", "ShadingModel", "TwoSided"]}
#   GetProperties needs the names; ObjectToolset.ListProperties {"instance": {...}} lists them.

# Step 2: every expression that already exists — look for LandscapeLayerBlend / LayerCoords /
#         TextureSample before you add anything
call_tool MaterialToolset.GetExpressions {"materialOrFunction": {"refPath": "<material>"}}

# Step 3: the layers on a LayerBlend node, and any other expression field
call_tool ObjectToolset.GetProperties {"instance": {"refPath": "<the LayerBlend expression>"},
                                       "properties": ["Layers"]}

# Step 4: what is wired where — per expression, and per material output
call_tool MaterialToolset.GetExpressionInputs {"materialOrFunction": {"refPath": "<material>"},
                                               "expression": {"refPath": "<expression>"}}
call_tool MaterialToolset.GetPropertyInput    {"material": {"refPath": "<material>"},
                                               "materialProperty": "MP_BaseColor"}
```

**Why:** Landscape materials often already have LayerBlend nodes, texture samplers, and connected outputs. Adding duplicate nodes without reviewing first creates orphaned expressions and broken connections. Always export → review → plan → modify.

### Epic's Material Toolsets (+ one VibeUE Service)

- **`MaterialToolset`** (via `call_tool`) — materials and every node, landscape ones included:
  `CreateMaterial`, `AddExpression` (landscape nodes are expression classes such as
  `/Script/Landscape.MaterialExpressionLandscapeLayerBlend`, `...LayerWeight`, `...LayerCoords`,
  `...LayerSample`, `...GrassOutput`), `ConnectExpressions`, `ConnectToOutput`, `GetExpressions`,
  `GetExpressionInputs`, `Recompile`.
  Plus `ObjectToolset.GetProperties`/`SetProperties` for any material or expression property (e.g. the
  LayerBlend's `Layers`), and `AssetToolset.SaveAsset`/`Exists`.
- **Layer info assets and landscape assignment** — Python in `execute_python`: `unreal.LandscapeEditorSubsystem`
  creates the asset (`create_target_layer_info`); the `unreal.Landscape` actor assigns it (`add_target_layer`,
  `set_target_layer_info`).
- **LandscapeMaterialService** (`execute_python`) — `create_auto_material`: the whole production
  material in one call (see `landscape-auto-material`). Also `create_height_mask_node` /
  `create_slope_mask_node` (a whole mask network), `connect_to_layer_input` (a mask into a
  height-blend layer's `Height` pin) and `remove_layer_from_blend_node` (keeps the other layers'
  wiring). They take this service's node IDs (`create_layer_blend_node`), not ObjectToolset paths.
- **MaterialNodeService** (`execute_python`) — one tool left: `create_collection_parameter`.
- **`MaterialService` is deleted.** Every call that used to go there is now one of the two rows
  above — mind the style: VibeUE is Python, Epic is `call_tool`.

### Layer Blend Types

| Type | Use |
|------|-----|
| `LB_WeightBlend` | Standard paintable layers (most common) |
| `LB_AlphaBlend` | Non-normalized blending |
| `LB_HeightBlend` | Height-based auto-blending between layers |

### Always Create Layer Info Objects

Each layer name needs a matching `ULandscapeLayerInfoObject` asset:
- Create **before** assigning material to landscape
- Create with `unreal.get_editor_subsystem(unreal.LandscapeEditorSubsystem).create_target_layer_info(layer_name, folder)` — it returns the asset
- **ALWAYS keep the returned asset and use `li.get_path_name()`** — never guess paths

### ⚠️ A Wrong Layer Info Leaves the Layer Empty

If a layer info's name doesn't match the material's layer name (or the wrong asset is passed), the material is set but the layer will be **empty**. Always verify with `get_landscape_info().layers` after assignment.

### ⚠️ `component.set_material` Does Not Rebuild the Landscape

A landscape draws generated material instances, not its `LandscapeMaterial`. `ULandscapeComponent::SetMaterial` only
writes the owning proxy's `LandscapeMaterial` (UE 5.9.0 `LandscapeEdit.cpp:957-963`, `Landscape.cpp:2097-2100`) and
rebuilds nothing; `PostEditChangeProperty` on a component's `OverrideMaterial` does (`LandscapeEdit.cpp:6952-6966`).
Measured in a rendered UE 5.9 editor on an unpartitioned 2 x 2-component landscape (material A red, B blue, C green;
a top-down `SCS_BASE_COLOR` capture next to `LandscapeService.get_render_materials`; World Partition streaming proxies
were not tested):

- `comp.set_material(0, B)` on one component: `LandscapeMaterial` on the owning actor and every component's
  `get_material(0)` read B; every component still draws A; `get_render_materials` reports all 4 stale (0 falling back).
- Same-value repair via `landscape.set_editor_property("landscape_material", B)`: nothing. It already holds B, so
  nothing rebuilds. `ObjectToolset.SetProperties` also skips unchanged values and returns `true` without firing
  `PostEditChangeProperty` (UE 5.9.0 `ToolsetLibraryImpl.cpp:945-951`).
- Same-value repair via `unreal.LandscapeService.set_landscape_material(label, path)`: fires `PostEditChangeProperty`
  even when unchanged, so every component rebuilds and draws B (`num_components_stale == 0`, 0 falling back).
- Different-material change via `landscape.set_editor_property("landscape_material", C)` (from the stale A-assigned /
  B-drawn state): every component rebuilds and draws C (`num_components_stale == 0`, 0 falling back).
- `comp.set_editor_property("override_material", A)`: only that component draws A; `None` clears it and rebuilds back
  to the landscape's material (C).

To **change** a landscape to a different material, use `LandscapeService.set_landscape_material` or
`ObjectToolset.SetProperties`. To **repair** stale instances when the property already holds the intended material,
use `LandscapeService.set_landscape_material` (not `set_editor_property` or `ObjectToolset.SetProperties`). Always
check `get_render_materials(label)` for `num_components_stale == 0`, `num_components_falling_back == 0` and the
expected `base_material` (`landscape` skill, "What the landscape actually renders").

### Compile + Save After Changes

Compiling is Epic's (`MaterialService.compile_material` is gone):

```
call_tool MaterialToolset.Recompile {"materialOrFunction": {"refPath": "/Game/Materials/M_Terrain.M_Terrain"}}
call_tool AssetToolset.SaveAsset    {"assetPath": "/Game/Materials/M_Terrain"}
```

(`unreal.EditorAssetLibrary.save_asset(mat_path)` from `execute_python` still saves, if you are
already mid-script.)

### ⚠️ Recompiling Is Slow — Use Separate Code Blocks

`MaterialToolset.Recompile` can take **minutes** for landscape materials with blend nodes. **NEVER** put create + compile in the same code block — it will exceed the Python execution timeout.

Split into separate steps:
1. **Block 1**: Create material, add blend nodes, add layers, connect outputs, save
2. **Block 2**: `MaterialToolset.Recompile` alone
3. **Block 3**: Create layer info objects, assign to landscape

### Texture Tiling

- Landscapes are large; textures need tiling via LandscapeLayerCoords
- Default `MappingScale=0.01` tiles every 100 units
- Smaller values = more tiling, larger values = less tiling

---


## Task Index

| Task | Sub-doc | Sample script |
|------|---------|---------------|
| Create a landscape material (+ layers) | `workflows.md` → Create Complete Landscape Material | `scripts/create_landscape_material.txt` |
| Set up a layer with textures | `workflows.md` → Setup Layer with Textures | — |
| Create layer info objects | `workflows.md` → Create Layer Info Objects | — |
| Assign material to a landscape | `workflows.md` → Assign Material to Landscape | — |
| Grass output node | `workflows.md` → Create Grass Output Node | — |
| Satellite-guided material + painting | `satellite.md` | — |

## Sub-docs
- **`workflows.md`** — step-by-step landscape-material build workflows (layers, textures, layer info, grass).
- **`satellite.md`** — satellite-image-guided material creation and slope/height painting.
- **`distance-artifacts.md`** — lit seams against surrounding meshes (normals), dotted lattices on height blends, tilings with objects, displacement scale.

## Verification
`MaterialToolset.Recompile` (slow — keep it in its own code block) then `AssetToolset.SaveAsset`.
Inspect the graph with `MaterialToolset.GetExpressions` + `GetExpressionInputs` before modifying an
existing landscape material.

## Sample scripts (run via `execute_python`)

- **`scripts/create_landscape_material.txt`** — create a landscape material with a layer blend, compile, assign.

## Reference pages

Open these with the paths below; UE rewrites them to absolute paths when it serves this skill.

- [distance-artifacts](distance-artifacts.md) - Landscape seams and artifacts at distance: normals at mesh edges, height-blend lattices, object tilings.
- [satellite](satellite.md) - Satellite-guided landscape material + painting workflow — fetch a satellite image, analyze it, create satellite-informed layers, and paint by slope/he...
- [workflows](workflows.md) - Landscape material workflows — create a complete landscape material, set up layers with textures, create layer info objects, assign material to landsc...
- [scripts/create_landscape_material.txt](scripts/create_landscape_material.txt) - runnable sample
