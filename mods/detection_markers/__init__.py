"""
Detection Markers - shows an eye over enemies that are noticing you, filling up as they do.

Each enemy's target tracker keeps perception data for everything it knows about, including a gain
value that climbs while it's gaining sight of you. At about 0.5 the enemy has spotted you. The
marker fills (smoothly) amber while the enemy is noticing you, turns red once it's full, stays up
for a moment, then goes away. It drains if the enemy loses sight of you before then. Once any
enemy has detected you, nobody gets a meter until no enemy has sensed you for a while.

How it works:
- The enemy list is refreshed every couple of seconds; each enemy's perception of you is read every
  frame.
- Markers are the game's own interaction marker widget (the one with the hold progress circle),
  shown in screen space by a widget component added to the enemy, with an eye icon shipped with the
  mod.
"""

from __future__ import annotations

import tempfile
import time
import traceback
from importlib import resources
from pathlib import Path
from typing import Any

import unrealsdk
from keybinds.keybinds import run_on_game_thread
from mods_base import BoolOption, SliderOption, build_mod, hook
from unrealsdk import logging
from unrealsdk.hooks import Type
from unrealsdk.unreal import BoundFunction, UObject, WeakPointer, WrappedStruct

LOG = "[Detection Markers]"

TRACKER_CLASS = "IRRAITargetTracker"
EXTRA_CLASSES = {
    "behavior": "IRRAIBehaviorComponent",
    "search": "IRRAISearchComponent",
    "data": "IRRAIDataComponent",
    "aim": "IRRAIAimComponent",
}
MARKER_PKG = "/Game/Blueprints/InteractionSystem/Widgets/W_InteractionTargetMarker"
MARKER_CLASS = MARKER_PKG + ".W_InteractionTargetMarker_C"

# The gain at which an enemy has spotted you (it then sits at about 0.75 while you're in view)
SPOTTED_GAIN = 0.5
# Below this, the enemy isn't noticing you
MIN_GAIN = 0.01
# How high above the enemy's capsule centre the marker sits
MARKER_HEIGHT = 115.0
MARKER_SIZE = 40.0
MAX_TRACKED = 24
# How quickly the shown fill catches up with the real one (fraction of the gap closed per second)
FILL_EASE = 8.0
# How often enemies' behaviour is read for the status
EVALUATE_INTERVAL = 0.25
# An enemy after you counts as fighting (rather than searching) if it saw you, shot at you or got
# shot by you this recently
EVENT_WINDOW = 3.0
# ...or lost sight of you this recently (going behind cover mid-fight)
LOST_SIGHT_GRACE = 2.0
# Per-enemy readings, written while enemies are after you, for tuning the status
DEBUG_FILE = Path(__file__).resolve().parents[2] / "detection_debug.txt"
ENEMY_REFRESH = 2.0
CONTROLLER_RESCAN = 15.0

NOTICING_COLOR = (1.0, 0.72, 0.15, 1.0)
SPOTTED_COLOR = (0.95, 0.15, 0.1, 1.0)

ICON_DIR = Path(tempfile.gettempdir()) / "IRRSDK" / "detection_markers"

max_distance = SliderOption(
    "Max Distance",
    150,
    25,
    400,
    25,
    is_integer=True,
    description="Enemies further away than this (in metres) don't get a marker.",
)
detected_hold = SliderOption(
    "Detected Display Time",
    1.5,
    0,
    5,
    0.5,
    description=(
        "How long (in seconds) the red marker stays up after an enemy has fully detected you. "
        "After that, no enemy gets a marker until they've all lost track of you."
    ),
)


show_status = BoolOption(
    "Show Status Text",
    True,
    description=(
        "Shows your detection status above the health bar: [IN COMBAT] while an enemy is fighting you, "
        "[SEARCHING] while enemies are searching for you, and [HIDDEN] otherwise. "
        "Detection meters only show while you're hidden."
    ),
)


debug_log = BoolOption(
    "Debug Log",
    True,
    description=(
        "Writes what each enemy is doing about you to sdk_mods/detection_debug.txt while they're "
        "after you, for tuning the status."
    ),
)


