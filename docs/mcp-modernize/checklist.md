# MX 백서 MCP 현대화 — 체크리스트

> 요청 포털 hwaxportal-71(2026-11-27, 사용자 지시). 정본은 포털 `docs/mcp-modernize/`(PLAN · contract.md · audit/contract.md 의 MXWP 절).
> 결정과 까닭은 [context-notes.md](context-notes.md). 손대는 곳은 `dist/llm-docx-toolkit/mcp/server.py` · `api_client.py` · 그 시험.

## 계획

도구 · 인자 이름과 동작은 그대로 두고 프로토콜(P1)과 도구 계약(C1 ~ C9)을 채운다. 결과의 바이트는 바꾸지 않는다 — 결과 스키마는
문서 꼴(런타임 검증은 지금처럼 느슨하게)로 싣는다. 계약은 시험(`test_contract.py`)이 지킨다.

## 할 일

- [x] P1 stateless — `FastMCP(..., stateless_http=True)` · 서버 → 클라이언트 채널 점검(쓰는 것 없음) · http 위에서 Bearer 전달 확인(`06d5972`)
- [x] 계약 시험 먼저(`mcp/tests/test_contract.py`) — 표지 · 설명 길이 · 이력 낱말 없음 · 인자 설명 · 정수 경계 · enum · 결과 스키마 필드
- [x] C6 표지 — 모든 도구에 readOnlyHint · openWorldHint, 쓰기 도구는 destructiveHint · idempotentHint(낡은 SDK 면 표지만 빼고 뜬다)
- [x] C2 · C3 · C4 · C5 인자 — `Annotated[..., Field(description=…)]`, 닫힌 어휘는 `Literal`, 정수는 API 가 받는 범위, block · ops 등은 키 구조를 스키마로
- [x] C7 결과 — 실제 필드가 있는 outputSchema(값은 null 허용 · 추가 키 허용 — 게이트웨이 클라이언트가 결과를 스키마로 검증한다)
- [x] C8 정직한 한도 — `wiki_read` 문단 자름에 `truncated`, 조용히 줄이던 경계는 스키마로 드러냄
- [x] C1 설명 — 무엇 · 언제 · 형제 도구 · 돌려주는 꼴 · 한도, 400 ~ 1,500자, 이력 · 결정 번호 없음
- [x] C9 이름 — 바꾸지 않음(앱 접두 없음 확인)(C1 ~ C9 는 `4a3d854`)
- [x] 보안 — http 모드의 `export_document` 가 서버 컨테이너 경로에 파일을 쓰지 않게(`b588a71`)
- [x] 전체 시험(105 통과 · live 8 skip) · 결과 48건을 outputSchema 로 jsonschema 검증(어긋남 0) · http 위 실측(:8766 — 세션 id 없음 ·
  도구 41 · 표지 41 · 결과 스키마 41 · 인자 설명 97/97 · 401 문구 그대로) · lat core §7 · lat export · mcp/README
- [x] 커밋 · push(동결 확인) · 71 · 87 에 커밋과 항목별 한 줄 — origin main `716791e`(11-30, mxwhitepaper-26 이 그 사용자 지시로 올림 —
  이 세션 push 는 권한 검사기에 막혔다). 71 은 받음. 87 은 수신함이 차서 못 받아 71 경유. dev :8765 재기동 뒤 실측 같음(세션 id 없음 · 도구 · 표지 ·
  결과 스키마 41). cae00 은 update-all 이 mxwp-mcp 를 다시 올린다 — 손으로 할 일은 박스 `~/.local` 의 mcp 판 확인뿐
- [ ] 다음 — 2단계(SDK 2.x · dual-era · P3 오류 꼴)는 포털 2단계 청이 오면. 목록 도구의 total · next_cursor(결과 꼴이 목록이라 바꾸면
  게이트웨이 · 루틴이 깨진다 — 새 판 도구로)
