"""
Enemy Tagging - aim at an enemy with the binoculars and press the attachments button (the one that
fires their laser rangefinder) to tag them. Tagged enemies glow red, through walls, and show their
faction's icon above their head, until the tag runs out.

The glow is done in screen space, the way Left 4 Dead does it, since the game can't compile new
shaders:
- a second camera follows yours and renders only the tagged enemies (so walls never hide them)
- that's turned into a mask: glow colour where an enemy is, transparent everywhere else
- a layer on the HUD shows the mask: several faint, slightly offset copies make a soft halo around
  each enemy, and one more on top fills their body
"""

from __future__ import annotations

import math
import time
import traceback
from typing import Any

import unrealsdk
from keybinds.keybinds import run_on_game_thread
from mods_base import SpinnerOption, build_mod, hook
from unrealsdk import logging
from unrealsdk.hooks import Type
from unrealsdk.unreal import BoundFunction, UObject, WeakPointer, WrappedStruct

LOG = "[Enemy Tagging]"

BINOCULARS = "/Game/Blueprints/InventorySystem/Items/Gadgets/Binoculars/M1050_LRF_Binoculars/BP_M1050_LRF_Binoculars"
# Runs whenever the binoculars' laser rangefinder is switched (the attachments button)
LASER_EVENT = (
    f"{BINOCULARS}.BP_M1050_LRF_Binoculars_C:"
    "BndEvt__BP_M1050_LRF_Binoculars_Laser_A_K2Node_ComponentBoundEvent_0_OnTacticalDeviceStateUpdated__DelegateSignature"
)

# How close to the crosshair an enemy has to be: an angle, or this many metres at their distance
AIM_ANGLE = 2.0
AIM_RADIUS = 1.2
MAX_RANGE = 1500.0  # m
# The laser event can fire twice for one press (on, then off)
PRESS_DEBOUNCE = 0.4

GLOW_COLOR = (1.0, 0.12, 0.08)
# The capture renders at this fraction of the screen's resolution
CAPTURE_SCALE = 0.4
# Halo: rings of copies at these offsets (screen pixels), each this bright
HALO_RINGS = ((2.0, 0.07), (5.0, 0.035))
HALO_DIRECTIONS = 8
FILL_INTENSITY = 0.12
CAPTURE_FLAGS_OFF = (
    "Lighting",
    "GlobalIllumination",
    "LumenGlobalIllumination",
    "LumenReflections",
    "DynamicShadows",
    "ContactShadows",
    "CapsuleShadows",
    "AmbientOcclusion",
    "DistanceFieldAO",
    "ScreenSpaceAO",
    "ScreenSpaceReflections",
    "ReflectionEnvironment",
    "SkyLighting",
    "Atmosphere",
    "Fog",
    "VolumetricFog",
    "Cloud",
    "PostProcessing",
    "Bloom",
    "MotionBlur",
    "EyeAdaptation",
    "AntiAliasing",
    "TemporalAA",
    "Translucency",
    "Particles",
    "Decals",
    "Grain",
    "LensFlares",
    "Lumen",
    "Nanite",
)

ICON_SIZE = 30.0
ICON_HEIGHT = 105.0  # cm above the enemy's middle
ICON_DIR = "/Game/Blueprints/MissionSystem/Textures/Factions"

DURATIONS = {
    "1 Minute": 60.0,
    "2 Minutes": 120.0,
    "3 Minutes": 180.0,
    "4 Minutes": 240.0,
    "5 Minutes": 300.0,
    "Always": None,
}

tag_duration = SpinnerOption(
    "Tag Duration",
    "2 Minutes",
    list(DURATIONS),
    wrap_enabled=True,
    description="How long an enemy stays tagged.",
)


class Tag:
    def __init__(self, pawn: UObject, expires: float | None) -> None:
        self.pawn = WeakPointer(pawn)
        self.expires = expires
        self.icon_widget: WeakPointer | None = None
        self.icon_checked = False


state: dict[str, Any] = {
    "player": None,
    "tags": {},
    "last_press": 0.0,
    "capture": None,
    "target": None,
    "mask": None,
    "mask_size": (0, 0),
    "widget": None,
    "icon_layer": None,
}
alive = [0]
reported: set[str] = set()


# region Helpers


def report(what: str) -> None:
    """Logs an error (with its traceback) the first time it happens."""
    if what in reported:
        return
    reported.add(what)
    logging.error(f"{LOG} {what}")
    traceback.print_exc()


