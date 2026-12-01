"""
Shows the exact number of rounds left when you check a magazine.

The game's mag check only shows a rough fill bar. This adds a line underneath it with the exact
count, e.g. "23 / 30".
"""

import time
from typing import Any

import unrealsdk
from keybinds.keybinds import run_on_game_thread
from mods_base import BoolOption, SpinnerOption, build_mod, hook
from unrealsdk import logging
from unrealsdk.hooks import Type
from unrealsdk.unreal import BoundFunction, UObject, WeakPointer, WrappedStruct


MAG_WIDGET = "/Game/Blueprints/InventorySystem/Widgets/WeaponUI/W_ShowMagCapacity.W_ShowMagCapacity_C"
TEXT_BLOCK = "/Script/UMG.TextBlock"
SLATE_VISIBILITY = "/Script/UMG.ESlateVisibility"

display_format = SpinnerOption(
    "Display Format",
    "23 / 30",
    ["23 / 30", "23", "23 rounds", "77%", "23 / 30 (77%)"],
    wrap_enabled=True,
    description="How the round count is shown under the mag check bar.",
)
show_empty_warning = BoolOption(
    "Empty Mag Warning",
    True,
    description="Shows \"EMPTY\" instead of a count when the magazine has no rounds left.",
)

# Mag widget address -> (widget, our label)
labels: dict[int, tuple[WeakPointer, WeakPointer]] = {}


def format_count(count: int, max_count: int) -> str:
    if count <= 0 and show_empty_warning.value:
        return "EMPTY"

    percent = round(100 * count / max_count) if max_count > 0 else 0
    match display_format.value:
        case "23":
            return str(count)
        case "23 rounds":
            return f"{count} ROUND{'' if count == 1 else 'S'}"
        case "77%":
            return f"{percent}%"
        case "23 / 30 (77%)":
            return f"{count} / {max_count} ({percent}%)"
        case _:
            return f"{count} / {max_count}"


def get_label(widget: UObject) -> UObject | None:
    """Gets (creating if needed) our count label inside the given mag check widget."""
    addr = widget._get_address()
    existing = labels.get(addr)
    if existing is not None:
        weak_widget, weak_label = existing
        if weak_widget() is not None and (label := weak_label()) is not None:
            return label

    # Drop anything stale
    for key in [k for k, (w, lbl) in labels.items() if w() is None or lbl() is None]:
        del labels[key]

    caliber = widget.Caliber
    anchor = caliber if caliber is not None else widget.ProgressBar_39
    if anchor is None:
        return None
    box = anchor.GetParent()
    if box is None:
        return None

    label = unrealsdk.construct_object(TEXT_BLOCK, widget.WidgetTree)

    # Copy the caliber text's look, so it matches the rest of the widget
    if caliber is not None:
        for prop in ("Font", "ColorAndOpacity", "ShadowOffset", "ShadowColorAndOpacity"):
            try:
                setattr(label, prop, getattr(caliber, prop))
            except (AttributeError, TypeError, ValueError):
                pass

    try:
        slot = box.AddChildToVerticalBox(label)
    except AttributeError:
        slot = box.AddChild(label)

    if slot is not None and anchor.Slot is not None:
        try:
            slot.SetHorizontalAlignment(anchor.Slot.HorizontalAlignment)
        except (AttributeError, TypeError, ValueError):
            pass

    labels[addr] = (WeakPointer(widget), WeakPointer(label))
    return label


@hook(f"{MAG_WIDGET}:OnWeaponShowMagCapacity_Event", Type.POST)
def on_show_mag_capacity(
    obj: UObject,
    args: WrappedStruct,
    _ret: Any,
    _func: BoundFunction,
) -> None:
    try:
        label = get_label(obj)
    except Exception:  # noqa: BLE001
        logging.error("[Mag Check Counter] Failed to add the count label")
        import traceback  # noqa: PLC0415

        traceback.print_exc()
        return

    if label is None:
        return

    if args.Trigger:
        label.SetText(format_count(args.MagCapacity, args.MaxMagCapacity))
        label.SetVisibility(unrealsdk.find_enum(SLATE_VISIBILITY).HitTestInvisible)

    # The game fades the rest of the widget out after the check ends, rather than hiding it at once.
    # Keep our label in step with the caliber text (or the fill bar, for empty mags) until it's gone.
    start_following(obj)


# Mag widget addresses currently being followed
following: set[int] = set()
FOLLOW_TIMEOUT = 30.0


def effective_opacity(widget: UObject) -> float:
    """How visible a widget actually is: its own and all its parents' opacity, 0 if hidden."""
    opacity = 1.0
    current: UObject | None = widget
    while current is not None:
        if not current.IsVisible():
            return 0.0
        opacity *= current.GetRenderOpacity()
        current = current.GetParent()
    return opacity


def start_following(widget: UObject) -> None:
    addr = widget._get_address()
    if addr in following:
        return
    following.add(addr)
    weak = WeakPointer(widget)
    deadline = time.monotonic() + FOLLOW_TIMEOUT
    # The caliber may still be fading in on the first frames - only stop once it's been seen and
    # then disappears
    seen_visible = [False]

    def stop(label: UObject | None) -> None:
        following.discard(addr)
        if label is not None:
            label.SetVisibility(unrealsdk.find_enum(SLATE_VISIBILITY).Collapsed)
            label.SetRenderOpacity(1.0)

    def step() -> None:
        target = weak()
        entry = labels.get(addr)
        label = entry[1]() if entry is not None else None
        if target is None or label is None or not mod.is_enabled:
            following.discard(addr)
            return
        # Follow the caliber text - except when the mag is empty, where the game hides it, so
        # follow the fill bar instead
        caliber = target.Caliber
        try:
            reference = None
            opacity = 0.0
            for candidate in (caliber, target.ProgressBar_39):
                if candidate is None:
                    continue
                opacity = effective_opacity(candidate)
                if opacity > 0.01:  # noqa: PLR2004
                    reference = candidate
                    break
        except Exception:  # noqa: BLE001
            stop(label)
            return

        if reference is not None:
            seen_visible[0] = True
            label.SetRenderOpacity(reference.GetRenderOpacity())
            if caliber is not None and reference._get_address() == caliber._get_address():
                label.SetColorAndOpacity(caliber.ColorAndOpacity)
        elif seen_visible[0]:
            stop(label)
            return
        else:
            label.SetRenderOpacity(0.0)

        if time.monotonic() > deadline:
            stop(label)
            return
        run_on_game_thread(step)

    run_on_game_thread(step)


def on_disable() -> None:
    # Hide any labels we've added, they'd otherwise stay stuck on the last count
    visibility = unrealsdk.find_enum(SLATE_VISIBILITY)
    for weak_widget, weak_label in labels.values():
        if weak_widget() is not None and (label := weak_label()) is not None:
            label.SetVisibility(visibility.Collapsed)


mod = build_mod(on_disable=on_disable)