class Enemy:
    def __init__(self, pawn: UObject, tracker: UObject, extra: dict[str, UObject | None]) -> None:
        self.pawn = WeakPointer(pawn)
        self.tracker = WeakPointer(tracker)
        # Whether the enemy is at peace and who it's after / whether it's searching / when it last
        # fired
        self.behavior = WeakPointer(extra["behavior"]) if extra.get("behavior") else None
        self.search = WeakPointer(extra["search"]) if extra.get("search") else None
        self.data = WeakPointer(extra["data"]) if extra.get("data") else None
        # Knows whether the enemy is shooting right now
        self.aim = WeakPointer(extra["aim"]) if extra.get("aim") else None
        self.comp: WeakPointer | None = None
        self.widget: WeakPointer | None = None
        self.shown = False
        self.last: tuple[float, bool] | None = None
        # The fill being shown, eased toward the enemy's actual detection progress
        self.display = 0.0
        # When this enemy fully detected you (for the red marker's hold time)
        self.detected_at: float | None = None


state: dict[str, Any] = {
    "player": None,
    "enemies": {},
    "next_refresh": 0.0,
    "eye": None,
    # Set once any enemy has fully detected you - no meters until they've all lost track of you
    "alerted": False,
    "last_sensed": 0.0,
    # What the enemies are doing about you: "hidden", "searching" or "combat"
    "status": "hidden",
    "next_evaluate": 0.0,
    # When an enemy last hit you
    "last_hit": -1e9,
}
alive = [0]
debug: dict[str, Any] = {"next": 0.0, "errors": {}}


# region Helpers


def weak_get(weak: WeakPointer | None) -> UObject | None:
    return weak() if weak is not None else None


def color(rgba: tuple[float, float, float, float]) -> Any:
    return unrealsdk.make_struct("LinearColor", R=rgba[0], G=rgba[1], B=rgba[2], A=rgba[3])


def load_class(path: str, pkg: str) -> UObject | None:
    try:
        return unrealsdk.find_object("Class", path)
    except ValueError:
        pass
    try:
        unrealsdk.load_package(pkg)
        return unrealsdk.find_object("Class", path)
    except Exception:  # noqa: BLE001
        logging.error(f"{LOG} Couldn't load {path}")
        return None


def find_player() -> UObject | None:
    player = weak_get(state["player"])
    if player is not None:
        return player
    for pc in unrealsdk.find_all("PlayerController", exact=False):
        if pc.Name.startswith("Default__"):
            continue
        try:
            if pc.IsLocalController() and pc.Pawn is not None:
                state["player"] = WeakPointer(pc.Pawn)
                return pc.Pawn
        except Exception:  # noqa: BLE001
            pass
    return None


def eye_texture(world_context: UObject) -> UObject | None:
    """The eye icon, imported from the PNG shipped with the mod. Re-imported if it gets collected."""
    tex = weak_get(state["eye"])
    if tex is not None:
        return tex
    path = ICON_DIR / "eye.png"
    try:
        data = resources.files(__package__).joinpath("icons", "eye.png").read_bytes()
        if not path.exists() or path.read_bytes() != data:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        lib = unrealsdk.find_class("KismetRenderingLibrary").ClassDefaultObject
        tex = lib.ImportFileAsTexture2D(world_context, str(path))
    except Exception:  # noqa: BLE001
        traceback.print_exc()
        tex = None
    if tex is not None:
        state["eye"] = WeakPointer(tex)
    return tex


def distance_m(a: UObject, b: UObject) -> float:
    la, lb = a.K2_GetActorLocation(), b.K2_GetActorLocation()
    return ((la.X - lb.X) ** 2 + (la.Y - lb.Y) ** 2 + (la.Z - lb.Z) ** 2) ** 0.5 / 100


# endregion
# region Markers


def make_marker(enemy: Enemy, pawn: UObject) -> bool:
    marker_cls = load_class(MARKER_CLASS, MARKER_PKG)
    if marker_cls is None:
        return False
    player = find_player()
    pc = player.Controller if player is not None else None

    transform = unrealsdk.make_struct(
        "Transform",
        Rotation=unrealsdk.make_struct("Quat", X=0.0, Y=0.0, Z=0.0, W=1.0),
        Translation=unrealsdk.make_struct("Vector", X=0.0, Y=0.0, Z=MARKER_HEIGHT),
        Scale3D=unrealsdk.make_struct("Vector", X=1.0, Y=1.0, Z=1.0),
    )
    comp = pawn.AddComponentByClass(unrealsdk.find_class("WidgetComponent"), False, transform, True)
    if isinstance(comp, tuple):
        comp = comp[0]
    if comp is None:
        return False
    comp.SetWidgetSpace(1)  # Screen
    comp.SetDrawSize(unrealsdk.make_struct("Vector2D", X=MARKER_SIZE, Y=MARKER_SIZE))
    comp.SetCollisionEnabled(0)
    pawn.FinishAddComponent(comp, False, transform)

    lib = unrealsdk.find_class("WidgetBlueprintLibrary").ClassDefaultObject
    widget = lib.Create(pawn, marker_cls, pc)
    if widget is None:
        comp.K2_DestroyComponent(comp)
        return False
    comp.SetWidget(widget)
    try:
        if pc is not None and pc.Player is not None:
            comp.SetOwnerPlayer(pc.Player)
    except Exception:  # noqa: BLE001
        pass
    reveal(widget)

    eye = eye_texture(widget)
    if eye is not None and widget.Icon is not None:
        widget.Icon.SetBrushFromTexture(eye, False)

    enemy.comp = WeakPointer(comp)
    enemy.widget = WeakPointer(widget)
    enemy.shown = True
    enemy.last = None
    logging.misc(f"{LOG} Added a marker to {pawn.Name}")
    return True


