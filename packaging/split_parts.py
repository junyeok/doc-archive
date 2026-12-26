"""Split the zip into parts for large-mail attachments (each under 2 GB) and write the parts' guide.

usage: python packaging/split_parts.py dist/doc-archive-win64.zip dist/전달-나눈파일 [chunk_bytes]
Mail services block .bat and even a .txt holding the batch script, so the parts folder carries no script: the guide
has four short lines to type in PowerShell (copy /b joins the parts in name order; Expand-Archive is .NET's zip,
which keeps files over 4 GB intact, unlike Explorer's Extract All; install.ps1 checks every file's hash).
풀기.bat beside the whole zip is for a USB copy of the single zip.
"""
import hashlib, os, sys
src, outdir = sys.argv[1], sys.argv[2]
CHUNK = int(sys.argv[3]) if len(sys.argv) > 3 else 1800 * 1024 * 1024  # under the common 2 GB per-file limits
os.makedirs(outdir, exist_ok=True)
name = os.path.basename(src)
whole = hashlib.sha256(); parts = []
with open(src, "rb") as f:
    i = 0
    while True:
        i += 1
        pn = f"{name}.{i:03d}"; h = hashlib.sha256(); n = 0
        with open(os.path.join(outdir, pn), "wb") as o:
            while n < CHUNK:
                b = f.read(min(8 << 20, CHUNK - n))
                if not b:
                    break
                o.write(b); h.update(b); whole.update(b); n += len(b)
        if n == 0:
            os.remove(os.path.join(outdir, pn)); break
        parts.append((pn, n, h.hexdigest()))
        if n < CHUNK:
            break
full = whole.hexdigest()
crlf = lambda lines: "\r\n".join(lines) + "\r\n"

def unzip_lines(zipname, expected):
    # Windows Explorer's own unzip mishandles files over 4 GB (the 9B model is 5.2 GB): .NET's ZipFile is used.
    # The hash is checked first; the folder is made next to the zip (no doubled folder as with Extract All).
    ps = ("$ErrorActionPreference='Stop'; $d=(Get-Location).Path; $z=Join-Path $d '" + zipname + "'; "
          "$h=(Get-FileHash -LiteralPath $z -Algorithm SHA256).Hash.ToLower(); "
          "if ($h -ne '" + expected + "') { Write-Host 'HASH-NG'; exit 2 }; "
          "if (Test-Path -LiteralPath (Join-Path $d 'doc-archive-win64')) { Write-Host 'EXISTS'; exit 3 }; "
          "Add-Type -AssemblyName System.IO.Compression.FileSystem; "
          "[IO.Compression.ZipFile]::ExtractToDirectory($z, $d); Write-Host 'OK'")
    return [
        "echo 파일이 맞는지 확인하고 압축을 푸는 중입니다. 2~5분 걸려요...",
        f'powershell -NoProfile -ExecutionPolicy Bypass -Command "{ps}"',
        "if errorlevel 3 (echo. & echo doc-archive-win64 폴더가 이미 있어요. 지우거나 다른 곳으로 옮긴 뒤 다시 실행하세요. & pause & exit /b 3)",
        "if errorlevel 2 (echo. & echo 파일이 깨졌어요. 조각을 다시 받아 주세요. 합치는 방법.txt를 보세요. & pause & exit /b 2)",
        "if errorlevel 1 (echo. & echo 압축을 풀지 못했어요. 빈 공간이 20GB 넘게 있는지 확인하세요. & pause & exit /b 1)",
        "echo.",
        "echo 끝났어요. 이 폴더에 생긴 doc-archive-win64 폴더를 열고 '설치 방법.txt'를 따라 하세요.",
        "pause",
    ]


with open(os.path.join(os.path.dirname(os.path.abspath(src)), "풀기.bat"), "wb") as o:  # beside the whole zip (USB)
    o.write(crlf(["@echo off", 'cd /d "%~dp0"'] + unzip_lines(name, full)).encode("cp949"))
with open(os.path.join(outdir, "SHA256SUMS.txt"), "w", newline="") as o:
    o.write(crlf([f"{h}  {pn}" for pn, n, h in parts] + [f"{full}  {name}"]))
STEPS = [f"      cmd /c copy /b {name}.0* {name}", f"      Expand-Archive {name} .", "      cd doc-archive-win64",
         "      powershell -ExecutionPolicy Bypass -File .\\install.ps1"]
guide = ["설치 파일 합치고 설치하는 방법", "",
         "1. 받은 파일을 한 폴더에 모읍니다(예: 바탕화면에 '설치파일' 폴더를 만들고 그 안에).",
         f"   {parts[0][0]} ~ {parts[-1][0]} ({len(parts)}개), SHA256SUMS.txt",
         "   작업하는 동안 빈 공간이 40GB 정도 필요해요.", "",
         "2. 그 폴더 안의 빈 곳에서",
         '     - Windows 11: 오른쪽 클릭 -> "터미널에서 열기"',
         '     - Windows 10: Shift를 누른 채 오른쪽 클릭 -> "PowerShell 창 열기"', "",
         "3. 열린 창에 아래 네 줄을 한 줄씩 치고 Enter를 누릅니다. 띄어쓰기와 점까지 그대로 쳐 주세요.", ""] + STEPS + [
         "",
         '   - 1번째 줄(조각 합치기, 1~2분): "1개 파일이 복사되었습니다"가 나오면 다음 줄로.',
         "   - 2번째 줄(압축 풀기, 1~5분): 맨 끝의 점(.)은 '이 폴더에 풀기'라는 뜻이에요. 빼먹지 마세요.",
         "     다시 입력할 수 있는 상태(PS ...>)로 돌아오면 끝난 거예요.",
         "   - 3번째 줄: 풀린 폴더로 들어가기.",
         "   - 4번째 줄(설치): 처음 1~2분은 파일을 검사하느라 멈춘 것처럼 보여요.",
         '     질문 네 개가 나오면 잘 모르면 전부 Enter. "설치 완료"가 나오면 끝이에요.', "",
         "4. 바탕화면의 '문서 검색'을 누르면 화면이 열려요. 쓰는 법은 doc-archive-win64 폴더의 '설치 방법.txt' 4번부터 보면 돼요.", "",
         "주의",
         "  - 윈도우 탐색기의 '압축 풀기'는 쓰지 마세요. 5GB가 넘는 AI 모델 파일이 깨질 수 있어요.",
         '  - 설치가 "파일이 손상됐습니다"로 멈추면 조각 하나가 덜 받아진 거예요. 아래처럼 조각마다 값을 보고',
         "    SHA256SUMS.txt의 값과 다른 조각만 다시 받아 1번부터 다시 하면 됩니다.",
         f"       certutil -hashfile {parts[0][0]} SHA256",
         '  - 2번째 줄을 다시 칠 때 "이미 있습니다"가 나오면 doc-archive-win64 폴더를 지우고 치세요.',
         f"  - 설치가 끝나면 조각 {len(parts)}개와 {name}은 지워도 돼요.",
         f"  합친 파일({name})의 값: {full}"]
with open(os.path.join(outdir, "합치는 방법.txt"), "w", newline="", encoding="utf-8-sig") as o:
    o.write(crlf(guide))
for pn, n, h in parts:
    print(pn, n, h[:16])
print("whole", full)