def weak_get(weak: WeakPointer | None) -> UObject | None:
    return weak() if weak is not None else None


def first(result: Any) -> Any:
    """Functions with out params return a tuple - the return value comes first."""
    return result[0] if isinstance(result, tuple) else result


def color(r: float, g: float, b: float, a: float = 1.0) -> WrappedStruct:
    return unrealsdk.make_struct("LinearColor", R=r, G=g, B=b, A=a)


def find_controller() -> UObject | None:
    cached = weak_get(state.get("pc"))
    if cached is not None and cached.Pawn is not None:
        return cached
    for pc in unrealsdk.find_all("PlayerController", exact=False):
        if pc.Name.startswith("Default__"):
            continue
        try:
            if pc.IsLocalController() and pc.Pawn is not None:
                state["pc"] = WeakPointer(pc)
                return pc
        except Exception:  # noqa: BLE001
            pass
    return None


def is_alive(pawn: UObject | None) -> bool:
    return pawn is not None and pawn.Controller is not None


def load_object(path: str) -> UObject | None:
    try:
        return unrealsdk.find_object("Object", path)
    except ValueError:
        pass
    try:
        unrealsdk.load_package(path.split(".")[0])
        return unrealsdk.find_object("Object", path)
    except Exception:  # noqa: BLE001
        return None


# endregion
# region Tagging


def tag_expiry(now: float) -> float | None:
    duration = DURATIONS.get(tag_duration.value, 120.0)
    return None if duration is None else now + duration


def aimed_enemy(pc: UObject) -> UObject | None:
    """The enemy nearest the middle of the screen, if they're close enough to it and in sight."""
    cam = pc.PlayerCameraManager
    origin = cam.GetCameraLocation()
    rot = cam.GetCameraRotation()
    pitch, yaw = math.radians(rot.Pitch), math.radians(rot.Yaw)
    forward = (math.cos(pitch) * math.cos(yaw), math.cos(pitch) * math.sin(yaw), math.sin(pitch))

    best: tuple[float, UObject] | None = None
    for ctrl in unrealsdk.find_all("AIController", exact=False):
        if ctrl.Name.startswith("Default__"):
            continue
        pawn = ctrl.Pawn
        if pawn is None:
            continue
        loc = pawn.K2_GetActorLocation()
        dx, dy, dz = loc.X - origin.X, loc.Y - origin.Y, loc.Z + 20 - origin.Z
        dist = math.sqrt(dx * dx + dy * dy + dz * dz)
        if dist < 1 or dist > MAX_RANGE * 100:
            continue
        dot = (dx * forward[0] + dy * forward[1] + dz * forward[2]) / dist
        angle = math.degrees(math.acos(max(-1.0, min(1.0, dot))))
        allowed = max(AIM_ANGLE, math.degrees(math.atan2(AIM_RADIUS * 100, dist)))
        if angle <= allowed and (best is None or angle < best[0]) and in_sight(pc, origin, pawn):
            best = (angle, pawn)
    return best[1] if best is not None else None


def in_sight(pc: UObject, origin: Any, pawn: UObject) -> bool:
    """Whether nothing solid is between the camera and the enemy."""
    try:
        target = pawn.K2_GetActorLocation()
        lib = unrealsdk.find_class("KismetSystemLibrary").ClassDefaultObject
        result = lib.LineTraceSingle(
            pc,
            origin,
            unrealsdk.make_struct("Vector", X=target.X, Y=target.Y, Z=target.Z + 30),
            0,  # Visibility
            False,
            [pc.Pawn],
            0,
            unrealsdk.make_struct("HitResult"),
            True,
            color(1, 0, 0),
            color(0, 1, 0),
            0.0,
        )
        if not isinstance(result, tuple):
            return True
        hit = result[0]
        info = next((v for v in result[1:] if hasattr(v, "bBlockingHit")), None)
        if not hit or info is None:
            return True
        actor = None
        try:
            component = info.Component
            actor = component.GetOwner() if component is not None else None
        except Exception:  # noqa: BLE001
            pass
        if actor is not None and (actor == pawn or actor.GetOwner() == pawn or actor.GetAttachParentActor() == pawn):
            return True
        # Hit something just in front of them (their gear, a bush they're standing in)
        hx, hy, hz = info.Location.X - origin.X, info.Location.Y - origin.Y, info.Location.Z - origin.Z
        tx, ty, tz = target.X - origin.X, target.Y - origin.Y, target.Z - origin.Z
        return math.sqrt(hx * hx + hy * hy + hz * hz) >= math.sqrt(tx * tx + ty * ty + tz * tz) - 120
    except Exception:  # noqa: BLE001
        report("Couldn't check line of sight")
        return True


