# 폐쇄망 PC에 로컬 AI 위키 설치하기 (Obsidian + Ollama)

회사 PC 안에서만 도는 AI가 문서를 읽고 Obsidian 위키로 정리한 뒤, 질문에 답해 줍니다. 문서는 PC 밖으로 나가지 않습니다. 처음 한 번만 1 ~ 3단계로 설치하고, 그다음부터는 4 ~ 5단계만 반복합니다.

## 받을 파일

모두 `다운로드` 폴더에 받아 둡니다.

| 파일 | 크기 | 받는 곳 |
| --- | --- | --- |
| `ollama-windows-amd64.zip` | 1.7GB | [공식 다운로드](https://github.com/ollama/ollama/releases/download/v0.40.26/ollama-windows-amd64.zip) |
| `Obsidian-1.16.2.exe` | 250MB | [공식 다운로드](https://github.com/obsidianmd/obsidian-releases/releases/download/v1.16.2/Obsidian-1.16.2.exe) (이미 깔려 있으면 필요 없음) |
| `위키보관함.zip` | 5MB | [이 폴더의 위키보관함.zip](./위키보관함.zip) → 열린 화면 오른쪽 위 다운로드 버튼 |
| `Qwen3.5-9B-IQ4_XS.gguf` (AI 모델) | 5.2GB | 예전에 받은 문서 검색 프로그램을 설치했다면 이미 PC에 있음 |

C: 드라이브에 빈 공간이 15GB 넘게 있어야 합니다. 노트북이면 전원을 꽂고 씁니다.

## 1단계: Ollama 준비 (한 번만)

명령은 **Windows PowerShell**에 한 줄씩 입력합니다. 시작 메뉴에서 `powershell`을 검색하면 나옵니다.

1. `ollama-windows-amd64.zip`을 오른쪽 클릭 → **압축 풀기** → 위치는 그대로 → **압축 풀기**. `다운로드`에 `ollama-windows-amd64` 폴더가 생깁니다.
2. 이 폴더를 내 사용자 폴더로 옮기면서 이름을 `ollama`로 바꿉니다.
   ```powershell
   Move-Item $HOME\Downloads\ollama-windows-amd64 $HOME\ollama
   ```
3. 로그인할 때 Ollama가 저절로 켜지게 바로가기를 만듭니다.
   - `Win + R` → `shell:startup` 입력 → 확인. 시작프로그램 폴더가 열립니다.
   - 빈 곳을 오른쪽 클릭 → **새로 만들기** → **바로 가기** → "항목 위치"에 `%USERPROFILE%\ollama\ollama.exe serve` → **다음** → 이름 `Ollama` → **마침**.
   - 만든 바로가기를 오른쪽 클릭 → **속성** → 실행을 **최소화**로 → 확인.
4. 바로가기를 더블클릭합니다. 화면 맨 아래 작업 표시줄에 검은 창 아이콘이 생깁니다. 이 창은 닫지 말고 최소화만 합니다. 닫으면 AI가 꺼집니다.
5. 브라우저 주소창에 `http://localhost:11434`를 넣어 "Ollama is running"이 보이면 켜진 것입니다.
6. AI 모델을 등록합니다. 네 줄을 차례로 입력하고, 마지막에 `success`가 나오면 됩니다(1분쯤).
   ```powershell
   cd $HOME\ollama
   Set-Content Modelfile "FROM $env:LOCALAPPDATA\DocArchive\llm\Qwen3.5-9B-IQ4_XS.gguf"
   Add-Content Modelfile "PARAMETER num_ctx 16384"
   .\ollama.exe create qwen3.5-9b -f Modelfile
   ```
   파일을 찾을 수 없다는 오류가 나오면 예전 문서 검색 프로그램이 설치돼 있지 않은 것입니다. 예전에 받은 `doc-archive-win64.zip`(또는 조각 `.001`~`.004`)을 `다운로드`에 두고 아래로 모델만 꺼낸 뒤, 위 네 줄을 다시 입력하되 둘째 줄을 `Set-Content Modelfile "FROM ./Qwen3.5-9B-IQ4_XS.gguf"`로 바꿉니다. 탐색기 압축 풀기는 5GB 넘는 모델 파일을 깨뜨릴 수 있어서 쓰지 않습니다. 빈 공간이 20GB쯤 필요합니다.
   ```powershell
   cd $HOME\Downloads
   cmd /c copy /b doc-archive-win64.zip.0* doc-archive-win64.zip   # 조각으로 받은 경우만
   Expand-Archive doc-archive-win64.zip .
   Move-Item doc-archive-win64\llm\Qwen3.5-9B-IQ4_XS.gguf $HOME\ollama
   cd $HOME\ollama
   ```
7. AI가 답하는지 봅니다. 한국어로 한 문장이 나오면 됩니다.
   ```powershell
   .\ollama.exe run qwen3.5-9b --think=false "한 문장으로 자기소개해 줘"
   ```
8. 예전 문서 검색 프로그램이 로그인할 때 켜지지 않게 끕니다. 둘이 같이 켜져 있으면 둘 다 느려집니다.
   ```powershell
   Disable-ScheduledTask DocArchive
   ```
   "액세스 거부"가 나오면 시작 메뉴에서 **작업 스케줄러**를 열고 `DocArchive`를 오른쪽 클릭 → **사용 안 함**. 작업을 찾을 수 없다는 오류는 넘어갑니다.
9. PC를 다시 시작해 로그인한 뒤, 작업 표시줄에 Ollama 아이콘이 있고 `http://localhost:11434`가 열리면 1단계가 끝납니다.

## 2단계: Obsidian 설치 (한 번만)

`Obsidian-1.16.2.exe`를 더블클릭합니다. "이 프로그램의 사용자는 누구인가요?"라고 물으면 **전용(내 이름)**을 그대로 두고 **다음**을 눌러 끝까지 진행합니다. 이미 깔려 있으면 건너뜁니다.

## 3단계: 보관함 열기 (한 번만)

플러그인과 설정이 `위키보관함.zip` 안에 들어 있어서 인터넷 없이 됩니다.

1. `위키보관함.zip`을 오른쪽 클릭 → **압축 풀기** → 위치는 그대로 → **압축 풀기**. `다운로드\위키보관함` 안에 `원본`과 `노트`가 보이면 됩니다.
2. Obsidian을 열고 **보관함 폴더 열기** 옆의 **열기** → `다운로드\위키보관함` 폴더를 고릅니다. 다른 보관함이 바로 열리면 왼쪽 아래 보관함 이름 → **보관함 관리**에서 같은 버튼을 찾습니다.

   ![보관함 폴더 열기](images/01_starter.png)
3. "이 보관함의 작성자를 신뢰하시나요?"라고 물으면 **작성자를 신뢰하고 플러그인 사용하기**를 누릅니다.

   ![작성자 신뢰 창](images/02_trust.png)
4. 왼쪽 아래 톱니바퀴(설정) → 왼쪽 목록 맨 아래 **Karpathy LLM Wiki** → **LLM 설정** 탭에서 봅니다.
   - **연결 테스트**를 눌러 성공 메시지가 나오는지
   - **생각 비활성화**가 켜져 있고 **모델 컨텍스트 창**이 16K인지. 다르면 **LLM 고급 매개변수**를 **사용자 정의**로 바꾸고 생각 비활성화를 켠 뒤, 모델 컨텍스트 창을 16K로 하고 **설정 저장**. 꺼져 있으면 문서 하나에 수십 분씩 걸립니다.

   ![생각 비활성화](images/05_thinking.png)

플러그인이 0개로 나오면 엉뚱한 폴더를 연 것입니다. `원본`과 `노트`가 바로 보이는 폴더를 다시 엽니다.

## 4단계: 문서 넣고 위키 만들기 (자료가 생길 때마다)

1. 새 문서를 `위키보관함\원본` 폴더에 복사합니다. 한글(HWP·HWPX), Word(docx), PPT(pptx), 엑셀(xlsx), PDF를 바꿀 수 있습니다.
2. Obsidian에서 `Ctrl + P` → `KorDoc` 입력 → **KorDoc Transform: 외부 문서를 마크다운으로 변환 (파일 선택)**.

   ![KorDoc 변환 명령](images/07_kordoc.png)
3. 파일 창에서 `원본`의 **새 문서만** 고르고 **열기**. `노트` 폴더에 `문서이름.docx.md` 같은 노트가 생깁니다.
4. `Ctrl + P` → `수집` 입력 → **Karpathy LLM Wiki: 폴더에서 수집** → 폴더 목록에서 **노트**. 이미 수집한 노트는 건너뛰고 새 노트만 읽습니다.

   ![폴더에서 수집](images/08_ingest.png)

   ![노트 고르기](images/09_folder.png)
5. 끝나면 `wiki` 폴더에 문서별 요약, 사람·회사, 개념 페이지와 목차(`index.md`)가 생깁니다. 진행 상황은 `Ctrl + P` → **Karpathy LLM Wiki: 수집 이력 보기**.

짧은 문서 하나에 3~16분 걸렸습니다. 문서가 많으면 퇴근 전에 걸어 두고, 멈추려면 `Ctrl + P` → **Karpathy LLM Wiki: 현재 수집 취소**.

바뀌지 않는 파일: TXT는 `노트`에 복사하고 확장자를 `.md`로 바꿉니다. 예전 형식(.doc, .ppt)은 docx·pptx로 다시 저장합니다. DRM 문서와 스캔 PDF는 읽지 못합니다.

## 5단계: 질문하기

`Ctrl + P` → **Karpathy LLM Wiki: 위키 질의** → 오른쪽 "질문을 입력하세요..." 칸에 묻습니다. 답 아래에 근거 페이지가 링크로 붙습니다. 한 번에 1~2분쯤 걸리고, 위키를 만드는 중에는 더 걸립니다.

![질문 창](images/11_query.png)

- 숫자·날짜·개수는 근거 페이지를 열어 확인합니다. 작은 AI라 틀릴 수 있습니다.
- 위키에 없는 내용은 답하지 못합니다. 바뀐 내용은 회의록이나 메모를 노트로 만들어 4단계로 넣습니다.

## 문제가 생기면

| 증상 | 할 일 |
| --- | --- |
| `localhost:11434`가 안 열림, 연결 테스트 실패 | 시작프로그램 폴더(`Win + R` → `shell:startup`)의 `Ollama` 바로가기를 더블클릭. 그래도 안 되면 `C:\Users\(내 이름)\ollama`에 `ollama.exe`가 있는지 |
| 플러그인이 0개 | `원본`과 `노트`가 바로 보이는 폴더를 다시 엶 |
| 위키 만들기가 너무 느림 | 생각 비활성화가 켜져 있는지(3단계 4번), 전원, 예전 문서 검색 프로그램이 꺼져 있는지 |
| "The model returned only its reasoning" | 생각 비활성화를 켬 |
| `CUDA error` | 그래픽 드라이버 문제. 화면을 찍어 보냄 |
| `pulling manifest`에서 멈춤 | 모델 이름 오타. `.\ollama.exe list`로 확인 |
| KorDoc 변환 실패 | DRM·암호가 걸렸는지, 예전 형식인지 |

## 꼭 지킬 것

- **문서는 PC 밖으로 나가지 않습니다.** 단, LLM Wiki의 LLM Provider를 클라우드(OpenAI·Anthropic·Gemini 등)로 바꾸거나, Markdown conversion backend를 온라인 API로 바꾸거나, Obsidian Sync를 켜면 문서가 외부로 갑니다.
- **회사 보안 규정을 먼저 확인합니다.** 외부 프로그램 반입과 회사 문서의 AI 처리가 허용되는지 보안 담당과 확인해 주세요.

## 포함된 플러그인

`위키보관함.zip`에는 아래 두 Obsidian 플러그인이 원본 그대로 들어 있습니다. 라이선스 원문은 [licenses](licenses/) 폴더에 있습니다.

- [Karpathy LLM Wiki](https://github.com/gd4ai/obsidian-llm-wiki) v1.34.1, Greener-Dalii and contributors, Apache-2.0
- [KorDoc Transform](https://github.com/everydaymind/obsidian-kordoc-transform) v4.25.80, EverydayMind, MIT