def reveal(widget: UObject) -> None:
    """
    The marker starts out collapsed and see-through - the interaction system fades it in with an
    animation. Show it directly instead.
    """
    if widget.GetVisibility() != 4:
        widget.SetVisibility(4)  # SelfHitTestInvisible
    content = getattr(widget, "ContentBox", None)
    if content is not None and content.GetRenderOpacity() < 1.0:
        content.SetRenderOpacity(1.0)


def set_marker(enemy: Enemy, fill: float, spotted: bool) -> None:
    widget = weak_get(enemy.widget)
    comp = weak_get(enemy.comp)
    if widget is None or comp is None:
        return
    key = (round(fill, 3), spotted)
    if not enemy.shown:
        comp.SetVisibility(True, False)
        enemy.shown = True
    reveal(widget)
    if enemy.last == key:
        return
    enemy.last = key
    tint = color(SPOTTED_COLOR if spotted else NOTICING_COLOR)
    try:
        widget.UpdateTargetMarkerProgress(fill)
        for part in (widget.ProgressCircle, widget.Icon):
            if part is not None:
                part.SetColorAndOpacity(tint)
    except Exception:  # noqa: BLE001
        traceback.print_exc()


def hide_marker(enemy: Enemy) -> None:
    comp = weak_get(enemy.comp)
    if comp is not None and enemy.shown:
        comp.SetVisibility(False, False)
    enemy.shown = False
    enemy.last = None


def destroy_marker(enemy: Enemy) -> None:
    comp = weak_get(enemy.comp)
    if comp is not None:
        try:
            comp.K2_DestroyComponent(comp)
        except Exception:  # noqa: BLE001
            pass
    enemy.comp = enemy.widget = None


# endregion
# region Status text

HUD_BARS_CLASS = "W_StaminaAndHealthBars_C"
# [HIDDEN] stays up this long after the status changes to it
HIDDEN_SHOW_TIME = 3.0
LABEL_FADE_TIME = 0.4
# Space between the text and the health bar, and where it goes if the bar can't be measured
LABEL_GAP = 4.0
DEFAULT_LABEL_BOTTOM = 40.0

STATUS_STYLES = {
    "hidden": ("[HIDDEN]", (1.0, 1.0, 1.0, 1.0)),
    "searching": ("[SEARCHING]", (1.0, 0.85, 0.1, 1.0)),
    "combat": ("[IN COMBAT]", (0.95, 0.15, 0.1, 1.0)),
}

status: dict[str, Any] = {"labels": [], "next_search": 0.0, "shown": None, "changed_at": 0.0}


def current_status(_now: float) -> str:
    return state["status"]


class StatusLabel:
    """The status text on one HUD. It sits on the HUD itself rather than inside the health bars,
    since those fade out on their own - its position is kept just above the health bar."""

    def __init__(self, label: UObject, slot: UObject, bars: UObject, anchor: UObject) -> None:
        self.label = WeakPointer(label)
        self.slot = WeakPointer(slot)
        self.parent = WeakPointer(label.GetParent())
        self.bars = WeakPointer(bars)
        # The health bar's size box - the text goes just above it
        self.anchor = WeakPointer(anchor)
        self.opacity = -1.0
        self.next_place = 0.0
        self.padding: tuple[float, float, float] | None = None
        self.health_shown = False


