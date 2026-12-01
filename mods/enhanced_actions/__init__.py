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
from dataclasses import field as dc_field
from typing import TYPE_CHECKING, Any

import unrealsdk
from keybinds.keybinds import run_on_game_thread
from mods_base import BoolOption, build_mod, hook
from unrealsdk import logging
from unrealsdk.hooks import Block, Type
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
        " it to finish - the item that was coming out reverses back away. Switching back to the"
        " item you're putting away (before the next one starts coming out) plays the put-away"
        " animation in reverse, instead of putting it away fully and drawing it again."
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
                if gear_cancel.value:
                    check_stuck_swap()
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

# Changing your mind while putting an item away (before the next item starts coming out): the
# game would finish putting it away and draw it again. Instead, play the put-away animation
# backwards from where it is, and when it's back at the start, finish the swap as if the item had
# just been drawn.
#
# The item stays equipped for the whole holster - it's only unequipped by the holster completed /
# interrupted handlers - so those are blocked while reversing. The swap is then finished with the
# equipment component's own (native, unexposed) "finish swap" routine, found by signature.

REVERSE_RATE = 1.0
REVERSE_TIMEOUT = 5.0
END_POSITION = 0.02  # Seconds from the start counted as "back at the start"
BLEND_OUT = 0.1
SWAP_PHASE_HOLSTERING = 1
SWAP_PHASE_DRAWING = 2
SWAP_RESULT_DRAWN = 0
SWAP_RESULT_SUPERSEDED = 2

# UEquipmentComponent internals (not reflected), from the swap code in this game build. Swap
# requests are {int32 RequestID; FGameplayTag Slot; bool bHolsterOnly; bool bSkipHolsterAnimation;
# bool; ...}. The current one is at 0x5B8; one made while drawing is queued at 0x5D8, and started
# when the swap finishes.
QUEUED_REQUEST = 0x5D8
REQUEST_SKIP_HOLSTER = 0xD

# void UEquipmentComponent::FinishSwap(EIRRSwapResult Result) - matched on its distinctive start
# (reading the swap phase at +0x5F8 into r15, and the result into r14), which is 0x34 bytes in
FINISH_SWAP_PATTERN = bytes.fromhex("440fb6b9f8050000440fb6f2")
FINISH_SWAP_PATTERN_OFFSET = 0x34
FINISH_SWAP_PROLOGUE = bytes.fromhex("488bc455488da808ffffff4881ecf0010000")
FINISH_SWAP_EXPECTED_RVA = 0x6481E50

_finish_swap: list[Any] = []  # [callable] once found, [None] if it couldn't be


def find_finish_swap() -> Any:
    """Finds the native finish swap function, returning a ctypes callable or None."""
    if _finish_swap:
        return _finish_swap[0]
    import ctypes  # noqa: PLC0415

    found = None
    try:
        kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        kernel32.GetModuleHandleW.restype = ctypes.c_void_p
        base = kernel32.GetModuleHandleW(None)

        def matches(addr: int) -> bool:
            return (
                ctypes.string_at(addr, len(FINISH_SWAP_PROLOGUE)) == FINISH_SWAP_PROLOGUE
                and ctypes.string_at(addr + FINISH_SWAP_PATTERN_OFFSET, len(FINISH_SWAP_PATTERN))
                == FINISH_SWAP_PATTERN
            )

        # Fast path: where it is in the current game build
        if matches(base + FINISH_SWAP_EXPECTED_RVA):
            found = base + FINISH_SWAP_EXPECTED_RVA
        else:
            # Scan the image (e.g. after a game update moved it)
            pe_offset = ctypes.c_uint32.from_address(base + 0x3C).value
            size_of_image = ctypes.c_uint32.from_address(base + pe_offset + 0x50).value
            image = ctypes.string_at(base, size_of_image)
            idx = image.find(FINISH_SWAP_PATTERN)
            while idx != -1:
                candidate = base + idx - FINISH_SWAP_PATTERN_OFFSET
                if matches(candidate):
                    found = candidate
                    break
                idx = image.find(FINISH_SWAP_PATTERN, idx + 1)
    except Exception:  # noqa: BLE001
        import traceback  # noqa: PLC0415

        traceback.print_exc()

    if found is None:
        logging.warning("[Enhanced Actions] Couldn't find the swap code - swap reversing disabled")
        _finish_swap.append(None)
        return None
    func = ctypes.CFUNCTYPE(None, ctypes.c_void_p, ctypes.c_uint8)(found)
    _finish_swap.append(func)
    return func


