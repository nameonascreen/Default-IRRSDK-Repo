"""
Enemy Tagging - aim at an enemy with the binoculars and press the attachments button (the one that
fires their laser rangefinder) to tag them. Tagged enemies glow red, through walls, and show their
faction's icon above their head, until the tag runs out.

The glow is done in screen space, the way Left 4 Dead does it, since the game can't compile new
shaders:
- a second camera follows yours and renders only the tagged enemies (so walls never hide them),
  into a texture where they come out bright and everything else black
- the HUD draws that texture over the screen additively: several slightly offset copies make a
  soft halo around each enemy, and one more on top fills their body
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
CAPTURE_SCALE = 0.5
# Halo: rings of copies at these offsets (screen pixels), each this bright
HALO_RINGS = ((2.0, 0.07), (4.0, 0.05), (7.0, 0.03))
HALO_DIRECTIONS = 8
FILL_INTENSITY = 0.28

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
        self.icon: WeakPointer | None = None
        self.icon_checked = False


state: dict[str, Any] = {
    "player": None,
    "tags": {},
    "last_press": 0.0,
    "capture": None,
    "target": None,
    "target_size": (0, 0),
    "drawn": 0.0,
    "warned_hud": False,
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
    for pc in unrealsdk.find_all("PlayerController", exact=False):
        if pc.Name.startswith("Default__"):
            continue
        try:
            if pc.IsLocalController() and pc.Pawn is not None:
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
        hit, info = result[0], result[1]
        if not hit:
            return True
        actor = info.HitObjectHandle.Actor if hasattr(info, "HitObjectHandle") else None
        if actor is None:
            actor = getattr(info, "Actor", None)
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
            del tags[key]
    return list(tags.values())


# endregion
# region Glow


def ensure_capture(pc: UObject) -> UObject | None:
    """The second camera, rendering just the tagged enemies into a texture."""
    capture = weak_get(state["capture"])
    pawn = pc.Pawn
    if capture is not None and capture.GetOwner() == pawn:
        return capture
    size = pc.GetViewportSize(0, 0)
    ints = [v for v in (size if isinstance(size, tuple) else (size,)) if isinstance(v, int)]
    vx, vy = (ints[-2], ints[-1]) if len(ints) >= 2 else (1920, 1080)  # noqa: PLR2004
    w, h = max(64, int(vx * CAPTURE_SCALE)), max(64, int(vy * CAPTURE_SCALE))

    krl = unrealsdk.find_class("KismetRenderingLibrary").ClassDefaultObject
    target = first(krl.CreateRenderTarget2D(pawn, w, h, 6, color(0, 0, 0, 0), False, False))  # RGBA16f
    capture = first(
        pawn.AddComponentByClass(
            unrealsdk.find_class("SceneCaptureComponent2D"), False, unrealsdk.make_struct("Transform"), False,
        ),
    )
    if target is None or capture is None:
        return None
    capture.TextureTarget = target
    capture.CaptureSource = 5  # Device depth: the enemies come out bright, everything else black
    capture.PrimitiveRenderMode = 2  # Only what's in the show-only list
    capture.bCaptureEveryFrame = False
    capture.bCaptureOnMovement = False
    capture.bAlwaysPersistRenderingState = True
    state["capture"] = WeakPointer(capture)
    state["target"] = WeakPointer(target)
    state["target_size"] = (vx, vy)
    update_capture_list()
    return capture


def update_capture_list() -> None:
    capture = weak_get(state["capture"])
    if capture is None:
        return
    actors: list[UObject] = []
    for tag in state["tags"].values():
        pawn = weak_get(tag.pawn)
        if pawn is None:
            continue
        actors.append(pawn)
        try:
            actors.extend(a for a in pawn.GetAttachedActors([], True, True) if a is not None)
        except Exception:  # noqa: BLE001
            try:
                result = pawn.GetAttachedActors([], True)
                actors.extend(a for a in (first(result) or []) if a is not None)
            except Exception:  # noqa: BLE001
                pass
    capture.ShowOnlyActors = actors


def follow_camera(pc: UObject, capture: UObject) -> None:
    cam = pc.PlayerCameraManager
    capture.FOVAngle = cam.GetFOVAngle()
    capture.K2_SetWorldLocationAndRotation(
        cam.GetCameraLocation(), cam.GetCameraRotation(), False, unrealsdk.make_struct("HitResult"), False,
    )


@hook("/Script/Engine.HUD:ReceiveDrawHUD", Type.POST)
def on_draw_hud(obj: UObject, args: WrappedStruct, _ret: Any, _func: BoundFunction) -> None:
    try:
        draw(obj, args.SizeX, args.SizeY)
    except Exception:  # noqa: BLE001
        report("Couldn't draw the tags")


def draw(hud: UObject, width: int, height: int) -> None:
    now = time.monotonic()
    tags = live_tags(now)
    if not tags:
        return
    state["drawn"] = now
    pc = hud.PlayerOwner
    if pc is None:
        return
    target = weak_get(state["target"])
    if target is not None:
        tint_r, tint_g, tint_b = GLOW_COLOR
        # Halo: rings of offset copies
        for radius, strength in HALO_RINGS:
            for i in range(HALO_DIRECTIONS):
                a = 2 * math.pi * i / HALO_DIRECTIONS
                hud.DrawTexture(
                    target,
                    math.cos(a) * radius,
                    math.sin(a) * radius,
                    width,
                    height,
                    0.0,
                    0.0,
                    1.0,
                    1.0,
                    color(tint_r * strength, tint_g * strength, tint_b * strength),
                    3,  # Additive
                    1.0,
                    False,
                    0.0,
                    unrealsdk.make_struct("Vector2D"),
                )
        # Fill
        hud.DrawTexture(
            target,
            0.0,
            0.0,
            width,
            height,
            0.0,
            0.0,
            1.0,
            1.0,
            color(tint_r * FILL_INTENSITY, tint_g * FILL_INTENSITY, tint_b * FILL_INTENSITY),
            3,
            1.0,
            False,
            0.0,
            unrealsdk.make_struct("Vector2D"),
        )

    for tag in tags:
        draw_icon(hud, pc, tag)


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


def draw_icon(hud: UObject, pc: UObject, tag: Tag) -> None:
    pawn = weak_get(tag.pawn)
    if pawn is None:
        return
    if not tag.icon_checked:
        tag.icon_checked = True
        icon = faction_icon(pawn)
        tag.icon = WeakPointer(icon) if icon is not None else None
    icon = weak_get(tag.icon)
    if icon is None:
        return
    loc = pawn.K2_GetActorLocation()
    head = unrealsdk.make_struct("Vector", X=loc.X, Y=loc.Y, Z=loc.Z + ICON_HEIGHT)
    result = pc.ProjectWorldLocationToScreen(head, unrealsdk.make_struct("Vector2D"), False)
    if not isinstance(result, tuple) or not result[0]:
        return
    screen = next((v for v in result[1:] if hasattr(v, "X")), None)
    if screen is None:
        return
    hud.DrawTexture(
        icon,
        screen.X - ICON_SIZE / 2,
        screen.Y - ICON_SIZE,
        ICON_SIZE,
        ICON_SIZE,
        0.0,
        0.0,
        1.0,
        1.0,
        color(1, 1, 1),
        2,  # Translucent
        1.0,
        False,
        0.0,
        unrealsdk.make_struct("Vector2D"),
    )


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
    capture = weak_get(state["capture"])
    if not tags:
        state.pop("tagged_since", None)
        if capture is not None:
            capture.bCaptureEveryFrame = False
        return
    state.setdefault("tagged_since", now)
    pc = find_controller()
    if pc is None:
        return
    capture = ensure_capture(pc)
    if capture is None:
        return
    if len(capture.ShowOnlyActors) == 0 or len(tags) != state.get("captured_count"):
        state["captured_count"] = len(tags)
        update_capture_list()
    follow_camera(pc, capture)
    capture.bCaptureEveryFrame = True
    if not state["warned_hud"] and state["drawn"] < now - 5 and state["tagged_since"] < now - 5:
        state["warned_hud"] = True
        logging.warning(f"{LOG} The HUD isn't drawing - tags won't show")


# endregion


def on_enable() -> None:
    alive[0] += 1
    generation = alive[0]
    run_on_game_thread(lambda: tick(generation))


def on_disable() -> None:
    alive[0] += 1
    capture = weak_get(state["capture"])
    if capture is not None:
        try:
            capture.K2_DestroyComponent(capture)
        except Exception:  # noqa: BLE001
            pass
    state["capture"] = state["target"] = None
    state["tags"] = {}


mod = build_mod(on_enable=on_enable, on_disable=on_disable)
