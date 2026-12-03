"""scripts/bash/npm-helpers/npm_download_browser_extensions.sh: the preinstalled
browser extensions have the versions docker-bake.hcl declares.

The script runs with stand-in wget, zip and unzip: wget "downloads" the fixture
manifest.json of the requested extension id (logging the id), and zip/unzip pass
it through, so unpacking yields that manifest.
"""

import json
import os
import subprocess
from pathlib import Path
from typing import Dict, List

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "bash" / "npm-helpers" / "npm_download_browser_extensions.sh"
KEYCHAIN_ID = "jcacnejopjdphbnjgfaaobbfafkihpep"
METAMASK_ID = "nkbihfbeogaeaoehlefnkodbefgpgknn"

STUB_WGET = """#!/usr/bin/env python3
import os, re, shutil, sys
args = sys.argv[1:]
output = args[args.index("-O") + 1]
extension_id = re.search(r"id%3D(\\w+)%26", args[-1]).group(1)
with open(os.environ["STORE_LOG"], "a", encoding="utf-8") as log:
    log.write(extension_id + "\\n")
shutil.copy(os.path.join(os.environ["STORE_DIR"], extension_id + ".json"), output)
"""
STUB_ZIP = """#!/usr/bin/env python3
import shutil, sys
args = sys.argv[1:]
shutil.copy(args[1], args[args.index("--out") + 1])
"""
STUB_UNZIP = """#!/usr/bin/env python3
import os, shutil, sys
args = sys.argv[1:]
shutil.copy(args[1], os.path.join(args[args.index("-d") + 1], "manifest.json"))
"""


def _manifest(version: str) -> str:
    return json.dumps({"manifest_version": 3, "name": "fixture", "version": version})


def _install(
    tmp_path: Path, served: Dict[str, str], declared: Dict[str, str]
) -> "subprocess.CompletedProcess[str]":
    """Runs the script with the Store serving `served` (extension id -> version)
    and the `declared` version variables, into tmp_path/extensions."""
    tools = tmp_path / "tools"
    tools.mkdir(exist_ok=True)
    for name, stub in (("wget", STUB_WGET), ("zip", STUB_ZIP), ("unzip", STUB_UNZIP)):
        (tools / name).write_text(stub)
        (tools / name).chmod(0o755)
    store = tmp_path / "store"
    store.mkdir(exist_ok=True)
    for extension_id, version in served.items():
        (store / f"{extension_id}.json").write_text(_manifest(version))
    env = {
        **{k: v for k, v in os.environ.items() if not k.endswith("_EXTENSION_VERSION")},
        **declared,
        "PATH": f"{tools}:{os.environ['PATH']}",
        "STORE_DIR": str(store),
        "STORE_LOG": str(tmp_path / "store.log"),
    }
    return subprocess.run(
        ["bash", str(SCRIPT), str(tmp_path / "extensions")],
        env=env,
        check=False,
        capture_output=True,
        text=True,
    )


def _downloads(tmp_path: Path) -> List[str]:
    log = tmp_path / "store.log"
    return log.read_text().splitlines() if log.exists() else []


DECLARED = {"HIVE_KEYCHAIN_EXTENSION_VERSION": "4.1.7", "METAMASK_EXTENSION_VERSION": "13.59.0.0"}


def test_declared_versions_are_installed_and_recorded(tmp_path: Path) -> None:
    result = _install(tmp_path, {KEYCHAIN_ID: "4.1.7", METAMASK_ID: "13.59.0.0"}, DECLARED)

    assert result.returncode == 0, result.stderr
    extensions = tmp_path / "extensions"
    assert (extensions / "versions.txt").read_text() == "Hive-Keychain 4.1.7\nMeta-mask 13.59.0.0\n"
    assert json.loads((extensions / "Hive-Keychain" / "manifest.json").read_text())["version"] == "4.1.7"
    assert json.loads((extensions / "Meta-mask" / "manifest.json").read_text())["version"] == "13.59.0.0"
    assert _downloads(tmp_path) == [KEYCHAIN_ID, METAMASK_ID]


def test_store_serving_another_version_fails_naming_both(tmp_path: Path) -> None:
    result = _install(tmp_path, {KEYCHAIN_ID: "4.2.0", METAMASK_ID: "13.59.0.0"}, DECLARED)

    assert result.returncode != 0
    assert "Hive-Keychain extension version mismatch" in result.stderr
    assert "HIVE_KEYCHAIN_EXTENSION_VERSION=4.1.7" in result.stderr
    assert "manifest.json has 4.2.0" in result.stderr
    assert not (tmp_path / "extensions" / "versions.txt").exists()


def test_preinstalled_extension_at_declared_version_is_kept(tmp_path: Path) -> None:
    keychain = tmp_path / "extensions" / "Hive-Keychain"
    keychain.mkdir(parents=True)
    (keychain / "manifest.json").write_text(_manifest("4.1.7"))

    result = _install(tmp_path, {KEYCHAIN_ID: "4.2.0", METAMASK_ID: "13.59.0.0"}, DECLARED)

    assert result.returncode == 0, result.stderr
    assert _downloads(tmp_path) == [METAMASK_ID]
    assert (tmp_path / "extensions" / "versions.txt").read_text() == "Hive-Keychain 4.1.7\nMeta-mask 13.59.0.0\n"


def test_preinstalled_extension_at_another_version_is_replaced(tmp_path: Path) -> None:
    keychain = tmp_path / "extensions" / "Hive-Keychain"
    keychain.mkdir(parents=True)
    (keychain / "manifest.json").write_text(_manifest("4.1.7"))
    (keychain / "stale.js").write_text("")

    bumped = {**DECLARED, "HIVE_KEYCHAIN_EXTENSION_VERSION": "4.2.0"}
    result = _install(tmp_path, {KEYCHAIN_ID: "4.2.0", METAMASK_ID: "13.59.0.0"}, bumped)

    assert result.returncode == 0, result.stderr
    assert _downloads(tmp_path) == [KEYCHAIN_ID, METAMASK_ID]
    assert not (keychain / "stale.js").exists()
    assert (tmp_path / "extensions" / "versions.txt").read_text() == "Hive-Keychain 4.2.0\nMeta-mask 13.59.0.0\n"


def test_missing_declared_version_fails(tmp_path: Path) -> None:
    result = _install(
        tmp_path,
        {KEYCHAIN_ID: "4.1.7", METAMASK_ID: "13.59.0.0"},
        {"HIVE_KEYCHAIN_EXTENSION_VERSION": "4.1.7"},
    )

    assert result.returncode != 0
    assert "METAMASK_EXTENSION_VERSION" in result.stderr
    assert _downloads(tmp_path) == []