def add_label(bars: UObject) -> StatusLabel | None:
    """Adds the status text to a HUD, just above the health bar."""
    health = getattr(bars, "W_HealthBar", None)
    size_box = health.GetParent() if health is not None else None
    content = bars.GetParent()
    if size_box is None or content is None or not hasattr(content, "AddChildToOverlay"):
        return None

    # Styled like the HUD's other text (the magazine caliber readout), if it can be found
    template = None
    try:
        template = bars.Outer.Outer.W_WeaponUI.W_ShowMagCapacity.Caliber
    except Exception:  # noqa: BLE001
        pass
    if template is not None:
        label = unrealsdk.construct_object(template.Class, content.Outer, "IRRSDK_DetectionStatus", 0, template)
    else:
        label = unrealsdk.construct_object("IRRTextBlock", content.Outer, "IRRSDK_DetectionStatus")
    # Copying the template copies its slot too, which still points at the template's panel -
    # adding the copy anywhere would then try to remove it from that panel (and crash if the
    # panel's gone)
    label.Slot = None
    try:
        label.SetAutoWrapText(False)
    except Exception:  # noqa: BLE001
        pass
    try:
        label.SetJustification(unrealsdk.find_enum("/Script/Slate.ETextJustify")(1))  # Center
    except Exception:  # noqa: BLE001
        pass
    label.SetVisibility(3)  # HitTestInvisible
    label.SetRenderOpacity(0.0)

    slot = content.AddChildToOverlay(label)
    try:
        slot.SetHorizontalAlignment(unrealsdk.find_enum("/Script/SlateCore.EHorizontalAlignment")(2))  # Center
        slot.SetVerticalAlignment(unrealsdk.find_enum("/Script/SlateCore.EVerticalAlignment")(3))  # Bottom
    except Exception:  # noqa: BLE001
        pass
    entry = StatusLabel(label, slot, bars, size_box)
    place_label(entry, force=True)
    logging.misc(f"{LOG} Added the status text to the HUD")
    return entry


def place_label(entry: StatusLabel, force: bool = False) -> None:
    """Moves the text to just above the health bar, wherever that is on screen."""
    slot, anchor = weak_get(entry.slot), weak_get(entry.anchor)
    label = weak_get(entry.label)
    if slot is None or anchor is None or label is None:
        return
    left = right = 0.0
    bottom = DEFAULT_LABEL_BOTTOM
    try:
        lib = unrealsdk.find_class("SlateBlueprintLibrary").ClassDefaultObject
        content_geo = label.GetParent().GetCachedGeometry()
        anchor_geo = anchor.GetCachedGeometry()
        size = lib.GetLocalSize(content_geo)
        anchor_size = lib.GetLocalSize(anchor_geo)
        if size.Y > 0 and anchor_size.X > 0:
            top_left = lib.AbsoluteToLocal(
                content_geo,
                lib.LocalToAbsolute(anchor_geo, unrealsdk.make_struct("Vector2D", X=0.0, Y=0.0)),
            )
            bottom_right = lib.AbsoluteToLocal(
                content_geo,
                lib.LocalToAbsolute(anchor_geo, anchor_size),
            )
            bottom = max(0.0, size.Y - top_left.Y + LABEL_GAP)
            offset = (top_left.X + bottom_right.X) / 2 - size.X / 2
            left, right = (offset * 2, 0.0) if offset > 0 else (0.0, -offset * 2)
    except Exception:  # noqa: BLE001
        pass
    padding = (round(left, 1), round(right, 1), round(bottom, 1))
    if padding == entry.padding and not force:
        return
    entry.padding = padding
    slot.SetPadding(
        unrealsdk.make_struct("/Script/SlateCore.Margin", Left=padding[0], Top=0.0, Right=padding[1], Bottom=padding[2]),
    )


def health_opacity(entry: StatusLabel) -> float:
    """How visible the health bar is right now (the HUD fades it out when it's not needed)."""
    widget = weak_get(entry.anchor)
    bars = weak_get(entry.bars)
    opacity = 1.0
    for _ in range(12):
        if widget is None:
            break
        try:
            if int(widget.GetVisibility()) in (1, 2):  # Collapsed / Hidden
                return 0.0
            opacity *= widget.GetRenderOpacity()
        except Exception:  # noqa: BLE001
            break
        if widget is bars:
            break
        widget = widget.GetParent()
    # The bars' own root widget has no parent panel, so the walk above stops short of the bars
    # themselves - and those are what the HUD collapses when it auto-hides
    if bars is not None:
        try:
            if int(bars.GetVisibility()) in (1, 2):
                return 0.0
            opacity *= bars.GetRenderOpacity()
        except Exception:  # noqa: BLE001
            pass
    return max(0.0, min(1.0, opacity))


