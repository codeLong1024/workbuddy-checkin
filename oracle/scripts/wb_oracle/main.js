/**
 * wb_oracle —— 借 WorkBuddy 客户端自带的 Electron 运行时，在进程内取出 at-rest
 * 登录态，并代发一次已鉴权请求。
 *
 * 凭证安全承诺：token 不落盘、不进日志、不进 argv；在调用方显式门禁
 * （WB_ORACLE_ALLOW_TOKEN=1 + token 子命令）下，可经 stdout 管道一次性输出给
 * 本机可信进程。其余模式（check/request）不输出任何凭证。
 *
 * 用法（必须用客户端的 Electron 本体当解释器，并置 ELECTRON_RUN_AS_NODE=1）：
 *   <运行时> <本目录> check                          诊断：keyId/长度/指纹/profile 等非敏感信息
 *   <运行时> <本目录> request GET  /path             发 GET
 *   <运行时> <本目录> request POST /path '{"a":1}'   发 POST（第 5 个参数为请求体）
 *   <运行时> <本目录> token                          门禁下输出 WBCRED 信封（schema=2），见 README「token 模式」
 * 运行时定位（5.12.3+ 顶层 WorkBuddy.exe 只是启动器，不接受跑脚本）：
 *   Windows  versions/<x.y.z>/WorkBuddy-app.exe；macOS /Applications/.../MacOS/WorkBuddy
 *   推荐直接用同目录 wb_oracle_client.py 的 find_exe()/request()，无需手写路径。
 *
 * 环境变量：WB_API_BASE          基址，默认 https://copilot.tencent.com
 *           WB_ORACLE_ALLOW_TOKEN 仅取字面 "1" 时放行 token 模式（其余任何值都拒绝）
 *
 * stdout 契约：request 模式含一行 `HTTP <status>`，其后为接口原始 body（status 之后全部内容）；
 *             token 模式为单行 `WBCRED <json>`（schema=2，调用方不认识 schema 必须硬失败）；
 *             check 模式为单行 JSON 诊断（不含凭证）。
 * 退出码：0 = 成功（HTTP 非 2xx 也照常打印 body，业务错误看 body 的 code/msg）
 *         3 = 取用凭证、门禁未开启或环境错误，细节在 stderr（调用方据此提示重新登录）
 *         4 = 传输层失败（fetch 抛错：断网/超时），瞬态可重试——调用方不要据此提示重登
 *
 * 登录态文件读取失败会重试 4 次 × 0.8 s：客户端刷新 token 时会整体重写该文件，
 * 撞上写入中途会读到半截 JSON。
 *
 * 存储格式说明见 ../../docs/at-rest-format.md
 */
const crypto = require("crypto");
const fs = require("fs");
const os = require("os");
const path = require("path");

const API_BASE = process.env.WB_API_BASE || "https://copilot.tencent.com";
const AUTH_FILE = path.join(
  process.env.LOCALAPPDATA || path.join(os.homedir(), "AppData", "Local"),
  "CodeBuddyExtension", "Data", "Public", "auth", "workbuddy-desktop.info"
);
const READ_TRIES = 4;      // 读登录态文件的重试次数
const READ_RETRY_MS = 800; // 每次间隔（客户端可能正在重写该文件）

const EXIT_CRED = 3;  // 取凭证/门禁/环境错误 -> 调用方提示重新登录
const EXIT_NET = 4;   // fetch 抛错（断网/超时）-> 瞬态，调用方可安全重试

function die(msg, code) {
  process.stderr.write("[wb_oracle] " + msg + "\n");
  process.exit(code === undefined ? EXIT_CRED : code);
}

/** 同步 sleep（Node 无 sleepSync，靠 Atomics.wait 阻塞）。 */
function sleepSync(ms) {
  Atomics.wait(new Int32Array(new SharedArrayBuffer(4)), 0, 0, ms);
}

/**
 * 读登录态文件。客户端刷新 token 时会整体重写该文件，
 * 撞上写入中途会读到半截 JSON —— 重试若干次再判失败。
 */
