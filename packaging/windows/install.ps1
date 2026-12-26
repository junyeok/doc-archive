<#
  문서 아카이브 설치 (인터넷 없이). 관리자 권한 필요 없음. 이 스크립트가 있는 폴더(설치 묶음)에서 실행:
    powershell -ExecutionPolicy Bypass -File .\install.ps1
  옵션: -Target <설치 폴더>  (기본 %LOCALAPPDATA%\DocArchive)
        -NoStartup          로그인할 때 자동으로 켜지 않음(이미 등록돼 있으면 해제)
#>
param([string]$Target = "$env:LOCALAPPDATA\DocArchive", [switch]$NoStartup)
$ErrorActionPreference = "Stop"
$src = Split-Path -Parent $MyInvocation.MyCommand.Path
$Target = [IO.Path]::GetFullPath($Target)
$TaskName = "DocArchive"
$startupLnk = Join-Path ([Environment]::GetFolderPath("Startup")) "문서 검색 (자동 시작).lnk"
# present / absent / unknown: only "the task does not exist" counts as absent. A failed query (no permission, service
# off, the ScheduledTasks module missing — CommandNotFound is also ObjectNotFound) is unknown.
function Get-TaskState([string]$Name) {
  try { if (Get-ScheduledTask -TaskName $Name -ErrorAction Stop) { "present" } else { "absent" } }
  catch {
    # "no such task" comes as CimJobException/CimException with this error id; a missing command is not Cim
    if ("$($_.FullyQualifiedErrorId)" -like "CmdletizationQuery_NotFound*" -or
        ($_.Exception.GetType().FullName -like "*Cim*" -and $_.CategoryInfo.Category -eq "ObjectNotFound")) { "absent" }
    else { "unknown" }
  }
}
function Get-FileState([string]$Path) {
  try { Get-Item -LiteralPath $Path -Force -ErrorAction Stop | Out-Null; "present" }
  catch [System.Management.Automation.ItemNotFoundException] { "absent" }
  catch { "unknown" }
}
Write-Host "설치 폴더: $Target"

# 0) 묶음 확인: 목록(SHA256SUMS.txt)의 파일이 모두 있고 해시가 맞는지
Write-Host "묶음 파일을 검사하는 중... (1~2분, AI 모델이 들어 있으면 더 걸림)"
$sums = Join-Path $src "SHA256SUMS.txt"
if (-not (Test-Path -LiteralPath $sums)) { throw "SHA256SUMS.txt가 없습니다. 설치 묶음이 완전한지 확인하세요." }
$wheels = @()
foreach ($line in Get-Content -LiteralPath $sums -Encoding UTF8) {
  if ($line -notmatch '^([0-9a-fA-F]{64})\s+\*?\.?[\\/]?(.+)$') { continue }
  $f = Join-Path $src $Matches[2]
  if (-not (Test-Path -LiteralPath $f)) {  # copied from a Mac: Korean names may arrive decomposed (NFD)
    $alt = Join-Path $src $Matches[2].Normalize([Text.NormalizationForm]::FormD)
    if (Test-Path -LiteralPath $alt) { $f = $alt }
  }
  if (-not (Test-Path -LiteralPath $f)) { throw "묶음에 파일이 없습니다: $($Matches[2])" }
  if ((Get-FileHash -LiteralPath $f -Algorithm SHA256).Hash -ne $Matches[1].ToUpper()) { throw "파일이 손상됐습니다: $($Matches[2])" }
  if ($Matches[2] -like "wheels*.whl") { $wheels += (Resolve-Path -LiteralPath $f).Path }  # only listed, verified wheels
}

$wheelNames = @($wheels | ForEach-Object { Split-Path -Leaf $_ })
if (-not ($wheelNames | Where-Object { $_ -like 'doc_archive-*.whl' }) -or -not ($wheelNames | Where-Object { $_ -like 'kiwipiepy_model-*.whl' })) {
  throw "묶음 목록에 앱 또는 한국어 모델 패키지가 없습니다(아무것도 바꾸지 않았습니다)."
}