def try_tag(source: str) -> None:
    now = time.monotonic()
    logging.dev_warning(f"{LOG} press from {source}")
    if now - state["last_press"] < PRESS_DEBOUNCE:
        return
    try:
        pc = find_controller()
        if pc is None or not holding_binoculars(pc):
            return
        state["last_press"] = now
        pawn = aimed_enemy(pc)
        logging.dev_warning(f"{LOG} aimed at {pawn.Name if pawn is not None else None}")
        if pawn is None:
            return
        state["tags"][pawn._path_name()] = Tag(pawn, tag_expiry(now))
        update_capture_list()
    except Exception:  # noqa: BLE001
        report("Couldn't tag an enemy")


def holding_binoculars(pc: UObject) -> bool:
    for binoculars in unrealsdk.find_all("BP_M1050_LRF_Binoculars_C", exact=False):
        if binoculars.Name.startswith("Default__") or binoculars.Owner != pc.Pawn:
            continue
        try:
            if binoculars.WasRecentlyRendered(0.5):
                return True
        except Exception:  # noqa: BLE001
            return True
    return False


# The attachments button goes through one of these, depending on what's held - all of them are
# watched, and a press only counts while the binoculars are out
@hook(LASER_EVENT, Type.POST)
def on_laser(_obj: UObject, _args: WrappedStruct, _ret: Any, _func: BoundFunction) -> None:
    try_tag("laser")


@hook(
    "/Game/Blueprints/SimpleGameplayAbilitySystem/Abilities/SGA_ToggleTacticalAttachment.SGA_ToggleTacticalAttachment_C:ActivateAbility",
    Type.POST,
)
def on_toggle_tactical(_obj: UObject, _args: WrappedStruct, _ret: Any, _func: BoundFunction) -> None:
    try_tag("toggle tactical")


@hook(
    "/Game/Blueprints/SimpleGameplayAbilitySystem/Abilities/SGA_LaserDesignate.SGA_LaserDesignate_C:CommitAbility",
    Type.POST,
)
def on_designate(_obj: UObject, _args: WrappedStruct, _ret: Any, _func: BoundFunction) -> None:
    try_tag("laser designate")


@hook("/Script/Test_C.WeaponComponent:ToggleAllTacticalAttachments", Type.POST)
def on_toggle_all(_obj: UObject, _args: WrappedStruct, _ret: Any, _func: BoundFunction) -> None:
    try_tag("toggle all tactical")


@hook("/Script/Test_C.WeaponComponent:CycleTacticalOption", Type.POST)
def on_cycle_tactical(_obj: UObject, _args: WrappedStruct, _ret: Any, _func: BoundFunction) -> None:
    try_tag("cycle tactical")


def live_tags(now: float) -> list[Tag]:
    tags: dict[str, Tag] = state["tags"]
    for key, tag in list(tags.items()):
        pawn = weak_get(tag.pawn)
        if not is_alive(pawn) or (tag.expires is not None and now >= tag.expires):
            remove_icon(tag)
            del tags[key]
    return list(tags.values())


# endregion
# region Glow
#
# The second camera renders just the tagged enemies, with the game's usual capture alpha: 0 where
# an enemy is, 1 everywhere else. Each frame that's turned into a mask texture - glow colour
# everywhere, alpha 1 where an enemy is and 0 elsewhere - by clearing the mask to the glow colour
# and drawing the capture over it with "alpha holdout" blending (which keeps the colour and leaves
# alpha = 1 - capture alpha). The mask is shown full screen by a HUD widget: rings of faint,
# slightly offset copies for the halo, and one on top for the fill.


def viewport_size(pc: UObject) -> tuple[int, int]:
    size = pc.GetViewportSize(0, 0)
    ints = [v for v in (size if isinstance(size, tuple) else (size,)) if isinstance(v, int)]
    return (ints[-2], ints[-1]) if len(ints) >= 2 else (1920, 1080)  # noqa: PLR2004


