# deploy-win —— Windows 计划任务部署层

把本仓库的签到/旅行接到 **Windows 计划任务**上，完全不依赖 WorkBuddy 客户端（或任何 AI 助手）常驻调度。适合：客户端调度器随系统睡眠挂起、AI 会话补跑易超时的场景。

## 与主 README 的关系

主 README 的 oracle / checkin / travel 安装的是**业务层**（业务脚本本身，落 `~/.workbuddy/scripts/`）；本目录是**调度层**：一个隐藏执行器 + 三个 Windows 计划任务。两层解耦——先装业务层，再用本目录接调度。

## 内容

```
deploy-win/
├── wb-task.ps1        隐藏执行器：拉起 python（无黑窗口），失败就地重试，
│                      退出码 1 重试 2 次（间隔 3 分钟）、2（登录态失效）不重试；
│                      日志「真干活或失败才记，静默 = 健康」，超 2MB 滚动
├── travel_auto.py     旅行任务入口：depart 派出 + claim 领奖 + 动态定时
└── install-tasks.ps1  一键部署（幂等）
```

## 安装

```powershell
# 前置：已按主 README 安装 oracle + checkin + travel
powershell -ExecutionPolicy Bypass -File deploy-win\install-tasks.ps1
```

脚本会：同步执行器/入口到 `~\.workbuddy\scripts\` 对应位置（运行时文件比仓库新时跳过，`-Force` 强制覆盖）→ 自动探测客户端自带 python → 注册 3 个计划任务。

## 任务设计

| 任务 | 触发 | 动作 |
|---|---|---|
| `WorkBuddyCheckin` | 每日 06:09 | `wb-task.ps1 -Task checkin` |
| `WorkBuddyTravelDepart` | 每日 05:03 | `wb-task.ps1 -Task travel-depart` |
| `WorkBuddyTravelClaim` | 一次性（动态） | `wb-task.ps1 -Task travel-claim` |

- **动态定时（核心）**：`travel_auto.py depart` 派出成功后，解析 `travel.py` 输出的 `arrive_at_iso`，把 Claim 任务触发时间直接改写到 `arrive_at + 10 分钟`（`Set-ScheduledTask`，无需提权）。领奖没成自我往后挪 10 分钟；成功或到达后 12 小时超时则推回 2030 占位。**没有轮询，没有 LLM 参与运行时。**
- **401 自愈**：领奖遇登录态失效，触发时间挪到 `now + 30 分钟`（重登后自动补领）；签到/派出遇 401 不重排（次日每日触发自然恢复）。
- 所有任务 `StartWhenAvailable=true`：睡眠错过，唤醒后立即补跑；`ExecutionTimeLimit=30min` 防挂死。

## 卸载

```powershell
Unregister-ScheduledTask -TaskName 'WorkBuddyCheckin' -Confirm:$false
Unregister-ScheduledTask -TaskName 'WorkBuddyTravelDepart' -Confirm:$false
Unregister-ScheduledTask -TaskName 'WorkBuddyTravelClaim' -Confirm:$false
```

业务层（`~\.workbuddy\scripts\`）不受影响，可继续手动调用。

## 注意事项

- `wb-task.ps1` 与 `install-tasks.ps1` **必须带 UTF-8 BOM**：PowerShell 5.1 对无 BOM 文件按 ANSI 读取，中文会静默乱码。
- 日志在 `~\.workbuddy\scripts\logs\`（checkin.log / travel.log），排查先看这里。
- python 路径指向 WorkBuddy 客户端自带 `binaries\python`；客户端卸载后需改用系统 python（脚本会自动回退 PATH）。
