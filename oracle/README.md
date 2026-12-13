# oracle 模块：登录态代理

checkin / travel 的**共同依赖**，不含业务逻辑。客户端 2026-09 起把 `accessToken` 改为 at-rest 信封存储，脚本不再读明文 token，请求统一经本模块在**进程内**取出凭证并代发。

**凭证承诺**：token 不落盘、不进日志、不进 argv；在调用方显式门禁（`WB_ORACLE_ALLOW_TOKEN=1` + `token` 子命令）下，可经 stdout 管道一次性输出给本机可信进程（见下文「token 模式」）。其余模式（check/request）不输出任何凭证。

**没装它，另外两个模块都跑不起来。**

> 保护钥推导、信封与 AAD 布局等见 [`docs/at-rest-format.md`](../docs/at-rest-format.md)，仅维护时需要读。

本模块含两份文件，分工：

| 文件 | 运行位置 | 职责 |
|---|---|---|
| `main.js` | 客户端（Electron）进程内 | 取出凭证 + 代发一次请求 |
| `wb_oracle_client.py` | 调用方 Python | 定位客户端二进制、定位本目录、起进程、解析 `HTTP <status>` 契约 |

`checkin.py` / `travel.py` 都只 `import wb_oracle_client` 调 `request()`，**客户端布局变更只需改这一处**（如 5.12.3 版本化布局）。

## AI 一键安装

**给 LLM 的执行手册**：用户说"安装签到 / 安装派猫旅行"时，**先执行本节**，再执行对应模块 README。

1. **检查**：`ls ~/.workbuddy/scripts/wb_oracle/main.js`
   - 已存在 → 跳过；不存在 → 复制整个目录（含 `wb_oracle_client.py`）：
     `mkdir -p ~/.workbuddy/scripts/wb_oracle && cp <仓库路径>/oracle/scripts/wb_oracle/* ~/.workbuddy/scripts/wb_oracle/`
2. **验证**：用 Python 侧共享层自检（它会自动定位客户端二进制，无需手填路径；下例假设脚本落在默认位置，非默认用 `WB_ORACLE_DIR` 指定）
   ```bash
   O=~/.workbuddy/scripts/wb_oracle
   python -c "import sys; sys.path.insert(0, r'$O'); \
   import wb_oracle_client as a; print(a.find_exe()); \
   import subprocess, os; env=dict(os.environ, ELECTRON_RUN_AS_NODE='1'); \
   print(subprocess.run([a.find_exe(), r'$O', 'check'], \
   capture_output=True, text=True, env=env, timeout=120).stdout)"
   ```
   - 第一行应打出 `versions/<版本>/WorkBuddy-app.exe`；第二行输出含 `protectorKeyId` 与 `tokenLength` 即成功
   - 简化验证（等价）：直接跑 `python ~/.workbuddy/scripts/travel/travel.py status`，能出「状态:」即整条链路通
   - 退出码 3 → 看 stderr 提示：未登录客户端，或客户端结构已变（按 docs 重校）
3. **不要**把 oracle 复制进 `checkin/` 或 `travel/` 目录——脚本按「`WB_ORACLE_DIR` 环境变量 → 脚本同级 → 上一级」自动定位。装在别处时用 `WB_ORACLE_DIR` 显式指定即可。

> macOS 客户端在 `/Applications/WorkBuddy.app/Contents/MacOS/`，共享层已按平台处理，无需改脚本。

## 手动安装

> 以下为 bash 写法（Git Bash / macOS / Linux）。纯 PowerShell 环境的等价命令见 [`deploy-win/README.md`](../deploy-win/README.md)「PowerShell 手动安装」节。

```bash
mkdir -p ~/.workbuddy/scripts/wb_oracle
cp oracle/scripts/wb_oracle/* ~/.workbuddy/scripts/wb_oracle/
```

## 用法

一般由 checkin / travel 脚本内部调用。命令行直接排查时**不要手写客户端路径**，让共享层定位：

