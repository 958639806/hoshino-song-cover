import { spawn } from "node:child_process";
import { createHash, randomBytes } from "node:crypto";
import { createReadStream } from "node:fs";
import { realpath, stat } from "node:fs/promises";
import { homedir } from "node:os";
import { basename, dirname, isAbsolute, join } from "node:path";
import { isDeepStrictEqual } from "node:util";
import { definePluginEntry } from "openclaw/plugin-sdk/plugin-entry";
import { registerQqCoverOrigins, bindQqCoverPrompt, resolveQqCoverRequester, captureQqCompletionRoute,
  deliverQqCover, deliverQqCoverFailure, replyDeadline, sendQqCoverUpdate,
  rememberQqCoverReceipt, qqCoverPayloadReply, qqCoverToolReply,
  storeQqCoverInvocation, takeQqCoverInvocation } from "./qq-completion.js";
import { coverPrompt, coverReplyRules, prepareCover, offerSpokenChoices, selectCoverSong, holdCoverRange,
  stageRepeatShareReply, submitCoverOnce, songSourceHelp } from "./cover-dialog.js";
import { isDecimalSong, numericSongId, reviewCoverCollection, songSourceSchema } from "./intent-review.js";

const coverHome = join(homedir(), ".local/share/hoshino-cover");
// OpenClaw retires the JS capture on reload. Detached workers and their
// lazy Python imports must start in the persistent installation.
function workerRoot(api) {
  if (api.rootDir && isAbsolute(api.rootDir)) return api.rootDir;
  if (api.source && isAbsolute(api.source)) return dirname(api.source);
  return join(coverHome, "native-plugin", "v1");
}
const mediaRoot = join(homedir(), ".openclaw", "media", "outbound", "song-cover");
const toolName = "hoshino_song_cover";
const description = "按当前点歌人意愿制作普通翻唱，或暂存尚缺歌曲、模式的点歌。mode 仅在点歌人已经选择时填写；新消息只补充歌名、模式、范围或音色时，直接接续。已选择付费用付费工具。普通/付费均只在确实要下单时制作。讨论、问价只需回答。进度用 jobId 或 queueStatus:true，领取才加 collect:true。";
const groupSession = /^agent:main:qqbot:(?:[^:]+:)?group:[^:]+$/i;
const guardKey = Symbol.for("openclaw.qqGroupOwnerGuard");

const parameters = {
  type: "object",
  additionalProperties: false,
  properties: {
    action: {type:"string", enum:["order","replace","new","cancel"], description:"order 接续当前点歌，replace 换歌并保留模式、音色及范围，new 从头开始另一单，cancel 取消待定点歌。"},
    mode: {type:"string", enum:["ordinary","paid"], description:"点歌人实际选择的模式，普通为 ordinary。未知时省略。"},
    listVoices: { type: "boolean", const: true, description: "查看内置音色时只传 listVoices: true" },
    queueStatus: { type: "boolean", const: true, description: "查询本人在当前 QQ 会话的在途任务及最近一次结束的任务，只传 queueStatus:true" },
    jobId: { type: "string", pattern: "^[a-f0-9]{24}$", description: "在原 QQ 会话查询此任务；明确要领取时加 collect:true" },
    collect: { type: "boolean", const: true, description: "用户明确要求领取或重发成品时，与 jobId 一起传" },
    song: { type: "string", minLength: 1, maxLength: 2048, description: "网易云歌曲链接、明确的网易云歌曲 ID，或要在网易云搜索的原歌名" },
    songSource: songSourceSchema,
    artist: { type: "string", minLength: 1, maxLength: 160, description: "点歌人指定的歌手。查歌时与 song 分开传入，选择已展示结果时可单独填写。" },
    choice: { type: "integer", minimum: 1, maximum: 4, description: "点歌人明确从已展示的网易云结果中选第几项，从 1 开始。"},
    lyrics: { type: "string", description: "可选的原文 LRC 附件绝对路径" },
    voice: { type: "string", minLength: 1, maxLength: 2048, description: "指定的 Fish 音色别名、32 位模型 ID 或官方模型链接，省略时使用配置的默认音色" },
    start: { type: "number", minimum: 0, description: "起点，单位秒" },
    seconds: { type: "number", exclusiveMinimum: 0, description: "选段时长，单位秒" },
    full: { type: "boolean", description: "用户要求翻唱整首时选 true" },
    method: { type: "string", enum: ["fish", "freevc"], description: "默认 fish，仅按明确要求选 freevc" },
    backingTrimDb: { type: "number", minimum: -24, maximum: 24, description: "在自动配平的基础上调整伴奏，单位 dB" },
    backingDb: { type: "number", minimum: -24, maximum: 24, description: "用户明确要求固定伴奏增益时使用，单位 dB" }
  }
};

