"""
Enhanced Actions - lets you do more while moving.

The game's actions (reload, mag check, equipping gear, running...) are abilities, each with lists
of gameplay tags saying what blocks them and what they interrupt. Reloading, for example,
interrupts running, and running can't start while reloading. Each option here removes the tags
behind one of those restrictions from the local player's abilities.

None of the sprint options apply to a tactical sprint: while one is active, every ability is put
back exactly how the game had it, and the changes come back once it ends.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import unrealsdk
from keybinds.keybinds import run_on_game_thread
from mods_base import BoolOption, build_mod, hook
from unrealsdk import logging
from unrealsdk.hooks import Type
from unrealsdk.unreal import BoundFunction, UObject, WeakPointer, WrappedStruct

if TYPE_CHECKING:
    from mods_base import BaseOption

ABILITY_COMPONENT = "/Script/Test_C.GameplayAbilityComponent"
GAMEPLAY_TAG = "/Script/GameplayTags.GameplayTag"

T = "Character.Abilities.Active."
WANTS_TO_RUN = T + "Running.Wants To Run"
RELOADING = T + "Reloading"
CHANGING_SLOT = T + "ChangingSlot"
INSPECTING = T + "Inspecting"
TAC_SPRINTING = T + "Sprinting.Is Sprinting"

EQUIP_ABILITIES = (
    "SGA_EquipPrimary_C",
    "SGA_EquipSecondary_C",
    "SGA_EquipPistol_C",
    "SGA_EquipMelee_C",
    "SGA_EquipGadget_C",
    "SGA_EquipGCPS_C",
    "SGA_EquipSpecialEquipment_C",
)

# The tag lists on an ability we can edit
BLOCKED_BY = "ActivationBlockedTags"
INTERRUPTS = "InterruptAbilitiesWithTags"
BLOCKS = "BlockAbilitiesWithTags"
REMOVES_BUFFERED = "RemoveBufferedAbilitiesWithTags"


@dataclass(frozen=True)
class Edit:
    """A change to one tag list on one ability class."""

    ability: str
    field: str
    remove: tuple[str, ...] = ()
    add: tuple[str, ...] = ()


# region Options

sprint_reload = BoolOption(
    "Sprint Reload",
    False,
    description=(
        "Reload while sprinting, without it stopping your sprint - and start sprinting while"
        " reloading. Doesn't apply to tactical sprinting."
    ),
)
sprint_gear_swap = BoolOption(
    "Sprint Gear Swap",
    False,
    description=(
        "Switch weapons and gear while sprinting, without it stopping your sprint - and start"
        " sprinting while switching. Doesn't apply to tactical sprinting."
    ),
)
sprint_mag_check = BoolOption(
    "Sprint Magazine Check",
    False,
    description=(
        "Check your magazine while sprinting, without it stopping your sprint - and start sprinting"
        " during a mag check without cancelling it. Doesn't apply to tactical sprinting."
    ),
)
gear_cancel = BoolOption(
    "Gear Cancel",
    False,
    description=(
        "Switch to another item while one is still being pulled out, instead of having to wait for"
        " it to finish. Changing your mind while putting an item away brings it straight back up"
        " from where it was, instead of putting it away fully and drawing it again."
    ),
)

# (option, its edits, whether it's a sprint option that's suspended during tactical sprints)
# A list rather than a dict, since options aren't hashable
OPTION_EDITS: list[tuple[BoolOption, tuple[Edit, ...], bool]] = [
    (
        sprint_reload,
        (
            Edit("SGA_Reload_C", INTERRUPTS, remove=(WANTS_TO_RUN,)),
            Edit("SGA_Reload_C", BLOCKS, remove=(WANTS_TO_RUN,)),
            Edit("SGA_Run_C", BLOCKED_BY, remove=(RELOADING,)),
            Edit("SGA_Run_C", INTERRUPTS, remove=(RELOADING,)),
        ),
        True,
    ),
    (
        sprint_gear_swap,
        (
            *(Edit(a, INTERRUPTS, remove=(WANTS_TO_RUN,)) for a in EQUIP_ABILITIES),
            Edit("SGA_Run_C", BLOCKED_BY, remove=(CHANGING_SLOT,)),
        ),
        True,
    ),
    (
        sprint_mag_check,
        (
            Edit("SGA_CheckAmmo_C", INTERRUPTS, remove=(WANTS_TO_RUN,)),
            Edit("SGA_CheckAmmo_C", REMOVES_BUFFERED, remove=(WANTS_TO_RUN,)),
            Edit("SGA_Run_C", INTERRUPTS, remove=(INSPECTING,)),
        ),
        True,
    ),
    (
        gear_cancel,
        tuple(
            edit
            for a in EQUIP_ABILITIES
            for edit in (
                # Allow starting an equip while another is in progress, and have it take over
                Edit(a, BLOCKED_BY, remove=(CHANGING_SLOT,)),
                Edit(a, INTERRUPTS, add=(CHANGING_SLOT,)),
            )
        ),
        False,
    ),
]

# endregion
# region Applying edits


def tag_names(container: Any) -> list[str]:
    return [str(tag.TagName) for tag in container.GameplayTags]


def make_tags(names: list[str]) -> list[Any]:
    struct = unrealsdk.find_object("ScriptStruct", GAMEPLAY_TAG)
    out = []
    for name in names:
        tag = WrappedStruct(struct)
        tag.TagName = name
        out.append(tag)
    return out


def set_tags(container: Any, names: list[str]) -> None:
    """Sets a tag container's tags, keeping its implied parent tags in sync."""
    parents: list[str] = []
    for name in names:
        parts = name.split(".")
        for i in range(len(parts) - 1, 0, -1):
            parent = ".".join(parts[:i])
            if parent not in parents:
                parents.append(parent)
    container.GameplayTags = make_tags(names)
    container.ParentTags = make_tags(parents)


