"""
Test Dummy - spawns a harmless enemy a few metres in front of you, wherever you are (the safehouse
included), so mods that work on enemies can be tested without going into a raid.

A dummy is a normal enemy with its weapons taken away and its AI stopped, so it just stands there.
It can still be seen, tagged, detected and shot.
"""

from __future__ import annotations

import math
import traceback

import unrealsdk
from mods_base import BoolOption, build_mod, keybind
from unrealsdk import logging
from unrealsdk.unreal import UObject, WeakPointer

LOG = "[Test Dummy]"

ENEMY_CLASS = "/Game/Blueprints/AI/Characters/Standard/BP_IRR_AI_BaseCharacter_UICS.BP_IRR_AI_BaseCharacter_UICS_C"
SPAWN_DISTANCE = 600.0  # cm in front of you

let_move = BoolOption(
    "Let Dummies Think",
    False,
    description=(
        "Leaves the dummy's AI running (it still has no weapons), so it reacts to you - noticing, "
        "searching and so on. Off, it just stands still."
    ),
)

dummies: list[WeakPointer] = []


def find_player() -> UObject | None:
    for pc in unrealsdk.find_all("PlayerController", exact=False):
        if pc.Name.startswith("Default__"):
            continue
        try:
            if pc.IsLocalController() and pc.Pawn is not None:
                return pc.Pawn
        except Exception:  # noqa: BLE001
            pass
    return None


def load_class(path: str) -> UObject | None:
    try:
        return unrealsdk.find_object("BlueprintGeneratedClass", path)
    except ValueError:
        pass
    try:
        unrealsdk.load_package(path.split(".")[0])
        return unrealsdk.find_object("BlueprintGeneratedClass", path)
    except Exception:  # noqa: BLE001
        return None


def disarm(pawn: UObject) -> None:
    """Destroys anything attached to the enemy that's a weapon."""
    weapon_cls = unrealsdk.find_class("WeaponComponent")
    try:
        result = pawn.GetAttachedActors([], True, True)
    except Exception:  # noqa: BLE001
        result = pawn.GetAttachedActors([], True)
    values = result if isinstance(result, tuple) else (result,)
    actors = next((v for v in values if hasattr(v, "__iter__") and not isinstance(v, str)), [])
    for actor in list(actors):
        try:
            if actor is not None and list(actor.K2_GetComponentsByClass(weapon_cls)):
                actor.K2_DestroyActor()
        except Exception:  # noqa: BLE001
            pass


def calm(pawn: UObject) -> None:
    """Stops the enemy's AI, unless it's been asked to keep thinking."""
    if let_move.value:
        return
    ctrl = pawn.Controller
    brain = getattr(ctrl, "BrainComponent", None) if ctrl is not None else None
    if brain is not None:
        try:
            brain.StopLogic("Test dummy")
        except Exception:  # noqa: BLE001
            pass
    try:
        ctrl.StopMovement()
    except Exception:  # noqa: BLE001
        pass


def spawn() -> None:
    player = find_player()
    if player is None:
        logging.warning(f"{LOG} No player to spawn a dummy in front of")
        return
    cls = load_class(ENEMY_CLASS)
    if cls is None:
        logging.error(f"{LOG} Couldn't load the enemy class")
        return
    loc = player.K2_GetActorLocation()
    yaw = player.K2_GetActorRotation().Yaw
    x = loc.X + math.cos(math.radians(yaw)) * SPAWN_DISTANCE
    y = loc.Y + math.sin(math.radians(yaw)) * SPAWN_DISTANCE
    face = math.radians(yaw + 180.0)
    transform = unrealsdk.make_struct(
        "Transform",
        # Facing you (a rotation about the vertical axis, as a quaternion)
        Rotation=unrealsdk.make_struct("Quat", X=0.0, Y=0.0, Z=math.sin(face / 2), W=math.cos(face / 2)),
        Translation=unrealsdk.make_struct("Vector", X=x, Y=y, Z=loc.Z + 20.0),
        Scale3D=unrealsdk.make_struct("Vector", X=1.0, Y=1.0, Z=1.0),
    )
    gs = unrealsdk.find_class("GameplayStatics").ClassDefaultObject
    actor = gs.BeginDeferredActorSpawnFromClass(player, cls, transform, 2, None, 1)  # Adjust, but always spawn
    if isinstance(actor, tuple):
        actor = actor[0]
    if actor is None:
        logging.error(f"{LOG} Couldn't spawn a dummy")
        return
    # Always finish spawning - a half spawned actor crashes the game when the level unloads
    gs.FinishSpawningActor(actor, transform, 1)
    if actor.Controller is None:
        try:
            actor.SpawnDefaultController()
        except Exception:  # noqa: BLE001
            pass
    disarm(actor)
    calm(actor)
    dummies.append(WeakPointer(actor))
    logging.info(f"{LOG} Spawned a dummy")


def remove() -> None:
    count = 0
    for weak in dummies:
        actor = weak()
        if actor is not None:
            try:
                ctrl = actor.Controller
                actor.K2_DestroyActor()
                if ctrl is not None:
                    ctrl.K2_DestroyActor()
                count += 1
            except Exception:  # noqa: BLE001
                pass
    dummies.clear()
    logging.info(f"{LOG} Removed {count} dumm{'y' if count == 1 else 'ies'}")


@keybind("Spawn Dummy", "F7", description="Spawns a harmless enemy a few metres in front of you.")
def spawn_key() -> None:
    try:
        spawn()
    except Exception:  # noqa: BLE001
        logging.error(f"{LOG} Spawning failed")
        traceback.print_exc()


@keybind("Remove Dummies", "F8", description="Removes every dummy you've spawned.")
def remove_key() -> None:
    try:
        remove()
    except Exception:  # noqa: BLE001
        logging.error(f"{LOG} Removing failed")
        traceback.print_exc()


mod = build_mod()
