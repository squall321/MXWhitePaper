"""MCP server exposing the RAG toolkit + MXWhitePaper API to MCP clients.

Runs in two modes:
  * stdio (default, also what the frozen PyInstaller binary ships) — token
    comes from env `MXWP_API_TOKEN`.
  * streamable-http (`--http`, hosted by the container Python only — the
    frozen binary does not bundle the HTTP stack) — token comes from each
    request's `Authorization: Bearer …` header, falling back to env.
    Launch from the toolkit root via `python3 -m mcp --http` so `rag` is
    importable (running `server.py` directly omits the toolkit dir from
    sys.path).

RAG primitives: `query_rules` tool, `rag://chunks/{id}` resource template,
`mxwp_system_prompt` prompt. Backends load lazily and are cached so the
model only pays the bootstrap cost on the first query.

Document tools (T1): read — `list_documents` / `get_document_outline` /
`get_section` / `get_block`; write — `create_document` / `insert_block` /
`update_block` / `delete_block` / `move_block`; local — `validate_block`.

Relationship tools (semantic edges — graph-triple-mcp): read —
`get_relationships` (문서의 양방향 typed 엣지 + LLM-legible 문장); write —
`create_relationship` / `delete_relationship` / `extract_relationships`.
단순 링크가 아니라 predicate/inverse_predicate 로 '왜 연결됐는지' 를 설명한다.

Report tools (위키→분석 보고서→Word): 데이터 증강 read — `search_documents`
(전문검색) / `search_knowledge` (시스템지식) / `get_glossary_term` /
`list_glossary` / `get_backlinks`; export — `export_document` (문서를
docx/pptx/pdf/markdown 파일로 저장, raw-bytes). LLM 이 근거를 검색으로 끌어와
보고서를 쓰고 Word 로 받는 흐름을 완성한다.

Write tools require env `MXWP_API_TOKEN` (write scope) and talk to
`MXWP_API_URL` (default http://127.0.0.1:8800). Blocks are validated
locally against packages/shared/schemas/document.json *before* any HTTP
call, and ETag (If-Match) handling is automatic.

The sibling modules `api_client.py` / `schema_validate.py` are loaded by
file path (not `import mcp.…`) because this local package shares the
`mcp` name with the SDK — same dance as `__main__.py`.
"""
from __future__ import annotations

import argparse
import base64
import binascii
import hashlib
import importlib
import inspect
import importlib.util
import json
import os
import sys
import threading
import time
import zipfile
from pathlib import Path
from typing import Annotated, Any, Literal
from urllib.parse import quote

from mcp.server.fastmcp import FastMCP
from pydantic import ConfigDict, Field, RootModel, WithJsonSchema

from rag._bm25 import BM25Retriever
from rag.retriever import Chunk, Retriever


# 도구 표지 — 모든 도구가 읽기 · 쓰기를 밝힌다. 읽기는 서버에 아무것도 남기지 않는 것만(wiki_ask 는 답이 없으면 질문을 남겨
# 빠진다). 게이트웨이는 앱이 단 표지를 그대로 넘겨 읽기 전용 PAT 에 readOnlyHint 도구만 열고, 분석 루틴 단계(routine_read)도 표지를
# 이름보다 먼저 본다(빼면 wiki_lint_report 처럼 조회 낱말이 없는 이름은 닫힌다). MCP SDK 는 박스의 호스트 판이라(cae00 판 모름)
# 표지를 못 받는 낡은 판이면 표지만 빼고 도구는 그대로 띄운다 — 표지 하나 때문에 서버가 뜨지 못하면 안 된다.
try:
    from mcp.types import ToolAnnotations
    _ANNOTATIONS_OK = "annotations" in inspect.signature(FastMCP.tool).parameters
except ImportError:  # pragma: no cover — 낡은 SDK
    _ANNOTATIONS_OK = False

# 세션을 쥐지 않는다 — 재기동 · 여러 대에서 끊기지 않는다. 서버 → 클라이언트 채널(알림 · sampling · elicitation)을 쓰지 않아 잃는
# 것이 없다. 인자가 없는 낡은 SDK 는 예전처럼 뜬다.
_STATELESS: dict[str, Any] = (
    {"stateless_http": True} if "stateless_http" in inspect.signature(FastMCP.__init__).parameters else {}
)


def _hints(*, read: bool, destructive: bool = False, idempotent: bool = False, world: bool = False) -> dict[str, Any]:
    """mcp.tool 에 넘길 표지. world=True 면 MX 백서 밖(공개 웹)을 부른다 — 나머지는 MX 백서 API 안에서 닫힌다."""
    if not _ANNOTATIONS_OK:
        return {}
    if read:
        return {"annotations": ToolAnnotations(readOnlyHint=True, openWorldHint=world)}
    return {"annotations": ToolAnnotations(readOnlyHint=False, destructiveHint=destructive,
                                           idempotentHint=idempotent, openWorldHint=world)}


# ── 결과 꼴 ─────────────────────────────────────────────────────────
# SDK 1.x 는 반환 타입이 모델이면 결과를 그 모델로 검증하고(어긋나면 도구 오류) TypedDict 는 모르는 키를 버린다. 그래서 런타임
# 타입은 dict · list 그대로 두고 스키마에만 필드를 적는다 — 나가는 결과는 바뀌지 않는다. 게이트웨이의 클라이언트는 결과를
# outputSchema 로 검증하므로 API 가 넘기는 값은 null 을 받고, 추가 키를 받고, required 는 이 서버가 스스로 짓는 키만 둔다.


def _f(typ: str, desc: str, **extra: Any) -> dict[str, Any]:
    """결과 칸 하나(null 허용)."""
    return {"type": [typ, "null"], "description": desc, **extra}


def _obj_out(title: str, desc: str, props: dict[str, Any], required: tuple[str, ...] = ()) -> Any:
    """dict 를 돌려주는 도구의 결과 꼴."""
    extra: dict[str, Any] = {"description": desc, "properties": props}
    if required:
        extra["required"] = list(required)

    class _Out(RootModel[dict[str, Any]]):
        model_config = ConfigDict(title=title, json_schema_extra=extra)

    _Out.__name__ = _Out.__qualname__ = title
    return _Out


def _list_out(desc: str, item: dict[str, Any], required: tuple[str, ...] = ()) -> Any:
    """목록을 돌려주는 도구의 결과 꼴 — SDK 가 {"result": [...]} 로 싸는 것은 그대로, 항목 필드만 적는다."""
    items: dict[str, Any] = {"type": "object", "properties": item, "additionalProperties": True}
    if required:
        items["required"] = list(required)
    return Annotated[list[dict[str, Any]], WithJsonSchema({"type": "array", "description": desc, "items": items})]


def _any(desc: str, **extra: Any) -> dict[str, Any]:
    """API 가 그대로 넘기는 칸 — 꼴을 단정하지 않고 뜻만 적는다."""
    return {"description": desc, **extra}


_ID_LIST = {"type": "array", "items": {"type": "string"}}

_RULE_HITS = _list_out("규칙 조각(점수 높은 차례)", {
    "id": _f("string", "조각 id — rag://chunks/{id} 자원으로 전문을 읽는다"),
    "heading": _f("string", "조각이 든 절 제목"),
    "score": _f("number", "검색 점수(클수록 가깝다 — 백엔드마다 척도가 다르다)"),
    "text": _f("string", "조각 본문"),
}, ("id", "heading", "score", "text"))

_DOC_LIST = _list_out("문서 요약 목록", {
    "slug": _f("string", "문서 slug — 다른 도구의 slug 인자로 그대로"),
    "title": _f("string", "제목"),
    "part": _f("string", "파트 id(없으면 null)"),
    "updated_at": _f("string", "마지막 고친 때(ISO 8601)"),
}, ("slug", "title", "part", "updated_at"))

_OUTLINE = _obj_out("DocumentOutline", "문서 구조 지도", {
    "title": _f("string", "문서 제목"),
    "etag": _f("string", "문서 판 표지(W/\"<doc_id>-<version>\") — 쓰기 도구가 스스로 다시 받으므로 옮길 필요 없다"),
    "sections": {"type": "array", "description": "섹션(하위 섹션까지 평탄하게, 문서 차례)", "items": {
        "type": "object", "additionalProperties": True, "properties": {
            "id": _f("string", "섹션 id"),
            "number": _f("string", "섹션 번호(예 '2.1', 없으면 빈 글)"),
            "title": _f("string", "섹션 제목"),
            "blocks": {"type": "array", "description": "최상위 블록", "items": {
                "type": "object", "additionalProperties": True, "properties": {
                    "id": _f("string", "블록 id"),
                    "type": _f("string", "블록 유형(paragraph · table · chart …)"),
                    "hint": _f("string", "블록 내용 한 줄(40자까지)"),
                }}},
        }}},
}, ("title", "etag", "sections"))

_SECTION = _obj_out("Section", "섹션 한 개의 DocumentJSON 그대로", {
    "id": _any("섹션 id"),
    "title": _any("섹션 제목"),
    "level": _any("제목 수준(1 ~ 6)"),
    "blocks": _any("블록 JSON 목록(컨테이너 블록 안의 블록까지 그대로)"),
    "subsections": _any("하위 섹션(있으면)"),
}, ("id",))

_BLOCK = _obj_out("Block", "블록 한 개의 DocumentJSON 그대로", {
    "id": _any("블록 id"),
    "type": _any("블록 유형 — 나머지 키는 유형마다 다르다(query_rules 로 작성법)"),
}, ("id",))

_CREATED_DOC = _obj_out("CreatedDocument", "만든 문서", {
    "slug": _f("string", "새 문서 slug"),
    "url": _f("string", "화면 경로(/docs/<slug>)"),
}, ("slug", "url"))

_BLOCK_ID = _obj_out("InsertedBlock", "넣은 블록", {"block_id": _f("string", "새 블록 id")}, ("block_id",))
_OK = _obj_out("Done", "끝남", {"ok": {"type": "boolean", "description": "늘 true(실패는 오류로 온다)"}}, ("ok",))
_UPDATED = _obj_out("UpdatedBlock", "고친 결과", {
    "ok": {"type": "boolean", "description": "늘 true(실패는 오류로 온다)"},
    "version": _f("integer", "고친 뒤 문서 판 번호"),
}, ("ok", "version"))

_VALIDATION = _obj_out("BlockValidation", "검증 결과", {
    "valid": {"type": "boolean", "description": "스키마에 맞으면 true"},
    "errors": {"type": "array", "description": "어긋난 곳(맞으면 빈 목록)", "items": {
        "type": "object", "additionalProperties": True, "properties": {
            "path": {"type": "string", "description": "어긋난 키의 JSON 경로"},
            "message": {"type": "string", "description": "무엇이 틀렸나"},
        }}},
}, ("valid", "errors"))

_IMPORTED = _obj_out("ImportedFile", "변환 결과", {
    "slug": _f("string", "저장한 문서 slug(save=false 면 없다)"),
    "title": _f("string", "문서 제목"),
    "summary": _any("형식별 분배 수와 warnings(경고 목록)"),
    "sections": _f("integer", "섹션 수"),
    "message": _f("string", "분배 · 경고를 한 줄로"),
}, ("title", "summary", "sections", "message"))

_IMAGE = _obj_out("UploadedImage", "올린 이미지", {
    "image_id": _f("string", "이미지 id — insert_image_block 의 image_id 로"),
    "image_url": _f("string", "보기용 주소(있으면)"),
    "deduped": _f("boolean", "같은 내용이 이미 있어 그 id 를 돌려줬으면 true"),
}, ("image_id", "image_url", "deduped"))

_PPTX_IMAGES = _obj_out("ExtractedImages", "pptx 안 그림을 올린 결과", {
    "images": {"type": "array", "description": "올린 그림(zip 안 이름 차례)", "items": {
        "type": "object", "additionalProperties": True, "properties": {
            "image_id": _f("string", "이미지 id"),
            "filename": _f("string", "ppt/media 안 파일 이름"),
        }}},
    "extracted": {"type": "integer", "description": "올린 수"},
    "skipped": {"type": "integer", "description": "건너뛴 수(svg · 이미지 아님 · 빈 파일)"},
}, ("images", "extracted", "skipped"))

_EDGE_OUT = {"type": "object", "additionalProperties": True, "properties": {
    "id": _f("string", "관계 id — delete_relationship 의 triple_id"),
    "predicate": _f("string", "술어(이 문서 → 상대)"),
    "object": _f("string", "상대 문서 slug"),
    "source": _f("string", "누가 만들었나(manual · llm · wiki …)"),
    "sentence": _f("string", "읽기 쉬운 한 문장"),
}}
_EDGE_IN = {"type": "object", "additionalProperties": True, "properties": {
    "id": _f("string", "관계 id"),
    "predicate": _f("string", "술어(상대 → 이 문서)"),
    "inverse": _f("string", "이 문서 쪽에서 읽는 역방향 술어(있으면)"),
    "subject": _f("string", "상대 문서 slug"),
    "source": _f("string", "누가 만들었나"),
    "sentence": _f("string", "읽기 쉬운 한 문장(역방향 포함)"),
}}
_RELATIONSHIPS = _obj_out("Relationships", "문서의 양방향 관계", {
    "slug": {"type": "string", "description": "물은 문서"},
    "outgoing": {"type": "array", "description": "이 문서가 주어인 관계", "items": _EDGE_OUT},
    "incoming": {"type": "array", "description": "이 문서가 목적어인 관계", "items": _EDGE_IN},
    "summary": {"type": "string", "description": "수 요약 한 줄"},
}, ("slug", "outgoing", "incoming", "summary"))

_TRIPLE = _obj_out("Triple", "만든 관계(API 그대로)", {
    "id": _any("관계 id"),
    "subject_slug": _any("주어 문서"),
    "predicate": _any("술어"),
    "object_slug": _any("목적어 문서"),
    "inverse_predicate": _any("역방향 술어"),
    "source": _any("manual"),
})
_DELETED = _obj_out("DeletedRelationship", "지운 관계", {
    "id": {"type": "string", "description": "지운 관계 id"},
    "deleted": {"type": "boolean", "description": "늘 true(실패는 오류로 온다)"},
}, ("id", "deleted"))
_EXTRACTED = _obj_out("ExtractedRelationships", "자동 추출 결과", {
    "stored": _f("integer", "저장한 관계 수"),
    "replaced": _f("integer", "갈아 끼운 예전 llm 관계 수"),
    "extracted": {"type": "array", "description": "뽑은 관계", "items": {
        "type": "object", "additionalProperties": True, "properties": {
            "predicate": _f("string", "술어"),
            "object": _f("string", "목적어 문서 slug"),
            "inverse": _f("string", "역방향 술어"),
        }}},
}, ("stored", "replaced", "extracted"))
_PREDICATES = _list_out("관계 유형 캐논", {
    "key": _any("유형 key"),
    "predicate": _any("술어(정방향)"),
    "inverse": _any("역방향 술어"),
    "symmetric": _any("대칭이면 true"),
    "description": _any("언제 쓰나"),
})
_SUBGRAPH = _obj_out("Subgraph", "관계 서브그래프", {
    "root": _any("시작 문서"),
    "depth": _any("실제로 펼친 홉 수"),
    "nodes": _any("닿은 문서 slug 목록"),
    "edges": _any("관계 목록 — subject_slug · predicate · object_slug · hop …"),
    "sentences": {"type": "array", "items": {"type": "string"}, "description": "홉마다 읽기 쉬운 한 문장"},
    "summary": {"type": "string", "description": "수 요약 한 줄"},
}, ("root", "depth", "nodes", "edges", "sentences", "summary"))

_SEARCH_HITS = _list_out("검색 결과(점수 차례)", {
    "slug": _any("문서 slug"),
    "title": _any("제목"),
    "snippet": _any("맞은 곳 앞뒤 글"),
    "highlights": _any("맞은 낱말 표시"),
    "updated_at": _any("마지막 고친 때"),
    "tags": _any("태그"),
    "author": _any("지은이"),
})
_KNOWLEDGE_HITS = _list_out("시스템 지식 조각", {
    "id": _any("조각 id"),
    "kind": _any("lat · guide · doc · archive"),
    "area": _any("영역"),
    "doc_path": _any("원문 경로"),
    "heading": _any("절 제목"),
    "snippet": _any("맞은 곳 앞뒤 글"),
})
_TERM = _obj_out("GlossaryTerm", "승인된 용어", {
    "term": _any("용어"),
    "definition": _any("승인된 정의"),
    "domain": _any("분야"),
    "term_en": _any("영문"),
    "aliases": _any("별칭"),
    "related_doc_count": _any("이 용어가 나오는 문서 수"),
})
_GLOSSARY = _obj_out("GlossaryPage", "용어 목록", {
    "items": _any("용어 목록 — term · definition · domain …"),
    "total": _any("조건에 맞는 전체 수(돌려준 수보다 클 수 있다)"),
    "page": _any("쪽 번호(늘 1 — 이 도구는 첫 쪽만 돌려준다)"),
    "size": _any("쪽 크기"),
})
_BACKLINKS = _list_out("이 문서를 가리키는 문서", {
    "slug": _any("가리키는 문서 slug"),
    "title": _any("제목"),
    "sections_referenced": _any("가리키는 섹션 수"),
    "anchor": _any("가리키는 자리"),
})
_EXPORTED = _obj_out("ExportedFile", "내보낸 파일", {
    "path": _f("string", "저장한 경로 — http(게이트웨이) 모드는 저장하지 않아 null"),
    "size": _f("integer", "바이트 수"),
    "format": _f("string", "형식"),
    "artifact_id": _f("string", "서버에 남은 내보내기 산출물 id"),
    "download_url": _f("string", "받는 주소(MX 백서 화면과 같은 출처의 상대 경로)"),
}, ("path", "size", "format", "artifact_id", "download_url"))

