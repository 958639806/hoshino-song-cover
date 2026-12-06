import { createHash } from "node:crypto";
import { lstat, open, realpath } from "node:fs/promises";
import { homedir } from "node:os";
import { basename, dirname, join } from "node:path";

const minute = 60_000;
const receiptLifetime = 60 * minute;
const mediaRoot = join(homedir(), ".openclaw", "media", "outbound", "song-cover");
const originKey = Symbol.for("openclaw.hoshino-song-cover.qq-origins.v1");
const origins = process[originKey] ??= new Map();
const groupManager = Symbol.for("openclaw.qqControlledMediaJobs.v1");
const guardKey = Symbol.for("openclaw.qqGroupOwnerGuard");
const keyFor = (account, message) => JSON.stringify([account, message]);
const isId = value => typeof value === "string" && value.length > 0 && value.length <= 1024 && !/[\s\x00-\x1f]/u.test(value);
const hexId = /^(?:[a-f0-9]{32}|[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12})$/i;
const sameId = (a, b) => a === b || (hexId.test(a) && hexId.test(b) && a.toLowerCase() === b.toLowerCase());
const recentReceipt = timestamp => Number.isSafeInteger(timestamp) && Date.now() >= timestamp && Date.now() - timestamp < receiptLifetime;
// Leave a small transit margin on the platform's 60-minute C2C / 5-minute group reply limits.
export function replyDeadline(route) {
  return route.receivedAt + (route.to.startsWith("qqbot:group:") ? 5 : 60) * minute - 5_000;
}
const canReply = route => Date.now() < replyDeadline(route);
function sameTarget(a, b) {
  if (a === b) return true;
  if (typeof a !== "string" || typeof b !== "string") return false;
  // The requester hook may carry currentChannelId (peer only), while the
  // channel ingress supplies a typed destination. Never change the send route.
  const [, scope, peer] = b.split(":");
  if (!a.includes(":")) return sameId(a, peer);
  const typed = /^(?:qqbot:)?(group|c2c|direct|dm|user):([a-z0-9_-]+)$/i.exec(a);
  if (!typed) return false;
  return (typed[1].toLowerCase() === "group" ? "group" : "c2c") === scope && sameId(typed[2], peer);
}

function validRoute(r) {
  if (!r || !Number.isSafeInteger(r.receivedAt) || r.receivedAt <= 0 || r.receivedAt > Date.now() ||
      ![r.sessionKey, r.accountId, r.senderId, r.replyToId].every(isId)) return false;
  const match = /^qqbot:(group|c2c):([a-zA-Z0-9_-]{6,80})$/.exec(r.to);
  if (!match) return false;
  const [, scope, peer] = match;
  if (scope === "group") {
    const group = /^agent:main:qqbot:(?:[^:]+:)?group:([^:]+)$/i.exec(r.sessionKey);
    return !!group && sameId(group[1], peer);
  }
  if (!hexId.test(peer) || !sameId(r.senderId, peer)) return false;
  const direct = /^agent:main:qqbot:(?:[^:]+:)?(?:direct|c2c):([^:]+)$/i.exec(r.sessionKey);
  return r.sessionKey === "agent:main:main" || (!!direct && sameId(direct[1], peer));
}

async function bindDelivery(api, route) {
  const adapter = await api.runtime.channel.outbound.loadAdapter("qqbot");
  return adapter?.bindSongCoverDelivery?.(route);
}

export async function sendQqCoverUpdate(api, route, claimText) {
  if (!validRoute(route) || !canReply(route) || !isId(route.runId) || !isId(route.sourceMessageId) ||
      typeof claimText !== "function") return false;
  const transport = await bindDelivery(api, route);
  if (!transport?.current() || !canReply(route)) return false;
  const text = await claimText();
  if (typeof text !== "string" || !text || !canReply(route) || !transport.current()) return false;
  const result = await transport.sendText(text, true);
  return isId(result?.id);
}