function validateOrderFields(args) {
  const properties = parameters.properties;
  const invalid = Object.entries(args).find(([name, value]) => {
    if (!Object.hasOwn(properties, name)) return true;
    const rule = properties[name];
    if ((rule.type === "integer" ? !Number.isSafeInteger(value) : typeof value !== rule.type) ||
        (rule.enum && !rule.enum.includes(value))) return true;
    if (typeof value === "string") return value.length < rule.minLength || value.length > rule.maxLength;
    if (typeof value !== "number") return false;
    return !Number.isFinite(value) || value < rule.minimum || value > rule.maximum || value <= rule.exclusiveMinimum;
  });
  if (invalid?.[0] === "start") throw new Error("试听起点须为 0 秒或更晚。请只询问合适的起点。");
  if (invalid?.[0] === "seconds") throw new Error("试听时长须大于 0 秒。请只询问合适的时长。");
  if (invalid) throw new Error("翻唱参数无效。请查阅 hoshino_song_cover 的参数说明。普通模式用 ordinary，歌名或歌曲 ID 用 song，试听秒数用数值 seconds。");
}

function workerArguments(args) {
  if (!args.song?.trim()) throw new Error(songSourceHelp);
  let song = args.song;
  if (args.songSource === "title") {
    if (!isDecimalSong(song)) throw new Error("只有纯数字歌名可以指定 songSource=title。");
    song = "https://music.163.com/#/search?s=" + encodeURIComponent(song.trim());
  } else if (args.songSource === "id") {
    song = numericSongId(song);
    if (!song) throw new Error("请提供有效的网易云歌曲 ID。");
  }
  if (args.full && args.seconds != null) throw new Error("请选择整首或选段时长。");
  if (args.backingDb != null && args.backingTrimDb != null) throw new Error("请选择自动配平微调或固定增益。");
  if (args.voice !== undefined) {
    if (typeof args.voice !== "string" || !args.voice.trim() || args.voice.length > 2048 || /[\x00-\x1f\x7f]/.test(args.voice)) {
      throw new Error("请提供 Fish 音色名称、模型 ID 或官方模型链接。");
    }
    if (args.method === "freevc") throw new Error("选择 Fish 音色请使用 Fish 翻唱。");
  }
  const flags = {
    song: "--song", artist: "--artist", lyrics: "--lyrics", start: "--start", seconds: "--seconds",
    method: "--method", voice: "--voice", backingDb: "--backing-db", backingTrimDb: "--backing-trim-db"
  };
  const argv = [];
  for (const [key, flag] of Object.entries(flags)) {
    const value = key === "song" ? song : args[key];
    if (value != null) argv.push(flag + "=" + String(value));
  }
  if (args.full) argv.push("--full");
  return argv;
}

function render(api, args, signal) {
  const pluginRoot = workerRoot(api);
  const argv = [join(pluginRoot, "scripts", "song-cover"), ...workerArguments(args)];
  signal?.throwIfAborted();
  return new Promise((resolve, reject) => {
    // The packaged launcher provides the existing isolated Python environment.
    const child = spawn("/bin/sh", argv, { cwd: pluginRoot, stdio: ["ignore", "pipe", "pipe"], detached: true });
    let stdout = "", stderr = "";
    const abort = () => {
      if (child.pid) {
        try { process.kill(-child.pid, "SIGTERM"); } catch (error) { if (error.code !== "ESRCH") child.kill(); }
      }
    };
    signal?.addEventListener("abort", abort, { once: true });
    if (signal?.aborted) abort();
    child.stdout.setEncoding("utf8").on("data", (chunk) => { stdout = (stdout + chunk).slice(-8192); });
    child.stderr.setEncoding("utf8").on("data", (chunk) => { stderr = (stderr + chunk).slice(-1024); });
    child.on("error", reject);
    child.on("close", (code) => {
      signal?.removeEventListener("abort", abort);
      if (signal?.aborted) return reject(new Error("翻唱已取消。"));
      if (code !== 0) {
        const last = stderr.trim().split(/\r?\n/).at(-1) || "音频处理未完成。";
        return reject(new Error(last));
      }
      const line = stdout.trimEnd().split(/\r?\n/).at(-1);
      if (!line?.startsWith("MEDIA:")) return reject(new Error("翻唱结束但未返回音频路径。"));
      resolve(line.slice(6));
    });
  });
}

