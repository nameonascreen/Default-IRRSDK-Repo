"""
Secure Container - a Tarkov-style secure container.

Adds a "Secure Container" gear slot below the backpack, holding a secure container item with its
own grid. Whatever you put in it is kept when you die, and the container itself can't be dropped,
discarded, moved or looted.

It comes in five tiers - Field (2x2), Recon (3x2), Titanium (3x3), Monarch (4x3) and Sovereign (4x4)
- starting at the Field Case. Upgrade it, for cash, at the toolbox on the hideout workbench.

How it works, using the game's own inventory system:
- The player's gear slots are entries in DA_PlayerContainerSettings. We add one more entry, an
  equip-to slot that only accepts the secure container item.
- The secure container item is a new item definition, based on the Key & Intel Case, with a grid.
- The player inventory's PersistentContainerIndexes is the game's list of slots that survive death
  (it's how the device, melee and binoculars slots work). The new slot is added to it.
- The inventory screen is hand-built, so the slot widget and the grid section are added to it.
- Each tier is its own item definition. Upgrading swaps the definition in place and rebuilds the
  grid's slots around what's already in it.
- Tier icons are PNGs shipped with the mod, imported as textures at runtime.
- The upgrade station is a spawned toolbox with a hold interaction, copied from a hideout terminal.
"""

from __future__ import annotations

import math
import tempfile
import time
import traceback
from importlib import resources
from pathlib import Path
from typing import Any

import unrealsdk
from keybinds.keybinds import run_on_game_thread
from mods_base import BoolOption, ButtonOption, HiddenOption, build_mod, hook
from unrealsdk import logging
from unrealsdk.hooks import Block, Type
from unrealsdk.unreal import BoundFunction, UObject, WeakPointer, WrappedStruct

LOG = "[Secure Container]"

PLAYER_CONTAINERS_PKG = "/Game/Blueprints/InventorySystem/Objects/DefaultContainerSettings/DA_PlayerContainerSettings"
PLAYER_CONTAINERS = PLAYER_CONTAINERS_PKG + ".DA_PlayerContainerSettings"
KEY_CASE_PKG = "/Game/Blueprints/InventorySystem/Items/Containers/Key_Intel_Case/ID_Key_Intel_Case"
KEY_CASE = KEY_CASE_PKG + ".ID_Key_Intel_Case"
KEY_CASE_ICON_PKG = "/Game/Blueprints/InventorySystem/Items/Containers/Key_Intel_Case/Material/T_Key_Intel_Case_Icon"
KEY_CASE_ICON = KEY_CASE_ICON_PKG + ".T_Key_Intel_Case_Icon"
ITEM_CASE_PKG = "/Game/Blueprints/InventorySystem/Items/Containers/Item_Case/ID_Item_Case"
ITEM_CASE = ITEM_CASE_PKG + ".ID_Item_Case"
PLAYER_INV_WIDGET = "/Game/Blueprints/InventorySystem/Widgets/W_PlayerInventory.W_PlayerInventory_C"
PLAYER_CHARACTER = "/Game/Blueprints/Gameloop/BP_IRR_PlayerCharacter.BP_IRR_PlayerCharacter_C"
INVENTORY_COMPONENT = "/Script/Test_C.InventoryComponent"

ITEM_DEF_NAME = "ID_IRRSDK_SecureContainer"
SLOT_ENTRY_NAME = "U_IRRSDK_SecureContainer"
CONTAINER_NAME = "SecureContainer"
# The item needs a registered gameplay tag, or the inventory won't accept it anywhere (including
# its own slot). New tags can't be registered at runtime, so use the first of these that exists and
# that no other item uses. The slot only accepts this tag; the move/drop guards below stop the item
# from leaving it.
ITEM_TAG_CANDIDATES = (
    "Inventory.Items.Containers.Secure Container",
    "Inventory.Equipment Slots.Secure Container",
    "Inventory.Equipment Slots.Gadget",
    "Inventory.Equipment Slots.Belt",
)
# The slot's own tag is only used to look the slot up, so it doesn't need to be registered
SLOT_TAG = "IRRSDK.Equipment Slots.Secure Container"

SLOT_HEADLINE = "Secure Container"
SECTION_NAME = "IRRSDK_SecureBox"

# region Helpers


def load(path: str, package: str, cls: str) -> UObject | None:
    try:
        return unrealsdk.find_object(cls, path)
    except ValueError:
        pass
    try:
        unrealsdk.load_package(package)
        return unrealsdk.find_object(cls, path)
    except Exception:  # noqa: BLE001
        logging.error(f"{LOG} Couldn't load {path}")
        return None


def transient_package() -> UObject:
    return unrealsdk.find_object("Package", "/Engine/Transient")


def new_guid() -> WrappedStruct:
    return unrealsdk.find_class("KismetGuidLibrary").ClassDefaultObject.NewGuid()


def guid_key(g: WrappedStruct) -> tuple[int, int, int, int]:
    return (g.A, g.B, g.C, g.D)


def make_tag(name: str) -> WrappedStruct:
    return unrealsdk.make_struct("/Script/GameplayTags.GameplayTag", TagName=name)


def is_registered_tag(name: str) -> bool:
    lib = unrealsdk.find_class("BlueprintGameplayTagLibrary").ClassDefaultObject
    tag = make_tag(name)
    # A non-exact match goes through the tag manager, which only knows registered tags
    return bool(lib.MatchesTag(tag, tag, False))


def item_tag() -> str:
    tag = state.get("item_tag")
    if tag is None:
        tag = next((t for t in ITEM_TAG_CANDIDATES if is_registered_tag(t)), ITEM_TAG_CANDIDATES[-1])
        state["item_tag"] = tag
        logging.info(f"{LOG} Using item tag '{tag}'")
    return tag


def widget_lib() -> UObject:
    return unrealsdk.find_class("WidgetBlueprintLibrary").ClassDefaultObject


def same(a: UObject | None, b: UObject | None) -> bool:
    return a is not None and b is not None and a._get_address() == b._get_address()


# endregion
# region Definitions

# (name, grid columns, grid rows, cost to upgrade *to* this tier). The name is shown in full on the
# item too, rather than an abbreviation.
TIERS = (
    ("Field Case", 2, 2, 0),
    ("Recon Case", 3, 2, 10000),
    ("Titanium Case", 3, 3, 25000),
    ("Monarch Case", 4, 3, 50000),
    ("Sovereign Case", 4, 4, 75000),
)
DESCRIPTION = (
    "A hardened container strapped to your body. Whatever you keep in it stays with you, even if "
    "you don't make it out."
)
# The single 3x3 container from before tiers existed. Still created so old saves load, then swapped
# for a tier.
LEGACY_DEF_NAME = ITEM_DEF_NAME

state: dict[str, Any] = {"tier_defs": [None] * len(TIERS), "legacy_def": None}


def tier_def_name(tier: int) -> str:
    return f"{ITEM_DEF_NAME}_T{tier + 1}"


def weak_get(weak: WeakPointer | None) -> UObject | None:
    return weak() if weak is not None else None


def tier_of_def(d: UObject | None) -> int | None:
    """The tier index of one of our definitions, -1 for the legacy one, None if it isn't ours."""
    if d is None:
        return None
    try:
        name = d.Name
    except Exception:  # noqa: BLE001
        return None
    if name == LEGACY_DEF_NAME:
        return -1
    if name.startswith(ITEM_DEF_NAME + "_T"):
        try:
            tier = int(name[len(ITEM_DEF_NAME) + 2 :]) - 1
        except ValueError:
            return None
        return tier if 0 <= tier < len(TIERS) else None
    return None


def is_secure_item(item: WrappedStruct) -> bool:
    """Checks if an item is the secure container (by definition, or by its UID)."""
    try:
        if tier_of_def(item.ItemDefinition) is not None:
            return True
        uid = state.get("item_uid")
        return uid is not None and guid_key(item.ItemUID) == uid
    except Exception:  # noqa: BLE001
        return False


