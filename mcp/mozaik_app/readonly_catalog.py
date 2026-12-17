"""Read-only catalog helpers for Mozaik application and job files.

These functions parse on-disk artifacts only: they never launch or control
Mozaik/Optimize, touch the network, or write files. All roots are passed
explicitly (`job_dir`, `app_dir`) so callers in `mcp/mozaik_app/actions.py`
can reuse this module without circular imports.

Format conventions mirror `mcp/mozaik_app/actions.py` and the scouting reports
(`analysis/mcp_design_room_notes.md`, `analysis/mcp_settings_libraries_notes.md`,
`analysis/mcp_reports_exports_notes.md`):

* Most `.dat` files, `Library.ndx`, and `*.moz` files start with a small
  version/header block before the XML document; `PartLibrary.xml`,
  `MultiPrintLabelTemplates.xml`, `ShopData.xml`, and
  `AppDeviceConfigurations.xml` are bare XML.
* Job room files are `<job_dir>/Room<N>.des`; `Room*.bak`, `.bak2`, `.sbk`
  backups are ignored. `SavedViews.xml` may identify rooms by `RoomUniqueId`
  or by zero-based `RoomIndex` (order of the sorted `Room*.des` files).
* Product libraries live under `<app_dir>/Product Libraries/<lib>/Library.ndx`
  with product files in `Products/*.moz`; insert libraries live under
  `<app_dir>/Insert Libraries/<lib>/Inserts.dat`.

Errors are raised as `AppError` from `mozaik_app.contracts` with codes
`not_found`, `invalid_kind`, `invalid_argument`, `ambiguous`, and `parse_error`.
All returned values are plain JSON-serializable dicts/lists/strings.
"""

from __future__ import annotations

import os
import re
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

from .contracts import AppError

_SUPPORTED_LIBRARY_KINDS = (
    "materials",
    "material_templates",
    "texture_groups",
    "door_profiles",
    "drawers",
    "parts",
    "notes",
    "products",
    "inserts",
)
# Known Mozaik library domains that this read-only batch intentionally leaves out.
_UNSUPPORTED_LIBRARY_KINDS = ("hardware", "shapes", "edge_assignments", "replacement_rules")

_MAX_XML_HEADER_LINES = 8
_MAX_RECORD_DEPTH = 3
_MAX_RECORD_CHILDREN = 100
_MAX_ATTR_CHARS = 2000
_MAX_SCAN_FILES = 200

_PAPERLESS_OUTPUT_SUFFIXES = (".mzkasy", ".mzkcut", ".mzkord")

_MATERIAL_CATEGORY_NAMES = {
    "PanelStockMaterials": "panel_stock",
    "BoardStockMaterials": "board_stock",
    "EdgeBandingMaterials": "edge_banding",
    "TopsMaterials": "tops",
}

# Curated RoomParms subset: (output key, XML attribute, "id" | "num" | "bool").
_ROOM_PARMS_FIELDS = (
    ("sourceTemplateId", "SourceTemplateID", "id"),
    ("wallHeight", "H_Walls", "num"),
    ("soffitHeight", "H_Soffit", "num"),
    ("baseCabinetHeight", "H_BaseCab", "num"),
    ("wallCabinetHeight", "H_WallCab", "num"),
    ("fridgeCabinetHeight", "H_FridgeCab", "num"),
    ("rangeHoodHeight", "H_RangeCab", "num"),
    ("vanityCabinetHeight", "H_VanityCab", "num"),
    ("wallDepth", "D_Wall", "num"),
    ("baseDepth", "D_Base", "num"),
    ("tallDepth", "D_Tall", "num"),
    ("fridgeClearance", "Cl_Fridge", "num"),
    ("windowClearance", "Cl_Window", "num"),
    ("doorClearance", "Cl_Door", "num"),
    ("rangeClearance", "Cl_Range", "num"),
    ("countertopThickness", "CT_Thick", "num"),
    ("countertopFrontOverlay", "CT_FrOLay", "num"),
    ("countertopEdgeOverlay", "CT_FEOlay", "num"),
    ("splashHeight", "CT_Splash", "num"),
    ("splashThickness", "CT_SplashThick", "num"),
    ("wallThickness", "WallThickness", "num"),
    ("startingCabinetNumber", "StartingCabNo", "num"),
    ("autoToeSkin", "AutoToeSkin", "bool"),
    ("lockCabinetNumbers", "LockCabNos", "bool"),
)

_ROOM_COUNT_KEYS = (
    "walls",
    "wallJoints",
    "appliances",
    "fixtures",
    "products",
    "tops",
    "moldings",
    "toeSkins",
    "notes",
    "roomNotes",
)

_ROOM_SET_ATTRS = (
    ("sourceTemplateId", "SourceTemplateID"),
    ("version", "Version"),
    ("baseDoorStyle", "NonColumnBaseDoor"),
    ("wallDoorStyle", "NonColumnWallDoor"),
    ("topDrawerStyle", "NonColumnTopDrawer"),
    ("midDrawerStyle", "NonColumnMidDrawer"),
    ("bottomDrawerStyle", "NonColumnBotDrawer"),
    ("drawerBox", "DrawerBox"),
    ("drawerGuide", "DrawerGuide"),
    ("drawerGuideSlowCloseOn", "DrawerGuideSlowCloseOn"),
    ("drawerGuideSpacerState", "DrawerGuideSpacerState"),
    ("basePulls", "BasePulls"),
    ("wallPulls", "WallPulls"),
    ("baseHinges", "BaseHinges"),
    ("wallHinges", "WallHinges"),
    ("wallsTextureId", "WallsTextureId"),
    ("floorTextureId", "FloorTextureId"),
    ("roomDoorLibrary", "RoomDoorLibName"),
)

_DOOR_SETTING_GROUPS = (
    ("baseDoor", "NonColumnBaseDoorSettings"),
    ("wallDoor", "NonColumnWallDoorSettings"),
    ("topDrawer", "NonColumnTopDrawerSettings"),
)

_DOOR_SETTING_ATTRS = (
    ("topRail", "TopRail"),
    ("bottomRail", "BottomRail"),
    ("stiles", "Stiles"),
    ("centerStile", "CenterStile"),
    ("centerRail", "CenterRail"),
    ("panelRecess", "PanelRecess"),
    ("appliedMoldingProfileId", "AppliedMoldingProfileID"),
    ("routedDoorToolGroupId", "RoutedDoorToolGroupID"),
)


# ---------------------------------------------------------------------------
# Generic helpers
# ---------------------------------------------------------------------------

_INT_RE = re.compile(r"^[+-]?\d+$")


def _maybe_number(value: Any):
    """Convert a numeric XML attribute to int/float; return other strings as-is."""
    if value is None:
        return None
    s = str(value).strip()
    if not s:
        return None
    if _INT_RE.match(s):
        try:
            return int(s)
        except ValueError:
            return s
    try:
        number = float(s)
    except ValueError:
        return s
    if number != number or number in (float("inf"), float("-inf")):
        return s
    return number


def _as_bool(value: Any):
    if value is None:
        return None
    s = str(value).strip().lower()
    if s in ("true", "1"):
        return True
    if s in ("false", "0"):
        return False
    return None


