from __future__ import annotations

import re

import pytest

from legacy2mcp.discovery import odata_csdl
from legacy2mcp.discovery.odata_csdl import (
    ODataMetadataError,
    load_metadata_file,
    parse_metadata,
    safe_odata_param_name,
)

V2_METADATA = """<?xml version="1.0" encoding="utf-8"?>
<edmx:Edmx Version="1.0"
    xmlns:edmx="http://schemas.microsoft.com/ado/2007/06/edmx"
    xmlns:m="http://schemas.microsoft.com/ado/2007/08/dataservices/metadata">
  <edmx:DataServices m:DataServiceVersion="2.0">
    <Schema Namespace="SAP.Sales" xmlns="http://schemas.microsoft.com/ado/2008/09/edm">
      <EntityType Name="SalesOrder">
        <Key>
          <PropertyRef Name="SalesOrderID" />
        </Key>
        <Property Name="SalesOrderID" Type="Edm.String" Nullable="false" />
        <Property Name="ItemCount" Type="Edm.Int32" Nullable="true" />
        <Property Name="TotalAmount" Type="Edm.Decimal" Nullable="false" />
        <Property Name="Approved" Type="Edm.Boolean" Nullable="false" />
        <Property Name="Payload" Type="Edm.Binary" Nullable="true" />
      </EntityType>
      <EntityContainer Name="Container" m:IsDefaultEntityContainer="true">
        <EntitySet Name="SalesOrderSet" EntityType="SAP.Sales.SalesOrder" />
        <FunctionImport Name="GetOpenTotal" ReturnType="Edm.Decimal" m:HttpMethod="GET">
          <Parameter Name="CustomerID" Type="Edm.String" Nullable="false" />
        </FunctionImport>
        <FunctionImport Name="ApproveOrder" ReturnType="Edm.Boolean" m:HttpMethod="POST">
          <Parameter Name="SalesOrderID" Type="Edm.String" Nullable="false" />
        </FunctionImport>
        <FunctionImport Name="ImplicitWrite" ReturnType="Edm.Boolean" />
      </EntityContainer>
    </Schema>
  </edmx:DataServices>
</edmx:Edmx>
"""

V4_METADATA = """<?xml version="1.0" encoding="utf-8"?>
<edmx:Edmx Version="4.0" xmlns:edmx="http://docs.oasis-open.org/odata/ns/edmx">
  <edmx:DataServices>
    <Schema Namespace="Contoso.Catalog" Alias="Cat" xmlns="http://docs.oasis-open.org/odata/ns/edm">
      <EntityType Name="Product">
        <Key>
          <PropertyRef Name="ID" />
        </Key>
        <Property Name="ID" Type="Edm.Guid" Nullable="false" />
        <Property Name="Price" Type="Edm.Double" Nullable="true" />
        <Property Name="Tags" Type="Collection(Edm.String)" Nullable="true" />
      </EntityType>
      <Function Name="GetDiscount" IsBound="true">
        <Parameter Name="bindingParameter" Type="Cat.Product" />
        <Parameter Name="Quantity" Type="Edm.Int32" Nullable="false" />
        <ReturnType Type="Edm.Decimal" />
      </Function>
      <Action Name="Discontinue" IsBound="true">
        <Parameter Name="bindingParameter" Type="Cat.Product" />
      </Action>
      <EntityContainer Name="Default">
        <EntitySet Name="Products" EntityType="Cat.Product" />
        <ActionImport Name="PurgeCatalog" Action="Contoso.Catalog.Discontinue" />
      </EntityContainer>
    </Schema>
  </edmx:DataServices>
</edmx:Edmx>
"""


def test_parse_odata_v2_metadata():
    meta = parse_metadata(V2_METADATA, source_label="sap.xml")
    assert meta.version == "2.0"
    assert meta.edmx_version == "1.0"

    assert len(meta.entity_sets) == 1
    es = meta.entity_sets[0]
    assert es.name == "SalesOrderSet"
    assert es.entity_type is not None
    assert es.entity_type.keys == ("SalesOrderID",)

    props = {p.name: p for p in es.entity_type.properties}
    assert props["SalesOrderID"].json_type == "string"
    assert props["SalesOrderID"].nullable is False
    assert props["ItemCount"].json_type == "integer"
    assert props["TotalAmount"].json_type == "number"
    assert props["Approved"].json_type == "boolean"
    assert props["Payload"].json_type is None
    assert props["Payload"].needs_review is True

    assert [fn.name for fn in meta.functions] == ["GetOpenTotal"]
    fn = meta.functions[0]
    assert fn.http_method == "GET"
    assert fn.needs_review is True
    assert fn.parameters[0].name == "CustomerID"
    assert fn.parameters[0].json_type == "string"

    assert "ApproveOrder" in meta.skipped_actions
    assert "ImplicitWrite" in meta.skipped_actions


def test_parse_odata_v4_metadata_resolves_alias_and_skips_actions():
    meta = parse_metadata(V4_METADATA, source_label="v4.xml")
    assert meta.version == "4.0"
    assert meta.edmx_version == "4.0"

    assert len(meta.entity_sets) == 1
    es = meta.entity_sets[0]
    assert es.name == "Products"
    assert es.entity_type is not None
    assert es.entity_type.full_name == "Contoso.Catalog.Product"
    assert es.entity_type.keys == ("ID",)

    props = {p.name: p for p in es.entity_type.properties}
    assert props["Tags"].json_type is None
    assert props["Tags"].needs_review is True

    assert [fn.name for fn in meta.functions] == ["GetDiscount"]
    fn = meta.functions[0]
    assert fn.is_bound is True
    assert fn.binding_type == "Cat.Product"
    assert [p.name for p in fn.parameters] == ["Quantity"]

    assert meta.skipped_actions == ("Contoso.Catalog.Discontinue",)


