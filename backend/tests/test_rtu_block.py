from __future__ import annotations

import io
import zipfile

import httpx
import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from lxml import etree

from app.core.block_contract import GroupSettingsSpec, SettingFieldSpec
from app.main import create_app
from tests.conftest import bypass_auth_for_test
from blocks.rtu.client import (
    ALLOWED_READ_ONLY_OPERATIONS,
    FORBIDDEN_MUTATING_OPERATIONS,
    RTU_ARGS_NAMESPACE,
    RTU_AUTH_NAMESPACE,
    RtuConfigError,
    RtuMttSoapClient,
    RtuReadOnlyViolation,
    RtuSoapFaultError,
    agg_filter,
    assert_read_only_operation,
    check_rtu_mtt_connection,
    cond_filter,
    normalize_rowset,
    normalize_rtu_wsdl_url,
    parse_rtu_config,
    pinned_rtu_service_url,
    validate_rtu_url_target,
)
from blocks.rtu.equipment_collector import (
    resolve_group_list,
    resolve_rtu_table_id,
    transform_equipment_row,
    transform_incoming_group_row,
)
from blocks.rtu.registrations_collector import (
    STATE_REGISTERED,
    STATE_UNREGISTERED,
    build_registration_records,
    extract_ip_host,
    normalize_stable_state,
    resolve_rtu_registration_tables,
)

SYNTHETIC_URL_GROUP_ID = "test_rtu_url_validation"

MOCK_RTU_WSDL_V2 = b"""<?xml version="1.0" encoding="UTF-8"?>
<definitions name="RtuApiV2"
    targetNamespace="urn:rtu_api_v2"
    xmlns:tns="urn:rtu_api_v2"
    xmlns:soap="http://schemas.xmlsoap.org/wsdl/soap/"
    xmlns:xsd="http://www.w3.org/2001/XMLSchema"
    xmlns="http://schemas.xmlsoap.org/wsdl/">
  <types>
    <xsd:schema targetNamespace="urn:rtu_api_v2">
      <xsd:complexType name="string_list">
        <xsd:sequence>
          <xsd:element name="item" type="xsd:string" minOccurs="0" maxOccurs="unbounded"/>
        </xsd:sequence>
      </xsd:complexType>
      <xsd:complexType name="object_descriptor">
        <xsd:sequence>
          <xsd:element name="object_id" type="xsd:string" minOccurs="0"/>
          <xsd:element name="title" type="xsd:string" minOccurs="0"/>
          <xsd:element name="path" type="xsd:string" minOccurs="0"/>
          <xsd:element name="type" type="xsd:string" minOccurs="0"/>
          <xsd:element name="parent_id" type="xsd:string" minOccurs="0"/>
        </xsd:sequence>
      </xsd:complexType>
      <xsd:complexType name="object_list">
        <xsd:sequence>
          <xsd:element name="item" type="tns:object_descriptor" minOccurs="0" maxOccurs="unbounded"/>
        </xsd:sequence>
      </xsd:complexType>
      <xsd:complexType name="column_descriptor">
        <xsd:sequence>
          <xsd:element name="name" type="xsd:string" minOccurs="0"/>
          <xsd:element name="title" type="xsd:string" minOccurs="0"/>
          <xsd:element name="type" type="xsd:string" minOccurs="0"/>
          <xsd:element name="have_lookup" type="xsd:int" minOccurs="0"/>
        </xsd:sequence>
      </xsd:complexType>
      <xsd:complexType name="column_descriptor_list">
        <xsd:sequence>
          <xsd:element name="item" type="tns:column_descriptor" minOccurs="0" maxOccurs="unbounded"/>
        </xsd:sequence>
      </xsd:complexType>
      <xsd:complexType name="table_descriptor">
        <xsd:sequence>
          <xsd:element name="object_id" type="xsd:string" minOccurs="0"/>
          <xsd:element name="title" type="xsd:string" minOccurs="0"/>
          <xsd:element name="path" type="xsd:string" minOccurs="0"/>
          <xsd:element name="type" type="xsd:string" minOccurs="0"/>
          <xsd:element name="action" type="xsd:int" minOccurs="0"/>
          <xsd:element name="columns" type="tns:column_descriptor_list" minOccurs="0"/>
        </xsd:sequence>
      </xsd:complexType>
      <xsd:complexType name="lookup_item">
        <xsd:sequence>
          <xsd:element name="key" type="xsd:string" minOccurs="0"/>
          <xsd:element name="value" type="xsd:string" minOccurs="0"/>
        </xsd:sequence>
      </xsd:complexType>
      <xsd:complexType name="available_values">
        <xsd:sequence>
          <xsd:element name="item" type="tns:lookup_item" minOccurs="0" maxOccurs="unbounded"/>
        </xsd:sequence>
      </xsd:complexType>
      <xsd:complexType name="row_item">
        <xsd:sequence>
          <xsd:element name="name" type="xsd:string" minOccurs="0"/>
          <xsd:element name="value" type="xsd:string" minOccurs="0"/>
        </xsd:sequence>
      </xsd:complexType>
      <xsd:complexType name="row">
        <xsd:sequence>
          <xsd:element name="item" type="tns:row_item" minOccurs="0" maxOccurs="unbounded"/>
        </xsd:sequence>
      </xsd:complexType>
      <xsd:complexType name="rowset">
        <xsd:sequence>
          <xsd:element name="item" type="tns:row" minOccurs="0" maxOccurs="unbounded"/>
        </xsd:sequence>
      </xsd:complexType>
    </xsd:schema>
  </types>

  <message name="getObjectIdRequest">
    <part name="p_title" type="xsd:string"/>
    <part name="p_path" type="xsd:string"/>
    <part name="p_type" type="xsd:string"/>
    <part name="p_parent_id" type="xsd:string"/>
  </message>
  <message name="getObjectIdResponse">
    <part name="return" type="xsd:string"/>
  </message>

  <message name="getObjectsRequest">
    <part name="p_types" type="xsd:anyType"/>
    <part name="p_parent_id" type="xsd:string"/>
  </message>
  <message name="getObjectsResponse">
    <part name="return" type="tns:object_list"/>
  </message>

  <message name="describeTableRequest">
    <part name="p_object_id" type="xsd:string"/>
  </message>
  <message name="describeTableResponse">
    <part name="return" type="tns:table_descriptor"/>
  </message>

  <message name="getLookupRequest">
    <part name="p_object_id" type="xsd:string"/>
    <part name="p_column_nm" type="xsd:string"/>
  </message>
  <message name="getLookupResponse">
    <part name="return" type="tns:available_values"/>
  </message>

  <message name="countRowsetRequest">
    <part name="p_table_hi" type="xsd:string"/>
    <part name="p_filter" type="xsd:anyType"/>
  </message>
  <message name="countRowsetResponse">
    <part name="return" type="xsd:int"/>
  </message>

  <message name="selectRowsetRequest">
    <part name="p_table_hi" type="xsd:string"/>
    <part name="p_filter" type="xsd:anyType"/>
    <part name="p_sort" type="xsd:anyType"/>
    <part name="p_limit" type="xsd:int"/>
    <part name="p_offset" type="xsd:int"/>
    <part name="p_columns" type="xsd:anyType"/>
  </message>
  <message name="selectRowsetResponse">
    <part name="return" type="tns:rowset"/>
  </message>

  <message name="deleteRowsetRequest">
    <part name="p_table_hi" type="xsd:string"/>
  </message>
  <message name="deleteRowsetResponse">
    <part name="return" type="xsd:string"/>
  </message>

  <portType name="RtuPortType">
    <operation name="getObjectId">
      <input message="tns:getObjectIdRequest"/>
      <output message="tns:getObjectIdResponse"/>
    </operation>
    <operation name="getObjects">
      <input message="tns:getObjectsRequest"/>
      <output message="tns:getObjectsResponse"/>
    </operation>
    <operation name="describeTable">
      <input message="tns:describeTableRequest"/>
      <output message="tns:describeTableResponse"/>
    </operation>
    <operation name="getLookup">
      <input message="tns:getLookupRequest"/>
      <output message="tns:getLookupResponse"/>
    </operation>
    <operation name="countRowset">
      <input message="tns:countRowsetRequest"/>
      <output message="tns:countRowsetResponse"/>
    </operation>
    <operation name="selectRowset">
      <input message="tns:selectRowsetRequest"/>
      <output message="tns:selectRowsetResponse"/>
    </operation>
    <operation name="deleteRowset">
      <input message="tns:deleteRowsetRequest"/>
      <output message="tns:deleteRowsetResponse"/>
    </operation>
  </portType>

  <binding name="RtuBinding" type="tns:RtuPortType">
    <soap:binding style="rpc" transport="http://schemas.xmlsoap.org/soap/http"/>
    <operation name="getObjectId">
      <soap:operation soapAction="urn:rtu_api_v2#getObjectId"/>
      <input><soap:body use="literal" namespace="urn:rtu_api_v2"/></input>
      <output><soap:body use="literal" namespace="urn:rtu_api_v2"/></output>
    </operation>
    <operation name="getObjects">
      <soap:operation soapAction="urn:rtu_api_v2#getObjects"/>
      <input><soap:body use="literal" namespace="urn:rtu_api_v2"/></input>
      <output><soap:body use="literal" namespace="urn:rtu_api_v2"/></output>
    </operation>
    <operation name="describeTable">
      <soap:operation soapAction="urn:rtu_api_v2#describeTable"/>
      <input><soap:body use="literal" namespace="urn:rtu_api_v2"/></input>
      <output><soap:body use="literal" namespace="urn:rtu_api_v2"/></output>
    </operation>
    <operation name="getLookup">
      <soap:operation soapAction="urn:rtu_api_v2#getLookup"/>
      <input><soap:body use="literal" namespace="urn:rtu_api_v2"/></input>
      <output><soap:body use="literal" namespace="urn:rtu_api_v2"/></output>
    </operation>
    <operation name="countRowset">
      <soap:operation soapAction="urn:rtu_api_v2#countRowset"/>
      <input><soap:body use="literal" namespace="urn:rtu_api_v2"/></input>
      <output><soap:body use="literal" namespace="urn:rtu_api_v2"/></output>
    </operation>
    <operation name="selectRowset">
      <soap:operation soapAction="urn:rtu_api_v2#selectRowset"/>
      <input><soap:body use="literal" namespace="urn:rtu_api_v2"/></input>
      <output><soap:body use="literal" namespace="urn:rtu_api_v2"/></output>
    </operation>
    <operation name="deleteRowset">
      <soap:operation soapAction="urn:rtu_api_v2#deleteRowset"/>
      <input><soap:body use="literal" namespace="urn:rtu_api_v2"/></input>
      <output><soap:body use="literal" namespace="urn:rtu_api_v2"/></output>
    </operation>
  </binding>

  <service name="RtuService">
    <port name="RtuPort" binding="tns:RtuBinding">
      <soap:address location="https://rtu.local:8445/service/"/>
    </port>
  </service>
</definitions>
"""