// Gateway hooks and the active model can load separate copies of this plugin.
// Only trusted host hooks populate these short-lived, one-use call bindings.
const sharedKey = Symbol.for("openclaw.hoshino-song-cover.group-bindings.v1");
const groupState = process[sharedKey] ??= {calls:new Map()};
const watchers = process[Symbol.for("openclaw.hoshino-song-cover.watchers.v4")] ??= new Map();
const lifetimeMs = 30 * 60 * 1000;
function jobCommand(api, operation, payload) {
  const pluginRoot = workerRoot(api);
  return new Promise((resolve, reject) => {
    const child = spawn(process.env.HOSHINO_COVER_PYTHON || join(coverHome, "venv/bin/python"), [join(pluginRoot, "scripts/cover_job.py"), operation],
      { cwd: pluginRoot, stdio: ["pipe", "pipe", "ignore"], timeout: 12000 });
    let output = "";
    const limit = operation === "list-deliveries" ? 2 * 1024 * 1024 : 16384;
    child.stdout.setEncoding("utf8").on("data", chunk => { output = (output + chunk).slice(-limit); });
    child.once("error", reject);
    child.stdin.on("error", () => {});
    child.stdin.end(JSON.stringify(payload));
    child.once("close", code => {
      let data;
      try { data = JSON.parse(output); } catch { return reject(new Error("翻唱任务服务没有返回有效回执。")); }
      if (code !== 0) {
        const error = new Error(data.error || "翻唱任务服务暂时不可用。");
        return reject(error);
      }
      resolve(data);
    });
  });
}

async function checkedFile(reportedPath, expectedHash) {
  const path = await realpath(reportedPath);
  if (dirname(path) !== await realpath(mediaRoot) || !/^[a-f0-9]{24}\.mp3$/.test(basename(path))) {
    throw new Error("生成的音频位于意外路径。");
  }
  const info = await stat(path);
  if (!info.isFile() || !info.size) throw new Error("生成的音频为空。");
  if (expectedHash !== undefined) {
    const h = createHash("sha256");
    for await (const chunk of createReadStream(path)) h.update(chunk);
    if (h.digest("hex") !== expectedHash) throw new Error("音频与本次翻唱任务的成品校验不一致。");
  }
  return { type: "audio", path, mimeType: "audio/mpeg", sizeBytes: info.size };
}

const progressLabels = {
  queued: "任务已受理，正在分配渲染位置", starting: "已分配空闲渲染位置，正在启动",
  waiting_slot: "渲染位置都在使用，正在排队等空位",
  preparing: "正在准备原曲和歌词", separating: "正在分离原唱与伴奏",
  preparing_backing: "正在截取伴奏选段",
  waiting_model: "正在等待调音资源，资源可用后会自动继续",
  tuning: "正在逐句合成和调音", converting: "正在转换人声", mixing: "正在配平人声与伴奏",
  encoding: "正在导出 MP3", verifying: "正在校验成品", waiting_cache: "正在等同一音源的缓存写入",
};

function progressText(job) {
  const p = job.progress;
  const shared = p?.stage === "waiting_shared";
  const phase = shared ? p.sharedStage : p?.stage;
  const stage = shared ? "相同设置的翻唱已经在制作，本单会复用成品" +
    (progressLabels[phase] ? "，" + progressLabels[phase] : "") :
    progressLabels[phase] || (job.state === "queued" ? progressLabels.queued : "正在处理音频");
  if (phase === "tuning" && Number.isInteger(p.total) && p.total > 0 &&
      Number.isInteger(p.completed) && p.completed >= 0 && p.completed <= p.total) {
    return stage + "，已完成 " + p.completed + "/" + p.total + " 句";
  }
  return stage;
}

function failureText(error) {
  const timing = /([\d.]+) 秒附近的歌词与原唱匹配不足/.exec(error || "");
  if (timing) return timing[1] + " 秒附近的歌词与原唱未能对齐。";
  if (typeof error === "string" && error.length <= 180 && /^[\p{Script=Han}\p{Script=Hiragana}\p{Script=Katakana}\p{N}A-Za-z，。、（）()：:％%+ .\-]+$/u.test(error)) return error;
  return "本次没有生成成品，可在原会话凭任务号查询原因。";
}

function timeLabel(timestamp) {
  return new Intl.DateTimeFormat("zh-CN", { timeZone: "Asia/Shanghai", hourCycle: "h23",
    hour: "2-digit", minute: "2-digit", second: "2-digit" }).format(timestamp);
}

