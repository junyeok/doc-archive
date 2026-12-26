<#
  AI 모델 바꾸기. 모델 파일(GGUF)을 정해 주면 설치 폴더로 복사하고, GPU를 다시 확인해 설정을 고친 뒤
  프로그램을 다시 켭니다. 관리자 권한 필요 없음.
    powershell -ExecutionPolicy Bypass -File .\change-model.ps1
      -> 설치 폴더(llm)에 있는 모델 목록에서 번호로 고름 (설치 묶음에 든 4B·9B 사이를 바꿀 때)
    powershell -ExecutionPolicy Bypass -File .\change-model.ps1 -Model D:\모델\새모델.gguf
      -> 다른 곳의 모델 파일을 복사해서 씀
  옵션: -Target <설치 폴더>  (기본 %LOCALAPPDATA%\DocArchive)
  이전 모델 파일은 llm 폴더에 남습니다(되돌릴 때 다시 고름). 공간이 필요하면 지워도 됩니다.
#>
param([string]$Model = "", [string]$Target = "$env:LOCALAPPDATA\DocArchive")
$ErrorActionPreference = "Stop"
$Target = [IO.Path]::GetFullPath($Target)
$envDir = Join-Path $Target "env"
$llmDir = Join-Path $Target "llm"
$py = Join-Path $envDir "python.exe"
$pyw = Join-Path $envDir "pythonw.exe"
$cfg = Join-Path $Target "config.toml"

function Test-Gguf([string]$Path) {  # llama.cpp 모델 파일은 'GGUF' 네 글자로 시작
  $fs = [IO.File]::OpenRead($Path)
  try { $b = New-Object byte[] 4; $n = $fs.Read($b, 0, 4) } finally { $fs.Dispose() }
  return ($n -eq 4 -and [Text.Encoding]::ASCII.GetString($b) -eq "GGUF")
}

# 0) 확인: 이 프로그램이 설치된 폴더인지, AI 서버가 있는지
$ours = (Test-Path -LiteralPath (Join-Path $Target ".docarchive-install")) -or
        ((Test-Path -LiteralPath (Join-Path $Target "launch.pyw")) -and (Test-Path -LiteralPath (Join-Path $envDir ".docarchive-env")))
if (-not $ours -or -not (Test-Path -LiteralPath $py) -or -not (Test-Path -LiteralPath $cfg)) {
  throw "$Target 에 문서 검색이 설치돼 있지 않습니다. install.ps1로 먼저 설치하거나 -Target으로 설치 폴더를 지정하세요."
}
if (-not (Test-Path -LiteralPath (Join-Path $llmDir "llama-server.exe"))) {
  throw "AI 서버 파일이 없습니다($llmDir). AI가 들어 있는 설치 묶음으로 install.ps1을 먼저 실행하세요."
}