def _typed_value(value: Any):
    """Typed conversion used for template maps (booleans and numbers)."""
    if value is None:
        return ""
    s = str(value).strip()
    if not s:
        return ""
    low = s.lower()
    if low == "true":
        return True
    if low == "false":
        return False
    return _maybe_number(s)


def _typed_attrs(attrs: dict[str, str]) -> dict[str, Any]:
    return {key: _typed_value(value) for key, value in attrs.items()}


def _safe_attr_dict(attrs: Any) -> dict[str, str]:
    out: dict[str, str] = {}
    for key, value in attrs.items():
        text = str(value)
        if len(text) > _MAX_ATTR_CHARS:
            text = text[:_MAX_ATTR_CHARS] + "...(truncated)"
        out[str(key)] = text
    return out


def _element_record(el: ET.Element, depth: int = 0) -> dict:
    record: dict[str, Any] = {"tag": el.tag, "attributes": _safe_attr_dict(el.attrib)}
    text = (el.text or "").strip()
    if text:
        record["text"] = text[:1000]
    children = list(el)
    if children:
        if depth >= _MAX_RECORD_DEPTH:
            record["childrenTruncated"] = True
        else:
            record["children"] = [_element_record(c, depth + 1) for c in children[:_MAX_RECORD_CHILDREN]]
            if len(children) > _MAX_RECORD_CHILDREN:
                record["childrenTruncated"] = True
    return record


def _read_versioned_xml(path: Path) -> ET.Element | None:
    """Read XML that may be preceded by a version/header line block."""
    try:
        raw = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    lines = raw.splitlines()
    start_text = raw
    for idx, line in enumerate(lines[:_MAX_XML_HEADER_LINES]):
        if line.lstrip("\ufeff \t\r").startswith("<"):
            start_text = "\n".join(lines[idx:])
            break
    start_text = start_text.lstrip("\ufeff").strip()
    if not start_text:
        return None
    try:
        return ET.fromstring(start_text)
    except ET.ParseError:
        return None


def _load_xml_file(path: Path, label: str | None = None) -> ET.Element:
    name = label or path.name
    if not path.is_file():
        raise AppError("not_found", f"{name} file not found", {"path": str(path)})
    root = _read_versioned_xml(path)
    if root is None:
        raise AppError("parse_error", f"unable to parse {name}", {"path": str(path)})
    return root


def _load_optional_xml(path: Path, label: str) -> ET.Element | None:
    if not path.is_file():
        return None
    root = _read_versioned_xml(path)
    if root is None:
        raise AppError("parse_error", f"unable to parse {label}", {"path": str(path)})
    return root


def _iter_tag(root: ET.Element, tag: str) -> list[ET.Element]:
    if root.tag == tag:
        return [root]
    return root.findall(f".//{tag}")


def _require_directory(path: Path, label: str) -> Path:
    p = Path(path)
    if not p.is_dir():
        raise AppError("not_found", f"{label} directory not found", {"path": str(p)})
    return p


def _require_nonnegative_int(value: Any, name: str) -> int:
    if isinstance(value, bool):
        raise AppError("invalid_argument", f"{name} must be a non-negative integer", {name: value})
    try:
        number = int(value)
    except (TypeError, ValueError):
        raise AppError("invalid_argument", f"{name} must be a non-negative integer", {name: value})
    if number < 0:
        raise AppError("invalid_argument", f"{name} must be a non-negative integer", {name: value})
    return number


def _scan_files(
    root: Path,
    *,
    suffixes: tuple[str, ...] | None = None,
    max_files: int = _MAX_SCAN_FILES,
    max_depth: int = 5,
) -> dict:
    result: dict[str, Any] = {
        "path": str(root),
        "exists": root.is_dir(),
        "count": 0,
        "returned": 0,
        "truncated": False,
        "files": [],
    }
    if not root.is_dir():
        return result
    matched: list[dict[str, Any]] = []
    total = 0
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False, onerror=lambda _err: None):
        dirnames.sort(key=str.lower)
        base = Path(dirpath)
        try:
            depth = len(base.relative_to(root).parts)
        except ValueError:
            depth = max_depth
        if depth >= max_depth:
            dirnames[:] = []
        for filename in sorted(filenames, key=str.lower):
            file_path = base / filename
            if suffixes is not None and file_path.suffix.lower() not in suffixes:
                continue
            total += 1
            if len(matched) < max_files:
                try:
                    size = file_path.stat().st_size if file_path.is_file() else None
                except OSError:
                    size = None
                matched.append({
                    "name": file_path.relative_to(root).as_posix(),
                    "path": str(file_path),
                    "size": size,
                })
    result["count"] = total
    result["returned"] = len(matched)
    result["truncated"] = total > len(matched)
    result["files"] = matched
    return result


def _template_dir(path: Path, suffixes: tuple[str, ...], max_names: int = 200) -> dict:
    result: dict[str, Any] = {
        "path": str(path),
        "exists": path.is_dir(),
        "count": 0,
        "templates": [],
        "truncated": False,
    }
    if not path.is_dir():
        return result
    names = sorted(
        [p.name for p in path.iterdir() if p.is_file() and p.suffix.lower() in suffixes],
        key=str.lower,
    )
    result["count"] = len(names)
    result["templates"] = names[:max_names]
    result["truncated"] = len(names) > max_names
    return result


# ---------------------------------------------------------------------------
# Rooms and saved views
# ---------------------------------------------------------------------------

def _room_file_sort_key(path: Path):
    match = re.search(r"(\d+)", path.stem)
    return (int(match.group(1)) if match else 10**9, path.name.lower())


def _load_room_files(job_dir: Path, *, strict: bool = True) -> list[tuple[Path, ET.Element]]:
    files = sorted(
        [p for p in job_dir.glob("Room*.des") if p.is_file()],
        key=_room_file_sort_key,
    )
    loaded: list[tuple[Path, ET.Element]] = []
    for path in files:
        root = _read_versioned_xml(path)
        if root is None or root.tag != "Room":
            if strict:
                raise AppError("parse_error", f"unable to parse room file {path.name}", {"path": str(path)})
            continue
        loaded.append((path, root))
    return loaded


def _parse_room_parms(el: ET.Element) -> dict:
    container = el.find("RoomParms")
    attrs = dict(container.attrib) if container is not None else {}
    out: dict[str, Any] = {}
    for key, attr_name, kind in _ROOM_PARMS_FIELDS:
        raw = attrs.get(attr_name)
        if kind == "bool":
            out[key] = _as_bool(raw)
        elif kind == "num":
            out[key] = _maybe_number(raw)
        else:
            out[key] = raw
    return out


def _parse_room_walls(el: ET.Element) -> list[dict]:
    container = el.find("Walls")
    if container is None:
        return []
    walls = []
    for wall in container.findall("Wall"):
        walls.append({
            "idTag": wall.get("IDTag"),
            "length": _maybe_number(wall.get("Len")),
            "height": _maybe_number(wall.get("Height")),
            "posX": _maybe_number(wall.get("PosX")),
            "posY": _maybe_number(wall.get("PosY")),
            "angle": _maybe_number(wall.get("Ang")),
            "thickness": _maybe_number(wall.get("Thickness")),
            "wallNumber": _maybe_number(wall.get("WallNumber")),
            "bulge": _maybe_number(wall.get("Bulge")),
            "invisible": _as_bool(wall.get("Invisible")),
        })
    return walls