def _soap_envelope(body_xml: str) -> bytes:
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<SOAP-ENV:Envelope xmlns:SOAP-ENV="http://schemas.xmlsoap.org/soap/envelope/" '
        'xmlns:ns1="urn:rtu_api_v2">'
        f"<SOAP-ENV:Body>{body_xml}</SOAP-ENV:Body>"
        "</SOAP-ENV:Envelope>"
    ).encode("utf-8")


@pytest_asyncio.fixture
async def rtu_api_client():
    app = create_app(discover_blocks=True)
    bypass_auth_for_test(app)
    async with app.router.lifespan_context(app):
        app.state.registry.register_group_settings(
            GroupSettingsSpec(
                group_id=SYNTHETIC_URL_GROUP_ID,
                group_title="Тест URL",
                fields=(
                    SettingFieldSpec(
                        key="endpoint_url",
                        label="URL",
                        type="url",
                    ),
                ),
            )
        )
        pool = app.state.db.require_pool()
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            try:
                yield client
            finally:
                async with pool.acquire() as conn:
                    await conn.execute(
                        "DELETE FROM core.block_group_settings WHERE group_id = $1",
                        SYNTHETIC_URL_GROUP_ID,
                    )


@pytest.mark.asyncio
async def test_rtu_group_listed_in_catalog_and_exposes_mtt_22_settings(
    rtu_api_client: AsyncClient,
) -> None:
    blocks_res = await rtu_api_client.get("/api/blocks")
    assert blocks_res.status_code == 200
    body = blocks_res.json()
    groups = body["groups"]
    group_ids = [g["id"] for g in groups]
    assert group_ids[:8] == [
        "management",
        "rtu",
        "rtu_cdr",
        "smg_cdr",
        "itoolabs",
        "numbering",
        "directories",
        "variables",
    ]

    rtu_group = next(g for g in groups if g["id"] == "rtu")
    assert rtu_group["title"] == "Софтсвитч РТУ"

    settings_res = await rtu_api_client.get("/api/block-groups/rtu/settings")
    assert settings_res.status_code == 200
    sbody = settings_res.json()
    assert sbody["group_id"] == "rtu"
    assert sbody["group_title"] == "Софтсвитч РТУ"
    assert "RTU MTT 2.2" in sbody["description"]

    by_key = {f["key"]: f for f in sbody["fields"]}
    assert set(by_key.keys()).issuperset(
        {
            "rtu_api_url",
            "rtu_api_login",
            "rtu_api_password",
            "rtu_verify_ssl",
        }
    )
    assert "rtu_api_domain" not in by_key
    assert "rtu_api_token" not in by_key
    assert by_key["rtu_api_url"]["type"] == "url"
    assert by_key["rtu_api_login"]["secret"] is False
    assert by_key["rtu_api_password"]["secret"] is True
    assert by_key["rtu_api_password"]["value"] == ""
    assert by_key["rtu_verify_ssl"]["type"] == "boolean"
    assert by_key["rtu_verify_ssl"]["default"] is True
    assert [ct["id"] for ct in sbody["connection_tests"]] == ["rtu_soap_v2"]


