"""`legacy2mcp init` recognises a Photoshop file or a folder of them."""

from __future__ import annotations

import pytest

pytest.importorskip("psd_tools")

from PIL import Image  # noqa: E402
from psd_tools import PSDImage  # noqa: E402

from legacy2mcp.adapters.psd.adapter import PsdAdapter  # noqa: E402
from legacy2mcp.adapters.psd.settings import PsdAdapterSettings  # noqa: E402
from legacy2mcp.cli import _psd_config  # noqa: E402
from legacy2mcp.detect import detect  # noqa: E402


def build(path, canvas=(60, 40)):
    psd = PSDImage.new("RGB", canvas)
    psd.create_pixel_layer(Image.new("RGB", canvas, (200, 200, 200)), name="Background")
    psd.save(path)
    return path


def test_detect_file(tmp_path):
    target = build(tmp_path / "a b [1].psd")
    assert detect(str(target)).kind == "psd"
    config, todos = _psd_config(str(target))
    assert config["adapters"][0]["type"] == "psd"
    assert config["adapters"][0]["config"]["root"] == str(tmp_path.resolve())
    assert "a b" in config["adapters"][0]["config"]["include"][0]
    assert todos


def test_detect_folder(tmp_path):
    build(tmp_path / "x.psd")
    assert detect(str(tmp_path)).kind == "psd"
    config, _ = _psd_config(str(tmp_path))
    assert config["adapters"][0]["config"]["include"] == [
        "**/*.[pP][sS][dD]",
        "**/*.[pP][sS][bB]",
    ]


def test_detect_uppercase_extension(tmp_path):
    build(tmp_path / "BANNER.PSD")
    assert detect(str(tmp_path)).kind == "psd"
    a = PsdAdapter("assets", PsdAdapterSettings(root=str(tmp_path)))
    assert [f["path"] for f in a.list_files()["files"]] == ["BANNER.PSD"]


def test_detect_by_magic_bytes_when_the_name_says_nothing(tmp_path):
    target = build(tmp_path / "banner.bin")
    assert detect(str(target)).kind == "psd"


def test_a_folder_with_source_code_stays_source(tmp_path):
    build(tmp_path / "manual.psd")
    (tmp_path / "main.py").write_text("print('hi')\n")
    assert detect(str(tmp_path)).kind == "local_path"


def test_a_folder_with_only_nested_psd_is_not_a_psd_folder(tmp_path):
    (tmp_path / "designs").mkdir()
    build(tmp_path / "designs" / "manual.psd")
    assert detect(str(tmp_path)).kind == "local_path"