def _parse_room_products(el: ET.Element) -> list[dict]:
    container = el.find("Products")
    if container is None:
        return []
    products = []
    for el_prod in container.findall("Product"):
        products.append({
            "uniqueId": el_prod.get("UniqueID"),
            "orderId": el_prod.get("OrderID"),
            "name": el_prod.get("ProdName"),
            "idTag": el_prod.get("IDTag"),
            "description": el_prod.get("ProductDesc") or "",
            "sourceLibrary": el_prod.get("SourceLib"),
            "wall": el_prod.get("Wall"),
            "cabinetNumber": el_prod.get("CabNo"),
            "x": _maybe_number(el_prod.get("X")),
            "elevation": _maybe_number(el_prod.get("Elev")),
            "rotation": _maybe_number(el_prod.get("Rot")),
            "outset": _maybe_number(el_prod.get("Outset")),
            "width": _maybe_number(el_prod.get("Width")),
            "height": _maybe_number(el_prod.get("Height")),
            "depth": _maybe_number(el_prod.get("Depth")),
            "count": _maybe_number(el_prod.get("Count")),
        })
    return products


def _container_child_count(el: ET.Element, tag: str) -> int:
    container = el.find(tag)
    return len(list(container)) if container is not None else 0


def get_rooms(job_dir: Path, max_products: int = 200) -> dict:
    """Return rooms and product summaries parsed from `<job_dir>/Room*.des`."""
    job_dir = _require_directory(job_dir, "job")
    max_products = _require_nonnegative_int(max_products, "max_products")
    loaded = _load_room_files(job_dir, strict=True)
    rooms = []
    for path, root in loaded:
        parms = _parse_room_parms(root)
        walls = _parse_room_walls(root)
        all_products = _parse_room_products(root)
        products_container = root.find("Products")
        product_count = len(products_container.findall("Product")) if products_container is not None else len(all_products)
        counts = {
            "walls": len(walls),
            "wallJoints": _container_child_count(root, "WallJoints"),
            "appliances": _container_child_count(root, "Appls"),
            "fixtures": _container_child_count(root, "Fixts"),
            "products": product_count,
            "tops": _container_child_count(root, "Tops"),
            "moldings": _container_child_count(root, "Moldings"),
            "toeSkins": _container_child_count(root, "ToeSkins"),
            "notes": _container_child_count(root, "Notes"),
            "roomNotes": _container_child_count(root, "RoomNotes"),
        }
        rooms.append({
            "file": path.name,
            "uniqueId": (root.get("UniqueID") or "").strip(),
            "name": root.get("Name") or "",
            "roomType": root.get("RoomType"),
            "quantity": _maybe_number(root.get("Quan")),
            "roomParms": parms,
            "walls": walls,
            "counts": counts,
            "products": all_products[:max_products],
            "productsTruncated": product_count > max_products,
        })
    totals = {key: sum(room["counts"][key] for room in rooms) for key in _ROOM_COUNT_KEYS}
    totals["rooms"] = len(rooms)
    return {
        "jobId": job_dir.name,
        "path": str(job_dir),
        "roomCount": len(rooms),
        "rooms": rooms,
        "totals": totals,
    }


def _saved_view_camera(renderer_state: ET.Element | None) -> dict | None:
    if renderer_state is None:
        return None
    camera_el = renderer_state.find("CameraPos")
    if camera_el is None:
        return None
    return {
        "panX": _maybe_number(camera_el.get("MousePanTranslation_X")),
        "panY": _maybe_number(camera_el.get("MousePanTranslation_Y")),
        "panZ": _maybe_number(camera_el.get("MousePanTranslation_Z")),
        "yaw": _maybe_number(camera_el.get("MouseYaw")),
        "pitch": _maybe_number(camera_el.get("MousePitch")),
        "distance": _maybe_number(camera_el.get("MouseDistance")),
    }


def get_saved_views(job_dir: Path, room: str | None = None) -> dict:
    """Return saved views from `<job_dir>/SavedViews.xml`.

    Supports both `RoomUniqueId` and zero-based `RoomIndex` entry variants.
    Optional `room` filters by room name, unique id, or Room file stem.
    """
    job_dir = _require_directory(job_dir, "job")
    room_pairs = _load_room_files(job_dir, strict=False)
    ordered_rooms = []
    by_uid: dict[str, dict] = {}
    for index, (path, root) in enumerate(room_pairs):
        unique_id = (root.get("UniqueID") or "").strip()
        info = {
            "file": path.name,
            "uniqueId": unique_id,
            "name": root.get("Name") or "",
            "index": index,
        }
        ordered_rooms.append(info)
        if unique_id:
            by_uid.setdefault(unique_id.lower(), info)

    room_filter = str(room).strip() if room is not None else ""
    room_filter = room_filter or None
    matched_rooms = []
    if room_filter is not None:
        wanted = room_filter.lower()
        for info in ordered_rooms:
            if wanted in (
                info["name"].lower(),
                info["uniqueId"].lower(),
                Path(info["file"]).stem.lower(),
            ):
                matched_rooms.append(info)
        if not matched_rooms:
            raise AppError(
                "not_found",
                f"room '{room_filter}' not found in job",
                {
                    "room": room_filter,
                    "rooms": [
                        {"uniqueId": r["uniqueId"], "name": r["name"], "file": r["file"]}
                        for r in ordered_rooms
                    ],
                },
            )

    views_path = job_dir / "SavedViews.xml"
    file_exists = views_path.is_file()
    all_views: list[dict] = []
    if file_exists:
        root = _load_xml_file(views_path, "SavedViews.xml")
        if root.tag == "SavedViewEntry":
            entries = [root]
        else:
            entries = root.findall("SavedViewEntry")
        for entry_index, entry in enumerate(entries):
            raw_uid = entry.get("RoomUniqueId")
            raw_index = entry.get("RoomIndex")
            elevation_index = entry.get("ElevationIndex")
            info = None
            if raw_uid is not None:
                info = by_uid.get(raw_uid.lower())
            if info is None and raw_index is not None:
                try:
                    index = int(str(raw_index).strip())
                except (TypeError, ValueError):
                    index = None
                if index is not None and 0 <= index < len(ordered_rooms):
                    info = ordered_rooms[index]
            normalized_uid = raw_uid if raw_uid is not None else (info["uniqueId"] if info is not None else None)
            for view_index, view_el in enumerate(entry.findall("SavedView")):
                renderer_state = view_el.find("RendererState")
                drawing = renderer_state.find("DrawingSettings") if renderer_state is not None else None
                all_views.append({
                    "name": view_el.get("Name") or "",
                    "entryIndex": entry_index,
                    "viewIndex": view_index,
                    "roomUniqueId": normalized_uid,
                    "roomName": info["name"] if info is not None else None,
                    "roomIndex": raw_index,
                    "elevationIndex": elevation_index,
                    "viewMode": _maybe_number(renderer_state.get("ViewMode")) if renderer_state is not None else None,
                    "targetIdTag": renderer_state.get("TargetIDTag") if renderer_state is not None else None,
                    "camera": _saved_view_camera(renderer_state),
                    "drawingTemplate": drawing.get("SourceTemplate") if drawing is not None else None,
                })

    if room_filter is None:
        filtered_views = list(all_views)
    else:
        matched_uids = {r["uniqueId"].lower() for r in matched_rooms if r["uniqueId"]}
        filtered_views = [
            v for v in all_views
            if v["roomUniqueId"] is not None and str(v["roomUniqueId"]).lower() in matched_uids
        ]

    view_counts: dict[str, int] = {}
    for view in all_views:
        uid = str(view["roomUniqueId"] or "").lower()
        if uid:
            view_counts[uid] = view_counts.get(uid, 0) + 1
    rooms_summary = [
        {
            "uniqueId": r["uniqueId"],
            "name": r["name"],
            "file": r["file"],
            "index": r["index"],
            "savedViewCount": view_counts.get(r["uniqueId"].lower(), 0),
        }
        for r in ordered_rooms
    ]
    unresolved = sorted({
        str(v["roomUniqueId"]) for v in all_views
        if v["roomUniqueId"] is not None and str(v["roomUniqueId"]).lower() not in by_uid
    })
    return {
        "jobId": job_dir.name,
        "path": str(views_path),
        "fileExists": file_exists,
        "roomFilter": room_filter,
        "matchedRooms": [
            {"uniqueId": r["uniqueId"], "name": r["name"], "file": r["file"]}
            for r in matched_rooms
        ],
        "total": len(filtered_views),
        "totalAll": len(all_views),
        "rooms": rooms_summary,
        "unresolvedRoomIds": unresolved,
        "views": filtered_views,
    }