@pytest.mark.asyncio
async def test_url_setting_validation_accepts_http_https_and_rejects_invalid(
    rtu_api_client: AsyncClient,
) -> None:
    bad_scheme = await rtu_api_client.put(
        f"/api/block-groups/{SYNTHETIC_URL_GROUP_ID}/settings",
        json={"values": {"endpoint_url": "ftp://rtu.local:8445"}},
    )
    assert bad_scheme.status_code == 400

    bad_plain = await rtu_api_client.put(
        f"/api/block-groups/{SYNTHETIC_URL_GROUP_ID}/settings",
        json={"values": {"endpoint_url": "rtu.local:8445"}},
    )
    assert bad_plain.status_code == 400

    ok_res = await rtu_api_client.put(
        f"/api/block-groups/{SYNTHETIC_URL_GROUP_ID}/settings",
        json={"values": {"endpoint_url": "https://rtu.example.local:8445"}},
    )
    assert ok_res.status_code == 200
    assert ok_res.json()["fields"][0]["value"] == "https://rtu.example.local:8445"


def test_wsdl_url_normalization_and_config_validation() -> None:
    assert (
        normalize_rtu_wsdl_url("https://rtu.local:8445")
        == "https://rtu.local:8445/service/?wsdl_v2"
    )
    assert (
        normalize_rtu_wsdl_url("https://rtu.local:8445/")
        == "https://rtu.local:8445/service/?wsdl_v2"
    )
    assert (
        normalize_rtu_wsdl_url("https://rtu.local:8445/service")
        == "https://rtu.local:8445/service/?wsdl_v2"
    )
    assert (
        normalize_rtu_wsdl_url("https://rtu.local:8445/service/?wsdl_v2")
        == "https://rtu.local:8445/service/?wsdl_v2"
    )

    # Deprecated SOAP API v.1 (?wsdl) must be rejected
    with pytest.raises(RtuConfigError):
        normalize_rtu_wsdl_url("https://rtu.local:8445/service/?wsdl")

    with pytest.raises(RtuConfigError):
        parse_rtu_config({})

    with pytest.raises(RtuConfigError):
        parse_rtu_config({"rtu_api_url": "https://rtu.local:8445", "rtu_api_login": "admin"})

    cfg = parse_rtu_config(
        {
            "rtu_api_url": "https://rtu.local:8445/",
            "rtu_api_login": "ro_user",
            "rtu_api_password": "top-secret-password",
            "rtu_verify_ssl": "false",
        }
    )
    assert cfg.api_url == "https://rtu.local:8445"
    assert cfg.wsdl_url == "https://rtu.local:8445/service/?wsdl_v2"
    assert cfg.verify_ssl is False
    assert "top-secret-password" not in repr(cfg)


def test_read_only_operation_allowlist_and_filter_builders() -> None:
    for op in ALLOWED_READ_ONLY_OPERATIONS:
        assert assert_read_only_operation(op) == op

    for forbidden in FORBIDDEN_MUTATING_OPERATIONS:
        with pytest.raises(RtuReadOnlyViolation):
            assert_read_only_operation(forbidden)
        with pytest.raises(RtuReadOnlyViolation):
            assert_read_only_operation(forbidden.upper())

    for unknown in ("", "getTableByTitle", "describeColumns", "execSql"):
        with pytest.raises(RtuReadOnlyViolation):
            assert_read_only_operation(unknown)

    f = agg_filter("and", [cond_filter("status", "=", "active"), cond_filter("name", "like", "msk%")])
    assert f["type"] == "agg"
    assert f["operator"] == "and"
    assert len(f["childs"]) == 2

    with pytest.raises(ValueError):
        cond_filter("id", "drop", "1")
    with pytest.raises(ValueError):
        agg_filter("xor", [cond_filter("id", "=", "1")])


def test_normalize_rowset_handles_single_item_collapse() -> None:
    assert normalize_rowset(None) == []
    assert normalize_rowset({"item": None}) == []
    # Single row, single column collapsed into dicts instead of lists (API docs p. 57)
    assert normalize_rowset({"item": {"item": {"name": "id", "value": "42"}}}) == [{"id": "42"}]
    assert normalize_rowset({"name": "id", "value": "42"}) == [{"id": "42"}]


