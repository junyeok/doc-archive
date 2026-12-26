# AI 서버 운영 안내 (관리하는 사람·AI 도구용)

이 프로그램의 AI가 어떻게 돌아가는지, 다른 프로그램이 같은 AI를 같이 쓰려면 어떻게 하는지 적었다.
쓰는 사람용 안내는 `사용설명서.md`에 있다.

## 1. 구성

| 무엇 | 어디 |
|---|---|
| 프로그램 | `%LOCALAPPDATA%\DocArchive` (`env` 파이썬, `config.toml` 설정, `logs`, `llm`) |
| AI 서버 실행 파일 | `%LOCALAPPDATA%\DocArchive\llm\llama-server.exe` (llama.cpp b13710, CUDA 12.4, 예비로 `llm\vulkan`) |
| AI 모델 | `%LOCALAPPDATA%\DocArchive\llm\*.gguf` (Qwen3.5 4B Q4_K_M 또는 9B IQ4_XS) |
| DB·검색 색인 | `config.toml`의 `app_dir` 아래 `archive.db` |
| 화면 | `http://127.0.0.1:8765` (실행마다 바뀌는 토큰이 있어 바탕화면 '문서 검색'으로 연다) |
| AI 서버 주소 | `http://127.0.0.1:8081/v1` (OpenAI 방식, Ollama와 같은 역할) |
| 로그 | `logs\docarchive.log`(프로그램), `logs\llama-server.log`(AI 서버) |

켜지는 순서는 이렇다.

1. Windows에 로그인하면 작업 스케줄러의 `DocArchive` 작업이 프로그램을 켠다.
2. 프로그램이 `config.toml`의 `[llm]` 값으로 `llama-server.exe`를 띄운다. GPU에는 모델이 하나만 올라간다.
3. 프로그램이 꺼지면 AI 서버도 같이 꺼진다(Windows job 객체로 묶음).

8081 포트에 AI 서버가 이미 떠 있으면 프로그램은 새로 띄우지 않고 그 서버를 쓴다. 그 서버는 끄지도 않는다.

## 2. 다른 프로그램에서 같은 AI 쓰기

프로그램이 켜져 있는 동안에는 아무 프로그램이나 같은 주소로 부를 수 있다. API 키는 필요 없다.

```powershell
$body = @{
  messages = @(@{role="user"; content="다음 글을 세 줄로 요약해: ..."})
  temperature = 0
  max_tokens = 300
  chat_template_kwargs = @{enable_thinking = $false}
} | ConvertTo-Json -Depth 5
Invoke-RestMethod -Uri http://127.0.0.1:8081/v1/chat/completions -Method Post -ContentType "application/json; charset=utf-8" -Body ([Text.Encoding]::UTF8.GetBytes($body))
```

```python
import httpx
r = httpx.post("http://127.0.0.1:8081/v1/chat/completions", json={
    "messages": [{"role": "user", "content": "다음 글을 세 줄로 요약해: ..."}],
    "temperature": 0, "max_tokens": 300,
    "chat_template_kwargs": {"enable_thinking": False},   # Qwen3.5: 생각 단계를 끄지 않으면 느리고 길어진다
}, timeout=120, trust_env=False)
print(r.json()["choices"][0]["message"]["content"])
```

OpenAI 파이썬 라이브러리를 쓰면 `base_url="http://127.0.0.1:8081/v1"`, `api_key="none"`으로 두면 된다.
JSON으로 받고 싶으면 `response_format: {"type": "json_schema", ...}`를 쓴다. 이 프로그램도 그렇게 부른다.

알아 둘 것:

- **동시 처리 2개.** 서버 옵션 `-np 2`라서 요청 두 개를 함께 처리하고 나머지는 줄을 선다. 다른 프로그램이 AI를 많이 쓰면 문서 분류가 그만큼 느려진다.
- **길이 8,192토큰을 함께 쓴다.** `-c 8192 -kvu`라서 동시에 처리하는 요청들이 8,192토큰을 나눠 쓴다. 요청 하나가 질문과 답을 합쳐 이보다 길면 서버가 400 오류("exceeds the available context size")를 낸다. 긴 요청 두 개가 겹치면 자리가 모자라 한쪽이 기다리거나 실패할 수 있다. 한글은 대략 한 글자에 0.5~1토큰이다.
- **이 프로그램 안에서는 사람이 먼저다.** 화면의 대화나 AI 검색이 AI를 부르면, 뒤에서 하던 분류는 그 답이 나올 때까지 새 요청을 멈춘다(`llm/client.py`의 `screen`). 다른 프로그램의 요청과는 순서를 정하지 않는다.
- **프로그램이 꺼지면 AI 서버도 꺼진다.** 늘 켜 두려면 3장처럼 따로 띄운다.