// QQ receipts and model invocations are separate hooks on OpenClaw 2026.12.3.
// The host's channel-user:v1 admission key authenticates the exact original
// message across prompt projections and queued runs. Never select by recency.
const bridge=process[Symbol.for("openclaw.hoshino-song-cover.qq-source-turns.v2")] ??= {
  admissions:new Map(), runs:new Map(), assets:new Map(),
};
function remember(map,key,value) {
  map.delete(key);
  if (map.size>=2048) map.delete(map.keys().next().value);
  map.set(key,value);
}
function rememberRun(runKey, receiptKey) {
  const prior=bridge.runs.get(runKey);
  remember(bridge.runs,runKey,prior!==undefined && prior!==receiptKey ? null : receiptKey);
}
function verifiedOrigin(key) {
  const origin=origins.get(key);
  return origin && !origin.conflict && recentReceipt(origin.receivedAt) ? origin : undefined;
}
function promptActor(ctx,origin) {
  return origin && (!ctx.senderId || sameId(ctx.senderId,origin.senderId)) &&
    (!ctx.accountId || ctx.accountId===origin.accountId) && ctx.sessionKey===origin.sessionKey &&
    [ctx.channel,ctx.messageProvider].every(c=>!c || c==="qqbot") &&
    (!ctx.trigger || ctx.trigger==="user");
}
export function bindQqCoverPrompt(event,ctx) {
  if (!isId(ctx.runId) || !isId(ctx.sessionKey) || typeof event.currentUserMessageId!=="string") return;
  const receiptKey=bridge.admissions.get(event.currentUserMessageId), origin=verifiedOrigin(receiptKey);
  if (!promptActor(ctx,origin)) return;
  const runKey=keyFor(ctx.sessionKey,ctx.runId);
  rememberRun(runKey,receiptKey);
  if (bridge.runs.get(runKey)!==receiptKey) return;
  return {channel:"qqbot",trigger:"user",accountId:origin.accountId,senderId:origin.senderId,sourceMessageId:origin.replyToId};
}
export function resolveQqCoverRequester(ctx,runId) {
  const r=ctx.requester;
  if (!r || r.channel!=="qqbot" || !isId(r.accountId) || !isId(r.senderId) ||
      !isId(runId) || !isId(ctx.sessionKey) || [ctx.trigger,r.trigger].some(t=>t!=null && t!=="user")) return;
  const bound=bridge.runs.get(keyFor(ctx.sessionKey,runId));
  if (bound===null) return;
  const origin=verifiedOrigin(bound);
  if (bound!==undefined && (!origin || origin.sessionKey!==ctx.sessionKey || origin.accountId!==r.accountId ||
      !sameId(origin.senderId,r.senderId))) return;
  if (r.sourceMessageId && !origin) return r;
  if (!origin) return;
  if (r.sourceMessageId && r.sourceMessageId!==origin.replyToId) {
    // Both host proofs are present. Only the channel's own group registry can
    // establish that a host alias identifies the very same platform message.
    const manager=globalThis[groupManager] || process[groupManager];
    const snapshot={sessionKey:ctx.sessionKey,runId,requester:{...r,trigger:"user"}};
    if (!origin.to.startsWith("qqbot:group:") || !manager?.scoped?.(snapshot)) return;
    try {
      const proof=manager.originFor(snapshot.requester,snapshot);
      if (proof?.rawSourceId!==origin.replyToId || proof.accountId!==origin.accountId ||
          proof.sessionKey!==origin.sessionKey || proof.target!==origin.to) return;
    } catch { return; }
  }
  const actual=bridge.assets.get(bound) ?? [];
  return {...r,trigger:"user",sourceMessageId:r.sourceMessageId || origin.replyToId,
    readAssets:Array.isArray(r.readAssets) ? r.readAssets.filter(path=>actual.includes(path)) : actual};
}
function indexAdmission(record,key,event) {
  const digest=createHash("sha256").update(JSON.stringify(["qqbot",record.accountId.toLowerCase(),record.to,record.replyToId])).digest("hex");
  remember(bridge.admissions,"channel-user:v1:"+digest,key);
  if (!bridge.assets.has(key)) remember(bridge.assets,key,(event.media ?? []).map(m=>m.path).filter(p=>typeof p==="string"));
  if (isId(event.runId)) rememberRun(keyFor(record.sessionKey,event.runId),key);
}