@pytest.mark.asyncio
async def test_rtu_soap_client_read_only_operations_headers_and_guard() -> None:
    captured_posts: list[tuple[str, bytes]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and str(request.url) == "https://rtu.local:8445/service/?wsdl_v2":
            return httpx.Response(200, content=MOCK_RTU_WSDL_V2, headers={"Content-Type": "text/xml"})

        assert request.method == "POST"
        soap_action = request.headers.get("SOAPAction", "").strip('"')
        body_bytes = request.content
        captured_posts.append((soap_action, body_bytes))

        # Verify auth SOAP headers on every outgoing call
        env = etree.fromstring(body_bytes)
        header = env.find("{http://schemas.xmlsoap.org/soap/envelope/}Header")
        assert header is not None
        login_el = header.find(f"{{{RTU_AUTH_NAMESPACE}}}Login")
        pass_el = header.find(f"{{{RTU_AUTH_NAMESPACE}}}Password")
        assert login_el is not None and login_el.text == "ro_admin"
        assert pass_el is not None and pass_el.text == "ro_secret"

        if soap_action.endswith("#getObjectId"):
            return httpx.Response(
                200,
                content=_soap_envelope(
                    "<ns1:getObjectIdResponse><return>02.2201.01</return></ns1:getObjectIdResponse>"
                ),
                headers={"Content-Type": "text/xml"},
            )

        if soap_action.endswith("#getObjects"):
            return httpx.Response(
                200,
                content=_soap_envelope(
                    "<ns1:getObjectsResponse><return>"
                    "<item><object_id>02.2201.01</object_id><title>Оборудование</title>"
                    "<path>Оборудование</path><type>table</type></item>"
                    "</return></ns1:getObjectsResponse>"
                ),
                headers={"Content-Type": "text/xml"},
            )

        if soap_action.endswith("#describeTable"):
            return httpx.Response(
                200,
                content=_soap_envelope(
                    "<ns1:describeTableResponse><return>"
                    "<object_id>02.2201.01</object_id><title>Оборудование</title><action>1</action>"
                    "<columns><item><name>id</name><title>ID</title><type>integer</type><have_lookup>0</have_lookup></item>"
                    "<item><name>vendor</name><title>Вендор</title><type>string</type><have_lookup>1</have_lookup></item></columns>"
                    "</return></ns1:describeTableResponse>"
                ),
                headers={"Content-Type": "text/xml"},
            )

        if soap_action.endswith("#getLookup"):
            return httpx.Response(
                200,
                content=_soap_envelope(
                    "<ns1:getLookupResponse><return>"
                    "<item><key>1</key><value>Satel</value></item>"
                    "<item><key>2</key><value>Cisco</value></item>"
                    "</return></ns1:getLookupResponse>"
                ),
                headers={"Content-Type": "text/xml"},
            )

        if soap_action.endswith("#countRowset"):
            # Verify optional args:node header was attached when requested
            node_el = header.find(f"{{{RTU_ARGS_NAMESPACE}}}node")
            assert node_el is not None and node_el.text == "scripting-2"
            return httpx.Response(
                200,
                content=_soap_envelope(
                    "<ns1:countRowsetResponse><return>3</return></ns1:countRowsetResponse>"
                ),
                headers={"Content-Type": "text/xml"},
            )

        if soap_action.endswith("#selectRowset"):
            body = env.find("{http://schemas.xmlsoap.org/soap/envelope/}Body")
            req_el = body[0]
            hi = req_el.findtext("p_table_hi")
            if hi == "99.9999.99":
                return httpx.Response(
                    500,
                    content=_soap_envelope(
                        "<SOAP-ENV:Fault><faultcode>SOAP-ENV:Server</faultcode>"
                        "<faultstring>Invalid object_id</faultstring></SOAP-ENV:Fault>"
                    ),
                    headers={"Content-Type": "text/xml"},
                )

            offset = int(req_el.findtext("p_offset") or "0")
            limit = int(req_el.findtext("p_limit") or "0")
            assert limit > 0
            if offset == 0:
                rows_xml = (
                    "<item><item><name>id</name><value>1</value></item><item><name>name</name><value>gw-1</value></item></item>"
                    "<item><item><name>id</name><value>2</value></item><item><name>name</name><value>gw-2</value></item></item>"
                )
            elif offset == 2:
                rows_xml = (
                    "<item><item><name>id</name><value>3</value></item><item><name>name</name><value>gw-3</value></item></item>"
                )
            else:
                rows_xml = ""
            return httpx.Response(
                200,
                content=_soap_envelope(
                    f"<ns1:selectRowsetResponse><return>{rows_xml}</return></ns1:selectRowsetResponse>"
                ),
                headers={"Content-Type": "text/xml"},
            )

        raise AssertionError(f"Unexpected SOAP request: {soap_action}")

    cfg = parse_rtu_config(
        {
            "rtu_api_url": "https://rtu.local:8445",
            "rtu_api_login": "ro_admin",
            "rtu_api_password": "ro_secret",
            "rtu_verify_ssl": "true",
        }
    )

    async with RtuMttSoapClient(cfg, transport=httpx.MockTransport(handler)) as client:
        # 1. getObjectId + cache
        obj_id_1 = await client.get_object_id("Оборудование", path="Оборудование")
        obj_id_2 = await client.get_object_id("Оборудование", path="Оборудование")
        assert obj_id_1 == "02.2201.01"
        assert obj_id_2 == "02.2201.01"
        assert sum(1 for action, _ in captured_posts if action.endswith("#getObjectId")) == 1

        # 2. getObjects / describeTable / getLookup / countRowset(node=...)
        objects = await client.get_objects()
        assert len(objects) == 1 and objects[0]["object_id"] == "02.2201.01"

        table_desc = await client.describe_table("02.2201.01")
        assert table_desc["action"] == 1
        assert [c["name"] for c in table_desc["columns"]] == ["id", "vendor"]

        lookup_map = await client.get_lookup_map("02.2201.01", "vendor")
        assert lookup_map == {"1": "Satel", "2": "Cisco"}

        total = await client.count_rowset("02.2201.01", node="scripting-2")
        assert total == 3

        # 3. Pagination rules (p_offset cannot be set without p_limit; p_limit alone defaults offset=0)
        with pytest.raises(ValueError):
            await client.select_rowset("02.2201.01", offset=10)

        page1 = await client.select_rowset("02.2201.01", limit=2)
        assert page1 == [{"id": "1", "name": "gw-1"}, {"id": "2", "name": "gw-2"}]

        all_rows = [row async for row in client.iter_rowset("02.2201.01", page_size=2)]
        assert all_rows == [
            {"id": "1", "name": "gw-1"},
            {"id": "2", "name": "gw-2"},
            {"id": "3", "name": "gw-3"},
        ]

        # 4. SOAP Fault -> RtuSoapFaultError
        with pytest.raises(RtuSoapFaultError) as exc_info:
            await client.select_rowset("99.9999.99", limit=1)
        assert "Invalid object_id" in str(exc_info.value)

        # 5. Mutating SOAP operation blocked at both API layer and zeep XML egress plugin layer
        posts_before = len(captured_posts)
        with pytest.raises(RtuReadOnlyViolation):
            await client.call_read_only("deleteRowset", "02.2201.01")
        with pytest.raises(RtuReadOnlyViolation):
            await client._require_soap().service.deleteRowset("02.2201.01")
        assert len(captured_posts) == posts_before


@pytest.mark.asyncio
async def test_rtu_mtt_connection_probe_success_and_auth_fault() -> None:
    # Missing credentials / deprecated v1 URL fail cleanly without network calls
    missing = await check_rtu_mtt_connection({})
    assert missing.ok is False

    deprecated = await check_rtu_mtt_connection(
        {
            "rtu_api_url": "https://rtu.local:8445/service/?wsdl",
            "rtu_api_login": "admin",
            "rtu_api_password": "secret",
        }
    )
    assert deprecated.ok is False
    assert "v.1" in deprecated.message

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and str(request.url) == "https://rtu.local:8445/service/?wsdl_v2":
            return httpx.Response(200, content=MOCK_RTU_WSDL_V2, headers={"Content-Type": "text/xml"})
        env = etree.fromstring(request.content)
        header = env.find("{http://schemas.xmlsoap.org/soap/envelope/}Header")
        pass_el = header.find(f"{{{RTU_AUTH_NAMESPACE}}}Password") if header is not None else None
        if pass_el is None or pass_el.text != "good-secret":
            return httpx.Response(
                500,
                content=_soap_envelope(
                    "<SOAP-ENV:Fault><faultcode>SOAP-ENV:Client</faultcode>"
                    "<faultstring>Authentication failed</faultstring></SOAP-ENV:Fault>"
                ),
                headers={"Content-Type": "text/xml"},
            )
        return httpx.Response(
            200,
            content=_soap_envelope(
                "<ns1:getObjectsResponse><return>"
                "<item><object_id>02.2201.01</object_id><title>Оборудование</title><type>table</type></item>"
                "<item><object_id>02.2202.21</object_id><title>Объекты набора</title><type>table</type></item>"
                "</return></ns1:getObjectsResponse>"
            ),
            headers={"Content-Type": "text/xml"},
        )

    bad_auth = await check_rtu_mtt_connection(
        {
            "rtu_api_url": "https://rtu.local:8445",
            "rtu_api_login": "ro_user",
            "rtu_api_password": "wrong-password",
        },
        transport=httpx.MockTransport(handler),
    )
    assert bad_auth.ok is False
    assert "Authentication failed" in bad_auth.message
    assert "wrong-password" not in bad_auth.message

    ok_res = await check_rtu_mtt_connection(
        {
            "rtu_api_url": "https://rtu.local:8445",
            "rtu_api_login": "ro_user",
            "rtu_api_password": "good-secret",
        },
        transport=httpx.MockTransport(handler),
    )
    assert ok_res.ok is True
    assert ok_res.details["objects_count"] == 2
    assert "2" in ok_res.message


def test_rtu_equipment_transform_and_resolution_rules() -> None:
    objs = [
        {"object_id": "02.2201.01", "type": "table", "path": "Оборудование;Оборудование", "title": "Оборудование"},
        {"object_id": "02.2616.01", "type": "table", "path": "Оборудование;Входящие группы", "title": "Входящие группы"},
    ]
    assert (
        resolve_rtu_table_id(
            objs,
            preferred_paths=("Оборудование;Оборудование",),
            preferred_titles=("Оборудование",),
            label="Оборудование",
        )
        == "02.2201.01"
    )
    assert (
        resolve_rtu_table_id(
            objs,
            preferred_paths=("Оборудование;Входящие группы",),
            preferred_titles=("Входящие группы",),
            label="Входящие группы",
        )
        == "02.2616.01"
    )

    grp_map = {"1": "TrunkGroup_A", "3": "TrunkGroup_B"}
    assert resolve_group_list("3", grp_map) == "TrunkGroup_B"
    assert resolve_group_list("1;3", grp_map) == "TrunkGroup_A; TrunkGroup_B"
    assert resolve_group_list("", grp_map) is None

    grp_rec = transform_incoming_group_row(
        {
            "routing_group_id": "3",
            "routing_group_name": "TrunkGroup_B",
            "routing_group_description": "Тестовый регион Б",
            "rg_ignore_own_routes": "0",
        }
    )
    assert grp_rec == (3, "TrunkGroup_B", "Тестовый регион Б", False)

    type_lk = {"1": "Шлюз", "6": "Оконечное оборудование"}
    proto_lk = {"1": "SIP", "4": "SIP-T/I"}

    # Registered terminal: static src/dst IP/port/zone cleared; reg_* fields kept
    reg_rec = transform_equipment_row(
        {
            "gateway_id": "101",
            "enable": "1",
            "gateway_name": "ClientTrunk_01",
            "description": "ООО Тест-1",
            "equipment_type": "6",
            "endpoint_number": "73830000011",
            "src_enable": "1",
            "dst_enable": "1",
            "protocol": "1",
            "reg_type": "1",
            "reg_zone": "external",
            "src_zone": "external",
            "src_group_list": "3",
            "dst_zone": "external",
            "dst_capacity": "2",
            "reg_login": "73830000011",
            "reg_password": "pass",
            "ipv4_reg_address_list": "192.0.2.14",
        },
        type_lookup=type_lk,
        protocol_lookup=proto_lk,
        group_lookup=grp_map,
    )
    assert reg_rec is not None
    assert reg_rec[11] is True  # reg_enable
    assert reg_rec[12] == "external"  # reg_zone
    assert reg_rec[13] is None  # src_address_list
    assert reg_rec[15] is None  # src_zone cleared for registered terminal
    assert reg_rec[17] == "TrunkGroup_B"
    assert reg_rec[20] is None  # dst_zone cleared for registered terminal
    assert reg_rec[21] == 2  # dst_capacity
    assert reg_rec[22] == "73830000011"
    assert reg_rec[24] == "192.0.2.14"

    # Unregistered terminal: reg_* cleared; static src/dst kept
    noreg_rec = transform_equipment_row(
        {
            "gateway_id": "102",
            "enable": "1",
            "gateway_name": "ClientTrunk_02",
            "description": "ООО Тест-2",
            "equipment_type": "6",
            "endpoint_number": "73830000080",
            "src_enable": "1",
            "dst_enable": "1",
            "protocol": "1",
            "reg_type": "0",
            "reg_zone": "external",
            "ipv4_src_address_list": "198.51.100.20",
            "src_port": "5060",
            "src_zone": "external",
            "src_group_list": "3",
            "ipv4_dst_address": "198.51.100.20",
            "dst_port_sip": "5060",
            "dst_zone": "external",
            "dst_capacity": "16",
        },
        type_lookup=type_lk,
        protocol_lookup=proto_lk,
        group_lookup=grp_map,
    )
    assert noreg_rec is not None
    assert noreg_rec[11] is False
    assert noreg_rec[12] is None  # reg_zone cleared
    assert noreg_rec[13] == "198.51.100.20"
    assert noreg_rec[14] == 5060
    assert noreg_rec[18] == "198.51.100.20"
    assert noreg_rec[19] == 5060
    assert noreg_rec[21] == 16

    # Gateway without origination: src_* cleared, protocol resolved to SIP-T/I
    gw_rec = transform_equipment_row(
        {
            "gateway_id": "103",
            "enable": "1",
            "gateway_name": "Carrier_GW_01",
            "description": "Операторский шлюз 1",
            "equipment_type": "1",
            "src_enable": "0",
            "dst_enable": "1",
            "protocol": "4",
            "reg_type": "0",
            "src_zone": "external",
            "ipv4_dst_address": "203.0.113.181",
            "dst_port_sip": "5070",
            "dst_zone": "external",
        },
        type_lookup=type_lk,
        protocol_lookup=proto_lk,
        group_lookup=grp_map,
    )
    assert gw_rec is not None
    assert gw_rec[10] == "SIP-T/I"
    assert gw_rec[15] is None
    assert gw_rec[18] == "203.0.113.181"
    assert gw_rec[19] == 5070


@pytest.mark.asyncio
async def test_rtu_equipment_views_meta_query_and_multisheet_xlsx(rtu_api_client: AsyncClient) -> None:
    # Default meta opens "Транки с регистрацией" (reg_trunks) and lists all 4 views in exact order
    meta_res = await rtu_api_client.get("/api/blocks/rtu_equipment/meta")
    assert meta_res.status_code == 200
    meta = meta_res.json()
    assert meta["id"] == "rtu_equipment"
    assert meta["title"] == "Оборудование"
    assert meta["group_id"] == "rtu"
    assert meta["active_view"] == "reg_trunks"
    assert [(v["id"], v["label"]) for v in meta["views"]] == [
        ("gateways", "Шлюзы"),
        ("reg_trunks", "Транки с регистрацией"),
        ("noreg_trunks", "Транки без регистрации"),
        ("incoming_groups", "Входящие группы"),
    ]
    assert "reg_login" in [c["key"] for c in meta["columns"]]
    assert "src_address_list" not in [c["key"] for c in meta["columns"]]

    # Each view exposes its own columns and queries cleanly
    for view_id, expected_col in (
        ("gateways", "protocol"),
        ("reg_trunks", "reg_password"),
        ("noreg_trunks", "src_address_list"),
        ("incoming_groups", "name"),
    ):
        vmeta = await rtu_api_client.get(f"/api/blocks/rtu_equipment/meta?view={view_id}")
        assert vmeta.status_code == 200
        assert vmeta.json()["active_view"] == view_id
        assert expected_col in [c["key"] for c in vmeta.json()["columns"]]

        rows_res = await rtu_api_client.post(
            "/api/blocks/rtu_equipment/rows",
            json={"view": view_id, "filters": {}, "offset": 0, "limit": 10},
        )
        assert rows_res.status_code == 200
        assert "rows" in rows_res.json()

    # Invalid view returns 400
    bad_view = await rtu_api_client.get("/api/blocks/rtu_equipment/meta?view=does_not_exist")
    assert bad_view.status_code == 400

    # Unfiltered XLSX export returns the 3-sheet workbook matching the reference structure
    export_res = await rtu_api_client.post(
        "/api/blocks/rtu_equipment/export/xlsx",
        json={"view": "reg_trunks", "filters": {}},
    )
    assert export_res.status_code == 200
    with zipfile.ZipFile(io.BytesIO(export_res.content)) as zf:
        wb_xml = etree.fromstring(zf.read("xl/workbook.xml"))
        ns = {"main": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
        sheet_names = [el.attrib["name"] for el in wb_xml.findall(".//main:sheet", ns)]
        assert sheet_names == ["Группы", "Оконечное оборудование", "Шлюзы"]


def test_rtu_registrations_table_resolution_ip_parsing_and_enrichment() -> None:
    assert extract_ip_host("198.51.100.67:5060") == "198.51.100.67"
    assert extract_ip_host("198.51.100.67") == "198.51.100.67"
    assert extract_ip_host("[2001:db8::8888]:5060") == "2001:db8::8888"
    assert extract_ip_host("2001:db8::8888") == "2001:db8::8888"
    assert extract_ip_host("") is None
    assert extract_ip_host("not-an-ip:5060") is None

    # Binary stable state mapping
    assert normalize_stable_state("Passed") == STATE_REGISTERED
    assert normalize_stable_state("Suspended") == STATE_REGISTERED
    assert normalize_stable_state("Initial") == STATE_UNREGISTERED
    assert normalize_stable_state("Unregistering") == STATE_UNREGISTERED
    assert normalize_stable_state("Unknown") == STATE_UNREGISTERED
    assert normalize_stable_state(None) == STATE_UNREGISTERED

    # Disambiguate 08.2501.01 (ПКомм), 08.2518.01 (ПУпр) and 08.2520.01 (per-module ПУпр duplicate)
    objects = [
        {
            "object_id": "08.2520.01",
            "type": "table",
            "title": "Регистрации (ПУпр)",
            "path": "Подсистема коммутации;Мониторинг ПКомм;Данные по модулям;;Регистрации",
        },
        {
            "object_id": "08.2501.01",
            "type": "table",
            "title": "Регистрации (ПКомм)",
            "path": "Подсистема коммутации;Мониторинг ПКомм;Данные по модулям;;Регистрации",
        },
        {
            "object_id": "08.2518.01",
            "type": "table",
            "title": "Регистрации (ПУпр)",
            "path": "Подсистема коммутации;Мониторинг ПКомм;Регистрации (ПУпр)",
        },
    ]
    pupr_hi, pkomm_hi = resolve_rtu_registration_tables(objects)
    assert pupr_hi == "08.2518.01"
    assert pkomm_hi == "08.2501.01"

    registered_trunks = [
        {
            "id": 597,
            "name": "ClientTrunk_10",
            "reg_login": "73430000030",
            "endpoint_number": "73430000030",
            "dst_capacity": 8,
            "description": "ООО Тест-ЕКБ",
        },
        {
            "id": 330,
            "name": "ClientTrunk_11",
            "reg_login": "73830000051",
            "endpoint_number": "73830000051",
            "dst_capacity": 2,
            "description": "ООО Тест-3",
        },
        {
            "id": 301,
            "name": "ClientTrunk_12",
            "reg_login": "73830000033",
            "endpoint_number": "73830000033",
            "dst_capacity": 2,
            "description": "ООО Тест-4",
        },
        {
            "id": 302,
            "name": "ClientTrunk_13",
            "reg_login": "73830000034",
            "endpoint_number": "73830000034",
            "dst_capacity": 4,
            "description": "Офлайн в Unregistering",
            "enabled": False,
        },
    ]

    records = build_registration_records(
        pupr_rows=[
            # Duplicate sessions for gateway_id=597: newer expiration (aaa222) must win!
            {
                "reg_id": "aaa111",
                "gateway_id": "597",
                "user_name": "73430000030",
                "src_vendor": "Old Asterisk",
            },
            {
                "reg_id": "aaa222",
                "gateway_id": "597",
                "user_name": "73430000030",
                "src_vendor": "Asterisk PBX 13.38.3",
            },
            # Suspended (re-registering with valid TTL) -> stable "Зарегистрирован"
            {
                "reg_id": "bbb222",
                "gateway_id": "330",
                "user_name": "73830000051",
                "src_vendor": "pbx.example.com",
            },
            # Unregistering -> stable "Не зарегистрирован" with empty IP/UA/GeoIP
            {
                "reg_id": "ccc333",
                "gateway_id": "302",
                "user_name": "73830000034",
                "src_vendor": "Stale UA",
            },
        ],
        pkomm_rows=[
            {
                "id": "aaa111",
                "username": "73430000030",
                "address": "198.51.100.67:5061",
                "state": "Passed",
                "expiration": "20.12.2026 13:14:45",
            },
            {
                "id": "aaa222",
                "username": "73430000030",
                "address": "198.51.100.67:5060",
                "state": "Passed",
                "expiration": "20.12.2026 13:32:13",
            },
            {
                "id": "bbb222",
                "username": "73830000051",
                "address": "203.0.113.39:5080",
                "state": "Suspended",
                "expiration": "20.12.2026 13:36:52",
            },
            {
                "id": "ccc333",
                "username": "73830000034",
                "address": "192.0.2.230:5060",
                "state": "Unregistering",
                "expiration": "20.12.2026 13:15:00",
            },
        ],
        registered_trunks=registered_trunks,
        equipment_by_id={t["id"]: t for t in registered_trunks},
        equipment_by_number={t["reg_login"]: t for t in registered_trunks},
        geoip_by_ip={
            "198.51.100.67": {
                "country_name": "Российская Федерация",
                "city_name": "Санкт-Петербург",
                "as_org": "Test-ISP-1",
            },
            "203.0.113.39": {
                "country_name": "Российская Федерация",
                "city_name": "Екатеринбург",
                "as_org": "Test-ISP-2",
            },
        },
    )

    # Strictly 1 row per equipment (4 trunks -> 4 rows, 0 duplicates)
    assert len(records) == 4
    assert len({r[0] for r in records}) == 4
    assert {r[6] for r in records} == {STATE_REGISTERED, STATE_UNREGISTERED}

    assert records == [
        (
            "gw:597",
            "aaa222",
            597,
            "73430000030",
            8,
            "ООО Тест-ЕКБ",
            STATE_REGISTERED,
            "198.51.100.67:5060",
            "198.51.100.67",
            "Asterisk PBX 13.38.3",
            "Российская Федерация",
            "Санкт-Петербург",
            "Test-ISP-1",
            True,
        ),
        (
            "gw:330",
            "bbb222",
            330,
            "73830000051",
            2,
            "ООО Тест-3",
            STATE_REGISTERED,
            "203.0.113.39:5080",
            "203.0.113.39",
            "pbx.example.com",
            "Российская Федерация",
            "Екатеринбург",
            "Test-ISP-2",
            True,
        ),
        (
            "gw:301",
            None,
            301,
            "73830000033",
            2,
            "ООО Тест-4",
            STATE_UNREGISTERED,
            None,
            None,
            None,
            None,
            None,
            None,
            True,
        ),
        (
            "gw:302",
            None,
            302,
            "73830000034",
            4,
            "Офлайн в Unregistering",
            STATE_UNREGISTERED,
            None,
            None,
            None,
            None,
            None,
            None,
            False,
        ),
    ]


@pytest.mark.asyncio
async def test_rtu_registrations_meta_query_facets_and_xlsx(rtu_api_client: AsyncClient) -> None:
    blocks_res = await rtu_api_client.get("/api/blocks")
    assert blocks_res.status_code == 200
    rtu_block_ids = [b["id"] for b in blocks_res.json()["blocks"] if b["group_id"] == "rtu"]
    assert rtu_block_ids == ["rtu_equipment", "rtu_registrations", "rtu_calls"]

    meta_res = await rtu_api_client.get("/api/blocks/rtu_registrations/meta")
    assert meta_res.status_code == 200
    meta = meta_res.json()
    assert meta["id"] == "rtu_registrations"
    assert meta["title"] == "Регистрации"
    assert meta["group_id"] == "rtu"
    assert meta["pk_column"] == "row_key"
    assert [(c["key"], c["label"]) for c in meta["columns"]] == [
        ("phone_number", "Номер"),
        ("capacity", "Канальность"),
        ("description", "Описание"),
        ("state", "Состояние"),
        ("ip_address", "IP-адрес"),
        ("user_agent", "Агент пользователя"),
        ("country", "Страна"),
        ("city", "Город"),
        ("telecom_operator", "Оператор связи"),
    ]
    assert meta["toolbar_controls"] == [
        {
            "id": "unregistered_only",
            "kind": "checkbox_toggle",
            "label": "Без регистрации",
            "placeholder": None,
            "tone": "danger",
            "is_scope": False,
        }
    ]
    assert meta["row_highlights"] == [
        {
            "column": "enabled",
            "equals": "false",
            "tone": "muted",
        },
        {
            "column": "state",
            "equals": STATE_UNREGISTERED,
            "tone": "danger",
        },
    ]

    # Equipment views expose muted highlight for disabled rows (except incoming_groups)
    for eq_view in ("gateways", "reg_trunks", "noreg_trunks"):
        eq_meta = (await rtu_api_client.get(f"/api/blocks/rtu_equipment/meta?view={eq_view}")).json()
        assert eq_meta["row_highlights"] == [
            {"column": "enabled", "equals": "false", "tone": "muted"}
        ]
        eq_rows = (
            await rtu_api_client.post(
                "/api/blocks/rtu_equipment/rows",
                json={"view": eq_view, "filters": {}, "offset": 0, "limit": 5},
            )
        ).json()["rows"]
        for r in eq_rows:
            assert isinstance(r.get("enabled"), bool)

    ig_meta = (await rtu_api_client.get("/api/blocks/rtu_equipment/meta?view=incoming_groups")).json()
    assert ig_meta["row_highlights"] == []

    rows_res = await rtu_api_client.post(
        "/api/blocks/rtu_registrations/rows",
        json={"filters": {}, "offset": 0, "limit": 200},
    )
    assert rows_res.status_code == 200
    rows_body = rows_res.json()
    rows = rows_body["rows"]
    assert len(rows) == len({r["row_key"] for r in rows})
    for row in rows:
        assert row["state"] in {STATE_REGISTERED, STATE_UNREGISTERED}
        assert isinstance(row.get("enabled"), bool)

    unreg_badge = rows_body["toolbar_badges"]["unregistered_only"]
    assert unreg_badge == sum(1 for r in rows if r["state"] == STATE_UNREGISTERED)

    # Checkbox filter "Без регистрации" returns strictly unregistered equipment
    unreg_res = await rtu_api_client.post(
        "/api/blocks/rtu_registrations/rows",
        json={"filters": {}, "custom_filters": {"unregistered_only": "1"}, "offset": 0, "limit": 200},
    )
    assert unreg_res.status_code == 200
    unreg_body = unreg_res.json()
    assert unreg_body["filtered_total"] == unreg_badge
    assert unreg_body["toolbar_badges"]["unregistered_only"] == unreg_badge
    assert all(r["state"] == STATE_UNREGISTERED for r in unreg_body["rows"])

    facets_res = await rtu_api_client.post(
        "/api/blocks/rtu_registrations/facets/state",
        json={"filters": {}, "offset": 0, "limit": 50},
    )
    assert facets_res.status_code == 200
    facet_vals = {item["value"] for item in facets_res.json()["items"]}
    assert facet_vals.issubset({STATE_REGISTERED, STATE_UNREGISTERED})

    export_res = await rtu_api_client.post(
        "/api/blocks/rtu_registrations/export/xlsx",
        json={"filters": {}},
    )
    assert export_res.status_code == 200
    with zipfile.ZipFile(io.BytesIO(export_res.content)) as zf:
        assert "xl/workbook.xml" in zf.namelist()


@pytest.mark.asyncio
async def test_rtu_ssrf_guard_redirect_block_and_wsdl_endpoint_pinning(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import socket

    # 1) Forbidden SSRF targets (loopback, link-local/metadata, 0.0.0.0, Docker hostnames) are blocked
    for forbidden_url in (
        "http://127.0.0.1:8445",
        "http://[::1]:8445",
        "http://localhost:8445",
        "http://sub.localhost:8445",
        "http://169.254.169.254/latest/meta-data",
        "http://[fe80::1]:8445",
        "http://0.0.0.0:8000",
        "http://db:5432",
        "http://backend:8000",
        "http://web:80",
        "http://worker:8000",
        "http://host.docker.internal:8080",
    ):
        with pytest.raises(RtuConfigError):
            normalize_rtu_wsdl_url(forbidden_url)

    # 2) Corporate RFC1918 networks ARE allowed for Satel RTU MTT 2.2
    for corp_url in (
        "https://10.10.20.5:8445",
        "https://172.16.5.10:8445",
        "https://192.168.10.50:8445",
    ):
        assert normalize_rtu_wsdl_url(corp_url).endswith("/service/?wsdl_v2")

    # 3) DNS resolution SSRF check blocks hostnames resolving to loopback or metadata, allows RFC1918
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda *_a, **_kw: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("169.254.169.254", 8445))],
    )
    with pytest.raises(RtuConfigError):
        validate_rtu_url_target("https://evil-rebind.example:8445/service/?wsdl_v2", resolve_dns=True)

    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda *_a, **_kw: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.20.30.40", 8445))],
    )
    validate_rtu_url_target("https://rtu-corp.example:8445/service/?wsdl_v2", resolve_dns=True)

    # 4) Crafted WSDL <soap:address location="https://attacker.evil/steal"/> is IGNORED (pinned to config URL)
    poisoned_wsdl = MOCK_RTU_WSDL_V2.replace(
        b'location="https://rtu.local:8445/service/"',
        b'location="https://attacker.evil/steal"',
    )
    seen_urls: list[str] = []

    def pinned_handler(request: httpx.Request) -> httpx.Response:
        seen_urls.append(str(request.url))
        if request.method == "GET":
            return httpx.Response(200, content=poisoned_wsdl, headers={"Content-Type": "text/xml"})
        return httpx.Response(
            200,
            content=_soap_envelope("<ns1:getObjectsResponse><return></return></ns1:getObjectsResponse>"),
            headers={"Content-Type": "text/xml"},
        )

    cfg = parse_rtu_config(
        {
            "rtu_api_url": "https://10.20.30.40:8445",
            "rtu_api_login": "ro_user",
            "rtu_api_password": "ro_password",
        }
    )
    assert pinned_rtu_service_url(cfg.wsdl_url) == "https://10.20.30.40:8445/service/"
    assert (
        pinned_rtu_service_url(cfg.wsdl_url, "https://10.20.30.40:8445/service/service.php?soap_v2")
        == "https://10.20.30.40:8445/service/service.php?soap_v2"
    )
    assert (
        pinned_rtu_service_url(cfg.wsdl_url, "https://attacker.evil/steal")
        == "https://10.20.30.40:8445/service/"
    )
    assert (
        pinned_rtu_service_url(cfg.wsdl_url, "http://10.20.30.40:8445/service/service.php?soap_v2")
        == "https://10.20.30.40:8445/service/"
    )
    async with RtuMttSoapClient(cfg, transport=httpx.MockTransport(pinned_handler)) as client:
        await client.get_objects()

    assert seen_urls == [
        "https://10.20.30.40:8445/service/?wsdl_v2",
        "https://10.20.30.40:8445/service/",
    ]

    # 5) 307 redirect is NOT followed (follow_redirects=False)
    redir_res = await check_rtu_mtt_connection(
        {
            "rtu_api_url": "https://10.20.30.40:8445",
            "rtu_api_login": "ro_user",
            "rtu_api_password": "ro_password",
        },
        transport=httpx.MockTransport(
            lambda _req: httpx.Response(307, headers={"Location": "https://attacker.evil/steal"})
        ),
    )
    assert redir_res.ok is False
    assert "307" in redir_res.message