def ensure_glow(pc: UObject) -> bool:
    """Creates the capture, its textures and the HUD widget (again, after a level change)."""
    pawn = pc.Pawn
    capture = weak_get(state["capture"])
    if (
        capture is not None
        and capture.GetOwner() == pawn
        and weak_get(state["widget"]) is not None
        and weak_get(state.get("widget_parent")) is not None
    ):
        return True
    destroy_glow()

    vx, vy = viewport_size(pc)
    w, h = max(64, int(vx * CAPTURE_SCALE)), max(64, int(vy * CAPTURE_SCALE))
    krl = unrealsdk.find_class("KismetRenderingLibrary").ClassDefaultObject
    target = first(krl.CreateRenderTarget2D(pawn, w, h, 6, color(0, 0, 0, 1), False, False))  # RGBA16f
    mask = first(krl.CreateRenderTarget2D(pawn, w, h, 2, color(*GLOW_COLOR, 0), False, False))  # RGBA8
    capture = first(
        pawn.AddComponentByClass(
            unrealsdk.find_class("SceneCaptureComponent2D"), False, unrealsdk.make_struct("Transform"), False,
        ),
    )
    if target is None or mask is None or capture is None:
        return False
    capture.TextureTarget = target
    capture.CaptureSource = 0  # Scene colour, with the capture alpha marking where enemies are
    capture.PrimitiveRenderMode = 2  # Only what's in the show-only list
    capture.bCaptureEveryFrame = False
    capture.bCaptureOnMovement = False
    capture.bAlwaysPersistRenderingState = True
    # Only the silhouette matters - skip lighting, shadows, GI, post processing and the rest, which
    # would otherwise make the capture cost nearly as much as the main view
    flags = []
    for name in CAPTURE_FLAGS_OFF:
        flags.append(unrealsdk.make_struct("EngineShowFlagsSetting", ShowFlagName=name, Enabled=False))
    capture.ShowFlagSettings = flags
    state["capture"] = WeakPointer(capture)
    state["target"] = WeakPointer(target)
    state["mask"] = WeakPointer(mask)
    state["mask_size"] = (w, h)
    update_capture_list()

    widget = make_widget(pc, mask)
    if widget is None:
        return False
    state["widget"] = WeakPointer(widget)
    state["layer_built"] = time.monotonic()
    return True


def widget_size(widget: UObject) -> float:
    """How big a widget is on screen (0 if it isn't being shown at all)."""
    try:
        lib = unrealsdk.find_class("SlateBlueprintLibrary").ClassDefaultObject
        size = lib.GetLocalSize(widget.GetCachedGeometry())
        size = size[0] if isinstance(size, tuple) else size
        return size.X * size.Y
    except Exception:  # noqa: BLE001
        return 0.0


def hud_content() -> UObject | None:
    """
    The in-game HUD's main overlay (it hides along with the HUD, e.g. in menus). Old copies of the
    HUD can linger from previous levels - the one actually on screen is the one with a size.
    """
    best: tuple[float, UObject] | None = None
    for bars in unrealsdk.find_all("W_StaminaAndHealthBars_C", exact=False):
        if bars.Name.startswith("Default__"):
            continue
        content = bars.GetParent()
        if content is None or not hasattr(content, "AddChildToOverlay"):
            continue
        size = widget_size(content)
        if best is None or size > best[0]:
            best = (size, content)
    return best[1] if best is not None and best[0] > 0 else None


def make_widget(_pc: UObject, mask: UObject) -> UObject | None:
    """A full-screen layer on the HUD showing the mask (halo copies + fill), plus the icons."""
    content = hud_content()
    if content is None:
        return None
    tree = content.Outer
    canvas = unrealsdk.construct_object("CanvasPanel", tree)
    slot = content.AddChildToOverlay(canvas)
    slot.SetHorizontalAlignment(unrealsdk.find_enum("/Script/SlateCore.EHorizontalAlignment")(0))  # Fill
    slot.SetVerticalAlignment(unrealsdk.find_enum("/Script/SlateCore.EVerticalAlignment")(0))
    canvas.SetVisibility(3)  # HitTestInvisible
    full = unrealsdk.make_struct(
        "Anchors",
        Minimum=unrealsdk.make_struct("Vector2D", X=0.0, Y=0.0),
        Maximum=unrealsdk.make_struct("Vector2D", X=1.0, Y=1.0),
    )

    def add_layer(dx: float, dy: float, opacity: float) -> None:
        image = unrealsdk.construct_object("Image", tree)
        image.SetBrushResourceObject(mask)
        image.SetColorAndOpacity(color(1, 1, 1, opacity))
        image.SetVisibility(3)
        layer = canvas.AddChildToCanvas(image)
        layer.SetAnchors(full)
        layer.SetOffsets(unrealsdk.make_struct("Margin", Left=dx, Top=dy, Right=-dx, Bottom=-dy))

    for radius, strength in HALO_RINGS:
        for i in range(HALO_DIRECTIONS):
            a = 2 * math.pi * i / HALO_DIRECTIONS
            add_layer(math.cos(a) * radius, math.sin(a) * radius, strength)
    add_layer(0.0, 0.0, FILL_INTENSITY)

    icons = unrealsdk.construct_object("CanvasPanel", tree)
    icon_slot = canvas.AddChildToCanvas(icons)
    icon_slot.SetAnchors(full)
    icon_slot.SetOffsets(unrealsdk.make_struct("Margin", Left=0.0, Top=0.0, Right=0.0, Bottom=0.0))
    state["icon_layer"] = WeakPointer(icons)
    state["widget_parent"] = WeakPointer(content)
    return canvas