function ordinaryRange(range) {
  if (!range || typeof range.full !== "boolean") return "";
  const hasStart = Number.isFinite(range.start) && range.start >= 0;
  const seconds = value => Math.round(value * 100) / 100;
  if (range.full) {
    return hasStart && range.start > 0 ? `从第 ${seconds(range.start)} 秒唱到结尾` : "整曲";
  }
  const start = hasStart ? (range.start === 0 ? "从开头" : `从第 ${seconds(range.start)} 秒起`) : "";
  const length = range.seconds > 0 && Number.isFinite(range.seconds) ? ` ${seconds(range.seconds)} 秒` : "";
  return start + "试听" + length;
}

function ordinaryResultText(job, {autoDelivery = false} = {}) {
  const range = ordinaryRange(job.range);
  const name = job.fileName?.replace(/\.mp3$/iu, "");
  const caption = name ? `《${name}》普通版` : "普通翻唱";
  const states = {pending: "待发送", sending: "发送中", sent: "已送达", uncertain: "送达待确认", rejected: "QQ 拒收"};
  const parts = job.deliveryParts;
  const lines = [caption + "已完成" + (range ? "（" + range + "）" : "") + "。"];
  if (parts) {
    // A cached delivery can finish while the model is composing its reply.
    // Do not freeze a transient queue state into the completion message.
    const transient = state => state === "pending" || state === "sending";
    const automatic = autoDelivery && !job.collectionDeferred;
    const describe = state => automatic && transient(state) ? "由后台自动发送" : states[state] || "待领取";
    if (automatic && transient(parts.voice) && transient(parts.file)) {
      lines.push("语音和 MP3 文件由后台自动发送。");
    } else {
      const asOf = !automatic && [parts.voice, parts.file].some(transient) ? `截至 ${timeLabel(Date.now())}，` : "";
      lines.push(`${asOf}语音${describe(parts.voice)}，MP3 文件${describe(parts.file)}。`);
    }
  }
  lines.push("任务号 " + job.jobId + "。");
  if (job.collectionDeferred) {
    lines.push("上一轮投递仍在进行，结束后会补发未送达的部分。");
  } else if (!parts || [parts.voice, parts.file].some(v => !v || ["uncertain", "rejected"].includes(v))) {
    lines.push("可在原会话发送“领取翻唱 " + job.jobId + "”。");
  }
  return lines.join("");
}

function queueResponse(queue) {
  const lines = [queue.activeCount ? "你在此会话有 " + queue.activeCount + " 个进行中的翻唱。" :
    "你在此会话当前没有排队或制作中的翻唱。"];
  for (const job of queue.jobs) lines.push(job.jobId + "：" + progressText(job) + "。");
  const latest = queue.latest;
  if (latest?.state === "failed") lines.push("最近结束的任务 " + latest.jobId + " 已失败：" + failureText(latest.error));
  if (latest?.state === "succeeded") lines.push("最近完成的任务 " + latest.jobId + " 已生成成品，可凭任务号领取。");
  return { content: [{ type: "text", text: lines.join("\n") }], details: queue };
}

function progressMarker(p) {
  const phase = p?.stage === "waiting_shared" ? p.sharedStage : p?.stage;
  if (!["separating", "waiting_model", "tuning", "converting", "mixing"].includes(phase)) return;
  const half = phase === "tuning" && p.total > 0 && p.completed >= p.total / 2;
  return [p.stage, phase, half ? 1 : 0].join("/");
}

