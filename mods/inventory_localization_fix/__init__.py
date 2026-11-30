"""
Fixes the inconsistent capitalization of the gear slot titles.

The equipment slots mix styles ("HEADGEAR", "Plate Carrier", "backpack"). This makes all of them
title case: every word starts with a capital, with the rest lowercase.
"""

from typing import Any

import unrealsdk
from mods_base import build_mod, hook
from unrealsdk import logging
from unrealsdk.hooks import Type
from unrealsdk.unreal import BoundFunction, UObject, WeakPointer, WrappedStruct


EQUIP_SLOT = "/Game/Blueprints/InventorySystem/Widgets/W_EquipToContainer.W_EquipToContainer_C"
HEADLINE = "/Game/Blueprints/InventorySystem/Widgets/W_InventoryHeadline.W_InventoryHeadline_C"
TEXT_TRANSFORM_POLICY = "/Script/SlateCore.ETextTransformPolicy"

# Text widget address -> (widget, original text, original transform policy)
originals: dict[int, tuple[WeakPointer, str, Any]] = {}


def title_case(text: str) -> str:
    """Capitalizes the first letter of every word, and lowercases the rest."""
    return " ".join(word[:1].upper() + word[1:].lower() for word in text.split(" "))


def fix_text_widget(text_widget: UObject | None) -> None:
    """Title cases a single text block, remembering the original so we can undo it."""
    if text_widget is None:
        return

    current = str(text_widget.GetText())
    fixed = title_case(current)

    addr = text_widget._get_address()
    if addr not in originals:
        policy = None
        try:
            policy = text_widget.TextTransformPolicy
        except AttributeError:
            pass
        originals[addr] = (WeakPointer(text_widget), current, policy)

    # The game's font presets force some titles into upper/lower case at display time ("HEADGEAR",
    # "backpack"), so the stored text may already be fine - turn that transform off
    none_policy = unrealsdk.find_enum(TEXT_TRANSFORM_POLICY)["None"]
    if text_widget.TextTransformPolicy != none_policy:
        logging.misc(
            f"[Inventory Localization Fix] '{current}': transform {text_widget.TextTransformPolicy} -> None",
        )
        text_widget.SetTextTransformPolicy(none_policy)

    if fixed != current:
        text_widget.SetText(fixed)
        logging.misc(f"[Inventory Localization Fix] '{current}' -> '{fixed}'")


def fix_slot(slot_widget: UObject) -> None:
    """Fixes the title of a gear slot - its headline widget's text block."""
    headline = slot_widget.HeadlineText
    if headline is not None:
        fix_text_widget(headline.Text)


_equip_slot_cls: UObject | None = None


def get_equip_slot_class() -> UObject | None:
    """Gets the gear slot widget class, caching it - looking it up by path is slow."""
    global _equip_slot_cls
    if _equip_slot_cls is None:
        try:
            _equip_slot_cls = unrealsdk.find_class(EQUIP_SLOT)
        except ValueError:
            return None
    return _equip_slot_cls


def is_gear_slot_headline(headline: UObject) -> bool:
    """Checks if a headline widget belongs to a gear slot (its outer is the slot's widget tree)."""
    tree = headline.Outer
    owner = tree.Outer if tree is not None else None
    if owner is None:
        return False
    cls = get_equip_slot_class()
    if cls is None:
        return False
    try:
        return owner.Class._inherits(cls)
    except AttributeError:
        return False


def fix_all_slots() -> None:
    cls = get_equip_slot_class()
    if cls is None:
        # Not loaded yet - the hooks will catch them once they're created
        return
    for slot_widget in unrealsdk.find_all(cls, exact=False):
        if slot_widget.Name.startswith("Default__"):
            continue
        try:
            fix_slot(slot_widget)
        except Exception:  # noqa: BLE001
            logging.dev_warning(f"[Inventory Localization Fix] Couldn't fix {slot_widget}")


# The slot title is set when the slot is constructed. (Deliberately not hooking anything which runs
# per item or per text block - the inventory creates hundreds of those when it opens.)
@hook(f"{EQUIP_SLOT}:Construct", Type.POST)
def on_slot_updated(
    obj: UObject,
    _args: WrappedStruct,
    _ret: Any,
    _func: BoundFunction,
) -> None:
    try:
        fix_slot(obj)
    except Exception:  # noqa: BLE001
        logging.error("[Inventory Localization Fix] Failed to fix a gear slot title")
        import traceback  # noqa: PLC0415

        traceback.print_exc()


# The headline copies the slot's name into its text whenever it's (re)built
@hook(f"{HEADLINE}:PreConstruct", Type.POST)
def on_headline_pre_construct(
    obj: UObject,
    _args: WrappedStruct,
    _ret: Any,
    _func: BoundFunction,
) -> None:
    try:
        if is_gear_slot_headline(obj):
            fix_text_widget(obj.Text)
    except Exception:  # noqa: BLE001
        logging.error("[Inventory Localization Fix] Failed to fix a gear slot headline")
        import traceback  # noqa: PLC0415

        traceback.print_exc()


def on_enable() -> None:
    fix_all_slots()


def on_disable() -> None:
    # Put the original titles back
    for weak, text, policy in originals.values():
        text_widget = weak()
        if text_widget is None:
            continue
        try:
            text_widget.SetText(text)
            if policy is not None:
                text_widget.SetTextTransformPolicy(policy)
        except Exception:  # noqa: BLE001
            pass
    originals.clear()


build_mod(
    on_enable=on_enable,
    on_disable=on_disable,
)