function readAuthJson() {
  let last;
  for (let i = 0; i < READ_TRIES; i++) {
    try {
      return JSON.parse(fs.readFileSync(AUTH_FILE, "utf8"));
    } catch (e) {
      last = e;
      if (i < READ_TRIES - 1) sleepSync(READ_RETRY_MS);
    }
  }
  die("读取登录态文件失败（已重试 " + READ_TRIES + " 次）: " + last.message +
      " —— 若从未登录过，请先打开客户端登录一次");
}

/** 长度前缀字符串：uint32BE(len) + utf8 */
function lp(s) {
  const b = Buffer.from(s, "utf8");
  const l = Buffer.alloc(4);
  l.writeUInt32BE(b.length);
  return Buffer.concat([l, b]);
}

/** sym-v1 AAD = "WB-AAD\0" | 0x01 | LP(magic) | LP("sym-v1") | u32(suite) | LP(keyId) | [code] | 0x00 | 0x00 */
function buildAadSymV1(keyId, framing) {
  const file = framing === "file";
  const suite = Buffer.alloc(4);
  suite.writeUInt32BE(1); // SUITE_AES_256_GCM_V1
  return Buffer.concat([
    Buffer.from("WB-AAD\0", "latin1"),
    Buffer.from([1]),
    lp(file ? "WBEF1" : "WBEV1"),
    lp("sym-v1"),
    suite,
    lp(keyId),
    Buffer.from([file ? 1 : 2]),
    Buffer.from([0]), // encodeOptionalUint64(undefined)
    Buffer.from([0]), // final: undefined -> 0
  ]);
}

function keyIdOf(key) {
  return crypto.createHash("sha256").update(key).digest("hex").slice(0, 16);
}

/** 还原 AES-256-GCM 信封：env = {keyId, nonce, authTag, ciphertext}（base64） */
function openEnvelope(env, key, framing) {
  const d = crypto.createDecipheriv("aes-256-gcm", key, Buffer.from(env.nonce, "base64"), { authTagLength: 16 });
  d.setAAD(buildAadSymV1(env.keyId, framing));
  d.setAuthTag(Buffer.from(env.authTag, "base64"));
  return Buffer.concat([d.update(Buffer.from(env.ciphertext, "base64")), d.final()]);
}

function loadCredential() {
  let payload;
  try {
    payload = JSON.parse(process._linkedBinding("electron_browser_workbuddy_storage").loggerGet());
  } catch (e) {
    die("原生绑定不可用（需用 WorkBuddy.exe 运行）: " + e.message);
  }
  const protectorKey = crypto.createHash("sha256").update(payload.atRestSecretKey, "utf8").digest();

  const auth = readAuthJson();
  const wrapper = (auth.auth || {}).accessToken;
  if (!wrapper || wrapper.$wbEncrypted !== 1 || typeof wrapper.envelope !== "string") {
    die("accessToken 不是 $wbEncrypted 信封（登录态格式可能已变）");
  }
  let token;
  try {
    token = openEnvelope(
      JSON.parse(Buffer.from(wrapper.envelope, "base64").toString("utf8")),
      protectorKey, "field"
    ).toString("utf8");
  } catch {
    die("accessToken 读取失败（保护钥不匹配，可能客户端已升级）");
  }
  if (!token) die("accessToken 为空，请重新登录 WorkBuddy 客户端");
  // expiresAt 与客户端写入口径一致（毫秒 epoch）；缺失或非法时为 null，调用方必须视为「不可缓存」
  const expiresAt = typeof (auth.auth || {}).expiresAt === "number" ? auth.auth.expiresAt : null;
  return { token, uid: (auth.account || {}).uid || "", expiresAt,
           protectorKeyId: keyIdOf(protectorKey), profile: detectProfile(process.execPath) };
}

/**
 * profile 探测（全非敏感：仅版本号与本机路径）。
 * cli 包两个落点：版本化布局在 <exeDir>/resources/app.asar.unpacked/cli，
 * 快照/开发布局直接在 exe 同级；命中第一个含 package.json 的为准。
 */