class PlayerAbilities:
    """Tracks the local player's ability component, and which edits are applied to it."""

    component: WeakPointer | None = None
    # (ability address, field) -> the game's original tag names
    originals: dict[tuple[int, str], list[str]]
    applied_key: frozenset[Edit] | None

    def __init__(self) -> None:
        self.originals = {}
        self.applied_key = None

    def find_component(self) -> UObject | None:
        current = self.component() if self.component is not None else None
        if current is not None:
            return current
        self.originals.clear()
        self.applied_key = None
        cls = unrealsdk.find_class(ABILITY_COMPONENT)
        for comp in unrealsdk.find_all(cls, exact=False):
            if comp.Name.startswith("Default__"):
                continue
            owner = comp.Outer
            if owner is None or "PlayerCharacter" not in owner.Class.Name:
                continue
            try:
                if not owner.IsLocallyControlled():
                    continue
            except AttributeError:
                pass
            self.component = WeakPointer(comp)
            return comp
        self.component = None
        return None

    def abilities_by_class(self, comp: UObject) -> dict[str, list[UObject]]:
        out: dict[str, list[UObject]] = {}
        for ability in comp.GrantedAbilities:
            if ability is not None:
                out.setdefault(ability.Class.Name, []).append(ability)
        return out

    def apply(self, edits: frozenset[Edit]) -> None:
        """Makes exactly these edits active (restoring anything not in the set)."""
        comp = self.find_component()
        if comp is None or edits == self.applied_key:
            return
        by_class = self.abilities_by_class(comp)

        # Group edits per (ability, field), and work from the originals each time
        wanted: dict[tuple[str, str], tuple[set[str], list[str]]] = {}
        for edit in edits:
            removes, adds = wanted.setdefault((edit.ability, edit.field), (set(), []))
            removes.update(edit.remove)
            adds.extend(t for t in edit.add if t not in adds)

        touched: set[tuple[int, str]] = set()
        for (cls_name, field), (removes, adds) in wanted.items():
            for ability in by_class.get(cls_name, []):
                key = (ability._get_address(), field)
                container = getattr(ability, field)
                original = self.originals.setdefault(key, tag_names(container))
                new = [t for t in original if t not in removes]
                new.extend(t for t in adds if t not in new)
                set_tags(container, new)
                touched.add(key)

        # Restore anything we changed before that's no longer wanted
        for (addr, field), original in list(self.originals.items()):
            if (addr, field) in touched:
                continue
            for abilities in by_class.values():
                for ability in abilities:
                    if ability._get_address() == addr:
                        set_tags(getattr(ability, field), original)
            del self.originals[(addr, field)]

        self.applied_key = edits

    def restore_all(self) -> None:
        self.apply(frozenset())

    def is_tac_sprinting(self) -> bool:
        comp = self.find_component()
        if comp is None or comp.GameplayTagsComponent is None:
            return False
        return TAC_SPRINTING in tag_names(comp.GameplayTagsComponent.OwnedGameplayTags)


player = PlayerAbilities()
FIND_INTERVAL = 60  # Frames between looking for a (new) player character when there isn't one
frames_without_player = [0]


def wanted_edits(tac_sprinting: bool) -> frozenset[Edit]:
    edits: set[Edit] = set()
    for option, option_edits, is_sprint_option in OPTION_EDITS:
        if option.value and not (is_sprint_option and tac_sprinting):
            edits.update(option_edits)
    return frozenset(edits)


# Bumped on every enable, so a stale loop from before a quick disable/enable stops itself
generation = [0]


def tick(my_generation: int) -> None:
    """Runs every frame while enabled, keeping the edits in line with the options/sprint state."""
    if not mod.is_enabled or my_generation != generation[0]:
        return
    try:
        has_player = player.component is not None and player.component() is not None
        if has_player or frames_without_player[0] >= FIND_INTERVAL:
            frames_without_player[0] = 0
            if player.find_component() is not None:
                player.apply(wanted_edits(player.is_tac_sprinting()))
            else:
                frames_without_player[0] = 0
        else:
            frames_without_player[0] += 1
    except Exception:  # noqa: BLE001
        logging.dev_warning("[Enhanced Actions] Error updating abilities")
        import traceback  # noqa: PLC0415

        traceback.print_exc()
    run_on_game_thread(lambda: tick(my_generation))