## 3. AI 서버를 따로 켜 두기 (프로그램과 분리)

AI 서버를 여러 프로그램이 함께 쓰는 서비스로 두려면 이렇게 한다.

1. `config.toml`의 `[llm]`에서 `server_exe = ...` 줄 앞에 `#`를 붙인다. 그러면 프로그램은 AI 서버를 켜지도 끄지도 않고 `base_url`에 붙기만 한다. 화면의 'AI' 스위치도 이 서버는 건드리지 않는다. 업데이트 설치도 이 설정을 그대로 둔다.
2. AI 서버를 로그인 때 켜지는 작업으로 등록한다. 모델 경로와 옵션은 `config.toml`의 `model_path`, `server_args`와 같게 쓴다.

```powershell
$llm = "$env:LOCALAPPDATA\DocArchive\llm"
$args = "-m `"$llm\Qwen3.5-4B-Q4_K_M.gguf`" --host 127.0.0.1 --port 8081 -c 8192 -np 2 -kvu -fitt 512"
$me = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
Register-ScheduledTask -TaskName "DocArchive AI" `
  -Action (New-ScheduledTaskAction -Execute "$llm\llama-server.exe" -Argument $args -WorkingDirectory $llm) `
  -Trigger (New-ScheduledTaskTrigger -AtLogOn -User $me) `
  -Principal (New-ScheduledTaskPrincipal -UserId $me -LogonType Interactive -RunLevel Limited) `
  -Settings (New-ScheduledTaskSettingsSet -ExecutionTimeLimit ([TimeSpan]::Zero) -AllowStartIfOnBatteries)
Start-ScheduledTask -TaskName "DocArchive AI"
```

3. 프로그램을 다시 켠다(화면 '처리 현황' → '프로그램 끄기' 후 바탕화면 '문서 검색').

되돌리려면 `Unregister-ScheduledTask -TaskName "DocArchive AI"`로 작업을 지우고 `server_exe` 줄의 `#`를 뺀다.
다른 프로그램이 긴 글을 보내야 하면 `-c`를 키운다. 다만 GPU 메모리가 작으면 모델 일부가 CPU로 내려가 느려진다.

## 4. 모델 바꾸기

설치 폴더나 묶음 폴더의 `change-model.ps1`을 쓴다. 모델을 복사하고, GPU를 다시 확인해 설정을 고친 뒤 프로그램을 다시 켠다.

```powershell
powershell -ExecutionPolicy Bypass -File .\change-model.ps1                         # llm 폴더의 모델 중에서 고름
powershell -ExecutionPolicy Bypass -File .\change-model.ps1 -Model D:\모델\새모델.gguf  # 다른 GGUF 파일을 복사해서 씀
```

| 그래픽카드 전용 메모리 | 쓰는 모델 | 비고 |
|---|---|---|
| 6GB 이상 (NVIDIA) | Qwen3.5 9B IQ4_XS (5.2GB) | 분류 품질이 더 낫다 |
| 2~4GB | Qwen3.5 4B Q4_K_M (2.7GB) | 일부가 CPU로 내려가 느리다(시험 PC GTX 1050 2GB: 문서 하나 20초 안팎) |
| 없음 | 4B를 CPU로 | 아주 느리다 |

서버 옵션(`server_args`)의 뜻은 이렇다.

- `-c 8192`: 전체 대화 길이
- `-np 2`: 동시 처리 수
- `-kvu`: 동시 처리하는 요청들이 전체 길이를 함께 씀(없으면 `-c`를 `-np`로 똑같이 나눔)
- `-fitt 512`: GPU에 512MB를 남기고 들어가는 만큼 올림

3장처럼 따로 켠 서버를 쓰는 중이면, 모델을 바꾼 뒤 `DocArchive AI` 작업의 인수도 같은 모델로 고쳐야 한다.

## 5. 이 프로그램이 AI를 부르는 곳

모두 `temperature 0`, 생각 단계 끔, JSON 스키마로 부른다. 제한 시간은 `config.toml`의 `[llm] timeout`(기본 30초)이고, 따로 적은 곳만 다르다.