# 1) -Model이 없으면 llm 폴더의 모델 가운데 번호로 고름
if (-not $Model) {
  $now = ""
  $m = Select-String -LiteralPath $cfg -Pattern '^\s*model_path\s*=\s*"([^"]+)"' | Select-Object -First 1
  if ($m) { $now = [IO.Path]::GetFullPath($m.Matches[0].Groups[1].Value.Replace('/', '\')) }
  $list = @(Get-ChildItem -LiteralPath $llmDir -Filter *.gguf -File | Where-Object { $_.Name -notlike "mmproj*" } | Sort-Object Length)
  if ($list.Count -eq 0) { throw "llm 폴더에 모델 파일(.gguf)이 없습니다. -Model로 모델 파일을 지정하세요." }
  Write-Host "llm 폴더의 모델:"
  for ($i = 0; $i -lt $list.Count; $i++) {
    $mark = if ([string]::Equals($list[$i].FullName, $now, [StringComparison]::OrdinalIgnoreCase)) { "  (지금 쓰는 모델)" } else { "" }
    Write-Host ("  {0}) {1}  ({2:N1} GB){3}" -f ($i + 1), $list[$i].Name, ($list[$i].Length / 1GB), $mark)
  }
  $ans = Read-Host "쓸 모델 번호"
  $k = 0
  if (-not [int]::TryParse($ans, [ref]$k) -or $k -lt 1 -or $k -gt $list.Count) { throw "번호를 잘못 적었습니다: $ans" }
  $Model = $list[$k - 1].FullName
}
if (-not (Test-Path -LiteralPath $Model -PathType Leaf)) { throw "모델 파일이 없습니다: $Model" }
$Model = (Resolve-Path -LiteralPath $Model).Path
if (-not (Test-Gguf $Model)) { throw "GGUF 모델 파일이 아닙니다(llama.cpp용 .gguf가 필요): $Model" }

# 2) 설치 폴더의 llm 폴더로 복사. 같은 이름의 다른 파일(지금 쓰는 모델일 수 있음)은 덮어쓰지 않고 새 이름으로
$dest = Join-Path $llmDir (Split-Path -Leaf $Model)
if (-not [string]::Equals($Model, $dest, [StringComparison]::OrdinalIgnoreCase)) {
  $size = (Get-Item -LiteralPath $Model).Length
  $copy = $true
  if (Test-Path -LiteralPath $dest) {
    Write-Host "같은 이름의 모델이 있어 같은 파일인지 확인하는 중... (1분 안쪽)"
    if ((Get-Item -LiteralPath $dest).Length -eq $size -and
        (Get-FileHash -LiteralPath $dest -Algorithm SHA256).Hash -eq (Get-FileHash -LiteralPath $Model -Algorithm SHA256).Hash) {
      Write-Host "모델이 이미 복사돼 있습니다: $dest"
      $copy = $false
    } else {
      $stem = [IO.Path]::GetFileNameWithoutExtension($dest)
      $srcHash = (Get-FileHash -LiteralPath $Model -Algorithm SHA256).Hash
      $n = 2
      while ($true) {  # a numbered copy made before from this same file is used again
        $dest = Join-Path $llmDir ("{0}-{1}.gguf" -f $stem, $n); $n++
        if (-not (Test-Path -LiteralPath $dest)) { break }
        if ((Get-Item -LiteralPath $dest).Length -eq $size -and (Get-FileHash -LiteralPath $dest -Algorithm SHA256).Hash -eq $srcHash) {
          $copy = $false; break
        }
      }
      if ($copy) { Write-Host "다른 파일이라 새 이름으로 복사합니다: $(Split-Path -Leaf $dest)" }
      else { Write-Host "모델이 이미 복사돼 있습니다: $dest" }
    }
  }
  if ($copy) {
    Write-Host ("모델을 복사하는 중... ({0:N1} GB)" -f ($size / 1GB))
    Copy-Item -LiteralPath $Model -Destination "$dest.part" -Force
    Move-Item -LiteralPath "$dest.part" -Destination $dest   # 다 복사한 뒤에만 이름을 붙임
  }
}

# 3) GPU를 다시 보고 설정의 [llm] 부분만 고침 (이전 설정은 config.toml.bak)
& $py -m docarchive -c $cfg set-model $dest --llm-dir $llmDir
if ($LASTEXITCODE -ne 0) { throw "모델을 바꾸지 못했습니다(위 메시지 참고). 설정은 그대로입니다." }

# 4) 프로그램 다시 켜기: 자동 시작 작업과 이 설치 폴더의 Python·AI 서버 프로세스를 끝내고 새로 시작
Stop-ScheduledTask -TaskName "DocArchive" -ErrorAction SilentlyContinue
$mine = { Get-CimInstance Win32_Process | Where-Object { $_.ExecutablePath -and
  ($_.ExecutablePath.StartsWith($envDir + "\", [StringComparison]::OrdinalIgnoreCase) -or
   $_.ExecutablePath.StartsWith($llmDir + "\", [StringComparison]::OrdinalIgnoreCase)) } }
& $mine | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
Start-Sleep -Seconds 2
if (& $mine) { throw "문서 검색 프로그램이 아직 실행 중입니다. 작업 관리자에서 끝낸 뒤 바탕화면의 '문서 검색'을 누르세요(설정은 이미 바뀌었습니다)." }
try {
  Start-ScheduledTask -TaskName "DocArchive" -ErrorAction Stop
} catch {
  Start-Process -FilePath $pyw -ArgumentList ('"' + (Join-Path $Target "launch.pyw") + '" --background') -WorkingDirectory $Target
}
Write-Host "모델을 바꾸고 프로그램을 다시 켰습니다. AI가 모델을 읽기까지 1분쯤 걸립니다."