# a folder we did not install must not lose processes or files. Ours = the marker this installer writes before it
# creates anything else, so an interrupted first install is still recognised on the next try (launch.pyw or env alone
# could belong to another program).
$envDir = Join-Path $Target "env"
$llmDir = Join-Path $Target "llm"      # local AI (llama-server + model), copied from the bundle's llm folder
$owner = Join-Path $Target ".docarchive-install"
$ours = Test-Path -LiteralPath $owner
if (-not $ours -and (Test-Path -LiteralPath (Join-Path $Target "launch.pyw")) -and
    (Test-Path -LiteralPath (Join-Path $envDir ".docarchive-env"))) { $ours = $true }  # installed before the marker existed
if (-not $ours -and ((Test-Path -LiteralPath $envDir) -or (Test-Path -LiteralPath (Join-Path $Target "launch.pyw")))) {
  throw "$Target 에 다른 프로그램의 파일(env 또는 launch.pyw)이 있습니다. 다른 설치 폴더(-Target)를 지정하세요."
}
# an llm folder we did not make is refused before anything is written (a second try must not take it as ours)
if (-not $ours -and (Test-Path -LiteralPath $llmDir) -and -not (Test-Path -LiteralPath (Join-Path $llmDir ".docarchive-llm"))) {
  throw "$llmDir 폴더가 이미 있습니다(다른 프로그램의 것일 수 있음). 다른 설치 폴더(-Target)를 지정하세요."
}