def make_def(name: str, display: str, abbreviation: str, cols: int, rows: int) -> UObject | None:
    """Creates (or refreshes) one secure container item definition."""
    try:
        existing = unrealsdk.find_object("IRRItemDefinition", f"/Engine/Transient.{name}")
    except ValueError:
        existing = None
    if existing is not None:
        # May be left over from an older version of this mod - keep it current
        existing.ItemIdentifier.TagName = item_tag()
        existing.ItemAppearance.Name = display
        existing.ItemAppearance.Abbreviation = abbreviation
        try:
            existing.ItemContainers[0].ContainerSize.X = cols
            existing.ItemContainers[0].ContainerSize.Y = rows
        except Exception:  # noqa: BLE001
            pass
        return existing

    key_case = load(KEY_CASE, KEY_CASE_PKG, "IRRItemDefinition")
    item_case = load(ITEM_CASE, ITEM_CASE_PKG, "IRRItemDefinition")
    if key_case is None or item_case is None:
        return None

    # Public | Standalone | MarkAsRootSet - level loads collect garbage without regard for
    # Standalone outside the editor, so it has to be rooted to survive
    d = unrealsdk.construct_object(key_case.Class, transient_package(), name, 0x83, key_case)
    d.ItemIdentifier.TagName = item_tag()
    d.ItemAppearance.Name = display
    d.ItemAppearance.Abbreviation = abbreviation
    d.ItemAppearance.Description = DESCRIPTION

    grid = unrealsdk.construct_object(
        key_case.ItemContainers[0].Class,
        d,
        "IRRSDK_SecureGrid",
        0,
        key_case.ItemContainers[0],
    )
    grid.ContainerSize.X = cols
    grid.ContainerSize.Y = rows
    # The item case accepts any item that isn't a container or a weapon
    grid.SupportedItems = list(item_case.ItemContainers[0].SupportedItems)
    d.ItemContainers = [grid]
    logging.info(f"{LOG} Created the {display}")
    return d


def tier_def(tier: int) -> UObject | None:
    d = weak_get(state["tier_defs"][tier])
    if d is None:
        name, cols, rows, _ = TIERS[tier]
        d = make_def(tier_def_name(tier), name, name, cols, rows)
        state["tier_defs"][tier] = WeakPointer(d) if d is not None else None
    return d


def legacy_def() -> UObject | None:
    d = weak_get(state["legacy_def"])
    if d is None:
        d = make_def(LEGACY_DEF_NAME, "Secure Container", "Secure", 3, 3)
        state["legacy_def"] = WeakPointer(d) if d is not None else None
    return d


def ensure_item_defs() -> bool:
    """Creates every item definition. They all have to exist before a save referencing them loads."""
    ok = legacy_def() is not None
    for tier in range(len(TIERS)):
        ok = tier_def(tier) is not None and ok
    return ok


def ensure_item_def() -> UObject | None:
    """The starting (T1) definition."""
    ensure_item_defs()
    return tier_def(0)


def player_containers() -> UObject | None:
    return load(PLAYER_CONTAINERS, PLAYER_CONTAINERS_PKG, "IRRDefaultContainerSettings")


def slot_index(da: UObject | None = None) -> int:
    """Index of our slot in the player's default container list, or -1."""
    da = da or player_containers()
    if da is None:
        return -1
    for i, entry in enumerate(da.DefaultContainerList):
        if entry is not None and str(entry.ContainerName) == CONTAINER_NAME:
            return i
    return -1


def ensure_slot_entry() -> int:
    """Adds the secure container slot to the player's container settings. Returns its index."""
    da = player_containers()
    if da is None:
        return -1
    idx = slot_index(da)
    if idx >= 0:
        # May be left over from an older version of this mod - keep what it accepts current
        try:
            supported = da.DefaultContainerList[idx].ContainerSettings.SupportedItems[0].SupportedItems
            if [str(t.TagName) for t in supported.GameplayTags] != [item_tag()]:
                supported.GameplayTags = [make_tag(item_tag())]
        except Exception:  # noqa: BLE001
            pass
        return idx
    d = ensure_item_def()
    if d is None:
        return -1

    backpack = next(
        (e for e in da.DefaultContainerList if e is not None and str(e.EquipmentSlot.TagName).endswith(".Backpack")),
        None,
    )
    if backpack is None:
        logging.error(f"{LOG} Couldn't find the backpack slot to copy")
        return -1

    entry = unrealsdk.construct_object(backpack.Class, da, SLOT_ENTRY_NAME, 0, backpack)
    entry.ContainerName = CONTAINER_NAME
    entry.EquipmentSlot.TagName = SLOT_TAG

    settings = unrealsdk.construct_object(
        backpack.ContainerSettings.Class,
        entry,
        "IRRSDK_SecureSlotSettings",
        0,
        backpack.ContainerSettings,
    )
    supported = unrealsdk.construct_object("InventorySupportedItems", settings, "IRRSDK_SecureSlotSupported")
    supported.SupportedItems.GameplayTags = [make_tag(item_tag())]
    settings.SupportedItems = [supported]
    entry.ContainerSettings = settings

    da.DefaultContainerList.append(entry)
    idx = len(da.DefaultContainerList) - 1
    logging.info(f"{LOG} Added the secure container slot as container {idx}")
    return idx


# endregion
# region Inventory


def find_player_inventory() -> UObject | None:
    """The local player's inventory. Cached - searching every object is too slow to do often."""
    inv = weak_get(state.get("player_inv"))
    if inv is not None:
        return inv
    now = time.monotonic()
    if now < state.get("next_inv_search", 0.0):
        return None
    state["next_inv_search"] = now + 1.0
    try:
        cls = unrealsdk.find_class(PLAYER_CHARACTER)
    except ValueError:
        return None
    for ch in unrealsdk.find_all(cls, exact=False):
        if ch.Name.startswith("Default__"):
            continue
        try:
            if not ch.IsLocallyControlled():
                continue
        except Exception:  # noqa: BLE001
            pass
        inv = ch.BP_InventoryComponent
        if inv is not None:
            state["player_inv"] = WeakPointer(inv)
        return inv
    return None


def ensure_persistent(inv: UObject, idx: int) -> None:
    indexes = list(inv.PersistentContainerIndexes)
    if idx not in indexes:
        inv.PersistentContainerIndexes.append(idx)
        logging.misc(f"{LOG} Marked container {idx} as kept on death")


def find_main_container(inv: UObject, uid: WrappedStruct) -> tuple[int, WrappedStruct | None]:
    key = guid_key(uid)
    for i, mc in enumerate(inv.MainContainers):
        if guid_key(mc.MainContainerUID) == key:
            return i, mc
    return -1, None


def ensure_main_container(inv: UObject, idx: int) -> WrappedStruct | None:
    """Makes sure the inventory has a main container for our slot (older saves won't)."""
    uids = inv.MainContainerUIDs
    if len(uids) > idx:
        _, mc = find_main_container(inv, uids[idx])
        return mc
    if len(uids) != idx:
        # Something else changed the slot list - don't guess
        logging.dev_warning(f"{LOG} Inventory has {len(uids)} slots, expected {idx}")
        return None

    da = player_containers()
    settings = da.DefaultContainerList[idx].ContainerSettings
    uid = new_guid()
    mc = unrealsdk.make_struct(
        "MainContainer",
        MainContainerUID=uid,
        ContainerElements=[
            unrealsdk.make_struct(
                "ContainerElement",
                ContainerSettings=settings,
                ContainerSlots=[unrealsdk.make_struct("ContainerSlot", Index=0, Row=0, Column=0, bEnabled=True)],
                ContainerTier=-1,
            ),
        ],
        ContainerItems=[],
    )
    inv.MainContainers.append(mc)
    inv.MainContainerUIDs.append(uid)
    logging.info(f"{LOG} Added the secure container slot to the inventory")
    _, added = find_main_container(inv, uid)
    return added


