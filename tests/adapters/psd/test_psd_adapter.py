"""The psd adapter reads structure only: layer tree, text layers, file metadata.

The files the tests read are built here with psd-tools, so no binary fixture is
committed. A file with a text layer cannot be produced that way, so the engine
data mapping is tested against a stub layer that carries the same dict shape
psd-tools returns, and the real files cover everything else.
"""

from __future__ import annotations

import time
import tracemalloc

import pytest

psd_tools = pytest.importorskip("psd_tools")

from PIL import Image  # noqa: E402
from psd_tools import PSDImage  # noqa: E402
from psd_tools.api.layers import PixelLayer  # noqa: E402

from legacy2mcp.adapters.base import AdapterError  # noqa: E402
from legacy2mcp.adapters.psd.adapter import PsdAdapter, _layer_text  # noqa: E402
from legacy2mcp.adapters.psd.settings import PsdAdapterSettings  # noqa: E402

ENGINE = {
    "Text": "Banner says 2025",
    "StyleRun": {"RunArray": [{"StyleSheet": {"StyleSheetData": {"Font": 0, "FontSize": 24.0}}}]},
    "ResourceDict": {"FontSet": [{"Name": "ArialMT"}]},
}


def adapter(root, **kw):
    return PsdAdapter("assets", PsdAdapterSettings(root=str(root), **kw))


def build(path, canvas=(400, 300), extra_layer=True, group=True):
    """A small PSD: a background inside a group, and a banner on top."""
    psd = PSDImage.new("RGB", canvas)
    background = psd.create_pixel_layer(
        Image.new("RGB", canvas, (240, 240, 240)), name="Background"
    )
    if group:
        psd.create_group([background], name="Layout")
    if extra_layer:
        psd.create_pixel_layer(
            Image.new("RGB", (120, 60), (10, 120, 200)), name="Banner", top=20, left=30
        )
    psd.save(path)
    return path


class StubLayer:
    """Stands in for a psd-tools layer, which is all the text mapping needs."""

    def __init__(self, name, kind="type", text=None):
        self.name = name
        self.kind = kind
        self.text = text
        self.visible = True
        self.bbox = (0, 0, 10, 10)
        self.opacity = 255

    def is_group(self):
        return False


class StubPsd(list):
    width = 100
    height = 100


# -- tools -------------------------------------------------------------------


def test_tools_are_named_and_typed():
    tools = adapter("/tmp").discover_tools()
    assert [t.name for t in tools] == [
        "assets_list",
        "assets_layers",
        "assets_text",
        "assets_search_text",
    ]
    by_name = {t.name: t for t in tools}
    assert by_name["assets_layers"].input_schema["required"] == ["path"]
    assert by_name["assets_search_text"].input_schema["required"] == ["query"]
    for tool in tools:
        assert tool.input_schema["additionalProperties"] is False
        assert tool.metadata["side_effect"] == "read"


def test_no_tool_writes():
    assert all(t.metadata["side_effect"] == "read" for t in adapter("/tmp").discover_tools())


# -- listing -----------------------------------------------------------------


def test_list_reports_canvas_mode_and_layer_count(tmp_path):
    build(tmp_path / "campaign.psd")
    listed = adapter(tmp_path).list_files()
    assert listed["count"] == 1
    entry = listed["files"][0]
    assert entry["path"] == "campaign.psd"
    assert (entry["width"], entry["height"]) == (400, 300)
    assert entry["color_mode"] == "rgb"
    assert entry["depth"] == 8
    assert entry["layer_count"] == 3


def test_list_honours_path_prefix(tmp_path):
    build(tmp_path / "campaign.psd")
    build(tmp_path / "other.psd")
    listed = adapter(tmp_path).list_files("camp")
    assert [f["path"] for f in listed["files"]] == ["campaign.psd"]


def test_layers_returns_the_tree_with_groups_before_children(tmp_path):
    build(tmp_path / "campaign.psd")
    tree = adapter(tmp_path).list_layers("campaign.psd")
    assert tree["canvas"] == [400, 300]
    assert [(layer["name"], layer["kind"], layer["depth"]) for layer in tree["layers"]] == [
        ("Layout", "group", 0),
        ("Background", "pixel", 1),
        ("Banner", "pixel", 0),
    ]
    assert tree["layers"][2]["bounds"] == [30, 20, 150, 80]


def test_layer_cap_cuts_the_tree_and_says_so(tmp_path):
    build(tmp_path / "campaign.psd")
    tree = adapter(tmp_path, max_layers_per_call=2).list_layers("campaign.psd")
    assert len(tree["layers"]) == 2
    assert tree["truncated"] is True
    assert "max_layers_per_call" in tree["note"]


# -- no channel decompression ------------------------------------------------