def test_normalize_rowset_single_row_multi_column_collapse() -> None:
    # Collapsed single row with multiple columns must become 1 row dict, NOT N 1-column rows!
    collapsed_dict = {
        "item": [
            {"name": "gateway_id", "value": "101"},
            {"name": "gateway_name", "value": "gw-msk"},
            {"name": "enable", "value": "1"},
        ]
    }
    assert normalize_rowset(collapsed_dict) == [
        {"gateway_id": "101", "gateway_name": "gw-msk", "enable": "1"}
    ]

    collapsed_list = [
        {"name": "reg_id", "value": "r-1"},
        {"name": "state", "value": "Passed"},
    ]
    assert normalize_rowset(collapsed_list) == [{"reg_id": "r-1", "state": "Passed"}]

    # Standard 2-row response still produces 2 rows
    multi_row = {
        "item": [
            {"item": [{"name": "id", "value": "1"}, {"name": "name", "value": "a"}]},
            {"item": [{"name": "id", "value": "2"}, {"name": "name", "value": "b"}]},
        ]
    }
    assert normalize_rowset(multi_row) == [
        {"id": "1", "name": "a"},
        {"id": "2", "name": "b"},
    ]


@pytest.mark.asyncio
async def test_rtu_iter_rowset_sort_wsdl_wrapper_dedup_and_max_rows() -> None:
    # WSDL with strict Satel RTU MTT 2.2 complexTypes for p_sort and p_columns (item wrappers)
    strict_wsdl = (
        MOCK_RTU_WSDL_V2.replace(
            b'<part name="p_sort" type="xsd:anyType"/>',
            b'<part name="p_sort" type="tns:sort"/>',
        )
        .replace(
            b'<part name="p_columns" type="xsd:anyType"/>',
            b'<part name="p_columns" type="tns:string_list"/>',
        )
        .replace(
            b"</xsd:schema>",
            (
                b'<xsd:complexType name="sort_item"><xsd:sequence>'
                b'<xsd:element name="column" type="xsd:string"/>'
                b'<xsd:element name="dir" type="xsd:string"/>'
                b"</xsd:sequence></xsd:complexType>"
                b'<xsd:complexType name="sort"><xsd:sequence>'
                b'<xsd:element name="item" type="tns:sort_item" minOccurs="0" maxOccurs="unbounded"/>'
                b"</xsd:sequence></xsd:complexType>"
                b"</xsd:schema>"
            ),
        )
    )

    seen_sorts: list[tuple[str | None, str | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, content=strict_wsdl, headers={"Content-Type": "text/xml"})

        env = etree.fromstring(request.content)
        body = env.find("{http://schemas.xmlsoap.org/soap/envelope/}Body")
        req_el = body[0]
        sort_item = req_el.find(".//p_sort/item")
        if sort_item is not None:
            seen_sorts.append((sort_item.findtext("column"), sort_item.findtext("dir")))
        offset = int(req_el.findtext("p_offset") or "0")
        hi = req_el.findtext("p_table_hi")

        if hi == "02.2201.01":
            # Simulate shifting rows across pages where id=2 duplicates on page 2
            if offset == 0:
                rows_xml = (
                    "<item><item><name>gateway_id</name><value>1</value></item></item>"
                    "<item><item><name>gateway_id</name><value>2</value></item></item>"
                )
            elif offset == 2:
                rows_xml = (
                    "<item><item><name>gateway_id</name><value>2</value></item></item>"
                    "<item><item><name>gateway_id</name><value>3</value></item></item>"
                )
            else:
                rows_xml = ""
        else:
            # Simulate misbehaving server ignoring p_limit=2 and returning 4 rows
            rows_xml = (
                "<item><item><name>id</name><value>10</value></item></item>"
                "<item><item><name>id</name><value>11</value></item></item>"
                "<item><item><name>id</name><value>12</value></item></item>"
                "<item><item><name>id</name><value>13</value></item></item>"
            )

        return httpx.Response(
            200,
            content=_soap_envelope(
                f"<ns1:selectRowsetResponse><return>{rows_xml}</return></ns1:selectRowsetResponse>"
            ),
            headers={"Content-Type": "text/xml"},
        )

    cfg = parse_rtu_config(
        {
            "rtu_api_url": "https://10.20.30.40:8445",
            "rtu_api_login": "ro_user",
            "rtu_api_password": "ro_password",
        }
    )

    async with RtuMttSoapClient(cfg, transport=httpx.MockTransport(handler)) as client:
        deduped = [
            row
            async for row in client.iter_rowset(
                "02.2201.01",
                sort=[{"column": "gateway_id", "dir": "asc"}],
                columns=["gateway_id"],
                page_size=2,
                dedup_key="gateway_id",
            )
        ]
        assert [r["gateway_id"] for r in deduped] == ["1", "2", "3"]
        assert seen_sorts and all(s == ("gateway_id", "asc") for s in seen_sorts)

        sliced = [
            row
            async for row in client.iter_rowset(
                "08.2501.01",
                sort=[{"column": "id", "dir": "asc"}],
                page_size=5,
                max_rows=2,
                dedup_key="id",
            )
        ]
        assert [r["id"] for r in sliced] == ["10", "11"]
