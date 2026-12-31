from __future__ import annotations

import importlib.util
import re
import shutil
import subprocess
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path
from types import ModuleType

EMOJI_RE = re.compile(
    "["
    "\U0001F000-\U0001FAFF"
    "\U00002600-\U000026FF"
    "\U00002700-\U000027BF"
    "\U00002B00-\U00002BFF"
    "\U0001FA70-\U0001FAFF"
    "\U0000FE0F\U000020E3"
    "]"
)
DASH_RE = re.compile("[\u2014\u2013]")

SKIP_DIR_NAMES = {"__pycache__", ".git", ".pytest_cache", ".venv", ".godot"}
BINARY_EXTS = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico", ".woff", ".woff2", ".ttf", ".otf", ".zip", ".whl"}

REQUIRED_ADDON_FILES = (
    "addons/godot_livemcp/plugin.cfg",
    "addons/godot_livemcp/plugin.gd",
    "addons/godot_livemcp/export_stripper.gd",
    "addons/godot_livemcp/LICENSE",
    "addons/godot_livemcp/README.md",
    "addons/godot_livemcp/icon.svg",
    "addons/godot_livemcp/editor/dock.gd",
    "addons/godot_livemcp/runtime/bridge_entry.gd",
    "addons/godot_livemcp/runtime/agent_bridge.gd",
    "addons/godot_livemcp/runtime/ws_server.gd",
    "addons/godot_livemcp/runtime/session_discovery.gd",
    "addons/godot_livemcp/runtime/view_rig.gd",
    "addons/godot_livemcp/runtime/input_driver.gd",
    "addons/godot_livemcp/runtime/time_controller.gd",
    "addons/godot_livemcp/runtime/telemetry.gd",
    "addons/godot_livemcp/runtime/log_capture.gd",
    "addons/godot_livemcp/runtime/watchpoint_engine.gd",
)