| 기능 | 코드 | 최대 답 길이(토큰) | 언제 |
|---|---|---|---|
| 문서 요약·주제 | `organize/meta.py` | 200 | 새 문서를 읽을 때 |
| 폴더 고르기 | `organize/placer.py` | 350 | 새 문서마다 |
| 넣기 전 확인 질문 | `organize/placer.py` | 80 | 폴더를 골랐을 때 |
| 주제 묶어 폴더 만들기 | `organize/grouping.py` | 900 (제한 300초) | 입력 폴더 5개마다 |
| 묶음 검증 | `organize/grouping.py` | 120 (제한 300초) | 새 폴더를 만들기 전 |
| 정리 기준 만들기 | `organize/rules.py` | 800 (제한 90초 이상) | 분류·정리 화면에서 |
| 대화: 할 일 고르기 | `chat.py` | 250 | 대화 한 마디마다 |
| 대화: 요약 / 내용 답하기 | `chat.py` | 400 / 400 | 요약·질문할 때(문서 발췌 2,400자까지 읽음) |
| AI 검색: 단서 읽기 | `search/clue.py` | 400 | 기억나는 대로 찾기 |
| AI 검색: 결과 확인 | `search/clue.py` | 600 | 단서 읽기 결과를 보여 준 뒤 |

AI를 쓰지 않는 기능도 있다. 문서 변환(Word·PPT·PDF·TXT → 글), 단어 검색, 노트 만들기는 AI 없이 돈다.
스캔 PDF나 사진의 글자를 AI로 읽게 하려면 같은 서버 주소를 부르면 된다. 다만 그림을 읽는 모델과 그 짝 파일(mmproj)이 따로 필요하고, 지금 묶음에는 없다.

## 6. 상태 확인과 흔한 오류

- **서버가 살아 있나:** 브라우저나 PowerShell로 `http://127.0.0.1:8081/health`를 연다. `{"status":"ok"}`면 정상이다. 모델을 읽는 동안에는 503이 나온다.
- **어떤 모델이 떠 있나:** `http://127.0.0.1:8081/v1/models`
- **400 "exceeds the available context size":** 보낸 글이 너무 길다(2장). 글을 줄이거나 `-c`를 키운다.
- **포트 8081이 이미 쓰는 중:** 다른 AI 서버가 떠 있다. 이 프로그램은 그 서버를 그대로 쓴다. 모르는 서버면 작업 관리자에서 `llama-server.exe`를 확인한다.
- **AI 서버가 자꾸 꺼짐:** `logs\llama-server.log` 끝부분을 본다. GPU 드라이버가 낡았으면(CUDA 12.4는 NVIDIA 드라이버 551 이상) 설치 때 Vulkan 판으로 바뀐다.

## 7. 코드 지도 (고치려는 사람·AI 도구용)

| 폴더·파일 | 하는 일 |
|---|---|
| `server/app.py` | 화면 API(FastAPI), 실행 토큰, 프로그램 시작·종료 |
| `server/llmproc.py` | AI 서버를 띄우고 끄기(이미 떠 있으면 그대로 씀) |
| `server/control.py` | 화면의 자동 정리·AI 스위치 |
| `llm/client.py` | AI 호출 하나(OpenAI 방식, JSON 스키마), 사람 요청 먼저 |
| `ingest/` | 문서함 훑기(`scanner.py`), 입력 폴더(`inbox.py`), 문서 하나 처리(`pipeline.py`), 뒤에서 도는 일(`service.py`) |
| `convert/` | 파일 형식별 글 뽑기(AI 없음) |
| `search/` | 단어 검색(`engine.py`, `index.py`), 기억나는 대로 찾기(`clue.py`) |
| `organize/` | 요약·주제(`meta.py`), 폴더 고르기(`placer.py`), 주제 묶기(`grouping.py`), 분류 폴더와 되돌리기(`classes.py`) |
| `chat.py` | AI와 대화 |
| `vault/notes.py` | Obsidian 노트 쓰기 |
| `config.py`, `firstrun.py` | 설정 읽기, 설치 때 설정 만들기 |
| `web/` | 화면(HTML·JS), 글꼴 |

테스트는 `tests/`에 있고 `pixi run pytest -q`로 돈다. AI는 가짜로 바꿔 돌리므로 GPU가 없어도 된다.