def update_status(now: float, dt: float) -> None:
    entries = [e for e in status["labels"] if weak_get(e.label) is not None and weak_get(e.parent) is not None]
    if not show_status.value:
        if entries:
            remove_status()
        return
    if not entries and now >= status["next_search"]:
        status["next_search"] = now + 5.0
        for bars in unrealsdk.find_all(HUD_BARS_CLASS, exact=False):
            if bars.Name.startswith("Default__"):
                continue
            try:
                entry = add_label(bars)
            except Exception:  # noqa: BLE001
                traceback.print_exc()
                entry = None
            if entry is not None:
                entries.append(entry)
        status["shown"] = None
    status["labels"] = entries
    if not entries:
        return

    current = current_status(now)
    if current != status["shown"]:
        status["shown"] = current
        status["changed_at"] = now
        text, rgba = STATUS_STYLES[current]
        slate = unrealsdk.make_struct("SlateColor", SpecifiedColor=color(rgba))
        for entry in entries:
            label = weak_get(entry.label)
            try:
                label.SetText(text)
                label.SetColorAndOpacity(slate)
            except Exception:  # noqa: BLE001
                pass

    # Always shown while enemies are fighting or searching for you; [HIDDEN] shows for a few
    # seconds after it changes, and otherwise only alongside the health bar
    forced = current != "hidden" or now - status["changed_at"] < HIDDEN_SHOW_TIME
    for entry in entries:
        label = weak_get(entry.label)
        if label is None:
            continue
        if now >= entry.next_place:
            entry.next_place = now + 0.5
            place_label(entry)
        health = health_opacity(entry)
        if (health > 0.5) != entry.health_shown:  # noqa: PLR2004
            entry.health_shown = health > 0.5  # noqa: PLR2004
            if debug_log.value:
                write_debug_lines([f"t={now:.1f} health bar {'shown' if entry.health_shown else 'hidden'}"])
        goal = max(1.0 if forced else 0.0, health)
        if entry.opacity < 0 or goal >= entry.opacity:
            # Appearing is instant; disappearing fades
            entry.opacity = goal
        else:
            entry.opacity = max(goal, entry.opacity - dt / LABEL_FADE_TIME)
        try:
            label.SetRenderOpacity(entry.opacity)
        except Exception:  # noqa: BLE001
            pass


def remove_status() -> None:
    for entry in status["labels"]:
        label = weak_get(entry.label)
        if label is None:
            continue
        try:
            if weak_get(entry.parent) is not None and weak_get(entry.slot) is not None:
                label.RemoveFromParent()
            else:
                # The HUD it was on is gone - removing it would touch freed memory
                label.Slot = None
        except Exception:  # noqa: BLE001
            pass
    status["labels"] = []
    status["shown"] = None


# endregion
# region Updating


def refresh_enemies(player: UObject) -> None:
    """Finds the enemies near enough to matter. Searching every object is slow - done rarely."""
    tracker_cls = unrealsdk.find_class(TRACKER_CLASS)
    extra_classes = {key: unrealsdk.find_class(name) for key, name in EXTRA_CLASSES.items()}
    now = time.monotonic()
    controllers = [c for c in (w() for w in state.get("controllers", [])) if c is not None]
    if now >= state.get("next_scan", 0.0) or not controllers:
        # The full search - new enemies spawn in over time, so redo it now and then
        state["next_scan"] = now + CONTROLLER_RESCAN
        controllers = [
            c for c in unrealsdk.find_all("AIController", exact=False) if not c.Name.startswith("Default__")
        ]
        state["controllers"] = [WeakPointer(c) for c in controllers]
    found: list[tuple[float, UObject, UObject, dict[str, UObject | None]]] = []
    limit = max_distance.value * 1.5
    for ctrl in controllers:
        pawn = ctrl.Pawn
        if pawn is None:
            continue
        try:
            d = distance_m(pawn, player)
        except Exception:  # noqa: BLE001
            continue
        if d > limit:
            continue
        trackers = list(pawn.K2_GetComponentsByClass(tracker_cls))
        if not trackers:
            trackers = list(ctrl.K2_GetComponentsByClass(tracker_cls))
        if trackers:
            extra: dict[str, UObject | None] = {}
            for key, cls in extra_classes.items():
                comps = list(pawn.K2_GetComponentsByClass(cls)) or list(ctrl.K2_GetComponentsByClass(cls))
                extra[key] = comps[0] if comps else None
            found.append((d, pawn, trackers[0], extra))
    found.sort(key=lambda t: t[0])
    if len(found) != state.get("last_count"):
        state["last_count"] = len(found)
        logging.misc(f"{LOG} Tracking {len(found)} enemies within {limit:.0f} m")

    enemies: dict[str, Enemy] = state["enemies"]
    keep = set()
    for _, pawn, tracker, extra in found[:MAX_TRACKED]:
        key = pawn._path_name()
        keep.add(key)
        if key not in enemies:
            enemies[key] = Enemy(pawn, tracker, extra)
    for key in list(enemies):
        if key not in keep:
            enemy = enemies.pop(key)
            destroy_marker(enemy)


