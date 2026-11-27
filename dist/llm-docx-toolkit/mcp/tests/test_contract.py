"""MCP 공통 계약(포털 docs/mcp-modernize/contract.md 의 P1 · C1 ~ C9)을 도구 목록에서 직접 잰다.

stdio · http 두 모드의 tools/list 가 같은 기준을 지키는지 본다 — 표지 · 설명 꼴 · 인자 설명 · 경계 · enum · 결과 스키마.
"""
from __future__ import annotations

import asyncio
import importlib.util
import re
from pathlib import Path
from typing import Any

import pytest

_SERVER_PY = Path(__file__).resolve().parents[1] / "server.py"

# 설명에 넣지 않는 것 — 결정 번호 · 날짜 · 판 이력(contract C1)
_HISTORY = re.compile(r"MW-\d|WK-D\d|\bW\d\b|§|\b\d{1,2}-\d{2}\b|CONTRACTS")


def _load():
    spec = importlib.util.spec_from_file_location("_mxwp_mcp_server_contract", _SERVER_PY)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="module")
def server_mod():
    return _load()


@pytest.fixture(scope="module", params=["stdio", "http"])
def tools(request, server_mod):
    s = server_mod.build_server(http=request.param == "http")
    return asyncio.run(s.list_tools())


def _ids(tools) -> list[str]:
    return [t.name for t in tools]


def test_every_tool_has_read_write_hints(tools) -> None:
    for t in tools:
        a = t.annotations
        assert a is not None and a.readOnlyHint is not None and a.openWorldHint is not None, t.name
        if not a.readOnlyHint:
            assert a.destructiveHint is not None and a.idempotentHint is not None, t.name


@pytest.mark.parametrize("name", ["get_document_outline", "list_documents", "search_documents", "wiki_read", "query_rules"])
def test_reads_are_marked_read_only(server_mod, name) -> None:
    t = {t.name: t for t in asyncio.run(server_mod.build_server(http=True).list_tools())}[name]
    assert t.annotations.readOnlyHint is True


@pytest.mark.parametrize("name", ["insert_block", "update_block", "delete_block", "create_document", "wiki_ask",
                                  "wiki_propose", "extract_relationships", "export_document", "upload_image_bytes"])
def test_writes_are_not_read_only(server_mod, name) -> None:
    t = {t.name: t for t in asyncio.run(server_mod.build_server(http=True).list_tools())}[name]
    assert t.annotations.readOnlyHint is False  # 게이트웨이가 읽기 전용 PAT 에 readOnlyHint 도구만 연다


@pytest.mark.parametrize("name", ["delete_block", "update_block", "delete_relationship"])
def test_destructive_writes_say_so(server_mod, name) -> None:
    t = {t.name: t for t in asyncio.run(server_mod.build_server(http=True).list_tools())}[name]
    assert t.annotations.destructiveHint is True


def test_descriptions_have_the_contract_shape(tools) -> None:
    for t in tools:
        d = t.description or ""
        assert 400 <= len(d) <= 1500, (t.name, len(d))
        assert not _HISTORY.search(d), (t.name, _HISTORY.search(d).group(0))


def test_every_argument_is_described(tools) -> None:
    for t in tools:
        for arg, schema in (t.inputSchema.get("properties") or {}).items():
            assert (schema.get("description") or "").strip(), f"{t.name}.{arg}"


def _int_schema(schema: dict[str, Any]) -> dict[str, Any] | None:
    if schema.get("type") == "integer":
        return schema
    for alt in schema.get("anyOf") or []:
        if alt.get("type") == "integer":
            return alt
    return None


def test_integers_are_bounded(tools) -> None:
    for t in tools:
        for arg, schema in (t.inputSchema.get("properties") or {}).items():
            s = _int_schema(schema)
            if s is not None:
                assert "minimum" in s and "maximum" in s, f"{t.name}.{arg}"


@pytest.mark.parametrize("tool, arg", [
    ("query_rules", "backend"), ("export_document", "format"), ("search_knowledge", "kind"),
    ("wiki_questions", "status"), ("wiki_fileback", "outcome"), ("wiki_lint_report", "rule"),
])
def test_closed_vocabularies_are_enums(server_mod, tool, arg) -> None:
    t = {t.name: t for t in asyncio.run(server_mod.build_server(http=True).list_tools())}[tool]
    s = t.inputSchema["properties"][arg]
    assert s.get("enum") or any(alt.get("enum") for alt in s.get("anyOf") or []), f"{tool}.{arg}"


def test_import_kind_is_an_enum(server_mod) -> None:
    t = {t.name: t for t in asyncio.run(server_mod.build_server().list_tools())}["import_file"]
    assert t.inputSchema["properties"]["kind"].get("enum")


def test_block_argument_carries_its_structure(server_mod) -> None:
    t = {t.name: t for t in asyncio.run(server_mod.build_server(http=True).list_tools())}["insert_block"]
    block = t.inputSchema["properties"]["block"]
    assert "type" in (block.get("required") or [])
    assert "paragraph" in block["properties"]["type"]["enum"]  # 블록 유형은 닫힌 어휘


def _resolve(schema: dict[str, Any], root: dict[str, Any]) -> dict[str, Any]:
    ref = schema.get("$ref")
    if ref and ref.startswith("#/$defs/"):
        return root.get("$defs", {}).get(ref.split("/")[-1], {})
    return schema


def _has_fields(schema: dict[str, Any], root: dict[str, Any]) -> bool:
    s = _resolve(schema, root)
    if s.get("type") == "array" or "items" in s:
        return _has_fields(s.get("items") or {}, root)
    if s.get("type") == "string":
        return bool(s.get("description"))
    return bool(s.get("properties"))


def test_output_schemas_name_real_fields(tools) -> None:
    for t in tools:
        out = t.outputSchema
        assert out, t.name
        props = out.get("properties") or {}
        assert props, t.name
        if list(props) == ["result"]:  # 목록 · 글 결과는 result 로 싸인다 — 그 안에 필드가 있어야 한다
            assert _has_fields(props["result"], out), t.name


def test_names_are_unprefixed_verb_object(tools) -> None:
    for t in tools:
        assert re.fullmatch(r"[a-z][a-z0-9_]*", t.name), t.name
        assert not t.name.startswith(("mxwp_", "mx_white", "mxwhitepaper")), t.name  # C9 — 접두는 게이트웨이가 겹칠 때만
