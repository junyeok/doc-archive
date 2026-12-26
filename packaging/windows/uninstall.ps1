<#
  자동 시작과 바로가기를 지웁니다. 문서함·입력 폴더·Obsidian 보관함은 건드리지 않습니다.
    powershell -ExecutionPolicy Bypass -File .\uninstall.ps1 [-Target <설치 폴더>] [-RemoveProgram]
  -RemoveProgram: 설치 폴더의 Python 환경(env)과 AI 파일(llm)까지 지움. 설정(config.toml)과 데이터(data, logs)는 남김.
#>
param([string]$Target = "$env:LOCALAPPDATA\DocArchive", [switch]$RemoveProgram)
$ErrorActionPreference = "Continue"
$Target = [IO.Path]::GetFullPath($Target)
$envDir = Join-Path $Target "env"
$llmDir = Join-Path $Target "llm"
$ownerFile = Join-Path $Target ".docarchive-install"  # written by install.ps1 before anything else
$owned = (Test-Path -LiteralPath $ownerFile) -or ((Test-Path -LiteralPath (Join-Path $Target "launch.pyw")) -and
         (Test-Path -LiteralPath (Join-Path $envDir ".docarchive-env")))  # or installed before the marker existed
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
$problems = @()
Stop-ScheduledTask -TaskName "DocArchive" -ErrorAction SilentlyContinue
if ((Get-TaskState "DocArchive") -ne "absent") {
  try { Unregister-ScheduledTask -TaskName "DocArchive" -Confirm:$false -ErrorAction Stop } catch { Write-Host "$_" }
}
$mine = { Get-CimInstance Win32_Process | Where-Object { $_.ExecutablePath -and
  ($_.ExecutablePath.StartsWith($envDir + "\", [StringComparison]::OrdinalIgnoreCase) -or
   $_.ExecutablePath.StartsWith($llmDir + "\", [StringComparison]::OrdinalIgnoreCase)) } }
if ($owned) { & $mine | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue } }
foreach ($l in @((Join-Path ([Environment]::GetFolderPath("Desktop")) "문서 검색.lnk"),
                 (Join-Path ([Environment]::GetFolderPath("Startup")) "문서 검색 (자동 시작).lnk"))) {
  if ((Get-FileState $l) -ne "absent") { Remove-Item -LiteralPath $l -ErrorAction Continue }
  if ((Get-FileState $l) -ne "absent") { $problems += "바로가기 $l(남아 있거나 확인하지 못함)" }
}
if ((Get-TaskState "DocArchive") -ne "absent") { $problems += "작업 스케줄러의 'DocArchive'(남아 있거나 확인하지 못함)" }
if ($RemoveProgram) {
  # only a folder that really is our installation
  if ($owned -and (Test-Path -LiteralPath (Join-Path $envDir "python.exe"))) {
    Start-Sleep -Seconds 2
    if (& $mine) { $problems += "실행 중이라 지우지 않은 Python 환경 $envDir(프로그램을 끝낸 뒤 다시 실행)" }
    else {
      Remove-Item -LiteralPath $envDir -Recurse -Force -ErrorAction Continue
      if (Test-Path -LiteralPath $envDir) { $problems += "Python 환경 일부 $envDir" }
      else {
        # the folder stops being ours: a later Python env someone puts here must not be taken for an old install
        Remove-Item -LiteralPath (Join-Path $Target "launch.pyw") -ErrorAction SilentlyContinue
        Remove-Item -LiteralPath $ownerFile -ErrorAction SilentlyContinue
        if ((Get-FileState $ownerFile) -ne "absent") { $problems += "설치 표식 $ownerFile(남아 있으면 재설치가 이 폴더를 옛 설치로 봄)" }
        if (Test-Path -LiteralPath (Join-Path $llmDir ".docarchive-llm")) {  # only the copy install.ps1 made
          Remove-Item -LiteralPath $llmDir -Recurse -Force -ErrorAction Continue
          if (Test-Path -LiteralPath $llmDir) { $problems += "AI 파일 일부 $llmDir" }
        }
        Write-Host "Python 환경과 AI 파일을 지웠습니다(설정과 데이터는 남김)."
      }
    }
  } else {
    Write-Host "$Target 는 이 프로그램의 설치 폴더가 아닌 것 같아 프로그램 파일은 지우지 않았습니다."
  }
}
if ($problems) {
  Write-Host ("다음은 지우지 못했습니다. 직접 지우세요: " + ($problems -join ", "))
  exit 1
}
Write-Host "자동 시작과 바로가기를 지웠습니다. 문서와 노트는 그대로 있습니다."