def test_v4_unbound_functions_require_function_import_and_dedup_actions():
    xml = """<?xml version="1.0" encoding="utf-8"?>
    <edmx:Edmx Version="4.0" xmlns:edmx="http://docs.oasis-open.org/odata/ns/edmx">
      <edmx:DataServices>
        <Schema Namespace="Contoso.Catalog" Alias="Cat" xmlns="http://docs.oasis-open.org/odata/ns/edm">
          <Function Name="UnexposedHelper">
            <Parameter Name="Code" Type="Edm.String" />
            <ReturnType Type="Edm.String" />
          </Function>
          <Function Name="GetTopDiscount">
            <Parameter Name="Region" Type="Edm.String" Nullable="false" />
            <ReturnType Type="Edm.Decimal" />
          </Function>
          <Action Name="ResetCatalog" />
          <EntityContainer Name="Default">
            <FunctionImport Name="TopDiscount" Function="Cat.GetTopDiscount" />
            <FunctionImport Name="BrokenImport" Function="Cat.DoesNotExist" />
            <ActionImport Name="Reset" Action="Cat.ResetCatalog" />
            <ActionImport Name="OrphanActionImport" Action="Cat.ExternalAction" />
          </EntityContainer>
        </Schema>
      </edmx:DataServices>
    </edmx:Edmx>
    """
    meta = parse_metadata(xml)
    assert [fn.name for fn in meta.functions] == ["TopDiscount"]
    fn = meta.functions[0]
    assert fn.is_bound is False
    assert fn.binding_type is None
    assert [p.name for p in fn.parameters] == ["Region"]
    assert fn.return_type == "Edm.Decimal"
    assert any("BrokenImport" in note and "unresolved" in note for note in meta.notes)
    assert meta.skipped_actions == (
        "Contoso.Catalog.ResetCatalog",
        "Contoso.Catalog.ExternalAction",
    )


def test_unresolved_entity_type_and_missing_keys_add_notes():
    xml = """<?xml version="1.0" encoding="utf-8"?>
    <edmx:Edmx Version="4.0" xmlns:edmx="http://docs.oasis-open.org/odata/ns/edmx">
      <edmx:DataServices>
        <Schema Namespace="Demo" xmlns="http://docs.oasis-open.org/odata/ns/edm">
          <EntityType Name="Keyless">
            <Property Name="Name" Type="Edm.String" />
          </EntityType>
          <EntityContainer Name="C">
            <EntitySet Name="KeylessSet" EntityType="Demo.Keyless" />
            <EntitySet Name="BrokenSet" EntityType="Demo.Missing" />
          </EntityContainer>
        </Schema>
      </edmx:DataServices>
    </edmx:Edmx>
    """
    meta = parse_metadata(xml)
    assert any("no key properties" in note for note in meta.notes)
    assert any("unresolved EntityType" in note for note in meta.notes)


@pytest.mark.parametrize(
    "payload,match",
    [
        (b"<!DOCTYPE foo []>" + V4_METADATA.encode(), "DTD or ENTITY"),
        (b'<!ENTITY xxe "boom">' + V4_METADATA.encode(), "DTD or ENTITY"),
        (V4_METADATA.encode() + b"\x00", "NUL bytes"),
        (b"<notxml", "not well-formed XML"),
        (b"<OtherRoot />", "Edmx root element"),
        (
            b'<edmx:Edmx Version="4.0" xmlns:edmx="http://docs.oasis-open.org/odata/ns/edmx">'
            b"<edmx:DataServices /></edmx:Edmx>",
            "no DataServices/Schema",
        ),
    ],
)
def test_rejects_unsafe_or_invalid_metadata(payload, match):
    with pytest.raises(ODataMetadataError, match=match):
        parse_metadata(payload, source_label="bad.xml")


def test_rejects_oversized_metadata_in_memory_and_file(tmp_path, monkeypatch):
    monkeypatch.setattr(odata_csdl, "MAX_METADATA_BYTES", 32)
    with pytest.raises(ODataMetadataError, match="exceeds 32 bytes"):
        parse_metadata(V4_METADATA, source_label="huge.xml")

    path = tmp_path / "metadata.xml"
    path.write_text(V4_METADATA, encoding="utf-8")
    with pytest.raises(ODataMetadataError, match="exceeds 32 bytes"):
        load_metadata_file(str(path))


def test_load_metadata_file_reads_valid_and_reports_missing(tmp_path):
    path = tmp_path / "metadata.xml"
    path.write_text(V2_METADATA, encoding="utf-8")
    meta = load_metadata_file(str(path))
    assert meta.version == "2.0"

    with pytest.raises(ODataMetadataError, match="Could not read OData metadata file"):
        load_metadata_file(str(tmp_path / "missing.xml"))


def test_safe_odata_param_name_sanitizes_and_deduplicates():
    used: set[str] = set()
    assert safe_odata_param_name("$top", used) == "top"
    assert safe_odata_param_name("top", used) == "top_2"
    assert safe_odata_param_name("$$$", used) == "param"
    long_name = safe_odata_param_name("a" * 100, used)
    assert len(long_name) == 64
    assert re.fullmatch(r"^[A-Za-z0-9_.-]{1,64}$", long_name)
    colliding = safe_odata_param_name("a" * 100, used)
    assert len(colliding) == 64
    assert colliding != long_name