function watchCompletion(api, route, scope, jobId, initialProgress, ready = false) {
  if (!route) return;
  const key = hashParts(scope, jobId);
  const routeKey = hashParts(route.accountId, route.to, route.replyToId);
  const previous = watchers.get(key);
  if (previous && (previous.receivedAt > route.receivedAt ||
      (previous.routeKey === routeKey && previous.stop))) return;
  previous?.stop?.();
  let timer;
  const current = () => watchers.get(key) === watch;
  const watch = { api, routeKey, receivedAt: route.receivedAt, stop() {
    clearTimeout(timer);
    if (current()) watchers.delete(key);
  } };
  watchers.set(key, watch);
  const deadline = route.receivedAt + 48 * 3600000;
  let delay = ready ? 100 : 4000;
  let nextNotice = Date.now() + 15000, notices = 0;
  const seen = new Set();
  if (initialProgress) seen.add(progressMarker(initialProgress));
  const schedule = () => { timer = setTimeout(check, delay).unref(); };
  async function check() {
    let again = false;
    try {
      if (!current() || Date.now() >= deadline) return;
      const job = await jobCommand(api, "delivery-status", { scope, jobId, routeKey });
      if (!current() || job.jobId !== jobId) return;
      if (job.state === "queued" || job.state === "running") {
        again = true;
        delay = 4000;
        const p = job.progress;
        const marker = progressMarker(p);
        if (Date.now() >= replyDeadline(route) || !marker || seen.has(marker) || notices >= 2 || Date.now() < nextNotice) return;
        await sendQqCoverUpdate(api, route, async () => {
          if (!current()) return;
          const result = await jobCommand(api, "claim-progress", { scope, jobId, routeKey, ...p });
          if (!result.claimed || !current()) return;
          seen.add(marker);
          notices++;
          nextNotice = Date.now() + 35000;
          return timeLabel(Date.now()) + " 的翻唱进度：" + progressText({ state: job.state, progress: result.progress || p }) +
            "。\n查询最新状态：翻唱进度 " + jobId;
        });
        return;
      }
      if (job.state !== "failed" && !(job.state === "succeeded" && /^[a-f0-9]{64}$/.test(job.sha256))) return;
      const parts = job.state === "failed" ? ["failure"] : ["voice", "file"];
      for (const part of parts) {
        if (!current()) break;
        if (Array.isArray(job.deliveryReadyParts) && !job.deliveryReadyParts.includes(part)) continue;
        if (job.deliveryParts?.[part] !== "pending" && (part !== "failure" || job.deliveryParts)) continue;
        const attemptId = randomBytes(16).toString("hex");
        let checked = false, held = false;
        const claim = async () => {
          if (!current()) return false;
          const result = await jobCommand(api, "begin-delivery", { scope, jobId, routeKey, part, attemptId });
          checked = true;
          held = result.claimed === true;
          return held && current();
        };
        const delivery = part === "failure"
          ? await deliverQqCoverFailure(api, route, "翻唱失败：" + failureText(job.error) + "\n任务号 " + jobId, claim)
          : await deliverQqCover(api, route, { path: job.path, sha256: job.sha256, fileName: job.fileName }, claim, part);
        if (!checked && delivery.state === "rejected") await claim();
        if (held) {
          const outcome = delivery.state === "claimable" || (delivery.state === "rejected" && delivery.retryable)
            ? "retry" : delivery.state;
          await jobCommand(api, "finish-delivery", { scope, jobId, part, attemptId, outcome,
            ...(delivery.messageId ? { messageId: delivery.messageId } : {}) });
          api.logger?.info?.("[song-cover] QQ " + part + " delivery " + outcome + " for " + jobId);
        } else if (delivery.state === "claimable" && !checked) {
          again = true;
        }
      }
      if (again) delay = Math.min(60000, Math.max(4000, delay * 2));
    } catch { again = current() && Date.now() < deadline; }
    finally {
      if (current() && again && Date.now() < deadline) schedule();
      else if (current()) watch.stop();
    }
  }
  schedule();
}

function registerDeliveryRecovery(api) {
  let timer;
  let generation = 0;
  api.registerService?.({
    id: "song-cover-qq-delivery",
    start() {
      const active = ++generation;
      const poll = async () => {
        try {
          const { deliveries } = await jobCommand(api, "list-deliveries", {});
          if (active === generation) {
            for (const { scope, jobId, route } of deliveries) watchCompletion(api, route, scope, jobId);
          }
        } catch {
          api.logger?.warn?.("[song-cover] QQ delivery recovery temporarily unavailable");
        } finally {
          if (active === generation) timer = setTimeout(poll, 30000).unref();
        }
      };
      timer = setTimeout(poll, 1000).unref();
    },
    stop() {
      generation++;
      clearTimeout(timer);
      for (const watch of watchers.values()) {
        if (watch.api === api) watch.stop();
      }
    },
  });
}

function hashParts(...parts) {
  return createHash("sha256").update(JSON.stringify(parts)).digest("hex");
}

function qqTrigger(ctx) {
  const r = ctx.requester;
  const triggers = [r?.trigger,ctx.trigger].filter(t=>t != null);
  if (triggers.some(t=>t !== "user")) return;
  if (triggers.length || (r?.channel==="qqbot" && r.accountId && r.senderId && r.sourceMessageId)) return "user";
}