_WIKI_INDEX = Annotated[str, Field(description="위키 목록 마크다운 — '## 갈래(key) — 수' 아래 '- [[slug|제목]] — 요약', 넘친 갈래는 '… 그 밖 N'")]
_WIKI_FOUND = _obj_out("WikiSearch", "위키 검색 결과", {
    "pages": _any("문서 — slug · title · kind · via(entity · search)"),
    "entities": _any("물음에 든 엔티티 — id · name · type_key"),
})
_WIKI_PAGE = _obj_out("WikiPage", "위키 문서 한 장", {
    "slug": {"type": "string", "description": "문서 slug"},
    "title": _any("제목"),
    "kind": _any("문서 갈래(엔티티 · 사례 · 문답 …)"),
    "managed": _any("위키가 짓는 문서면 true"),
    "audience": _any("보이기 범위"),
    "entity": _any("이 문서의 엔티티(있으면)"),
    "sections": {"type": "array", "description": "절(문서 차례)", "items": {
        "type": "object", "additionalProperties": True, "properties": {
            "title": _f("string", "절 제목"),
            "blocks": {"type": "array", "description": "블록(컨테이너 안까지)", "items": {
                "type": "object", "additionalProperties": True, "properties": {
                    "id": _f("string", "블록 id — wiki_propose 의 block_id · wiki_fileback 근거로"),
                    "type": _f("string", "블록 유형"),
                    "text": _f("string", "문단 · 콜아웃은 본문(1,500자까지), 나머지는 한 줄 요지"),
                    "truncated": {"type": "boolean", "description": "본문을 1,500자에서 잘랐으면 true(없으면 자르지 않음)"},
                    "cites": _any("근거 — short(원천 짧은 id) · title · locator · quote"),
                }}},
        }}},
}, ("slug", "sections"))
_WIKI_SOURCE = _obj_out("WikiSource", "원천 한 건(API 그대로)", {
    "id": _any("원천 id"),
    "kind": _any("원천 종류"),
    "payload": _any("본문"),
})
_ENTITY_PICK = {"type": "object", "additionalProperties": True, "properties": {
    "id": _f("string", "엔티티 id — wiki_entity(id=…) 로 한 건을 읽는다"),
    "name": _f("string", "이름"),
    "type_key": _f("string", "유형 key"),
    "type_label": _f("string", "유형 이름"),
    "pages": _any("볼 수 있는 위키 문서 — slug · title"),
    "score": _f("number", "글자가 비슷한 정도(0 ~ 1, near 에만)"),
}}
_WIKI_ENTITY = _obj_out("WikiEntity", "엔티티 판정과 위키 관계", {
    "verdict": _f("string", "판정 — exact(하나로 정해짐) · candidates(여럿 — 고르지 말고 물을 것) · none(없음)",
                  enum=["exact", "candidates", "none", None]),
    "via": _f("string", "무엇으로 맞았나 — id · ext(외부 id) · name · alias · key(구두점까지 뺀 이름) · contains(들어 있음)"),
    "entity": _any("엔티티 — 이름 · 별칭 · 유형 · 문서(pages) …, exact 일 때만(그 밖은 null)"),
    "candidates": {"type": ["array", "null"], "description": "후보(candidates 일 때 — 앞 10 개, 고르지 말고 사람에게 물을 것)",
                   "items": _ENTITY_PICK},
    "count": _f("integer", "판정에 걸린 엔티티 수"),
    "say": _f("string", "다음에 할 일 한 줄"),
    "why": _f("string", "none 의 까닭 — no_match · unknown_type · empty_type · empty"),
    "near": {"type": ["array", "null"], "description": "none 일 때 글자가 비슷한 짐작(후보가 아니다 — 사람이 맞다고 하면 그 id 를 쓴다)",
             "items": _ENTITY_PICK},
    "relations": {"type": "array", "description": "위키 관계(깊이 1)", "items": {
        "type": "object", "additionalProperties": True, "properties": {
            "subject": _f("string", "주어 문서 slug"),
            "predicate": _f("string", "술어"),
            "predicate_key": _f("string", "술어 key"),
            "object": _f("string", "목적어 문서 slug"),
        }}},
    "note": _f("string", "못 찾았을 때 까닭(none 일 때만)"),
}, ("entity", "relations"))
_WIKI_GRAPH = _obj_out("WikiGraph", "위키 관계 이웃", {
    "root": {"type": "string", "description": "시작 문서"},
    "nodes": {"type": "array", "items": {"type": "string"}, "description": "닿은 문서 slug"},
    "edges": {"type": "array", "description": "위키 관계", "items": {
        "type": "object", "additionalProperties": True, "properties": {
            "subject": _f("string", "주어 문서 slug"),
            "predicate": _f("string", "술어"),
            "predicate_key": _f("string", "술어 key"),
            "object": _f("string", "목적어 문서 slug"),
        }}},
}, ("root", "nodes", "edges"))
_WIKI_ANSWER = _obj_out("WikiAnswer", "위키의 답(API 그대로)", {
    "answer": _any("답 — 근거마다 [n] 각주"),
    "citations": _any("각주 — n · slug · title · section · block_id · sources (wiki_fileback 에 그대로)"),
    "miss": _any("위키에 답이 없으면 true"),
    "question_id": _any("답이 없을 때 남긴 질문 id"),
    "pages": _any("읽은 문서"),
    "scope": _any("읽은 근거 모두의 보이기 범위 — wiki_fileback 의 audience 로"),
})
_WIKI_LOG = Annotated[list[str], WithJsonSchema({"type": "array", "description": "최근 기록(새것 먼저)", "items": {
    "type": "string", "description": "'[YYYY-MM-DD HH:MM] op | 제목'"}})]
_WIKI_LINT = _obj_out("WikiLint", "열린 결함", {
    "last_run": _any("마지막 점검 때"),
    "by_rule": _any("규칙별 열린 결함 수"),
    "total": _any("조건에 맞는 전체 수(돌려준 수보다 클 수 있다)"),
    "findings": {"type": "array", "description": "결함(돌려준 만큼)", "items": {
        "type": "object", "additionalProperties": True, "properties": {
            "rule": _f("string", "규칙"),
            "severity": _f("string", "심각도"),
            "title": _f("string", "한 줄 설명"),
            "status": _f("string", "상태"),
            "docs": {"type": "array", "items": {"type": ["string", "null"]}, "description": "걸린 문서 slug"},
            "question_id": _f("string", "남긴 질문 id(있으면)"),
        }}},
}, ("last_run", "by_rule", "total", "findings"))
_WIKI_QUESTIONS = _list_out("위키 질문", {
    "id": _any("질문 id"),
    "text": _any("물음"),
    "status": _any("상태"),
    "asked_count": _any("물은 수"),
    "mine": _any("내가 물었으면 true"),
})
_WIKI_SOURCE_IN = _obj_out("SubmittedSource", "들인 원천(API 그대로)", {
    "id": _any("원천 id"),
    "short": _any("짧은 id(근거 표기에 쓰는 src_…)"),
    "dedup": _any("같은 원천이 이미 있어 그것을 돌려줬으면 true"),
    "doc_slug": _any("들여서 생긴 · 고친 문서"),
    "ingest_state": _any("들이기 상태"),
})
_WIKI_FILED = _obj_out("FiledAnswer", "남긴 문답(API 그대로)", {
    "id": _any("원천 id"),
    "short": _any("짧은 id"),
    "dedup": _any("같은 문답이 있어 그것을 돌려줬으면 true"),
    "audience": _any("실제로 남긴 보이기 범위"),
    "ingest_state": _any("들이기 상태"),
})
_WIKI_PROPOSAL = _obj_out("WikiProposal", "제안(API 그대로)", {
    "id": _any("제안 id"),
    "short": _any("짧은 id"),
    "status": _any("검토 상태"),
    "validation": _any("서버 검증 결과 — 근거 · 숫자 맞춤 등"),
})
_WIKI_QUESTION = _obj_out("WikiQuestion", "남긴 질문(API 그대로)", {
    "id": _any("질문 id"),
    "asked_count": _any("물은 수"),
    "created": _any("새로 만들었으면 true(같은 물음이 있으면 false)"),
    "audience": _any("보이기 범위"),
})

# ── 인자 꼴(여러 도구가 함께 쓰는 것) ──────────────────────────────────
_Slug = Annotated[str, Field(description="문서 slug — list_documents · search_documents · wiki_search 결과의 slug 그대로(소문자 · 숫자 · 한글 · 하이픈)")]
_SectionId = Annotated[str, Field(description="섹션 id — get_document_outline 의 sections[].id(하위 섹션도 같은 목록에 평탄하게 있다)")]
_BlockId = Annotated[str, Field(description="블록 id — get_document_outline 의 sections[].blocks[].id. 탭 · 열 같은 컨테이너 안의 블록 id 는 get_section 으로 본다")]
_AfterBlockId = Annotated[str | None, Field(description="이 블록 바로 뒤에 둔다 — 같은 섹션의 최상위 블록 id. 비우면(null) 섹션 맨 뒤")]
_ImageFilename = Annotated[str, Field(description="파일 이름(경로 없이) — 저장 이름에 쓰이고 확장자가 형식을 정한다(png · jpg · jpeg · gif · webp — svg 는 서버가 저장하지 못한다)")]

# packages/shared/schemas/document.json 의 Block.oneOf 차례. 키 구조는 스키마에 적기만 한다 — 실제 검증은 전송 전 로컬 schema
# (schema_validate)가 블록 유형별로 한다.
_BLOCK_TYPES = [
    "paragraph", "heading-4", "list", "quote", "callout", "code", "math", "table", "kpi-cards", "chart", "gantt", "flow",
    "org-chart", "iframe", "video", "image", "gallery", "file", "doc-link-card", "glossary-ref", "columns", "tabs",
    "accordion", "data-source", "dashboard-embed", "calculator", "whiteboard", "form", "pdf", "quiz", "image-annotation",
    "spreadsheet", "bibliography", "spacer", "figure-index", "pivot-table", "slicer", "timeline",
]
_BLOCK_TYPE_SCHEMA = {"type": "string", "enum": _BLOCK_TYPES, "description": "블록 유형 — 유형마다 필수 키가 다르다(query_rules)"}
_BlockIn = Annotated[dict[str, Any], Field(
    description=(
        "넣을 블록 DocumentJSON — {type, …유형별 키}. 예: {\"type\": \"paragraph\", \"text\": \"본문 **굵게**\"} · "
        "{\"type\": \"table\", \"headers\": [\"항목\", \"값\"], \"rows\": [[\"A\", \"1\"]]} · {\"type\": \"callout\", \"variant\": "
        "\"info\", \"title\": \"안내\", \"text\": \"…\"}. id 는 비우면 새로 짓는다. 유형별 키는 query_rules 로 찾는다"),
    json_schema_extra={"required": ["type"], "properties": {"type": _BLOCK_TYPE_SCHEMA,
                                                            "id": {"type": "string", "description": "블록 id(ULID) — 비우면 새로"}}},
)]
# 위키 보이기 범위 토큰 — 꼴은 적기만 한다(서버가 앞뒤 공백을 지운 뒤 검사하고, 내 토큰 안인지 · 근거보다 넓지 않은지도 본다).
_AUDIENCE_TOKEN = r"^(org|aff:[^\s,]{1,120}|plat:[a-z0-9][a-z0-9_.-]{0,63}|user:[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})$"
_AUDIENCE_ITEMS = {"items": {"type": "string", "pattern": _AUDIENCE_TOKEN}}
_CITE_SCHEMA = {"type": "object", "required": ["sid"], "properties": {
    "sid": {"type": "string", "description": "원천 짧은 id(src_…) — wiki_read 의 cites[].short"},
    "loc": {"type": "object", "description": "원천 안 위치(예 {\"page\": 3} · {\"row\": 12})"},
    "quote": {"type": "string", "description": "원천 글 그대로 인용(숫자는 원천 값 그대로)"},
}}
_NEW_BLOCK_SCHEMA = {"type": "object", "required": ["type"], "properties": {
    "type": {"type": "string", "enum": ["paragraph", "list", "table", "callout"], "description": "위키 제안이 넣을 수 있는 블록 유형"},
    "text": {"type": "string", "description": "paragraph · callout 본문"},
    "items": {"type": "array", "items": {"type": "string"}, "description": "list 항목"},
    "style": {"type": "string", "enum": ["bullet", "number"], "description": "list 꼴"},
    "headers": {"type": "array", "items": {"type": "string"}, "description": "table 머리"},
    "rows": {"type": "array", "items": {"type": "array", "items": {"type": "string"}}, "description": "table 줄"},
    "caption": {"type": "string", "description": "table 캡션"},
    "variant": {"type": "string", "enum": ["info", "warn", "tip", "danger"], "description": "callout 꼴"},
    "title": {"type": "string", "description": "callout 제목"},
}}
_PROPOSE_OPS = {"maxItems": 80, "items": {"oneOf": [
    {"type": "object", "required": ["op", "doc", "section", "block", "why"], "properties": {
        "op": {"const": "block.insert"}, "doc": {"type": "string", "description": "위키 문서 slug"},
        "section": {"type": "string", "description": "섹션 제목 또는 id"},
        "after": {"type": ["string", "null"], "description": "이 블록 id 뒤에(비우면 섹션 맨 뒤)"},
        "block": _NEW_BLOCK_SCHEMA, "cites": {"type": "array", "items": _CITE_SCHEMA}, "why": {"type": "string"}}},
    {"type": "object", "required": ["op", "doc", "block_id", "block", "why"], "properties": {
        "op": {"const": "block.update"}, "doc": {"type": "string"}, "block_id": {"type": "string"},
        "block": _NEW_BLOCK_SCHEMA, "cites": {"type": "array", "items": _CITE_SCHEMA}, "why": {"type": "string"}}},
    {"type": "object", "required": ["op", "doc", "block_id", "why"], "properties": {
        "op": {"const": "block.delete"}, "doc": {"type": "string"}, "block_id": {"type": "string"}, "why": {"type": "string"}}},
]}}
_PROPOSE_RELATIONS = {"maxItems": 40, "items": {"type": "object", "required": ["subject", "predicate", "object", "why"], "properties": {
    "subject": {"type": "string", "description": "주어 위키 문서 slug"},
    "predicate": {"type": "string", "description": "위키 술어 key(part-of · caused-by · tested-by …)"},
    "object": {"type": "string", "description": "목적어 위키 문서 slug"},
    "cites": {"type": "array", "items": _CITE_SCHEMA},
    "confidence": {"type": "number", "minimum": 0, "maximum": 1, "description": "확신(기본 0.8)"},
    "why": {"type": "string", "description": "왜 이 관계인가"},
}}}
_ENVELOPE_SCHEMA = {"required": ["schema", "kind", "origin", "title", "captured_at", "audience", "sensitivity", "body"], "properties": {
    "schema": {"const": "mxwp-source/1"},
    "kind": {"type": "string", "enum": ["sim_result", "field_defect", "qa", "deliberation", "report", "card", "document",
                                        "correction", "inquiry_answer", "note"], "description": "원천 종류 — body 꼴이 종류마다 다르다"},
    "origin": {"type": "object", "required": ["system", "ref"], "properties": {
        "system": {"type": "string", "enum": ["stepforge", "dynaforge", "stcx", "ste", "signalforge", "plm-defect", "hwax-risk",
                                              "material-twin", "hwax-portal", "report-archive", "aidatahub", "mxwp", "human"]},
        "ref": {"type": "string", "description": "그 시스템 안의 id(1 ~ 300자)"},
        "rev": {"type": "string", "description": "판(60자까지)"},
        "url": {"type": "string", "description": "'/' 로 시작하는 상대 주소"}}},
    "title": {"type": "string", "description": "원천 제목(1 ~ 300자)"},
    "captured_at": {"type": "string", "description": "생긴 때(시간대가 있는 ISO 8601)"},
    "audience": {"type": "array", **_AUDIENCE_ITEMS, "description": "보이기 범위 토큰(내 토큰 안에서)"},
    "sensitivity": {"type": "string", "enum": ["public", "internal", "restricted"]},
    "body": {"type": "object", "description": "종류별 본문"},
    "owner": {"type": "object", "description": "{email}"},
    "subject_hints": {"type": "array", "description": "[{type, name, ext}] — 이 원천이 다루는 엔티티 힌트"},
    "attachments": {"type": "array", "description": "[{name, mime, upload_id}]"},
}}
_WikiAudience = Annotated[list[str] | None, Field(
    description="보이기 범위 토큰 — org(모두) · aff:<소속> · plat:<플랫폼 열쇠> · user:<uuid>(그리고로 묶인다). 비우면 기본값",
    json_schema_extra={"anyOf": [{"type": "array", **_AUDIENCE_ITEMS}, {"type": "null"}]},
)]

_BlockPatch = Annotated[dict[str, Any], Field(
    description=(
        "바꿀 키만 — 지금 블록에 병합된다(예: {\"text\": \"고친 본문\"} · {\"caption\": \"새 캡션\"}). type 을 다른 유형으로 "
        "바꾸려면 그 유형의 완전한 블록을 보낸다. id 는 무시된다(block_id 가 정한다)"),
    json_schema_extra={"properties": {"type": _BLOCK_TYPE_SCHEMA}},
)]

# The FastMCP instance, stashed by build_server() so per-request helpers can
# reach the active request context (http mode). None until build_server runs.
_MCP: FastMCP | None = None

# 뜰 때 위키 켜짐을 몰라(API 에 닿지 않음) 미뤄 둔 wiki_* — (함수, mcp.tool 인자). `_open_wiki` 가 싣고 비운다.
_WIKI_HELD: list[tuple[Any, dict[str, Any]]] = []
_WIKI_RECHECK_S = 10.0

# Resolved on startup; refers to the directory holding chunks.jsonl + index files.
_rag_dir: Path | None = None
_chunks_cache: dict[str, Chunk] | None = None
_retriever_cache: dict[str, Retriever] = {}
_system_prompt_path: Path | None = None


def _default_rag_dir() -> Path:
    # When frozen by PyInstaller, sys._MEIPASS points at the bundle root; the
    # rag/ folder is shipped alongside the binary in either case.
    base = Path(getattr(sys, "_MEIPASS", "")) if getattr(sys, "frozen", False) else Path(__file__).resolve().parent.parent
    return base / "rag"