# ---------------------------------------------------------------------------
# Room templates
# ---------------------------------------------------------------------------

def _room_parms_template_summary(root: ET.Element | None) -> dict:
    templates = []
    if root is not None:
        for tpl in _iter_tag(root, "RoomParmsTemplate"):
            parms = tpl.find("RoomParms")
            templates.append({
                "name": tpl.get("Name") or "",
                "roomParms": _typed_attrs(dict(parms.attrib)) if parms is not None else {},
            })
    return {
        "defaultTemplateId": root.get("DefaultRoomParmsTemplateID") if root is not None else None,
        "maxTemplateId": root.get("MaxRoomParmsTemplateID") if root is not None else None,
        "count": len(templates),
        "templates": templates,
    }


def _room_settings_template_summary(root: ET.Element | None) -> dict:
    templates = []
    if root is not None:
        for tpl in _iter_tag(root, "RoomSettingsTemplate"):
            room_set = tpl.find("RoomSet")
            room_set_summary: dict[str, Any] = {}
            door_settings: dict[str, Any] = {}
            settings_group_count = 0
            if room_set is not None:
                attrs = dict(room_set.attrib)
                room_set_summary = {
                    key: _typed_value(attrs.get(attr_name))
                    for key, attr_name in _ROOM_SET_ATTRS
                    if attr_name in attrs
                }
                for child in list(room_set):
                    settings_group_count += 1
                for key, tag in _DOOR_SETTING_GROUPS:
                    group_el = room_set.find(tag)
                    if group_el is None:
                        continue
                    group_attrs = dict(group_el.attrib)
                    door_settings[key] = {
                        out_key: _typed_value(group_attrs.get(attr_name))
                        for out_key, attr_name in _DOOR_SETTING_ATTRS
                        if attr_name in group_attrs
                    }
            templates.append({
                "name": tpl.get("Name") or "",
                "roomSet": room_set_summary,
                "doorSettings": door_settings,
                "settingsGroupCount": settings_group_count,
            })
    return {
        "defaultTemplateId": root.get("DefaultRoomSettingsTemplateID") if root is not None else None,
        "maxTemplateId": root.get("MaxRoomSettingsTemplateID") if root is not None else None,
        "count": len(templates),
        "templates": templates,
    }


def list_room_templates(app_dir: Path) -> dict:
    """Return room parameter and room settings templates under `<app_dir>/Data`."""
    app_dir = _require_directory(app_dir, "app")
    data_dir = app_dir / "Data"
    parms_path = data_dir / "RoomParmsTemplates.dat"
    settings_path = data_dir / "RoomSettingsTemplates.dat"
    parms_root = _load_optional_xml(parms_path, "RoomParmsTemplates.dat")
    settings_root = _load_optional_xml(settings_path, "RoomSettingsTemplates.dat")
    parms_section = {
        "file": parms_path.name,
        "path": str(parms_path),
        "exists": parms_path.is_file(),
        **_room_parms_template_summary(parms_root),
    }
    settings_section = {
        "file": settings_path.name,
        "path": str(settings_path),
        "exists": settings_path.is_file(),
        **_room_settings_template_summary(settings_root),
    }
    return {
        "dataDir": str(data_dir),
        "roomParmsTemplates": parms_section,
        "roomSettingsTemplates": settings_section,
        "counts": {
            "roomParmsTemplates": parms_section["count"],
            "roomSettingsTemplates": settings_section["count"],
        },
    }


# ---------------------------------------------------------------------------
# Product libraries
# ---------------------------------------------------------------------------

def _library_chain(node: dict, by_id: dict[str, dict]) -> list[str]:
    chain: list[str] = []
    seen: set[str] = set()
    current: dict | None = node
    while current is not None and current["id"] not in seen:
        seen.add(current["id"])
        chain.append(current["name"])
        parent_id = current["parentId"]
        if parent_id in ("", "0"):
            break
        current = by_id.get(parent_id)
    chain.reverse()
    return chain