# 1) 실행 중인 앱을 끝냄 (자동 시작 작업과 이 설치 폴더의 Python·AI 서버 프로세스 전부)
Stop-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
$mine = if (-not $ours) { { @() } } else { { Get-CimInstance Win32_Process | Where-Object { $_.ExecutablePath -and
  ($_.ExecutablePath.StartsWith($envDir + "\", [StringComparison]::OrdinalIgnoreCase) -or
   $_.ExecutablePath.StartsWith($llmDir + "\", [StringComparison]::OrdinalIgnoreCase)) } } }
& $mine | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
Start-Sleep -Seconds 2
if (& $mine) { throw "문서 검색 프로그램이 아직 실행 중입니다. 작업 관리자에서 끝낸 뒤 다시 설치하세요." }
New-Item -ItemType Directory -Force -Path $Target | Out-Null
Set-Content -LiteralPath $owner -Value "doc-archive" -Encoding ASCII

# 2) Python 환경: 묶음의 environment.tar가 바뀌었거나 지난번 풀기가 끝나지 않았으면 새로 풂
$py = Join-Path $envDir "python.exe"
$pyw = Join-Path $envDir "pythonw.exe"
$marker = Join-Path $envDir ".docarchive-env"
$tar = Join-Path $src "environment.tar"
$tarHash = (Get-FileHash -LiteralPath $tar -Algorithm SHA256).Hash
$current = if (Test-Path -LiteralPath $marker) { (Get-Content -LiteralPath $marker -Raw).Trim() } else { "" }
if ($current -ne $tarHash) {
  if (Test-Path -LiteralPath $envDir) { Remove-Item -LiteralPath $envDir -Recurse -Force }
  Write-Host "Python 환경을 푸는 중... (몇 분 걸릴 수 있음)"
  & (Join-Path $src "pixi-unpack.exe") $tar --output-directory $Target
  if ($LASTEXITCODE -ne 0 -or -not (Test-Path -LiteralPath $py)) { throw "환경 풀기 실패(코드 $LASTEXITCODE). pixi-unpack 출력 메시지를 확인하세요." }
}

# 3) 앱과 한국어 형태소 모델 (묶음의 wheels 폴더에서만, 인터넷 사용 안 함)
& $py -m pip install --no-index --no-deps --force-reinstall --disable-pip-version-check $wheels
if ($LASTEXITCODE -ne 0) { throw "패키지 설치 실패" }
Set-Content -LiteralPath $marker -Value $tarHash -Encoding ASCII   # 여기까지 끝나야 다음 설치 때 풀기를 건너뜀
Copy-Item -LiteralPath (Join-Path $src "launch.pyw") -Destination $Target -Force

# 3b) 로컬 AI: 묶음에 llm 폴더가 있으면 설치 폴더로 복사. 목록(SHA256SUMS)의 llm 줄이 지난번과 같으면 건너뜀(4GB)
$llmSrc = Join-Path $src "llm"
if (Test-Path -LiteralPath (Join-Path $llmSrc "llama-server.exe")) {
  $llmLines = @(Get-Content -LiteralPath $sums -Encoding UTF8 | Where-Object { $_ -match '^[0-9a-fA-F]{64}\s+\*?\.?[\\/]?llm[\\/]' })
  $sha = [Security.Cryptography.SHA256]::Create()
  $llmSig = [BitConverter]::ToString($sha.ComputeHash([Text.Encoding]::UTF8.GetBytes(($llmLines -join "`n")))).Replace("-", "")
  $llmMarker = Join-Path $llmDir ".docarchive-llm"
  $llmNow = if (Test-Path -LiteralPath $llmMarker) { (Get-Content -LiteralPath $llmMarker -Raw).Trim() } else { "" }
  if ($llmNow -ne $llmSig) {
    # models added later (change-model.ps1, e.g. a 9B on a 6 GB PC) are kept across updates, in a folder of this run
    $keep = Join-Path $Target ("llm-keep-" + [guid]::NewGuid().ToString("N").Substring(0, 8))
    $bundleModels = @(Get-ChildItem -LiteralPath $llmSrc -Filter *.gguf -File | ForEach-Object { $_.Name })
    if (Test-Path -LiteralPath $llmDir) {
      $extra = @(Get-ChildItem -LiteralPath $llmDir -Filter *.gguf -File | Where-Object { $bundleModels -notcontains $_.Name })
      if ($extra.Count -gt 0) {
        New-Item -ItemType Directory -Force -Path $keep | Out-Null
        $extra | ForEach-Object { Move-Item -LiteralPath $_.FullName -Destination $keep -Force }
      }
    }
    Write-Host "AI 파일을 복사하는 중... (모델 하나에 약 3~5GB, 1~3분)"
    if (Test-Path -LiteralPath $llmDir) { Remove-Item -LiteralPath $llmDir -Recurse -Force }
    Copy-Item -LiteralPath $llmSrc -Destination $llmDir -Recurse
    if (-not (Test-Path -LiteralPath (Join-Path $llmDir "llama-server.exe"))) { throw "AI 파일 복사 실패. 디스크 공간을 확인하세요." }
    # this run's kept models, and those of an earlier run that was cut off before putting them back
    foreach ($k in @(Get-ChildItem -LiteralPath $Target -Directory -Filter "llm-keep-*")) {
      Get-ChildItem -LiteralPath $k.FullName -Filter *.gguf -File | ForEach-Object {
        if (-not (Test-Path -LiteralPath (Join-Path $llmDir $_.Name))) { Move-Item -LiteralPath $_.FullName -Destination $llmDir }
      }
      if (-not (Get-ChildItem -LiteralPath $k.FullName -Force)) { Remove-Item -LiteralPath $k.FullName -Force -ErrorAction SilentlyContinue }
    }
    Set-Content -LiteralPath $llmMarker -Value $llmSig -Encoding ASCII   # 다 복사한 뒤에만: 중간에 끊기면 다음에 다시 복사
  }
}

# 4) 설정 파일: 처음이면 질문 몇 개로 만들고(GPU를 보고 AI 설정도 채움), 점검을 통과할 때까지 고치기
$cfg = Join-Path $Target "config.toml"
if (-not (Test-Path -LiteralPath $cfg)) {
  $setupArgs = @("-m", "docarchive", "-c", $cfg, "setup", "--desktop", [Environment]::GetFolderPath("Desktop"))
  if (Test-Path -LiteralPath (Join-Path $llmDir "llama-server.exe")) { $setupArgs += @("--llm-dir", $llmDir) }
  & $py @setupArgs
  if ($LASTEXITCODE -ne 0 -or -not (Test-Path -LiteralPath $cfg)) { throw "설정 파일을 만들지 못했습니다(위 메시지 참고). install.ps1을 다시 실행하세요." }
} elseif (Test-Path -LiteralPath (Join-Path $llmDir "llama-server.exe")) {
  # the config exists: AI settings are filled in only if it has none yet (installed without AI before), and the
  # configured model must still exist (an update may have replaced the llm folder)
  & $py -m docarchive -c $cfg setup-ai --llm-dir $llmDir
  if ($LASTEXITCODE -ne 0) { Write-Host "AI 설정을 고치지 못했습니다(위 메시지 참고). 검색과 정리는 AI 없이 됩니다." }
}
$ok = $false
while ($true) {
  & $py -m docarchive -c $cfg check
  if ($LASTEXITCODE -eq 0) { $ok = $true; break }
  Write-Host ""
  Write-Host "점검에서 [X] 항목이 있습니다. 경로는 D:/문서함 처럼 / 로 적어 주세요."
  $ans = Read-Host "설정 파일을 열어 고칠까요? (Y = 열기, N = 나중에)"
  if ($ans -notmatch '^[Yy]') { break }
  Start-Process -FilePath notepad.exe -ArgumentList ('"' + $cfg + '"') -Wait
  Read-Host "저장하고 메모장을 닫았으면 Enter를 누르세요" | Out-Null
}

# 5) 바탕화면 바로가기 (항상)
$ws = New-Object -ComObject WScript.Shell
$lnk = $ws.CreateShortcut((Join-Path ([Environment]::GetFolderPath("Desktop")) "문서 검색.lnk"))
$lnk.TargetPath = $pyw
$lnk.Arguments = "`"$Target\launch.pyw`""
$lnk.WorkingDirectory = $Target
$lnk.Description = "문서 검색 화면 열기"
$lnk.Save()

# 6) 로그인할 때 자동 시작: 작업 스케줄러, 막혀 있으면 시작프로그램 폴더. -NoStartup이면 둘 다 해제
if ((Get-TaskState $TaskName) -ne "absent") {
  try { Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false -ErrorAction Stop }
  catch { if ((Get-TaskState $TaskName) -ne "absent") { Write-Host "기존 자동 시작 작업을 지우지 못했습니다: $_" } }
}
if ((Get-FileState $startupLnk) -ne "absent") { Remove-Item -LiteralPath $startupLnk -ErrorAction Continue }
$left = @()
if ((Get-TaskState $TaskName) -ne "absent") { $left += "작업 스케줄러의 '$TaskName'(없는지 확인하지 못했거나 남아 있음)" }
if ((Get-FileState $startupLnk) -ne "absent") { $left += "시작프로그램 폴더의 바로가기 $startupLnk" }
if ($NoStartup -and $left) { Write-Host ("자동 시작을 완전히 해제하지 못했습니다. 직접 지우세요: " + ($left -join ", ")) }
if ($NoStartup) {
  Write-Host "자동 시작을 등록하지 않았습니다. 바탕화면의 '문서 검색'으로 켜세요."
} elseif (-not $ok) {
  Write-Host "설정 점검을 통과하지 못해 자동 시작은 등록하지 않았습니다. 고친 뒤 install.ps1을 다시 실행하세요."
} else {
  try {
    $action = New-ScheduledTaskAction -Execute $pyw -Argument "`"$Target\launch.pyw`" --background" -WorkingDirectory $Target
    # the account as Windows names it (USERDOMAIN is WORKGROUP in some sessions, AzureAD for cloud accounts)
    $me = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
    $trigger = New-ScheduledTaskTrigger -AtLogOn -User $me
    $settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -Priority 5 `
        -ExecutionTimeLimit ([TimeSpan]::Zero) -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1)
    Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger -Settings $settings `
        -Description "문서 보관·검색 (로그인 시 시작)" -Force -ErrorAction Stop | Out-Null
    Start-ScheduledTask -TaskName $TaskName -ErrorAction Stop
    Write-Host "로그인할 때 자동으로 시작하도록 등록했습니다 (작업 스케줄러: $TaskName)."
  } catch {
    $s = $ws.CreateShortcut($startupLnk)
    $s.TargetPath = $pyw
    $s.Arguments = "`"$Target\launch.pyw`" --background"
    $s.WorkingDirectory = $Target
    $s.Save()
    Start-Process -FilePath $pyw -ArgumentList ('"' + "$Target\launch.pyw" + '" --background') -WorkingDirectory $Target
    Write-Host "작업 스케줄러 등록이 막혀 있어 시작프로그램 폴더에 자동 시작을 넣었습니다."
  }
}
if ($ok) { Write-Host "설치 완료. 바탕화면의 '문서 검색'을 누르면 화면이 열립니다." }
else { Write-Host "설치는 끝났지만 설정 점검을 통과하지 못했습니다(위 [X] 참고)."; exit 1 }