def test_listing_layers_never_touches_pixel_data(tmp_path, monkeypatch):
    build(tmp_path / "campaign.psd")

    def refuse(*_args, **_kwargs):
        raise AssertionError("pixel data was decoded")

    monkeypatch.setattr(PixelLayer, "topil", refuse)
    monkeypatch.setattr(PixelLayer, "numpy", refuse)
    monkeypatch.setattr(PSDImage, "composite", refuse)

    a = adapter(tmp_path)
    assert a.list_layers("campaign.psd")["layer_count"] == 3
    assert a.list_files()["count"] == 1


def test_a_large_canvas_stays_fast_and_small(tmp_path):
    canvas = (2500, 2500)
    path = build(tmp_path / "big.psd", canvas=canvas)
    size = path.stat().st_size

    tracemalloc.start()
    started = time.monotonic()
    tree = adapter(tmp_path).list_layers("big.psd")
    elapsed = time.monotonic() - started
    peak = tracemalloc.get_traced_memory()[1]
    tracemalloc.stop()

    assert tree["canvas"] == list(canvas)
    # Reading the file costs about its own size. Decoding one 2500x2500 RGB
    # channel would cost another 18 MB, so a peak near the file size is the
    # evidence that nothing was decompressed.
    assert peak < 2 * size, (peak, size)
    assert elapsed < 2.0, elapsed


# -- text --------------------------------------------------------------------


def test_type_layer_mapping_reads_text_font_and_size():
    layer = StubLayer("Headline", text=ENGINE)
    assert _layer_text(layer) == {"text": "Banner says 2025", "font": "ArialMT", "font_size": 24.0}


def test_type_layer_without_engine_data_reports_nulls():
    assert _layer_text(StubLayer("Headline", text=None)) == {
        "text": None,
        "font": None,
        "font_size": None,
    }


def test_a_pixel_layer_is_not_text():
    assert _layer_text(StubLayer("Background", kind="pixel", text=None)) is None


def test_text_of_a_file_without_text_layers_says_so(tmp_path):
    build(tmp_path / "campaign.psd")
    result = adapter(tmp_path).text_layers("campaign.psd")
    assert result["text_layers"] == []
    assert "No text layers" in result["note"]


def test_text_byte_cap_cuts_and_says_so():
    layers = [StubLayer(f"Copy {i}", text={**ENGINE, "Text": "x" * 400}) for i in range(10)]
    a = adapter("/tmp", max_bytes_per_call=1000)
    result = a._text_of("campaign.psd", StubPsd(layers))
    assert result["truncated"] is True
    assert 0 < len(result["text_layers"]) < 10
    assert "max_bytes_per_call" in result["note"]


def test_search_finds_the_layer_and_its_snippet():
    layers = [
        StubLayer("Headline", text=ENGINE),
        StubLayer("Footer", text={**ENGINE, "Text": "Prices valid until 2026"}),
    ]
    a = adapter("/tmp")
    hits = a._matches("campaign.psd", StubPsd(layers), "2025")
    assert len(hits) == 1
    assert hits[0]["layer"] == "Headline"
    assert hits[0]["font"] == "ArialMT"
    assert "2025" in hits[0]["snippet"]


def test_blank_query_is_refused(tmp_path):
    build(tmp_path / "campaign.psd")
    with pytest.raises(AdapterError):
        adapter(tmp_path).search_text("   ")


# -- containment -------------------------------------------------------------


@pytest.mark.parametrize("name", ["../outside.psd", "/etc/passwd", "missing.psd"])
def test_a_path_outside_the_listing_is_refused(tmp_path, name):
    build(tmp_path / "campaign.psd")
    with pytest.raises(AdapterError):
        adapter(tmp_path).list_layers(name)


def test_a_symlink_out_of_root_is_not_listed(tmp_path):
    outside = tmp_path / "outside.psd"
    build(outside)
    root = tmp_path / "assets"
    root.mkdir()
    (root / "link.psd").symlink_to(outside)
    assert adapter(root).list_files()["count"] == 0


def test_a_file_over_the_size_cap_is_reported_not_raised_in_a_list(tmp_path):
    build(tmp_path / "campaign.psd")
    listed = adapter(tmp_path, max_file_bytes=100).list_files()
    assert listed["count"] == 1
    assert "byte cap" in listed["files"][0]["note"]


def test_a_file_over_the_size_cap_raises_on_a_direct_call(tmp_path):
    build(tmp_path / "campaign.psd")
    with pytest.raises(AdapterError):
        adapter(tmp_path, max_file_bytes=100).list_layers("campaign.psd")


def test_a_file_that_is_not_a_photoshop_file_reports_a_clean_error(tmp_path):
    (tmp_path / "broken.psd").write_bytes(b"not a photoshop file at all")
    with pytest.raises(AdapterError):
        adapter(tmp_path).list_layers("broken.psd")
