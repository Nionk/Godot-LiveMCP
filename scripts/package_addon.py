from __future__ import annotations

import argparse
import re
import sys
import tempfile
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path, PurePosixPath

ADDON_PREFIX = "addons/godot_livemcp/"
DEFAULT_OUTPUT_REL = Path("dist") / "godot-livemcp-addon-v0.2.0.zip"

REQUIRED_FILES = (
    f"{ADDON_PREFIX}plugin.cfg",
    f"{ADDON_PREFIX}plugin.gd",
    f"{ADDON_PREFIX}export_stripper.gd",
    f"{ADDON_PREFIX}LICENSE",
    f"{ADDON_PREFIX}README.md",
    f"{ADDON_PREFIX}icon.svg",
    f"{ADDON_PREFIX}editor/dock.gd",
    f"{ADDON_PREFIX}runtime/bridge_entry.gd",
    f"{ADDON_PREFIX}runtime/agent_bridge.gd",
    f"{ADDON_PREFIX}runtime/ws_server.gd",
    f"{ADDON_PREFIX}runtime/session_discovery.gd",
    f"{ADDON_PREFIX}runtime/view_rig.gd",
    f"{ADDON_PREFIX}runtime/input_driver.gd",
    f"{ADDON_PREFIX}runtime/time_controller.gd",
    f"{ADDON_PREFIX}runtime/telemetry.gd",
    f"{ADDON_PREFIX}runtime/log_capture.gd",
    f"{ADDON_PREFIX}runtime/watchpoint_engine.gd",
)

FORBIDDEN_PARTS = {"__pycache__", ".git", ".pytest_cache", ".venv", ".godot"}
FORBIDDEN_SUFFIXES = (".pyc", ".pyo", ".tmp")


def _should_skip_source_file(rel_posix: str, path: Path | None = None) -> bool:
    _ = path
    parts = set(PurePosixPath(rel_posix).parts)
    if parts & FORBIDDEN_PARTS:
        return True
    if rel_posix.lower().endswith(FORBIDDEN_SUFFIXES):
        return True
    return False