def _load_package_addon_module(repo_root: Path) -> ModuleType:
    script_path = repo_root / "scripts" / "package_addon.py"
    assert script_path.is_file(), f"Missing packaging script: {script_path}"
    spec = importlib.util.spec_from_file_location("package_addon", script_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _iter_authored_files(repo_root: Path) -> list[Path]:
    files: list[Path] = []
    for folder in ("addons", "server", "demo", "tests", "scripts"):
        base = repo_root / folder
        assert base.is_dir(), f"Missing directory: {base}"
        for path in sorted(base.rglob("*")):
            if not path.is_file():
                continue
            rel_parts = path.relative_to(repo_root).parts
            if any(part in SKIP_DIR_NAMES or part.endswith(".egg-info") for part in rel_parts):
                continue
            if path.suffix.lower() in BINARY_EXTS or path.suffix.lower() == ".pyc":
                continue
            files.append(path)

    for rel_doc in (
        "docs/protocol.md",
        "docs/clients.md",
        "docs/agent-guide.md",
        "docs/skills/godot-livemcp/SKILL.md",
        "README.md",
    ):
        doc_path = repo_root / rel_doc
        assert doc_path.is_file(), f"Missing required documentation file: {doc_path}"
        files.append(doc_path)

    return files


def test_addon_zip_meets_godot_asset_library_requirements(
    repo_root: Path, tmp_path: Path
) -> None:
    pkg = _load_package_addon_module(repo_root)
    output_zip = tmp_path / "godot-livemcp-addon-v0.2.1.zip"

    built_path = pkg.build_addon_zip(repo_root, output_zip)
    assert built_path == output_zip
    assert output_zip.is_file()

    errors = pkg.validate_addon_zip(output_zip)
    assert errors == [], f"Addon zip validation failed: {errors}"

    with zipfile.ZipFile(output_zip, "r") as zf:
        names = [info.filename for info in zf.infolist() if not info.is_dir()]
        assert names, "Addon zip must not be empty"
        for name in names:
            assert name.startswith("addons/godot_livemcp/"), f"Unexpected entry outside addon root: {name}"
            assert not name.endswith((".pyc", ".tmp")), f"Disallowed temp/bytecode file: {name}"
            assert "__pycache__" not in name and "/.git" not in name and not name.startswith(".git")
            for forbidden in ("server/", "demo/", "tests/"):
                assert not name.startswith(forbidden), f"Non-addon path included: {name}"

        for req in REQUIRED_ADDON_FILES:
            assert req in names, f"Missing required addon file: {req}"

        plugin_cfg = zf.read("addons/godot_livemcp/plugin.cfg").decode("utf-8")
        assert 'name="Godot LiveMCP"' in plugin_cfg
        assert 'author="Nionk"' in plugin_cfg

        license_text = zf.read("addons/godot_livemcp/LICENSE").decode("utf-8")
        assert "MIT" in license_text
        assert "2026" in license_text
        assert "Nionk" in license_text

        readme_text = zf.read("addons/godot_livemcp/README.md").decode("utf-8")
        assert "Godot LiveMCP" in readme_text
        assert len(readme_text.strip()) >= 200

        icon_text = zf.read("addons/godot_livemcp/icon.svg").decode("utf-8")
        root_elem = ET.fromstring(icon_text)
        assert root_elem.tag.endswith("svg")
        view_box = root_elem.attrib.get("viewBox", "")
        parts = [float(token) for token in view_box.replace(",", " ").split()]
        assert len(parts) == 4 and parts[2] > 0 and parts[3] > 0
        ratio = parts[2] / parts[3]
        assert abs(ratio - (16.0 / 9.0)) < 0.01, f"Expected 16:9 viewBox, got {view_box!r}"


def test_repo_has_zero_emoji_and_zero_em_en_dashes(repo_root: Path) -> None:
    files = _iter_authored_files(repo_root)
    assert files, "Expected authored files to scan"

    findings: list[str] = []
    for path in files:
        text = path.read_text(encoding="utf-8")
        rel = path.relative_to(repo_root).as_posix()
        for line_no, line in enumerate(text.splitlines(), start=1):
            for match in EMOJI_RE.finditer(line):
                findings.append(f"{rel}:{line_no}: emoji {match.group(0)!r}")
            for match in DASH_RE.finditer(line):
                findings.append(f"{rel}:{line_no}: dash U+{ord(match.group(0)):04X}")

    assert findings == [], "Found disallowed emoji or em/en dashes:\n" + "\n".join(findings)


def test_python_wheel_bundles_viewer_static_assets(
    repo_root: Path, tmp_path: Path
) -> None:
    proc = subprocess.run(
        ["uv", "build", "--wheel", "--out-dir", str(tmp_path)],
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"uv build failed:\n{proc.stdout}\n{proc.stderr}"

    wheels = sorted(tmp_path.glob("godot_livemcp-*.whl"))
    assert len(wheels) == 1, f"Expected 1 wheel in {tmp_path}, found: {wheels}"

    with zipfile.ZipFile(wheels[0], "r") as zf:
        names = set(zf.namelist())
        for asset in (
            "godot_livemcp/viewer/index.html",
            "godot_livemcp/viewer/tokens.json",
            "godot_livemcp/viewer/tokens.css",
            "godot_livemcp/viewer/styles.css",
            "godot_livemcp/viewer/app.js",
        ):
            assert asset in names, f"Missing viewer asset in wheel: {asset}"

        metadata_entries = [name for name in names if name.endswith(".dist-info/METADATA")]
        assert len(metadata_entries) == 1, f"Expected 1 METADATA file, found: {metadata_entries}"
        metadata = zf.read(metadata_entries[0]).decode("utf-8")
        requires_lines = [
            line.strip() for line in metadata.splitlines() if line.lower().startswith("requires-dist:")
        ]
        assert any(
            re.search(r"\bmcp\s*>=\s*2\.0\b", line, re.IGNORECASE) for line in requires_lines
        ), f"Expected mcp>=2.0 in wheel METADATA Requires-Dist, got: {requires_lines}"


def test_validate_addon_zip_accepts_git_archive_parent_dir_and_rejects_strays(
    repo_root: Path, tmp_path: Path
) -> None:
    pkg = _load_package_addon_module(repo_root)
    base_zip = tmp_path / "base.zip"
    pkg.build_addon_zip(repo_root, base_zip)

    with_parent_dir = tmp_path / "with_parent.zip"
    with zipfile.ZipFile(base_zip, "r") as src, zipfile.ZipFile(with_parent_dir, "w") as dst:
        dst.writestr("addons/", b"")
        for info in src.infolist():
            dst.writestr(info, src.read(info.filename))
    assert pkg.validate_addon_zip(with_parent_dir) == []

    with_stray_dir = tmp_path / "with_stray.zip"
    with zipfile.ZipFile(base_zip, "r") as src, zipfile.ZipFile(with_stray_dir, "w") as dst:
        dst.writestr("demo/", b"")
        for info in src.infolist():
            dst.writestr(info, src.read(info.filename))
    stray_errors = pkg.validate_addon_zip(with_stray_dir)
    assert any("demo/" in err for err in stray_errors), f"Expected stray dir error, got: {stray_errors}"


def test_build_addon_zip_under_forbidden_parent_dir_and_rejects_traversal(
    repo_root: Path, tmp_path: Path
) -> None:
    pkg = _load_package_addon_module(repo_root)

    # Repo sitting under a parent directory named .venv or .git must still package all addon files.
    for parent_name in (".venv", ".git"):
        fake_repo = tmp_path / parent_name / "project"
        shutil.copytree(repo_root / "addons" / "godot_livemcp", fake_repo / "addons" / "godot_livemcp")
        out_zip = tmp_path / f"from_{parent_name.strip('.')}.zip"
        pkg.build_addon_zip(fake_repo, out_zip)
        assert pkg.validate_addon_zip(out_zip) == [], f"Expected valid zip under {parent_name}"

    base_zip = tmp_path / "base.zip"
    pkg.build_addon_zip(repo_root, base_zip)

    bad_cases = [
        ("zipslip.zip", "addons/godot_livemcp/../../evil.txt", b"evil", "traversal"),
        ("backslash.zip", r"addons\godot_livemcp\plugin.cfg", b"evil", "backslash"),
        ("abs_path.zip", "/addons/godot_livemcp/evil.txt", b"evil", "absolute"),
        ("drive_prefix.zip", "C:/addons/godot_livemcp/evil.txt", b"evil", "drive"),
        ("pycache_dir.zip", "addons/godot_livemcp/__pycache__/", b"", "forbidden"),
        ("git_dir.zip", "addons/godot_livemcp/.git/", b"", "forbidden"),
    ]
    for zip_name, entry_name, payload, expected_keyword in bad_cases:
        bad_zip = tmp_path / zip_name
        with zipfile.ZipFile(base_zip, "r") as src, zipfile.ZipFile(bad_zip, "w") as dst:
            # Assign filename directly so Python on Windows does not normalize '\' to '/'.
            zinfo = zipfile.ZipInfo(filename="placeholder")
            zinfo.filename = entry_name
            dst.writestr(zinfo, payload)
            for info in src.infolist():
                dst.writestr(info, src.read(info.filename))
        errs = pkg.validate_addon_zip(bad_zip)
        assert any(expected_keyword in err.lower() for err in errs), (
            f"Expected {expected_keyword!r} error for {entry_name!r}, got: {errs}"
        )