def destroy_glow() -> None:
    widget = weak_get(state.get("widget"))
    # Only if the HUD it's on still exists - removing it from a destroyed one touches freed memory
    if widget is not None and weak_get(state.get("widget_parent")) is not None:
        try:
            widget.RemoveFromParent()
        except Exception:  # noqa: BLE001
            pass
    capture = weak_get(state.get("capture"))
    if capture is not None:
        try:
            capture.K2_DestroyComponent(capture)
        except Exception:  # noqa: BLE001
            pass
    for key in ("widget", "widget_parent", "capture", "target", "mask", "icon_layer"):
        state[key] = None
    for tag in state["tags"].values():
        tag.icon_widget = None


def attached_actors(pawn: UObject) -> list[UObject]:
    for args in (([], True, True), ([], True)):
        try:
            result = pawn.GetAttachedActors(*args)
        except Exception:  # noqa: BLE001
            continue
        values = result if isinstance(result, tuple) else (result,)
        for value in values:
            if value is not None and value is not Ellipsis and not isinstance(value, (bool, int, float)):
                try:
                    return [a for a in value if a is not None]
                except TypeError:
                    continue
    return []


def update_capture_list() -> None:
    capture = weak_get(state["capture"])
    if capture is None:
        return
    actors: list[UObject] = []
    for tag in state["tags"].values():
        pawn = weak_get(tag.pawn)
        if pawn is not None:
            actors.append(pawn)
            actors.extend(attached_actors(pawn))
    capture.ShowOnlyActors = actors


def follow_camera(pc: UObject, capture: UObject) -> None:
    cam = pc.PlayerCameraManager
    capture.FOVAngle = cam.GetFOVAngle()
    capture.K2_SetWorldLocationAndRotation(
        cam.GetCameraLocation(), cam.GetCameraRotation(), False, unrealsdk.make_struct("HitResult"), False,
    )


def update_mask(pc: UObject) -> None:
    """Turns the latest capture into the mask the widget shows."""
    target, mask = weak_get(state["target"]), weak_get(state["mask"])
    if target is None or mask is None:
        return
    w, h = state["mask_size"]
    krl = unrealsdk.find_class("KismetRenderingLibrary").ClassDefaultObject
    krl.ClearRenderTarget2D(pc, mask, color(*GLOW_COLOR, 1))
    result = krl.BeginDrawCanvasToRenderTarget(
        pc, mask, None, unrealsdk.make_struct("Vector2D"), unrealsdk.make_struct("DrawToRenderTargetContext"),
    )
    canvas = next((v for v in (result if isinstance(result, tuple) else (result,)) if isinstance(v, UObject)), None)
    if canvas is None:
        report("Couldn't draw to the glow mask")
        return
    canvas.K2_DrawTexture(
        target,
        unrealsdk.make_struct("Vector2D", X=0.0, Y=0.0),
        unrealsdk.make_struct("Vector2D", X=float(w), Y=float(h)),
        unrealsdk.make_struct("Vector2D", X=0.0, Y=0.0),
        unrealsdk.make_struct("Vector2D", X=1.0, Y=1.0),
        color(1, 1, 1, 1),
        6,  # Alpha holdout: keep the glow colour, alpha = 1 - capture alpha
        0.0,
        unrealsdk.make_struct("Vector2D", X=0.5, Y=0.5),
    )
    context = next(
        (
            v
            for v in (result if isinstance(result, tuple) else ())
            if isinstance(v, WrappedStruct) and not hasattr(v, "X")
        ),
        None,
    )
    krl.EndDrawCanvasToRenderTarget(pc, context if context is not None else unrealsdk.make_struct("DrawToRenderTargetContext"))