def _load_product_libraries(app_dir: Path) -> tuple[list[dict], dict]:
    base = app_dir / "Product Libraries"
    info: dict[str, Any] = {
        "path": str(base),
        "exists": base.is_dir(),
        "libraryCount": 0,
        "nodeCount": 0,
        "folderCount": 0,
        "productNodeCount": 0,
        "productFileCount": 0,
        "productCount": 0,
    }
    if not base.is_dir():
        return [], info
    library_dirs = sorted(
        [p for p in base.iterdir() if p.is_dir() and (p / "Library.ndx").is_file()],
        key=lambda p: p.name.lower(),
    )
    libraries: list[dict] = []
    for library_dir in library_dirs:
        ndx_path = library_dir / "Library.ndx"
        root = _load_xml_file(ndx_path, f"{library_dir.name}/Library.ndx")
        nodes: list[dict] = []
        by_id: dict[str, dict] = {}
        for el_node in root.findall(".//Node"):
            node = {
                "id": (el_node.get("ID") or "").strip(),
                "name": el_node.get("Name") or "",
                "parentId": (el_node.get("ParentID") or "").strip(),
                "isFolder": bool(_as_bool(el_node.get("IsFolder"))),
            }
            nodes.append(node)
            if node["id"]:
                by_id.setdefault(node["id"], node)
        for node in nodes:
            chain = _library_chain(node, by_id)
            node["path"] = "/".join(chain)
            node["categoryPath"] = "/".join(chain[:-1]) if len(chain) > 1 else ""

        products_dir = library_dir / "Products"
        moz_paths = (
            sorted(products_dir.rglob("*.moz"), key=lambda p: (p.name.lower(), str(p)))
            if products_dir.is_dir() else []
        )
        file_by_stem: dict[str, Path] = {}
        for moz_path in moz_paths:
            file_by_stem.setdefault(moz_path.stem.lower(), moz_path)

        # Group leaf index nodes by their product file. A few Library.ndx files list
        # the same .moz under multiple folders (different node ids), so a product
        # record represents one product file with all its index entries.
        nodes_by_stem: dict[str, list[dict]] = {}
        unbacked_nodes: list[dict] = []
        for node in nodes:
            if node["isFolder"]:
                continue
            key = node["name"].lower()
            if key in file_by_stem:
                nodes_by_stem.setdefault(key, []).append(node)
            else:
                unbacked_nodes.append(node)

        def _product_item(
            library_name: str,
            name: str,
            product_path: Path | None,
            index_nodes: list[dict],
        ) -> dict:
            primary = index_nodes[0] if index_nodes else None
            item = {
                "kind": "products",
                "library": library_name,
                "id": primary["id"] if primary and primary["id"] else None,
                "name": name,
                "parentId": primary["parentId"] if primary and primary["parentId"] else None,
                "categoryPath": primary["categoryPath"] if primary else None,
                "path": primary["path"] if primary else name,
                "productFile": str(product_path) if product_path is not None else None,
                "productFileRelative": (
                    product_path.relative_to(library_dir).as_posix() if product_path is not None else None
                ),
                "inIndex": bool(index_nodes),
            }
            if len(index_nodes) > 1:
                item["alternateIndexEntries"] = [
                    {
                        "id": n["id"],
                        "parentId": n["parentId"] or None,
                        "categoryPath": n["categoryPath"],
                        "path": n["path"],
                    }
                    for n in index_nodes[1:]
                ]
            return item

        products: list[dict] = []
        for stem_lower in sorted(file_by_stem, key=lambda s: (file_by_stem[s].name.lower(), s)):
            product_path = file_by_stem[stem_lower]
            index_nodes = nodes_by_stem.get(stem_lower, [])
            name = (index_nodes[0]["name"] if index_nodes else product_path.stem)
            item = _product_item(library_dir.name, name, product_path, index_nodes)
            products.append({
                "kind": "products",
                "id": item["id"],
                "name": name,
                "item": item,
                "source": product_path,
                "element": None,
                "extra": {
                    "library": library_dir.name,
                    "productPath": product_path,
                    "indexEntries": [n["id"] for n in index_nodes if n["id"]],
                },
            })
        for node in unbacked_nodes:
            item = _product_item(library_dir.name, node["name"], None, [node])
            products.append({
                "kind": "products",
                "id": item["id"],
                "name": node["name"],
                "item": item,
                "source": ndx_path,
                "element": None,
                "extra": {
                    "library": library_dir.name,
                    "productPath": None,
                    "indexEntries": [node["id"]] if node["id"] else [],
                },
            })

        folder_count = sum(1 for node in nodes if node["isFolder"])
        libraries.append({
            "name": library_dir.name,
            "path": str(library_dir),
            "ndxPath": str(ndx_path),
            "nodeCount": len(nodes),
            "folderCount": folder_count,
            "productNodeCount": len(nodes) - folder_count,
            "productFileCount": len(moz_paths),
            "productCount": len(products),
            "nodes": nodes,
            "records": products,
        })
        info["nodeCount"] += len(nodes)
        info["folderCount"] += folder_count
        info["productNodeCount"] += len(nodes) - folder_count
        info["productFileCount"] += len(moz_paths)
        info["productCount"] += len(products)
    info["libraryCount"] = len(libraries)
    return libraries, info


def list_product_library(
    app_dir: Path,
    library: str | None = None,
    query: str | None = None,
    max_nodes: int = 500,
) -> dict:
    """List product libraries and flat Library.ndx nodes (folders and products)."""
    app_dir = _require_directory(app_dir, "app")
    max_nodes = _require_nonnegative_int(max_nodes, "max_nodes")
    libraries, info = _load_product_libraries(app_dir)
    selected = None
    wanted_library = str(library).strip() if library is not None else ""
    if wanted_library:
        selected = next(
            (lib for lib in libraries if lib["name"].lower() == wanted_library.lower()),
            None,
        )
        if selected is None:
            raise AppError(
                "not_found",
                f"product library '{library}' not found",
                {"library": library, "available": [lib["name"] for lib in libraries]},
            )
    needle = str(query).strip().lower() if query is not None else ""
    selected_libraries = [selected] if selected is not None else libraries
    matched_nodes: list[dict] = []
    for lib in selected_libraries:
        for node in lib["nodes"]:
            haystack = f"{node['name']} {node['path']}".lower()
            if needle and needle not in haystack:
                continue
            matched_nodes.append({
                "library": lib["name"],
                "id": node["id"],
                "name": node["name"],
                "parentId": node["parentId"],
                "isFolder": node["isFolder"],
                "path": node["path"],
                "categoryPath": node["categoryPath"],
            })
    total = len(matched_nodes)
    page = matched_nodes[:max_nodes]
    library_summaries = [
        {
            "name": lib["name"],
            "path": lib["path"],
            "ndxPath": lib["ndxPath"],
            "nodeCount": lib["nodeCount"],
            "folderCount": lib["folderCount"],
            "productNodeCount": lib["productNodeCount"],
            "productFileCount": lib["productFileCount"],
            "productCount": lib["productCount"],
        }
        for lib in libraries
    ]
    return {
        "productLibrariesDir": str(app_dir / "Product Libraries"),
        "exists": info["exists"],
        "library": selected["name"] if selected is not None else None,
        "query": needle or None,
        "libraryCount": len(libraries),
        "libraries": library_summaries,
        "totalNodes": total,
        "returnedNodes": len(page),
        "maxNodes": max_nodes,
        "truncated": total > len(page),
        "nodes": page,
    }


# ---------------------------------------------------------------------------
# Library records (list_libraries / get_library_item)
# ---------------------------------------------------------------------------

def _make_record(
    kind: str,
    item: dict,
    source: Path,
    *,
    element: ET.Element | None = None,
    extra: dict | None = None,
) -> dict:
    return {
        "kind": kind,
        "id": item.get("id"),
        "name": item.get("name") or "",
        "item": item,
        "source": source,
        "element": element,
        "extra": extra or {},
    }


def _load_materials(app_dir: Path) -> tuple[list[dict], dict]:
    path = app_dir / "Data" / "Materials.dat"
    info = {"path": str(path), "exists": path.is_file()}
    if not info["exists"]:
        return [], info
    root = _load_xml_file(path, "Materials.dat")
    records = []
    for container in root.iter():
        items = container.findall("Material")
        if not items:
            continue
        category = _MATERIAL_CATEGORY_NAMES.get(container.tag, container.tag)
        for el in items:
            item = {
                "kind": "materials",
                "id": el.get("Id"),
                "name": el.get("DisplayName") or "",
                "category": category,
                "thickness": _maybe_number(el.get("Thick")),
                "width": _maybe_number(el.get("W")),
                "length": _maybe_number(el.get("L")),
                "comment": el.get("Comment") or "",
                "textureGroupId": el.get("TextureGroupId"),
                "costEach": _maybe_number(el.get("CostEach")),
                "optimize": _as_bool(el.get("Optimize")),
            }
            records.append(_make_record("materials", item, path, element=el))
    return records, info