# endregion
# region Swap reversal

# How fast to play out the rest of a holster that's being reversed. Playing it (rather than
# jumping to the end) keeps all of its notifies firing, so the game's equip state stays right.
FAST_FORWARD_RATE = 15.0
PENDING_DRAW_TIMEOUT = 3.0
SWAP_PHASE_HOLSTERING = 1

# (slot tag, fraction of the draw to start from, deadline) for a reversal in progress
pending_draw: list[tuple[str, float, float] | None] = [None]


def same(a: UObject | None, b: UObject | None) -> bool:
    return a is not None and b is not None and a._get_address() == b._get_address()


def anim_instances(character: UObject) -> list[UObject]:
    """All anim instances on the character and on anything attached to it (e.g. the weapon)."""
    mesh_cls = unrealsdk.find_class("SkeletalMeshComponent")
    actors = [character]
    try:
        attached = character.GetAttachedActors([], True, True)
        if isinstance(attached, tuple):
            attached = next((a for a in attached if isinstance(a, list)), [])
        actors.extend(a for a in (attached or []) if a is not None)
    except Exception:  # noqa: BLE001
        pass
    out: list[UObject] = []
    for actor in actors:
        try:
            components = actor.K2_GetComponentsByClass(mesh_cls)
        except Exception:  # noqa: BLE001
            continue
        for comp in components or []:
            if comp is None:
                continue
            anim = comp.GetAnimInstance()
            if anim is not None:
                out.append(anim)
    return out


def montage_list(montage_set: Any) -> list[UObject]:
    return [
        m
        for m in (montage_set.FP_Animation, montage_set.TP_Animation, montage_set.Weapon_Animation)
        if m is not None
    ]


def montage_length(montage: UObject) -> float:
    try:
        return float(montage.GetPlayLength())
    except Exception:  # noqa: BLE001
        return float(getattr(montage, "SequenceLength", 0.0))


def player_character() -> UObject | None:
    comp = player.component() if player.component is not None else None
    return comp.Outer if comp is not None else None


@hook("/Script/Test_C.GameplayAbilityComponent:OnGameplayAbilityCommitted", Type.POST)
def on_ability_committed(obj: UObject, args: WrappedStruct, _ret: Any, _func: BoundFunction) -> None:
    """
    Changing your mind while putting an item away: the game would finish putting it away and then
    draw it again from scratch. Instead, finish the holster near-instantly and start the draw from
    the mirrored point, so the item comes straight back up from where it was.
    """
    if not gear_cancel.value:
        return
    comp = player.component() if player.component is not None else None
    ability = args.GameplayAbility
    if not same(obj, comp) or ability is None or ability.Class.Name not in EQUIP_ABILITIES:
        return
    character = comp.Outer
    equipment = getattr(character, "BP_EquipmentComponent", None)
    if equipment is None or int(equipment.GetSwapPhase()) != SWAP_PHASE_HOLSTERING:
        return

    # Only when going back to the item that's still in your hands
    target = str(ability.TagToTriggerAbility.TagName)
    if target != str(equipment.GetEquippedSlot().TagName):
        return
    swap = equipment.SwapMontage
    if swap is None:
        return
    montages = montage_list(swap.PendingCharacterMontages)

    fraction: float | None = None
    for anim in anim_instances(character):
        for montage in montages:
            if not anim.Montage_IsPlaying(montage):
                continue
            length = montage_length(montage)
            if fraction is None and length > 0:
                fraction = min(max(float(anim.Montage_GetPosition(montage)) / length, 0.0), 1.0)
            anim.Montage_SetPlayRate(montage, FAST_FORWARD_RATE)

    if fraction is not None:
        pending_draw[0] = (target, 1.0 - fraction, time.monotonic() + PENDING_DRAW_TIMEOUT)


@hook("/Script/Test_C.MontageComponent:PlayCharacterMontage_MC", Type.POST)
def on_play_character_montage(
    obj: UObject,
    args: WrappedStruct,
    _ret: Any,
    _func: BoundFunction,
) -> None:
    pending = pending_draw[0]
    if pending is None:
        return
    character = player_character()
    if character is None or not same(obj.Outer, character):
        return
    pending_draw[0] = None
    _slot, start_fraction, deadline = pending
    if time.monotonic() > deadline:
        return

    montages = montage_list(args.CharacterMontages)
    for anim in anim_instances(character):
        for montage in montages:
            if anim.Montage_IsPlaying(montage):
                anim.Montage_SetPosition(montage, montage_length(montage) * start_fraction)


# endregion


def on_enable() -> None:
    generation[0] += 1
    frames_without_player[0] = FIND_INTERVAL
    current = generation[0]
    run_on_game_thread(lambda: tick(current))


def on_disable() -> None:
    try:
        player.restore_all()
    except Exception:  # noqa: BLE001
        import traceback  # noqa: PLC0415

        traceback.print_exc()


options: list[BaseOption] = [sprint_reload, sprint_gear_swap, sprint_mag_check, gear_cancel]
mod = build_mod(options=options, on_enable=on_enable, on_disable=on_disable)