def ensure_item(inv: UObject, mc: WrappedStruct) -> None:
    """Puts the secure container item in its slot, if it isn't there."""
    if not ensure_item_defs():
        return
    for it in mc.ContainerItems:
        tier = tier_of_def(it.ItemDefinition)
        if tier is None:
            continue
        state["item_uid"] = guid_key(it.ItemUID)
        if tier < 0:
            migrate_legacy(inv, it)
        return
    if len(mc.ContainerItems) > 0:
        # Something else is in the slot (e.g. a save from a different version) - leave it alone
        return
    d = tier_def(0)
    mc_index, _ = find_main_container(inv, mc.MainContainerUID)
    default_item = unrealsdk.make_struct(
        "DefaultItem",
        ItemType=1,
        ItemDefinition=d,
        Count=1,
    )
    inv.AddDefaultItem(default_item, mc_index, 0, 0, False, new_guid())
    _, mc = find_main_container(inv, mc.MainContainerUID)
    if mc is not None and any(same(it.ItemDefinition, d) for it in mc.ContainerItems):
        logging.info(f"{LOG} Equipped the {TIERS[0][0]}")
    else:
        logging.error(f"{LOG} Couldn't equip the secure container")


def secure_item(inv: UObject) -> tuple[WrappedStruct | None, int | None]:
    """The secure container item in its slot, and its tier."""
    idx = slot_index()
    if idx < 0 or len(inv.MainContainerUIDs) <= idx:
        return None, None
    _, mc = find_main_container(inv, inv.MainContainerUIDs[idx])
    if mc is None:
        return None, None
    for it in mc.ContainerItems:
        tier = tier_of_def(it.ItemDefinition)
        if tier is not None:
            return it, tier
    return None, None


# region Regridding

ZERO_GUID = (0, 0, 0, 0)


def grid_layout(inv: UObject) -> tuple[bool, bool]:
    """
    Works out how the game lays out grid slots, from a grid in the inventory that isn't square.

    Returns (columns follow ContainerSize.X, slots are stored row by row).
    """
    cached = state.get("grid_layout")
    if cached is not None:
        return cached
    layout = (True, True)
    try:
        for mc in inv.MainContainers:
            for el in mc.ContainerElements:
                settings = el.ContainerSettings
                size = getattr(settings, "ContainerSize", None) if settings is not None else None
                if size is None or size.X == size.Y or len(el.ContainerSlots) != size.X * size.Y:
                    continue
                slots = [(s.Index, s.Row, s.Column) for s in el.ContainerSlots]
                size_x, size_y = round(size.X), round(size.Y)
                cols_are_x = max(c for _, _, c in slots) + 1 == size_x
                cols = size_x if cols_are_x else size_y
                rows = size_y if cols_are_x else size_x
                row_major = all(i == r * cols + c for i, r, c in slots)
                col_major = all(i == c * rows + r for i, r, c in slots)
                layout = (cols_are_x, row_major or not col_major)
                state["grid_layout"] = layout
                logging.misc(f"{LOG} Grid layout: columns={'X' if cols_are_x else 'Y'}, row major={layout[1]}")
                return layout
    except Exception:  # noqa: BLE001
        traceback.print_exc()
    return layout


def regrid(inv: UObject, item: WrappedStruct, new_def: UObject, force: bool = False) -> bool:
    """
    Swaps the secure container for another tier, in place, keeping everything in it where it is.

    Fails (without changing anything) if the new grid is smaller and something is in the cut-off
    part, unless forced.
    """
    _, grid_mc = find_main_container(inv, item.ItemUID)
    new_grid = new_def.ItemContainers[0]
    cols_are_x, row_major = grid_layout(inv)
    size_x, size_y = round(new_grid.ContainerSize.X), round(new_grid.ContainerSize.Y)
    cols = size_x if cols_are_x else size_y
    rows = size_y if cols_are_x else size_x

    def index_of(r: int, c: int) -> int:
        return r * cols + c if row_major else c * rows + r

    if grid_mc is not None and len(grid_mc.ContainerElements) > 0:
        el = grid_mc.ContainerElements[0]
        old = {}
        by_index = {}
        for s in el.ContainerSlots:
            entry = (s.Row, s.Column, bool(s.bEnabled), guid_key(s.HostingUID))
            old[(s.Row, s.Column)] = entry
            by_index[s.Index] = entry
        if not force and any(
            h != ZERO_GUID and (r >= rows or c >= cols) for r, c, _, h in old.values()
        ):
            return False

        new_slots = []
        for r in range(rows):
            for c in range(cols):
                prev = old.get((r, c))
                hosting = prev[3] if prev is not None else ZERO_GUID
                new_slots.append(
                    unrealsdk.make_struct(
                        "ContainerSlot",
                        Index=index_of(r, c),
                        Row=r,
                        Column=c,
                        bEnabled=prev[2] if prev is not None else True,
                        HostingUID=unrealsdk.make_struct(
                            "Guid", A=hosting[0], B=hosting[1], C=hosting[2], D=hosting[3]
                        ),
                    ),
                )
        new_slots.sort(key=lambda s: s.Index)

        # Everything inside points at its top left slot by index
        moves = []
        for i, child in enumerate(grid_mc.ContainerItems):
            if child.ContainerIndex != 0 or child.SlotIndex < 0:
                continue
            prev = by_index.get(child.SlotIndex)
            if prev is not None:
                moves.append((i, index_of(prev[0], prev[1])))

        el.ContainerSettings = new_grid
        el.ContainerSlots = new_slots
        for i, new_index in moves:
            grid_mc.ContainerItems[i].SlotIndex = new_index

    item.ItemDefinition = new_def
    try:
        item.SoftItemDefinition = new_def
    except Exception:  # noqa: BLE001
        pass
    return True


def migrate_legacy(inv: UObject, item: WrappedStruct) -> None:
    """Swaps the pre-tiers container for the first tier (or the first one its contents fit in)."""
    for tier in range(len(TIERS)):
        d = tier_def(tier)
        if d is not None and regrid(inv, item, d):
            logging.info(f"{LOG} Replaced the old secure container with the {TIERS[tier][0]}")
            save_inventory()
            refresh_ui()
            return
    logging.error(f"{LOG} Couldn't replace the old secure container")


# endregion


last_inventory: list[WeakPointer | None] = [None]


def check_inventory() -> None:
    idx = ensure_slot_entry()
    if idx < 0:
        return
    inv = find_player_inventory()
    if inv is None:
        return
    # Wait until the game has built the inventory
    if len(inv.MainContainerUIDs) < idx:
        return
    ensure_persistent(inv, idx)
    mc = ensure_main_container(inv, idx)
    if mc is None:
        return
    ensure_item(inv, mc)
    check_pending_reset()


# endregion
# region UI


def find_child(panel: UObject, name: str) -> UObject | None:
    for i in range(panel.GetChildrenCount()):
        child = panel.GetChildAt(i)
        if child is not None and child.Name == name:
            return child
    return None


def find_slot_widget(gear_column: UObject) -> UObject | None:
    """Finds our slot in the gear column (it's the only one with this headline)."""
    for i in range(gear_column.GetChildrenCount()):
        child = gear_column.GetChildAt(i)
        try:
            if child is not None and str(child.Headline) == SLOT_HEADLINE:
                return child
        except AttributeError:
            pass
    return None


def copy_props(src: UObject, dst: UObject, names: tuple[str, ...]) -> None:
    for prop in names:
        try:
            setattr(dst, prop, getattr(src, prop))
        except Exception:  # noqa: BLE001
            logging.dev_warning(f"{LOG} Couldn't copy {prop}")


def slot_layout(slot: UObject) -> dict[str, Any]:
    """Reads a panel slot's layout into plain values (the slot is destroyed when its child moves)."""
    out: dict[str, Any] = {}
    try:
        p = slot.Padding
        out["padding"] = (p.Left, p.Top, p.Right, p.Bottom)
    except Exception:  # noqa: BLE001
        pass
    for prop in ("HorizontalAlignment", "VerticalAlignment"):
        try:
            out[prop] = int(getattr(slot, prop))
        except Exception:  # noqa: BLE001
            pass
    try:
        out["size"] = (int(slot.Size.SizeRule), slot.Size.Value)
    except Exception:  # noqa: BLE001
        pass
    return out