def _load_material_templates(app_dir: Path) -> tuple[list[dict], dict]:
    path = app_dir / "Data" / "MaterialTemplates.dat"
    info = {"path": str(path), "exists": path.is_file()}
    if not info["exists"]:
        return [], info
    root = _load_xml_file(path, "MaterialTemplates.dat")
    records = []
    for el in _iter_tag(root, "MaterialTemplate"):
        references = el.findall("MaterialReference")
        item = {
            "kind": "material_templates",
            "id": el.get("Id"),
            "name": el.get("DisplayName") or "",
            "categoryId": el.get("CategoryId"),
            "symbolForLabels": el.get("SymbolForLabels") or "",
            "partTypes": [ref.get("PartType") for ref in references if ref.get("PartType")],
            "referenceCount": len(references),
        }
        records.append(_make_record("material_templates", item, path, element=el))
    return records, info


def _load_texture_groups(app_dir: Path) -> tuple[list[dict], dict]:
    path = app_dir / "Data" / "TextureGroups.dat"
    info = {"path": str(path), "exists": path.is_file()}
    if not info["exists"]:
        return [], info
    root = _load_xml_file(path, "TextureGroups.dat")
    records = []
    for el in _iter_tag(root, "TextureGroup"):
        item = {
            "kind": "texture_groups",
            "id": el.get("Id"),
            "name": el.get("DisplayName") or "",
            "type": _maybe_number(el.get("Type")),
            "isDefault": _as_bool(el.get("IsDefault")),
            "addToMaterialPrice": _as_bool(el.get("AddToMaterialPrice")),
            "grainByTexture": _as_bool(el.get("GrainByTexture")),
            "textureCount": len(el.findall("TextureId")),
        }
        records.append(_make_record("texture_groups", item, path, element=el))
    return records, info


def _load_door_profiles(app_dir: Path) -> tuple[list[dict], dict]:
    path = app_dir / "Data" / "DoorProfiles.dat"
    info = {"path": str(path), "exists": path.is_file()}
    if not info["exists"]:
        return [], info
    root = _load_xml_file(path, "DoorProfiles.dat")
    records = []
    for el in _iter_tag(root, "DoorProfile"):
        item = {
            "kind": "door_profiles",
            "id": el.get("ProfileID"),
            "name": el.get("Name") or "",
            "type": _maybe_number(el.get("Type")),
            "defaultMaterialThickness": _maybe_number(el.get("DefaultMaterialThickness")),
            "mitreProfileWidth": _maybe_number(el.get("MitreProfileWidth")),
            "hasProfileShape": el.find("ProfileShape") is not None,
        }
        records.append(_make_record("door_profiles", item, path, element=el))
    return records, info


def _load_drawers(app_dir: Path) -> tuple[list[dict], dict]:
    path = app_dir / "Data" / "Drawers.dat"
    info = {"path": str(path), "exists": path.is_file()}
    if not info["exists"]:
        return [], info
    root = _load_xml_file(path, "Drawers.dat")
    records = []
    for el in _iter_tag(root, "DrawerBox"):
        item = {
            "kind": "drawers",
            "id": None,
            "name": el.get("Name") or "",
            "comment": el.get("Comment") or "",
            "costEach": _maybe_number(el.get("CostEach")),
            "isDovetail": _as_bool(el.get("IsDoveTail")),
            "isTray": _as_bool(el.get("IsTray")),
            "isBuyoutDrawerBox": _as_bool(el.get("IsBuyoutDrawerBox")),
            "useStdDepths": _as_bool(el.get("UseStdDepths")),
            "useStdHeights": _as_bool(el.get("UseStdHeights")),
        }
        records.append(_make_record("drawers", item, path, element=el))
    return records, info


def _load_parts(app_dir: Path) -> tuple[list[dict], dict]:
    path = app_dir / "Data" / "PartLibrary.xml"
    info = {"path": str(path), "exists": path.is_file()}
    if not info["exists"]:
        return [], info
    root = _load_xml_file(path, "PartLibrary.xml")
    records = []
    for el in _iter_tag(root, "PartLibraryItem"):
        part_type = el.get("PartType") or ""
        name = el.get("ReportName") or el.get("LabelName") or part_type
        item = {
            "kind": "parts",
            "id": part_type or None,
            "name": name,
            "labelName": el.get("LabelName") or "",
            "description": el.get("Description") or "",
            "cnc": _as_bool(el.get("CNC")),
            "grain": _as_bool(el.get("Grain")),
            "laborBase": _maybe_number(el.get("LaborBase")),
            "laborWall": _maybe_number(el.get("LaborWall")),
        }
        records.append(_make_record("parts", item, path, element=el))
    return records, info


def _load_notes(app_dir: Path) -> tuple[list[dict], dict]:
    path = app_dir / "Data" / "Notes.dat"
    info = {"path": str(path), "exists": path.is_file()}
    if not info["exists"]:
        return [], info
    root = _load_xml_file(path, "Notes.dat")
    records = []
    for el in _iter_tag(root, "NoteEntry"):
        note = el.find("Note")
        note_text = ""
        font_size = None
        if note is not None:
            note_text = note.get("Text") or note.text or ""
            font_size = _maybe_number(note.get("FontSize"))
        item = {
            "kind": "notes",
            "id": None,
            "name": el.get("Name") or "",
            "textPreview": note_text.replace("\r\n", "\n").strip()[:200],
            "fontSize": font_size,
            "noteCount": len(el.findall("Note")),
        }
        records.append(_make_record("notes", item, path, element=el))
    return records, info


def _load_products(app_dir: Path) -> tuple[list[dict], dict]:
    libraries, info = _load_product_libraries(app_dir)
    records: list[dict] = []
    for lib in libraries:
        records.extend(lib["records"])
    return records, info


def _load_inserts(app_dir: Path) -> tuple[list[dict], dict]:
    base = app_dir / "Insert Libraries"
    info: dict[str, Any] = {
        "path": str(base),
        "exists": base.is_dir(),
        "libraryCount": 0,
        "insertCount": 0,
    }
    if not base.is_dir():
        return [], info
    records = []
    for library_dir in sorted(
        [p for p in base.iterdir() if p.is_dir() and (p / "Inserts.dat").is_file()],
        key=lambda p: p.name.lower(),
    ):
        insdat = library_dir / "Inserts.dat"
        root = _load_xml_file(insdat, f"{library_dir.name}/Inserts.dat")
        inserts = _iter_tag(root, "Insert")
        item = {
            "kind": "inserts",
            "id": None,
            "name": library_dir.name,
            "insertCount": len(inserts),
            "sourceDir": str(library_dir),
        }
        records.append(_make_record("inserts", item, insdat, element=root))
        info["insertCount"] += len(inserts)
    info["libraryCount"] = len(records)
    return records, info


_KIND_LOADERS = {
    "materials": _load_materials,
    "material_templates": _load_material_templates,
    "texture_groups": _load_texture_groups,
    "door_profiles": _load_door_profiles,
    "drawers": _load_drawers,
    "parts": _load_parts,
    "notes": _load_notes,
    "products": _load_products,
    "inserts": _load_inserts,
}