def update_enemy(enemy: Enemy, player: UObject, now: float, dt: float) -> None:
    pawn = weak_get(enemy.pawn)
    tracker = weak_get(enemy.tracker)
    if pawn is None or tracker is None or pawn.Controller is None:
        # Gone, or dead (the AI controller lets go of the body)
        hide_marker(enemy)
        return

    target = tracker.GetTarget(player)
    gain, visible = 0.0, False
    if target is not None:
        perception = target.TargetData.SenseState.Perception
        gain, visible = perception.GainValue, perception.bVisible
    spotted = visible or gain >= SPOTTED_GAIN

    if state["status"] != "hidden" or state["alerted"]:
        # Enemies are fighting or hunting you - the enemy that just detected you keeps its red
        # marker for a moment, and nobody gets a meter
        if enemy.detected_at is not None and now - enemy.detected_at < detected_hold.value:
            show_marker(enemy, pawn, 1.0, True)
        elif (
            enemy.detected_at is None
            and enemy.display >= MIN_GAIN
            and (state.get("detector") is enemy or (spotted and state.get("detector") is None))
        ):
            # This enemy's spotting you is what started the fight - finish filling its meter, then
            # turn it red and hold it like normal
            state["detector"] = enemy
            enemy.display += (1.0 - enemy.display) * min(1.0, dt * FILL_EASE * 1.5)
            if enemy.display > 0.985:  # noqa: PLR2004
                raise_alert(now, enemy)
                show_marker(enemy, pawn, 1.0, True)
            else:
                show_marker(enemy, pawn, enemy.display, False)
        else:
            enemy.detected_at = None
            enemy.display = 0.0
            hide_marker(enemy)
        return

    if spotted and enemy.display < MIN_GAIN:
        # Aware of you without having noticed you first (e.g. told by a squadmate)
        raise_alert(now, None)
        hide_marker(enemy)
        return

    goal = 1.0 if spotted else min(gain / SPOTTED_GAIN, 1.0)
    enemy.display += (goal - enemy.display) * min(1.0, dt * FILL_EASE)
    if spotted and enemy.display > 0.985:
        # Fully detected: red, held for a moment, then gone
        raise_alert(now, enemy)
        show_marker(enemy, pawn, 1.0, True)
        return

    if enemy.display < MIN_GAIN and goal < MIN_GAIN:
        enemy.display = 0.0
        hide_marker(enemy)
        return
    show_marker(enemy, pawn, enemy.display, False)


def raise_alert(now: float, detector: Enemy | None) -> None:
    """You've been detected. Every other meter goes away."""
    state["alerted"] = True
    state["status"] = "combat"
    state["last_sensed"] = now
    state["detector"] = detector
    for other in state["enemies"].values():
        if other is detector:
            other.display = 1.0
            other.detected_at = now
        else:
            other.display = 0.0
            other.detected_at = None
            hide_marker(other)


def call(obj: UObject, func: str, *args: Any) -> Any:
    """Calls a game function, returning None (and noting the error once for the debug log) if it
    fails."""
    try:
        return getattr(obj, func)(*args)
    except Exception as ex:  # noqa: BLE001
        errors = debug["errors"]
        key = f"{func}{len(args)}"
        if key not in errors:
            errors[key] = f"{type(ex).__name__}: {ex}"
        return None


def truthy(result: Any) -> bool:
    """The bool a game function returned (out params come back as a tuple after it)."""
    if isinstance(result, tuple):
        result = result[0] if result else None
    return bool(result)


def recent(target: UObject, func: str, window: float) -> tuple[bool, Any]:
    """
    Asks an enemy's target data whether something (seen you, been shot at by you...) happened
    within the last few seconds. Returns whether it did, and the raw result for the debug log.
    """
    result = call(target, func, window)
    if result is None:
        result = call(target, func)
    if isinstance(result, tuple) and len(result) >= 2:  # noqa: PLR2004
        happened, since = result[0], result[1]
        return bool(happened) and isinstance(since, (int, float)) and since <= window, result
    return bool(result), result