def apply_layout(slot: UObject, layout: dict[str, Any]) -> None:
    with_suppress = lambda f: _try(f)  # noqa: E731
    if "padding" in layout:
        left, top, right, bottom = layout["padding"]
        with_suppress(lambda: slot.SetPadding(
            unrealsdk.make_struct("/Script/SlateCore.Margin", Left=left, Top=top, Right=right, Bottom=bottom),
        ))
    if "HorizontalAlignment" in layout:
        with_suppress(lambda: slot.SetHorizontalAlignment(layout["HorizontalAlignment"]))
    if "VerticalAlignment" in layout:
        with_suppress(lambda: slot.SetVerticalAlignment(layout["VerticalAlignment"]))
    if "size" in layout:
        rule, value = layout["size"]
        with_suppress(lambda: slot.SetSize(
            unrealsdk.make_struct("/Script/UMG.SlateChildSize", SizeRule=rule, Value=value),
        ))


def _try(f: Any) -> None:
    try:
        f()
    except Exception:  # noqa: BLE001
        pass


def insert_child(panel: UObject, index: int, child: UObject) -> UObject:
    """Inserts a widget into a panel at an index (UMG only exposes adding at the end)."""
    moved = []
    while panel.GetChildrenCount() > index:
        last = panel.GetChildAt(index)
        moved.append((last, slot_layout(last.Slot)))
        panel.RemoveChildAt(index)
    new_slot = panel.AddChild(child)
    for widget, layout in moved:
        apply_layout(panel.AddChild(widget), layout)
    return new_slot


def copy_slot(src: UObject, dst: UObject) -> None:
    for prop, setter in (
        ("Padding", "SetPadding"),
        ("HorizontalAlignment", "SetHorizontalAlignment"),
        ("VerticalAlignment", "SetVerticalAlignment"),
        ("Size", "SetSize"),
    ):
        try:
            getattr(dst, setter)(getattr(src, prop))
        except Exception:  # noqa: BLE001
            pass


def inject_ui(widget: UObject) -> None:
    """Adds the secure container slot and its grid section to the player inventory screen."""
    inv = widget.InventoryComponent
    idx = slot_index()
    if inv is None or idx < 0 or len(inv.MainContainerUIDs) <= idx:
        return
    uid = inv.MainContainerUIDs[idx]

    backpack_slot = widget.BackpackSlot
    gear_column = backpack_slot.GetParent()
    backpack_box = widget.BackpackBox
    middle_column = backpack_box.GetParent()

    slot_widget = find_slot_widget(gear_column)
    if slot_widget is None:
        owner = widget.GetOwningPlayer()

        # The grid section in the middle column, below the backpack's
        section = unrealsdk.construct_object("VerticalBox", widget.WidgetTree, SECTION_NAME)
        header_src = widget.BackpackSection
        header = widget_lib().Create(widget, header_src.Class, owner)
        copy_props(header_src, header, ("Font Preset",))
        header.SectionName = "Secure Container"
        header_slot = section.AddChildToVerticalBox(header)
        copy_slot(header_src.Slot, header_slot)
        holder_src = widget.BackpackContainer
        holder = unrealsdk.construct_object("HorizontalBox", widget.WidgetTree, "IRRSDK_SecureContainer")
        holder_slot = section.AddChildToVerticalBox(holder)
        copy_slot(holder_src.Slot, holder_slot)
        section_slot = insert_child(middle_column, middle_column.GetChildIndex(backpack_box) + 1, section)
        copy_slot(backpack_box.Slot, section_slot)
        try:
            header.SetText("Secure Container")
        except Exception:  # noqa: BLE001
            pass

        # The slot in the gear column, below the backpack's
        slot_widget = widget_lib().Create(widget, backpack_slot.Class, owner)
        copy_props(
            backpack_slot,
            slot_widget,
            (
                "bUseHeadline",
                "EquipToSlotSize",
                "bCheckOnDragStart",
                "bAddItemContainer",
                "bIsRotated",
                "BackgroundImage",
                "Item Container Padding",
                "Item Appearance",
                "EquipToBackgroundBrush",
                "KeyInfo",
                "bAllowTooltip",
                "bAllowHover",
            ),
        )

        slot_widget.Headline = SLOT_HEADLINE
        slot_widget.OverrideEquipToBox = holder
        gear_slot = insert_child(gear_column, gear_column.GetChildIndex(backpack_slot) + 1, slot_widget)
        copy_slot(backpack_slot.Slot, gear_slot)
        logging.info(f"{LOG} Added the secure container to the inventory screen")

    state["slot_widget"] = WeakPointer(slot_widget)
    match_slot_look(backpack_slot, slot_widget)
    # The container never leaves its slot, so there's nothing to drag it to, and no right-click menu
    slot_widget.bAllowDragAndDrop = False
    slot_widget.bAllowContextMenu = False
    slot_widget.InitContainerElement(inv, None, uid, 0)


SLOT_BORDERS = ("EquipToBorder", "EquipToBackground_Topo", "EquipToBackground_Color", "DragEnterHighlight")


def match_slot_look(src: UObject, dst: UObject) -> None:
    """Makes our slot look like the backpack's (its borders are styled when it's constructed, which
    happened before we copied the backpack's settings over)."""
    _try(lambda: dst.PreConstruct(False))
    for name in SLOT_BORDERS:
        a = getattr(src, name, None)
        b = getattr(dst, name, None)
        if a is None or b is None:
            continue
        _try(lambda a=a, b=b: b.SetBrush(a.Background))
        _try(lambda a=a, b=b: b.SetBrushColor(a.BrushColor))
        _try(lambda a=a, b=b: b.SetContentColorAndOpacity(a.ContentColorAndOpacity))
        _try(lambda a=a, b=b: b.SetPadding(a.Padding))
        _try(lambda a=a, b=b: b.SetVisibility(a.GetVisibility()))
        _try(lambda a=a, b=b: b.SetRenderOpacity(a.GetRenderOpacity()))


def remove_ui() -> None:
    for widget in unrealsdk.find_all(PLAYER_INV_WIDGET.split(".")[-1], exact=False):
        if widget.Name.startswith("Default__"):
            continue
        try:
            slot_widget = find_slot_widget(widget.BackpackSlot.GetParent())
            if slot_widget is not None:
                slot_widget.RemoveFromParent()
            section = find_child(widget.BackpackBox.GetParent(), SECTION_NAME)
            if section is not None:
                section.RemoveFromParent()
        except Exception:  # noqa: BLE001
            pass


@hook(f"{PLAYER_INV_WIDGET}:InitializeInventoryWidget", Type.POST)
def on_inventory_widget_init(obj: UObject, _args: WrappedStruct, _ret: Any, _func: BoundFunction) -> None:
    try:
        check_inventory()
    except Exception:  # noqa: BLE001
        logging.error(f"{LOG} Inventory check failed")
        traceback.print_exc()
    try:
        inject_ui(obj)
    except Exception:  # noqa: BLE001
        logging.error(f"{LOG} Couldn't add the secure container to the inventory screen")
        traceback.print_exc()


def refresh_ui() -> None:
    """
    Updates our slot on the inventory screen after the container changed tier.

    A slot only reads its item the first time it's initialized, so take ours (and its grid
    section) out and add fresh ones - the same as happens when the mod is reloaded. (Clearing the
    grid, or rebuilding the whole screen, leaves the slot empty.)
    """
    remove_ui()
    state["slot_widget"] = None
    background_ref[0] = None
    icon_widgets.clear()
    for widget in unrealsdk.find_all(PLAYER_INV_WIDGET.split(".")[-1], exact=False):
        if widget.Name.startswith("Default__"):
            continue
        try:
            inject_ui(widget)
        except Exception:  # noqa: BLE001
            traceback.print_exc()
    state["next_icon_scan"] = 0.0


