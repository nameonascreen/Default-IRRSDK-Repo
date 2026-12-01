"""
Secure Container - a Tarkov-style secure container.

Adds a "Secure Container" gear slot below the backpack, holding a secure container item with its
own grid. Whatever you put in it is kept when you die, and the container itself can't be dropped,
discarded, moved or looted.

How it works, using the game's own inventory system:
- The player's gear slots are entries in DA_PlayerContainerSettings. We add one more entry, an
  equip-to slot that only accepts the secure container item.
- The secure container item is a new item definition, based on the Key & Intel Case, with a grid.
- The player inventory's PersistentContainerIndexes is the game's list of slots that survive death
  (it's how the device, melee and binoculars slots work). The new slot is added to it.
- The inventory screen is hand-built, so the slot widget and the grid section are added to it.
"""

from __future__ import annotations

import time
import traceback
from typing import Any

import unrealsdk
from keybinds.keybinds import run_on_game_thread
from mods_base import build_mod, hook
from unrealsdk import logging
from unrealsdk.hooks import Block, Type
from unrealsdk.unreal import BoundFunction, UObject, WeakPointer, WrappedStruct

LOG = "[Secure Container]"

PLAYER_CONTAINERS_PKG = "/Game/Blueprints/InventorySystem/Objects/DefaultContainerSettings/DA_PlayerContainerSettings"
PLAYER_CONTAINERS = PLAYER_CONTAINERS_PKG + ".DA_PlayerContainerSettings"
KEY_CASE_PKG = "/Game/Blueprints/InventorySystem/Items/Containers/Key_Intel_Case/ID_Key_Intel_Case"
KEY_CASE = KEY_CASE_PKG + ".ID_Key_Intel_Case"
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

GRID_SIZE = (3, 3)  # Gamma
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

state: dict[str, Any] = {"item_def": None}


def item_def() -> UObject | None:
    weak = state["item_def"]
    return weak() if weak is not None else None


def is_secure_item(item: WrappedStruct) -> bool:
    """Checks if an item is the secure container (by definition, or by its UID)."""
    try:
        d = item_def()
        if d is not None and same(item.ItemDefinition, d):
            return True
        if item.ItemDefinition is not None and item.ItemDefinition.Name == ITEM_DEF_NAME:
            return True
        uid = state.get("item_uid")
        return uid is not None and guid_key(item.ItemUID) == uid
    except Exception:  # noqa: BLE001
        return False


def ensure_item_def() -> UObject | None:
    """Creates the secure container item definition (once per game session)."""
    existing = item_def()
    if existing is None:
        try:
            existing = unrealsdk.find_object("IRRItemDefinition", f"/Engine/Transient.{ITEM_DEF_NAME}")
            state["item_def"] = WeakPointer(existing)
        except ValueError:
            pass
    if existing is not None:
        # May be left over from an older version of this mod - keep its tag current
        existing.ItemIdentifier.TagName = item_tag()
        return existing

    key_case = load(KEY_CASE, KEY_CASE_PKG, "IRRItemDefinition")
    item_case = load(ITEM_CASE, ITEM_CASE_PKG, "IRRItemDefinition")
    if key_case is None or item_case is None:
        return None

    # Public | Standalone | MarkAsRootSet - level loads collect garbage without regard for
    # Standalone outside the editor, so it has to be rooted to survive
    d = unrealsdk.construct_object(key_case.Class, transient_package(), ITEM_DEF_NAME, 0x83, key_case)
    d.ItemIdentifier.TagName = item_tag()
    d.ItemAppearance.Name = "Secure Container"
    d.ItemAppearance.Abbreviation = "Secure"
    d.ItemAppearance.Description = (
        "A hardened container strapped to your body. Whatever you keep in it stays with you, even if "
        "you don't make it out."
    )

    grid = unrealsdk.construct_object(
        key_case.ItemContainers[0].Class,
        d,
        "IRRSDK_SecureGrid",
        0,
        key_case.ItemContainers[0],
    )
    grid.ContainerSize.X = GRID_SIZE[0]
    grid.ContainerSize.Y = GRID_SIZE[1]
    # The item case accepts any item that isn't a container or a weapon
    grid.SupportedItems = list(item_case.ItemContainers[0].SupportedItems)
    d.ItemContainers = [grid]

    state["item_def"] = WeakPointer(d)
    logging.info(f"{LOG} Created the secure container item")
    return d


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
        return ch.BP_InventoryComponent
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
    d = ensure_item_def()
    if d is None:
        return
    for it in mc.ContainerItems:
        if same(it.ItemDefinition, d):
            state["item_uid"] = guid_key(it.ItemUID)
            return
    if len(mc.ContainerItems) > 0:
        # Something else is in the slot (e.g. a save from a different version) - leave it alone
        return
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
        logging.info(f"{LOG} Equipped the secure container")
    else:
        logging.error(f"{LOG} Couldn't equip the secure container")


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
        inject_ui(obj)
    except Exception:  # noqa: BLE001
        logging.error(f"{LOG} Couldn't add the secure container to the inventory screen")
        traceback.print_exc()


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


# endregion

mod = build_mod(on_enable=on_enable, on_disable=on_disable, hooks=[on_inventory_widget_init, *guards, *context_guards])