def evaluate_enemies(now: float, player: UObject) -> None:
    """
    Works out what the enemies are doing about you, a few times a second:
    - in combat: an enemy after you can see you, can shoot you, only just lost sight of you, or
      has just shot at you / been hit by you
    - searching: an enemy is running a search for you, but isn't fighting
    - hidden: no enemy is fighting or searching for you (some may still be on alert)
    """
    if now < state.get("next_evaluate", 0.0):
        return
    state["next_evaluate"] = now + EVALUATE_INTERVAL
    world_time = call(unrealsdk.find_class("GameplayStatics").ClassDefaultObject, "GetTimeSeconds", player)
    if not isinstance(world_time, (int, float)):
        world_time = None

    write_debug = debug_log.value and now >= debug["next"]
    lines: list[str] = []
    combat = searching = 0
    for enemy in state["enemies"].values():
        pawn = weak_get(enemy.pawn)
        tracker = weak_get(enemy.tracker)
        if pawn is None or tracker is None or pawn.Controller is None:
            continue
        try:
            target = tracker.GetTarget(player)
            if target is None:
                continue
            perception = target.TargetData.SenseState.Perception
            visible = bool(perception.bVisible)
            sees = visible or perception.GainValue >= SPOTTED_GAIN

            behavior = weak_get(enemy.behavior)
            at_peace = behavior.bIsAtPeace if behavior is not None else None
            current = truthy(call(target, "IsCurrentTarget"))
            after_you = at_peace is False and current
            search = weak_get(enemy.search)
            is_searching = False
            if search is not None and search.bSearchActive:
                is_searching = any(same(t, target) for t in search.ActiveSearchTargets)
            if not (sees or after_you or is_searching or perception.GainValue >= MIN_GAIN):
                continue

            # How long ago the enemy lost sight of you (the game's own timestamp)
            lost_for = None
            if world_time is not None and not visible:
                lost_for = world_time - perception.TimeIsVisibleChanged
            shootable = truthy(call(tracker, "HasShootableTarget"))
            aim = weak_get(enemy.aim)
            shoot_status = call(aim, "GetShootStatus") if aim is not None else None
            shooting = is_shooting(shoot_status)
            seen, seen_raw = recent(target, "GetTargetSeen", EVENT_WINDOW)
            shot, shot_raw = recent(target, "GetHasTargetShotAtMe", EVENT_WINDOW)
            hurt, hurt_raw = recent(target, "GetHasTargetDamageMe", EVENT_WINDOW)

            fighting = sees or (
                after_you
                and (
                    shooting
                    or shootable
                    or (lost_for is not None and 0 <= lost_for < LOST_SIGHT_GRACE)
                    or shot
                    or hurt
                )
            )
            if fighting:
                combat += 1
            elif is_searching:
                # Only enemies actually running a search for you count - one that's merely still
                # on alert (not at peace) somewhere far off doesn't
                searching += 1

            if write_debug:
                data = weak_get(enemy.data)
                gunfire = data.AIData.LastGunfireTime if data is not None else None
                lines.append(
                    f"  {str(pawn.Name)[-10:]} d={distance_m(pawn, player):.0f} peace={at_peace} "
                    f"cur={current} vis={visible} gain={perception.GainValue:.2f} "
                    f"visT={perception.TimeIsVisibleChanged:.1f} lost={lost_for} "
                    f"search={is_searching} shoot={shoot_status} shootable={shootable} seen={seen_raw} "
                    f"shot={shot_raw} hurt={hurt_raw} gunfire={gunfire} "
                    f"-> {'FIGHT' if fighting else ('SEARCH' if is_searching else ('ALERT' if after_you else '-'))}",
                )
        except Exception as ex:  # noqa: BLE001
            if write_debug:
                lines.append(f"  error: {ex}")
            continue

    # Getting shot is always combat, whoever's doing it
    if now - state["last_hit"] < EVENT_WINDOW:
        combat += 1
    new = "combat" if combat else ("searching" if searching else "hidden")
    if new != state["status"]:
        logging.misc(f"{LOG} Status {state['status']} -> {new} ({combat} fighting, {searching} hunting)")
    if write_debug and (lines or new != state["status"]):
        debug["next"] = now + 1.0
        header = f"t={now:.1f} world={world_time} status={new} fighting={combat} hunting={searching}"
        if debug["errors"]:
            header += f" errors={debug['errors']}"
            debug["errors"] = {}
        write_debug_lines([header, *lines])
    state["status"] = new
    if new == "hidden":
        state["alerted"] = False
        state["detector"] = None