@dataclass
class Reversal:
    equipment: WeakPointer
    # (anim instance, montage) pairs being played backwards
    montages: list[tuple[WeakPointer, WeakPointer]]
    deadline: float
    slot: str
    # True if reversing a draw (the item goes back away), False if reversing a holster
    is_draw: bool = False
    # The montages' original (forward) play rates
    rates: list[float] = dc_field(default_factory=list[float])


reversal: list[Reversal | None] = [None]


def same(a: UObject | None, b: UObject | None) -> bool:
    return a is not None and b is not None and a._get_address() == b._get_address()


def attached_actors(character: UObject) -> list[UObject]:
    """Actors attached to the character (e.g. the held weapon)."""
    for call in (
        lambda: character.GetAttachedActors(bResetArray=True, bRecursivelyIncludeAttachedActors=True),
        lambda: character.GetAttachedActors([], True, True),
    ):
        try:
            result = call()
        except Exception:  # noqa: BLE001, S112
            continue
        # Depending on how out params come back, this is the array or a tuple holding it
        if isinstance(result, tuple):
            result = next((r for r in result if not isinstance(r, (bool, UObject))), [])
        try:
            return [a for a in list(result or []) if isinstance(a, UObject)]
        except TypeError:
            continue
    return []


def anim_instances(character: UObject) -> list[UObject]:
    """
    Every anim instance on the character and anything attached to it, including linked anim
    layers - the first person animations play on a linked layer, not the mesh's main instance.
    """
    mesh_cls = unrealsdk.find_class("SkeletalMeshComponent")
    meshes: set[int] = set()
    for actor in [character, *attached_actors(character)]:
        try:
            components = actor.K2_GetComponentsByClass(mesh_cls)
        except Exception:  # noqa: BLE001, S112
            continue
        for comp in components or []:
            if comp is not None:
                meshes.add(comp._get_address())

    out: list[UObject] = []
    for anim in unrealsdk.find_all("AnimInstance", exact=False):
        if anim.Name.startswith("Default__"):
            continue
        outer = anim.Outer
        if outer is not None and outer._get_address() in meshes:
            out.append(anim)
    return out


def notify_time(event: Any) -> float:
    """Gets the time (in the montage) of an anim notify event, from its linkable element data."""
    method = int(event.CachedLinkMethod)
    value = float(event.LinkValue)
    if method == 1:  # Relative to its segment
        return float(event.SegmentBeginTime) + value
    if method == 2:  # Proportional through its segment  # noqa: PLR2004
        return float(event.SegmentBeginTime) + value * float(event.SegmentLength)
    return value  # Absolute


def equip_window_start(montage: UObject) -> float | None:
    """
    When the montage's item swap window (the Notify_EquipWeapon notify state, during which the
    item is put into / taken out of your hands) starts, or None if it has none.
    """
    try:
        times = [
            notify_time(event)
            for event in montage.Notifies
            if "EquipWeapon" in str(event.NotifyName)
            or (
                event.NotifyStateClass is not None
                and "EquipWeapon" in event.NotifyStateClass.Class.Name
            )
        ]
    except Exception:  # noqa: BLE001
        logging.dev_warning("[Enhanced Actions] Couldn't read a montage's notifies")
        return None
    return min(times) if times else None


def set_rate(current: Reversal, sign: float) -> None:
    for (weak_anim, weak_montage), rate in zip(current.montages, current.rates, strict=True):
        anim, montage = weak_anim(), weak_montage()
        if anim is not None and montage is not None and anim.Montage_IsPlaying(montage):
            anim.Montage_SetPlayRate(montage, sign * rate)


def redirect_reversal(current: Reversal, target: str) -> None:
    """
    Another item was picked while reversing. Switching away from an item coming back (or back to
    an item going away) means it should carry on the way it was originally going - so play forward
    again and let the game take it from there.
    """
    resume = (not current.is_draw and target != current.slot) or (
        current.is_draw and target == current.slot
    )
    if not resume:
        # Draw reversal + switching to yet another item: keep reversing, the game re-queues it
        return
    logging.dev_warning(f"[Enhanced Actions] Resuming the {'draw' if current.is_draw else 'holster'}")
    set_rate(current, 1.0)
    reversal[0] = None