def build_addon_zip(repo_root: Path, output_zip: Path) -> Path:
    """Build a clean Godot Asset Library zip containing strictly addons/godot_livemcp/."""
    addon_dir = repo_root / "addons" / "godot_livemcp"
    if not addon_dir.is_dir():
        raise FileNotFoundError(f"Addon directory not found: {addon_dir}")

    output_zip = Path(output_zip)
    output_zip.parent.mkdir(parents=True, exist_ok=True)

    with zipfile.ZipFile(output_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for file_path in sorted(addon_dir.rglob("*")):
            if not file_path.is_file():
                continue
            rel = file_path.relative_to(repo_root).as_posix()
            if _should_skip_source_file(rel, file_path):
                continue
            zf.write(file_path, arcname=rel)

    return output_zip


def _validate_svg_aspect_16_9(svg_text: str) -> str | None:
    try:
        root = ET.fromstring(svg_text)
    except ET.ParseError as exc:
        return f"icon.svg is not valid XML: {exc}"
    if not root.tag.endswith("svg"):
        return "icon.svg root element must be <svg>"
    view_box = root.attrib.get("viewBox", "").strip()
    if not view_box:
        return "icon.svg must define a viewBox attribute"
    tokens = re.split(r"[\s,]+", view_box)
    if len(tokens) != 4:
        return f"icon.svg viewBox must contain 4 numbers, got: {view_box!r}"
    try:
        _, _, width, height = (float(token) for token in tokens)
    except ValueError:
        return f"icon.svg viewBox contains non-numeric values: {view_box!r}"
    if width <= 0 or height <= 0:
        return f"icon.svg viewBox width and height must be positive: {view_box!r}"
    ratio = width / height
    if abs(ratio - (16.0 / 9.0)) >= 0.01:
        return f"icon.svg viewBox must be 16:9 (got {ratio:.4f} from {view_box!r})"
    return None


def validate_addon_zip(zip_path: Path) -> list[str]:
    """Validate a Godot Asset Library addon archive; return an empty list on success."""
    errors: list[str] = []
    if not zip_path.is_file():
        return [f"Archive does not exist: {zip_path}"]

    try:
        zf_ctx = zipfile.ZipFile(zip_path, "r")
    except zipfile.BadZipFile as exc:
        return [f"Archive is not a valid zip file: {exc}"]

    with zf_ctx as zf:
        file_names: list[str] = []
        for info in zf.infolist():
            name = info.filename
            # Python's zipfile normalizes '\' to '/' in info.filename on Windows;
            # inspect info.orig_filename to reject raw backslash entries on all platforms.
            raw_name = getattr(info, "orig_filename", name)
            if not name or not raw_name:
                errors.append("Empty archive entry path")
                continue
            if "\\" in raw_name or "\\" in name:
                errors.append(f"Backslash path not allowed in archive entry: {raw_name}")
            if raw_name.startswith("/") or name.startswith("/"):
                errors.append(f"Absolute path not allowed in archive entry: {raw_name}")
            if ":" in raw_name or ":" in name:
                errors.append(f"Drive prefix not allowed in archive entry: {raw_name}")
            parts = PurePosixPath(name).parts
            if ".." in parts:
                errors.append(f"Path traversal component not allowed in archive entry: {raw_name}")
            if any(part in FORBIDDEN_PARTS for part in parts):
                errors.append(f"Forbidden path component in archive entry: {raw_name}")
            if info.is_dir():
                # git archive and GitHub zipballs emit the parent "addons/" directory entry.
                if name != "addons/" and not name.startswith(ADDON_PREFIX):
                    errors.append(f"Directory outside {ADDON_PREFIX}: {name}")
                continue
            file_names.append(name)
            if not name.startswith(ADDON_PREFIX):
                errors.append(f"Entry outside {ADDON_PREFIX}: {name}")
            if name.lower().endswith(FORBIDDEN_SUFFIXES):
                errors.append(f"Forbidden file suffix in archive entry: {name}")

        if not file_names:
            errors.append("Archive contains no files")
            return errors

        name_set = set(file_names)
        for req in REQUIRED_FILES:
            if req not in name_set:
                errors.append(f"Missing required file: {req}")

        plugin_cfg_name = f"{ADDON_PREFIX}plugin.cfg"
        if plugin_cfg_name in name_set:
            plugin_cfg = zf.read(plugin_cfg_name).decode("utf-8", errors="replace")
            if 'name="Godot LiveMCP"' not in plugin_cfg:
                errors.append('plugin.cfg missing name="Godot LiveMCP"')
            if 'author="Nionk"' not in plugin_cfg:
                errors.append('plugin.cfg missing author="Nionk"')

        license_name = f"{ADDON_PREFIX}LICENSE"
        if license_name in name_set:
            license_text = zf.read(license_name).decode("utf-8", errors="replace")
            for needle in ("MIT", "2026", "Nionk"):
                if needle not in license_text:
                    errors.append(f"LICENSE missing required text: {needle}")

        readme_name = f"{ADDON_PREFIX}README.md"
        if readme_name in name_set:
            readme_text = zf.read(readme_name).decode("utf-8", errors="replace")
            if len(readme_text.strip()) < 200:
                errors.append("README.md is too short for Asset Library documentation")

        icon_name = f"{ADDON_PREFIX}icon.svg"
        if icon_name in name_set:
            icon_text = zf.read(icon_name).decode("utf-8", errors="replace")
            svg_error = _validate_svg_aspect_16_9(icon_text)
            if svg_error is not None:
                errors.append(svg_error)

    return errors


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="package_addon.py",
        description="Build and validate the Godot LiveMCP Asset Library addon archive.",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=None,
        help="Output zip path (default: dist/godot-livemcp-addon-v0.2.0.zip)",
    )
    parser.add_argument(
        "--verify-only",
        action="store_true",
        help="Build into a temporary zip, validate all Asset Library rules, and remove it.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    repo_root = Path(__file__).resolve().parent.parent

    if args.verify_only:
        with tempfile.TemporaryDirectory(prefix="godot-livemcp-pkg-") as tmp_dir:
            temp_zip = Path(tmp_dir) / "godot-livemcp-addon-v0.2.0.zip"
            build_addon_zip(repo_root, temp_zip)
            errors = validate_addon_zip(temp_zip)
            if errors:
                print("FAIL: Godot Asset Library archive validation failed:")
                for err in errors:
                    print(f"  - {err}")
                return 1
            with zipfile.ZipFile(temp_zip, "r") as zf:
                count = sum(1 for info in zf.infolist() if not info.is_dir())
            print(f"PASS: Verified {count} files strictly under {ADDON_PREFIX}")
            return 0

    output_zip = args.output if args.output is not None else repo_root / DEFAULT_OUTPUT_REL
    if not output_zip.is_absolute():
        output_zip = repo_root / output_zip
    build_addon_zip(repo_root, output_zip)
    errors = validate_addon_zip(output_zip)
    if errors:
        print(f"FAIL: Built {output_zip}, but validation failed:")
        for err in errors:
            print(f"  - {err}")
        return 1
    print(f"PASS: Built and verified {output_zip}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