INVENTORY_SAVE_SLOT = "InventorySaveGame"


def save_inventory() -> None:
    """
    Saves the player inventory. The game saves its own copy, which only it updates as it moves
    items around - so changes made by this mod are lost on reload unless saved straight away.
    """
    inv = find_player_inventory()
    if inv is None:
        return
    try:
        inv.RequestSaveInventory(INVENTORY_SAVE_SLOT, [], True)
        logging.misc(f"{LOG} Saved the inventory")
    except Exception:  # noqa: BLE001
        logging.error(f"{LOG} Couldn't save the inventory")
        traceback.print_exc()


# endregion
# region Icons

ITEM_WIDGET = "/Script/Test_C.ItemWidget"
INVENTORY_ITEM_WIDGET = "/Game/Blueprints/InventorySystem/Widgets/W_InventoryItem.W_InventoryItem_C"
ICON_DIR = Path(tempfile.gettempdir()) / "IRRSDK" / "secure_container"

icon_textures: list[WeakPointer | None] = [None] * len(TIERS)
icon_widgets: list[WeakPointer] = []


def icon_file(tier: int) -> Path | None:
    """Extracts a tier's icon from the mod (which may be zipped) to a real file the engine can read."""
    path = ICON_DIR / f"t{tier + 1}.png"
    try:
        data = resources.files(__package__).joinpath("icons", f"t{tier + 1}.png").read_bytes()
        if not path.exists() or path.stat().st_size != len(data) or path.read_bytes() != data:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
    except Exception:  # noqa: BLE001
        logging.error(f"{LOG} Couldn't extract the tier {tier + 1} icon")
        traceback.print_exc()
        return None
    return path


def icon_texture(tier: int, world_context: UObject) -> UObject | None:
    """
    A tier's icon texture. Imported textures aren't rooted, so once nothing shows them the garbage
    collector takes them - they're just imported again when needed.
    """
    tex = weak_get(icon_textures[tier])
    if tex is not None:
        return tex
    path = icon_file(tier)
    if path is None:
        return None
    try:
        lib = unrealsdk.find_class("KismetRenderingLibrary").ClassDefaultObject
        tex = lib.ImportFileAsTexture2D(world_context, str(path))
    except Exception:  # noqa: BLE001
        traceback.print_exc()
        tex = None
    if tex is None:
        logging.error(f"{LOG} Couldn't load the tier {tier + 1} icon")
        return None
    icon_textures[tier] = WeakPointer(tex)
    return tex


def apply_icon(widget: UObject) -> bool:
    """
    Shows our icon on an item widget, if it's showing a secure container. Returns if it is.

    The item image is a material showing the game's render of the item, and the game keeps writing
    to that material - so swap the render for our icon inside the material, rather than replacing
    the material (which crashes the game the next time it delivers a render).
    """
    try:
        tier = tier_of_def(widget.ContainerItem.ItemDefinition)
    except Exception:  # noqa: BLE001
        return False
    if tier is None or tier < 0:
        return False
    match_background(widget)
    image = widget.ItemImage
    if image is None:
        return True
    mid = image.Brush.ResourceObject
    if mid is None or mid.Class.Name != "MaterialInstanceDynamic":
        return True
    tex = icon_texture(tier, widget)
    if tex is None:
        return True
    try:
        for param in mid.TextureParameterValues:
            if not same(param.ParameterValue, tex):
                mid.SetTextureParameterValue(param.ParameterInfo.Name, tex)
        if not same(widget.IconTexture, tex):
            widget.IconTexture = tex
        # The game hides the image behind a loading spinner (ItemRobber) until it has loaded the
        # item's own icon, which never happens for ours - we've supplied the icon, so show it
        if not widget.bIsLoaded:
            widget.bIsLoaded = True
        if image.GetVisibility() != 4:
            image.SetVisibility(4)  # SelfHitTestInvisible
        spinner = getattr(widget, "ItemRobber", None)
        if spinner is not None and spinner.GetVisibility() != 1:
            spinner.SetVisibility(1)  # Collapsed
    except Exception:  # noqa: BLE001
        traceback.print_exc()
    return True


BACKGROUND_PARTS = ("ItemBackground",)
background_ref: list[WeakPointer | None] = [None]


def find_background_ref() -> UObject | None:
    """An item in another gear slot, to copy the dark slot background from."""
    ref = weak_get(background_ref[0])
    if ref is not None:
        return ref
    slot = weak_get(state.get("slot_widget"))
    if slot is None:
        return None
    try:
        column = slot.GetParent()
        siblings = [column.GetChildAt(i) for i in range(column.GetChildrenCount())]
    except Exception:  # noqa: BLE001
        return None
    for sibling in siblings:
        if sibling is None or same(sibling, slot):
            continue
        for widget in item_widgets_in(sibling):
            try:
                d = widget.ContainerItem.ItemDefinition
                if d is None or tier_of_def(d) is not None or widget.ItemBackground is None:
                    continue
            except Exception:  # noqa: BLE001
                continue
            background_ref[0] = WeakPointer(widget)
            return widget
    return None


def match_background(widget: UObject) -> None:
    """The game picks a background by item type, and the case's (copied from the Key & Intel Case)
    is a light one - make it look like the other gear slots instead."""
    ref = find_background_ref()
    if ref is None:
        return
    for name in BACKGROUND_PARTS:
        a = getattr(ref, name, None)
        b = getattr(widget, name, None)
        if a is None or b is None:
            continue
        try:
            if not same(a.Background.ResourceObject, b.Background.ResourceObject):
                b.SetBrush(a.Background)
            ca, cb = a.BrushColor, b.BrushColor
            if (ca.R, ca.G, ca.B, ca.A) != (cb.R, cb.G, cb.B, cb.A):
                b.SetBrushColor(ca)
        except Exception:  # noqa: BLE001
            traceback.print_exc()


def track_icon_widget(widget: UObject) -> None:
    try:
        if tier_of_def(widget.ContainerItem.ItemDefinition) is None:
            return
    except Exception:  # noqa: BLE001
        return
    for weak in icon_widgets:
        if same(weak(), widget):
            return
    icon_widgets.append(WeakPointer(widget))


def item_widgets_in(user_widget: UObject | None) -> list[UObject]:
    """The item widgets inside a widget (e.g. a gear slot)."""
    out: list[UObject] = []
    if user_widget is None:
        return out
    try:
        root = user_widget.WidgetTree.RootWidget
    except Exception:  # noqa: BLE001
        return out

    def walk(w: UObject | None, depth: int) -> None:
        if w is None or depth > 12:
            return
        if w.Class.Name == "W_InventoryItem_C":
            out.append(w)
            return
        try:
            for i in range(w.GetChildrenCount()):
                walk(w.GetChildAt(i), depth + 1)
        except Exception:  # noqa: BLE001
            pass
        try:
            walk(w.GetContent(), depth + 1)
        except Exception:  # noqa: BLE001
            pass

    walk(root, 0)
    return out


def scan_icon_widgets() -> None:
    """Picks up the item widget in our slot, in case the hooks missed it."""
    now = time.monotonic()
    if now < state.get("next_icon_scan", 0.0):
        return
    state["next_icon_scan"] = now + 2.0
    for widget in item_widgets_in(weak_get(state.get("slot_widget"))):
        track_icon_widget(widget)


def icon_needs_fixing(widget: UObject) -> bool:
    """Cheap check, done every frame, for the game having hidden our icon again."""
    try:
        if not widget.bIsLoaded or widget.ItemImage.GetVisibility() != 4:
            return True
        spinner = widget.ItemRobber
        return spinner is not None and spinner.GetVisibility() != 1
    except Exception:  # noqa: BLE001
        return False


