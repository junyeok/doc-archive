# CLAUDE.md — doc-archive 작업 안내

이 저장소에서 일하는 Claude(또는 다른 AI 도구)와 개발자를 위한 안내다. 이 문서만 읽고도 구조를 파악하고, 고치고,
시험하고, 설치 묶음을 다시 만들 수 있게 쓴다. 쓰는 사람용 설명은 `docs/사용설명서.md`, AI 서버 운영은
`docs/AI-서버-운영.md`에 있다.

## 1. 무엇을 하는 프로그램인가

인터넷이 막힌 Windows PC 한 대에서 혼자 쓰는 문서 보관·검색 프로그램이다.

- Word·PPT·TXT·PDF를 글로 바꿔 문서마다 Obsidian 노트(`.md`)를 하나씩 만든다. 그 밖의 파일(엑셀·사진·압축 등)은
  이름만 적은 노트를 만든다.
- 한국어 단어 검색(형태소 + 글자 2-gram + 품번·조항 코드)과 "기억나는 대로 찾기"(AI가 단서를 읽음)를 한다.
- 이 PC 안의 AI(llama.cpp `llama-server` + Qwen3.5 GGUF)가 문서를 읽고 요약·주제를 적은 뒤 주제별 분류 폴더로 정리한다.
- 'AI와 대화' 창에서 문서 찾기, 문서 내용 묻기, 요약, 옮기기, 잘못 들어간 문서 빼기, 상태 묻기를 말로 한다.
- 화면은 `127.0.0.1:8765`의 웹 화면이다. 바탕화면 '문서 검색' 바로가기로 연다.

## 2. 반드시 지킬 원칙

고칠 때 이 원칙이 깨지지 않게 한다. 대부분 테스트가 지킨다.

1. **기존 문서 폴더(`mode = "link"`)의 원본은 절대 옮기지 않는다.** 분류는 노트만 옮긴다(`documents.class_dir`).
2. **입력 폴더에 넣은 파일은 원본이 대상 문서함(`mode = "target"`, 보통 '문서함')으로 옮겨진다.** 폴더째 넣으면 한
   덩어리로 옮긴다(`inbox_units`). 폴더를 못 정한 파일은 `문서함/분류대기`에서 기다리고, 그동안에도 검색된다.
3. **옮기기 전에 기록부터 남긴다**(`moves`, `class_moves`). 모든 분류에는 묶음 번호(batch)가 있고 되돌릴 수 있다.
4. **사람이 뺀 폴더에는 다시 넣지 않는다**(`refusals` 표). 빼기를 되돌리면 그 기록도 지운다.
5. **문서 내용은 PC 밖으로 나가지 않는다.** AI는 `127.0.0.1`의 llama-server만 부른다. 외부 API나 클라우드를 붙이지 않는다.
6. **사람에게 폴더 지침을 요구하지 않는다.** 사용자가 "어떤 문서는 어느 폴더" 같은 규칙을 써 주지 않아도 AI가
   스스로 쓸 만한 폴더를 만들어야 한다. 아무거나 넣을 수 있는 이름('기타', '자료', '업무' 등)의 폴더는 만들지 않는다
   (`organize/grouping.py`의 `GENERIC`).
7. **사람이 묻는 것은 프로그램이 아는 사실로 답한다.** 어떤 AI 모델인지, 파일이 어디 있는지, 몇 개 분류됐는지는
   AI가 지어내지 않게 프로그램이 직접 답한다(`chat.py`의 `MODEL_Q`, `PATH_Q`, `_status_text`).
8. **화면 문구는 쉬운 한국어로 쓴다.** 예시 문장에는 실제 문서에서 따온 회사·사람·과제 이름을 쓰지 않는다. 중립적인
   단어나 사용자가 만든 폴더 이름을 쓴다.
9. **사람의 요청이 먼저다.** 화면(검색·대화)이 AI를 부르는 동안 뒤의 분류는 새 AI 요청을 시작하지 않는다
   (`llm/client.py`의 `screen`).

## 3. 개발 환경과 명령