def _default_system_prompt() -> Path:
    base = Path(getattr(sys, "_MEIPASS", "")) if getattr(sys, "frozen", False) else Path(__file__).resolve().parent.parent
    return base / "llm-system-prompt.md"


# ── local sibling modules (mcp-SDK name clash dodge) ───────────────


def _local_module(name: str) -> Any:
    """Load mcp/<name>.py under a private alias (frozen build: bare import)."""
    alias = f"_mxwp_{name}"
    if alias in sys.modules:
        return sys.modules[alias]
    path = Path(__file__).resolve().parent / f"{name}.py"
    if path.exists():
        spec = importlib.util.spec_from_file_location(alias, path)
        assert spec is not None and spec.loader is not None
        mod = importlib.util.module_from_spec(spec)
        sys.modules[alias] = mod
        spec.loader.exec_module(mod)
        return mod
    # PyInstaller stage: api_client / schema_validate are flat hiddenimports.
    return importlib.import_module(name)


def _api() -> Any:
    return _local_module("api_client")


def _schema() -> Any:
    return _local_module("schema_validate")


def _request_bearer_token() -> str | None:
    """현재 HTTP 요청의 `Authorization: Bearer …` 에서 토큰 추출.

    stdio 모드(활성 요청 컨텍스트 없음)에서는 예외가 나므로 None 을 돌려
    env 토큰 경로로 떨어뜨린다. RA `_forward_headers` 의 stdio-안전 미러.
    """
    if _MCP is None:
        return None
    try:
        req = _MCP.get_context().request_context.request
    except Exception:
        return None
    if req is None:
        return None
    auth = req.headers.get("authorization")
    if not auth:
        return None
    scheme, _, value = auth.partition(" ")
    if scheme.lower() != "bearer" or not value.strip():
        return None
    return value.strip()


# 게이트웨이가 위임 호출에 싣는 소속 · 플랫폼 증명(docs/llm-wiki CONTRACTS §9). http 모드에서 받은 그대로 API 로 넘긴다 —
# 서명은 API 가 위임 비밀로 검증하므로(위조 · 만료 · 다른 이메일은 API 가 무시한다) 여기서는 거르지 않는다. 이 넷 밖은 넘기지 않는다.
_FORWARD_HEADERS = ("x-heax-user-affiliation", "x-heax-aff-proof", "x-heax-user-plat", "x-heax-plat-proof")


def _request_forward_headers() -> dict[str, str]:
    """현재 HTTP 요청에 실린 증명 머리글(있는 것만). stdio(요청 컨텍스트 없음)면 빈 사전."""
    if _MCP is None:
        return {}
    try:
        req = _MCP.get_context().request_context.request
    except Exception:
        return {}
    if req is None:
        return {}
    return {name: value for name in _FORWARD_HEADERS if (value := req.headers.get(name))}


def _make_client() -> Any:
    """Tests monkeypatch this to inject a fake-transport client.

    http 모드면 요청별 Bearer 토큰과 증명 머리글을, 없으면 env MXWP_API_TOKEN 을 쓴다
    (stdio 경로는 요청 컨텍스트가 없어 항상 env 토큰 · 머리글 없음 — 기존 동작 불변).
    """
    api = _api()
    token = _request_bearer_token() or os.environ.get("MXWP_API_TOKEN", "")
    return api.MxwpClient(
        os.environ.get("MXWP_API_URL", api.DEFAULT_API_URL), token,
        extra_headers=_request_forward_headers(),
    )


def _require_token(client: Any) -> None:
    if not getattr(client, "token", ""):
        raise RuntimeError(_api().TOKEN_HELP)


def _raise_block_errors(errors: list[dict[str, str]]) -> None:
    lines = "; ".join(f"{e['path']}: {e['message']}" for e in errors)
    raise RuntimeError(
        f"block schema 검증 실패 (API 호출 안 함) — {lines}. "
        "block JSON 작성법은 query_rules / mxwp_system_prompt 참조."
    )


# ── DocumentJSON helpers (read-side) ───────────────────────────────


_HINT_LEN = 40
_WIKI_TEXT_MAX = 1500  # wiki_read 가 싣는 문단 · 콜아웃 본문 — 넘으면 truncated 를 단다

# 컨테이너 block 안의 중첩 blocks 위치: columns(list[list]), tabs[].blocks,
# items[].blocks (accordion), cells[].blocks (sparse table).
def _iter_blocks(blocks: list[Any]) -> Any:
    for b in blocks or []:
        if not isinstance(b, dict):
            continue
        yield b
        for col in b.get("columns") or []:
            if isinstance(col, list):
                yield from _iter_blocks(col)
        for tab in b.get("tabs") or []:
            if isinstance(tab, dict):
                yield from _iter_blocks(tab.get("blocks") or [])
        for it in b.get("items") or []:
            if isinstance(it, dict):
                yield from _iter_blocks(it.get("blocks") or [])
        for cell in b.get("cells") or []:
            if isinstance(cell, dict):
                yield from _iter_blocks(cell.get("blocks") or [])


def _walk_sections(sections: list[Any]) -> Any:
    for sec in sections or []:
        if not isinstance(sec, dict):
            continue
        yield sec
        yield from _walk_sections(sec.get("subsections") or [])


def _block_hint(b: dict[str, Any]) -> str:
    t = b.get("type")
    text: Any = ""
    if t == "code":
        text = b.get("language") or ""
    elif t == "list":
        items = b.get("items") or []
        text = items[0] if items else ""
    elif t == "table":
        text = b.get("caption") or " | ".join(
            str(h) for h in (b.get("headers") or [])[:4]
        )
    elif t == "image":
        text = b.get("caption") or b.get("alt") or ""
    elif t == "chart":
        text = b.get("title") or b.get("chartType") or ""
    else:
        for key in ("title", "caption", "label", "text", "term", "expression",
                    "field", "src", "endpoint", "name"):
            v = b.get(key)
            if isinstance(v, str) and v:
                text = v
                break
    s = str(text).replace("\n", " ").strip()
    return s[:_HINT_LEN]


def _slugify(title: str) -> str:
    """schema 의 Slug 패턴 (소문자 ASCII/숫자/하이픈/한글) 에 맞춰 변환."""
    out: list[str] = []
    for ch in title.strip().lower():
        if ch.isascii() and (ch.isalnum()) or "가" <= ch <= "힣" or ch == "-":
            out.append(ch)
        elif ch in (" ", "_", "."):
            out.append("-")
    slug = "".join(out).strip("-")
    while "--" in slug:
        slug = slug.replace("--", "-")
    return slug[:100]