def fix_icons_now() -> None:
    for weak in icon_widgets:
        widget = weak()
        if widget is not None and icon_needs_fixing(widget):
            apply_icon(widget)


def reapply_icons() -> None:
    """The game redraws item images from its own renders - keep putting ours back."""
    alive_widgets = []
    for weak in icon_widgets:
        widget = weak()
        if widget is not None and apply_icon(widget):
            alive_widgets.append(weak)
    icon_widgets[:] = alive_widgets


def update_def_icons() -> None:
    """
    Keeps each tier's definition pointing at the Key & Intel Case's icon. Item widgets show a
    loading spinner until the definition's icon finishes loading, which only works for real game
    assets - our icons are swapped in afterwards (see apply_icon).
    """
    if state.get("def_icons_ok"):
        return
    original = load(KEY_CASE_ICON, KEY_CASE_ICON_PKG, "Texture2D")
    if original is None:
        return
    for tier in range(len(TIERS)):
        d = weak_get(state["tier_defs"][tier])
        if d is None:
            return
        snap = d.ItemAppearance.SnapSettings
        if not same(snap.ItemIcon, original):
            snap.ItemIcon = original
    state["def_icons_ok"] = True


def make_icon_hook(path: str) -> Any:
    @hook(path, Type.POST)
    def icon_hook(obj: UObject, _args: WrappedStruct, _ret: Any, _func: BoundFunction) -> None:
        try:
            track_icon_widget(obj)
        except Exception:  # noqa: BLE001
            return
        try:
            apply_icon(obj)
        except Exception:  # noqa: BLE001
            pass
        weak = WeakPointer(obj)
        run_on_game_thread(lambda: (w := weak()) is not None and apply_icon(w))

    icon_hook.__name__ = "icon_" + path.rsplit(":", 1)[-1]
    return icon_hook


icon_hooks = [
    make_icon_hook(f"{INVENTORY_ITEM_WIDGET}:Construct"),
    make_icon_hook(f"{ITEM_WIDGET}:UpdateSnap"),
    make_icon_hook(f"{INVENTORY_ITEM_WIDGET}:InitItem"),
    make_icon_hook(f"{INVENTORY_ITEM_WIDGET}:UpdateBackground"),
    make_icon_hook(f"{ITEM_WIDGET}:ReceiveSnap"),
]

# endregion
# region Upgrade station

HIDEOUT_LEVEL = "/Game/Maps/Gameplay/LVL_HideoutNew.LVL_HideoutNEW:PersistentLevel"
# Only in the hideout
HIDEOUT_MARKER = HIDEOUT_LEVEL + ".BP_HideoutUnit_IntelCenter_C_2"
# The workbench in the corner of the hideout, the one with the cardboard box and two PC towers
WORKBENCH_NAME = "StaticMeshActor_105"
WORKBENCH_MESH = "sm_WorkBench_02_04"
# Copied for the hold interaction's look and animation - a hold-to-boot-up terminal
TERMINAL_OPTION = HIDEOUT_LEVEL + ".BP_Terminal_FANG_C_1.BP_TerminalInteraction.InteractionOption_0"
INTERACTION_TARGET_PKG = "/Game/Blueprints/InteractionSystem/Framework/BP_InteractionTarget"
INTERACTION_TARGET = INTERACTION_TARGET_PKG + ".BP_InteractionTarget_C"
INTERACTION_MANAGER = "/Script/Test_C.InteractionManager"
UPGRADE_ICON_PKG = "/Game/Blueprints/InteractionSystem/Textures/T_IRR_Interaction_UpgradeIcon"
UPGRADE_ICON = UPGRADE_ICON_PKG + ".T_IRR_Interaction_UpgradeIcon"
STATION_MESH_PKG = "/Game/Environment/Assets/Props/Tools/SM_Toolbox"
STATION_MESH = STATION_MESH_PKG + ".SM_Toolbox"
STASH_CLASS = "BP_InventoryStash_C"
CASH_TAG = "Inventory.Items.Currency.Cash"

# Where the toolbox goes, relative to the workbench: the free end on the right (from the side you
# stand at), next to the cardboard box. The bench's top is at z 170.
STATION_OFFSET = (-12.0, -68.0)
BENCH_TOP_Z = 170.0
STATION_YAW = 90.0
STATION_MAX_SIZE = 60.0
HOLD_TIME = 1.5

station: dict[str, Any] = {"actor": None, "target": None, "option": None, "busy": False}

free_upgrades = BoolOption(
    "Free Upgrades",
    False,
    description="Upgrade the secure container at the toolbox without paying. Meant for testing.",
)


reset_pending = HiddenOption("reset_pending", False)


def request_reset() -> None:
    """The reset button. The mods menu is on the main menu, where there's no inventory loaded, so
    the reset is remembered and done the next time the inventory is."""
    if find_player_inventory() is not None and reset_to_first_tier():
        return
    reset_pending.value = True
    reset_pending.save()
    logging.info(f"{LOG} The secure container will be reset to the {TIERS[0][0]} when you load in")


def reset_to_first_tier() -> bool:
    """Resets the container. Returns False if it can't be done right now."""
    inv = find_player_inventory()
    if inv is None:
        return False
    item, tier = secure_item(inv)
    if item is None:
        return False
    if tier == 0:
        logging.info(f"{LOG} The secure container is already the {TIERS[0][0]}")
        return True
    if not regrid(inv, item, tier_def(0)):
        logging.warning(
            f"{LOG} Couldn't reset the secure container - move the items in it into its top left "
            f"{TIERS[0][1]}x{TIERS[0][2]} first",
        )
        update_station_text("Empty the secure container to reset it")
        return True
    logging.info(f"{LOG} Reset the secure container to the {TIERS[0][0]}")
    save_inventory()
    reapply_icons()
    refresh_ui()
    update_station_text(f"Reset to the <Red>{TIERS[0][0]}</>")
    return True


def check_pending_reset() -> None:
    if reset_pending.value and reset_to_first_tier():
        reset_pending.value = False
        reset_pending.save()


reset_button = ButtonOption(
    "Reset To Field Case",
    on_press=lambda _opt: run_on_game_thread(request_reset),
    description=(
        "Turns the secure container back into the Field Case (2x2) the next time you load in (or "
        "straight away, if you're in game). Anything in it has to fit in the top left 2x2, or the "
        "reset is refused. Upgrades aren't refunded."
    ),
)


def statics() -> UObject:
    return unrealsdk.find_class("GameplayStatics").ClassDefaultObject


def make_transform(x: float, y: float, z: float, yaw: float = 0.0, scale: float = 1.0) -> WrappedStruct:
    half = math.radians(yaw) / 2
    return unrealsdk.make_struct(
        "Transform",
        Rotation=unrealsdk.make_struct("Quat", X=0.0, Y=0.0, Z=math.sin(half), W=math.cos(half)),
        Translation=unrealsdk.make_struct("Vector", X=x, Y=y, Z=z),
        Scale3D=unrealsdk.make_struct("Vector", X=scale, Y=scale, Z=scale),
    )


def find_object(cls: str, path: str) -> UObject | None:
    try:
        return unrealsdk.find_object(cls, path)
    except ValueError:
        return None


def cash_inventories() -> list[UObject]:
    """Where cash is kept: the stash, then what the player is carrying."""
    out = []
    try:
        for stash in unrealsdk.find_all(STASH_CLASS, exact=False):
            if stash.Name.startswith("Default__"):
                continue
            comp = getattr(stash, "BP_InventoryComponent", None)
            if comp is not None:
                out.append(comp)
    except Exception:  # noqa: BLE001
        pass
    player = find_player_inventory()
    if player is not None:
        out.append(player)
    return out


def cash_count(invs: list[UObject]) -> int:
    tag = make_tag(CASH_TAG)
    total = 0
    for inv in invs:
        try:
            total += int(inv.GetTotalItemCount(tag))
        except Exception:  # noqa: BLE001
            pass
    return total