function registerGroupHooks(api) {
  const isCoverCall = name => /^(?:mcp__openclaw__|openclaw__|openclaw_direct__)?hoshino_song_cover$/u.test(name);
  api.on("before_prompt_build", (event,ctx) => {
    if (ctx.requester?.channel === "qqbot" || ctx.channel === "qqbot" || ctx.messageProvider === "qqbot" ||
        ctx.channelId === "qqbot" || groupSession.test(ctx.sessionKey)) {
      let shareReply;
      const musicReviewEnabled = api.config?.plugins?.entries?.["hoshino-music-review"]?.enabled === true;
      const requester = bindQqCoverPrompt(event,ctx, actor => { shareReply = stageRepeatShareReply({...ctx, requester:actor}, musicReviewEnabled); });
      const rules = coverReplyRules(musicReviewEnabled);
      const prependSystemContext = shareReply ? `当前 QQ 消息只分享了刚刚翻唱的同一首歌曲。直接回复「${shareReply}」。\n${rules}` : rules;
      return {prependSystemContext, appendContext:coverPrompt(requester ? {...ctx, requester} : ctx)};
    }
  });
  api.on("before_tool_call",(event,ctx) => {
    const reply=qqCoverToolReply(event,ctx);
    if (!isCoverCall(event.toolName)) return reply;
    const group = groupSession.test(ctx.sessionKey);
    if (!group && ctx.requester?.channel !== "qqbot" && ctx.channelId !== "qqbot") return;
    const id = event.toolCallId || ctx.toolCallId;
    const runId = ctx.runId || event.runId;
    const requester = resolveQqCoverRequester(ctx,runId);
    const guard = globalThis[guardKey] || process[guardKey];
    if (!id || !runId || !ctx.sessionKey || !requester?.senderId || !requester.accountId ||
        requester.channel !== "qqbot" || !requester.sourceMessageId || qqTrigger({...ctx,requester}) !== "user" ||
        (group && (!guard?.active || !guard.registerReadContext || !guard.registerGeneratedAsset))) {
      return {block:true,blockReason:"此次 QQ 翻唱缺少可信点歌人或会话。"};
    }
    if (event.params?.lyrics != null && !requester.readAssets?.includes(event.params.lyrics)) {
      return {block:true,blockReason:"请在点歌消息中上传对应的 LRC 歌词附件。"};
    }
    const snapshot = {sessionKey:ctx.sessionKey,sessionId:ctx.sessionId,runId,requester:{...structuredClone(requester),trigger:"user"}};
    guard?.registerReadContext?.(snapshot);
    storeQqCoverInvocation(groupState.calls,id,{snapshot,args:structuredClone(event.params),at:Date.now()});
  });
  api.on("after_tool_call",(event,ctx) => {
    if (isCoverCall(event.toolName)) groupState.calls.delete(event.toolCallId || ctx.toolCallId);
  });
  api.on("reply_payload_sending",qqCoverPayloadReply);
}