export function registerQqCoverOrigins(api) {
  api.on("message_received", (e, ctx) => {
    if (ctx.channelId !== "qqbot" || !recentReceipt(e.timestamp)) return;
    const record = {
      accountId: ctx.accountId, senderId: e.senderId, sessionKey: ctx.sessionKey,
      to: ctx.conversationId, replyToId: e.messageId, receivedAt: e.timestamp,
    };
    if (!validRoute(record) || e.metadata?.originatingTo !== record.to ||
        (e.sessionKey && e.sessionKey !== record.sessionKey)) return;
    const key = keyFor(record.accountId, record.replyToId);
    const prior = origins.get(key);
    if (prior) {
      if (prior.to !== record.to || prior.senderId !== record.senderId || prior.sessionKey !== record.sessionKey) {
        prior.conflict = true;
      }
      if (!prior.conflict) indexAdmission(prior,key,e);
      return;
    }
    // Keep only bounded ingress metadata, before it is bound to a particular job.
    for (const [k, value] of origins) {
      if (!recentReceipt(value.receivedAt) || origins.size >= 2048) origins.delete(k);
      else break;
    }
    origins.set(key, record);
    indexAdmission(record,key,e);
  });
}

export function captureQqCompletionRoute(toolContext, snapshot) {
  const r = snapshot?.requester;
  if (!r || r.trigger !== "user" || r.channel !== "qqbot" || !isId(r.senderId) ||
      !isId(r.accountId) || !isId(r.sourceMessageId) || !isId(snapshot.runId) ||
      toolContext?.sessionKey !== snapshot.sessionKey || (toolContext.runId && toolContext.runId!==snapshot.runId)) return null;
  if ((toolContext.requesterSenderId && !sameId(toolContext.requesterSenderId, r.senderId)) ||
      (toolContext.agentAccountId && toolContext.agentAccountId !== r.accountId)) return null;
  let origin = origins.get(keyFor(r.accountId, r.sourceMessageId));
  if (origin?.conflict) return null;
  if (/:qqbot:(?:[^:]+:)?group:/i.test(snapshot.sessionKey)) {
    const manager = globalThis[groupManager] || process[groupManager];
    // The QQ adapter can supply a canonical raw reply ID even when this
    // invocation holds a host alias. Its durable registry verifies the actor.
    if (manager?.scoped?.(snapshot)) {
      try {
        const verified = manager.originFor(r, snapshot);
        origin = { accountId: verified.accountId, senderId: r.senderId, sessionKey: verified.sessionKey,
          to: verified.target, replyToId: verified.rawSourceId, receivedAt: verified.receivedAt };
      } catch { return null; }
    }
  }
  if (!validRoute(origin) || !recentReceipt(origin.receivedAt) || origin.accountId !== r.accountId || origin.sessionKey !== snapshot.sessionKey ||
      !sameId(origin.senderId, r.senderId) || (r.target && !sameTarget(r.target, origin.to))) return null;
  const delivery = toolContext.deliveryContext;
  if ((delivery?.channel && delivery.channel !== "qqbot") ||
      (delivery?.accountId && delivery.accountId !== r.accountId) ||
      (delivery?.to && !sameTarget(delivery.to, origin.to))) return null;
  return Object.freeze({ ...origin, senderId: r.senderId, runId: snapshot.runId, sourceMessageId: r.sourceMessageId });
}

async function checkArtifact(artifact) {
  if (!artifact || !/^[0-9a-f]{64}$/.test(artifact.sha256) || typeof artifact.path !== "string" ||
      !/^[0-9a-f]{24}\.mp3$/.test(basename(artifact.path)) || dirname(artifact.path) !== mediaRoot) return false;
  if (await realpath(artifact.path) !== artifact.path || await realpath(mediaRoot) !== mediaRoot) return false;
  const handle = await open(artifact.path, "r");
  try {
    const before = await handle.stat();
    if (!before.isFile() || before.size === 0) return false;
    const hash = createHash("sha256");
    for await (const chunk of handle.createReadStream({ autoClose: false })) hash.update(chunk);
    const after = await lstat(artifact.path);
    return hash.digest("hex") === artifact.sha256 && after.isFile() && after.dev === before.dev &&
      after.ino === before.ino && after.size === before.size && after.mtimeMs === before.mtimeMs;
  } finally { await handle.close(); }
}

function authorizedGroupArtifact(route, path) {
  if (!route.to.startsWith("qqbot:group:")) return true;
  const guard = globalThis[guardKey] || process[guardKey];
  if (!guard?.active || typeof guard.registerGeneratedAsset !== "function") return false;
  const snapshot = { sessionKey: route.sessionKey, runId: route.runId, requester: {
    trigger: "user", channel: "qqbot", senderId: route.senderId, senderIsOwner: false,
    accountId: route.accountId, sourceMessageId: route.sourceMessageId,
  } };
  return !!guard.registerGeneratedAsset(snapshot, path);
}

