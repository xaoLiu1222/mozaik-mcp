#!/usr/bin/env python3
"""Standalone checks for mcp/mozaik_app/readonly_catalog.py.

Run directly (no pytest required, no Mozaik process, no fixture writes):
    "C:\\Program Files\\Python314\\python.exe" mcp/tests/test_readonly_catalog.py
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
MCP_DIR = ROOT / "mcp"
if str(MCP_DIR) not in sys.path:
    sys.path.insert(0, str(MCP_DIR))

from mozaik_app import readonly_catalog as catalog  # noqa: E402
from mozaik_app.contracts import AppError  # noqa: E402

APP_DIR = ROOT / "Mozaik-copy"
SAMPLE_KITCHEN = APP_DIR / "Jobs" / "Sample Kitchen"
SAMPLE_JOB = APP_DIR / "Jobs" / "Sample Job"

PASSED = 0
FAILED = 0
FAILURES: list[str] = []


def check(condition: bool, label: str, detail: str = "") -> None:
    global PASSED, FAILED
    if condition:
        PASSED += 1
        print(f"PASS  {label}")
    else:
        FAILED += 1
        FAILURES.append(label)
        print(f"FAIL  {label}" + (f" :: {detail}" if detail else ""))


def expect_app_error(code: str, fn, label: str) -> None:
    try:
        result = fn()
    except AppError as exc:
        check(exc.code == code, label, f"expected {code}, got {exc.code}: {exc.message}")
    except Exception as exc:  # noqa: BLE001
        check(False, label, f"expected AppError({code}), got {type(exc).__name__}: {exc}")
    else:
        check(False, label, f"expected AppError({code}), got {result!r}")


def check_json(value, label: str) -> None:
    try:
        json.dumps(value)
    except (TypeError, ValueError) as exc:
        check(False, label, str(exc))
    else:
        check(True, label)


def test_rooms() -> None:
    print("\n[rooms]")
    res = catalog.get_rooms(SAMPLE_KITCHEN)
    check(res["jobId"] == "Sample Kitchen", "rooms: jobId")
    check(res["roomCount"] == 3, "rooms: count 3", str(res["roomCount"]))
    names = [r["name"] for r in res["rooms"]]
    check(names == ["Order Entry", "Room 1", "Office"], "rooms: names", str(names))
    check([r["uniqueId"] for r in res["rooms"]] == ["1", "2", "16"], "rooms: unique ids")
    check([r["file"] for r in res["rooms"]] == ["Room0.des", "Room1.des", "Room2.des"], "rooms: only .des files parsed")
    counts = [r["counts"] for r in res["rooms"]]
    check(counts[0]["products"] == 1 and counts[0]["walls"] == 0, "rooms: Order Entry counts", str(counts[0]))
    check(
        (counts[1]["walls"], counts[1]["appliances"], counts[1]["fixtures"], counts[1]["products"],
         counts[1]["tops"], counts[1]["moldings"], counts[1]["toeSkins"]) == (3, 20, 2, 19, 3, 3, 7),
        "rooms: Room 1 counts",
        str(counts[1]),
    )
    check(
        (counts[2]["walls"], counts[2]["appliances"], counts[2]["fixtures"], counts[2]["products"],
         counts[2]["tops"], counts[2]["moldings"], counts[2]["toeSkins"]) == (2, 7, 1, 10, 1, 2, 2),
        "rooms: Office counts",
        str(counts[2]),
    )
    check(
        res["totals"] == {
            "walls": 5, "wallJoints": 2, "appliances": 27, "fixtures": 3, "products": 30,
            "tops": 4, "moldings": 5, "toeSkins": 9, "notes": 0, "roomNotes": 0, "rooms": 3,
        },
        "rooms: totals",
        str(res["totals"]),
    )
    room0 = res["rooms"][0]
    check(
        room0["roomParms"]["wallHeight"] == 2400
        and room0["roomParms"]["wallDepth"] == 330
        and room0["roomParms"]["wallThickness"] == 150
        and room0["roomParms"]["autoToeSkin"] is True,
        "rooms: roomParms subset",
        str(room0["roomParms"]),
    )
    check(
        room0["products"][0]["name"] == "3 Drawer Bank 1-2"
        and room0["products"][0]["width"] == 600
        and room0["productsTruncated"] is False,
        "rooms: product summary",
    )
    check(
        len(res["rooms"][1]["walls"]) == 3 and res["rooms"][1]["walls"][0]["length"] == 5400,
        "rooms: wall geometry",
    )
    check_json(res, "rooms: JSON serializable")

    truncated = catalog.get_rooms(SAMPLE_KITCHEN, max_products=2)
    check(
        len(truncated["rooms"][1]["products"]) == 2
        and truncated["rooms"][1]["productsTruncated"] is True
        and truncated["totals"]["products"] == 30,
        "rooms: max_products truncates product list but not totals",
    )
    sample_job = catalog.get_rooms(SAMPLE_JOB)
    check(
        sample_job["roomCount"] == 2
        and [r["name"] for r in sample_job["rooms"]] == ["Order Entry", "Kitchen"],
        "rooms: Sample Job room names",
        str([r["name"] for r in sample_job["rooms"]]),
    )
    check(
        [r["counts"]["products"] for r in sample_job["rooms"]] == [1, 15]
        and sample_job["rooms"][1]["counts"]["walls"] == 2
        and sample_job["rooms"][1]["roomParms"]["wallHeight"] == 2400,
        "rooms: Sample Job counts (RoomIndex source)",
    )


def test_saved_views() -> None:
    print("\n[saved views]")
    res = catalog.get_saved_views(SAMPLE_KITCHEN)
    check(res["total"] == 11 and res["totalAll"] == 11 and len(res["views"]) == 11, "saved views: Sample Kitchen 11", str(res["total"]))
    names = [v["name"] for v in res["views"]]
    check("Sink Wall" in names, "saved views: Sink Wall present")
    room_names = [v["roomName"] for v in res["views"]]
    check(room_names.count("Room 1") == 8 and room_names.count("Office") == 3, "saved views: RoomUniqueId mapped to names", str(room_names))
    sink = next(v for v in res["views"] if v["name"] == "Sink Wall")
    check(
        sink["camera"] is not None
        and isinstance(sink["camera"]["yaw"], (int, float))
        and sink["targetIdTag"] == "2",
        "saved views: camera summary",
        str(sink),
    )

    room1 = catalog.get_saved_views(SAMPLE_KITCHEN, "Room 1")
    check(room1["total"] == 8 and room1["totalAll"] == 11, "saved views: filter by room name -> 8", str(room1["total"]))
    check("Sink Wall" in [v["name"] for v in room1["views"]], "saved views: Room 1 includes Sink Wall")
    check(all(v["roomName"] == "Room 1" for v in room1["views"]), "saved views: name filter only keeps Room 1")
    check(sum(1 for v in room1["views"] if v["elevationIndex"] is not None) == 3, "saved views: ElevationIndex preserved")
    by_id = catalog.get_saved_views(SAMPLE_KITCHEN, "2")
    check(by_id["total"] == 8, "saved views: filter by unique id -> 8", str(by_id["total"]))
    office = catalog.get_saved_views(SAMPLE_KITCHEN, "Office")
    check(office["total"] == 3, "saved views: Office -> 3", str(office["total"]))
    check(catalog.get_saved_views(SAMPLE_KITCHEN, "16")["total"] == 3, "saved views: Office unique id -> 3")
    expect_app_error(
        "not_found",
        lambda: catalog.get_saved_views(SAMPLE_KITCHEN, "No Such Room"),
        "saved views: unknown room raises not_found",
    )

    sample_job = catalog.get_saved_views(SAMPLE_JOB)
    check(sample_job["total"] == 1, "saved views: Sample Job 1 (RoomIndex variant)", str(sample_job["total"]))
    view = sample_job["views"][0]
    check(
        view["name"] == "3D"
        and view["roomIndex"] == "1"
        and view["roomUniqueId"] == "5"
        and view["roomName"] == "Kitchen",
        "saved views: RoomIndex 1 resolves to Kitchen (UniqueID 5)",
        str(view),
    )
    check_json(res, "saved views: JSON serializable")


def test_room_templates() -> None:
    print("\n[room templates]")
    res = catalog.list_room_templates(APP_DIR)
    check(
        res["counts"] == {"roomParmsTemplates": 1, "roomSettingsTemplates": 5},
        "room templates: counts 1 + 5",
        str(res["counts"]),
    )
    parms = res["roomParmsTemplates"]
    settings = res["roomSettingsTemplates"]
    check(
        parms["count"] == 1
        and parms["templates"][0]["name"] == "Default"
        and parms["templates"][0]["roomParms"]["H_Walls"] == 2400
        and parms["templates"][0]["roomParms"]["H_Soffit"] == 300,
        "room templates: roomParms defaults",
    )
    check(parms["defaultTemplateId"] == "0" and parms["maxTemplateId"] == "0", "room templates: roomParms ids")
    settings_names = [t["name"] for t in settings["templates"]]
    check(
        settings_names == ["Default", "Routed Shaker", "Commercial", "Shaker", "Slab Door SampleTemplate"],
        "room templates: 5 settings template names",
        str(settings_names),
    )
    check(settings["defaultTemplateId"] == "0" and settings["maxTemplateId"] == "12", "room templates: settings ids")
    default = settings["templates"][0]
    check(
        default["roomSet"]["baseDoorStyle"] == "Slab Door_V"
        and default["roomSet"]["drawerBox"] == "Drawer-Blind Dado Box"
        and default["doorSettings"]["baseDoor"]["topRail"] == 64,
        "room templates: key door/drawer defaults",
        str(default),
    )
    check_json(res, "room templates: JSON serializable")


def test_product_library() -> None:
    print("\n[product library]")
    res = catalog.list_product_library(APP_DIR)
    check(res["libraryCount"] == 7 and len(res["libraries"]) == 7, "product library: 7 libraries", str(res["libraryCount"]))
    names = {lib["name"] for lib in res["libraries"]}
    check(
        names == {
            "Appliances and Graphics", "Cabinet Accessories", "Cadmate Library",
            "Face Frame Cabinets", "Frameless Cabinets", "Mitre Folds", "Wardrobes",
        },
        "product library: library names",
        str(sorted(names)),
    )
    check(
        res["totalNodes"] == 2048 and res["returnedNodes"] == 500 and res["truncated"] is True,
        "product library: all nodes 2048 and max_nodes=500 truncation",
        f"total={res['totalNodes']} returned={res['returnedNodes']} truncated={res['truncated']}",
    )

    frameless = catalog.list_product_library(APP_DIR, library="Frameless Cabinets")
    check(frameless["totalNodes"] == 128 and frameless["truncated"] is False, "product library: Frameless 128 nodes", str(frameless["totalNodes"]))
    node_names = [n["name"] for n in frameless["nodes"]]
    check("Base Cabinets" in node_names and "3 Drawer Bank 1-2" in node_names, "product library: Frameless contains 3 Drawer Bank 1-2")
    found = catalog.list_product_library(APP_DIR, library="Frameless Cabinets", query="3 Drawer Bank 1-2")
    check(
        found["totalNodes"] == 1
        and found["nodes"][0]["path"] == "Base Cabinets/3 Drawer Bank 1-2"
        and found["nodes"][0]["isFolder"] is False
        and found["nodes"][0]["id"] == "11",
        "product library: query returns flat node with path/id",
        str(found["nodes"]),
    )
    small = catalog.list_product_library(APP_DIR, library="Frameless Cabinets", max_nodes=5)
    check(small["returnedNodes"] == 5 and small["totalNodes"] == 128 and small["truncated"] is True, "product library: max_nodes=5")
    zero = catalog.list_product_library(APP_DIR, library="Frameless Cabinets", max_nodes=0)
    check(zero["returnedNodes"] == 0 and zero["totalNodes"] == 128 and zero["truncated"] is True and zero["nodes"] == [], "product library: max_nodes=0")
    expect_app_error(
        "not_found",
        lambda: catalog.list_product_library(APP_DIR, library="No Such Library"),
        "product library: unknown library raises not_found",
    )
    check_json(res, "product library: JSON serializable")


def test_libraries() -> None:
    print("\n[libraries]")
    expected = {
        "materials": 56,
        "material_templates": 48,
        "texture_groups": 10,
        "door_profiles": 36,
        "drawers": 14,
        "parts": 53,
        "notes": 2,
        "products": 2049,
        "inserts": 29,
    }
    all_res = catalog.list_libraries(APP_DIR)
    check(all_res["counts"] == expected, "libraries: counts match observed fixture", str(all_res["counts"]))
    check(all_res["total"] == sum(expected.values()), "libraries: total equals sum of counts", str(all_res["total"]))
    check(all_res["missingKinds"] == [], "libraries: no missing kinds in fixture", str(all_res["missingKinds"]))
    check(all_res["supportedKinds"] == list(expected.keys()), "libraries: supported kinds")
    check("hardware" in all_res["unsupportedKinds"], "libraries: unsupported kinds listed", str(all_res["unsupportedKinds"]))
    check(
        all_res["limit"] == 100 and all_res["returned"] == 100 and all_res["hasMore"] is True,
        "libraries: default pagination 100 items",
    )

    moz_files = list((APP_DIR / "Product Libraries").rglob("*.moz"))
    product_stats = all_res["sources"]["products"]
    check(
        product_stats["libraryCount"] == 7
        and product_stats["productFileCount"] == len(moz_files) == 2049
        and product_stats["productNodeCount"] == 1709
        and product_stats["productCount"] == 2049,
        "libraries: products count comes from .moz files plus Library.ndx metadata",
        str(product_stats),
    )
    insert_stats = all_res["sources"]["inserts"]
    check(
        insert_stats["libraryCount"] == 29 and insert_stats["insertCount"] == 501,
        "libraries: inserts 29 libraries / 501 insert records",
        str(insert_stats),
    )

    for kind, count in expected.items():
        res = catalog.list_libraries(APP_DIR, kind=kind, limit=3)
        check(
            res["kind"] == kind
            and res["counts"] == {kind: count}
            and res["total"] == count
            and res["returned"] == min(3, count)
            and all(item["kind"] == kind for item in res["items"]),
            f"libraries: kind={kind} count/items",
            str({k: res.get(k) for k in ("counts", "total", "returned")}),
        )

    materials = catalog.list_libraries(APP_DIR, kind="materials")
    check(materials["total"] == 56 and materials["returned"] == 56 and materials["hasMore"] is False, "libraries: materials 56 items paginated")
    page = catalog.list_libraries(APP_DIR, kind="materials", limit=2, offset=1)
    full = catalog.list_libraries(APP_DIR, kind="materials", limit=3)
    check(
        page["total"] == 56 and page["returned"] == 2 and page["hasMore"] is True and page["offset"] == 1
        and [i["name"] for i in page["items"]] == [i["name"] for i in full["items"]][1:3],
        "libraries: offset/limit paging is consistent",
    )
    query_res = catalog.list_libraries(APP_DIR, kind="materials", query="black hmr")
    check(query_res["total"] >= 1 and "16mm Black HMR" in [i["name"] for i in query_res["items"]], "libraries: query filter is case-insensitive")
    product_query = catalog.list_libraries(APP_DIR, kind="products", query="3 Drawer Bank 1-2", limit=10)
    check(
        product_query["total"] >= 1
        and any(
            i["library"] == "Frameless Cabinets"
            and i["name"] == "3 Drawer Bank 1-2"
            and i["productFile"]
            and Path(i["productFile"]).is_file()
            for i in product_query["items"]
        ),
        "libraries: product items include library and .moz path",
        str(product_query["items"][:2]),
    )
    inserts = catalog.list_libraries(APP_DIR, kind="inserts")
    check(inserts["total"] == 29 and inserts["returned"] == 29, "libraries: insert libraries 29")

    missing_res = catalog.list_libraries(SAMPLE_KITCHEN)
    check(
        missing_res["total"] == 0
        and missing_res["items"] == []
        and len(missing_res["missingKinds"]) == len(expected)
        and all(not src["exists"] for src in missing_res["sources"].values()),
        "libraries: missing sources reported in missingKinds",
        str(missing_res["missingKinds"]),
    )
    expect_app_error("invalid_kind", lambda: catalog.list_libraries(APP_DIR, kind="hardware"), "libraries: invalid kind raises invalid_kind")
    expect_app_error("invalid_argument", lambda: catalog.list_libraries(APP_DIR, limit=-1), "libraries: negative limit rejected")
    expect_app_error("invalid_argument", lambda: catalog.list_libraries(APP_DIR, offset=-1), "libraries: negative offset rejected")
    check_json(all_res, "libraries: JSON serializable")


def test_library_items() -> None:
    print("\n[library items]")
    material = catalog.get_library_item(APP_DIR, "materials", "1")
    check(
        material["kind"] == "materials" and material["id"] == "1" and material["name"] == "16mm Black HMR"
        and material["item"]["category"] == "panel_stock"
        and material["attributes"]["Id"] == "1" and material["attributes"]["Thick"] == "16",
        "item: materials by id",
        str(material["item"]),
    )
    by_name = catalog.get_library_item(APP_DIR, "materials", "16mm Black HMR")
    check(by_name["id"] == "1", "item: materials by name")

    template = catalog.get_library_item(APP_DIR, "material_templates", "6")
    check(
        template["name"] == "16mm Formica"
        and template["attributes"]["DisplayName"] == "16mm Formica"
        and template["item"]["referenceCount"] >= 1,
        "item: material_templates by id",
    )
    expect_app_error(
        "ambiguous",
        lambda: catalog.get_library_item(APP_DIR, "material_templates", "16mm formica"),
        "item: duplicate material template name raises ambiguous",
    )
    texture = catalog.get_library_item(APP_DIR, "texture_groups", "Default")
    check(texture["id"] == "1" and texture["item"]["textureCount"] > 0, "item: texture_groups by name")
    door = catalog.get_library_item(APP_DIR, "door_profiles", "Apl Mold - 1")
    check(door["id"] == "34" and door["item"]["hasProfileShape"] is True, "item: door_profiles by name")
    drawer = catalog.get_library_item(APP_DIR, "drawers", "Drawer-CNC Dovetail Box")
    check(drawer["kind"] == "drawers" and drawer["item"]["isDovetail"] is True, "item: drawers by name")
    part = catalog.get_library_item(APP_DIR, "parts", "Top")
    check(part["kind"] == "parts" and part["name"] == "Top" and part["attributes"]["PartType"] == "Top", "item: parts by PartType")
    note = catalog.get_library_item(APP_DIR, "notes", "Sample Note")
    check("Type your note here" in note["item"]["textPreview"] and len(note["children"]) == 1, "item: notes by name")
    inserts = catalog.get_library_item(APP_DIR, "inserts", "Blum Aventos")
    check(
        inserts["kind"] == "inserts"
        and inserts["item"]["insertCount"] > 0
        and len(inserts["children"]) == inserts["item"]["insertCount"],
        "item: inserts library with insert children",
        f"count={inserts['item']['insertCount']} children={len(inserts['children'])}",
    )

    product = catalog.get_library_item(APP_DIR, "products", "Frameless Cabinets/3 Drawer Bank 1-2")
    check(
        product["name"] == "3 Drawer Bank 1-2"
        and product["item"]["library"] == "Frameless Cabinets"
        and product["item"]["inIndex"] is True
        and product["attributes"].get("ProdName") == "3 Drawer Bank 1-2"
        and product["source"].lower().endswith(".moz")
        and Path(product["source"]).is_file(),
        "item: products qualified by library and name (.moz parsed)",
        str({k: product[k] for k in ("name", "source", "attributes")})[:300],
    )
    product_by_id = catalog.get_library_item(APP_DIR, "products", "Frameless Cabinets:11")
    check(product_by_id["name"] == "3 Drawer Bank 1-2", "item: products qualified by library and id")
    alternate = catalog.get_library_item(APP_DIR, "products", "Cadmate Library:788")
    check(
        alternate["name"].lower() == "base face filler - flush with doors"
        and alternate["id"] == "438"
        and alternate["item"]["alternateIndexEntries"][0]["id"] == "788",
        "item: products alternate Library.ndx entry id resolves to shared .moz",
        str(alternate["item"]),
    )
    expect_app_error(
        "ambiguous",
        lambda: catalog.get_library_item(APP_DIR, "products", "Sink Base"),
        "item: duplicate product name across libraries raises ambiguous",
    )
    expect_app_error("not_found", lambda: catalog.get_library_item(APP_DIR, "materials", "No Such Material"), "item: missing record raises not_found")
    expect_app_error("invalid_kind", lambda: catalog.get_library_item(APP_DIR, "hardware", "x"), "item: invalid kind raises invalid_kind")
    expect_app_error("invalid_argument", lambda: catalog.get_library_item(APP_DIR, "materials", "   "), "item: blank search raises invalid_argument")
    check_json(material, "item: JSON serializable")
    check_json(product, "item: product JSON serializable")


def test_exports() -> None:
    print("\n[exports]")
    res = catalog.get_exports(SAMPLE_KITCHEN, APP_DIR)
    check(res["jobId"] == "Sample Kitchen" and res["appDir"] == str(APP_DIR), "exports: job/app fields")

    output_dirs = (
        ("reports", "Reports"),
        ("dxfs", "DXFs"),
        ("cutlists", "Cutlists"),
        ("tigerStop", "TigerStop"),
        ("razorGage", "RazorGage"),
        ("renders", "Renders"),
    )
    for key, dirname in output_dirs:
        directory = SAMPLE_KITCHEN / dirname
        expected_exists = directory.is_dir()
        check(res["outputs"][key]["exists"] is expected_exists, f"exports: {key} existence matches fixture", str(res["outputs"][key]))
        if expected_exists:
            actual_files = sorted(p.relative_to(directory).as_posix() for p in directory.rglob("*") if p.is_file())
            listed = sorted(f["name"] for f in res["outputs"][key]["files"])
            if len(actual_files) <= 200:
                check(listed == actual_files, f"exports: {key} file inventory", f"listed={listed} actual={actual_files}")
        else:
            check(res["outputs"][key]["count"] == 0 and res["outputs"][key]["files"] == [], f"exports: {key} missing directory is empty")

    html = SAMPLE_KITCHEN / "Reports" / "All Parts16mm Laminex Bayleaf Flint.html"
    logo = SAMPLE_KITCHEN / "Reports" / "ReportLogo.jpg"
    report_names = [f["name"] for f in res["outputs"]["reports"]["files"]]
    if html.exists():
        check("All Parts16mm Laminex Bayleaf Flint.html" in report_names, "exports: Reports/HTML fixture found")
    if logo.exists():
        check("ReportLogo.jpg" in report_names, "exports: Reports logo found")
    if (SAMPLE_KITCHEN / "DXFs").is_dir():
        dxf_files = [name for name in (f["name"] for f in res["outputs"]["dxfs"]["files"]) if name.lower().endswith(".dxf")]
        check(len(dxf_files) >= 1, "exports: DXF fixture files listed", str(dxf_files))
    renders_dir = SAMPLE_KITCHEN / "Renders"
    png_fixtures = list(renders_dir.rglob("*.png")) if renders_dir.is_dir() else []
    if png_fixtures:
        check(any(f["name"].lower().endswith(".png") for f in res["outputs"]["renders"]["files"]), "exports: render image listed")

    report_templates = res["templates"]["reportTemplates"]
    cutlist_dir = APP_DIR / "Data" / "ReportTemplates" / "Cutlist"
    pricing_dir = APP_DIR / "Data" / "ReportTemplates" / "Pricing"
    expected_cutlist = sorted(p.name for p in cutlist_dir.glob("*.cutrpt")) if cutlist_dir.is_dir() else []
    expected_pricing = sorted(p.name for p in pricing_dir.glob("*.prcrpt")) if pricing_dir.is_dir() else []
    if cutlist_dir.is_dir():
        check(
            report_templates["cutlist"]["count"] == len(expected_cutlist) == 22
            and sorted(report_templates["cutlist"]["templates"]) == expected_cutlist,
            "exports: Cutlist .cutrpt templates 22",
            str(report_templates["cutlist"]["count"]),
        )
    if pricing_dir.is_dir():
        check(
            report_templates["pricing"]["count"] == len(expected_pricing) == 5
            and sorted(report_templates["pricing"]["templates"]) == expected_pricing,
            "exports: Pricing .prcrpt templates 5",
            str(report_templates["pricing"]["count"]),
        )
    label_templates = res["templates"]["labelTemplates"]
    parts_dir = APP_DIR / "Data" / "Labels" / "Parts"
    cabinets_dir = APP_DIR / "Data" / "Labels" / "Cabinets"
    expected_parts = sorted(p.name for p in parts_dir.glob("*.doc")) if parts_dir.is_dir() else []
    expected_cabinets = sorted(p.name for p in cabinets_dir.glob("*.doc")) if cabinets_dir.is_dir() else []
    if parts_dir.is_dir():
        check(
            label_templates["parts"]["count"] == len(expected_parts) == 10
            and sorted(label_templates["parts"]["templates"]) == expected_parts,
            "exports: Parts .doc label templates 10",
            str(label_templates["parts"]["count"]),
        )
    if cabinets_dir.is_dir():
        check(
            label_templates["cabinets"]["count"] == len(expected_cabinets) == 3
            and sorted(label_templates["cabinets"]["templates"]) == expected_cabinets,
            "exports: Cabinets .doc label templates 3",
            str(label_templates["cabinets"]["count"]),
        )

    printer = res["templates"]["printerLabelTemplates"]
    multi_print = APP_DIR / "Data" / "MultiPrintLabelTemplates.xml"
    check(printer["multiPrintLabelTemplates"]["exists"] is multi_print.is_file(), "exports: MultiPrintLabelTemplates existence")
    if multi_print.is_file():
        check((printer["multiPrintLabelTemplates"]["templateCount"] or 0) > 0, "exports: MultiPrint label template count")
    label_app_templates = APP_DIR / "Paperless Shop" / "Label App" / "Templates"
    if label_app_templates.is_dir():
        expected_count = sum(1 for p in label_app_templates.rglob("*") if p.is_file())
        check(
            printer["paperless"]["labelApp"]["count"] == expected_count,
            "exports: Paperless Label App templates counted",
            str(printer["paperless"]["labelApp"]["count"]),
        )

    paperless = res["paperless"]
    shop_path = APP_DIR / "Paperless Shop" / "ShopData.xml"
    check(paperless["configExists"] is shop_path.is_file(), "exports: Paperless config existence")
    if shop_path.is_file():
        check(bool(paperless["fileLocation"]), "exports: Paperless FileLocation reported")
        check(
            paperless["deviceCount"] == 1
            and paperless["deviceSlotCount"] == 12
            and paperless["devices"][0]["name"] == "Sample"
            and paperless["devices"][0]["deviceId"] == "46A3D9D",
            "exports: Paperless device summary (1 configured of 12 slots)",
            str({k: paperless[k] for k in ("deviceCount", "deviceSlotCount", "devices")}),
        )
        output_dir = paperless["outputDirectory"]
        location = Path(paperless["fileLocation"])
        check(
            output_dir["configured"] is True and output_dir["exists"] is location.is_dir(),
            "exports: Paperless output directory existence",
            str(output_dir),
        )
        if location.is_dir():
            expected_mzk = sorted(
                p.relative_to(location).as_posix()
                for p in location.rglob("*")
                if p.is_file() and p.suffix.lower() in (".mzkasy", ".mzkcut", ".mzkord")
            )
            if len(expected_mzk) <= 200:
                check(
                    [f["name"] for f in output_dir["files"]] == expected_mzk,
                    "exports: Paperless output scan matches configured location (.mzk*)",
                    f"expected={expected_mzk} got={[f['name'] for f in output_dir['files']]}",
                )
            else:
                check(output_dir["truncated"] is True and len(output_dir["files"]) == 200, "exports: Paperless output scan truncated at 200")
        serialized = json.dumps(paperless)
        check("ShopEmail" not in serialized and "ShopName" not in serialized, "exports: Paperless summary omits contact fields")

    check_json(res, "exports: JSON serializable")

    sample_job = catalog.get_exports(SAMPLE_JOB, APP_DIR)
    check(sample_job["jobId"] == "Sample Job" and sample_job["outputs"]["reports"]["exists"] is False, "exports: Sample Job has no Reports dir")
    check_json(sample_job, "exports: Sample Job JSON serializable")


def test_errors() -> None:
    print("\n[errors]")
    missing_job = ROOT / "Mozaik-copy" / "NoSuchJob"
    expect_app_error("not_found", lambda: catalog.get_rooms(missing_job), "errors: get_rooms missing job dir")
    expect_app_error("not_found", lambda: catalog.get_saved_views(missing_job), "errors: get_saved_views missing job dir")
    expect_app_error("not_found", lambda: catalog.list_room_templates(missing_job), "errors: list_room_templates missing app dir")
    expect_app_error("not_found", lambda: catalog.list_product_library(missing_job), "errors: list_product_library missing app dir")
    expect_app_error("not_found", lambda: catalog.list_libraries(missing_job), "errors: list_libraries missing app dir")
    expect_app_error("not_found", lambda: catalog.get_library_item(missing_job, "materials", "1"), "errors: get_library_item missing app dir")
    expect_app_error("not_found", lambda: catalog.get_exports(missing_job, APP_DIR), "errors: get_exports missing job dir")
    expect_app_error("not_found", lambda: catalog.get_exports(SAMPLE_KITCHEN, missing_job), "errors: get_exports missing app dir")
    expect_app_error("invalid_argument", lambda: catalog.get_rooms(SAMPLE_KITCHEN, max_products=-1), "errors: negative max_products rejected")
    expect_app_error("invalid_argument", lambda: catalog.list_product_library(APP_DIR, max_nodes=-1), "errors: negative max_nodes rejected")


def main() -> int:
    for test in (
        test_rooms,
        test_saved_views,
        test_room_templates,
        test_product_library,
        test_libraries,
        test_library_items,
        test_exports,
        test_errors,
    ):
        test()

    print("\nFixture counts:")
    try:
        rooms = catalog.get_rooms(SAMPLE_KITCHEN)
        saved = catalog.get_saved_views(SAMPLE_KITCHEN)
        templates = catalog.list_room_templates(APP_DIR)
        plibs = catalog.list_product_library(APP_DIR)
        libs = catalog.list_libraries(APP_DIR)
        exports = catalog.get_exports(SAMPLE_KITCHEN, APP_DIR)
        print(f"  rooms={rooms['roomCount']} savedViews={saved['total']} "
              f"roomTemplates={templates['counts']['roomParmsTemplates']}+{templates['counts']['roomSettingsTemplates']}")
        print(f"  productLibraries={plibs['libraryCount']} libraryCounts={libs['counts']}")
        print(f"  exports: reports={exports['outputs']['reports']['count']} dxfs={exports['outputs']['dxfs']['count']} "
              f"renders={exports['outputs']['renders']['count']} paperlessOutputs={exports['paperless']['outputDirectory']['count']}")
    except Exception as exc:  # noqa: BLE001
        print(f"  fixture summary unavailable: {type(exc).__name__}: {exc}")

    print(f"\nSummary: {PASSED} passed, {FAILED} failed")
    if FAILURES:
        print("Failed checks:")
        for name in FAILURES:
            print(f"  - {name}")
    return 1 if FAILED else 0


if __name__ == "__main__":
    sys.exit(main())