macOS·Linux·Windows 어디서나 [pixi](https://pixi.sh)로 돈다. 파이썬 3.12.

```bash
pixi install
pixi run pytest -q -p no:cacheprovider          # 테스트 전체(약 360개, 15초). AI는 가짜, 네트워크 없음
pixi run pytest -q tests/test_chat.py -k ask    # 하나만
pixi run python -m docarchive init-config       # config.toml 예시 만들기(경로를 고쳐 씀)
pixi run python -m docarchive -c config.toml check   # 설정·폴더·도구 점검
pixi run python -m docarchive -c config.toml scan    # 문서함 전체 훑기
pixi run python -m docarchive -c config.toml serve   # 화면 + 뒤에서 도는 일 전부
pixi run python -m docarchive -c config.toml search "출장비"
pixi run python -m docarchive -c config.toml rebuild [--from-vault]   # 색인 다시 만들기 / 노트에서 DB 복구
pixi run python -m docarchive -c config.toml eval 질의.tsv            # 검색 품질 채점
```

설치 때만 쓰는 명령: `setup`(질문 4개로 설정 만들기), `setup-ai`(AI가 비어 있으면 GPU를 보고 채움),
`set-model`(모델 바꾸기, `change-model.ps1`이 부름).

**실제 AI로 확인하기:** llama.cpp `llama-server`를 직접 띄우고(예: `llama-server -m Qwen3.5-4B-Q4_K_M.gguf --port 8081
-c 8192 -np 2 -kvu`) `config.toml`의 `[llm] base_url`을 그 주소로 둔다. `server_exe`를 비워 두면 프로그램은 서버에
붙기만 한다. 테스트는 모두 가짜 AI로 돌므로, 프롬프트나 AI 판단을 바꿨으면 실제 4B·9B 모델로 따로 확인해야 한다.

## 4. 구조

```
src/docarchive/
  cli.py, __main__.py      명령줄(위 3장)
  config.py                config.toml 읽기·검사, 기본값(SERVER_ARGS 등), 예시(EXAMPLE)
  firstrun.py              설치 때 질문, GPU 확인(choose_ai), 설정 파일 쓰기(render), setup-ai, set-model
  db.py                    SQLite(WAL) 표 정의와 도우미
  paths.py                 Windows 긴 경로, file:// 주소, 경로 정규화
  convert/                 형식별 글 뽑기(AI 없음): docx, pptx, pdf(+OCR 선택), txt, legacy(.doc/.ppt는 LibreOffice가 있을 때만)
                           worker.py: 변환을 자식 프로세스에서 돌려 이상한 파일이 본체를 죽이지 않게 함
  ingest/
    scanner.py             문서함 훑기: 새 파일, 바뀐 파일, 옮겨진 파일(file id로 추적), 사라진 파일
    pipeline.py            파일 하나: 변환 → sections → 검색 색인 → 노트
    inbox.py               입력 폴더: 안정될 때까지 기다림 → 자리 정하기(placer) → 기록 → 원본 이동
    service.py             뒤에서 도는 일: 감시(watchdog), 입력 폴더(5개씩), 기존 문서 읽기, 주제 묶기, 밤 점검,
                           프로젝트 노트(5분마다 바뀐 것만)
  search/
    textproc.py            Kiwi 형태소, 글자 2-gram, 코드 뽑기
    index.py, engine.py    SQLite FTS5 색인, 순위 합치기(RRF), 동의어, 오타 제안, 필터
    clue.py                기억나는 대로 찾기: 규칙 해석 + AI 해석(단서 읽기) + AI 확인(결과 다시 고르기), 칩
  organize/
    meta.py                AI가 문서 하나를 읽고 요약·주제·종류·연도를 적음
    placer.py              새 문서의 자리: 비슷한 문서 + AI 선택 → 넣기 전 확인 질문(confirm_fit) → 넣기 또는 기다림
    grouping.py            기다리는 문서의 주제를 묶어 새 폴더 만들기(min_group 이상), 묶음 검증
    classes.py             분류 폴더 이동(set_class), 되돌리기(undo_batch), 폴더 목록, Obsidian에서 옮긴 노트 학습
    pending.py             분류대기 목록과 사람이 고른 폴더 적용
    rules.py, plan.py      문장으로 쓴 정리 기준 → 규칙 JSON → 계획 미리보기 → 승인 → 실행
    projects.py            _프로젝트 노트(노트가 링크하는 곳)
    fs.py, moving.py       폴더 이름 비교, 파일 이동 도우미
    api.py                 분류·정리 API와 대화 API(/api/chat)
  chat.py                  AI와 대화: 말의 종류 고르기 → 프로그램이 실행(아래 6장)
  llm/client.py            AI 호출 하나(OpenAI 방식 /v1/chat/completions, JSON 스키마), 사람 요청 먼저
  vault/notes.py           노트 쓰기('## 내 메모' 아래는 다시 써도 남음)
  server/
    app.py                 FastAPI: 실행마다 바뀌는 토큰(X-Token), Host 검사, 화면 파일, 검색·상태 API, 시작·종료
    llmproc.py             AI 서버 띄우기·끄기(8081에 이미 떠 있으면 그대로 씀, Windows job으로 앱과 함께 끝남)
    control.py             화면의 '자동 정리'·'AI' 스위치(껐다 켜도 유지)
    opener.py, single.py   원본·폴더·노트 열기, 한 번만 실행
  web/                     index.html(검색·대화·분류·현황 화면), chat.js, organize.js, fonts/(Pretendard, OFL)
packaging/                 Windows 묶음 만들기와 설치 스크립트(아래 8장)
tests/                     pytest. conftest.py에 공용 준비물. AI는 가짜(Router, Brain, FakeLLM)
docs/                      사용설명서.md, AI-서버-운영.md
```

### 주요 표 (`db.py`)

| 표 | 내용 |
|---|---|
| `documents` | 파일 하나: 문서함 이름(`root`), 상대 경로, 해시, 형식, 상태(ok·warning·failed·missing), 노트 경로, 분류 폴더(`class_dir`)와 누가 넣었는지(`class_source`: ai·group·user·rule·inbox) |
| `sections` | 문서를 나눈 글 조각(제목, 위치, 본문). 검색과 '문서 내용 묻기'가 이것을 읽음 |
| `meta` | AI가 적은 요약(`summary`), 주제(`topic`), 종류·연도 등 |
| `review` | 분류대기 같은 사람 확인 거리(`kind='classify'`, 이유 `reason`) |
| `moves`, `class_moves` | 원본 이동과 분류 이동 기록(되돌리기용) |
| `inbox_units`, `inbox_seen` | 입력 폴더에 넣은 폴더 덩어리, 이미 본 파일 |
| `refusals` | 사람이 뺀 폴더(다시 넣지 않음) |
| `guidance`, `examples` | 대화창으로 저장한 분류 기준, 사람이 옮긴 예(학습) |
| `rules`, `plans`, `plan_items` | 정리 기준 규칙과 실행 계획 |
| `projects`, `events`, `kv` | 프로젝트 노트, 사건 기록, 작은 설정값 |

## 5. 분류가 도는 순서

**입력 폴더에 파일이 들어오면** (`ingest/inbox.py` → `organize/placer.py`)

1. 파일이 다 복사될 때까지 기다린 뒤 글을 뽑고, 원본을 '문서함/분류대기'로 옮기고, 색인과 노트를 만든다.
2. 내용이 없는 파일(엑셀·사진·이름만)은 AI가 폴더를 정하지 않는다. 분류대기에 남는다(`NAME_ONLY_WAIT`).
3. AI가 요약·주제를 적고(`meta.py`), 비슷한 문서가 있는 폴더 후보와 함께 폴더를 고른다.
4. 사람이 뺀 폴더는 후보에서 빼고, 골랐더라도 넣지 않는다.
5. 고른 폴더에 넣기 전에 "정말 이 폴더 문서인가"를 따로 묻는다(`confirm_fit`). 아니라고 하거나 답이 없으면 기다린다.
6. 확신(0.75 이상, `auto_threshold`)이 있으면 그 폴더로 원본과 노트를 옮기고, 아니면 분류대기에서 기다린다.

**입력 폴더를 5개 처리할 때마다 주제를 묶는다** (`organize/grouping.py`)

- 기다리는 문서의 주제 목록(한 번에 60개)과 기존 폴더(40개)를 AI에게 주고, 목적이 같은 주제끼리 묶어 폴더 이름을 받는다.
- 같은 주제 문서가 `min_group`(설정, 기본 2) 이상이면 새 폴더를 만든다. 기존 폴더와 같은 주제면 개수와 상관없이
  그 폴더로 보내되, 문서마다 다시 확인한다.
- 여러 주제를 합친 새 폴더는 한 번 더 검증한다(`_verify`).

**기존 문서 폴더(link)는** 뒤에서 한 문서씩 읽어(`service._classify_round`) 노트만 분류 폴더로 옮긴다.

**사람이 바로잡는 길:** 화면 '분류·정리'에서 폴더 고르기, Obsidian에서 노트를 다른 폴더로 옮기기(프로그램이 학습함),
대화창에서 "…는 빼줘"(빼서 다시 분류, `refusals`).

## 6. AI와 대화 (`chat.py`)

1. AI가 사용자의 말에서 종류 하나를 고른다(`ROUTE_SYSTEM`): `search` 찾기, `ask` 내용 묻기, `summary` 요약,
   `overview` 전체 개요, `guide` 기준 주기, `move` 옮기기, `unfile` 빼기, `status` 상태, `other` 그 밖.
   AI에게는 프로그램 정보(문서함 경로, 문서 수), 직전에 보여 준 문서, 분류 폴더, 직전 사용자 말이 같이 간다.
2. 작은 모델이 자주 틀리는 경우는 프로그램이 바로잡는다.
   - 불평·"빼줘"를 옮기기로 읽음 → `NEGATIVE`
   - 모델·경로 질문을 AI가 지어냄 → `MODEL_Q`, `PATH_Q`
   - 전체를 묻는 말을 문서 하나로 읽음 → `OVERVIEW_Q`
3. 종류별 실행:
   - `ask`: 맞는 문서 4개까지, 문서마다 맞는 부분 2곳, 합쳐 2,400자를 읽혀 답과 근거 번호를 받는다.
     답이 없으면 `found: false`.
   - `summary`: "들·모두·전부"가 있으면 3개까지 하나씩 요약한다.
   - 옮기기·빼기·기준 저장은 제안만 하고, 사람이 버튼을 눌러야 `apply()`가 실행한다.
4. 답 아래에 예시 문장 목록을 붙이지 않는다(사용자가 원하지 않음).

말투에 따라 고르는 종류가 달라지는 것이 남은 약점이다. 새 표현이 실패하면 `ROUTE_SYSTEM` 설명을 보강하거나
프로그램 쪽 규칙(정규식)을 더하고, 테스트(`tests/test_chat.py`의 `Router` 경로)를 추가한다.

## 7. AI 호출 규칙

- 모든 호출은 `llm/client.py`의 `chat_json` 하나로 한다: `temperature 0`, JSON 스키마 강제,
  `chat_template_kwargs.enable_thinking = false`(Qwen3.5의 생각 단계를 끔. 켜면 느리고 답 길이를 다 써 버림).
- 화면에서 쓰는 클라이언트는 `LLMClient(cfg.llm, screen=True)`이다(`server/app.py`). 뒤에서 도는 분류는 기본값(False)이라
  화면 요청이 진행 중이면 최대 90초 기다린다.
- 서버 옵션은 `config.SERVER_ARGS = -c 8192 -np 2 -kvu -fitt 512`다. 동시 처리 2개가 8,192토큰을 함께 쓴다.
  예전 값(`-c 4096 -np 2`)에서는 요청 하나에 2,048토큰밖에 못 써서 긴 요청이 400 오류로 거절됐다.
  `config.load`가 예전 값을 새 값으로 바꾼다.
- 프롬프트는 각 모듈 위쪽 상수에 있다(`*_SYSTEM`, `*_SCHEMA`). 4B 모델이 GTX 1050(2GB)에서 초당 약 10토큰을 쓴다는 점을
  염두에 두고 답 길이(`max_tokens`)를 짧게 잡는다. 호출 목록과 길이 제한은 `docs/AI-서버-운영.md` 5장에 있다.
- 작은 모델이 쓴 숫자 띄어쓰기("2020 년 1 월")는 프로그램이 붙인다(`UNIT_GAP`).

## 8. Windows 설치 묶음

인터넷 되는 Mac·Linux에서 만든다.

```bash
packaging/build-offline-bundle.sh                     # dist/doc-archive-win64: pixi-pack 환경, 앱 wheel, 스크립트, 안내문
packaging/add-llm.sh --big-only <캐시 폴더>            # llm/: llama.cpp b13710 CUDA 12.4 + Vulkan 예비 + Qwen3.5-9B
                                                      # (옵션 없음: 4B만, --big: 4B와 9B 둘 다)
python3 packaging/mkzip.py dist/doc-archive-win64 dist/doc-archive-win64.zip
python3 packaging/split_parts.py dist/doc-archive-win64.zip dist/전달-나눈파일   # 1.8GB 조각 + SHA256SUMS + 합치는 방법.txt
OUT=dist/doc-archive-update packaging/build-offline-bundle.sh   # 업데이트 묶음(llm 없음, 약 200MB)
```

- llama.cpp와 모델의 버전·SHA-256은 `add-llm.sh`에 고정돼 있다. 바꿀 때는 이름과 해시를 함께 바꾼다.
- 메일은 `.bat`과 스크립트가 든 `.txt` 첨부를 막는다. 그래서 조각 폴더에는 스크립트를 넣지 않고, 받는 사람이
  PowerShell에 네 줄을 친다(`합치는 방법.txt`).
  - `cmd /c copy /b <zip>.0* <zip>`: 조각 합치기
  - `Expand-Archive <zip> .`: 압축 풀기
  - `cd doc-archive-win64`
  - `powershell -ExecutionPolicy Bypass -File .\install.ps1`: 설치
- **탐색기 '압축 풀기'는 4GB 넘는 파일(9B 모델 5.2GB)을 망가뜨린다.** `Expand-Archive`와 .NET `ZipFile`은 괜찮다
  (시험 PC에서 125개 파일 해시 확인).
- `install.ps1`이 하는 일:
  1. 묶음 파일마다 해시 검사(`SHA256SUMS.txt`)
  2. 실행 중인 앱 끄기
  3. 환경 풀기(`environment.tar`가 바뀌었을 때만)
  4. wheel 설치, `llm/` 복사(바뀌었을 때만)
  5. 설정이 없으면 `setup`, 있으면 `setup-ai`
  6. 점검, 바탕화면 바로가기
  7. 로그온 작업 `DocArchive` 등록
  - 설치 폴더는 `%LOCALAPPDATA%\DocArchive`이고 관리자 권한이 필요 없다.
- 업데이트 설치는 설정·문서·분류·모델을 그대로 둔다. 묶음에 `llm/`이 없으면 설치된 AI도 그대로 둔다. 예전 묶음에만 있던
  모델 파일은 "사용자가 나중에 넣은 모델"로 보고 남긴다.
- `setup`은 모델 고르기를 llama.cpp `llama-fit-params`에 묻는다. GPU에 통째로 올라가는(또는 93% 이상) 가장 큰 모델을
  고르고, CUDA가 안 되면 Vulkan, 그것도 안 되면 CPU로 돌린다.

### Windows에서 자주 걸리는 함정

- PowerShell 5.1 스크립트에 한글이 있으면 **UTF-8 BOM**을 붙인다. 파일은 `-Encoding UTF8`로 읽는다.
- `.bat`은 **CRLF + CP949**로 쓴다. 파이썬 `write_text`는 줄바꿈을 바꾸니 bytes로 쓴다.
- SSH 세션에서 띄운 프로세스는 세션이 끝나면 죽는다. 계속 돌릴 것은 작업 스케줄러로 띄운다(`Start-ScheduledTask`).
- SSH에서는 `$env:USERDOMAIN`이 `WORKGROUP`으로 나온다. 계정 이름은 `WindowsIdentity.GetCurrent().Name`으로 얻는다.
- `$ErrorActionPreference = "Stop"`인 스크립트에서 외부 프로그램 출력을 `2>&1`로 받으면 pip 경고 한 줄에도 멈춘다.
- `copy`는 PowerShell에서 `Copy-Item` 별칭이라 `/b`가 안 된다. `cmd /c copy /b`로 쓴다.
- 이 저장소는 원래 Mac에서 만들었다. Mac에서 옮긴 한글 파일 이름은 NFD일 수 있어서 `mkzip.py`가 NFC로 바꾼다.
  `install.ps1`도 두 가지를 다 찾는다.

## 9. 테스트 쓰는 법

- AI는 가짜로 바꾼다.
  - `tests/test_chat.py`의 `Router`: 말마다 정한 종류를 돌려줌
  - `tests/test_classes.py`의 `Brain`: 파일 이름마다 주제·폴더·확신을 돌려줌. 거절(`refuse`)과 확인(`confirms`)도 됨
  - `tests/test_clue.py`의 `FakeLLM`
- 실제 문서 대신 `tmp_path`에 짧은 글 파일을 만들어 `scan_root`로 넣는다. 테스트 글에도 실제 문서의 회사·사람 이름을
  쓰지 않는다.
- 버그를 고칠 때는 그 상황을 재현하는 테스트를 먼저 넣는다. 파일 이름 `test_p4_fixes.py`처럼 단계별로 모여 있다.
- 화면 JS를 고치면 최소한 문법을 확인한다. 헤드리스 Chrome에서 `new Function(code)`로 파싱해 보면 된다.

## 10. 알려진 한계와 남은 일

- **폴더가 잘게 나뉜다.** 4B 모델은 목적이 같은 문서들을 비슷한 이름의 여러 폴더로 나눴다.
  같은 문서 94개로 돌렸을 때 `min_group=1`은 폴더 18개 중 8개가 문서 하나짜리였고, `min_group=2`는 폴더 6개로 줄었지만
  기다리는 문서가 57개(폴더째 넣은 묶음 41개 포함)로 늘었다.
- **대화창은 말투에 따라 다른 종류로 읽는다.** 예: "저장된 파일 목록 보여줘"는 찾기, "문서함에 뭐 있어?"는 요약으로 읽음(6장).
- **DRM이 걸린 문서는 지금 내용을 읽지 못한다.** 암호화된 파일로 판별해(`convert/__init__.py`) 이름만 있는 노트로
  보관하고, 화면 '처리 현황'에 개수를 보여 준다.
- **스캔 PDF·사진의 글자는 읽지 않는다.** OCR은 선택 기능으로 비어 있고, 그림을 읽는 모델(mmproj)도 묶음에 없다.
  .doc·.ppt(구형)는 LibreOffice가 있어야 읽는다.
- **Obsidian 플러그인과 비교:** Note Companion·OpDoc의 분류 방식(원본 코드의 프롬프트와 판단 순서를 옮긴 재현)을 같은
  4B 모델과 같은 문서 94개로 돌렸다. Note Companion은 94개 전부를 한 폴더에, OpDoc은 50개·39개짜리 두 폴더에 몰아넣었다.
  두 방식 모두 큰 클라우드 모델과 이미 폴더가 있는 보관함을 전제로 한다. 이 프로그램이 가져올 점: 이름이 뚜렷한
  '이름만 있는 파일'도 추천하기, 비슷한 폴더 합치기 단계, 폴더 묶음은 읽을 수 있는 문서로 확인하기.
- **Windows 긴 경로:** `LongPathsEnabled`가 꺼진 PC가 많다. 코드에서는 `paths.long_path`로 감싼다.

## 11. 문서와 말투

- 사용자와 화면은 한국어다. 커밋 메시지는 영어로 쓴다.
- 한국어 글은 번역투를 피한다: "~에 대해", "~를 통해", "~되어진다" 같은 표현 대신 짧은 평서문으로 쓴다.
- 기능을 바꾸면 `docs/사용설명서.md`, 필요하면 `docs/AI-서버-운영.md`와 `packaging/windows/설치 방법.txt`도 같이 고친다.
  큰 변경은 커밋 메시지에 무엇을 왜 바꿨는지 적는다.