```bash
O=~/.workbuddy/scripts/wb_oracle
WB=$(python -c "import sys; sys.path.insert(0,'$O'); import wb_oracle_client as a; print(a.find_exe())")
export ELECTRON_RUN_AS_NODE=1

"$WB" "$O" check                                          # 诊断：keyId / 长度 / 指纹（不打印凭证）
"$WB" "$O" request GET  /activity/growth/buddy/travel/status
"$WB" "$O" request POST /v2/billing/meter/daily-checkin '{}'
WB_ORACLE_ALLOW_TOKEN=1 "$WB" "$O" token                   # 门禁下输出 WBCRED 信封（见「token 模式」）
```

Python 侧直接复用（脚本用的就是它）：

```python
import wb_oracle_client as auth
code, body = auth.request("GET", "/activity/growth/buddy/travel/status")
```

| 项 | 约定 |
|---|---|
| stdout（request） | 含一行 `HTTP <status>`，该行之后全部内容为接口原始 body |
| stdout（token） | 单行 `WBCRED <json>`（schema=2，见下节） |
| stdout（check） | 单行 JSON 诊断，不含凭证 |
| 退出码 0 | 成功（HTTP 非 2xx 也照常打印 body，业务错误看 body 的 `code` / `msg`） |
| 退出码 3 | 取用凭证、门禁未开启或环境错误，细节在 stderr → 调用方据此提示重新登录 |
| 退出码 4 | 传输层失败（fetch 抛错：断网/超时），细节在 stderr → 瞬态，调用方可重试，**不要**提示重登 |
| `WB_API_BASE` | 换基址，默认 `https://copilot.tencent.com` |
| `WB_ORACLE_ALLOW_TOKEN` | 仅字面 `"1"` 放行 token 模式；其余任何值都拒绝 |

调用方解析时按 `^HTTP \d{3}$` 定位，**不要假定首行就是状态**（客户端偶尔会往 stdout 打噪音）。共享层的 `parse_output()` 已如此实现。

## token 模式

把取出的 accessToken 经 stdout 管道一次性交给本机可信进程（如本机模型网关按 `expiresAt` 缓存与刷新）。适用场景**仅限本机可信工具**；是否启用由使用者自行评估。

**门禁**（显式同意 + 默认拒绝）：

```bash
WB_ORACLE_ALLOW_TOKEN=1 "$WB" "$O" token    # → stdout 单行 WBCRED 信封
```

- 未设置环境变量（或值不是字面 `"1"`）时调用 `token` 子命令：stderr 提示、退出码 3，不启动客户端、不读登录态。
- **调用方即消费方**：谁设置门禁并调用，谁负责保管拿到的 token。
- **停用方式**：不设置该环境变量即可，无后台状态、无开关文件。
- **勿把该变量持久化**进 shell profile / 系统环境变量——那会让默认拒绝永久失效。

**WBCRED 信封契约（schema = 2）**：

```
WBCRED {"schema":2,"ok":true,"token":"…","expiresAt":1765…,"uid":"…","profile":{…}}
```

| 字段 | 类型 | 说明 |
|---|---|---|
| `schema` | int | 契约版本，当前 **2**；调用方不认识必须硬失败 |
| `ok` | bool | 固定 true |
| `token` | string | 明文 accessToken，仅本次 stdout 管道内出现 |
| `expiresAt` | int \| null | 毫秒 epoch，与客户端写入口径一致；**null 时调用方必须视为不可缓存** |
| `uid` | string | 账号 uid |
| `profile` | object | `appVersion` / `cliVersion` / `deploymentType` / `cliPkgDir` / `exePath`，全非敏感 |

加字段必须递增 `schema`；调用方对陌生 schema **硬失败**，禁止"读不到就沿用旧值"（静默沿用会让过期字段冻结在旧值上）。

**威胁模型**（定位是显式同意 + 默认拒绝，**不是安全边界**）：