@hook("/Script/Test_C.GameplayAbilityComponent:OnGameplayAbilityCommitted", Type.POST)
def on_ability_committed(obj: UObject, args: WrappedStruct, _ret: Any, _func: BoundFunction) -> None:
    if not gear_cancel.value:
        return
    comp = player.component() if player.component is not None else None
    ability = args.GameplayAbility
    if not same(obj, comp) or ability is None or ability.Class.Name not in EQUIP_ABILITIES:
        return
    target = str(ability.TagToTriggerAbility.TagName)

    current = reversal[0]
    if current is not None:
        redirect_reversal(current, target)
        return

    character = comp.Outer
    equipment = getattr(character, "BP_EquipmentComponent", None)
    if equipment is None:
        return
    phase = int(equipment.GetSwapPhase())
    held = str(equipment.GetEquippedSlot().TagName)
    if phase == SWAP_PHASE_HOLSTERING:
        # Going back to the item being put away (which is still equipped until it's done)
        if target != held:
            return
        is_draw = False
    elif phase == SWAP_PHASE_DRAWING:
        # Switching to something else while an item is still coming out
        if target == held:
            return
        is_draw = True
    else:
        return
    if find_finish_swap() is None:
        return

    # Whatever's playing on the character (and the weapon) right now is the put-away / draw
    # animation. (The swap's "pending" montage set is cleared once they start, so it can't be used.)
    found: list[tuple[UObject, UObject]] = []
    for anim in anim_instances(character):
        montage = anim.GetCurrentActiveMontage()
        if montage is not None and anim.Montage_IsPlaying(montage):
            found.append((anim, montage))
    if not found:
        logging.dev_warning("[Enhanced Actions] No animation found to reverse")
        return

    if not is_draw:
        # Once a holster reaches its swap window the item is on its way out of your hands, and
        # reversing from there leaves it half put away - let the game finish it normally
        for anim, montage in found:
            window = equip_window_start(montage)
            if window is not None and float(anim.Montage_GetPosition(montage)) >= window:
                logging.dev_warning(
                    f"[Enhanced Actions] Too late to reverse {montage.Name}"
                    f" ({float(anim.Montage_GetPosition(montage)):.2f}s, window at {window:.2f}s)",
                )
                return

    playing: list[tuple[WeakPointer, WeakPointer]] = []
    rates: list[float] = []
    for anim, montage in found:
        rate = abs(float(anim.Montage_GetPlayRate(montage))) or 1.0
        anim.Montage_SetPlayRate(montage, -rate * REVERSE_RATE)
        playing.append((WeakPointer(anim), WeakPointer(montage)))
        rates.append(rate)
        logging.dev_warning(
            f"[Enhanced Actions] Reversing {montage.Name} on {anim.Class.Name} at"
            f" {float(anim.Montage_GetPosition(montage)):.2f}s",
        )

    reversal[0] = Reversal(
        WeakPointer(equipment),
        playing,
        time.monotonic() + REVERSE_TIMEOUT,
        held if is_draw else target,
        is_draw,
        rates,
    )
    run_on_game_thread(poll_reversal)


def poll_reversal() -> None:
    """Runs every frame while reversing, finishing the swap once the animation is back at the start."""
    current = reversal[0]
    if current is None:
        return  # Finished, or resumed forward by picking another item
    equipment = current.equipment()
    if equipment is None:
        reversal[0] = None
        return

    still_going = False
    for weak_anim, weak_montage in current.montages:
        anim, montage = weak_anim(), weak_montage()
        if anim is None or montage is None or not anim.Montage_IsPlaying(montage):
            continue
        if float(anim.Montage_GetPosition(montage)) > END_POSITION:
            still_going = True

    if still_going and time.monotonic() < current.deadline:
        run_on_game_thread(poll_reversal)
        return

    # Back at the start: stop the animations (their interrupted events are still blocked), then
    # finish the swap as if the item had just been drawn
    for weak_anim, weak_montage in current.montages:
        anim, montage = weak_anim(), weak_montage()
        if anim is not None and montage is not None and anim.Montage_IsPlaying(montage):
            anim.Montage_Stop(BLEND_OUT, montage)
    try:
        phase = int(equipment.GetSwapPhase())
        held = str(equipment.GetEquippedSlot().TagName)
        logging.dev_warning(f"[Enhanced Actions] Reverse done, swap phase {phase}, holding {held}")
        if current.is_draw:
            finish_reversed_draw(equipment, phase)
            return
        if phase != SWAP_PHASE_HOLSTERING:
            return
        if held == current.slot:
            finish = find_finish_swap()
            if finish is not None:
                finish(equipment._get_address(), SWAP_RESULT_DRAWN)
                return
        # The item got put away regardless - hand back to the game's normal flow, which will finish
        # the holster and draw what was asked for
        reversal[0] = None
        equipment.OnHolsterMontageCompleted("None")
    finally:
        reversal[0] = None