def is_shooting(status: Any) -> bool:
    """Whether an EIRRAIShootStatus means the enemy is mid-burst or between shots of one."""
    if status is None:
        return False
    name = getattr(status, "name", None) or str(status)
    if "Shooting" in name or "Recovering" in name:
        return True
    value = getattr(status, "value", status)
    return isinstance(value, int) and value in (2, 3)


def on_player_hit(args: WrappedStruct) -> None:
    """You got shot - that's combat, whatever the enemies' perception says."""
    try:
        player = find_player()
        if player is None or not same(args.DamagedActor, player):
            return
        instigator = args.InstigatedBy
        if instigator is not None and same(instigator, player.Controller):
            return  # self-inflicted
    except Exception:  # noqa: BLE001
        return
    state["last_hit"] = time.monotonic()
    state["next_evaluate"] = 0.0


@hook("/Script/Test_C.HealthComponent:OnTakeBulletDamage", Type.PRE)
def on_bullet_damage(_obj: UObject, args: WrappedStruct, _ret: Any, _func: BoundFunction) -> None:
    on_player_hit(args)


@hook("/Script/Test_C.HealthComponent:OnTakePointDamage", Type.PRE)
def on_point_damage(_obj: UObject, args: WrappedStruct, _ret: Any, _func: BoundFunction) -> None:
    on_player_hit(args)


def write_debug_lines(lines: list[str]) -> None:
    try:
        with DEBUG_FILE.open("a", encoding="utf-8") as file:
            file.write("\n".join(lines) + "\n")
    except OSError:
        pass


def same(a: UObject | None, b: UObject | None) -> bool:
    try:
        return a is not None and b is not None and a._path_name() == b._path_name()
    except Exception:  # noqa: BLE001
        return False


def show_marker(enemy: Enemy, pawn: UObject, fill: float, detected: bool) -> None:
    player = find_player()
    if player is None or distance_m(pawn, player) > max_distance.value:
        hide_marker(enemy)
        return
    if weak_get(enemy.comp) is None and not make_marker(enemy, pawn):
        return
    set_marker(enemy, fill, detected)


def update(dt: float) -> None:
    player = find_player()
    if player is None:
        if state["enemies"]:
            for enemy in state["enemies"].values():
                destroy_marker(enemy)
            state["enemies"] = {}
            state["controllers"] = []
        state["alerted"] = False
        state["status"] = "hidden"
        return
    now = time.monotonic()
    if now >= state["next_refresh"]:
        state["next_refresh"] = now + ENEMY_REFRESH
        refresh_enemies(player)
    try:
        evaluate_enemies(now, player)
    except Exception:  # noqa: BLE001
        traceback.print_exc()
    try:
        update_status(now, dt)
    except Exception:  # noqa: BLE001
        if not state.get("status_warned"):
            state["status_warned"] = True
            logging.error(f"{LOG} Couldn't update the status text")
            traceback.print_exc()
    for enemy in list(state["enemies"].values()):
        try:
            update_enemy(enemy, player, now, dt)
        except Exception:  # noqa: BLE001
            if not state.get("warned"):
                state["warned"] = True
                logging.error(f"{LOG} Couldn't update a marker")
                traceback.print_exc()
            hide_marker(enemy)


def tick(generation: int, last: float) -> None:
    if generation != alive[0]:
        return
    now = time.monotonic()
    dt = min(now - last, 0.25) if last else 0.0
    try:
        update(dt)
    except Exception:  # noqa: BLE001
        logging.error(f"{LOG} Update failed")
        traceback.print_exc()
        state["next_refresh"] = time.monotonic() + 5.0
    run_on_game_thread(lambda: tick(generation, now))


# endregion


def on_enable() -> None:
    logging.info(f"{LOG} Enabled")
    try:
        DEBUG_FILE.write_text("", encoding="utf-8")
    except OSError:
        pass
    alive[0] += 1
    generation = alive[0]
    state["next_refresh"] = 0.0
    run_on_game_thread(lambda: tick(generation, 0.0))


def on_disable() -> None:
    alive[0] += 1
    for enemy in state["enemies"].values():
        destroy_marker(enemy)
    state["enemies"] = {}
    state["player"] = None
    state["controllers"] = []
    state["alerted"] = False
    state["status"] = "hidden"
    state["next_evaluate"] = 0.0
    state["last_hit"] = -1e9
    state["detector"] = None
    remove_status()


mod = build_mod(on_enable=on_enable, on_disable=on_disable)