const claimable = () => ({ state: "claimable" });
const uncertain = () => ({ state: "uncertain" });
function classifiedError(error, uploadOnly = false) {
  if (error?.code === "COVER_TRANSPORT_RETIRED" && error.sendState === "not-sent") return claimable();
  // A missing message ACK, a platform moderation receipt, or a 5xx can mean
  // accepted. In particular a failed ACK-body read can carry HTTP 200.
  const status = error?.httpStatus;
  const code = error?.bizCode;
  if (error?.sendState !== "uncertain" && error?.name !== "AbortError" &&
      ![304023, 304024].includes(code) &&
      error?.name === "ApiError" && Number.isInteger(status) && status >= 400 && status < 500 && status !== 408) {
    return { state: "rejected", reason: Number.isSafeInteger(code) ? "QQ " + code : "HTTP " + status,
      retryable: status === 429 };
  }
  // Upload uses srv_send_msg:false. No visible message has been submitted.
  return uploadOnly ? claimable() : uncertain();
}

async function postTerminal(route, send) {
  async function post(useReply) {
    try {
      const receipt = await send(useReply);
      return isId(receipt?.id) ? { state: "sent", messageId: receipt.id } : uncertain();
    } catch (error) {
      const result = classifiedError(error);
      // Only a definite rejection of this specific passive reply permits the
      // one fallback. Do not retry general rate limits or a missing ACK.
      if (useReply && result.state === "rejected" && [40034005, 40034128].includes(error.bizCode)) {
        return post(false);
      }
      return result;
    }
  }
  return post(canReply(route));
}

async function terminalTransport(api, route, claimAuthorization) {
  if (!validRoute(route) || !isId(route.runId) || !isId(route.sourceMessageId) ||
      typeof claimAuthorization !== "function") return null;
  return bindDelivery(api, route);
}

async function preparePart(api, transport, artifact, part) {
  try {
    return await transport.prepareMedia(artifact, part);
  } catch (error) {
    if (part !== "voice" || error?.name !== "ApiError" || ![400, 413, 415, 422].includes(error.httpStatus)) throw error;
    const tts = api.runtime.tts ?? api.runtime.channel.runtimeContexts?.get?.("tts");
    const encoded = await tts?.audioFileToSilkBase64?.(artifact.path);
    if (typeof encoded !== "string" || !encoded) throw error;
    // Some runtime versions return the unchanged MP3 for native formats.
    const buffer = Buffer.from(encoded, "base64");
    const offset = buffer[0] === 2 ? 1 : 0;
    if (buffer.toString("ascii", offset, offset + 9) !== "#!SILK_V3") throw error;
    return transport.prepareMedia(artifact, part, buffer);
  }
}

export async function deliverQqCover(api, route, artifact, claimAuthorization, part) {
  try {
    if (part !== "voice" && part !== "file") throw new TypeError("Unsupported QQ cover delivery part");
    if (part === "file" && (typeof artifact?.fileName !== "string" ||
        !/^[^\\/:*?"<>|\x00-\x1f\x7f]+\.mp3$/iu.test(artifact.fileName))) {
      return { state: "rejected", reason: "Invalid MP3 display name", retryable: false };
    }
    const transport = await terminalTransport(api, route, claimAuthorization);
    if (!transport?.current() ||
        !await checkArtifact(artifact) || !authorizedGroupArtifact(route, artifact.path)) return claimable();
    let send;
    try {
      send = await preparePart(api, transport, artifact, part);
    } catch (error) {
      return classifiedError(error, true);
    }
    if (typeof send !== "function" || !transport.current() || (await claimAuthorization()) !== true) return claimable();
    return await postTerminal(route, send);
  } catch {
    // postTerminal owns the only visible POST and classifies its own errors.
    return claimable();
  }
}

export async function deliverQqCoverFailure(api, route, text, claimAuthorization) {
  try {
    if (typeof text !== "string" || !text || text.length > 1024) return claimable();
    const transport = await terminalTransport(api, route, claimAuthorization);
    if (!transport?.current() || (await claimAuthorization()) !== true) return claimable();
    return await postTerminal(route, reply => transport.sendText(text, reply));
  } catch {
    return claimable();
  }
}
