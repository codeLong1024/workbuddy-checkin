#requires -version 5.1
<#
  Windows 计划任务部署器：把本目录的执行器/入口复制到运行时布局，并注册 3 个计划任务。

  用法（在仓库任意 clone 位置）：
    powershell -ExecutionPolicy Bypass -File deploy-win\install-tasks.ps1
    # 已装过且想覆盖运行时文件：加 -Force

  前置条件：
    1. 已按主 README 安装 oracle + checkin + travel 到 ~\.workbuddy\scripts\
       （本脚本只做 Windows 调度层的部署与文件同步）；
    2. python 来自 WorkBuddy 客户端自带 binaries（自动探测最新版本目录）；
    3. 本脚本可重复执行（幂等：已存在的任务做 Set-ScheduledTask 更新）。

  注册结果：
    WorkBuddyCheckin        每日 06:09  -Task checkin
    WorkBuddyTravelDepart   每日 05:03  -Task travel-depart
    WorkBuddyTravelClaim    一次性，占位 2030-01-01，由 travel_auto.py
                            派出成功后动态改写为 arrive_at + 10 分钟
#>
param(
  [string]$RuntimeRoot = "$env:USERPROFILE\.workbuddy\scripts",
  [switch]$Force
)

$ErrorActionPreference = 'Stop'

$Deploy = $PSScriptRoot
$Repo   = Split-Path -Parent $Deploy
$Runner = Join-Path $Deploy 'wb-task.ps1'
if (-not (Test-Path $Runner)) { throw "执行器不存在: $Runner" }
if (-not (Test-Path $RuntimeRoot)) {
  throw "运行时目录不存在: $RuntimeRoot（先按主 README 安装 oracle/checkin/travel）"
}

# ---- 文件同步（运行时布局 = 仓库 scripts 布局）----
$jobs = @(
  @{ Src = $Runner;                                        Dst = (Join-Path $RuntimeRoot 'runner\wb-task.ps1') },
  @{ Src = (Join-Path $Deploy 'travel_auto.py');           Dst = (Join-Path $RuntimeRoot 'travel\travel_auto.py') },
  @{ Src = (Join-Path $Repo 'travel\scripts\travel.py');   Dst = (Join-Path $RuntimeRoot 'travel\travel.py') },
  @{ Src = (Join-Path $Repo 'checkin\scripts\checkin.py'); Dst = (Join-Path $RuntimeRoot 'checkin\checkin.py') }
)
foreach ($j in $jobs) {
  $dir = Split-Path -Parent $j.Dst
  if (-not (Test-Path $dir)) { New-Item -ItemType Directory -Path $dir -Force | Out-Null }
  $exists = Test-Path $j.Dst
  if ($Force -or -not $exists -or ((Get-Item $j.Src).LastWriteTime -gt (Get-Item $j.Dst).LastWriteTime)) {
    Copy-Item $j.Src $j.Dst -Force
    Write-Host ("同步: {0} <- {1}" -f $j.Dst, $j.Src)
  } elseif ($exists) {
    Write-Host ("跳过(运行时较新): {0}（-Force 强制覆盖）" -f $j.Dst)
  }
}

# ---- python 探测（WorkBuddy 自带 binaries，取最新版本目录）----
$pyDir = Join-Path (Split-Path -Parent $RuntimeRoot) 'binaries\python\versions'
$py = Get-ChildItem $pyDir -Directory -ErrorAction SilentlyContinue |
      Where-Object { $_.Name -match '^\d+\.\d+' } |
      Sort-Object Name -Descending | Select-Object -First 1
if ($py) {
  $Py = Join-Path $py.FullName 'python.exe'
} else {
  $Py = 'python'   # 兜底走 PATH
  Write-Warning "未找到 binaries\python，回退 PATH 中的 python"
}

# BOM 校验由维护者在提交前执行：两个 ps1 均须带 UTF-8 BOM

# ---- 注册 3 个计划任务 ----
$psExe    = "$env:SystemRoot\System32\WindowsPowerShell\v1.0\powershell.exe"
$workdir  = Join-Path $RuntimeRoot 'runner'
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries `
            -DontStopIfGoingOnBatteries -ExecutionTimeLimit (New-TimeSpan -Minutes 30) `
            -MultipleInstances IgnoreNew
$principal = New-ScheduledTaskPrincipal -UserId $env:USERNAME -LogonType Interactive

function Ensure-Task {
  param([string]$Name, [object]$Trigger, [string]$Kind)
  $action = New-ScheduledTaskAction -Execute $psExe `
    -Argument ("-NoProfile -NonInteractive -ExecutionPolicy Bypass -WindowStyle Hidden " +
               "-File `"$Runner`" -Task $Kind") -WorkingDirectory $workdir
  $existing = Get-ScheduledTask -TaskName $Name -ErrorAction SilentlyContinue
  if ($existing) {
    Set-ScheduledTask -TaskName $Name -Action $action -Trigger $Trigger `
      -Settings $settings -Principal $principal | Out-Null
    Write-Host "已更新: $Name"
  } else {
    Register-ScheduledTask -TaskName $Name -Action $action -Trigger $Trigger `
      -Settings $settings -Principal $principal | Out-Null
    Write-Host "已注册: $Name"
  }
}

Ensure-Task 'WorkBuddyCheckin'      (New-ScheduledTaskTrigger -Daily -At '06:09') 'checkin'
Ensure-Task 'WorkBuddyTravelDepart' (New-ScheduledTaskTrigger -Daily -At '05:03') 'travel-depart'
# 领奖任务：占位触发时间，travel_auto.py 派出成功后动态改写
Ensure-Task 'WorkBuddyTravelClaim'  (New-ScheduledTaskTrigger -Once -At '2030-01-01T00:00:00') 'travel-claim'

Write-Host "`n完成。验证：" -ForegroundColor Green
Get-ScheduledTask -TaskName 'WorkBuddy*' | Select-Object TaskName, State | Format-Table -AutoSize
Write-Host "手动试跑: Start-ScheduledTask WorkBuddyCheckin；日志在 $RuntimeRoot\logs\"
