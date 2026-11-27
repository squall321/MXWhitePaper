# MX 백서 MCP 현대화 — 결정과 까닭

> 할 일은 [checklist.md](checklist.md). 포털 정본 `docs/mcp-modernize/contract.md` 의 P1 · C1 ~ C9 를 이 리포의 MCP 서버에 맞춘다.

## 2026-11-27 — 시작(포털 hwaxportal-71 요청)

- **서버 자리** — `dist/llm-docx-toolkit/mcp/server.py` 하나(공식 SDK 1.27.1 의 `FastMCP`, 컨테이너 Python 3.12). http 모드는
  `python3 -m mcp --http`(dev 는 포털 `services.sh`, 박스는 `infra/systemd/mxwp-mcp-http.service`)로 `mxwp_api` 인스턴스 안 :8765 에서
  돈다. stdio 는 사용자 PC 의 바이너리(build.py 가 얼린다). 도구는 stdio 43 · http 41(서버 경로 도구 셋 빼고 `upload_image_bytes` 더함).
- **세션 방식** — 지금은 FastMCP 기본(세션을 쥔다, `Mcp-Session-Id`). 서버 → 클라이언트 채널(elicitation · sampling · list_changed ·
  roots · progress · 로그 알림)은 하나도 쓰지 않는다. 위키 도구를 늦게 싣는 `_watch_wiki` 도 알림 없이 표에 넣기만 해 게이트웨이가
  60초마다 다시 받는다 — stateless 에서도 그대로 돈다.
- **결과 스키마는 문서 꼴로 싣는다.** SDK 1.27 은 반환 타입이 모델이면 결과를 그 모델로 검증하고(어긋나면 도구 오류) TypedDict 는
  모르는 키를 버린다. 그래서 런타임 타입은 `dict[str, Any]` · `list[dict[str, Any]]` 그대로 두고, `RootModel` 의 `json_schema_extra` ·
  `WithJsonSchema` 로 필드만 스키마에 적는다 — 나가는 결과 바이트가 바뀌지 않는다. 게이트웨이의 파이썬 클라이언트는 structuredContent 를
  outputSchema 로 검증하므로, API 가 그대로 넘기는 값은 null 을 허용하고 추가 키를 허용하며 required 는 MCP 가 스스로 짓는 키만 둔다.
- **P3 오류 꼴은 2단계로 미룬다.** 게이트웨이가 `인증 실패 (401): …` 문구를 읽어 위임을 다시 발급한다 — 오류를 JSON 으로 바꾸면 그
  고리가 끊긴다. SDK 2.x 로 옮길 때 게이트웨이와 함께 맞춘다.
- **http 모드의 `export_document` 는 서버에 파일을 쓰지 않는다(보안 · `b588a71`).** 일반 `@mcp.tool` 이라 http 모드에도 실렸고,
  `out_path` 가 `mxwp_api` 인스턴스 안의 경로라 write scope 를 가진 사람이 리포 마운트(`/workspace`)의 파일을 내보내기 바이트로
  덮어쓸 수 있었다(markdown 내보내기는 내용을 고를 수 있다 — dev 는 `--reload` 라 코드 실행까지 이어진다). 서버 경로 도구를 http
  모드에서 뺀 것과 같은 까닭. 게이트웨이 · 포털은 이 도구를 이름 · 설명으로만 다루고 서버 쪽 파일에 기대지 않는다(찾아 봤다).
- **경계는 두 가지로.** API 가 거부하던 범위(list · search limit 1 ~ 100, glossary size 1 ~ 200, subgraph depth 1 ~ 4, priority
  1 ~ 5, 글 길이)는 `Field` 로 강제해도 결과가 같다. MCP 가 조용히 줄이던 범위(wiki_graph depth ≤ 2, 위키 n · limit ≤ 200)와 상한이
  없던 `query_rules.k` 는 줄이기를 그대로 두고 스키마에만 적었다 — 처음엔 강제했다가 기존 시험(깊이 5 → 2)이 깨져 되돌렸다.
- **enum 으로 닫지 않은 것.** `create_relationship.predicate` 는 캐논을 key 가 아니라 한국어 술어 글자로 찾아 역방향을 채운다 — key 로
  닫으면 그 고리가 끊긴다. 설명에 캐논 열 개 글자를 적었다. 파트 · 태그 · 분야 · 엔티티 유형 · 위키 술어는 열린 집합(관리자 · 위키 설정이
  늘린다)이라 씨앗만 설명에. 보이기 범위 토큰 꼴은 스키마에 pattern 으로 적기만 한다 — 서버가 앞뒤 공백을 지운 뒤 검사해 로컬에서
  강제하면 지금 통과하는 값을 막는다.
- **결과 스키마 검증.** 시험이 도는 동안 모든 도구 결과를 그 도구의 outputSchema 로 jsonschema 검증하는 일회성 플러그인으로 37건,
  시험이 부르지 않는 11개 도구는 null 섞인 가짜 응답으로 11건을 따로 검증했다 — 어긋남 0. 처음 적은 꼴에서 짧은 id 로 원천을 찾는다는
  설명(`wiki_source` 는 UUID 만 받는다)을 API 를 보고 바로잡았다.
- **목록 도구의 total · 다음 쪽(C8)은 이번에 안 한다.** `list_documents` · `search_documents` · `search_knowledge` · `wiki_questions`
  는 결과가 목록이라 total 을 실으려면 꼴이 바뀐다(게이트웨이 · 루틴이 깨진다). 대신 설명에 '최대 limit 개, 다음 쪽 없음 — 좁혀 다시'
  를 적었다. `list_glossary` · `wiki_lint_report` 는 total 이 이미 있다.