def spend_cash(invs: list[UObject], amount: int) -> bool:
    tag = make_tag(CASH_TAG)
    left = amount
    for inv in invs:
        if left <= 0:
            break
        try:
            have = int(inv.GetTotalItemCount(tag))
            take = min(have, left)
            if take > 0 and inv.RemoveItemByTag(tag, take):
                left -= take
        except Exception:  # noqa: BLE001
            traceback.print_exc()
    return left <= 0


def money(n: int) -> str:
    return f"${n:,}"


def station_text(note: str | None = None) -> tuple[str, str]:
    """The prompt and the hold text to show at the station."""
    inv = find_player_inventory()
    _, tier = secure_item(inv) if inv is not None else (None, None)
    if tier is None:
        return "Secure container upgrades", "..."
    if tier < 0:
        tier = 0
    if tier + 1 >= len(TIERS):
        text = f"Your <Red>{TIERS[tier][0]}</> is fully upgraded"
    else:
        name, cols, rows, cost = TIERS[tier + 1]
        price = "free" if free_upgrades.value else money(cost)
        text = f"Hold <Red>F</> to upgrade to the <Red>{name}</> ({cols}x{rows}) - {price}"
    if note:
        text = f"{note} | {text}"
    return text, "Upgrading..."


def update_station_text(note: str | None = None) -> None:
    """Updates the station's prompt. A note is shown in front of it for a few seconds."""
    option = weak_get(station["option"])
    if option is None:
        return
    now = time.monotonic()
    if note is not None:
        station["note"] = note
        station["note_until"] = now + 5.0
    elif now >= station.get("note_until", 0.0):
        station["note"] = None
    text, hold = station_text(station.get("note"))
    if station.get("text") == (text, hold) and same(station.get("text_option"), option):
        return
    try:
        option.DefaultDisplaySetting.InteractionText = text
        option.HoldDisplaySetting.InteractionText = hold
        station["text"] = (text, hold)
        station["text_option"] = option
    except Exception:  # noqa: BLE001
        traceback.print_exc()


def make_option(target: UObject) -> UObject | None:
    template = find_hold_template()
    option = unrealsdk.construct_object("InteractionOption", target, "IRRSDK_UpgradeSecureContainer")
    option.InteractionType = 1  # Hold
    if template is not None:
        option.DefaultDisplaySetting = template.DefaultDisplaySetting
        option.HoldDisplaySetting = template.HoldDisplaySetting
        action = template.HoldInteractionSetting.Action
        if action is not None:
            option.HoldInteractionSetting.Action = unrealsdk.construct_object(
                action.Class, option, "IRRSDK_UpgradeAnimation", 0, action
            )
    if option.HoldInteractionSetting.Action is None:
        # The hold needs an action to run while holding
        logging.error(f"{LOG} Couldn't find an animation for the upgrade station")
        return None
    option.HoldInteractionSetting.HoldTime = HOLD_TIME
    option.HoldInteractionSetting.UseActionExecutionTime = False
    icon = load(UPGRADE_ICON, UPGRADE_ICON_PKG, "Texture2D")
    if icon is not None:
        option.DefaultDisplaySetting.MarkerSetting.Texture = icon
        option.HoldDisplaySetting.MarkerSetting.Texture = icon
    return option


def find_workbench() -> UObject | None:
    for actor in unrealsdk.find_all("StaticMeshActor", exact=False):
        try:
            if actor.Name != WORKBENCH_NAME:
                continue
            mesh = actor.StaticMeshComponent.StaticMesh
            if mesh is not None and mesh.Name == WORKBENCH_MESH:
                return actor
        except Exception:  # noqa: BLE001
            pass
    for actor in unrealsdk.find_all("StaticMeshActor", exact=False):
        try:
            mesh = actor.StaticMeshComponent.StaticMesh
            if mesh is not None and mesh.Name == WORKBENCH_MESH:
                loc = actor.K2_GetActorLocation()
                if abs(loc.X - 7072) < 50 and abs(loc.Y - 7190) < 50:
                    return actor
        except Exception:  # noqa: BLE001
            pass
    return None


def find_hold_template() -> UObject | None:
    """A hold interaction to copy the look and animation of (a hideout terminal's boot up)."""
    template = find_object("InteractionOption", TERMINAL_OPTION)
    if template is not None:
        return template
    for option in unrealsdk.find_all("InteractionOption", exact=False):
        try:
            if option.Name.startswith("Default__") or int(option.InteractionType) != 1:
                continue
            if option.HoldInteractionSetting.Action is not None:
                return option
        except Exception:  # noqa: BLE001
            pass
    return None


def spawn_station() -> None:
    """Puts the upgrade station (a toolbox) on the hideout workbench."""
    now = time.monotonic()
    if now < station.get("next_try", 0.0):
        return
    station["next_try"] = now + 5.0
    if find_object("Object", HIDEOUT_MARKER) is None:
        return
    bench = find_workbench()
    if bench is None:
        if not station.get("warned"):
            station["warned"] = True
            logging.error(f"{LOG} Couldn't find the hideout workbench for the upgrade station")
        return
    mesh = load(STATION_MESH, STATION_MESH_PKG, "StaticMesh")
    target_cls = load(INTERACTION_TARGET, INTERACTION_TARGET_PKG, "BlueprintGeneratedClass")
    if mesh is None or target_cls is None:
        return

    loc = bench.K2_GetActorLocation()
    box = mesh.GetBoundingBox()
    size = max(box.Max.X - box.Min.X, box.Max.Y - box.Min.Y, 1.0)
    scale = min(1.0, STATION_MAX_SIZE / size)
    x = loc.X + STATION_OFFSET[0]
    y = loc.Y + STATION_OFFSET[1]
    z = BENCH_TOP_Z - box.Min.Z * scale
    transform = make_transform(x, y, z, STATION_YAW, scale)

    gs = statics()
    actor = gs.BeginDeferredActorSpawnFromClass(
        bench, unrealsdk.find_class("StaticMeshActor"), transform, 1, None, 1
    )
    if isinstance(actor, tuple):
        actor = actor[0]
    if actor is None:
        logging.error(f"{LOG} Couldn't spawn the upgrade station")
        return
    # Always finish spawning - a half spawned actor crashes the game when the level unloads
    try:
        comp = actor.StaticMeshComponent
        comp.SetMobility(2)  # Movable - a static component won't take a new mesh
        comp.SetStaticMesh(mesh)
    finally:
        finished = gs.FinishSpawningActor(actor, transform, 1)
        if isinstance(finished, tuple):
            finished = finished[0]
        if finished is not None:
            actor = finished
    station["actor"] = WeakPointer(actor)

    try:
        identity = make_transform(0, 0, 0)
        target = actor.AddComponentByClass(target_cls, False, identity, True)
        if isinstance(target, tuple):
            target = target[0]
        option = make_option(target) if target is not None else None
        if option is None:
            raise RuntimeError("couldn't set up the interaction")
        target.InteractionOptions = [option]
        target.DisabledOptions = []
        actor.FinishAddComponent(target, False, identity)
        target.ToggleInteractionTarget(True)
    except Exception:  # noqa: BLE001
        logging.error(f"{LOG} Couldn't set up the upgrade station")
        traceback.print_exc()
        remove_station()
        station["next_try"] = time.monotonic() + 60.0
        return

    station["actor"] = WeakPointer(actor)
    station["target"] = WeakPointer(target)
    station["option"] = WeakPointer(option)
    update_station_text()
    logging.info(f"{LOG} Added the upgrade station at ({x:.0f}, {y:.0f}, {z:.0f})")