def faction_icon(pawn: UObject) -> UObject | None:
    """The game's icon for an enemy's faction (from the faction data assets)."""
    try:
        faction = str(pawn.Faction.TagName).rsplit(".", 1)[-1].upper()
    except Exception:  # noqa: BLE001
        return None
    for setup in unrealsdk.find_all("IRRFactionSetup", exact=False):
        if setup.Name.startswith("Default__"):
            continue
        if faction and faction in setup.Name.upper() and setup.Icon is not None:
            return setup.Icon
    names = {"BLUEFOR": "BlueFor", "GREYFOR": "GreyFor", "OPFOR": "OpFor", "FANG": "FANG"}
    name = names.get(faction)
    return load_object(f"{ICON_DIR}/{name}-Icon.{name}-Icon") if name else None


def update_icon(pc: UObject, tag: Tag) -> None:
    """Keeps a tagged enemy's faction icon over their head."""
    pawn = weak_get(tag.pawn)
    layer = weak_get(state.get("icon_layer"))
    if pawn is None or layer is None:
        return
    image = weak_get(tag.icon_widget)
    if image is None:
        if tag.icon_checked:
            return
        tag.icon_checked = True
        icon = faction_icon(pawn)
        if icon is None:
            return
        image = unrealsdk.construct_object("Image", layer.Outer)
        image.SetBrushFromTexture(icon, False)
        image.SetVisibility(3)
        slot = layer.AddChildToCanvas(image)
        slot.SetSize(unrealsdk.make_struct("Vector2D", X=ICON_SIZE, Y=ICON_SIZE))
        slot.SetAlignment(unrealsdk.make_struct("Vector2D", X=0.5, Y=1.0))
        tag.icon_widget = WeakPointer(image)
    loc = pawn.K2_GetActorLocation()
    head = unrealsdk.make_struct("Vector", X=loc.X, Y=loc.Y, Z=loc.Z + ICON_HEIGHT)
    lib = unrealsdk.find_class("WidgetLayoutLibrary").ClassDefaultObject
    result = lib.ProjectWorldLocationToWidgetPosition(pc, head, unrealsdk.make_struct("Vector2D"), False)
    values = result if isinstance(result, tuple) else (result,)
    on_screen = bool(values[0])
    position = next((v for v in values[1:] if hasattr(v, "X")), None)
    if not on_screen or position is None:
        image.SetVisibility(1)  # Collapsed
        return
    image.SetVisibility(3)
    image.Slot.SetPosition(position)


def remove_icon(tag: Tag) -> None:
    image = weak_get(tag.icon_widget)
    if image is not None and weak_get(state.get("icon_layer")) is not None:
        image.RemoveFromParent()
    tag.icon_widget = None


# endregion
# region Tick


def tick(generation: int) -> None:
    if generation != alive[0]:
        return
    try:
        update()
    except Exception:  # noqa: BLE001
        report("Update failed")
    run_on_game_thread(lambda: tick(generation))


def update() -> None:
    now = time.monotonic()
    tags = live_tags(now)
    widget = weak_get(state.get("widget"))
    if not tags:
        capture = weak_get(state["capture"])
        if capture is not None:
            capture.bCaptureEveryFrame = False
        if widget is not None:
            widget.SetVisibility(1)
        return
    pc = find_controller()
    if pc is None or not ensure_glow(pc):
        return
    if now >= state.get("next_layer_check", 0.0):
        # Rebuild the HUD layer if it ended up on a HUD that isn't on screen
        state["next_layer_check"] = now + 2.0
        layer = weak_get(state.get("widget"))
        if layer is not None and widget_size(layer) <= 0 and state.get("layer_built", now) < now - 1.0:
            destroy_glow()
            if not ensure_glow(pc):
                return
    capture = weak_get(state["capture"])
    if len(tags) != state.get("captured_count"):
        state["captured_count"] = len(tags)
        update_capture_list()
    follow_camera(pc, capture)
    capture.bCaptureEveryFrame = True
    update_mask(pc)
    weak_get(state["widget"]).SetVisibility(3)
    for tag in tags:
        update_icon(pc, tag)


# endregion


def on_enable() -> None:
    alive[0] += 1
    generation = alive[0]
    run_on_game_thread(lambda: tick(generation))


def on_disable() -> None:
    alive[0] += 1
    destroy_glow()
    state["tags"] = {}


mod = build_mod(on_enable=on_enable, on_disable=on_disable)
