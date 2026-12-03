"""
Enemy Tagging - aim at an enemy with the binoculars and press the attachments button (the mouse
thumb button by default, rebindable) to tag them. Tagged enemies glow red, through walls, and show their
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
from mods_base import SpinnerOption, build_mod, keybind
from unrealsdk import logging
from unrealsdk.hooks import Type, add_hook, remove_hook
from unrealsdk.unreal import UObject, WeakPointer, WrappedStruct

LOG = "[Enemy Tagging]"

# How close to the crosshair an enemy has to be: an angle, or this many metres at their distance
AIM_ANGLE = 2.0
AIM_RADIUS = 1.2
MAX_RANGE = 1500.0  # m
PRESS_DEBOUNCE = 0.4
# How far into aiming down sights you have to be (0-1)
ADS_THRESHOLD = 0.8
# How often (s) to look for a newly drawn weapon's aiming object, at most
ADS_RESCAN = 3.0
# How long after you spawn (s) to get the slow one-off setup done
WARM_UP_DELAY = 2.0

GLOW_COLOR = (1.0, 0.12, 0.08)
# The capture renders at this fraction of the screen's resolution
CAPTURE_SCALE = 0.5
# The capture is the expensive part - it's only redone every this many frames, with the glow slid
# to follow the camera in between
CAPTURE_EVERY = 1
# Halo: the silhouette spread outwards in rings at these offsets (capture pixels - the capture is
# smaller than the screen), each ring this strong, so it fades out with distance
HALO_RINGS = ((0.6, 1.0), (1.2, 0.55), (2.0, 0.22))
HALO_DIRECTIONS = 8
HALO_OPACITY = 0.95
FILL_OPACITY = 0.3
# The fast glow adds its rings up, so each is much weaker: solid right at the edge, then a quick
# fade, for a thin soft outline
FAST_HALO_RINGS = ((0.75, 0.3), (1.5, 0.12), (2.25, 0.05))
FAST_HALO_OPACITY = 0.85
# The fast glow's fill (drawn by a material, which comes out stronger for the same value)
FAST_FILL_OPACITY = 0.07
# Behind-wall test: the enemies-only capture and a capture of everything are compared pixel by
# pixel - where they differ, something's in front of the enemy. The difference is scaled by this
# (small enough that the sums of colours stay under 1), then boosted to a solid mask.
OCCLUDE_SCALE = 0.3
OCCLUDE_BOOST = 60.0
# The capture of everything only draws this far past the farthest tagged enemy (cm)
OCCLUDE_MARGIN = 300.0
LATE_HOOK_LIMIT = 6
# Past this far into aiming with the binoculars, you're looking through them
BINOCULAR_VIEW_ALPHA = 0.3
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
    "DirectLighting",
    "DirectionalLights",
    "PointLights",
    "SpotLights",
    "RectLights",
    "ShadowFrustums",
    "Tonemapper",
    "ColorGrading",
    "Vignette",
    "DepthOfField",
    "SeparateTranslucency",
    "VolumetricLightmap",
    "IndirectLightingCache",
    "LightShafts",
    "HighResScreenshotMask",
    "HMDDistortion",
    "Refraction",
    "SubsurfaceScattering",
    "Hair",
    "InstancedFoliage",
    "InstancedGrass",
    "Landscape",
    "Paper2DSprites",
    "TextRender",
    "Widget",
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
        # Where they were when the last capture was taken
        self.last_point: tuple[float, float, float] | None = None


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
icon_cache: dict[str, WeakPointer] = {}
reported: set[str] = set()
# Counters, for diagnosing
stats = {"ticks": 0, "captures": 0, "draws": 0, "late": 0, "early": 0}
# Slowest times (ms) seen for each part of the work, for tracking down hitches
slowest: dict[str, float] = {}


class timed:
    """Records how long a block takes in `slowest` (if it's the slowest so far)."""

    def __init__(self, name: str) -> None:
        self.name = name

    def __enter__(self) -> None:
        self.start = time.perf_counter()

    def __exit__(self, *_: Any) -> None:
        ms = (time.perf_counter() - self.start) * 1000
        if ms > slowest.get(self.name, 0.0):
            slowest[self.name] = ms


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
    """
    Whether an enemy is alive. (Their controller isn't a reliable sign - a dead enemy's body can
    keep it. The dead pawn also stays standing where it died, hidden from the main view, so a dead
    tagged enemy would leave a frozen silhouette behind.)
    """
    if pawn is None or pawn.Controller is None:
        return False
    try:
        for health in pawn.K2_GetComponentsByClass(unrealsdk.find_class("HealthComponent")):
            dead = health.GetIsDead()
            if isinstance(dead, tuple):
                dead = dead[0]
            if dead:
                return False
    except Exception:  # noqa: BLE001
        pass
    return True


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


def level_actors(pc: UObject, class_name: str) -> list[UObject]:
    """Actors of a class in the level (going through the level's actors, not every object)."""
    statics = unrealsdk.find_class("GameplayStatics").ClassDefaultObject
    result = statics.GetAllActorsOfClass(pc, unrealsdk.find_class(class_name), [])
    values = result if isinstance(result, tuple) else (result,)
    for value in values:
        if value is not None and value is not Ellipsis and not isinstance(value, (bool, int, float)):
            try:
                return [a for a in value if a is not None]
            except TypeError:
                continue
    return []


def aimed_enemy(pc: UObject) -> UObject | None:
    """The enemy nearest the middle of the screen, if they're close enough to it and in sight."""
    cam = pc.PlayerCameraManager
    origin = cam.GetCameraLocation()
    rot = cam.GetCameraRotation()
    pitch, yaw = math.radians(rot.Pitch), math.radians(rot.Yaw)
    forward = (math.cos(pitch) * math.cos(yaw), math.cos(pitch) * math.sin(yaw), math.sin(pitch))

    best: tuple[float, UObject] | None = None
    for ctrl in level_actors(pc, "AIController"):
        pawn = ctrl.Pawn
        if not is_alive(pawn):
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


def in_sight(pc: UObject, origin: Any, pawn: UObject, height: float = 30.0) -> bool:
    """Whether nothing solid is between the camera and the enemy (at a height above their middle)."""
    try:
        target = pawn.K2_GetActorLocation()
        lib = unrealsdk.find_class("KismetSystemLibrary").ClassDefaultObject
        result = lib.LineTraceSingle(
            pc,
            origin,
            unrealsdk.make_struct("Vector", X=target.X, Y=target.Y, Z=target.Z + height),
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


def try_tag() -> None:
    now = time.monotonic()
    if now - state["last_press"] < PRESS_DEBOUNCE:
        return
    try:
        pc = find_controller()
        if pc is None:
            return
        state["last_press"] = now
        pawn = aimed_enemy(pc)
        if pawn is None:
            return
        key = pawn._path_name()
        existing = state["tags"].get(key)
        if existing is not None:
            # Tagging again just restarts the timer
            existing.expires = tag_expiry(now)
            return
        state["tags"][key] = Tag(pawn, tag_expiry(now))
        update_capture_list()
    except Exception:  # noqa: BLE001
        report("Couldn't tag an enemy")


def holding_binoculars() -> bool:
    """Whether the player has the binoculars out (they're only drawn while held)."""
    pc = find_controller()
    if pc is None or pc.Pawn is None:
        return False
    # (Everything you carry is attached to you - looked through rather than searching every object)
    for actor in attached_actors(pc.Pawn):
        try:
            if actor.Class.Name.startswith("BP_M1050_LRF_Binoculars") and actor.WasRecentlyRendered(0.25):
                return True
        except Exception:  # noqa: BLE001
            continue
    return False


# The game's own events for the attachments button don't fire reliably for the binoculars, so the
# key is watched directly - set it to whatever the attachments button is bound to
@keybind(
    "Tag Enemy",
    "ThumbMouseButton",
    description=(
        "With the binoculars out, tags the enemy you're aiming at. Defaults to the game's "
        "attachments button (the back thumb button on the mouse) - change it if you've rebound that."
    ),
)
def tag_key() -> None:
    with timed("tag key"):
        if holding_binoculars() and aiming():
            try_tag()


def ads_objects(rescan: bool = False) -> list[UObject]:
    """
    The player's first-person aiming objects. Searching every object in the game for them takes
    long enough to hitch, so they're remembered. They're only searched for again when none are
    known (at most every few seconds), or - when tagging - if none of the known ones is aiming (a
    newly drawn weapon can bring its own).
    """
    found = [ads for ads in (w() for w in state.get("ads", [])) if ads is not None]
    now = time.monotonic()
    if found and not (rescan and not any(float(getattr(ads, "AimAlpha", 0.0)) > ADS_THRESHOLD for ads in found)):
        return found
    if now < state.get("ads_scanned", -100.0) + ADS_RESCAN:
        return found
    state["ads_scanned"] = now
    found = [ads for ads in unrealsdk.find_all("FirstPersonWeaponADS", exact=False) if not ads.Name.startswith("Default__")]
    state["ads"] = [WeakPointer(ads) for ads in found]
    return found


def aim_alpha(rescan: bool = False) -> float:
    """How far into aiming down sights the player is (0-1, 0 if unknown)."""
    best = 0.0
    for ads in ads_objects(rescan):
        try:
            best = max(best, float(ads.AimAlpha))
        except Exception:  # noqa: BLE001
            continue
    return best


def aiming() -> bool:
    """Whether the player is aiming down sights (looking through the binoculars)."""
    if not ads_objects(rescan=True):
        if "no ads" not in reported:
            reported.add("no ads")
            logging.warning(f"{LOG} Couldn't find the aiming component - tagging without needing to aim")
        return True
    return aim_alpha(rescan=True) > ADS_THRESHOLD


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
    # Only the alpha of these matters - the colour comes from the HUD images' tint
    mask = first(krl.CreateRenderTarget2D(pawn, w, h, 2, color(1, 1, 1, 0), False, False))  # RGBA8
    spread = first(krl.CreateRenderTarget2D(pawn, w, h, 2, color(1, 1, 1, 1), False, False))
    halo = first(krl.CreateRenderTarget2D(pawn, w, h, 2, color(1, 1, 1, 0), False, False))
    capture = first(
        pawn.AddComponentByClass(
            unrealsdk.find_class("SceneCaptureComponent2D"), False, unrealsdk.make_struct("Transform"), False,
        ),
    )
    if target is None or mask is None or spread is None or halo is None or capture is None:
        return False
    capture.TextureTarget = target
    # Fast: depth only, rendered as part of the main view (far cheaper than a separate render) -
    # the enemies come out bright on black, and the game's radial menu material turns that into
    # a shape on the HUD. The full-quality capture is the fallback if that material's missing.
    # The fill shows a copy of the capture made alongside the halo, so both are from the same frame
    # (the capture itself can be a frame newer, which made the halo slip off the silhouette)
    fill_copy = first(krl.CreateRenderTarget2D(pawn, w, h, 2, color(0, 0, 0, 0), False, False))
    # The fill only covers the parts of enemies that something's in front of: a second capture, of
    # everything (except you), which matches the enemies-only one wherever an enemy can be seen
    world_target = first(krl.CreateRenderTarget2D(pawn, w, h, 6, color(0, 0, 0, 1), False, False))
    world_capture = first(
        pawn.AddComponentByClass(
            unrealsdk.find_class("SceneCaptureComponent2D"), False, unrealsdk.make_struct("Transform"), False,
        ),
    )
    # Working textures for the comparison (see update_mask), and the masked fill that's shown
    diff_a, diff_b, diff_c, diff_d = (
        first(krl.CreateRenderTarget2D(pawn, w, h, 6, color(1, 1, 1, 1), False, False)) for _ in range(4)
    )
    occluded = first(krl.CreateRenderTarget2D(pawn, w, h, 2, color(0, 0, 0, 1), False, False))
    fill_tex = first(krl.CreateRenderTarget2D(pawn, w, h, 2, color(0, 0, 0, 0), False, False))
    diff_mats = None
    if None not in (world_target, diff_a, diff_b, diff_c, diff_d, occluded, fill_tex):
        black = (0.0, 0.0, 0.0)
        diff_mats = (
            # (A third, since it takes off the whole sum from each of the three colour channels)
            make_shape_material(pc, target, OCCLUDE_SCALE / 3.0, black),
            make_shape_material(pc, world_target, OCCLUDE_SCALE / 3.0, black),
            make_shape_material(pc, diff_a, 1.0 / 3.0, black),
            make_shape_material(pc, diff_b, 1.0 / 3.0, black),
        )
        if None in diff_mats:
            diff_mats = None
    fill_mat = make_shape_material(pc, fill_tex, FAST_FILL_OPACITY) if fill_tex is not None else None
    # Your own arms and gun: a third depth capture of just you, turned into a texture that's white
    # except where they are, which the halo and fill are multiplied by so they stay behind them
    view_target = first(krl.CreateRenderTarget2D(pawn, w, h, 6, color(0, 0, 0, 1), False, False))
    view_cut = first(krl.CreateRenderTarget2D(pawn, w, h, 2, color(1, 1, 1, 1), False, False))
    view_cut_mat = make_shape_material(pc, view_target, 1.0, (0.0, 0.0, 0.0)) if view_target is not None else None
    view_capture = None
    if view_target is not None and view_cut is not None and view_cut_mat is not None:
        view_capture = first(
            pawn.AddComponentByClass(
                unrealsdk.find_class("SceneCaptureComponent2D"), False, unrealsdk.make_struct("Transform"), False,
            ),
        )
    # Your arms are drawn by the game's first-person rendering, with their own field of view, so
    # they get their own capture using that field of view
    arms_target = first(krl.CreateRenderTarget2D(pawn, w, h, 6, color(0, 0, 0, 1), False, False))
    arms_cut_mat = make_shape_material(pc, arms_target, 1.0, (0.0, 0.0, 0.0)) if arms_target is not None else None
    arms_capture = None
    if view_capture is not None and arms_cut_mat is not None:
        arms_capture = first(
            pawn.AddComponentByClass(
                unrealsdk.find_class("SceneCaptureComponent2D"), False, unrealsdk.make_struct("Transform"), False,
            ),
        )
    halo_mat = make_shape_material(pc, spread, FAST_HALO_OPACITY)
    # Black silhouette, drawn over white: gives a texture that's white everywhere except where the
    # enemies are - used to cut them out of the halo
    cutout_mat = make_shape_material(pc, fill_copy, 1.0, (0.0, 0.0, 0.0)) if fill_copy is not None else None
    cutout = first(krl.CreateRenderTarget2D(pawn, w, h, 2, color(1, 1, 1, 1), False, False))
    fast = (
        fill_mat is not None
        and halo_mat is not None
        and cutout_mat is not None
        and cutout is not None
        and world_capture is not None
        and diff_mats is not None
    )
    if fast:
        try:
            for cap in (capture, world_capture):
                cap.CaptureSource = 5
                cap.bRenderInMainRenderer = True
            world_capture.TextureTarget = world_target
        except Exception:  # noqa: BLE001
            fast = False
    if view_capture is not None:
        try:
            if not fast:
                raise RuntimeError
            view_capture.CaptureSource = 5
            view_capture.bRenderInMainRenderer = True
            view_capture.TextureTarget = view_target
        except Exception:  # noqa: BLE001
            view_capture.K2_DestroyComponent(view_capture)
            view_capture = None
    if arms_capture is not None:
        try:
            if view_capture is None:
                raise RuntimeError
            arms_capture.CaptureSource = 5
            arms_capture.bRenderInMainRenderer = True
            arms_capture.TextureTarget = arms_target
        except Exception:  # noqa: BLE001
            arms_capture.K2_DestroyComponent(arms_capture)
            arms_capture = None
    if not fast:
        fill_mat = halo_mat = None
        capture.CaptureSource = 0  # Scene colour, with the capture alpha marking where enemies are
        if world_capture is not None:
            world_capture.K2_DestroyComponent(world_capture)
            world_capture = None
    # Only the silhouette matters - skip lighting, shadows, GI, post processing and the rest, which
    # would otherwise make the capture cost nearly as much as the main view
    flags = []
    for name in CAPTURE_FLAGS_OFF:
        flags.append(unrealsdk.make_struct("EngineShowFlagsSetting", ShowFlagName=name, Enabled=False))
    for cap in (capture, world_capture, view_capture, arms_capture):
        if cap is None:
            continue
        cap.PrimitiveRenderMode = 2  # Only what's in the show-only list
        cap.bCaptureEveryFrame = False
        cap.bCaptureOnMovement = False
        cap.bAlwaysPersistRenderingState = True
        cap.ShowFlagSettings = flags
    if world_capture is not None:
        world_capture.PrimitiveRenderMode = 1  # Everything (minus the hidden list - you)
    state["capture"] = WeakPointer(capture)
    state["target"] = WeakPointer(target)
    state["mask"] = WeakPointer(mask)
    state["spread"] = WeakPointer(spread)
    state["halo"] = WeakPointer(halo)
    state["fast"] = fast
    state["cutout"] = WeakPointer(cutout) if cutout is not None else None
    state["fill_copy"] = WeakPointer(fill_copy) if fill_copy is not None else None
    state["cutout_mat"] = WeakPointer(cutout_mat) if cutout_mat is not None else None
    state["world_capture"] = WeakPointer(world_capture) if world_capture is not None else None
    state["world_target"] = WeakPointer(world_target) if world_target is not None else None
    state["diff"] = (
        [WeakPointer(t) for t in (diff_a, diff_b, diff_c, diff_d, occluded, fill_tex)] if diff_mats else None
    )
    state["diff_mats"] = [WeakPointer(m) for m in diff_mats] if diff_mats else None
    state["view_capture"] = WeakPointer(view_capture) if view_capture is not None else None
    state["view_cut"] = WeakPointer(view_cut) if view_capture is not None else None
    state["view_cut_mat"] = WeakPointer(view_cut_mat) if view_capture is not None else None
    state["arms_capture"] = WeakPointer(arms_capture) if arms_capture is not None else None
    state["arms_cut_mat"] = WeakPointer(arms_cut_mat) if arms_capture is not None else None
    state["mask_size"] = (w, h)
    state["draws"] = Draws(w, h)
    update_capture_list()

    widget = make_widget(
        pc, fill_mat or mask, halo_mat or halo, [
            mask, halo, cutout, cutout_mat, fill_copy, world_target, view_target, view_cut, view_cut_mat,
            arms_target, arms_cut_mat,
            diff_a, diff_b, diff_c, diff_d, occluded, fill_tex, *(diff_mats or ()),
        ],
    )
    if widget is None:
        return False
    state["widget"] = WeakPointer(widget)
    if not late_hooks:
        # (Searching the widgets is slow - done once, the hooks stay for later levels)
        add_late_hooks()
    return True


def hud_content() -> UObject | None:
    """
    The in-game HUD's main overlay (it hides along with the HUD, e.g. in menus). The widget
    blueprint's own template tree has one too - the live HUD is the one created at runtime.
    """
    for bars in unrealsdk.find_all("W_StaminaAndHealthBars_C", exact=False):
        if bars.Name.startswith("Default__") or not bars._path_name().startswith("/Engine/Transient"):
            continue
        content = bars.GetParent()
        if content is None or not hasattr(content, "AddChildToOverlay"):
            continue
        try:
            # Leftovers from earlier levels belong to a player controller that's gone
            owner = bars.GetOwningPlayer()
            if owner is not None and owner != find_controller():
                continue
        except Exception:  # noqa: BLE001
            pass
        return content
    return None


def make_widget(_pc: UObject, mask: UObject, halo: UObject, extra: list[UObject | None]) -> UObject | None:
    """A full-screen layer on the HUD showing the halo and the fill, plus the icons."""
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

    glow_images: list[WeakPointer] = []

    def add_layer(texture: UObject, opacity: float) -> None:
        image = unrealsdk.construct_object("Image", tree)
        glow_images.append(WeakPointer(image))
        if texture.Class.Name.startswith("MaterialInstance"):
            # The material has the colour and opacity built in
            image.SetBrushFromMaterial(texture)
            image.SetColorAndOpacity(color(1, 1, 1, 1))
        else:
            image.SetBrushResourceObject(texture)
            image.SetColorAndOpacity(color(*GLOW_COLOR, opacity))
        image.SetVisibility(3)
        layer = canvas.AddChildToCanvas(image)
        layer.SetAnchors(full)
        layer.SetOffsets(unrealsdk.make_struct("Margin", Left=0.0, Top=0.0, Right=0.0, Bottom=0.0))

    add_layer(mask, FILL_OPACITY)
    add_layer(halo, HALO_OPACITY)
    # The spread texture is never shown, but something has to reference it or the garbage collector
    # takes it (the mod's own references don't count)
    for kept in (state["spread"](), *extra):
        if kept is None:
            continue
        keeper = unrealsdk.construct_object("Image", tree)
        keeper.SetBrushResourceObject(kept)
        keeper.SetVisibility(1)  # Collapsed
        canvas.AddChildToCanvas(keeper)

    icons = unrealsdk.construct_object("CanvasPanel", tree)
    icon_slot = canvas.AddChildToCanvas(icons)
    icon_slot.SetAnchors(full)
    icon_slot.SetOffsets(unrealsdk.make_struct("Margin", Left=0.0, Top=0.0, Right=0.0, Bottom=0.0))
    state["icon_layer"] = WeakPointer(icons)
    state["glow_images"] = glow_images
    state["widget_parent"] = WeakPointer(content)
    return canvas


CONVERTER = "/Game/ThirdParty/GenericRadialMenus/Materials/M_RadialMenu_Inst.M_RadialMenu_Inst"


def make_shape_material(
    pc: UObject,
    texture: UObject,
    opacity: float,
    rgb: tuple[float, float, float] = GLOW_COLOR,
) -> UObject | None:
    """
    A HUD material (the game's radial menu one) that uses a texture's brightness as its opacity:
    fed a picture that's bright where the enemies are and black elsewhere, it draws them as a
    solid shape in the glow colour and leaves everything else clear.
    """
    base = load_object(CONVERTER)
    if base is None:
        return None
    try:
        klib = unrealsdk.find_class("KismetMaterialLibrary").ClassDefaultObject
        mid = klib.CreateDynamicMaterialInstance(pc, base, "None", 0)
        glow = color(*rgb)
        for name in ("InnerRingColor", "OuterRingColor", "RingMainColor", "UnhighlightColor"):
            mid.SetVectorParameterValue(name, glow)
        # (The same settings that drew a clean silhouette in testing)
        for name, value in (("MainOpacity", opacity), ("UnhighlightedOpacity", opacity), ("Segments", 1.0)):
            mid.SetScalarParameterValue(name, value)
        mid.SetTextureParameterValue("RadialTexture", texture)
        return mid
    except Exception:  # noqa: BLE001
        report("Couldn't set up the fast glow")
        return None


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
    for key in ("world_capture", "view_capture", "arms_capture"):
        extra_capture = weak_get(state.get(key))
        if extra_capture is not None:
            try:
                extra_capture.K2_DestroyComponent(extra_capture)
            except Exception:  # noqa: BLE001
                pass
    restore_owner_see()
    for key in (
        "widget", "widget_parent", "capture", "target", "mask", "spread", "halo", "icon_layer", "cutout",
        "cutout_mat", "fill_copy", "world_capture", "world_target", "diff", "diff_mats", "view_capture",
        "view_cut", "view_cut_mat", "arms_capture", "arms_cut_mat",
    ):
        state[key] = None
    state["pending_mask"] = False
    state["glow_images"] = []
    state.pop("captured_rot", None)

    for tag in state["tags"].values():
        tag.icon_widget = None


def restore_owner_see() -> None:
    for weak in state.pop("owner_see_lifted", []):
        part = weak()
        if part is not None:
            try:
                part.SetOnlyOwnerSee(True)
            except Exception:  # noqa: BLE001
                pass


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
    with timed("capture list"):
        refresh_capture_list()


def refresh_capture_list() -> None:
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
    view_capture = weak_get(state.get("view_capture"))
    world_capture = weak_get(state.get("world_capture"))
    pc = find_controller()
    pawn = pc.Pawn if pc is not None else None
    if pawn is not None:
        you = [pawn, *attached_actors(pawn)]
        if view_capture is not None:
            parts = first_person_parts(you)
            arms = [part for part in parts if is_first_person_rendered(part)]
            view_capture.ShowOnlyActors = []
            view_capture.ShowOnlyComponents = [part for part in parts if not is_first_person_rendered(part)]
            arms_capture = weak_get(state.get("arms_capture"))
            if arms_capture is not None:
                arms_capture.ShowOnlyActors = []
                arms_capture.ShowOnlyComponents = arms
            # Your arms are set to only be seen by you, and the captures don't count as you, so they
            # never showed up in them. Nobody else ever looks through your eyes, so that's lifted
            # while anything's tagged (and put back afterwards).
            fixed = state.setdefault("owner_see_lifted", [])
            for part in parts:
                try:
                    if part.bOnlyOwnerSee:
                        part.SetOnlyOwnerSee(False)
                        fixed.append(WeakPointer(part))
                except Exception:  # noqa: BLE001
                    continue
        if world_capture is not None:
            world_capture.HiddenActors = you


def first_person_parts(actors: list[UObject]) -> list[UObject]:
    """
    The parts of you that you actually see in first person. The capture doesn't skip the ones
    hidden from your own view (your head, which sits right on the camera) or switched off (gear
    that's stowed), so they're left out here.
    """
    primitive = unrealsdk.find_class("MeshComponent")
    parts: list[UObject] = []
    for actor in actors:
        try:
            if actor.bHidden:
                continue
            found = actor.K2_GetComponentsByClass(primitive)
        except Exception:  # noqa: BLE001
            continue
        for component in found if not isinstance(found, tuple) else found[0]:
            try:
                if component is None or component.bOwnerNoSee or component.bHiddenInGame:
                    continue
                if not component.IsVisible() or component.Name.startswith("InteractionMesh"):
                    continue
            except Exception:  # noqa: BLE001
                continue
            parts.append(component)
    return parts


def is_first_person_rendered(component: UObject) -> bool:
    try:
        return int(component.FirstPersonPrimitiveType) != 0
    except Exception:  # noqa: BLE001
        return False


def first_person_fov(pc: UObject) -> float:
    """The field of view the game draws your arms with (the normal one if it doesn't have its own)."""
    pawn = pc.Pawn
    cameras = state.get("fp_cameras")
    if cameras is None or state.get("fp_cameras_pawn") is not pawn:
        found = pawn.K2_GetComponentsByClass(unrealsdk.find_class("CameraComponent")) if pawn is not None else []
        cameras = [WeakPointer(c) for c in (found if not isinstance(found, tuple) else found[0]) if c is not None]
        state["fp_cameras"] = cameras
        state["fp_cameras_pawn"] = pawn
    for weak in cameras:
        camera = weak()
        if camera is None:
            continue
        try:
            if camera.IsActive() and camera.bEnableFirstPersonFieldOfView:
                return float(camera.FirstPersonFieldOfView)
        except Exception:  # noqa: BLE001
            continue
    return pc.PlayerCameraManager.GetFOVAngle()


def view_cut_wanted() -> bool:
    """
    Whether to keep the glow behind your arms and gear. Not while looking through the binoculars:
    the view through them replaces your arms, but the capture still sees the binoculars in front
    of your face, which would hide the glow in the middle of the screen. Checked a few times a
    second (finding the objects is slow).
    """
    now = time.monotonic()
    if now >= state.get("next_view_check", 0.0):
        state["next_view_check"] = now + 0.2
        state["view_wanted"] = not (aim_alpha() > BINOCULAR_VIEW_ALPHA and holding_binoculars())
    return state.get("view_wanted", True)


# The glow textures can only be built from the captures a frame after they're taken (the game
# draws them later in the frame than the mod can get at them - the late build above doesn't get
# past that), so what's shown was seen from where the camera was last frame. To keep it on the
# enemies while you move, it's slid by however far that view change moves them on screen.
def camera_now(pc: UObject) -> tuple[tuple[float, float, float], tuple[float, float, float], float]:
    cam = pc.PlayerCameraManager
    loc, rot = cam.GetCameraLocation(), cam.GetCameraRotation()
    return (loc.X, loc.Y, loc.Z), (rot.Pitch, rot.Yaw, rot.Roll), float(cam.GetFOVAngle())


def project(
    point: tuple[float, float, float],
    camera: tuple[tuple[float, float, float], tuple[float, float, float], float],
    width: float,
    height: float,
) -> tuple[float, float, float] | None:
    """
    Where a world point lands on screen (pixels) for a camera, and how big things at its distance
    look (pixels per cm), or None if it's behind the camera.
    """
    (cx, cy, cz), (pitch, yaw, roll), fov = camera
    sp, cp = math.sin(math.radians(pitch)), math.cos(math.radians(pitch))
    sy, cy_ = math.sin(math.radians(yaw)), math.cos(math.radians(yaw))
    sr, cr = math.sin(math.radians(roll)), math.cos(math.radians(roll))
    forward = (cp * cy_, cp * sy, sp)
    right = (sr * sp * cy_ - cr * sy, sr * sp * sy + cr * cy_, -sr * cp)
    up = (-(cr * sp * cy_ + sr * sy), cy_ * sr - cr * sp * sy, cr * cp)
    d = (point[0] - cx, point[1] - cy, point[2] - cz)
    x = d[0] * forward[0] + d[1] * forward[1] + d[2] * forward[2]
    if x < 1.0:
        return None
    y = d[0] * right[0] + d[1] * right[1] + d[2] * right[2]
    z = d[0] * up[0] + d[1] * up[1] + d[2] * up[2]
    scale = (width / 2) / math.tan(math.radians(fov) / 2)
    return width / 2 + y / x * scale, height / 2 - z / x * scale, scale / x


def compensate_lag(pc: UObject, tags: list[Tag]) -> None:
    now_cam = camera_now(pc)
    last_cam = state.get("last_cam")
    state["last_cam"] = now_cam
    images = [w() for w in state.get("glow_images", [])]
    # The last view is scaled (things grow as you get closer or zoom in) and slid so the enemy
    # lands where it is now: shown = grow x old + shift
    shift = (0.0, 0.0)
    grow = 1.0
    if last_cam is not None:
        lib = unrealsdk.find_class("WidgetLayoutLibrary").ClassDefaultObject
        size = lib.GetViewportSize(pc)
        size = next((v for v in (size if isinstance(size, tuple) else (size,)) if hasattr(v, "X")), None)
        scale = lib.GetViewportScale(pc)
        if size is not None and size.X > 0 and scale:
            # Measured at the tagged enemy nearest the middle of the screen
            best: tuple[float, tuple[float, float], float] | None = None
            for tag in tags:
                pawn = weak_get(tag.pawn)
                if pawn is None:
                    continue
                loc = pawn.K2_GetActorLocation()
                point = (loc.X, loc.Y, loc.Z)
                # (Where they were last frame too - they move as well)
                last_point = tag.last_point or point
                now_pos = project(point, now_cam, size.X, size.Y)
                last_pos = project(last_point, last_cam, size.X, size.Y)
                if now_pos is None or last_pos is None:
                    continue
                off_middle = abs(now_pos[0] - size.X / 2) + abs(now_pos[1] - size.Y / 2)
                if best is None or off_middle < best[0]:
                    g = now_pos[2] / last_pos[2] if last_pos[2] > 0 else 1.0
                    best = (
                        off_middle,
                        ((now_pos[0] - g * last_pos[0]) / scale, (now_pos[1] - g * last_pos[1]) / scale),
                        g,
                    )
            if best is not None:
                shift = best[1]
                grow = best[2]
    for tag in tags:
        pawn = weak_get(tag.pawn)
        if pawn is not None:
            loc = pawn.K2_GetActorLocation()
            tag.last_point = (loc.X, loc.Y, loc.Z)
    transform = unrealsdk.make_struct(
        "WidgetTransform",
        Translation=unrealsdk.make_struct("Vector2D", X=shift[0], Y=shift[1]),
        Scale=unrealsdk.make_struct("Vector2D", X=grow, Y=grow),
        Shear=unrealsdk.make_struct("Vector2D", X=0.0, Y=0.0),
        Angle=0.0,
    )
    corner = unrealsdk.make_struct("Vector2D", X=0.0, Y=0.0)
    for image in images:
        if image is not None:
            image.SetRenderTransformPivot(corner)  # (Scaled from the top-left, as the sums assume)
            image.SetRenderTransform(transform)


def follow_camera(pc: UObject, capture: UObject) -> None:
    cam = pc.PlayerCameraManager
    capture.FOVAngle = cam.GetFOVAngle()
    capture.K2_SetWorldLocationAndRotation(
        cam.GetCameraLocation(), cam.GetCameraRotation(), False, unrealsdk.make_struct("HitResult"), False,
    )


# The glow textures are built from the captures, which the engine renders along with the main
# view - after the mod's per-frame update. Built in that update, they'd be made from the previous
# frame's capture and trail a frame behind. So they're built later, when the HUD's widgets tick
# (after the frame's view has been sent off to render); if that doesn't happen, the next update
# builds them instead.
LATE_HOOK_ID = "enemy_tagging_late_build"
late_hooks: list[str] = []


def on_late_tick(*_: Any) -> None:
    if not state.get("pending_mask"):
        return
    state["pending_mask"] = False
    pc = find_controller()
    if pc is None:
        return
    try:
        with timed("build"):
            update_mask(pc)
        stats["late"] += 1
    except Exception:  # noqa: BLE001
        report("Couldn't build the glow")


def add_late_hooks() -> None:
    """Hooks the Tick of the live HUD widgets that have one (a few, in case some are hidden)."""
    user_widget = unrealsdk.find_class("UserWidget")
    seen: set[str] = set()
    for widget in unrealsdk.find_all("UserWidget", exact=False):
        if len(late_hooks) >= LATE_HOOK_LIMIT:
            break
        try:
            if widget.Name.startswith("Default__") or not widget._path_name().startswith("/Engine/Transient"):
                continue
            cls = widget.Class
            path = cls._path_name()
            if path in seen:
                continue
            seen.add(path)
            func = cls._find("Tick")
            if func is None or func.Outer == user_widget or not widget.IsVisible():
                continue
            name = func._path_name()
            if name in late_hooks:
                continue
            add_hook(name, Type.POST, LATE_HOOK_ID, on_late_tick)
            late_hooks.append(name)
        except Exception:  # noqa: BLE001
            continue


def remove_late_hooks() -> None:
    for name in late_hooks:
        try:
            remove_hook(name, Type.POST, LATE_HOOK_ID)
        except Exception:  # noqa: BLE001
            pass
    late_hooks.clear()


class Draws:
    """The structs the glow draws reuse every frame (building them is the slow part in Python)."""

    def __init__(self, w: int, h: int) -> None:
        def vec(x: float, y: float) -> WrappedStruct:
            return unrealsdk.make_struct("Vector2D", X=x, Y=y)

        self.size = vec(float(w), float(h))
        self.zero = vec(0.0, 0.0)
        self.one = vec(1.0, 1.0)
        self.pivot = vec(0.5, 0.5)
        self.full = color(1, 1, 1, 1)
        self.clear = color(1, 1, 1, 1)
        self.context = unrealsdk.make_struct("DrawToRenderTargetContext")
        self.screen_size = vec(0.0, 0.0)
        self.spread: list[tuple[WrappedStruct, WrappedStruct]] = []
        for radius, strength in HALO_RINGS:
            for i in range(HALO_DIRECTIONS):
                a = 2 * math.pi * (i + 0.5 * (radius > HALO_RINGS[0][0])) / HALO_DIRECTIONS
                self.spread.append((vec(math.cos(a) * radius, math.sin(a) * radius), color(1, 1, 1, strength)))
        self.krl = unrealsdk.find_class("KismetRenderingLibrary").ClassDefaultObject
        # For the fast halo (additive): each ring adds its strength of brightness, then the result
        # is multiplied by the cutout (white except where the enemies are)
        self.black = color(0, 0, 0, 0)
        self.scale = color(OCCLUDE_SCALE, OCCLUDE_SCALE, OCCLUDE_SCALE, 1.0)
        self.boost = color(OCCLUDE_BOOST, OCCLUDE_BOOST, OCCLUDE_BOOST, 1.0)
        self.spread_add: list[tuple[WrappedStruct, WrappedStruct]] = []
        for radius, strength in FAST_HALO_RINGS:
            for i in range(HALO_DIRECTIONS):
                a = 2 * math.pi * (i + 0.5 * (radius > FAST_HALO_RINGS[0][0])) / HALO_DIRECTIONS
                offset = vec(math.cos(a) * radius, math.sin(a) * radius)
                self.spread_add.append((offset, color(strength, strength, strength, 1.0)))


def draw_to(
    pc: UObject,
    target: UObject,
    draws: list[tuple[UObject, WrappedStruct, WrappedStruct]],
    clear: WrappedStruct | bool | None = None,
    blend: int = 6,
    then: list[tuple[UObject, WrappedStruct, WrappedStruct, int]] | None = None,
) -> None:
    """
    Clears a render target (white, alpha 1) and draws textures onto it with "alpha holdout"
    blending, which leaves the colour alone and multiplies the alpha by (1 - the drawn texture's
    alpha x the strength). Each draw is (texture, offset, strength as a colour's alpha).
    """
    cache: Draws = state["draws"]
    krl = cache.krl
    if clear is not False:
        krl.ClearRenderTarget2D(pc, target, clear if clear is not None else cache.clear)
    result = krl.BeginDrawCanvasToRenderTarget(pc, target, None, cache.screen_size, cache.context)
    values = result if isinstance(result, tuple) else (result,)
    canvas = next((v for v in values if isinstance(v, UObject)), None)
    context = next((v for v in values if isinstance(v, WrappedStruct) and not hasattr(v, "X")), None)
    if canvas is None or context is None:
        report("Couldn't draw the glow")
        return
    draw = canvas.K2_DrawTexture
    for texture, offset, strength in draws:
        draw(texture, offset, cache.size, cache.zero, cache.one, strength, blend, 0.0, cache.pivot)
    for texture, offset, strength, mode in then or []:
        draw(texture, offset, cache.size, cache.zero, cache.one, strength, mode, 0.0, cache.pivot)
    krl.EndDrawCanvasToRenderTarget(pc, context)
    stats["draws"] += 1


def update_mask(pc: UObject) -> None:
    """
    Builds the fill and halo textures from the latest capture, using only alpha holdout (multiply
    alpha by 1 - x), the one blend that works for this:
    - mask:   1 x (1 - capture alpha)                    = where the enemies are
    - spread: product over offsets of (1 - mask shifted)  = 1 - (enemies, spread outwards)
    - halo:   1 x (1 - spread) x (1 - mask)               = the spread-out part, minus the enemies
    """
    target, mask = weak_get(state["target"]), weak_get(state["mask"])
    spread, halo = weak_get(state.get("spread")), weak_get(state.get("halo"))
    if target is None or mask is None or spread is None or halo is None:
        # Something got garbage collected - start again
        destroy_glow()
        return
    cache: Draws = state["draws"]
    if state.get("fast"):
        # The fill shows the capture directly. For the halo: the capture spread outwards (added up
        # at offsets), then multiplied by the cutout to remove the enemies themselves
        cutout, cutout_mat = weak_get(state.get("cutout")), weak_get(state.get("cutout_mat"))
        fill_copy = weak_get(state.get("fill_copy"))
        if cutout is None or cutout_mat is None or fill_copy is None:
            destroy_glow()
            return
        draw_to(pc, fill_copy, [(target, cache.zero, cache.full)], clear=cache.black, blend=3)
        world_target = weak_get(state.get("world_target"))
        diff = [weak_get(t) for t in state.get("diff") or ()]
        mats = [weak_get(m) for m in state.get("diff_mats") or ()]
        if world_target is None or not diff or None in diff or not mats or None in mats:
            destroy_glow()
            return
        # Your arms and gun (white everywhere else), to keep the glow behind them
        behind_view: list[tuple[UObject, WrappedStruct, WrappedStruct, int]] = []
        view_cut, view_cut_mat = weak_get(state.get("view_cut")), weak_get(state.get("view_cut_mat"))
        if view_cut is not None and view_cut_mat is not None and state.get("view_this_frame"):
            cache.krl.ClearRenderTarget2D(pc, view_cut, cache.clear)
            cache.krl.DrawMaterialToRenderTarget(pc, view_cut, view_cut_mat)
            arms_cut_mat = weak_get(state.get("arms_cut_mat"))
            if arms_cut_mat is not None:
                cache.krl.DrawMaterialToRenderTarget(pc, view_cut, arms_cut_mat)
            behind_view.append((view_cut, cache.zero, cache.full, 4))
        build_fill(pc, target, world_target, fill_copy, diff, mats, behind_view)
        cache.krl.ClearRenderTarget2D(pc, cutout, cache.clear)
        cache.krl.DrawMaterialToRenderTarget(pc, cutout, cutout_mat)
        draw_to(pc, spread, [(fill_copy, offset, strength) for offset, strength in cache.spread_add],
                clear=cache.black, blend=3, then=[(cutout, cache.zero, cache.full, 4), *behind_view])
        return
    draw_to(pc, mask, [(target, cache.zero, cache.full)])
    draw_to(pc, spread, [(mask, offset, strength) for offset, strength in cache.spread])
    draw_to(pc, halo, [(spread, cache.zero, cache.full), (mask, cache.zero, cache.full)])


def build_fill(
    pc: UObject,
    target: UObject,
    world_target: UObject,
    fill_copy: UObject,
    diff: list[UObject],
    mats: list[UObject],
    behind_view: list[tuple[UObject, WrappedStruct, WrappedStruct, int]],
) -> None:
    """
    The fill: the enemies, only where something's in front of them. Where an enemy can be seen,
    the capture of everything shows exactly what the enemies-only capture does; where something
    covers them, it shows that instead. So the fill is where the two differ. Only adding,
    multiplying and the radial material (opacity = s x sum of the colour, clamped to 0-1) are
    available, so with k = OCCLUDE_SCALE and E, W the summed colours of the two captures:
    - a = 1 - kE/3 + kW/3,  b = 1 - kW/3 + kE/3    (1 where they match; per channel the material
      takes off kE/3 and the capture adds k x that channel, so the channels average to this)
    - c = 1 - min(1, a), d = 1 - min(1, b)          (one of them is k|E - W|/3, the other 0)
    - occluded = boost x (c + d), clamped           (1 where they differ, 0 where they match)
    - fill = enemies x occluded x (not your arms)
    """
    cache: Draws = state["draws"]
    krl = cache.krl
    diff_a, diff_b, diff_c, diff_d, occluded, fill_tex = diff
    mat_enemy, mat_world, mat_a, mat_b = mats
    for out, mat, add in ((diff_a, mat_enemy, world_target), (diff_b, mat_world, target)):
        krl.ClearRenderTarget2D(pc, out, cache.clear)
        krl.DrawMaterialToRenderTarget(pc, out, mat)
        draw_to(pc, out, [(add, cache.zero, cache.scale)], clear=False, blend=3)
    for out, mat in ((diff_c, mat_a), (diff_d, mat_b)):
        krl.ClearRenderTarget2D(pc, out, cache.clear)
        krl.DrawMaterialToRenderTarget(pc, out, mat)
    draw_to(pc, occluded, [(diff_c, cache.zero, cache.boost), (diff_d, cache.zero, cache.boost)],
            clear=cache.black, blend=3)
    draw_to(pc, fill_tex, [(fill_copy, cache.zero, cache.full)], clear=cache.black, blend=3,
            then=[(occluded, cache.zero, cache.full, 4), *behind_view])


FACTION_NAMES = {"BLUEFOR": "BlueFor", "GREYFOR": "GreyFor", "OPFOR": "OpFor", "FANG": "FANG"}


def preload_icons() -> None:
    """Finds every faction's icon in one go (searching for them is slow)."""
    setups = [s for s in unrealsdk.find_all("IRRFactionSetup", exact=False) if not s.Name.startswith("Default__")]
    for faction, name in FACTION_NAMES.items():
        icon = next((s.Icon for s in setups if faction in s.Name.upper() and s.Icon is not None), None)
        if icon is None:
            icon = load_object(f"{ICON_DIR}/{name}-Icon.{name}-Icon")
        if icon is not None:
            icon_cache[faction] = WeakPointer(icon)


def faction_icon(pawn: UObject) -> UObject | None:
    """The game's icon for an enemy's faction (from the faction data assets)."""
    try:
        faction = str(pawn.Faction.TagName).rsplit(".", 1)[-1].upper()
    except Exception:  # noqa: BLE001
        return None
    cached = icon_cache.get(faction)
    if cached is not None and cached() is not None:
        return cached()
    icon = None
    for setup in unrealsdk.find_all("IRRFactionSetup", exact=False):
        if setup.Name.startswith("Default__"):
            continue
        if faction and faction in setup.Name.upper() and setup.Icon is not None:
            icon = setup.Icon
            break
    if icon is None:
        name = FACTION_NAMES.get(faction)
        icon = load_object(f"{ICON_DIR}/{name}-Icon.{name}-Icon") if name else None
    if icon is not None:
        icon_cache[faction] = WeakPointer(icon)
    return icon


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
        stats["ticks"] += 1
        with timed("update"):
            update()
    except Exception:  # noqa: BLE001
        report("Update failed")
    finally:
        run_on_game_thread(lambda: tick(generation))


def shift_glow(offset: WrappedStruct) -> None:
    for weak in state.get("glow_images", []):
        image = weak()
        if image is not None:
            image.SetRenderTranslation(offset)


def turn_offset(pc: UObject) -> WrappedStruct:
    """How far (in HUD units) the last capture has to move to line up with where the camera's
    looking now."""
    pitch0, yaw0, fov0 = state["captured_rot"]
    rot = pc.PlayerCameraManager.GetCameraRotation()
    dyaw = (rot.Yaw - yaw0 + 180.0) % 360.0 - 180.0
    dpitch = rot.Pitch - pitch0
    # The HUD's units are screen pixels divided by the UI scale
    vx, _ = viewport_size(pc)
    try:
        scale = unrealsdk.find_class("WidgetLayoutLibrary").ClassDefaultObject.GetViewportScale(pc)
        scale = scale[0] if isinstance(scale, tuple) else scale
    except Exception:  # noqa: BLE001
        scale = 1.0
    w = vx / (scale or 1.0)
    focal = (w / 2) / math.tan(math.radians(fov0) / 2)
    return unrealsdk.make_struct(
        "Vector2D",
        X=-math.tan(math.radians(dyaw)) * focal,
        Y=math.tan(math.radians(dpitch)) * focal,
    )


def farthest(pc: UObject, tags: list[Tag]) -> float:
    """How far away the farthest tagged enemy is (cm)."""
    origin = pc.PlayerCameraManager.GetCameraLocation()
    best = 0.0
    for tag in tags:
        pawn = weak_get(tag.pawn)
        if pawn is None:
            continue
        loc = pawn.K2_GetActorLocation()
        dx, dy, dz = loc.X - origin.X, loc.Y - origin.Y, loc.Z - origin.Z
        best = max(best, math.sqrt(dx * dx + dy * dy + dz * dz))
    return best


def any_in_view(pc: UObject, tags: list[Tag]) -> bool:
    """Whether any tagged enemy is roughly in front of the camera (generously - part of them may
    be on screen even when their middle isn't)."""
    cam = pc.PlayerCameraManager
    origin = cam.GetCameraLocation()
    rot = cam.GetCameraRotation()
    pitch, yaw = math.radians(rot.Pitch), math.radians(rot.Yaw)
    forward = (math.cos(pitch) * math.cos(yaw), math.cos(pitch) * math.sin(yaw), math.sin(pitch))
    limit = math.cos(math.radians(min(85.0, cam.GetFOVAngle() / 2 + 20.0)))
    for tag in tags:
        pawn = weak_get(tag.pawn)
        if pawn is None:
            continue
        loc = pawn.K2_GetActorLocation()
        dx, dy, dz = loc.X - origin.X, loc.Y - origin.Y, loc.Z - origin.Z
        dist = math.sqrt(dx * dx + dy * dy + dz * dz)
        if dist < 300 or (dx * forward[0] + dy * forward[1] + dz * forward[2]) / dist > limit:
            return True
    return False


def warm_up(now: float) -> None:
    """
    Gets the slow one-off work done shortly after you spawn, a step per frame, instead of all at
    once on your first tag (which froze the game for a moment): building the glow, finding the
    aiming objects and faction icons, and drawing the glow once (the first draw sets up shaders).
    """
    pc = find_controller()
    if pc is None or pc.Pawn is None:
        return
    pawn = pc.Pawn
    if state.get("warm_pawn") is not pawn:
        state["warm_pawn"] = pawn
        state["warm_step"] = 0
        state["warm_at"] = now + WARM_UP_DELAY
        return
    step = state.get("warm_step", 0)
    if step > 3 or now < state.get("warm_at", 0.0):
        return
    state["warm_step"] = step + 1
    try:
        if step == 0:
            ensure_glow(pc)
        elif step == 1:
            ads_objects(rescan=True)
        elif step == 2:
            if weak_get(state.get("widget")) is not None:
                update_mask(pc)
        else:
            preload_icons()
    except Exception:  # noqa: BLE001
        report("Couldn't prepare the glow")


def update() -> None:
    now = time.monotonic()
    tags = live_tags(now)
    widget = weak_get(state.get("widget"))
    if not tags:
        if state.get("captured_count"):
            restore_owner_see()
        state["captured_count"] = 0
        if widget is not None:
            widget.SetVisibility(1)
        warm_up(now)
        return
    pc = find_controller()
    if pc is None:
        return
    with timed("ensure glow"):
        ready = ensure_glow(pc)
    if not ready:
        return
    capture = weak_get(state["capture"])
    if len(tags) != state.get("captured_count") or now >= state.get("next_list", 0.0):
        # (Also now and then - the enemies' attached gear changes)
        state["captured_count"] = len(tags)
        state["next_list"] = now + 1.0
        update_capture_list()
    if not any_in_view(pc, tags):
        # Nothing to draw - skip the capture (the expensive part) entirely
        weak_get(state["widget"]).SetVisibility(1)
        state["last_cam"] = None
        return
    layer = weak_get(state["widget"])
    if state.get("pending_mask"):
        # The late build didn't happen last frame - do it now
        state["pending_mask"] = False
        update_mask(pc)
        stats["early"] += 1
    fast = state.get("fast")
    state["frame"] = state.get("frame", 0) + 1
    if state["frame"] % CAPTURE_EVERY == 0 or "captured_rot" not in state:
        # Captured right here, with the camera as it is now, rather than by the engine at some
        # point in the frame - otherwise the glow trails a frame or two behind
        follow_camera(pc, capture)
        capture.CaptureScene()
        if fast:
            compensate_lag(pc, tags)
        world_capture = weak_get(state.get("world_capture"))
        if world_capture is not None:
            # Nothing past the enemies matters, and skipping it keeps this capture cheap
            world_capture.MaxViewDistanceOverride = farthest(pc, tags) + OCCLUDE_MARGIN
            follow_camera(pc, world_capture)
            world_capture.CaptureScene()
        view_capture = weak_get(state.get("view_capture"))
        state["view_this_frame"] = view_capture is not None and view_cut_wanted()
        if state["view_this_frame"]:
            follow_camera(pc, view_capture)
            view_capture.CaptureScene()
            arms_capture = weak_get(state.get("arms_capture"))
            if arms_capture is not None:
                follow_camera(pc, arms_capture)
                arms_capture.FOVAngle = first_person_fov(pc)
                arms_capture.CaptureScene()
        stats["captures"] += 1
        if fast:
            state["pending_mask"] = True
        else:
            update_mask(pc)
        cam = pc.PlayerCameraManager
        rot = cam.GetCameraRotation()
        state["captured_rot"] = (rot.Pitch, rot.Yaw, cam.GetFOVAngle())
        if not fast:
            # (The fast glow's slide is set by compensate_lag above)
            shift_glow(unrealsdk.make_struct("Vector2D", X=0.0, Y=0.0))
    else:
        # In between captures, slide the last one to follow the camera's turning
        shift_glow(turn_offset(pc))
    layer.SetVisibility(3)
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
    remove_late_hooks()
    state["tags"] = {}


mod = build_mod(on_enable=on_enable, on_disable=on_disable)