def remove_dropped_containers() -> None:
    """
    Hides secure containers lying around the level. One dropped before dropping was blocked is
    saved with the hideout, and the game puts it back on every load, so this runs once per visit.
    """
    player_inv = find_player_inventory()
    for comp in unrealsdk.find_all("InventoryComponent", exact=False):
        try:
            if comp.Name.startswith("Default__") or same(comp, player_inv):
                continue
            d = comp.PickUpContainerItem.ContainerItem.ItemDefinition
            if tier_of_def(d) is None:
                continue
            owner = comp.GetOwner()
            if owner is None or owner.GetAttachParentActor() is not None:
                continue
            if "Snap" in owner.Class.Name or "Character" in owner.Class.Name:
                continue
            # Hidden rather than destroyed - destroying it breaks the inventory screen's slot for
            # the equipped container for the rest of the session
            owner.SetActorHiddenInGame(True)
            owner.SetActorEnableCollision(False)
            for target in unrealsdk.find_all("InteractionTarget", exact=False):
                try:
                    if same(target.GetOwner(), owner):
                        target.ToggleInteractionTarget(False)
                except Exception:  # noqa: BLE001
                    pass
            logging.info(f"{LOG} Hid a dropped secure container")
        except Exception:  # noqa: BLE001
            pass


def check_station() -> None:
    actor = weak_get(station["actor"])
    if actor is not None:
        # Once per hideout visit
        if not same(weak_get(station.get("cleaned_for")), actor):
            station["cleaned_for"] = WeakPointer(actor)
            try:
                remove_dropped_containers()
            except Exception:  # noqa: BLE001
                traceback.print_exc()
        update_station_text()
        return
    station["actor"] = station["target"] = station["option"] = None
    spawn_station()


def remove_station() -> None:
    actor = weak_get(station["actor"])
    if actor is not None:
        try:
            actor.K2_DestroyActor()
        except Exception:  # noqa: BLE001
            pass
    station["actor"] = station["target"] = station["option"] = None


def upgrade() -> None:
    inv = find_player_inventory()
    if inv is None:
        return
    item, tier = secure_item(inv)
    if item is None or tier is None:
        update_station_text("No secure container equipped")
        return
    tier = max(tier, 0)
    if tier + 1 >= len(TIERS):
        update_station_text()
        return
    name, _, _, cost = TIERS[tier + 1]
    new_def = tier_def(tier + 1)
    if new_def is None:
        return

    if not free_upgrades.value:
        invs = cash_inventories()
        have = cash_count(invs)
        if have < cost:
            update_station_text(f"Not enough cash ({money(have)} of {money(cost)})")
            logging.info(f"{LOG} Not enough cash to upgrade: have {money(have)}, need {money(cost)}")
            return
        if not spend_cash(invs, cost):
            logging.error(f"{LOG} Couldn't take the cash for the upgrade")
            update_station_text("Couldn't take the cash")
            return

    if not regrid(inv, item, new_def, force=True):
        logging.error(f"{LOG} Couldn't upgrade the secure container")
        return
    logging.info(f"{LOG} Upgraded the secure container to the {name}")
    save_inventory()
    reapply_icons()
    refresh_ui()
    update_station_text(f"Upgraded to the <Red>{name}</>")


@hook(f"{INTERACTION_MANAGER}:FinishInteractionWithTarget", Type.POST)
def on_interaction_finished(_obj: UObject, args: WrappedStruct, _ret: Any, _func: BoundFunction) -> None:
    target = weak_get(station["target"])
    if target is None or not same(args.Target, target) or not args.bSuccess:
        return
    # It can be reported more than once (client and server)
    if station["busy"]:
        return
    station["busy"] = True
    try:
        upgrade()
    except Exception:  # noqa: BLE001
        logging.error(f"{LOG} Upgrade failed")
        traceback.print_exc()
    finally:
        run_on_game_thread(lambda: station.__setitem__("busy", False))


# endregion
# region Protection

PROTECTED_ARGS = {
    "RequestDropItem": ("ToDropItem",),
    "RequestDiscardItem": ("ToDiscardItem",),
    "RequestMoveItem": ("Item",),
    "RequestSwapItem": ("ItemA", "ItemB"),
    "RequestSplitItem": ("ToSplitItem",),
    "RequestConsumeItem": ("ToConsumeItem",),
    "RequestReplaceItem": ("ContainerItem",),
}


def make_guard(func_name: str, arg_names: tuple[str, ...]) -> Any:
    @hook(f"{INVENTORY_COMPONENT}:{func_name}", Type.PRE)
    def guard(_obj: UObject, args: WrappedStruct, _ret: Any, _func: BoundFunction) -> type[Block] | None:
        for arg in arg_names:
            try:
                if is_secure_item(getattr(args, arg)):
                    return Block
            except Exception:  # noqa: BLE001
                pass
        return None

    guard.__name__ = f"guard_{func_name}"
    return guard


guards = [make_guard(name, args) for name, args in PROTECTED_ARGS.items()]

# Item context menu entries (discard, sell, drop...) - none are allowed on the container. Its slot
# has no right-click menu anyway; this covers anywhere else that might list them.
ALLOWED_CONTEXTS: set[str] = set()
CONTEXTS_DIR = "/Game/Blueprints/InventorySystem/Objects/ItemContexts"
CONTEXT_CLASSES = (
    "U_OpenItem", "U_InspectItem", "U_FindItem", "U_LinkedSearch", "U_AddToFavorites", "U_Consume", "U_Deliver", "U_Discard", "U_Drop", "U_Equip", "U_Expand",
    "U_Modify", "U_PurchaseItem", "U_RemoveFromFavorites", "U_Repair", "U_Replace", "U_RollUp",
    "U_Sell", "U_SplitItem", "U_UnEquip", "U_UnloadAmmo", "U_UnloadMagazine", "U_UseGadget",
    "U_UseInventoryItem",
)
CONTEXT_FUNCS = ("ShouldAddToContextList", "IsValidContext", "HasValidTriggerActions", "Execute")


def context_paths() -> list[str]:
    paths = [f"/Script/Test_C.ItemContext:{f}" for f in CONTEXT_FUNCS]
    for cls in CONTEXT_CLASSES:
        paths.extend(f"{CONTEXTS_DIR}/{cls}.{cls}_C:{f}" for f in CONTEXT_FUNCS)
    return paths


def make_context_guard(path: str) -> Any:
    is_execute = path.endswith(":Execute")

    @hook(path, Type.PRE)
    def guard(obj: UObject, args: WrappedStruct, _ret: Any, _func: BoundFunction) -> Any:
        try:
            if obj.Class.Name in ALLOWED_CONTEXTS or not is_secure_item(args.Item):
                return None
        except Exception:  # noqa: BLE001
            return None
        return Block if is_execute else (Block, False)

    guard.__name__ = "guard_" + path.rsplit("/", 1)[-1].replace(".", "_").replace(":", "_")
    return guard


context_guards = [make_context_guard(path) for path in context_paths()]

# endregion
# region Tick

alive = [0]


def tick(generation: int, last: float) -> None:
    if generation != alive[0]:
        return
    now = time.monotonic()
    if now - last >= 1.0:
        last = now
        try:
            check_inventory()
        except Exception:  # noqa: BLE001
            logging.error(f"{LOG} Inventory check failed")
            traceback.print_exc()
        try:
            check_station()
        except Exception:  # noqa: BLE001
            logging.error(f"{LOG} Upgrade station check failed")
            traceback.print_exc()
        for step in (update_def_icons, scan_icon_widgets, reapply_icons):
            try:
                step()
            except Exception:  # noqa: BLE001
                traceback.print_exc()
    try:
        fix_icons_now()
    except Exception:  # noqa: BLE001
        pass
    run_on_game_thread(lambda: tick(generation, last))


def on_enable() -> None:
    alive[0] += 1
    generation = alive[0]
    try:
        ensure_slot_entry()
    except Exception:  # noqa: BLE001
        logging.error(f"{LOG} Couldn't set up the secure container")
        traceback.print_exc()
    run_on_game_thread(lambda: tick(generation, 0.0))


def on_disable() -> None:
    alive[0] += 1
    remove_ui()
    remove_station()


# endregion

mod = build_mod(
    on_enable=on_enable,
    on_disable=on_disable,
    hooks=[on_inventory_widget_init, on_interaction_finished, *icon_hooks, *guards, *context_guards],
)
