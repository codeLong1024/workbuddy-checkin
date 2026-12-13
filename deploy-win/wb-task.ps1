#requires -version 5.1
<#
  执行器：隐藏地调用某个 python 入口，失败就地重试，并按结果落日志。

  为什么这样能没有黑窗口：
    1. 本脚本由计划任务以 powershell.exe -WindowStyle Hidden 拉起（和本机
       QoderProxyWatchdog 同一模式，它每 5 分钟跑一次也没窗口）；
    2. python 子进程用 ProcessStartInfo.CreateNoWindow + 重定向管道启动，
       不会新开 console host；
    3. python 内部再拉起 WorkBuddy-app.exe 时带 ELECTRON_RUN_AS_NODE=1，
       那是 GUI 子系统程序，没有窗口。

  重试策略：退出码 1（业务/网络失败）就地重试 2 次、间隔 3 分钟；退出码 2
  （登录态失效）不重试，重试也没意义。这样"到点一次跑不成"仍有自愈机会，
  不必靠高频轮询。

  日志策略：只有「真干活了」或「失败了」才写；成功但无事可做（今日已签、
  未到达等）保持静默。静默 = 健康。
#>
param(
  [Parameter(Mandatory = $true)]
  [ValidateSet('checkin', 'travel-depart', 'travel-claim')]
  [string]$Task,
  [int]$RetryDelaySec = 180
)

$ErrorActionPreference = 'Stop'

$Home_  = if ($env:USERPROFILE) { $env:USERPROFILE } else { 'C:\Users\Administrator' }
$Root   = Join-Path $Home_ '.workbuddy\scripts'
$LogDir = Join-Path $Root 'logs'

# python 真身解析：versions\current 是指针文件（内容如 "3.13.12"），客户端
# 升级自带 python 后无需改本脚本；指针失效再 glob 取最大版本号。两者皆空
# 时走下方 Test-Path 分支，落「python not found」日志后 exit 3，不静默。
$PyDir = Join-Path $Home_ '.workbuddy\binaries\python\versions'
$PyVer = try { (Get-Content (Join-Path $PyDir 'current') -Raw -EA Stop).Trim() } catch { '' }
if ($PyVer -and -not (Test-Path (Join-Path $PyDir "$PyVer\python.exe"))) { $PyVer = '' }
if (-not $PyVer) {
  $cand = Get-ChildItem $PyDir -Directory -EA SilentlyContinue |
          Where-Object { $_.Name -match '^\d+(\.\d+)+$' } |
          Sort-Object { [version]$_.Name } -Descending | Select-Object -First 1
  if ($cand) { $PyVer = $cand.Name }
}
$Py = if ($PyVer) { Join-Path $PyDir "$PyVer\python.exe" } else { Join-Path $PyDir '_unresolved_\python.exe' }

switch ($Task) {
  'checkin'       { $pyArgs = @((Join-Path $Root 'checkin\checkin.py'));               $logName = 'checkin'; $maxRetry = 2 }
  'travel-depart' { $pyArgs = @((Join-Path $Root 'travel\travel_auto.py'), 'depart'); $logName = 'travel';  $maxRetry = 2 }
  'travel-claim'  { $pyArgs = @((Join-Path $Root 'travel\travel_auto.py'), 'claim');  $logName = 'travel';  $maxRetry = 0 }
}

function Write-Log([string]$path, [string]$text) {
  $utf8 = New-Object System.Text.UTF8Encoding($false)
  [System.IO.File]::AppendAllText($path, $text, $utf8)
}

function Invoke-Py {
  $psi = New-Object System.Diagnostics.ProcessStartInfo
  $psi.FileName               = $Py
  $psi.Arguments              = ($pyArgs | ForEach-Object { '"' + $_ + '"' }) -join ' '
  $psi.WorkingDirectory       = Split-Path $pyArgs[0]
  $psi.UseShellExecute        = $false
  $psi.CreateNoWindow         = $true
  $psi.RedirectStandardOutput = $true
  $psi.RedirectStandardError  = $true
  $psi.StandardOutputEncoding = [System.Text.Encoding]::UTF8
  $psi.StandardErrorEncoding  = [System.Text.Encoding]::UTF8
  $proc = [System.Diagnostics.Process]::Start($psi)
  $out  = $proc.StandardOutput.ReadToEnd()
  $err  = $proc.StandardError.ReadToEnd()
  $proc.WaitForExit()
  [pscustomobject]@{ Code = $proc.ExitCode; Out = $out; Err = $err }
}

if (-not (Test-Path $LogDir)) { New-Item -ItemType Directory -Path $LogDir -Force | Out-Null }
$logPath = Join-Path $LogDir ($logName + '.log')

if (-not (Test-Path $Py)) {
  Write-Log $logPath ("[{0}] task={1} ERROR python not found: {2}`r`n" -f (Get-Date -Format 'yyyy-MM-dd HH:mm:ss'), $Task, $Py)
  exit 3
}

$sw      = [System.Diagnostics.Stopwatch]::StartNew()
$code    = 1
$lines   = @()
$attempt = 0
while ($true) {
  $attempt++
  try {
    $r = Invoke-Py
  } catch {
    $sw.Stop()
    Write-Log $logPath ("[{0}] task={1} ERROR spawn failed: {2}`r`n" -f (Get-Date -Format 'yyyy-MM-dd HH:mm:ss'), $Task, $_.Exception.Message)
    exit 4
  }

  $code  = $r.Code
  $lines = @()
  if ($r.Out -and $r.Out.Trim()) { $lines += $r.Out.Trim() -split "`r?`n" }
  if ($r.Err -and $r.Err.Trim()) { $lines += '[stderr] ' + $r.Err.Trim() }

  # 0 = 成了/无事可做；2 = 登录态失效，重试无意义；其余才重试
  if ($code -eq 0 -or $code -eq 2 -or $attempt -gt $maxRetry) { break }
  Start-Sleep -Seconds $RetryDelaySec
}
$sw.Stop()

$text = $lines -join ' '
$quietPattern = '今日已签到|无需重复|今日已派出过|旅行中，无需派出|次数已用完|今日已领奖|未到达|今天还没有派出|跳过'
# 每一行都只是"没事可做"才算静默；只要混进一行真结果就必须记日志
$isQuiet = ($code -eq 0) -and ($attempt -eq 1) -and ($lines.Count -gt 0)
if ($isQuiet) {
  $noisy = @($lines | Where-Object { $_ -notmatch $quietPattern })
  if ($noisy.Count -gt 0) { $isQuiet = $false }
}
if (-not $isQuiet) {
  $head = "[{0}] task={1} exit={2} try={3} dur={4:N0}s" -f `
    (Get-Date -Format 'yyyy-MM-dd HH:mm:ss'), $Task, $code, $attempt, $sw.Elapsed.TotalSeconds
  $body = if ($lines.Count -gt 0) { "`r`n" + ($lines -join "`r`n") } else { '' }
  Write-Log $logPath ($head + $body + "`r`n")
}

# 日志超过 2MB 滚动一档，够回溯了
try {
  if ((Get-Item $logPath -ErrorAction SilentlyContinue).Length -gt 2MB) {
    Move-Item $logPath ($logPath + '.1') -Force
  }
} catch { }

exit $code