function detectProfile(exePath) {
  const exeDir = path.dirname(exePath);
  const candidates = [
    path.join(exeDir, "resources", "app.asar.unpacked", "cli"),
    exeDir,
  ];
  let cliPkgDir = null, cliVersion = null, deploymentType = null;
  for (const dir of candidates) {
    let pkg;
    try {
      pkg = JSON.parse(fs.readFileSync(path.join(dir, "package.json"), "utf8"));
    } catch { continue; }
    cliPkgDir = dir;
    cliVersion = typeof pkg.version === "string" ? pkg.version : null;
    try {
      deploymentType = JSON.parse(fs.readFileSync(path.join(dir, "product.json"), "utf8")).deploymentType || null;
    } catch { /* 无 product.json 不致命 */ }
    break;
  }
  // appVersion：优先 resources/install-manifest.json，其次 versions/<x.y.z> 目录名
  let appVersion = null;
  try {
    appVersion = JSON.parse(fs.readFileSync(
      path.join(exeDir, "resources", "install-manifest.json"), "utf8")).appVersion || null;
  } catch { /* 回退目录名 */ }
  if (!appVersion) {
    const m = path.basename(exeDir).match(/^(\d+\.\d+\.\d+)/);
    if (m) appVersion = m[1];
  }
  return { appVersion, cliVersion, deploymentType, cliPkgDir, exePath };
}

/** WBCRED 信封（schema=2）。加字段必须递增 schema；调用方对陌生 schema 硬失败。 */
const ENVELOPE_SCHEMA = 2;
function buildEnvelope(cred) {
  return JSON.stringify({
    schema: ENVELOPE_SCHEMA,
    ok: true,
    token: cred.token,
    expiresAt: cred.expiresAt == null ? null : cred.expiresAt,
    uid: cred.uid,
    profile: cred.profile,
  });
}

async function main() {
  const mode = process.argv[2] || "check";

  // token 模式先验门禁再取凭证：未显式声明时不开 Electron、不读登录态，直接拒绝。
  // 门禁即「调用方显式指定」：谁设置环境变量并发起调用，谁负责保管拿到的 token。
  if (mode === "token") {
    if (process.env.WB_ORACLE_ALLOW_TOKEN !== "1") {
      die("token 模式未开启：需 WB_ORACLE_ALLOW_TOKEN=1 且显式调用 token 子命令（仅限本机可信进程，勿持久化该变量）");
    }
    const cred = loadCredential();
    process.stdout.write("WBCRED " + buildEnvelope(cred) + "\n");
    return;
  }

  if (mode !== "check" && mode !== "request") die("未知模式: " + mode);

  const cred = loadCredential();

  if (mode === "check") {
    process.stdout.write(JSON.stringify({
      ok: true,
      protectorKeyId: cred.protectorKeyId,
      tokenLength: cred.token.length,
      tokenFingerprint: crypto.createHash("sha256").update(cred.token).digest("hex").slice(0, 8),
      uidTail: cred.uid.slice(-6),
      profile: cred.profile,
    }) + "\n");
    return;
  }

  if (mode === "request") {
    const method = (process.argv[3] || "GET").toUpperCase();
    const apiPath = process.argv[4] || "";
    if (!apiPath.startsWith("/")) die("path 必须以 / 开头");
    const headers = { Accept: "application/json", Authorization: "Bearer " + cred.token };
    if (cred.uid) headers["X-User-Id"] = cred.uid;
    const bodyArg = process.argv[5];
    if (bodyArg) headers["Content-Type"] = "application/json";
    // fetch 规范禁止 GET/HEAD 带 body，这里静默丢弃，保持旧 urllib 行为不报错
    const sendBody = method === "GET" || method === "HEAD" ? undefined : bodyArg;
    let resp;
    try {
      resp = await fetch(API_BASE + apiPath, { method, headers, body: sendBody });
    } catch (e) {
      // 网络层失败：凭证没问题，重试可能成功 —— 用 4 让调用方别去提示重登
      die("请求失败: " + e.message, EXIT_NET);
    }
    const text = await resp.text();
    process.stdout.write("HTTP " + resp.status + "\n" + text + "\n");
    return;
  }

  die("未知模式: " + mode);
}

// 供离线测试复用纯函数（detectProfile / buildEnvelope）；直接执行时才跑 main
if (require.main === module) {
  main().catch((e) => die(e && e.stack ? e.stack : String(e)));
}
module.exports = { ENVELOPE_SCHEMA, detectProfile, buildEnvelope };