def _validate_kind(kind: Any, *, allow_none: bool = False) -> str | None:
    if kind is None and allow_none:
        return None
    if not isinstance(kind, str):
        raise AppError(
            "invalid_kind",
            "library kind must be a string",
            {"kind": kind, "supportedKinds": list(_SUPPORTED_LIBRARY_KINDS)},
        )
    normalized = kind.strip().lower()
    if normalized not in _KIND_LOADERS:
        raise AppError(
            "invalid_kind",
            f"unsupported library kind '{kind}'",
            {
                "kind": kind,
                "supportedKinds": list(_SUPPORTED_LIBRARY_KINDS),
                "unsupportedKinds": list(_UNSUPPORTED_LIBRARY_KINDS),
            },
        )
    return normalized


def _load_kind_records(app_dir: Path, kind: str) -> tuple[list[dict], dict]:
    return _KIND_LOADERS[kind](app_dir)


def _record_id_matches(record: dict, token_lower: str) -> bool:
    if record["id"] and str(record["id"]).lower() == token_lower:
        return True
    index_entries = (record.get("extra") or {}).get("indexEntries") or []
    return any(str(entry_id).lower() == token_lower for entry_id in index_entries if entry_id)


def _record_matches(record: dict, needle: str) -> bool:
    if not needle:
        return True
    parts = [record.get("name") or "", record.get("id") or ""]
    for value in record["item"].values():
        if isinstance(value, bool):
            continue
        if isinstance(value, (str, int, float)):
            if value != "":
                parts.append(str(value))
        elif isinstance(value, (list, tuple)):
            parts.extend(str(v) for v in value if v is not None)
    return needle in " ".join(parts).lower()


def list_libraries(
    app_dir: Path,
    kind: str | None = None,
    query: str | None = None,
    limit: int = 100,
    offset: int = 0,
) -> dict:
    """Return paginated read-only records for one library kind or all kinds.

    Each item carries a `kind` field. Product listings are a union of
    `Library.ndx` nodes and `Products/*.moz` files; insert listings are insert
    libraries. Missing source files are reported in `missingKinds`; `.skp`
    binaries are never read.
    """
    app_dir = _require_directory(app_dir, "app")
    selected_kind = _validate_kind(kind, allow_none=True)
    limit = _require_nonnegative_int(limit, "limit")
    offset = _require_nonnegative_int(offset, "offset")
    needle = str(query).strip().lower() if query is not None else ""

    kinds_to_scan = [selected_kind] if selected_kind is not None else list(_SUPPORTED_LIBRARY_KINDS)
    counts: dict[str, int] = {}
    sources: dict[str, dict] = {}
    missing_kinds: list[str] = []
    matched_items: list[dict] = []
    for current_kind in kinds_to_scan:
        records, info = _load_kind_records(app_dir, current_kind)
        matched_records = [r for r in records if _record_matches(r, needle)]
        counts[current_kind] = len(matched_records)
        sources[current_kind] = {**info, "count": len(matched_records)}
        if not info.get("exists", False):
            missing_kinds.append(current_kind)
        matched_items.extend(r["item"] for r in matched_records)

    total = len(matched_items)
    page = matched_items[offset:offset + limit] if limit > 0 else []
    return {
        "kind": selected_kind,
        "query": needle or None,
        "limit": limit,
        "offset": offset,
        "total": total,
        "returned": len(page),
        "hasMore": offset + len(page) < total,
        "items": page,
        "counts": counts,
        "missingKinds": missing_kinds,
        "unsupportedKinds": list(_UNSUPPORTED_LIBRARY_KINDS),
        "supportedKinds": list(_SUPPORTED_LIBRARY_KINDS),
        "sources": sources,
    }


def _apply_product_qualifier(records: list[dict], token: str) -> tuple[list[dict], str]:
    libraries = sorted({r["extra"]["library"] for r in records}, key=str.lower)
    by_lower = {name.lower(): name for name in libraries}
    for separator in (":", "/"):
        if separator not in token:
            continue
        prefix, rest = token.split(separator, 1)
        library_name = by_lower.get(prefix.strip().lower())
        if library_name is not None:
            filtered = [r for r in records if r["extra"]["library"].lower() == library_name.lower()]
            return filtered, rest.strip()
    return records, token


def _candidate_summary(record: dict) -> dict:
    item = record["item"]
    summary = {
        "kind": record["kind"],
        "id": record["id"],
        "name": record["name"],
        "source": str(record["source"]),
    }
    if item.get("library"):
        summary["library"] = item["library"]
    return summary


def _raise_ambiguous(kind: str, query: str, matches: list[dict]) -> None:
    ordered = sorted(
        matches,
        key=lambda r: (
            str(r["item"].get("library") or "").lower(),
            str(r["id"] or "").lower(),
            r["name"].lower(),
            str(r["source"]).lower(),
        ),
    )
    candidates = [_candidate_summary(r) for r in ordered[:50]]
    raise AppError(
        "ambiguous",
        f"multiple {kind} items match '{query}'",
        {
            "kind": kind,
            "query": query,
            "matchCount": len(ordered),
            "candidates": candidates,
            "truncated": len(ordered) > len(candidates),
        },
    )


def _build_item_output(record: dict, kind: str) -> dict:
    out: dict[str, Any] = {
        "kind": kind,
        "id": record["id"],
        "name": record["name"],
        "source": str(record["source"]),
        "item": dict(record["item"]),
        "attributes": {},
        "children": [],
    }
    if kind == "products":
        out["indexSource"] = str(record["source"])
        product_path = (record.get("extra") or {}).get("productPath")
        if product_path is not None:
            product_path = Path(product_path)
            if product_path.is_file():
                root = _load_xml_file(product_path, product_path.name)
                out["source"] = str(product_path)
                out["attributes"] = _safe_attr_dict(root.attrib)
                children = list(root)
                out["children"] = [_element_record(c) for c in children[:_MAX_RECORD_CHILDREN]]
                if len(children) > _MAX_RECORD_CHILDREN:
                    out["childrenTruncated"] = True
            else:
                out["productFileMissing"] = True
        return out
    element = record.get("element")
    if element is not None:
        out["attributes"] = _safe_attr_dict(element.attrib)
        children = list(element)
        out["children"] = [_element_record(c) for c in children[:_MAX_RECORD_CHILDREN]]
        if len(children) > _MAX_RECORD_CHILDREN:
            out["childrenTruncated"] = True
    return out