# import kind ↔ 확장자 ↔ multipart content-type.
_IMPORT_KINDS: dict[str, tuple[str, str]] = {
    "docx": ("docx", "application/vnd.openxmlformats-officedocument.wordprocessingml.document"),
    "pptx": ("pptx", "application/vnd.openxmlformats-officedocument.presentationml.presentation"),
    "xlsx": ("xlsx", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"),
    "pdf": ("pdf", "application/pdf"),
}

_IMAGE_MIME: dict[str, str] = {
    "png": "image/png",
    "jpg": "image/jpeg",
    "jpeg": "image/jpeg",
    "gif": "image/gif",
    "webp": "image/webp",
    "svg": "image/svg+xml",
}

# base64 업로드 캡 — base64 바이트가 모델 출력 토큰을 그대로 소모하므로
# 작은 이미지로 제한 (초과 시 upload_image_from_url 이나 줄여 다시 올리기로 유도).
_IMAGE_BASE64_MAX_BYTES = 256 * 1024

# upload_image_bytes(게이트웨이) 가 받는 mime — svg 는 뺀다. API 가 Pillow 로 WebP 로 다시 굽는데 Pillow 는 svg 를 못 읽어
# finalize 가 422 를 낸다(extract_pptx_images 가 svg 를 건너뛰는 것과 같은 까닭).
_IMAGE_BYTES_MIME = frozenset({"image/png", "image/jpeg", "image/gif", "image/webp"})


def _resolve_import_kind(path: str, kind: str) -> tuple[str, str]:
    """(kind, content_type) — kind='auto' 면 확장자로 판정."""
    if kind and kind != "auto":
        if kind not in _IMPORT_KINDS:
            raise RuntimeError(
                f"지원하지 않는 kind {kind!r} — docx/pptx/xlsx/pdf 중 하나."
            )
        return _IMPORT_KINDS[kind]
    ext = Path(path).suffix.lower().lstrip(".")
    if ext not in _IMPORT_KINDS:
        raise RuntimeError(
            f"확장자로 형식을 판정할 수 없습니다 ({path!r}). "
            "kind 를 docx/pptx/xlsx/pdf 중 하나로 지정하세요."
        )
    return _IMPORT_KINDS[ext]


def _image_mime(path: str) -> str:
    ext = Path(path).suffix.lower().lstrip(".")
    if ext not in _IMAGE_MIME:
        raise RuntimeError(
            f"지원하지 않는 이미지 확장자 ({path!r}) — "
            f"{'/'.join(_IMAGE_MIME)} 중 하나."
        )
    return _IMAGE_MIME[ext]


def _summary_message(summary: dict[str, Any]) -> str:
    """summary dict 를 Claude 가 사용자에게 설명할 한 줄로 요약."""
    counts = ", ".join(
        f"{k} {v}" for k, v in summary.items()
        if k != "warnings" and isinstance(v, int)
    )
    warns = summary.get("warnings") or []
    parts: list[str] = []
    if counts:
        parts.append(counts)
    if warns:
        parts.append(f"경고 {len(warns)}건: " + " / ".join(str(w) for w in warns))
    return "; ".join(parts) if parts else "변환 완료"


def _load_chunks() -> dict[str, Chunk]:
    global _chunks_cache
    if _chunks_cache is not None:
        return _chunks_cache
    assert _rag_dir is not None
    path = _rag_dir / "chunks.jsonl"
    if not path.exists():
        raise RuntimeError(f"chunks.jsonl missing at {path}")
    by_id: dict[str, Chunk] = {}
    with path.open("r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            c = Chunk.from_json_line(line)
            by_id[c.id] = c
    _chunks_cache = by_id
    return by_id


def _get_retriever(backend: str) -> Retriever:
    if backend in _retriever_cache:
        return _retriever_cache[backend]
    assert _rag_dir is not None
    if backend == "bm25":
        path = _rag_dir / "bm25.json"
        if not path.exists():
            raise RuntimeError(
                "backend 'bm25' has no index — run mxwp-rules index --backend bm25"
            )
        r: Retriever = BM25Retriever()
        r.load(_rag_dir)
    elif backend == "st":
        if not (_rag_dir / "embeddings.npz").exists():
            raise RuntimeError(
                "backend 'st' has no index — run mxwp-rules index --backend st"
            )
        from rag._st import STRetriever  # heavy import, lazy
        r = STRetriever()
        r.load(_rag_dir)
    elif backend == "openai":
        if not (_rag_dir / "embeddings.npz").exists():
            raise RuntimeError(
                "backend 'openai' has no index — run mxwp-rules index --backend openai"
            )
        from rag._openai import OpenAIRetriever  # heavy import, lazy
        r = OpenAIRetriever()
        r.load(_rag_dir)
    else:
        raise ValueError(f"unknown backend {backend!r}; expected one of: st, bm25, openai")
    _retriever_cache[backend] = r
    return r


# ── server build ───────────────────────────────────────────────────


def build_server(*, http: bool = False, wiki: bool | None = True) -> FastMCP:
    """Construct the FastMCP server with tool/resource/prompt registered.

    Factored out so tests can instantiate without touching argparse / stdio.
    """
    global _MCP
    mcp = FastMCP("mxwp-rag", **_STATELESS)
    # http 모드는 게이트웨이로 여럿이 부르는 서버다 — 서버 쪽 경로를 읽는 도구(import_file · upload_image · extract_pptx_images)를
    # 싣지 않는다. 그 경로는 부른 사람의 PC 가 아니라 서버 컨테이너(운영 계정 홈 · /tmp · /workspace)라, 다른 플랫폼의 파일을
    # 읽어 문서로 옮기거나 있는지 떠볼 수 있었다(10-27 cae00 요청 MW-02). PC 파일은 RA prepare_upload 길로 올린다.
    # 위키가 꺼진 박스(wiki=False — main 이 /wiki/health 로 본다)는 wiki_* 를 싣지 않는다(MW-01). 모름(None)이면 정의만 모아 두고
    # 켜짐을 확인한 뒤 `_open_wiki` 가 싣는다(10-30 MW-01 다시).
    def _skip(**_kw: Any) -> Any:
        return lambda f: f

    def _hold(**kw: Any) -> Any:
        def deco(f: Any) -> Any:
            _WIKI_HELD.append((f, kw))
            return f
        return deco
    local_tool = _skip if http else mcp.tool
    # 게이트웨이(서버 쪽 호출자) 전용 도구는 http 모드에만 — stdio 의 모델이 base64 256KB 캡을 비켜 가는 길이 되지 않게(11-02).
    gateway_tool = mcp.tool if http else _skip
    wiki_tool = mcp.tool if wiki else (_hold if wiki is None else _skip)
    _WIKI_HELD.clear()
    _MCP = mcp

    @mcp.tool(
        name="query_rules",
        **_hints(read=True),
        description=(
            "MX 백서 문서 작성 규칙(DocumentJSON 블록 꼴 · 위젯 38종의 필수 키 · docx/pptx 가져오기 규칙)을 자연어로 검색해 "
            "가까운 규칙 조각 k 개를 돌려준다. API 를 부르지 않고 이 서버에 실린 규칙 색인만 읽는다.\n\n"
            "언제 쓰나 — insert_block · update_block 에 넣을 block JSON 을 짓기 전에 그 유형의 키를 확인할 때(예: '차트 블록 "
            "series 꼴', '콜아웃 variant'), validate_block 이 낸 오류의 뜻을 찾을 때, 외부 LLM 이 가져오기용 docx 를 쓰는 법을 "
            "찾을 때. 위키 본문 · 플랫폼 설계 지식을 찾는 것이 아니다 — 문서 내용은 search_documents, 설계 지식은 "
            "search_knowledge 를 쓴다.\n\n"
            "돌려주는 꼴 — [{id, heading, score, text}] 점수 높은 차례. 조각 전문과 메타데이터는 자원 rag://chunks/{id} 로 읽는다. "
            "규칙 전체를 한 번에 읽으려면 prompt mxwp_system_prompt 를 쓴다."
        ),
    )
    def query_rules(
        query: Annotated[str, Field(description="찾을 규칙을 자연어로 — 한국어 · 영어 다 된다(예 '표 블록 headers rows', 'chart series')")],
        k: Annotated[int, Field(description="돌려줄 조각 수(1 ~ 50, 기본 5)", json_schema_extra={"minimum": 1, "maximum": 50})] = 5,
        backend: Annotated[Literal["bm25", "st", "openai"], Field(description=(
            "검색 백엔드 — bm25(낱말 색인, 기본 · 늘 있음) · st(문장 임베딩) · openai(OpenAI 임베딩). st · openai 는 임베딩 "
            "색인이 실린 배포에서만 되고, 없으면 색인 없음 오류를 낸다"))] = "bm25",
    ) -> _RULE_HITS:
        r = _get_retriever(backend)
        hits = r.query(query, k=k)
        return [
            {
                "id": h.chunk.id,
                "heading": h.chunk.heading,
                "score": h.score,
                "text": h.chunk.text,
            }
            for h in hits
        ]

    @mcp.resource(
        "rag://chunks/{chunk_id}",
        description="Full text + metadata of a single RAG chunk by id.",
        mime_type="application/json",
    )
    def read_chunk(chunk_id: str) -> str:
        chunks = _load_chunks()
        if chunk_id not in chunks:
            raise RuntimeError(f"chunk not found: {chunk_id}")
        c = chunks[chunk_id]
        return json.dumps(
            {
                "id": c.id,
                "source": c.source,
                "heading": c.heading,
                "text": c.text,
                "metadata": c.metadata,
            },
            ensure_ascii=False,
        )

    @mcp.prompt(
        name="mxwp_system_prompt",
        description="System prompt for LLMs producing MXWhitePaper-compatible docx files.",
    )
    def mxwp_system_prompt() -> str:
        assert _system_prompt_path is not None
        if not _system_prompt_path.exists():
            raise RuntimeError(f"system prompt missing at {_system_prompt_path}")
        return _system_prompt_path.read_text(encoding="utf-8")

    # ── document read tools ─────────────────────────────────────────

    @mcp.tool(
        name="list_documents",
        **_hints(read=True),
        description=(
            "MX 백서(사내 기술 백서 위키)의 게시된 문서 목록을 최근 고친 차례로 돌려준다. q 를 주면 제목 · 요약에 그 글자가 든 "
            "문서만 남긴다(부분 일치, 본문은 보지 않는다).\n\n"
            "언제 쓰나 — 문서 slug 를 모를 때 제목으로 찾거나, 최근에 바뀐 문서를 훑을 때. 주제어로 본문까지 찾으려면 "
            "search_documents(전문 검색), AI 위키 문서를 찾으려면 wiki_search 를 쓴다. 찾은 slug 는 get_document_outline 으로 "
            "구조를 읽고 get_section · get_block 으로 본문을 읽는다.\n\n"
            "돌려주는 꼴 — [{slug, title, part, updated_at}]. 내가 볼 수 있는 문서만, 초안(draft)은 빠진다. 한 번에 최대 limit "
            "개(1 ~ 100)이고 다음 쪽은 없다 — limit 개가 다 차면 q 를 좁혀 다시 부른다."
        ),
    )
    def list_documents(
        q: Annotated[str, Field(description="제목 · 요약에서 찾을 글자(부분 일치). 비우면 거르지 않는다")] = "",
        limit: Annotated[int, Field(ge=1, le=100, description="돌려줄 최대 수(1 ~ 100, 기본 20)")] = 20,
    ) -> _DOC_LIST:
        items = _make_client().list_documents(q=q, limit=limit)
        return [
            {
                "slug": it.get("slug"),
                "title": it.get("title"),
                "part": it.get("part_id"),
                "updated_at": it.get("updated_at"),
            }
            for it in items
        ]

    @mcp.tool(
        name="get_document_outline",
        **_hints(read=True),
        description=(
            "MX 백서 문서 한 장의 구조 지도를 돌려준다 — 섹션 트리를 문서 차례로 평탄하게 펴고, 섹션마다 최상위 블록의 id · "
            "유형 · 한 줄 요지(40자)만 싣는다. 본문 전체를 싣지 않아 큰 문서도 가볍다.\n\n"
            "언제 쓰나 — 문서를 읽거나 고치기 전에 늘 먼저 부른다. 여기서 얻은 section_id 를 get_section · insert_block · "
            "move_block · insert_image_block 에, block_id 를 get_block · update_block · delete_block 에 넘긴다. 블록 전문이 "
            "필요하면 get_block(블록 하나) 또는 get_section(섹션 하나)을 부른다. AI 위키 문서는 근거까지 싣는 wiki_read 가 낫다.\n\n"
            "돌려주는 꼴 — {title, etag, sections:[{id, number, title, blocks:[{id, type, hint}]}]}. 탭 · 열 · 아코디언 같은 "
            "컨테이너 블록 안의 블록은 목록에 없다(get_section 으로 본다). 볼 수 없는 문서 · 없는 slug 는 오류로 온다."
        ),
    )
    def get_document_outline(slug: _Slug) -> _OUTLINE:
        data, etag = _make_client().get_document(slug)
        content = data.get("content") or {}
        sections = []
        for sec in _walk_sections(content.get("sections") or []):
            sections.append(
                {
                    "id": sec.get("id"),
                    "number": sec.get("number") or "",
                    "title": sec.get("title"),
                    "blocks": [
                        {"id": b.get("id"), "type": b.get("type"), "hint": _block_hint(b)}
                        for b in (sec.get("blocks") or [])
                        if isinstance(b, dict)
                    ],
                }
            )
        return {"title": data.get("title"), "etag": etag, "sections": sections}

    @mcp.tool(
        name="get_section",
        **_hints(read=True),
        description=(
            "MX 백서 문서의 섹션 한 개를 DocumentJSON 그대로 돌려준다 — 그 섹션의 모든 블록 JSON(컨테이너 블록 안의 블록까지)과 "
            "하위 섹션. 첫 인자는 문서 slug 다. AI 데이터 허브 레코드(record_id)의 섹션이 아니다 — 그건 get_record_sections 다.\n\n"
            "언제 쓰나 — 섹션 하나를 통째로 읽어 요약 · 인용하거나, 고칠 블록의 전문과 앞뒤 맥락을 함께 볼 때, 컨테이너 블록 "
            "안의 블록 id 를 찾을 때. section_id 는 먼저 get_document_outline 으로 얻는다. 블록 하나만 필요하면 get_block 이 "
            "더 가볍다.\n\n"
            "돌려주는 꼴 — {id, title, level, blocks:[…], subsections?:[…]} — 블록 키는 유형마다 다르다(작성법은 query_rules). "
            "섹션이 없으면 'section not found' 오류다. 큰 섹션은 결과가 길어진다 — 필요한 블록만이면 get_block 을 쓴다."
        ),
    )
    def get_section(slug: _Slug, section_id: _SectionId) -> _SECTION:
        data, _etag = _make_client().get_document(slug)
        content = data.get("content") or {}
        for sec in _walk_sections(content.get("sections") or []):
            if sec.get("id") == section_id:
                return sec
        raise RuntimeError(f"section not found: {section_id}")

    @mcp.tool(
        name="get_block",
        **_hints(read=True),
        description=(
            "MX 백서 문서의 블록 한 개를 DocumentJSON 그대로 돌려준다 — 문단 글 · 표의 headers/rows · 차트의 data/series · 이미지의 "
            "imageId/caption 처럼 그 유형의 모든 키. 컨테이너 블록(탭 · 열 · 아코디언 · 표 칸) 안에 든 블록도 id 로 찾는다.\n\n"
            "언제 쓰나 — get_document_outline 의 한 줄 요지로 모자라 블록 전문이 필요할 때, update_block 으로 고치기 전에 지금 "
            "값을 볼 때. 섹션 전체가 필요하면 get_section 을 쓴다.\n\n"
            "돌려주는 꼴 — {id, type, …유형별 키}. 키 뜻과 작성법은 query_rules 로 찾는다. 블록이 없으면 'block not found' "
            "오류다(다른 사람이 지웠을 수 있다 — get_document_outline 을 다시 읽는다)."
        ),
    )
    def get_block(slug: _Slug, block_id: _BlockId) -> _BLOCK:
        data, _etag = _make_client().get_document(slug)
        content = data.get("content") or {}
        for sec in _walk_sections(content.get("sections") or []):
            for b in _iter_blocks(sec.get("blocks") or []):
                if b.get("id") == block_id:
                    return b
        raise RuntimeError(f"block not found: {block_id}")

    # ── document write tools (MXWP_API_TOKEN 필수) ──────────────────

    @mcp.tool(
        name="create_document",
        **_hints(read=False),
        description=(
            "MX 백서에 새 문서를 만든다 — 빈 '개요' 섹션 하나를 가진 초안(draft)이다. slug 를 비우면 제목으로 짓는다(소문자 · "
            "숫자 · 한글 · 하이픈).\n\n"
            "언제 쓰나 — 보고서 · 정리 문서를 새로 쓸 때 첫 단계. 만든 뒤 get_document_outline 으로 '개요' 섹션 id 를 얻어 "
            "insert_block 으로 본문을 채우고, 그림은 insert_image_block, 파일로 받으려면 export_document 를 이어 부른다. AI 위키 "
            "문서는 이 도구로 만들지 않는다 — 위키는 원천(wiki_submit_source)으로 짓는다.\n\n"
            "돌려주는 꼴 — {slug, url}. 같은 slug 가 이미 있으면 오류다(다른 slug 로 다시). 쓰기 권한(write scope) 토큰이 "
            "필요하다. 같은 인자로 다시 부르면 두 번째는 slug 충돌로 실패한다."
        ),
    )
    def create_document(
        title: Annotated[str, Field(description="문서 제목(화면 · 목록에 보이는 이름)")],
        slug: Annotated[str, Field(description="문서 slug(소문자 · 숫자 · 한글 · 하이픈, 100자까지). 비우면 제목으로 짓는다")] = "",
        part_slug: Annotated[str, Field(description="문서를 넣을 파트 slug(MX 백서 화면의 파트 목록). 비우면 파트 없음")] = "",
        summary: Annotated[str, Field(description="한두 문장 요약 — 목록 · 검색 결과에 보인다. 비워도 된다")] = "",
    ) -> _CREATED_DOC:
        client = _make_client()
        _require_token(client)
        api = _api()
        final_slug = slug or _slugify(title)
        if not final_slug:
            raise RuntimeError(
                "slug 를 만들 수 없습니다 — slug 인자를 직접 지정하세요 "
                "(소문자 ASCII/숫자/한글/하이픈)."
            )
        metadata: dict[str, Any] = {
            "division": "MX",
            # owners 는 minItems 1 — 실제 사용자 매핑은 서버가 못 찾으면
            # warnings 로만 표시하므로 placeholder 로 안전.
            "owners": ["mcp@local"],
            "tags": [],
            "confidentiality": "internal",
        }
        if part_slug:
            metadata["part"] = part_slug
        payload: dict[str, Any] = {
            "schema_version": "1.0",
            "id": api.new_ulid(),
            "slug": final_slug,
            "title": title,
            "metadata": metadata,
            "sections": [
                {"id": api.new_ulid(), "level": 1, "title": "개요", "blocks": []}
            ],
        }
        if summary:
            payload["summary"] = summary
        data, _etag = client.create_document(payload)
        return {"slug": data.get("slug"), "url": f"/docs/{data.get('slug')}"}

    @mcp.tool(
        name="insert_block",
        **_hints(read=False),
        description=(
            "MX 백서 문서의 한 섹션에 블록 하나를 넣는다 — 문단 · 표 · 차트 · 콜아웃 · 코드 등 38개 유형. after_block_id 를 "
            "주면 그 뒤에, 비우면 섹션 맨 뒤에 둔다. 보내기 전에 블록을 문서 스키마로 검증해, 틀리면 API 를 부르지 않고 "
            "키 경로별 오류를 돌려준다(고쳐 다시 부른다).\n\n"
            "언제 쓰나 — 문서 본문을 쓸 때. section_id · after_block_id 는 get_document_outline 에서 얻는다. 블록 꼴은 "
            "query_rules 로 찾고, 넣기 전에 validate_block 으로 미리 볼 수 있다. 그림은 insert_image_block, 있는 블록 고치기는 "
            "update_block, 옮기기는 move_block 이다. AI 위키 문서에는 넣을 수 없다 — wiki_propose 로 제안한다.\n\n"
            "돌려주는 꼴 — {block_id}. 문서 판(ETag)은 이 도구가 스스로 받아 보낸다. 그 사이 다른 사람이 문서를 고쳤으면 "
            "'다시 읽고 재시도' 오류다 — 한 번 다시 부르면 된다. 같은 블록을 두 번 부르면 두 개가 들어간다. 쓰기 권한(write "
            "scope) 토큰이 필요하다."
        ),
    )
    def insert_block(
        slug: _Slug,
        section_id: _SectionId,
        block: _BlockIn,
        after_block_id: _AfterBlockId = None,
    ) -> _BLOCK_ID:
        client = _make_client()
        _require_token(client)
        if isinstance(block, dict) and not block.get("id"):
            block = {**block, "id": _api().new_ulid()}
        errors = _schema().validate_block(block)
        if errors:
            _raise_block_errors(errors)
        _data, etag = client.get_document(slug)
        data, _new_etag = client.insert_block(
            slug, section_id, block, after_block_id or None, etag
        )
        return {"block_id": data.get("block_id") or block.get("id")}

    @mcp.tool(
        name="update_block",
        **_hints(read=False, destructive=True, idempotent=True),
        description=(
            "MX 백서 문서의 블록 하나를 고친다 — 보낸 키만 지금 블록에 병합한다(예: text 만 보내면 글만 바뀐다). type 을 다른 "
            "유형으로 바꾸려면 그 유형의 완전한 블록을 보낸다. 병합한 결과를 보내기 전에 문서 스키마로 검증해, 틀리면 API 를 "
            "부르지 않고 키 경로별 오류를 돌려준다.\n\n"
            "언제 쓰나 — 문단 글 · 표 값 · 캡션 · 차트 데이터를 바꿀 때. block_id 는 get_document_outline, 지금 값은 get_block "
            "으로 본다. 새 블록은 insert_block, 지우기는 delete_block, 자리 옮기기는 move_block 이다. AI 위키 문서는 고칠 수 "
            "없다 — wiki_propose 로 제안한다.\n\n"
            "돌려주는 꼴 — {ok, version}(고친 뒤 문서 판). 예전 값은 덮인다(문서 판 기록으로만 되돌린다). 문서 판(ETag)은 "
            "스스로 받아 보내고, 그 사이 다른 사람이 고쳤으면 '다시 읽고 재시도' 오류다. 쓰기 권한(write scope) 토큰이 필요하다."
        ),
    )
    def update_block(slug: _Slug, block_id: _BlockId, block: _BlockPatch) -> _UPDATED:
        client = _make_client()
        _require_token(client)
        doc, etag = client.get_document(slug)
        content = doc.get("content") or {}
        current: dict[str, Any] | None = None
        for sec in _walk_sections(content.get("sections") or []):
            for b in _iter_blocks(sec.get("blocks") or []):
                if b.get("id") == block_id:
                    current = b
                    break
            if current:
                break
        if current is None:
            raise RuntimeError(f"block not found: {block_id}")
        new_type = block.get("type")
        if new_type and new_type != current.get("type"):
            # type 변경 = 서버의 full-replace 분기 — 완전한 block 필요.
            candidate = {**block, "id": block_id}
        else:
            candidate = {**current, **block, "id": block_id,
                         "type": current.get("type")}
        # 서버가 미지정 optional 을 null 로 돌려줄 수 있다 (e.g. meta: null) —
        # JSON schema 는 '키 없음' 만 허용하므로 null 키는 떨군다.
        candidate = {k: v for k, v in candidate.items() if v is not None}
        errors = _schema().validate_block(candidate)
        if errors:
            _raise_block_errors(errors)
        data, _new_etag = client.patch_block(slug, block_id, candidate, etag)
        return {"ok": True, "version": data.get("version")}

    @mcp.tool(
        name="delete_block",
        **_hints(read=False, destructive=True, idempotent=True),
        description=(
            "MX 백서 문서에서 블록 하나를 지운다. 컨테이너 블록(탭 · 열 · 아코디언)을 지우면 그 안의 블록도 함께 사라진다.\n\n"
            "언제 쓰나 — 잘못 넣은 블록 · 더는 필요 없는 블록을 걷어 낼 때. block_id 는 get_document_outline 으로 얻고, 지우기 "
            "전에 get_block 으로 맞는 블록인지 본다. 내용만 바꾸려면 update_block, 다른 섹션으로 보내려면 move_block 을 쓴다 — "
            "지우고 다시 넣지 않는다(블록 id 가 바뀌어 링크 · 근거가 끊긴다). AI 위키 문서의 블록은 wiki_propose 의 "
            "block.delete 로 제안한다.\n\n"
            "돌려주는 꼴 — {ok}. 되돌리기는 문서 판 기록으로만 된다. 이미 없는 블록이면 오류다. 문서 판(ETag)은 스스로 받아 "
            "보내고, 그 사이 다른 사람이 고쳤으면 '다시 읽고 재시도' 오류다. 쓰기 권한(write scope) 토큰이 필요하다."
        ),
    )
    def delete_block(slug: _Slug, block_id: _BlockId) -> _OK:
        client = _make_client()
        _require_token(client)
        _data, etag = client.get_document(slug)
        client.delete_block(slug, block_id, etag)
        return {"ok": True}

    @mcp.tool(
        name="move_block",
        **_hints(read=False, idempotent=True),
        description=(
            "MX 백서 문서의 블록 하나를 같은 섹션 안의 다른 자리나 다른 섹션으로 옮긴다. 블록 id 와 내용은 그대로라 링크 · "
            "근거가 끊기지 않는다. after_block_id 를 주면 그 블록 뒤에, 비우면 대상 섹션 맨 뒤에 둔다.\n\n"
            "언제 쓰나 — 문서 차례를 다시 짤 때, 잘못된 섹션에 넣은 블록을 옮길 때. block_id 와 섹션 id 는 "
            "get_document_outline 에서 얻는다. 지우고 다시 넣지(delete_block → insert_block) 말고 이것을 쓴다. 내용을 바꾸려면 "
            "update_block 이다.\n\n"
            "돌려주는 꼴 — {ok}. 같은 자리로 다시 옮기면 바뀌는 것이 없다. 문서 판(ETag)은 스스로 받아 보내고, 그 사이 다른 "
            "사람이 고쳤으면 '다시 읽고 재시도' 오류다. 쓰기 권한(write scope) 토큰이 필요하다."
        ),
    )
    def move_block(
        slug: _Slug,
        block_id: _BlockId,
        target_section_id: Annotated[str, Field(description="옮겨 갈 섹션 id — get_document_outline 의 sections[].id(같은 섹션이어도 된다)")],
        after_block_id: _AfterBlockId = None,
    ) -> _OK:
        client = _make_client()
        _require_token(client)
        _data, etag = client.get_document(slug)
        client.move_block(
            slug, block_id, target_section_id, after_block_id or None, etag
        )
        return {"ok": True}

    @mcp.tool(
        name="validate_block",
        **_hints(read=True),
        description=(
            "블록 JSON 하나를 MX 백서 문서 스키마로 검증만 한다 — API 를 부르지 않고 아무것도 저장하지 않는다. insert_block 과 "
            "같은 조건(id 를 비우면 새로 지은 셈 치고)으로 본다.\n\n"
            "언제 쓰나 — 차트 · 피벗 · 폼처럼 키가 많은 블록을 insert_block · update_block 으로 보내기 전에 미리 맞춰 볼 때, "
            "여러 블록을 차례로 다듬을 때. 오류의 뜻이나 그 유형의 올바른 꼴은 query_rules 로 찾는다. insert_block 도 보내기 "
            "전에 같은 검증을 하므로 한 번에 넣을 블록이면 바로 insert_block 을 불러도 된다.\n\n"
            "돌려주는 꼴 — {valid, errors:[{path, message}]}. path 는 틀린 키의 JSON 경로(예 '/data/series/0/values'), message "
            "는 무엇이 틀렸나. 맞으면 errors 는 빈 목록이다."
        ),
    )
    def validate_block(block: _BlockIn) -> _VALIDATION:
        # insert_block 이 id 를 자동 생성하므로, 없으면 같은 조건으로 검증.
        if isinstance(block, dict) and not block.get("id"):
            block = {**block, "id": _api().new_ulid()}
        errors = _schema().validate_block(block)
        return {"valid": not errors, "errors": errors}

    # ── file / image 도구 (MXWP_API_TOKEN 필수) ─────────────────────

    @local_tool(
        name="import_file",
        **_hints(read=False),
        description=(
            "이 PC 의 docx · pptx · xlsx · pdf 파일을 MX 백서 문서(위젯 포함 DocumentJSON)로 바꾼다. save=true(기본)면 바꾼 "
            "결과를 새 문서로 저장해 slug 를 돌려주고, save=false 면 저장하지 않고 구조 요약만 돌려준다.\n\n"
            "언제 쓰나 — 사용자가 'Word 파일을 백서로 만들어 줘'처럼 파일을 줄 때. 표 · 차트 · 콜아웃 같은 위젯 표시는 가져오기 "
            "규칙대로 블록이 된다(규칙은 query_rules). 그림만 뽑으려면 extract_pptx_images, 이미지 한 장은 upload_image, 빈 "
            "문서부터 쓰려면 create_document 다.\n\n"
            "돌려주는 꼴 — {slug?, title, summary, sections, message}. summary 는 형식별 분배 수와 warnings, message 는 그것을 "
            "한 줄로 — 사용자에게 그대로 알린다. 저장하면 매번 새 문서가 생긴다. 쓰기 권한(write scope) 토큰이 필요하다."
        ),
    )
    def import_file(
        path: Annotated[str, Field(description="이 PC 의 파일 경로(절대 경로 권장)")],
        kind: Annotated[Literal["auto", "docx", "pptx", "xlsx", "pdf"], Field(description="파일 형식 — auto(기본)면 확장자로 정한다")] = "auto",
        save: Annotated[bool, Field(description="true(기본)면 새 문서로 저장, false 면 저장 없이 구조 요약만")] = True,
    ) -> _IMPORTED:
        client = _make_client()
        _require_token(client)
        resolved_kind, content_type = _resolve_import_kind(path, kind)
        p = Path(path)
        if not p.is_file():
            raise RuntimeError(f"파일을 찾을 수 없습니다: {path}")
        content = p.read_bytes()
        document, summary, _meta = client.import_file(
            resolved_kind,
            filename=p.name,
            content=content,
            content_type=content_type,
        )
        out: dict[str, Any] = {
            "title": document.get("title"),
            "summary": summary,
            "sections": len(document.get("sections") or []),
            "message": _summary_message(summary),
        }
        if save:
            data, _etag = client.create_document(document)
            out["slug"] = data.get("slug")
        return out

    @local_tool(
        name="upload_image",
        **_hints(read=False, idempotent=True),
        description=(
            "이 PC 의 이미지 파일 하나(png · jpg · jpeg · gif · webp)를 MX 백서 이미지 저장소에 올리고 image_id 를 돌려준다. "
            "바이트가 모델을 거치지 않아 크기 걱정이 없다(서버 상한까지). 같은 내용이 이미 있으면 새로 올리지 않고 그 id 를 "
            "돌려준다.\n\n"
            "언제 쓰나 — Claude Code 처럼 파일 경로를 읽을 수 있는 곳에서 그림을 문서에 넣을 때. 받은 image_id 를 "
            "insert_image_block 에 넘겨야 문서에 보인다(올리기만 하면 어디에도 안 보인다). 웹 주소의 그림은 "
            "upload_image_from_url, 경로를 못 주는 클라이언트의 작은 그림은 upload_image_base64, pptx 안의 그림들은 "
            "extract_pptx_images 다.\n\n"
            "돌려주는 꼴 — {image_id, image_url?, deduped}. 저장은 WebP 로 다시 굽고 위치 정보(EXIF)를 지운다. svg 는 저장하지 "
            "못한다(PNG 로 바꿔 올린다). 쓰기 권한(write scope) 토큰이 필요하다."
        ),
    )
    def upload_image(path: Annotated[str, Field(description="이 PC 의 이미지 파일 경로 — 확장자로 형식을 정한다")]) -> _IMAGE:
        client = _make_client()
        _require_token(client)
        p = Path(path)
        if not p.is_file():
            raise RuntimeError(f"파일을 찾을 수 없습니다: {path}")
        mime_type = _image_mime(path)
        return client.upload_bytes(
            filename=p.name, content=p.read_bytes(), mime_type=mime_type
        )

    @mcp.tool(
        name="upload_image_from_url",
        **_hints(read=False, idempotent=True, world=True),
        description=(
            "공개 웹 주소의 이미지를 MX 백서 서버가 직접 받아 이미지 저장소에 올리고 image_id 를 돌려준다. 바이트가 모델을 "
            "거치지 않아 큰 그림도 된다(서버 상한 20MB). 같은 내용이 이미 있으면 그 id 를 돌려준다.\n\n"
            "언제 쓰나 — 그림이 http · https 공개 주소에 있을 때 늘 이것이 첫 선택이다. 받은 image_id 를 insert_image_block 에 "
            "넘겨야 문서에 보인다. 사내 · 사설 주소(10.x · 192.168.x · localhost …)는 서버가 막는다. 주소가 없는 이 PC 의 작은 "
            "그림은 upload_image_base64 를 쓴다.\n\n"
            "돌려주는 꼴 — {image_id, image_url?, deduped}. 저장은 WebP 로 다시 굽고 위치 정보(EXIF)를 지운다. 받기 실패 · "
            "이미지 아님 · 상한 초과는 오류로 온다. 쓰기 권한(write scope) 토큰이 필요하다."
        ),
    )
    def upload_image_from_url(
        url: Annotated[str, Field(description="이미지의 공개 http · https 주소(사내 · 사설 주소는 막힌다)")],
    ) -> _IMAGE:
        client = _make_client()
        _require_token(client)
        return client.upload_image_from_url(url)

    @mcp.tool(
        name="upload_image_base64",
        **_hints(read=False, idempotent=True),
        description=(
            "작은 이미지 한 장을 base64 로 받아 MX 백서 이미지 저장소에 올리고 image_id 를 돌려준다. 256KB 넘는 이미지는 "
            "거부한다 — base64 글자가 모델 출력 토큰을 그대로 쓰기 때문이다.\n\n"
            "언제 쓰나 — Claude Desktop 처럼 파일 경로를 줄 수 없는 클라이언트가 사용자 PC 의 작은 그림(아이콘 · 작은 도표)을 "
            "넣을 때만. 그림이 웹 공개 주소에 있으면 upload_image_from_url 이 낫다(크기 걱정 없음). 받은 image_id 를 "
            "insert_image_block 에 넘겨야 문서에 보인다.\n\n"
            "돌려주는 꼴 — {image_id, image_url?, deduped}. 같은 내용이 이미 있으면 그 id(deduped=true). 저장은 WebP 로 다시 "
            "굽고 위치 정보(EXIF)를 지운다. 너무 크면 줄여 다시 올리라는 오류다. 쓰기 권한(write scope) 토큰이 필요하다."
        ),
    )
    def upload_image_base64(
        filename: _ImageFilename,
        data_base64: Annotated[str, Field(description="이미지 파일 바이트의 표준 base64(줄바꿈 · data: 머리 없이). 풀어서 256KB 까지")],
    ) -> _IMAGE:
        client = _make_client()
        _require_token(client)
        try:
            content = base64.b64decode(data_base64, validate=True)
        except (binascii.Error, ValueError) as e:
            raise RuntimeError("data_base64 가 올바른 base64 가 아닙니다.") from e
        if not content:
            raise RuntimeError("빈 이미지입니다.")
        if len(content) > _IMAGE_BASE64_MAX_BYTES:
            raise RuntimeError(
                f"이미지가 너무 큽니다 ({len(content) // 1024}KB). base64 업로드는 "
                f"{_IMAGE_BASE64_MAX_BYTES // 1024}KB 이하만 됩니다 — 큰 이미지는 "
                "웹 URL 이면 upload_image_from_url (서버가 직접 받음, 크기무제한) 을 쓰고, "
                f"아니면 {_IMAGE_BASE64_MAX_BYTES // 1024}KB 이하로 줄여 다시 올리세요."
            )
        mime_type = _image_mime(filename)
        return client.upload_bytes(
            filename=Path(filename).name, content=content, mime_type=mime_type
        )

    @gateway_tool(
        name="upload_image_bytes",
        **_hints(read=False, idempotent=True),
        description=(
            "서버 쪽 호출자(HWAX 게이트웨이의 figure_to_doc)가 저장해 둔 그림 바이트를 MX 백서 이미지 저장소에 올리고 image_id "
            "를 돌려준다. 모델은 이 도구에 base64 를 직접 싣지 않는다 — 다른 앱이 만든 그림을 문서에 넣으려면 figure_to_doc 을, "
            "웹 주소의 그림은 upload_image_from_url 을 쓴다.\n\n"
            "언제 쓰나 — 게이트웨이가 사람 명의로 그림을 옮길 때. 받은 image_id 는 insert_image_block 에 넘겨 섹션에 넣는다. "
            "sha256 이 받은 바이트와 맞지 않거나 형식이 png · jpeg · gif · webp 밖이면 API 를 부르지 않고 거부한다(svg 는 "
            "PNG 로 바꿔 올린다).\n\n"
            "돌려주는 꼴 — {image_id, image_url?, deduped}. 같은 내용이 이미 있으면 올리지 않고 그 id(deduped=true). 크기 "
            "상한은 서버 설정(기본 20MB). 저장은 WebP 로 다시 굽는다. 편집자(editor) 역할과 쓰기 권한(write scope)이 필요하다."
        ),
    )
    def upload_image_bytes(
        filename: Annotated[str, Field(description="저장 이름에 쓸 파일 이름(경로 없이, 예 fig_ab12.png) — 형식은 mime 이 정한다")],
        data_base64: Annotated[str, Field(description="이미지 바이트의 표준 base64(줄바꿈 · data: 머리 없이)")],
        mime: Annotated[str, Field(description="형식 — image/png · image/jpeg · image/gif · image/webp 중 하나(대소문자 무관). svg 는 받지 않는다")],
        sha256: Annotated[str, Field(description="바이트의 SHA-256 16진 64자 — 받은 바이트와 다르면 거부한다")],
    ) -> _IMAGE:
        client = _make_client()
        _require_token(client)
        mime_type = mime.strip().lower()
        if mime_type not in _IMAGE_BYTES_MIME:
            raise RuntimeError(
                f"지원하지 않는 mime {mime!r} — {' · '.join(sorted(_IMAGE_BYTES_MIME))} 중 하나. "
                "svg 는 저장하지 못한다(API 가 WebP 로 다시 굽는다) — PNG 로 바꿔 올리세요."
            )
        try:
            content = base64.b64decode(data_base64, validate=True)
        except (binascii.Error, ValueError) as e:
            raise RuntimeError("data_base64 가 올바른 base64 가 아닙니다.") from e
        if not content:
            raise RuntimeError("빈 이미지입니다.")
        if hashlib.sha256(content).hexdigest() != sha256.strip().lower():
            raise RuntimeError(
                "sha256 이 받은 바이트와 맞지 않습니다 — 전송 중 바이트가 바뀌었거나 다른 그림의 해시입니다 (API 호출 안 함)."
            )
        return client.upload_bytes(
            filename=Path(filename).name, content=content, mime_type=mime_type
        )

    @local_tool(
        name="extract_pptx_images",
        **_hints(read=False, idempotent=True),
        description=(
            "이 PC 의 pptx 파일을 열어 안에 든 그림(ppt/media)을 하나씩 MX 백서 이미지 저장소에 올리고 image_id 목록을 "
            "돌려준다. 바이트가 모델을 거치지 않는다. svg · 이미지 아닌 파일 · 빈 파일은 건너뛴다.\n\n"
            "언제 쓰나 — 발표 자료의 그림만 문서로 옮길 때. 돌려받은 image_id 를 차례로 insert_image_block 에 넘겨 섹션에 "
            "붙인다. 슬라이드 글 · 표까지 통째로 문서로 바꾸려면 import_file, 그림 한 장은 upload_image 다.\n\n"
            "돌려주는 꼴 — {images:[{image_id, filename}], extracted, skipped}. 같은 그림이 이미 있으면 새로 올리지 않고 그 id "
            "를 준다(다시 불러도 늘지 않는다). 쓰기 권한(write scope) 토큰이 필요하다."
        ),
    )
    def extract_pptx_images(path: Annotated[str, Field(description="이 PC 의 .pptx 파일 경로")]) -> _PPTX_IMAGES:
        client = _make_client()
        _require_token(client)
        p = Path(path)
        if not p.is_file():
            raise RuntimeError(f"파일을 찾을 수 없습니다: {path}")
        images: list[dict[str, Any]] = []
        skipped = 0
        with zipfile.ZipFile(p) as zf:
            for name in sorted(zf.namelist()):
                if not name.startswith("ppt/media/"):
                    continue
                ext = Path(name).suffix.lower().lstrip(".")
                if ext not in _IMAGE_MIME or ext == "svg":
                    skipped += 1
                    continue
                content = zf.read(name)
                if not content:
                    skipped += 1
                    continue
                result = client.upload_bytes(
                    filename=Path(name).name,
                    content=content,
                    mime_type=_IMAGE_MIME[ext],
                )
                images.append(
                    {"image_id": result.get("image_id"), "filename": Path(name).name}
                )
        return {"images": images, "extracted": len(images), "skipped": skipped}

    @mcp.tool(
        name="insert_image_block",
        **_hints(read=False),
        description=(
            "이미 올린 이미지(image_id)를 MX 백서 문서의 한 섹션에 이미지 블록으로 넣는다. after_block_id 를 주면 그 뒤에, "
            "비우면 섹션 맨 뒤에 둔다. 보내기 전에 블록을 문서 스키마로 검증한다.\n\n"
            "언제 쓰나 — 이미지 올리기 도구(upload_image_from_url · upload_image_base64 등)로 image_id 를 받은 다음 단계. "
            "section_id · after_block_id 는 get_document_outline 에서 얻는다. 여러 그림을 한 블록에 모으는 갤러리 · 주석 그림은 "
            "insert_block 에 그 유형의 블록을 짓는다.\n\n"
            "돌려주는 꼴 — {block_id}. 문서 판(ETag)은 스스로 받아 보낸다. 그 사이 다른 사람이 문서를 고쳤으면 '다시 읽고 "
            "재시도' 오류다 — 한 번 다시 부르면 된다. 같은 인자로 두 번 부르면 같은 그림 블록이 둘 생긴다. 쓰기 권한(write "
            "scope) 토큰이 필요하다."
        ),
    )
    def insert_image_block(
        slug: _Slug,
        section_id: _SectionId,
        image_id: Annotated[str, Field(description="이미지 올리기 도구가 돌려준 image_id")],
        alt: Annotated[str, Field(max_length=200, description="대체 글(화면 낭독 · 이미지가 안 뜰 때) — 200자까지. 비워도 된다")] = "",
        caption: Annotated[str, Field(max_length=500, description="그림 아래 캡션 — 500자까지. 비우면 캡션 없음")] = "",
        after_block_id: _AfterBlockId = None,
    ) -> _BLOCK_ID:
        client = _make_client()
        _require_token(client)
        block: dict[str, Any] = {
            "type": "image",
            "id": _api().new_ulid(),
            "imageId": image_id,
            "alt": alt,
        }
        if caption:
            block["caption"] = caption
        errors = _schema().validate_block(block)
        if errors:
            _raise_block_errors(errors)
        _data, etag = client.get_document(slug)
        data, _new_etag = client.insert_block(
            slug, section_id, block, after_block_id or None, etag
        )
        return {"block_id": data.get("block_id") or block.get("id")}

    # ── relationship (semantic edge) tools ──────────────────────────
    # 단순 하이퍼링크가 아니라 문서 사이의 typed 의미 엣지. LLM 이 "이 문서가
    # 무엇의 전제인지 / 무엇에 인용되는지" 를 읽고, 직접 관계를 저술한다.

    @mcp.tool(
        name="get_relationships",
        **_hints(read=True),
        description=(
            "MX 백서 문서 한 장의 의미 관계를 양방향으로 읽는다 — 이 문서가 주어인 관계(outgoing)와 목적어인 관계(incoming). "
            "단순 링크가 아니라 '전제로 한다 · 인용한다 · 의 일부다'처럼 왜 이어졌는지(술어)가 붙어 있고, 관계마다 읽기 쉬운 "
            "한 문장이 있다.\n\n"
            "언제 쓰나 — 문서를 깊이 이해하거나 보고서 근거를 넓힐 때 get_document_outline(본문 구조)과 함께 부른다. 두 홉 "
            "넘게 이웃을 펼치려면 get_related_subgraph, 이 문서를 링크로 가리키는 문서는 get_backlinks, 관계 만들기 · 지우기는 "
            "create_relationship · delete_relationship 이다. AI 위키 문서의 위키 관계는 wiki_graph 가 더 알맞다.\n\n"
            "돌려주는 꼴 — {slug, outgoing:[{id, predicate, object, source, sentence}], incoming:[{id, predicate, inverse, "
            "subject, source, sentence}], summary}. source 는 누가 만들었나(manual · llm · wiki). 관계가 없으면 빈 목록이다."
        ),
    )
    def get_relationships(slug: _Slug) -> _RELATIONSHIPS:
        client = _make_client()
        outgoing = [
            {
                "id": t.get("id"),
                "predicate": t.get("predicate"),
                "object": t.get("object_slug"),
                "source": t.get("source"),
                "sentence": f"{slug} --[{t.get('predicate')}]--> {t.get('object_slug')}",
            }
            for t in client.list_triples(subject=slug)
        ]
        incoming = []
        for t in client.list_triples(object=slug):
            subj = t.get("subject_slug")
            inv = t.get("inverse_predicate")
            sentence = f"{subj} --[{t.get('predicate')}]--> {slug}"
            if inv:
                sentence += f"  (역방향: {slug} {inv} {subj})"
            incoming.append(
                {
                    "id": t.get("id"),
                    "predicate": t.get("predicate"),
                    "inverse": inv,
                    "subject": subj,
                    "source": t.get("source"),
                    "sentence": sentence,
                }
            )
        return {
            "slug": slug,
            "outgoing": outgoing,
            "incoming": incoming,
            "summary": f"나가는 관계 {len(outgoing)}개, 들어오는 관계 {len(incoming)}개",
        }

    @mcp.tool(
        name="create_relationship",
        **_hints(read=False),
        description=(
            "MX 백서 문서 두 장 사이에 의미 관계 하나를 만든다 — subject --predicate--> object. 술어를 관계 유형 캐논의 글자 "
            "그대로 쓰면 역방향 술어가 저절로 채워져 그래프가 일관된다(자유 글도 받는다).\n\n"
            "언제 쓰나 — 문서를 읽고 '이 문서가 저 문서를 전제로 한다'처럼 이어짐을 저술할 때. 술어는 먼저 "
            "list_relationship_types 에서 고른다. 지금 관계는 get_relationships 로 보고, 본문에서 한꺼번에 뽑으려면 "
            "extract_relationships, 지우기는 delete_relationship 이다. AI 위키의 관계는 wiki_propose 의 relations 로 제안한다.\n\n"
            "돌려주는 꼴 — {id, subject_slug, predicate, object_slug, inverse_predicate, source}(source 는 manual). 같은 세 짝이 "
            "이미 있으면 '이미 같은 관계' 오류다(역방향만 바꾸려면 지우고 다시). slug 가 실제 문서인지는 서버가 확인하지 않으니 "
            "list_documents · search_documents 로 찾은 slug 를 쓴다. 쓰기 권한(write scope) 토큰이 필요하다."
        ),
    )
    def create_relationship(
        subject_slug: Annotated[str, Field(description="주어 문서 slug(관계를 거는 쪽)")],
        predicate: Annotated[str, Field(min_length=1, max_length=200, description=(
            "술어 — 캐논 글자 그대로면 역방향이 저절로: 전제로 한다 · 인용한다 · 의 일부다 · 의 한 종류다 · 대체한다 · "
            "의존한다 · 에서 파생된다 · 의 예시다 · 와 관련있다 · 와 대비된다(list_relationship_types). 자유 글은 200자까지"))],
        object_slug: Annotated[str, Field(description="목적어 문서 slug(관계를 받는 쪽)")],
        inverse_predicate: Annotated[str, Field(description="목적어 쪽에서 읽는 역방향 술어(예 '에 인용된다'). 비우면 캐논에서 채운다 — 주면 그 값이 앞선다")] = "",
    ) -> _TRIPLE:
        client = _make_client()
        _require_token(client)
        try:
            return client.create_triple(
                subject_slug=subject_slug,
                predicate=predicate,
                object_slug=object_slug,
                inverse_predicate=inverse_predicate or None,
            )
        except Exception as e:  # noqa: BLE001 — 409 를 관계-특화 메시지로 변환
            if getattr(e, "status", 0) == 409:
                raise RuntimeError(
                    f"이미 같은 관계가 존재합니다: {subject_slug} '{predicate}' "
                    f"{object_slug}. (inverse 만 바꾸려면 삭제 후 재생성)"
                ) from e
            raise

    @mcp.tool(
        name="delete_relationship",
        **_hints(read=False, destructive=True, idempotent=True),
        description=(
            "MX 백서 문서 사이의 의미 관계 하나를 지운다. 내가 만든 manual 관계만 지울 수 있다(관리자는 모두) — 서버가 "
            "막는다.\n\n"
            "언제 쓰나 — 잘못 만든 관계를 걷어 내거나, 역방향 술어를 바꾸려고 지우고 다시 만들 때. triple_id 는 "
            "get_relationships 결과의 outgoing · incoming 의 id 다. 자동 추출(llm) 관계를 갈아 끼우려면 지우지 말고 "
            "extract_relationships 를 다시 부른다(사람이 만든 관계는 남긴다). 새 관계는 create_relationship 이다.\n\n"
            "돌려주는 꼴 — {id, deleted}. 관계 하나는 양쪽 문서에서 같은 id 라 한 번 지우면 양쪽에서 사라진다. 되돌리기는 없다 — "
            "다시 만들어야 한다. 이미 없는 id · 남이 만든 관계는 오류다. 쓰기 권한(write scope) 토큰이 필요하다."
        ),
    )
    def delete_relationship(
        triple_id: Annotated[str, Field(description="지울 관계 id — get_relationships 결과의 id")],
    ) -> _DELETED:
        client = _make_client()
        _require_token(client)
        client.delete_triple(triple_id)
        return {"id": triple_id, "deleted": True}

    @mcp.tool(
        name="extract_relationships",
        **_hints(read=False, destructive=True),
        description=(
            "MX 백서 문서 한 장의 본문을 서버 LLM 이 읽어 다른 문서와의 의미 관계를 뽑아 저장한다. 그 문서의 예전 자동 추출"
            "(source=llm) 관계를 모두 지우고 새로 뽑은 것으로 갈아 끼운다 — 사람이 만든 manual 관계는 그대로 둔다. 서버에 LLM "
            "이 없으면 흉내(mock) 추출이 돈다.\n\n"
            "언제 쓰나 — 새 문서 · 크게 고친 문서의 관계를 한꺼번에 채울 때. 하나씩 정확히 저술하려면 create_relationship, "
            "결과 확인은 get_relationships 다. 시간이 걸리고(LLM 호출) 부를 때마다 결과가 달라질 수 있다.\n\n"
            "돌려주는 꼴 — {stored, replaced, extracted:[{predicate, object, inverse}]} — 저장한 수 · 갈아 끼운 예전 수 · 뽑은 "
            "관계. 편집자(editor) 역할과 쓰기 권한(write scope)이 필요하다."
        ),
    )
    def extract_relationships(slug: _Slug) -> _EXTRACTED:
        client = _make_client()
        _require_token(client)
        data = client.extract_triples(slug)
        return {
            "stored": data.get("stored"),
            "replaced": data.get("replaced"),
            "extracted": [
                {
                    "predicate": t.get("predicate"),
                    "object": t.get("object_slug"),
                    "inverse": t.get("inverse_predicate"),
                }
                for t in (data.get("extracted") or [])
            ],
        }

    @mcp.tool(
        name="list_relationship_types",
        **_hints(read=True),
        description=(
            "MX 백서 문서 관계의 유형 캐논(정해 둔 술어 목록)을 돌려준다 — 유형마다 정방향 술어 · 역방향 술어 · 대칭인지 · "
            "언제 쓰는지. 인자가 없다.\n\n"
            "언제 쓰나 — create_relationship 을 부르기 전에 술어를 고를 때. 여기 있는 predicate 글자를 그대로 쓰면 역방향 "
            "술어가 저절로 채워지고 그래프가 일관된다. 자유 글 술어도 만들 수는 있지만 역방향이 비어 그래프를 거꾸로 읽을 수 "
            "없다. AI 위키의 술어(part-of · caused-by …)는 이 목록이 아니다 — wiki_graph 의 predicates 설명을 본다.\n\n"
            "돌려주는 꼴 — [{key, predicate, inverse, symmetric, description}]. 목록은 짧다(열 개 남짓) — 한 번 읽어 두고 "
            "다시 부르지 않아도 된다."
        ),
    )
    def list_relationship_types() -> _PREDICATES:
        return _make_client().list_predicate_types()

    @mcp.tool(
        name="get_related_subgraph",
        **_hints(read=True),
        description=(
            "MX 백서 문서 한 장에서 의미 관계를 depth 홉까지 따라가 이웃 문서와 관계를 한 번에 돌려준다 — 직접 연결을 넘어 그 "
            "문서가 속한 묶음(클러스터)을 본다. 관계마다 몇 홉째인지와 읽기 쉬운 한 문장이 붙는다.\n\n"
            "언제 쓰나 — 주제의 영향 범위 · 선행 지식을 넓게 훑을 때, 보고서의 관련 문서 목록을 모을 때. 직접 이웃만이면 "
            "get_relationships(양방향 · 술어 역방향 포함)가 가볍다. AI 위키 관계만 보려면 wiki_graph 다.\n\n"
            "돌려주는 꼴 — {root, depth, nodes:[slug], edges:[{subject_slug, predicate, object_slug, hop, …}], sentences, "
            "summary}. 닿는 문서는 서버가 200개에서 끊는다 — 큰 묶음은 depth 를 줄인다. depth 가 클수록 결과가 빠르게 커진다."
        ),
    )
    def get_related_subgraph(
        slug: _Slug,
        depth: Annotated[int, Field(ge=1, le=4, description="펼칠 홉 수(1 ~ 4, 기본 2)")] = 2,
    ) -> _SUBGRAPH:
        client = _make_client()
        data = client.get_subgraph(slug, depth)
        edges = data.get("edges") or []
        sentences = [
            f"[{e.get('hop')}홉] {e.get('subject_slug')} --[{e.get('predicate')}]--> "
            f"{e.get('object_slug')}"
            for e in edges
        ]
        nodes = data.get("nodes") or []
        return {
            "root": data.get("root"),
            "depth": data.get("depth"),
            "nodes": nodes,
            "edges": edges,
            "sentences": sentences,
            "summary": f"{len(nodes)}개 문서, {len(edges)}개 관계 (최대 {depth}홉)",
        }

    # ── 데이터 증강 (보고서 근거: 검색 / 시스템지식 / 용어 / 백링크) ────
    # 보고서를 쓸 때 자기 지식만이 아니라 위키의 실제 데이터를 근거로 끌어온다.

    @mcp.tool(
        name="search_documents",
        **_hints(read=True),
        description=(
            "MX 백서 문서를 본문까지 전문 검색한다(오타 · 형태 변화에 너그러운 색인). 파트 · 태그 · 지은이로 거를 수 있다. 주제어로 "
            "관련 문서를 찾는 첫 입구다.\n\n"
            "언제 쓰나 — '배터리 스웰링 해석 문서 찾아 줘'처럼 주제로 문서를 찾을 때, 보고서 근거를 모을 때. 결과 slug 는 "
            "get_document_outline · get_section 으로 읽고 get_relationships 로 이어진 문서를 넓힌다. 제목만 알면 "
            "list_documents, AI 위키 문서는 wiki_search, 플랫폼 · 설계 지식(코드 지도 · 가이드)은 search_knowledge, 용어 정의는 "
            "get_glossary_term 이다.\n\n"
            "돌려주는 꼴 — [{slug, title, snippet, highlights, updated_at, tags, author}] 관련도 차례. 내가 볼 수 있는 문서만. "
            "한 번에 최대 limit 개(1 ~ 100)이고 다음 쪽은 없다 — 다 차면 낱말 · 거르개를 좁혀 다시 부른다."
        ),
    )
    def search_documents(
        q: Annotated[str, Field(description="찾을 낱말 · 구절(한국어 · 영어)")],
        limit: Annotated[int, Field(ge=1, le=100, description="돌려줄 최대 수(1 ~ 100, 기본 20)")] = 20,
        part: Annotated[str, Field(description="파트 slug 로 거른다(MX 백서 화면의 파트). 비우면 모두")] = "",
        tag: Annotated[str, Field(description="태그 하나로 거른다. 비우면 모두")] = "",
        author: Annotated[str, Field(description="지은이(문서 주인 이메일)로 거른다. 비우면 모두")] = "",
    ) -> _SEARCH_HITS:
        return _make_client().search_documents(
            q, limit=limit, part=part or None, tag=tag or None, author=author or None,
        )

    @mcp.tool(
        name="search_knowledge",
        **_hints(read=True),
        description=(
            "MX 백서 플랫폼 자체의 시스템 지식을 검색한다 — 코드 지도(lat), 사용 · 운영 가이드, 설계 문서, 지난 작업 기록"
            "(archive). 위키에 사람들이 쓴 기술 문서가 아니라 'MX 백서가 어떻게 동작하나'에 대한 지식이다.\n\n"
            "언제 쓰나 — MX 백서의 기능 · API · 가져오기 규칙 · 배포 방식을 물을 때, 위젯이 어떻게 그려지는지 같은 플랫폼 "
            "질문에. 부품 · 해석 · 불량 같은 기술 내용은 search_documents(위키 문서)나 wiki_search(AI 위키)이고, 블록 작성 "
            "규칙은 query_rules 가 더 정확하다.\n\n"
            "돌려주는 꼴 — [{id, kind, area, doc_path, heading, snippet}] 관련도 차례. kind 로 갈래를 고른다. 한 번에 최대 "
            "limit 개(1 ~ 100)이고 다음 쪽은 없다."
        ),
    )
    def search_knowledge(
        q: Annotated[str, Field(description="찾을 낱말 · 물음")],
        kind: Annotated[Literal["", "lat", "guide", "doc", "archive"], Field(description=(
            "갈래 — lat(코드 지도) · guide(가이드) · doc(설계 문서) · archive(지난 작업 기록). 비우면 모두"))] = "",
        limit: Annotated[int, Field(ge=1, le=100, description="돌려줄 최대 수(1 ~ 100, 기본 20)")] = 20,
    ) -> _KNOWLEDGE_HITS:
        return _make_client().search_knowledge(q, kind=kind or None, limit=limit)

    @mcp.tool(
        name="get_glossary_term",
        **_hints(read=True),
        description=(
            "MX 백서의 승인된 용어집에서 용어 하나의 정의를 돌려준다 — 승인된 정의 · 분야 · 영문 · 별칭 · 이 용어가 나오는 문서 "
            "수. 용어 글자가 정확히 맞아야 한다(별칭으로도 찾는다).\n\n"
            "언제 쓰나 — 보고서 · 답에서 용어를 회사가 승인한 정의로 적어야 할 때(예 'SEI', '스웰링'). 철자를 모르거나 비슷한 "
            "용어를 훑으려면 list_glossary(부분 검색), 그 용어가 나오는 문서를 찾으려면 search_documents 다.\n\n"
            "돌려주는 꼴 — {term, definition, domain, term_en, aliases, related_doc_count}. 같은 글자가 여러 분야에 있으면 "
            "domain 으로 고른다. 없는 용어는 오류(404)로 온다 — list_glossary 로 찾아 다시 부른다."
        ),
    )
    def get_glossary_term(
        term: Annotated[str, Field(description="찾을 용어(정확한 글자 또는 별칭)")],
        domain: Annotated[str, Field(description="분야 slug(예 general · ml · network · semiconductor · ev — 관리자가 늘릴 수 있다). 비우면 분야 무관")] = "",
    ) -> _TERM:
        return _make_client().get_glossary_term(term, domain=domain or None)

    @mcp.tool(
        name="list_glossary",
        **_hints(read=True),
        description=(
            "MX 백서의 승인된 용어집을 목록으로 돌려준다 — q 로 용어 글자를 부분 검색하고 domain 으로 분야를 거른다. 정의까지 "
            "함께 온다.\n\n"
            "언제 쓰나 — 용어 철자를 모를 때(예 q='스웰'), 한 분야의 용어를 훑어 보고서 용어 근거를 모을 때, 보고서 끝의 용어 "
            "풀이를 만들 때. 승인된 용어만 나온다(제안 중인 용어는 없다). 용어 하나를 정확히 알면 get_glossary_term 이 "
            "가볍다(별칭 · 관련 문서 수까지). 용어가 나오는 문서는 search_documents 로 찾는다.\n\n"
            "돌려주는 꼴 — {items:[{term, definition, domain, …}], total, page, size}. 첫 쪽만 돌려준다 — total 이 돌려준 "
            "수보다 크면 잘린 것이니 q · domain 을 좁혀 다시 부른다. size 는 1 ~ 200."
        ),
    )
    def list_glossary(
        q: Annotated[str, Field(description="용어 글자 부분 검색. 비우면 거르지 않는다")] = "",
        domain: Annotated[str, Field(description="분야 slug(예 general · ml · network · semiconductor · ev). 비우면 모든 분야")] = "",
        size: Annotated[int, Field(ge=1, le=200, description="돌려줄 최대 수(1 ~ 200, 기본 30)")] = 30,
    ) -> _GLOSSARY:
        return _make_client().list_glossary(q=q or None, domain=domain or None, size=size)

    @mcp.tool(
        name="get_backlinks",
        **_hints(read=True),
        description=(
            "MX 백서 문서 한 장을 본문 링크로 가리키는 다른 문서 목록을 돌려준다(역링크) — 어느 문서가 이 문서를 몇 섹션에서 "
            "어디로 가리키는지.\n\n"
            "언제 쓰나 — 이 문서를 고치면 영향받는 문서를 찾을 때, 주제의 쓰임새 · 연관 문서 근거를 모을 때. 본문 링크가 아니라 "
            "'전제로 한다 · 인용한다' 같은 의미 관계는 get_relationships 이고, 여러 홉 이웃은 get_related_subgraph 다.\n\n"
            "돌려주는 꼴 — [{slug, title, sections_referenced, anchor}]. 내가 볼 수 있는 문서만. 가리키는 문서가 없으면 빈 "
            "목록이다. 결과의 slug 는 get_document_outline 으로 이어 읽는다. 이 문서가 가리키는 쪽(나가는 링크)은 이 도구가 "
            "아니라 get_section 의 블록 본문(문서 링크 카드 · 본문 링크)에서 본다."
        ),
    )
    def get_backlinks(slug: _Slug) -> _BACKLINKS:
        return _make_client().get_backlinks(slug)

    # ── export (문서 → Word/PPT/PDF/MD 파일로 저장) ────────────────────

    @mcp.tool(
        name="export_document",
        **_hints(read=False, destructive=not http),
        description=(
            "MX 백서 문서 한 장을 docx(Word) · pptx · pdf · markdown 파일로 렌더한다. "
            + ("서버에 파일을 남기지 않고 받는 주소(download_url)를 돌려준다 — 사용자에게 그 주소를 알린다. "
               if http else "이 PC 의 out_path 에 저장한다(비우면 지금 폴더의 <slug>.<format>, 같은 이름이 있으면 덮어쓴다). ")
            + "표 · 목록 · 이미지 · 콜아웃 · 코드는 원래 꼴로, 차트 · 수식은 데이터 표 · 글로 바꿔 싣는다.\n\n"
            "언제 쓰나 — 위키를 읽고 쓴 보고서를 Word · PDF 로 받을 때. 먼저 create_document 로 문서를 만들고 insert_block 으로 "
            "채운 뒤 slug 로 부른다. 문서 내용을 읽기만 하려면 get_document_outline · get_section 이 낫다.\n\n"
            "돌려주는 꼴 — {path, size, format, artifact_id, download_url}. docx · pptx 는 서버에 내보내기 산출물로 남아 "
            "download_url 로 다시 받을 수 있다. pdf 는 서버에 PDF 렌더러가 없으면 오류(501)다. 쓰기 권한(write scope) 토큰이 "
            "필요하다."
        ),
    )
    def export_document(
        slug: _Slug,
        format: Annotated[Literal["docx", "pptx", "pdf", "markdown"], Field(description="파일 형식 — docx(Word, 기본) · pptx · pdf · markdown")] = "docx",
        out_path: Annotated[str, Field(description=(
            "저장할 경로 — 사용자 PC(stdio) 에서만 쓴다. 비우면 <slug>.<format>. 게이트웨이(http) 모드에서는 무시하고 저장하지 않는다"))] = "",
    ) -> _EXPORTED:
        client = _make_client()
        _require_token(client)
        # http 모드(게이트웨이)는 서버 컨테이너에 파일을 쓰지 않는다 — out_path 가 부른 사람의 PC 가 아니라 서버 쪽 경로라
        # 리포 마운트(/workspace)의 파일을 덮어쓸 수 있었다. 받는 길은 download_url 이다. stdio 는 사용자 PC 에 저장한다.
        out = None if http else (out_path or f"{slug}.{format}")
        return client.export_document(slug, format, out)

    # ── AI 위키(wiki_* — docs/llm-wiki W6, CONTRACTS §7) ───────────────
    # 위키 문서(AI 가 원천으로 짓는 문서)는 create_document · insert_block … 으로 고치지 못한다(서버가 409 WIKI_USE_PROPOSE) —
    # 읽기는 wiki_*, 쓰기는 원천(wiki_submit_source · wiki_fileback)이나 제안(wiki_propose — 늘 사람이 검토)으로.

    @wiki_tool(
        name="wiki_index",
        **_hints(read=True),
        description=(
            "MX 백서 AI 위키(원천을 근거로 AI 가 짓고 사람이 검토하는 지식 문서)의 목록을 갈래별로 돌려준다 — 엔티티 유형(부품 · "
            "불량 유형 · 재료 …) · 해석 사례 · 현장 사례 · 문답. 갈래마다 문서 제목과 한 줄 요약이 붙고, 많은 갈래는 앞의 일부만 "
            "싣고 남은 수를 적는다.\n\n"
            "언제 쓰나 — 위키로 답하기 전에 가장 먼저 읽어 무엇이 있는지 본다. 물음으로 바로 찾으려면 wiki_search, 근거를 모아 "
            "답까지 받으려면 wiki_ask, 문서 한 장은 wiki_read 다. 사람이 쓴 일반 백서 문서는 이 목록에 없다 — search_documents "
            "를 쓴다.\n\n"
            "돌려주는 꼴 — 마크다운 한 덩어리('## 갈래(key) — 수' 아래 '- [[slug|제목]] — 요약'). 내가 볼 수 있는 문서만. 갈래가 "
            "많으면 kind 로 하나만 고른다."
        ),
    )
    def wiki_index(
        kind: Annotated[str, Field(description=(
            "갈래 key 하나만 — 엔티티 유형 key(part · failure-mode · material · sim-case · field-case …) 또는 문서 갈래(qa · "
            "concept · analysis …). 목록의 '(key)' 를 그대로. 비우면 모두"))] = "",
    ) -> _WIKI_INDEX:
        idx, _ = _make_client().wiki("GET", "/index")
        out = [f"# 위키 목록 (규칙서 v{idx.get('version')} · {idx.get('at')} KST · 문서 {idx.get('docs')} · 원천 {idx.get('sources')})"]
        for sec in idx.get("sections") or []:
            if kind and sec.get("key") != kind:
                continue
            out.append(f"\n## {sec.get('label')}({sec.get('key')}) — {sec.get('count')}")
            out += [f"- [[{it['slug']}|{it['title']}]]" + (f" — {it['summary']}" if it.get("summary") else "")
                    for it in sec.get("items") or []]
            if sec.get("more"):
                out.append(f"- … 그 밖 {sec['more']}")
        return "\n".join(out)

    @wiki_tool(
        name="wiki_search",
        **_hints(read=True),
        description=(
            "물음 하나로 MX 백서 AI 위키 문서를 찾는다 — 물음에 이름 · 별칭이 든 엔티티(부품 · 재료 · 불량 유형 …)의 문서(via "
            "entity)와 전문 검색이 찾은 문서(via search)를 함께. 답을 짓지 않고 후보 문서만 돌려준다.\n\n"
            "언제 쓰나 — 어느 위키 문서를 읽을지 고를 때. 찾은 slug 는 wiki_read 로 근거와 함께 읽고, 엔티티는 wiki_entity 로 "
            "자세히 본다. 근거를 모아 답까지 받으려면 wiki_ask, 갈래 전체를 훑으려면 wiki_index 다. 사람이 쓴 일반 백서 문서는 "
            "search_documents 로 찾는다.\n\n"
            "돌려주는 꼴 — {pages:[{slug, title, kind, via}], entities:[{id, name, type_key}]}. 내가 볼 수 있는 문서만. 맞는 것이 "
            "없으면 빈 목록이다."
        ),
    )
    def wiki_search(query: Annotated[str, Field(description="찾을 물음 · 이름(예 'A 모델 힌지 균열 원인')")]) -> _WIKI_FOUND:
        data, _ = _make_client().wiki("GET", "/search", query={"q": query})
        return data or {"pages": [], "entities": []}

    @wiki_tool(
        name="wiki_read",
        **_hints(read=True),
        description=(
            "MX 백서 AI 위키 문서 한 장을 읽는다 — 절 · 블록(id · 유형 · 글)과 블록마다 근거(원천 짧은 id · 위치 · 인용 글). "
            "문서 갈래 · 보이기 범위 · 다루는 엔티티도 함께 온다.\n\n"
            "언제 쓰나 — wiki_index · wiki_search 로 고른 위키 문서를 근거와 함께 읽을 때. 답에 쓰려면 근거(cites)를 함께 "
            "옮긴다. 근거 원천의 본문은 wiki_source, 문서 고치기 제안은 wiki_propose(block_id 를 여기서 얻는다)다. 사람이 쓴 일반 "
            "문서는 get_document_outline · get_section 이 낫다.\n\n"
            "돌려주는 꼴 — {slug, title, kind, managed, audience, entity, sections:[{title, blocks:[{id, type, text, truncated?, "
            "cites}]}]}. 문단 · 콜아웃은 본문을 1,500자까지 싣고 넘으면 truncated=true 를 단다(전문은 get_block). 나머지 블록은 "
            "한 줄 요지다."
        ),
    )
    def wiki_read(
        slug: _Slug,
        with_citations: Annotated[bool, Field(description="true(기본)면 블록마다 근거를 싣는다. false 면 글만(가볍다)")] = True,
    ) -> _WIKI_PAGE:
        client = _make_client()
        info, _ = client.wiki("GET", f"/pages/{quote(slug, safe='')}")
        doc, _meta, _h = client._request("GET", f"/api/v1/documents/{quote(slug, safe='')}",
                                         query={"with": "citations"} if with_citations else None)
        cites = (doc or {}).get("citations") or {}
        sections = []
        for sec in _walk_sections(((doc or {}).get("content") or {}).get("sections") or []):
            blocks = [{"id": b.get("id"), "type": b.get("type"), "text": _block_hint(b) if b.get("type") not in ("paragraph", "callout")
                       else (b.get("text") or "")[:_WIKI_TEXT_MAX],
                       **({"truncated": True} if b.get("type") in ("paragraph", "callout")
                          and len(b.get("text") or "") > _WIKI_TEXT_MAX else {}),
                       "cites": [{"short": c.get("short"), "title": c.get("title"), "locator": c.get("locator"),
                                  "quote": c.get("quote")} for c in cites.get(b.get("id") or "", [])]}
                      for b in _iter_blocks(sec.get("blocks") or [])]
            sections.append({"title": sec.get("title"), "blocks": blocks})
        return {"slug": slug, "title": ((doc or {}).get("content") or {}).get("title"), "kind": (info or {}).get("kind"),
                "managed": (info or {}).get("managed"), "audience": (info or {}).get("audience"),
                "entity": (info or {}).get("entity"), "sections": sections}

    @wiki_tool(
        name="wiki_source",
        **_hints(read=True),
        description=(
            "MX 백서 AI 위키의 원천 한 건을 돌려준다 — 위키 문장의 근거가 된 해석 결과 · 현장 불량 · 보고서 · 문답 같은 기록의 "
            "종류 · 출처 시스템 · 생긴 때 · 본문(payload) · 첨부. 내가 볼 수 있는 원천만.\n\n"
            "언제 쓰나 — wiki_ask 각주의 sources[].source_id 나 wiki_submit_source 결과의 id 를 따라가 원래 값을 확인할 때, 숫자 · 인용을 원천 "
            "그대로 옮겨야 할 때. wiki_read 의 근거는 짧은 id(src_…)만 싣는다 — 짧은 id 로는 이 도구가 찾지 못하니 인용 글"
            "(quote)과 위치(locator)를 그대로 쓴다. 위키에 새 원천을 들이려면 wiki_submit_source 다.\n\n"
            "돌려주는 꼴 — 원천 JSON(종류마다 본문 꼴이 다르다). 볼 수 없는 원천 · 없는 id · UUID 가 아닌 id 는 오류로 온다."
        ),
    )
    def wiki_source(
        id: Annotated[str, Field(description="원천 id(UUID) — wiki_ask 각주의 sources[].source_id · wiki_submit_source 결과의 id. 짧은 id(src_…)는 받지 않는다")],
    ) -> _WIKI_SOURCE:
        data, _ = _make_client().wiki("GET", f"/sources/{quote(id, safe='')}")
        return data or {}

    @wiki_tool(
        name="wiki_entity",
        **_hints(read=True),
        description=(
            "MX 백서 AI 위키의 엔티티(제품 모델 · 부품 · 재료 · 불량 유형 · 과제 · 해석 사례 …) 하나를 돌려준다 — 이름 · 별칭 · 외부 "
            "id(그 범위를 볼 수 있는 사람만) · 이 엔티티의 위키 문서 · 위키 관계(깊이 1). id 로 부르면 그 한 건이다. 이름(+유형)으로 "
            "부르면 먼저 판정한다 — exact(하나로 정해짐 — 엔티티와 관계를 싣는다) · candidates(여럿이거나 이름에 들어 있음으로만 "
            "걸림 — 고르지 않는다. 사람에게 어느 것인지 묻고 고른 id 로 다시 부른다) · none(없음 — 까닭 why 와 글자가 비슷한 짐작 "
            "near, 짐작은 사람이 맞다고 할 때만 쓴다). 판정 차례는 외부 id → 이름 · 별칭 → 구두점까지 뺀 이름 → 들어 있음이다.\n\n"
            "언제 쓰나 — 이름이 위키의 어느 엔티티인지 확인할 때(온톨로지 입구), 물음의 대상(예 'A 모델의 힌지')이 위키에서 무엇과 "
            "이어지는지 볼 때. 엔티티 후보를 넓게 훑으려면 wiki_search(entities), 관계를 두 홉까지 펼치려면 wiki_graph, 엔티티 문서 "
            "본문은 wiki_read 다.\n\n"
            "돌려주는 꼴 — {verdict, via, entity, relations:[{subject, predicate, predicate_key, object}], candidates:[{id, name, "
            "type_key, pages}], count, say, why?, near?}. exact 가 아니면 entity=null · relations=[] 이다. name · id 중 하나는 준다."
        ),
    )
    def wiki_entity(
        name: Annotated[str, Field(max_length=200, description="엔티티 이름 · 별칭 · 외부 id(200자까지). id 를 주면 무시")] = "",
        id: Annotated[str, Field(description="엔티티 id(UUID) — wiki_search 의 entities[].id · 판정 후보의 id. 주면 이름보다 앞선다")] = "",
        type: Annotated[str, Field(description=(
            "이름으로 찾을 때 유형 key 로 좁힌다 — product-model · part · material · supplier · failure-mode · mechanism · "
            "field-case · sim-case · sim-type · reliability-test · countermeasure · project · dev-stage · concept …(위키 설정으로 "
            "늘어난다). 비우면 모든 유형"))] = "",
    ) -> _WIKI_ENTITY:
        client = _make_client()
        via = "id"
        if not id:
            if not name.strip():
                raise ValueError("name · id 중 하나는 준다")
            got, _ = client.wiki("GET", "/entities/resolve", query={"name": name, "type": type or None})
            got = got or {}
            if got.get("verdict") != "exact":
                out = {k: got.get(k) for k in ("verdict", "via", "candidates", "count", "say", "why", "near")}
                out.update(entity=None, relations=[])
                if got.get("verdict") == "none":
                    out["note"] = got.get("say")
                return out
            id, via = got["entity"]["id"], got.get("via") or "name"
        ent, _ = client.wiki("GET", f"/entities/{quote(id, safe='')}")
        relations = []
        for page in (ent or {}).get("pages") or []:
            for side in ("subject", "object"):
                for t in client.list_triples(**{side: page["slug"]}):
                    if t.get("source") == "wiki":
                        relations.append({"subject": t.get("subject_slug"), "predicate": t.get("predicate"),
                                          "predicate_key": t.get("predicate_key"), "object": t.get("object_slug")})
        return {"verdict": "exact", "via": via, "entity": ent, "candidates": [], "count": 1,
                "relations": [dict(x) for x in {tuple(sorted(r.items())): r for r in relations}.values()]}

    @wiki_tool(
        name="wiki_graph",
        **_hints(read=True),
        description=(
            "MX 백서 AI 위키 문서 한 장에서 위키 관계(부품의 일부 · 원인 · 시험 · 대책 …)를 따라간 이웃 문서를 깊이 1 ~ 2 로 "
            "돌려준다. predicates 로 술어 key 를 골라 원하는 관계만 볼 수 있다.\n\n"
            "언제 쓰나 — '이 불량 유형의 원인과 대책'처럼 관계를 따라 근거를 넓힐 때. 사람이 만든 문서 관계(인용한다 · 전제로 "
            "한다)까지 넓게 보려면 get_related_subgraph, 엔티티 하나의 직접 관계는 wiki_entity 다. 이웃 문서는 wiki_read 로 "
            "읽는다.\n\n"
            "돌려주는 꼴 — {root, nodes:[slug], edges:[{subject, predicate, predicate_key, object}]}. 위키가 지은 관계(source="
            "wiki)만 싣는다. depth 는 2 까지다(넓게는 get_related_subgraph)."
        ),
    )
    def wiki_graph(
        slug: _Slug,
        depth: Annotated[int, Field(description="따라갈 깊이(1 ~ 2, 기본 1 — 넘으면 2 로)", json_schema_extra={"minimum": 1, "maximum": 2})] = 1,
        predicates: Annotated[list[str] | None, Field(description=(
            "남길 술어 key — part-of · variant-of · uses-material · supplied-by · has-failure-mode · caused-by · observed-in · "
            "reproduced-by · simulated-with · tested-by · mitigated-by · verified-by · about-model · about-part · in-stage · "
            "in-project · correlates-with · same-as …(위키 설정으로 늘어난다). 비우면 모두"))] = None,
    ) -> _WIKI_GRAPH:
        sub = _make_client().get_subgraph(slug, max(1, min(depth, 2)))
        edges = [{"subject": e.get("subject_slug"), "predicate": e.get("predicate"), "predicate_key": e.get("predicate_key"),
                  "object": e.get("object_slug")} for e in sub.get("edges") or []
                 if e.get("source") == "wiki" and (not predicates or e.get("predicate_key") in predicates)]
        nodes = sorted({slug, *(e["subject"] for e in edges), *(e["object"] for e in edges)})
        return {"root": slug, "nodes": nodes, "edges": edges}

    @wiki_tool(
        name="wiki_ask",
        **_hints(read=False),
        description=(
            "MX 백서 AI 위키로 물음에 답한다 — 서버가 목록 · 엔티티 · 검색 · 문서 · 원천 차례로 근거를 모아 답을 짓고, 근거마다 "
            "[n] 각주를 단다. 위키에 답이 없으면 '위키에 아직 없다'고 하고 그 물음을 나만 보는 질문으로 남긴다(질문 id).\n\n"
            "언제 쓰나 — 위키에 근거가 있는 기술 물음에 근거 붙은 답이 필요할 때. 좋은 답이면 wiki_fileback 으로 위키에 문답 "
            "문서로 남긴다(citations · scope 를 그대로 넘긴다). 직접 문서를 골라 읽으려면 wiki_search → wiki_read 다. 서버 LLM "
            "을 쓰므로 느리고, 사람마다 1분에 20번까지다.\n\n"
            "돌려주는 꼴 — {answer, citations:[{n, slug, title, section, block_id, sources:[{source_id, short, title}]}], miss, "
            "question_id, pages, scope}. scope 는 읽은 근거 모두의 보이기 범위다. 부를 때마다 위키 기록이 남고, 답이 없으면 "
            "질문 대기열에 남는다."
        ),
    )
    def wiki_ask(question: Annotated[str, Field(description="물음 한 문장(예 'A 모델 힌지 균열의 주된 원인은?')")]) -> _WIKI_ANSWER:
        data, _ = _make_client().wiki("POST", "/ask", body={"question": question})
        return data or {}

    @wiki_tool(
        name="wiki_log",
        **_hints(read=True),
        description=(
            "MX 백서 AI 위키의 활동 기록 최근 n 줄을 돌려준다 — 원천 들이기 · 묻기 · 검토 · 되돌림 · 점검처럼 위키에 일어난 일을 "
            "덧붙이기만 하는 기록이다. 새것이 먼저 온다.\n\n"
            "언제 쓰나 — 위키에 최근 무엇이 들어오고 바뀌었는지 볼 때, 내가 보낸 원천(wiki_submit_source) · 제안(wiki_propose) · "
            "문답(wiki_fileback)이 처리됐는지 확인할 때. op 는 일의 이름(ingest · query · review · revert · lint …)이다. 결함 "
            "목록은 wiki_lint_report, 답하지 못한 물음은 wiki_questions, 문서 목록은 wiki_index 다.\n\n"
            "돌려주는 꼴 — 글 목록 ['[YYYY-MM-DD HH:MM] op | 제목'](시각은 분까지). 내가 볼 수 있는 기록만. n 은 1 ~ 200 — 더 "
            "오래된 기록은 이 도구로 보지 않는다."
        ),
    )
    def wiki_log(n: Annotated[int, Field(description="최근 몇 줄(1 ~ 200, 기본 20 — 넘으면 200 으로)", json_schema_extra={"minimum": 1, "maximum": 200})] = 20) -> _WIKI_LOG:
        rows, _ = _make_client().wiki("GET", "/log", query={"limit": max(1, min(n, 200))})
        return [f"[{(r.get('at') or '')[:16].replace('T', ' ')}] {r.get('op')} | {r.get('title')}" for r in rows or []]

    @wiki_tool(
        name="wiki_lint_report",
        **_hints(read=True),
        description=(
            "MX 백서 AI 위키의 점검(lint) 결과를 돌려준다 — 내가 볼 수 있는 열린 결함(규칙 · 심각도 · 한 줄 설명 · 걸린 문서 · "
            "남긴 질문)과 규칙별 수, 마지막 점검 때. 고아 문서 · 근거 없음 · 낡음 · 모순 · 빠진 문서 · 빠진 링크 · 빈틈 · 스키마 · "
            "검토 멈춤을 잡는다.\n\n"
            "언제 쓰나 — 위키 품질을 돌아볼 때, 고칠 거리를 찾아 wiki_propose 로 제안하거나 원천을 보탤(wiki_submit_source) 때. "
            "답하지 못한 물음은 wiki_questions, 최근 활동은 wiki_log 다.\n\n"
            "돌려주는 꼴 — {last_run, by_rule, total, findings:[{rule, severity, title, status, docs, question_id}]}. findings 는 "
            "최대 limit 개 — total 이 그보다 크면 잘린 것이니 rule 로 좁힌다."
        ),
    )
    def wiki_lint_report(
        rule: Annotated[Literal["", "orphan", "uncited", "stale", "contradiction", "missing_page", "missing_link", "gap", "schema",
                                "stuck_review"], Field(description=(
            "규칙 하나로 거른다 — orphan(아무도 안 가리킴) · uncited(근거 없음) · stale(낡음) · contradiction(모순) · "
            "missing_page(빠진 문서) · missing_link(빠진 링크) · gap(빈틈) · schema(꼴 어긋남) · stuck_review(검토 멈춤). 비우면 모두"))] = "",
        limit: Annotated[int, Field(description="돌려줄 결함 최대 수(1 ~ 200, 기본 30 — 넘으면 200 으로)", json_schema_extra={"minimum": 1, "maximum": 200})] = 30,
    ) -> _WIKI_LINT:
        rows, meta = _make_client().wiki("GET", "/lint/findings",
                                         query={"rule": rule or None, "limit": max(1, min(limit, 200))})
        meta = meta or {}
        return {"last_run": meta.get("last_run"), "by_rule": meta.get("by_rule") or {}, "total": meta.get("total", 0),
                "findings": [{**{k: f.get(k) for k in ("rule", "severity", "title", "status", "question_id")},
                              "docs": [d.get("slug") for d in f.get("docs") or []]} for f in rows or []]}

    @wiki_tool(
        name="wiki_questions",
        **_hints(read=True),
        description=(
            "MX 백서 AI 위키의 질문 대기열을 돌려준다 — 위키가 아직 답하지 못했거나 사람 · 실험이 필요한 물음과 그 상태 · 물은 "
            "수 · 내가 물었는지. 내가 볼 수 있는 물음만.\n\n"
            "언제 쓰나 — 위키에 무엇이 비어 있는지 볼 때, 답할 수 있는 물음을 찾아 원천을 보탤(wiki_submit_source) 때. 새 물음을 "
            "남기려면 wiki_add_question, 물음에 바로 답을 받으려면 wiki_ask 다. 점검이 찾은 결함은 wiki_lint_report 다.\n\n"
            "돌려주는 꼴 — [{id, text, status, asked_count, mine}]. asked_count 는 같은 물음을 물은 수(클수록 많이 궁금해한다), "
            "mine 은 내가 물었는지. 최대 limit 개(1 ~ 200)이고 다음 쪽은 없다 — 다 차면 status 로 좁힌다."
        ),
    )
    def wiki_questions(
        status: Annotated[Literal["", "open", "asking", "answered", "needs_human", "needs_experiment", "closed", "dropped"],
                          Field(description=(
                              "상태로 거른다 — open(기본, 열림) · asking(묻는 중) · answered(답함) · needs_human(사람이 답해야) · "
                              "needs_experiment(실험이 필요) · closed(닫힘) · dropped(버림). 비우면 모든 상태"))] = "open",
        limit: Annotated[int, Field(description="돌려줄 최대 수(1 ~ 200, 기본 50 — 넘으면 200 으로)", json_schema_extra={"minimum": 1, "maximum": 200})] = 50,
    ) -> _WIKI_QUESTIONS:
        rows, _ = _make_client().wiki("GET", "/questions", query={"status": status or None, "limit": max(1, min(limit, 200))})
        return rows or []

    @wiki_tool(
        name="wiki_submit_source",
        **_hints(read=False, idempotent=True),
        description=(
            "MX 백서 AI 위키에 원천 하나를 들인다 — 해석 결과 · 현장 불량 · 보고서 · 문답 · 메모 같은 기록을 정해진 봉투"
            "(mxwp-source/1)에 담아 보내면, 위키가 그것을 근거로 문서를 짓거나 고친다(ingest=true). 근거가 원천에 남는다.\n\n"
            "언제 쓰나 — 위키에 새 사실을 들일 때 — 위키 문서를 직접 고치지 않고 이 길로 넣는다. 문서 문장을 고치자는 것은 "
            "wiki_propose(사람이 검토), wiki_ask 의 답을 남기는 것은 wiki_fileback 이다. 같은 원천(같은 출처 · ref)을 다시 보내면 "
            "새로 만들지 않고 그것을 돌려준다(dedup).\n\n"
            "돌려주는 꼴 — {id, short, dedup, doc_slug, ingest_state}. 봉투 꼴이 틀리면 키별 오류(422)다. 보이기 범위는 내가 가진 "
            "토큰 안에서만, 주인은 나다. 쓰기 권한(write scope) 토큰이 필요하다."
        ),
    )
    def wiki_submit_source(
        envelope: Annotated[dict[str, Any], Field(
            description=(
                "원천 봉투 — {schema: 'mxwp-source/1', kind, origin: {system, ref, rev?, url?}, title, captured_at, audience, "
                "sensitivity, body, owner?, subject_hints?, attachments?}. 모르는 키는 거부된다. body 꼴은 kind 마다 다르다"),
            json_schema_extra=_ENVELOPE_SCHEMA,
        )],
        ingest: Annotated[bool, Field(description="true(기본)면 받자마자 위키에 들인다. false 면 원천만 남긴다")] = True,
    ) -> _WIKI_SOURCE_IN:
        client = _make_client()
        _require_token(client)
        data, _ = client.wiki("POST", "/sources", body=envelope, query={"ingest": "true" if ingest else "false"})
        return data or {}

    @wiki_tool(
        name="wiki_fileback",
        **_hints(read=False, idempotent=True),
        description=(
            "wiki_ask 로 받은 답을 MX 백서 AI 위키에 문답으로 남긴다 — 문답(qa) 원천을 만들어 들이고, 위키가 문답 문서로 짓는다. "
            "답의 [n] 각주는 남긴 근거 차례로 바뀐다.\n\n"
            "언제 쓰나 — wiki_ask 의 답이 쓸 만해 다음 사람도 보게 하고 싶을 때. citations 는 wiki_ask 의 각주를, audience 는 "
            "wiki_ask 의 scope 를 그대로 넘긴다. 위키에 없는 새 사실은 wiki_submit_source, 문서 문장 고치기는 wiki_propose 다. "
            "같은 문답을 다시 보내면 새로 만들지 않는다(dedup).\n\n"
            "돌려주는 꼴 — {id, short, dedup, audience, ingest_state}. 보이기 범위는 근거보다 넓게 남기지 못하고(422) 내 토큰 "
            "밖이면 막힌다(403). 쓰기 권한(write scope) 토큰이 필요하다."
        ),
    )
    def wiki_fileback(
        question: Annotated[str, Field(min_length=2, max_length=2000, description="물음(2 ~ 2,000자) — wiki_ask 에 보낸 그대로")],
        answer: Annotated[str, Field(min_length=1, max_length=20000, description="답(1 ~ 20,000자) — wiki_ask 의 answer 그대로([n] 각주 포함)")],
        citations: Annotated[list[dict[str, Any]], Field(
            description="각주 — wiki_ask 의 citations 를 그대로(항목마다 slug 필수, block_id · n 은 있으면). 30개까지",
            json_schema_extra={"maxItems": 30, "items": {"type": "object", "required": ["slug"], "properties": {
                "slug": {"type": "string", "description": "근거 문서 slug"},
                "block_id": {"type": ["string", "null"], "description": "근거 블록 id"},
                "n": {"type": ["integer", "null"], "minimum": 1, "maximum": 999, "description": "답의 [n]"}}}},
        )],
        outcome: Annotated[Literal["solved", "partial", "unknown"], Field(description=(
            "답의 결말 — solved(기본, 풀림) · partial(일부만) · unknown(위키로는 모름)"))] = "solved",
        audience: _WikiAudience = None,
    ) -> _WIKI_FILED:
        client = _make_client()
        _require_token(client)
        body = {"question": question, "answer": answer, "outcome": outcome,
                "citations": [{"slug": c.get("slug"), "block_id": c.get("block_id"), "n": c.get("n")} for c in citations],
                **({"audience": audience} if audience else {})}
        data, _ = client.wiki("POST", "/fileback", body=body)
        return data or {}

    @wiki_tool(
        name="wiki_propose",
        **_hints(read=False),
        description=(
            "MX 백서 AI 위키 문서를 고치자는 제안을 낸다 — 블록 넣기 · 고치기 · 지우기(ops)와 위키 관계 더하기(relations)를 "
            "한 묶음으로. 바로 바뀌지 않고 늘 사람이 검토한다(검토 대기열). 넣고 고치는 블록에는 원천 근거(cites)를 단다 — "
            "숫자는 원천 값 그대로.\n\n"
            "언제 쓰나 — wiki_read · wiki_lint_report 로 틀린 문장 · 빠진 내용을 찾았을 때. 위키 문서는 insert_block · "
            "update_block 으로 고치지 못한다(서버가 막는다). 새 사실 자체를 들이려면 wiki_submit_source, 답을 남기려면 "
            "wiki_fileback 이다. block_id 는 wiki_read 의 blocks[].id, 근거 sid 는 cites[].short 다.\n\n"
            "돌려주는 꼴 — {id, short, status, validation}. ops · relations 중 하나는 있어야 한다. 근거 · 술어가 틀리면 HTTP 오류 "
            "없이 status=failed 와 validation 에 까닭이 온다 — 고쳐 다시 낸다. 쓰기 권한(write scope) 토큰이 필요하다."
        ),
    )
    def wiki_propose(
        summary: Annotated[str, Field(min_length=1, max_length=1000, description="제안 요약(1 ~ 1,000자) — 검토자가 처음 읽는다")],
        ops: Annotated[list[dict[str, Any]] | None, Field(
            max_length=80,
            description=(
                "블록 변경(80개까지) — {op: 'block.insert', doc, section, after?, block, cites, why} · {op: 'block.update', doc, "
                "block_id, block, cites, why} · {op: 'block.delete', doc, block_id, why}. block 은 paragraph · list · table · "
                "callout, cites 는 [{sid: 'src_…', loc, quote?}]"),
            json_schema_extra={"anyOf": [{"type": "array", **_PROPOSE_OPS}, {"type": "null"}]},
        )] = None,
        relations: Annotated[list[dict[str, Any]] | None, Field(
            max_length=40,
            description="위키 관계 더하기(40개까지) — {subject, predicate(위키 술어 key), object, cites?, confidence?, why}",
            json_schema_extra={"anyOf": [{"type": "array", **_PROPOSE_RELATIONS}, {"type": "null"}]},
        )] = None,
    ) -> _WIKI_PROPOSAL:
        client = _make_client()
        _require_token(client)
        data, _ = client.wiki("POST", "/propose", body={"summary": summary, "ops": ops or [], "relations": relations or []})
        return data or {}

    @wiki_tool(
        name="wiki_add_question",
        **_hints(read=False),
        description=(
            "MX 백서 AI 위키의 질문 대기열에 물음 하나를 남긴다 — 위키가 아직 답하지 못하는 것을 적어 두면 원천을 보탤 사람 · "
            "점검이 본다. 같은 물음이 이미 있으면 새로 만들지 않고 물은 수만 오른다.\n\n"
            "언제 쓰나 — wiki_ask 가 답하지 못했는데 다른 사람도 보게 남기고 싶을 때(wiki_ask 가 남기는 질문은 나만 본다), 위키에 "
            "채워야 할 주제를 적을 때. 대기열을 보려면 wiki_questions, 답이 있으면 바로 wiki_submit_source 로 원천을 들인다.\n\n"
            "돌려주는 꼴 — {id, asked_count, created, audience}. created=false 면 같은 물음에 물은 수가 오른 것이다. 보이기 범위는 "
            "비우면 나만 — 내 토큰 밖은 막힌다. 쓰기 권한(write scope) 토큰이 필요하다."
        ),
    )
    def wiki_add_question(
        text: Annotated[str, Field(min_length=2, max_length=2000, description="물음(2 ~ 2,000자)")],
        priority: Annotated[int, Field(ge=1, le=5, description="중요도(1 ~ 5, 기본 3 — 클수록 급하다)")] = 3,
        audience: _WikiAudience = None,
    ) -> _WIKI_QUESTION:
        client = _make_client()
        _require_token(client)
        data, _ = client.wiki("POST", "/questions", body={"text": text, "priority": priority,
                                                          **({"audience": audience} if audience else {})})
        return data or {}

    return mcp


# ── entry point ────────────────────────────────────────────────────


def _wiki_switch() -> bool | None:
    """위키가 켜졌나 — `GET /api/v1/wiki/health`(인증 없음). 200 이면 True, 404 `wiki_disabled`(꺼짐)면 False, 닿지 않거나
    다른 오류면 None(모름).

    모름이면 http 모드는 wiki_* 를 싣지 않고 뜬 뒤 `_watch_wiki` 가 다시 본다(닫힌 쪽 — 10-30 MW-01 다시). 감시가 MCP 를 API 보다
    먼저 살리면 위키가 꺼진 박스의 챗에도 위키 도구가 보였다. mxwp-mcp 는 mxwp_api 인스턴스 안에서 같이 뜨고 지므로 WIKI_ENABLED 를
    바꾸면(API 재기동) 다시 본다.
    """
    try:
        _make_client().wiki("GET", "/health")
    except _api().ApiError as e:
        return False if e.status == 404 and e.code == "wiki_disabled" else None
    except Exception:  # noqa: BLE001 — 닿지 않으면 모름
        return None
    return True


def _open_wiki(mcp: FastMCP) -> int:
    """미뤄 둔 wiki_* 를 싣는다 — 실은 수. `_watch_wiki` 의 스레드에서 불러도 된다 — FastMCP 의 도구 표는 dict 라 넣기와
    목록 만들기(list(values()))가 GIL 아래 한 번에 끝난다."""
    n = len(_WIKI_HELD)
    for fn, kw in _WIKI_HELD:
        mcp.tool(**kw)(fn)
    _WIKI_HELD.clear()
    return n


def _watch_wiki(mcp: FastMCP, every: float = _WIKI_RECHECK_S) -> threading.Thread:
    """뜰 때 위키 켜짐을 몰랐으면 갈릴 때까지 `every` 초마다 다시 본다 — 켜짐이면 그때 싣고(게이트웨이는 백엔드 도구 목록을
    60초마다 다시 받는다), 꺼짐이면 닫힌 채 둔다."""
    def run() -> None:
        state = None
        while state is None:
            time.sleep(every)
            state = _wiki_switch()
        if state:
            print(f"mxwp-mcp: 위키 켜짐 — 미뤄 둔 위키 도구 {_open_wiki(mcp)}개를 실었다", file=sys.stderr, flush=True)

    t = threading.Thread(target=run, name="mxwp-wiki-switch", daemon=True)
    t.start()
    return t


def main(argv: list[str] | None = None) -> None:
    global _rag_dir, _system_prompt_path
    p = argparse.ArgumentParser(prog="mxwp-mcp")
    p.add_argument("--version", action="version", version="mxwp-mcp 1.0.0")
    p.add_argument(
        "--rag-dir",
        type=Path,
        default=None,
        help="Directory holding chunks.jsonl + index files (default: ./rag next to binary).",
    )
    p.add_argument(
        "--system-prompt",
        type=Path,
        default=None,
        help="Path to llm-system-prompt.md (default: sibling to binary).",
    )
    p.add_argument(
        "--http",
        action="store_true",
        help="Serve over streamable-http instead of stdio (container Python only; "
        "per-request Authorization: Bearer token). Default: stdio.",
    )
    p.add_argument(
        "--host",
        default="127.0.0.1",
        help="Bind host for --http (default: 127.0.0.1).",
    )
    p.add_argument(
        "--port",
        type=int,
        default=8765,
        help="Bind port for --http (default: 8765).",
    )
    args = p.parse_args(argv)
    _rag_dir = (args.rag_dir or _default_rag_dir()).resolve()
    _system_prompt_path = (args.system_prompt or _default_system_prompt()).resolve()
    wiki = _wiki_switch()
    if wiki is None and not args.http:
        wiki = True  # stdio — 클라이언트가 도구 목록을 한 번만 받아 늦게 실으면 못 본다
    server = build_server(http=args.http, wiki=wiki)
    if wiki is None:
        print("mxwp-mcp: API 에 닿지 않아 위키 켜짐을 모른다 — 위키 도구를 미루고 다시 본다", file=sys.stderr, flush=True)
        _watch_wiki(server)
    if args.http:
        server.settings.host = args.host
        server.settings.port = args.port
        server.run(transport="streamable-http")
    else:
        server.run("stdio")


if __name__ == "__main__":
    main()