def finish_reversed_draw(equipment: UObject, phase: int) -> None:
    """
    The item that was coming out is back where it started. End its swap, and start the queued
    swap to what was asked for - without a put-away animation, since the item already looks away.
    """
    import ctypes  # noqa: PLC0415

    if phase != SWAP_PHASE_DRAWING:
        return
    addr = equipment._get_address()
    queued_id = ctypes.c_int32.from_address(addr + QUEUED_REQUEST).value
    if queued_id == 0:
        # Nothing queued (shouldn't happen) - let the draw play out normally again
        logging.dev_warning("[Enhanced Actions] No queued swap after reversing a draw")
        return
    ctypes.c_uint8.from_address(addr + QUEUED_REQUEST + REQUEST_SKIP_HOLSTER).value = 1
    finish = find_finish_swap()
    if finish is not None:
        finish(addr, SWAP_RESULT_SUPERSEDED)


# region Stuck swap watchdog

# Changing your mind repeatedly right as an item leaves your hands can make the game miss the end
# of the swap animation, leaving it waiting forever mid-swap with nothing in your hands (and every
# further swap queued behind it). If it's mid-swap but no swap animation has been playing for a
# moment, send it the event it missed.

STUCK_AFTER = 0.4  # Seconds mid-swap with no animation playing


@dataclass
class SwapWatch:
    anims: list[WeakPointer]
    idle_since: float | None = None


swap_watch: list[SwapWatch | None] = [None]


def check_stuck_swap() -> None:
    if reversal[0] is not None:
        return
    character = player_character()
    equipment = getattr(character, "BP_EquipmentComponent", None) if character is not None else None
    if equipment is None:
        return
    phase = int(equipment.GetSwapPhase())
    if phase not in (SWAP_PHASE_HOLSTERING, SWAP_PHASE_DRAWING):
        swap_watch[0] = None
        return

    watch = swap_watch[0]
    if watch is None:
        # Only look the anim instances up once per swap
        watch = SwapWatch([WeakPointer(a) for a in anim_instances(character)])
        swap_watch[0] = watch

    for weak in watch.anims:
        anim = weak()
        if anim is None:
            continue
        montage = anim.GetCurrentActiveMontage()
        if montage is not None and anim.Montage_IsPlaying(montage):
            watch.idle_since = None
            return

    now = time.monotonic()
    if watch.idle_since is None:
        watch.idle_since = now
        return
    if now - watch.idle_since < STUCK_AFTER:
        return

    logging.dev_warning(f"[Enhanced Actions] Swap stuck in phase {phase} - nudging it on")
    watch.idle_since = None
    if phase == SWAP_PHASE_HOLSTERING:
        equipment.OnHolsterMontageCompleted("None")
    else:
        equipment.OnDrawMontageEnded("None")


def player_character() -> UObject | None:
    comp = player.component() if player.component is not None else None
    return comp.Outer if comp is not None else None


# endregion


# The holster finishing (or being interrupted) is what unequips the item, and the draw ending is
# what finishes a draw - not while reversing either
@hook("/Script/Test_C.EquipmentComponent:OnHolsterMontageCompleted", Type.PRE)
@hook("/Script/Test_C.EquipmentComponent:OnHolsterMontageInterrupted", Type.PRE)
@hook("/Script/Test_C.EquipmentComponent:OnDrawMontageEnded", Type.PRE)
def block_while_reversing(
    obj: UObject,
    _args: WrappedStruct,
    _ret: Any,
    _func: BoundFunction,
) -> type[Block] | None:
    current = reversal[0]
    if current is not None and same(obj, current.equipment()):
        return Block
    return None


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