def get_library_item(app_dir: Path, kind: str, name_or_id: str) -> dict:
    """Return one library record matched deterministically by id or name.

    IDs take precedence over names; duplicate matches raise `AppError` with
    code `ambiguous`. Product entries correspond to `.moz` product files with
    their `Library.ndx` metadata (including alternate index ids), and can be
    qualified as `"<Library>/<name>"` or `"<Library>:<id>"` to disambiguate.
    Insert entries are insert libraries; their insert rows are returned in
    `children`.
    """
    app_dir = _require_directory(app_dir, "app")
    selected_kind = _validate_kind(kind)
    original_query = str(name_or_id).strip() if name_or_id is not None else ""
    if not original_query:
        raise AppError("invalid_argument", "name_or_id must not be empty", {"kind": selected_kind})
    records, info = _load_kind_records(app_dir, selected_kind)
    token = original_query
    if selected_kind == "products":
        records, token = _apply_product_qualifier(records, token)
        if not token:
            raise AppError(
                "invalid_argument",
                "name_or_id is empty after the product library qualifier",
                {"kind": selected_kind, "query": original_query},
            )
    token_lower = token.lower()
    id_matches = [r for r in records if _record_id_matches(r, token_lower)]
    if len(id_matches) > 1:
        _raise_ambiguous(selected_kind, original_query, id_matches)
    if len(id_matches) == 1:
        return _build_item_output(id_matches[0], selected_kind)
    name_matches = [r for r in records if r["name"].lower() == token_lower]
    if len(name_matches) > 1:
        _raise_ambiguous(selected_kind, original_query, name_matches)
    if len(name_matches) == 1:
        return _build_item_output(name_matches[0], selected_kind)
    details: dict[str, Any] = {
        "kind": selected_kind,
        "query": original_query,
        "available": len(records),
        "source": info.get("path"),
    }
    if not info.get("exists", False):
        details["sourceMissing"] = True
    raise AppError("not_found", f"{selected_kind} item '{original_query}' not found", details)


# ---------------------------------------------------------------------------
# Exports inventory
# ---------------------------------------------------------------------------

def _load_paperless_config(app_dir: Path) -> dict:
    shop_path = app_dir / "Paperless Shop" / "ShopData.xml"
    devices_path = app_dir / "Data" / "AppDeviceConfigurations.xml"
    shop_root = _load_optional_xml(shop_path, "ShopData.xml")
    devices_root = _load_optional_xml(devices_path, "AppDeviceConfigurations.xml")

    file_location = shop_root.get("FileLocation") if shop_root is not None else None
    is_inches = _as_bool(shop_root.get("IsInches")) if shop_root is not None else None

    device_rows = _iter_tag(devices_root, "AppDeviceConfiguration") if devices_root is not None else []
    configured = [
        row for row in device_rows
        if (row.get("DeviceID") or "").strip()
        or (row.get("DeviceDisplayName") or "").strip()
        or (row.get("DeviceCpuName") or "").strip()
    ]
    devices = [
        {
            "deviceId": row.get("DeviceID") or "",
            "name": row.get("DeviceDisplayName") or "",
            "cpuName": row.get("DeviceCpuName") or "",
            "receivesAssembly": _as_bool(row.get("ReceivesAssembly")),
            "receivesLabels": _as_bool(row.get("ReceivesLabels")),
        }
        for row in configured[:50]
    ]

    output_scan: dict[str, Any] = {
        "configured": False,
        "fileLocation": file_location,
        "path": None,
        "exists": False,
        "count": 0,
        "returned": 0,
        "truncated": False,
        "files": [],
    }
    if file_location and file_location.strip():
        location = Path(file_location.strip())
        if not location.is_absolute():
            location = app_dir / location
        output_scan["configured"] = True
        output_scan["path"] = str(location)
        output_scan["exists"] = location.is_dir()
        if location.is_dir():
            try:
                skip_scan = len(location.resolve().parts) <= 1
            except OSError:
                skip_scan = True
            if skip_scan:
                output_scan["skipped"] = "drive_root"
            else:
                scan = _scan_files(
                    location,
                    suffixes=_PAPERLESS_OUTPUT_SUFFIXES,
                    max_files=_MAX_SCAN_FILES,
                    max_depth=5,
                )
                output_scan["count"] = scan["count"]
                output_scan["returned"] = scan["returned"]
                output_scan["truncated"] = scan["truncated"]
                output_scan["files"] = scan["files"]

    return {
        "configPath": str(shop_path),
        "configExists": shop_path.is_file(),
        "fileLocation": file_location,
        "isInches": is_inches,
        "devicesConfigPath": str(devices_path),
        "devicesConfigExists": devices_path.is_file(),
        "deviceCount": len(configured),
        "deviceSlotCount": len(device_rows),
        "devices": devices,
        "devicesTruncated": len(configured) > len(devices),
        "outputDirectory": output_scan,
    }


def get_exports(job_dir: Path, app_dir: Path) -> dict:
    """Inventory existing job export outputs, templates, and Paperless config.

    Read-only: nothing is generated or written. The Paperless output directory
    is scanned only for `.mzkasy`, `.mzkcut`, and `.mzkord` files; config
    secrets/contact fields are omitted.
    """
    job_dir = _require_directory(job_dir, "job")
    app_dir = _require_directory(app_dir, "app")

    output_dirs = (
        ("reports", "Reports"),
        ("dxfs", "DXFs"),
        ("cutlists", "Cutlists"),
        ("tigerStop", "TigerStop"),
        ("razorGage", "RazorGage"),
        ("renders", "Renders"),
    )
    outputs = {}
    for key, dirname in output_dirs:
        path = job_dir / dirname
        scan = _scan_files(path, max_files=_MAX_SCAN_FILES, max_depth=5)
        outputs[key] = {"directory": str(path), **scan}

    data_dir = app_dir / "Data"
    report_dir = data_dir / "ReportTemplates"
    labels_dir = data_dir / "Labels"
    multi_print_path = data_dir / "MultiPrintLabelTemplates.xml"
    multi_print_info: dict[str, Any] = {
        "path": str(multi_print_path),
        "exists": multi_print_path.is_file(),
        "size": multi_print_path.stat().st_size if multi_print_path.is_file() else None,
        "templateCount": None,
    }
    if multi_print_path.is_file():
        root = _read_versioned_xml(multi_print_path)
        if root is not None:
            multi_print_info["templateCount"] = len(_iter_tag(root, "labelTemplate"))

    templates = {
        "reportTemplates": {
            "path": str(report_dir),
            "exists": report_dir.is_dir(),
            "cutlist": _template_dir(report_dir / "Cutlist", (".cutrpt",)),
            "pricing": _template_dir(report_dir / "Pricing", (".prcrpt",)),
            "job": _template_dir(report_dir / "Job", (".rdl", ".rpt", ".dotx")),
        },
        "labelTemplates": {
            "path": str(labels_dir),
            "exists": labels_dir.is_dir(),
            "parts": _template_dir(labels_dir / "Parts", (".doc", ".docx")),
            "cabinets": _template_dir(labels_dir / "Cabinets", (".doc", ".docx")),
        },
        "printerLabelTemplates": {
            "multiPrintLabelTemplates": multi_print_info,
            "paperless": {
                "labelApp": _scan_files(
                    app_dir / "Paperless Shop" / "Label App" / "Templates",
                    max_files=100,
                    max_depth=4,
                ),
                "assemblyAndCutlistApp": _scan_files(
                    app_dir / "Paperless Shop" / "Assembly and Cutlist Apps" / "Templates",
                    max_files=100,
                    max_depth=4,
                ),
            },
        },
    }
    paperless = _load_paperless_config(app_dir)
    return {
        "jobId": job_dir.name,
        "jobDir": str(job_dir),
        "appDir": str(app_dir),
        "outputs": outputs,
        "templates": templates,
        "paperless": paperless,
    }