export default definePluginEntry({
  id: "hoshino-song-cover",
  name: "星野翻唱",
  description: "用指定的 Fish 音色演唱，省略时使用配置的默认音色，跟随原曲咬字力度和编曲自动混音，返回 MP3。",
  register(api) {
    registerQqCoverOrigins(api);
    registerDeliveryRecovery(api);
    registerGroupHooks(api);
    api.registerTool(toolContext => {
      if (toolContext.agentId !== "main" || toolContext.sandboxed === true) return null;
      return {
        name: toolName, label: "生成翻唱", description, parameters,
        async execute(id, args, signal) {
          const qqCall = groupState.calls.has(id);
          const binding = takeQqCoverInvocation(groupState.calls,id,toolContext);
          if ((qqCall || groupSession.test(toolContext.sessionKey) || toolContext.messageChannel === "qqbot" || toolContext.deliveryContext?.channel === "qqbot") &&
              (!binding || Date.now() - binding.at >= lifetimeMs || !isDeepStrictEqual(args,binding.args))) {
            throw new Error("QQ 翻唱调用未绑定到本次请求。");
          }
          if (Object.hasOwn(args,"audio")) {
            return {content:[{type:"text",text:songSourceHelp}],details:{state:"missing"}};
          }
          validateOrderFields(args);
          if (args.listVoices !== undefined) {
            if (args.listVoices !== true || Object.keys(args).length !== 1) throw new Error("查看翻唱音色时只传 listVoices: true。");
            const catalog = await jobCommand(api, "list-voices", {});
            if (!catalog.voices.length) return { content: [{ type: "text", text: "当前未配置音色目录。点歌时可以提供有权使用的 Fish 模型链接或 32 位模型 ID。" }] };
            const choices = catalog.voices.map(v => v.name + (v.id === catalog.defaultId ? "（默认）" : "")).join("、");
            return { content: [{ type: "text", text: "当前可选的 Fish 音色有" + choices + "。点歌时可指定其中一个名称，也可提供其他可用 Fish 音色的官方模型链接或 32 位模型 ID。" }] };
          }
          let attachment;
          if (args.collect !== undefined && (!args.jobId || args.collect !== true)) throw new Error("领取时请提供任务号。");
          if (binding) {
            signal?.throwIfAborted();
            const { snapshot } = binding;
            const { requester } = snapshot;
            const scope = hashParts(requester.sourceSessionKey || snapshot.sessionKey,
              requester.accountId || toolContext.agentAccountId || "default", requester.senderId);
            let job;
            let routeBound = false;
            const route = captureQqCompletionRoute(toolContext, snapshot);
            if (!route && (!args.jobId && !args.queueStatus || args.collect)) throw new Error("未取得当前点歌消息的 QQ 回传地址。");
            if (route) {
              snapshot.receivedAt = route.receivedAt;
              snapshot.rawSourceId = route.replyToId;
            }
            if (args.queueStatus !== undefined) {
              if (args.queueStatus !== true || Object.keys(args).length !== 1) throw new Error("查询队列时只传 queueStatus:true。");
              return queueResponse(await jobCommand(api, "queue-status", { scope }));
            }
            if (args.jobId !== undefined) {
              if (!/^[a-f0-9]{24}$/.test(args.jobId) || Object.keys(args).some(k => k !== "jobId" && k !== "collect")) throw new Error("查询翻唱时请只传任务号和可选的领取标志。");
              if (args.collect) {
                const refused = await reviewCoverCollection(api, snapshot, args.jobId, "ordinary", signal);
                signal?.throwIfAborted();
                toolContext.assertInvocationCurrent?.();
                if (refused) {
                  rememberQqCoverReceipt(route, refused);
                  return {content:[{type:"text",text:refused.text}], details:{state:refused.kind}};
                }
              }
              job = await jobCommand(api, "status", { scope, jobId: args.jobId,
                ...(args.collect ? {route, collect:true} : {}) });
              routeBound = job.deliveryRouteBound === true;
              if (job.jobId !== args.jobId) throw new Error("任务回执与领取号码不一致。");
              if (job.state === "not_found") {
                return { content: [{ type: "text", text: "在你当前的 QQ 会话查不到翻唱任务 " + job.jobId +
                  "。请在原来点歌的会话核对任务号。" }], details: { jobId: job.jobId, state: "not_found" } };
              }
            } else {
              const prepared = await prepareCover(api,snapshot,args,"ordinary",
                {signal,assertCurrent:()=>toolContext.assertInvocationCurrent?.()});
              if (prepared.kind !== "order") {
                rememberQqCoverReceipt(route,prepared);
                return {content:[{type:"text",text:prepared.text}],details:{state:prepared.kind}};
              }
              args = prepared.args;
              if (prepared.lookupOnly) {
                const found = await jobCommand(api, "lookup-song", {title:args.song, artist:args.artist, spokenCandidates:true});
                signal?.throwIfAborted();
                toolContext.assertInvocationCurrent?.();
                const {text,songIds} = offerSpokenChoices(snapshot,prepared,found.matches);
                rememberQqCoverReceipt(route,{kind:"needs_song",text,songIds});
                return {content:[{type:"text",text}],details:{state:"needs_song", ...(songIds ? {songIds} : {})}};
              }
              const requestKey = hashParts(scope, route.replyToId);
              function checkCurrent() {
                signal?.throwIfAborted();
                toolContext.assertInvocationCurrent?.();
              }
              job = await submitCoverOnce(api, snapshot, prepared, {
                assertCurrent:checkCurrent,
                signal,
                submit:payload => jobCommand(api, "submit", payload),
                async plan() {
                  let order = prepared.recording ? {...args, song:prepared.recording.id} : args;
                  let selected;
                  const song = args.song.trim();
                  if (args.songSource === "title" || (!numericSongId(song) &&
                      !/^(?:[a-z][\w+.-]*:\/\/|[a-z]:[/\\]|[/\\])/iu.test(song))) {
                    const found = await jobCommand(api, "lookup-song", {title:song,
                      ...(args.artist ? {artist:args.artist} : {}),
                      ...(prepared.spokenSong ? {spokenCandidates:true} : {})});
                    checkCurrent();
                    selected = selectCoverSong(snapshot, prepared, found);
                    if (!selected.id) return {reply:selected};
                    order = {...args, song:selected.id};
                    delete order.artist;
                    delete order.songSource;
                  }
                  const range = holdCoverRange(snapshot, prepared, selected ?? prepared.recording);
                  if (range) return {reply:range};
                  return {payload:{scope, requestKey, argv:workerArguments(order), route}};
                },
              });
              if (["needs_song","needs_range","needs_continuation","submission_pending","unverified_intent"].includes(job.state)) {
                const {text, songIds} = job;
                rememberQqCoverReceipt(route,{kind:job.state,text,songIds});
                return {content:[{type:"text",text}],details:{state:job.state, ...(songIds ? {songIds} : {})}};
              }
              routeBound = job.deliveryRouteBound === true;
              if (job.state === "queued" || job.state === "running") {
                // Cached previews normally finish within this short grace period.
                await new Promise(resolve => setTimeout(resolve, 1200));
                job = await jobCommand(api, "status", { scope, jobId: job.jobId });
              }
            }
            if (job.state === "failed") {
              const delivery = job.deliveryParts?.failure;
              if ((!args.jobId || args.collect) && (delivery || job.collectionDeferred)) {
                if (routeBound && delivery === "pending") watchCompletion(api, route, scope, job.jobId, undefined, true);
                const pending = delivery === "pending" || delivery === "sending" || job.collectionDeferred;
                const next = pending ? "处理结果会由后台发到这里。" : "可用任务号查询处理结果。";
                const text = "翻唱失败，任务号 " + job.jobId + "。" + next;
                rememberQqCoverReceipt(route, {kind:"failed", text});
                return { content: [{ type: "text", text }],
                  details: { jobId: job.jobId, state: "failed", deliveryParts: job.deliveryParts } };
              }
              const message = failureText(job.error);
              const text = "任务 " + job.jobId + " 翻唱失败：" + message;
              if (!args.jobId) rememberQqCoverReceipt(route, {kind:"failed", text});
              return { content: [{ type: "text", text }],
                details: { jobId: job.jobId, state: "failed", error: message } };
            }
            if (job.state === "queued" || job.state === "running") {
              if (routeBound) watchCompletion(api, route, scope, job.jobId, args.jobId ? job.progress : undefined);
              if (!route) api.logger?.warn?.("[song-cover] No verified QQ delivery route for " + job.jobId);
              const cue = routeBound ? "完成后会把语音和 MP3 文件发到这里。" :
                args.jobId && !args.collect ? "" : "本条消息没有绑定自动回传，请在原会话凭任务号领取。";
              const range = ordinaryRange(job.range);
              const text = timeLabel(Date.now()) + " 的翻唱进度：" + (range ? range + "，" : "") + progressText(job) +
                "。任务号 " + job.jobId + "。" + cue + "可在原会话说“翻唱进度 " + job.jobId + "”查询。";
              if (!args.jobId) rememberQqCoverReceipt(route, {kind:"started", text});
              return { content: [{ type: "text", text: text + "请回复本次进度和任务号并结束本轮。" }], details: { async: true, status: "started", jobId: job.jobId,
                state: job.state, progress: job.progress, range: job.range } };
            }
            if (job.state !== "succeeded" || !/^[a-f0-9]{64}$/.test(job.sha256)) throw new Error("翻唱任务尚无可核对的成品。");
            const parts = job.deliveryParts;
            if (routeBound && (!args.jobId || args.collect) && Object.values(parts || {}).includes("pending")) {
              watchCompletion(api, route, scope, job.jobId, undefined, true);
            }
            const text = ordinaryResultText(job, {autoDelivery:routeBound && (!args.jobId || args.collect)});
            if (!args.jobId) rememberQqCoverReceipt(route, {kind:"succeeded", text});
            return { content: [{ type: "text", text }],
              details: { jobId: job.jobId, state: job.state, deliveryParts: parts, range: job.range,
                ...(job.collectionDeferred ? {collectionDeferred:true} : {}) } };
          } else {
            if (args.queueStatus !== undefined) throw new Error("请在点歌的 QQ 会话中查询队列。");
            if (args.jobId !== undefined) throw new Error("请在点歌的 QQ 会话中领取翻唱。");
            attachment = await checkedFile(await render(api, args, signal));
          }
          const path = attachment.path;
          return {
            content: [{ type: "text", text: "MP3 已就绪。请在最终回复独立一行原样输出以下附件指令，不使用 Markdown 链接或代码块。\nMEDIA:" + path }],
            details: { media: { outbound: true, attachments: [attachment] } }
          };
        }
      };
    }, {name: toolName});
  }
});