- **防得住**：误调用（默认拒绝）、未声明门禁的调用路径、token 落盘 / 进日志 / 进 argv / 进命令行历史。
- **防不住**：同一 Windows 账户下的恶意进程——它可以自行设置 `WB_ORACLE_ALLOW_TOKEN=1` 并调用 token 模式。同账户恶意软件的隔离需要独立用户账户 / 服务隔离，超出本工具范围；任何更复杂的本地门禁同样防不住它。
- **启用前提**：调用方必须为本机可信进程。

**Python 侧（`wb_oracle_client.py`）不提供 token 模式**：保持只读，避免签到/旅行调用方误触；直接消费方用命令行子进程边界已经足够清晰。

## 客户端布局变迁（重要）

| 客户端版本 | 顶层 `WorkBuddy.exe` | 真实运行时 | 跑脚本方式 |
|---|---|---|---|
| ≤ 5.11.2 | 就是 Electron 本体 | 同左 | 直接把本目录当 app 传：`WorkBuddy.exe <本目录>` |
| 5.11.3 – 5.12.2 | 是 Electron 本体，但把传入目录当 GUI 启动 | 同左 | `ELECTRON_RUN_AS_NODE=1` + 传 `main.js` |
| **≥ 5.12.3** | **变成启动器**：只打 `activation-log launch ...` 再派生子进程，不接受 `ELECTRON_RUN_AS_NODE` 执行脚本 | `versions/<x.y.z>/WorkBuddy-app.exe` | 用 `WorkBuddy-app.exe` 当解释器 + `ELECTRON_RUN_AS_NODE=1` + 传 `main.js` |

`wb_oracle_client.find_exe()` 已封装上述差异：**先按资源落地筛候选**（目录须有 `resources/app.asar.unpacked`），**再逐个能力探测**（`ELECTRON_RUN_AS_NODE=1 exe -e` 能打出探针标记才是真身）。5.13.1 起升级期会短暂留下 `versions/.5.13.1.stub/`、`versions/.5.12.3.gc-deleting/` 等半安装目录，它们也带一个 `WorkBuddy.exe` 启动器且版本号与正式目录相同——按名字/版本号猜会误选并弹「WorkBuddy 无法启动」GUI 框，能力探测天然免疫。全部候选失败时立即抛 `OracleLayoutError` 并列出逐个原因（不空等超时）；可用 `WB_ORACLE_EXE` 显式钉死真身排障。若误用顶层 `WorkBuddy.exe`，症状是 stdout 只有 activation-log 两行、报「oracle 输出异常」。

## 故障排查

| 现象 | 处理 |
|---|---|
| 输出只有 `activation-log launch ...` | 用了 5.12.3+ 的顶层启动器当解释器；改用 `versions/<x>/WorkBuddy-app.exe`（`find_exe()` 自动处理） |
| 弹「WorkBuddy 无法启动」窗口 / `OracleLayoutError: 探测失败` | 升级期 stub / gc-deleting 半安装目录被当成真身跑了；`find_exe()` 已按资源落地 + 能力探测排除，升级客户端后重新定位即可 |
| `原生绑定不可用` | 没客户端本体当解释器，或缺 `ELECTRON_RUN_AS_NODE=1`；仍失败说明客户端结构变了，见 docs |
| `accessToken 读取失败` | 保护钥换代。跑 `check` 看 `protectorKeyId` 是否变化，按 docs 重校 |
| `accessToken 不是 $wbEncrypted 信封` | 登录态格式又变了，见 docs「背景」节 |
| `读取登录态文件失败（已重试 4 次）` | 客户端从没登录过，或文件正被重写/占用；稍后重试 |
| `未找到 WorkBuddy 客户端` | 客户端未安装或装到非默认位置；确认 `%LOCALAPPDATA%\Programs\WorkBuddy`（macOS 见上） |
| 接口 401 | 登录态过期，重新登录客户端 |
| 每次调用慢 1–2 s | 正常——每次都会起一个 Electron 进程，别做高频轮询 |

## 卸载

```bash
rm -rf ~/.workbuddy/scripts/wb_oracle
```

> 免责声明见[仓库根 README](../README.md)。
