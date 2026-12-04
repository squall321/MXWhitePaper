# MCP Server — `mxwp-mcp`

LLM (Claude Desktop, Claude Code 등) 이 MXWhitePaper 를 직접 다루게 해주는
stdio MCP 서버. 두 가지를 한다:

1. **RAG 검색** — block JSON 작성 룰을 로컬 인덱스에서 질의 (오프라인 동작)
2. **문서 읽기/쓰기** — 위키 REST API 를 대신 호출해 문서를 읽고, 블록을
   삽입/수정/삭제 (ETag 잠금 + 로컬 스키마 선검증 자동 처리)

읽기/쓰기 도구는 `MXWP_API_URL` 로 API 서버에 접근하고, **쓰기 도구는
`MXWP_API_TOKEN` (write scope) 이 반드시 필요**하다 — 발급법은 아래
[API 토큰 발급](#api-토큰-발급) 참고.

## 도구

### RAG (오프라인 — API 서버 불필요)

| 이름 | 설명 |
|---|---|
| `query_rules(query, k=5, backend="st")` | block 작성 룰 top-k chunks 검색 |
| `read_chunk(chunk_id)` | 단일 chunk 의 원문 + metadata |
| `mxwp_system_prompt()` | `llm-system-prompt.md` 전체 (prompt primitive) |

### 문서 읽기 (`MXWP_API_URL` 필요, 토큰은 선택)

| 이름 | 반환 |
|---|---|
| `list_documents(q="", limit=20)` | `[{slug, title, part, updated_at}]` |
| `get_document_outline(slug)` | `{title, etag, sections:[{id, number, title, blocks:[{id, type, hint}]}]}` — block 별 한 줄 hint 만 담은 구조 지도 (토큰 절약) |
| `get_section(slug, section_id)` | 섹션의 블록 전체 JSON |
| `get_block(slug, block_id)` | 블록 한 개의 전체 JSON |

### 문서 쓰기 (`MXWP_API_TOKEN` — write scope — 필수)

| 이름 | 반환 |
|---|---|
| `create_document(title, slug?, part_slug?, summary?)` | `{slug, url}` |
| `insert_block(slug, section_id, block, after_block_id?)` | `{block_id}` |
| `update_block(slug, block_id, block)` | `{ok, version}` |
| `delete_block(slug, block_id)` | `{ok}` |
| `move_block(slug, block_id, target_section_id, after_block_id?)` | `{ok}` |
| `validate_block(block)` | `{valid, errors:[{path, message}]}` — 로컬 jsonschema 만, API 호출 없음 |
| `import_file(path, kind="auto", save=True)` | docx/pptx/xlsx/pdf 를 서버 import 엔드포인트로 보내 위젯 분배된 DocumentJSON 으로 변환. `save=True` (기본) 면 바로 새 문서로 저장하고 `{slug, title, sections, message, summary}` 반환. `save=False` 면 저장 없이 요약만 (`slug` 없음). `kind` 는 확장자 자동판정 |
| `upload_image(path)` | `{image_id, image_url?, deduped}` — **로컬 파일** 이미지 (png/jpg/jpeg/gif/webp/svg) 를 2-phase presigned 흐름 (init → PUT → finalize) 으로 업로드. 셸/로컬 접근 가능한 환경 (Claude Code) 용. 같은 sha256 은 dedup |
| `upload_image_from_url(url, filename?)` | `{image_id, image_url?, deduped}` — **웹 URL** 이미지를 **서버가 직접 받아** 업로드 (바이트가 모델/클라이언트를 안 거쳐 **크기·화질 제약 없음**). 공개 http/https 만 (사설·내부 주소 차단). **권장 경로** |
| `upload_image_base64(filename, data_base64, mime_type?)` | `{image_id, image_url?, deduped}` — **작은 로컬 이미지** 를 base64 로 업로드 (Claude Desktop 처럼 로컬 경로를 못 주는 환경). base64 가 모델 출력 토큰을 소모하므로 **≈256KB 이하 전용** (큰 파일 거부) |
| `upload_image_bytes(filename, data_base64, mime, sha256)` | `{image_id, image_url?, deduped}` — **http 모드 전용, 서버 쪽 호출자(HWAX 게이트웨이 `figure_to_doc`)용.** 모델은 쓰지 않는다. sha256 검사 · png/jpeg/gif/webp 만 (svg 거부) · 크기 상한은 API 의 `IMAGE_MAX_BYTES`(20MB) |
| `extract_pptx_images(path)` | `{source, images:[{image_id, ...}], extracted, ...}` — **.pptx 속 그림들** 을 각각 별도 이미지로 추출해 여러 `image_id` 반환. 각 id 를 `insert_image_block` 에 차례로 삽입 |
| `insert_image_block(slug, section_id, image_id, alt?, caption?, after_block_id?)` | `{block_id}` — 위 업로드 도구가 준 `image_id` 로 ImageBlock 삽입 |

### AI 위키 (`wiki_*` — docs/llm-wiki W6, CONTRACTS §7)

위키 문서(원천에서 AI 가 짓는 문서)는 위 쓰기 도구로 고치지 못한다(서버 409 `WIKI_USE_PROPOSE`) — 쓰기는 원천 · 되쌓기 ·
제안(늘 검토)으로. 게이트웨이에 붙인 뒤에는 **게이트웨이 `tools/list`** 로 이 도구들이 뜨는지 확인한다. 순수 읽기 아홉은
`readOnlyHint` 를 달아 읽기 전용 PAT 로도 쓸 수 있다(`wiki_ask` 는 답이 없으면 질문을 남겨 빠진다).

| 이름 | 읽기/쓰기 | 반환 |
|---|---|---|
| `wiki_index(kind?)` | 읽기 | 목록 마크다운(갈래별 · 한 줄 요약) |
| `wiki_search(query)` | 읽기 | `{pages:[{slug, title, kind, via}], entities}` — 물음 속 엔티티 · 검색 |
| `wiki_read(slug, with_citations=True)` | 읽기 | 절 · 블록(id · 글) + 블록별 근거 |
| `wiki_source(id)` | 읽기 | 원천 한 건(범위 안일 때만) |
| `wiki_entity(name? \| id?, type?)` | 읽기 | 이름이면 판정(exact · candidates · none — 고르지 않는다) · exact 면 엔티티 · 문서 · 위키 관계(깊이 1) |
| `wiki_graph(slug, depth≤2, predicates?)` | 읽기 | 위키 관계 이웃 |
| `wiki_ask(question)` | 읽기 | 위키로 지은 답 + 각주 · 없으면 `miss` + 질문 id(나만 보는 질문) |
| `wiki_log(n)` · `wiki_lint_report()` · `wiki_questions(status?)` | 읽기 | 기록 꼬리 · 점검 요약(W7) · 질문 대기열 |
| `wiki_submit_source(envelope, ingest=True)` | 쓰기 | 원천 봉투 → `{id, short, dedup, doc_slug, ingest_state}` |
| `wiki_fileback(question, answer, citations, outcome?, audience?)` | 쓰기 | 묻기의 답 → qa 원천(범위는 근거보다 넓지 않게) |
| `wiki_propose(summary, ops?, relations?)` | 쓰기 | 변경 묶음 → 늘 검토 큐 |
| `wiki_add_question(text, priority?, audience?)` | 쓰기 | 질문 대기열에 물음 |

block JSON 을 어떻게 짜야 하는지는 외우지 말고 `query_rules` 로 검색하거나
`mxwp_system_prompt` 를 읽는다 (예: `query_rules("callout 블록 형식")`).

### 쓰기 도구의 자동 처리 3가지

| 처리 | 내용 |
|---|---|
| 로컬 선검증 | `insert_block`/`update_block` 은 전송 전에 block 을 `packages/shared/schemas/document.json` 의 해당 Block 정의로 검증. 실패하면 **API 호출 없이** path 별 에러를 반환 — 블록을 고쳐 다시 호출하면 된다 |
| ETag 잠금 | 도구가 내부에서 문서의 ETag (`W/"<doc_id>-<version>"`) 를 받아 `If-Match` 헤더로 전송. 충돌 (409/412) 시 "문서가 그 사이 변경됨 — outline 다시 읽고 재시도" 에러 |
| 에러 변환 | API 의 에러 envelope (`{"error": {code, message}}`) 를 사람이 읽을 메시지로 변환 |

## 설정

환경변수 두 개 (쓰기 도구를 쓸 때만 토큰 필요):

| env | 기본 | 설명 |
|---|---|---|
| `MXWP_API_URL` | `http://127.0.0.1:8800` | 위키 API 서버 주소 (**origin 까지만 — `/api/v1` 은 붙이지 않는다**. 클라이언트가 경로를 추가함) |
| `MXWP_API_TOKEN` | (없음) | `Authorization: Bearer` 로 전송되는 개인 API 토큰. **write scope** 필요 |

`MXWP_API_URL` 은 배포 환경에 따라 다르다 — **`/api/v1` 없이** origin (+ 서브경로) 까지만:

| 환경 | `MXWP_API_URL` |
|---|---|
| 로컬 dev | `http://127.0.0.1:8800` |
| HWAX 포탈 (서브경로) | `https://hwax.sec.samsung.net/mx-white-paper` |
| 단독 배포 (루트) | `https://<host>` |

> **가장 쉬운 방법**: 위키 웹에서 **write scope 토큰을 발급하면**, 발급 직후 모달의
> "Claude Desktop / Code 에 바로 등록하기" 를 열어 **이 배포에 맞는 `MXWP_API_URL` 과
> 토큰이 채워진 config 블록을 통째로 복사**할 수 있다. `command` 경로만 내려받은
> 바이너리 위치로 바꾸면 끝. ([API 토큰 발급](#api-토큰-발급) 참고.)

### Claude Desktop

config 파일 위치:

| OS | 경로 |
|---|---|
| macOS | `~/Library/Application Support/Claude/claude_desktop_config.json` |
| Windows | `%APPDATA%\Claude\claude_desktop_config.json` |

```json
{
  "mcpServers": {
    "mxwp-rag": {
      "command": "/absolute/path/to/llm-docx-toolkit/bin/mxwp-mcp-linux",
      "args": [
        "--rag-dir", "/absolute/path/to/llm-docx-toolkit/rag",
        "--system-prompt", "/absolute/path/to/llm-docx-toolkit/llm-system-prompt.md"
      ],
      "env": {
        "MXWP_API_URL": "http://127.0.0.1:8800",
        "MXWP_API_TOKEN": "mxwp_PASTE_YOUR_TOKEN_HERE"
      }
    }
  }
}
```

- 경로는 전부 **절대경로**. Windows 는 `command` 가 `...\bin\mxwp-mcp-win32.exe`
  이고 경로 구분자가 백슬래시 (JSON 안에서는 `\\` 로 이스케이프).
- JSON 은 주석이 안 되므로 `MXWP_API_TOKEN` 값에 발급받은 토큰을 그대로
  붙여넣는다. 읽기/RAG 만 쓸 거면 `MXWP_API_TOKEN` 줄은 지워도 된다.
- 수정 후 Claude Desktop 재시작.

`example-claude-desktop.json` 참고.

### Claude Code

한 줄 등록:

```bash
claude mcp add mxwp-rag \
  --env MXWP_API_URL=http://127.0.0.1:8800 \
  --env MXWP_API_TOKEN=mxwp_PASTE_YOUR_TOKEN_HERE \
  -- /absolute/path/to/llm-docx-toolkit/bin/mxwp-mcp-linux \
     --rag-dir /absolute/path/to/llm-docx-toolkit/rag \
     --system-prompt /absolute/path/to/llm-docx-toolkit/llm-system-prompt.md
```

또는 프로젝트 루트의 `.mcp.json` (팀 공유용 — 단, **토큰은 커밋하지 말 것**.
`.mcp.json` 에는 URL 만 넣고 토큰은 `claude mcp add --env` 나 셸 env 로):

```json
{
  "mcpServers": {
    "mxwp-rag": {
      "type": "stdio",
      "command": "/absolute/path/to/llm-docx-toolkit/bin/mxwp-mcp-linux",
      "args": ["--rag-dir", "/absolute/path/to/llm-docx-toolkit/rag"]
    }
  }
}
```

`example-claude-code.json` 참고.

## HTTP transport (register-once)

위의 stdio 방식은 **각 사용자가 toolkit 바이너리를 내려받아** 로컬에서
실행한다 (Claude Desktop 권장). 배포 환경이 MCP 서버를 **HTTP 로
호스팅**하면, 바이너리 없이 한 줄로 등록할 수 있다 (register-once):

```bash
claude mcp add --transport http mxwp \
  https://hwax.sec.samsung.net/mx-white-paper/mcp \
  --header "Authorization: Bearer mxwp_PASTE_YOUR_TOKEN_HERE"
```

- URL 은 `${origin}${BASE_URL}mcp` — 포탈 서브경로면
  `https://hwax.sec.samsung.net/mx-white-paper/mcp`, 루트 단독 배포면
  `https://<host>/mcp`. (stdio 의 `MXWP_API_URL` 과 달리 끝에 `/mcp` 가 붙는다.)
- 토큰은 `Authorization: Bearer` 헤더로 전송되고, 호스팅 서버가 요청마다
  백엔드로 그대로 forward 한다 — env 파일에 토큰을 남기지 않는다.
- 호스팅 서버에서 동작하므로 RAG 인덱스/바이너리를 각자 받지 않아도 된다.

> **stdio vs http 언제?**
> - **stdio** — 로컬 Claude Desktop. 각자 toolkit 을 내려받아 자기 머신에서
>   실행. 오프라인 RAG 가능, env 에 `MXWP_API_TOKEN` 보관.
> - **http** — 배포가 서버를 호스팅하는 경우. 바이너리·인덱스 없이 URL +
>   토큰 한 줄로 register-once. 토큰은 헤더로만 전달.

가장 쉬운 방법: write scope 토큰 발급 직후 모달의 "Claude Desktop / Code 에
바로 등록하기" 를 열면, stdio config 블록 아래에 **이 배포에 맞는 HTTP
register-once 명령**이 토큰까지 채워져 나온다 — 복사해 실행하면 끝.
([API 토큰 발급](#api-토큰-발급) 참고.)

### 호스팅 (서버 운영자용)

frozen 바이너리에는 HTTP 스택을 넣지 않는다 — HTTP transport 는 **컨테이너
Python** (`instance://mxwp_api`) 으로 호스팅한다. http 모드는 서버 쪽 경로를 읽는 도구 셋(`import_file` · `upload_image` ·
`extract_pptx_images`)을 싣지 않는다 — 그 경로는 부른 사람의 PC 가 아니라 서버 컨테이너다(10-27 MW-02). PC 파일은 RA
`prepare_upload` 길로 올린다. 거꾸로 `upload_image_bytes` 는 http 모드에만 싣는다 — 게이트웨이가 그 사람 명의로 그림 바이트를
올리는 길이고, presigned PUT 은 이 MCP 프로세스가 하므로 API 의 `MINIO_PUBLIC_ENDPOINT` 가 이 박스에서 닿아야 한다. 위키가 꺼진 박스(`/api/v1/wiki/health` 404)면 뜰 때 `wiki_*` 를 싣지 않는다(MW-01). API 에 닿지
않으면 싣지 않고 뜬 뒤 10초마다 다시 봐 켜짐이면 그때 싣는다(10-30 MW-01 다시). 한 줄 실행:

```bash
apptainer exec instance://mxwp_api bash -lc \
  'cd /workspace/dist/llm-docx-toolkit && \
   MXWP_API_URL=http://127.0.0.1:8800 \
   python3 -m mcp --http --host 127.0.0.1 --port 8765'
```

- `--http` 가 transport 를 streamable-http 로 바꾼다 (없으면 stdio — 기존 동작).
  `--host`/`--port` 로 바인드 주소 지정 (기본 `127.0.0.1:8765`). 엔드포인트는
  `/mcp` 에 마운트된다.
- 서버는 **세션을 쥐지 않는다**(`stateless_http`) — `Mcp-Session-Id` 가 없어 서버를 다시 띄우거나 여러 대로 늘려도
  클라이언트가 끊기지 않는다. 도구마다 읽기 · 쓰기 표지(readOnlyHint …)와 결과 스키마(outputSchema)를 싣는다.
- http 모드의 `export_document` 는 서버에 파일을 남기지 않고 `download_url` 만 돌려준다(`out_path` 는 무시 — 서버 쪽
  경로라서). 사용자 PC 의 stdio 는 그대로 `out_path` 에 저장한다.
- 서버는 API 와 **같은 인스턴스** 안에 떠서 `MXWP_API_URL=http://127.0.0.1:8800`
  으로 백엔드에 접근한다. 요청마다 클라이언트의 `Authorization: Bearer` 를
  백엔드로 forward 하므로 env 에 토큰을 둘 필요가 없다.
- 게이트웨이가 위임 호출에 싣는 소속 · 플랫폼 증명 머리글 넷(`X-Heax-User-Affiliation` · `X-Heax-Aff-Proof` ·
  `X-Heax-User-Plat` · `X-Heax-Plat-Proof`)도 **받은 그대로(있을 때만)** API 호출에 싣는다 — 서명은 API 가 위임 비밀로
  검증한다. 이 넷 밖의 머리글은 넘기지 않고, presigned PUT(MinIO)에는 싣지 않는다. stdio 는 머리글이 없다.

**상시 구동 (user systemd):**

```bash
infra/scripts/install-mcp-http.sh --install     # 유닛 설치 + enable + start
infra/scripts/install-mcp-http.sh --status      # 상태 + 최근 로그
infra/scripts/install-mcp-http.sh --uninstall   # 중지 + 제거
```

유닛 템플릿: `infra/systemd/mxwp-mcp-http.service` (bind host/port·`MXWP_API_URL`
은 유닛의 `Environment=` 로 조정). 로그: `journalctl --user -u mxwp-mcp-http -f`.

**포탈 nginx 라우트 예시** (실배포는 포탈 front layer 가 담당 — 예시만):
`infra/nginx/mcp-http.conf.example` — `/mx-white-paper/mcp` → `127.0.0.1:8765`
(SSE 이므로 `proxy_buffering off` 필수, `Authorization` 헤더 통과).

## API 토큰 발급

쓰기 도구를 쓰려면 위키 UI 에서 본인 토큰을 발급한다:

1. 위키에 로그인 → **우상단 프로필 아이콘** 클릭 → 메뉴에서 **🔑 개인 API
   토큰** 선택 (`/me/api-tokens`)
2. **+ 새 토큰** 버튼 → "새 API 토큰" 모달에서:
   - **이름**: 용도를 알 수 있게 (예: `claude-desktop`)
   - **권한 (scope)**: **쓰기** 선택 — "쓰기 (write) — read + POST/PUT/PATCH/DELETE
     on non-admin endpoints". 읽기 도구만 쓸 거면 **읽기** 로 충분
   - **만료**: 1개월 / 3개월 / 1년 / 무기한 중 선택
3. **발급** → "새 토큰을 안전하게 보관하세요" 모달에서 토큰 복사.
   **이 한 번만 표시되고 다시 볼 수 없다** — 바로 config 의
   `MXWP_API_TOKEN` 에 붙여넣을 것.

## 안전 수칙

- **토큰은 개인별 발급** — 비밀번호처럼 다루고, 팀원과 공유하거나 git 에
  커밋하지 않는다. 노출되었으면 토큰 목록에서 **회전** (기존 즉시 무효화 +
  새 토큰 발급) 또는 폐기.
- **토큰 없이 쓰기 시도** → 도구가 API 를 호출하지 않고 발급 안내 에러를
  반환한다 (위 발급 절차대로 만들어 env 에 넣으면 됨).
- **ETag 충돌** ("문서가 그 사이 변경됨") → 다른 사람/탭이 먼저 수정한 것.
  `get_document_outline` 으로 최신 구조를 다시 읽고 재시도하면 된다 —
  덮어쓰기 사고는 구조적으로 안 난다.
- **검증 실패 루프** — `insert_block`/`update_block` 이 스키마 에러를
  돌려주면 그 블록은 서버에 전혀 전송되지 않은 상태다. 에러의 `path` 를
  보고 블록을 고쳐 다시 호출한다. 미리 `validate_block` 으로 점검해도 좋다.
- 생성/수정 결과는 사람이 위키 화면에서 최종 검토한다.

## 사용 예시

**1) "X 문서 2장에 callout 추가해줘"**

```text
list_documents(q="X")                 → slug 확인
get_document_outline(slug)            → 2장 section_id + 끝 block_id 파악
query_rules("callout 블록 형식")       → block JSON 작성법 확인
insert_block(slug, section_id, {callout block}, after_block_id=...)
```

**2) "Y 문서의 분기 매출 차트 데이터 갱신해줘"**

```text
get_document_outline(slug)            → hint 로 chart 블록 id 찾기
get_block(slug, block_id)             → 현재 chart JSON 확보
update_block(slug, block_id, {갱신된 chart})   ← ETag 자동
```

**3) "신규 기능 백서 초안 만들어줘"**

```text
create_document(title="...", part_slug="...")   → {slug, url}
get_document_outline(slug)                       → 기본 섹션 id 확인
insert_block(slug, section_id, {heading}) → {paragraph} → {table} … 반복
완료 후 url 을 사용자에게 안내 → 사람이 위키에서 검토
```

## 파일로 백서 만들기

기존 파일 (엑셀 분석 / PDF 보고서 / 이미지) 을 위키 백서로 옮기는 흐름.
`import_file` 은 파일을 서버 import 엔드포인트로 보내 위젯 분배된
DocumentJSON 으로 바꾸고, `save=True` (기본) 면 **그대로 새 문서로 저장**해
`slug` 를 돌려준다 — 한 번의 호출로 "파일 → 백서" 가 끝난다. 저장 전에
구조만 확인하고 싶으면 `save=False` 로 요약(`message`)만 받는다.

**(a) "이 엑셀 분석해서 백서로 만들어줘"**

```text
import_file("report.xlsx")            → {slug, title, sections, message, summary}
   ↑ 시트 1개 = 섹션 1개. 표는 그대로 보존되고, embedded 엑셀 차트는
     차트 블록으로, label/value 표는 KPI 카드로 자동 분배.
     save=True 라 새 문서가 바로 생성됨. message 로 분배 결과 설명.
완료 후 slug 의 문서를 사람이 위키에서 검토
```

**(b) "이 PDF 가져와줘"**

```text
import_file("doc.pdf")                → {slug, title, sections, message, summary}
   ↑ 휴리스틱: 큰 폰트=heading, find_tables() 로 표 추출.
     message/summary.warnings 에 휴리스틱 한계 (이미지 placeholder 등) 기록.
```

저장 전에 분배 결과만 미리 보려면:

```text
import_file("doc.pdf", save=False)    → {title, sections, message, summary}  (slug 없음)
```

**(c) "이 이미지 넣어줘" — 환경에 맞는 3경로 + PPT 추출**

이미지는 **(1) 업로드해 `image_id` 를 얻고 → (2) `insert_image_block`** 하는 2단계다.
업로드 도구는 이미지 출처/실행 환경에 따라 고른다 (전부 sha256 dedup):

| 상황 | 도구 | 왜 / 한계 |
|---|---|---|
| **웹 URL** 의 이미지 | `upload_image_from_url(url)` | **권장.** 서버가 직접 받아 바이트가 모델/클라이언트를 안 거쳐 **크기·화질 제약 없음**. 공개 http/https 만 (사설·내부 주소 차단) |
| **작은 로컬 이미지** (Claude Desktop) | `upload_image_base64(filename, data_base64)` | 로컬 경로를 못 주는 환경용. base64 가 모델 출력 토큰을 소모해 **≈256KB 이하 전용** (큰 파일 거부) |
| **큰 로컬 이미지 / 다수** (Claude Code) | `upload_image(path)` | 셸/로컬 파일 접근 가능 환경. 경로를 직접 읽어 2-phase presigned (init → PUT → finalize). 크기 제약 사실상 없음 |
| **PPT 속 그림** | `extract_pptx_images(path)` | .pptx 를 풀어 슬라이드 그림을 각각 별도 이미지로 추출 → 여러 `image_id`. 각각 삽입 |

```text
# 웹 이미지 (권장)
upload_image_from_url("https://example.com/diagram.png")  → {image_id, image_url?, deduped}
insert_image_block(slug, section_id, image_id, caption="...", after_block_id=...)

# PPT 속 그림 여러 장
extract_pptx_images("deck.pptx")      → {images:[{image_id, ...}, ...]}
for img in images: insert_image_block(slug, section_id, img.image_id, ...)
```

### 지원 포맷

| 포맷 | 분배 방식 | 한계 |
|---|---|---|
| docx | 스타일/dotted-prefix 로 섹션 트리, 표/이미지/목록/코드/수식 인식 + 위젯 마커/autodetect | SVG 는 건너뜀, 머리말/꼬리말은 callout 1개로 통합 |
| pptx | 슬라이드=섹션, placeholder/textbox 텍스트 + 표, 발표 메모 분리 + 위젯 마커/autodetect | 셀 안 그림 불가, 절대위치 레이아웃은 stack 으로 평탄화 |
| xlsx | 시트=섹션, 표→표 블록 (큰 표는 spreadsheet), embedded 차트→차트 블록, label/value·name/start/end 표는 kpi/gantt autodetect | 수식은 캐시값으로 읽음 (캐시 없으면 빈 셀). 일반 숫자 표는 표 유지 (차트 자동변환 안 함) |
| pdf | 폰트 크기로 heading 추정, find_tables() 로 표, dotted-prefix 섹션 승격 + autodetect | 구조 휴리스틱 (정확도=원본 PDF 구조 품질), 이미지는 placeholder + warning |

## Backend 선택

기본은 `st` (sentence-transformer). 첫 호출 시 ~120MB 모델을 lazy 다운로드.

`bm25` 는 의존성 없이 즉시 사용 가능하지만 인덱스를 미리 만들어야 함:

```bash
./bin/mxwp-rules-linux index --backend bm25
```

`openai` 는 `OPENAI_API_KEY` 환경변수 필요.

## 트러블슈팅

| 증상 | 원인 | 대처 |
|---|---|---|
| `backend 'st' has no index` | embeddings.npz 없음 | `mxwp-rules index --backend st` 실행 |
| `chunks.jsonl missing` | rag-dir 잘못 지정 | `--rag-dir` 절대경로 재확인 |
| 한국어 질의가 엉뚱한 결과 | bm25 backend 의 단어 매칭 한계 | `--backend st` 로 전환 (multilingual model) |
| 쓰기 도구가 "토큰 필요" 에러 | `MXWP_API_TOKEN` 미설정 | [API 토큰 발급](#api-토큰-발급) 후 env 에 추가, 클라이언트 재시작 |
| 401 Unauthorized | 토큰 만료/폐기/회전됨 | UI 토큰 목록 확인 후 재발급 |
| 403 (scope) | read 전용 토큰으로 쓰기 시도 | **쓰기** scope 포함해 재발급 |
| "문서가 그 사이 변경됨" | ETag 충돌 — 다른 사용자가 먼저 수정 | `get_document_outline` 으로 다시 읽고 재시도 |
| 블록 스키마 에러 반복 | block JSON 형식이 룰과 다름 | `query_rules` 로 해당 블록 타입 룰 검색 후 수정 |
| API 연결 실패 | `MXWP_API_URL` 오류 / 서버 다운 | URL 확인 (`curl <url>/api/v1/healthz` 등) |
