import os
from pathlib import Path
from types import SimpleNamespace
from typing import (
    cast,
    List,
)

import pytest

from galaxy.config import GalaxyAppConfiguration
from galaxy.tool_util.patches.database import BUILTIN_COLLECTION_DIR
from galaxy.tool_util.unittest_utils.tool_patches import write_collection
from galaxy.tools.patches import tool_patch_database_from_config


def config_for(config_dir: Path, paths: List[str]) -> GalaxyAppConfiguration:
    config = SimpleNamespace(
        config_dir=str(config_dir),
        tool_patch_paths=paths,
        tool_patch_reproducibility="ordinary_inputs",
        tool_patch_requirement_changes=True,
    )
    return cast(GalaxyAppConfiguration, config)


def test_relative_tool_patch_paths_resolve_against_config_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config_dir = tmp_path / "config"
    write_collection(config_dir / "tool-patches", {}, name="site")
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)

    db = tool_patch_database_from_config(config_for(config_dir, ["tool-patches", "builtin"]))

    assert db is not None
    assert [c.root for c in db.collections] == [
        str((config_dir / "tool-patches").resolve()),
        os.path.realpath(BUILTIN_COLLECTION_DIR),
    ]
