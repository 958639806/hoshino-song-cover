import { createHash } from "node:crypto";
import { lstat, open, realpath } from "node:fs/promises";
import { homedir } from "node:os";
import { basename, dirname, join } from "node:path";
import { isDeepStrictEqual } from "node:util";

const minute = 60_000;
const receiptLifetime = 60 * minute;
const mediaRoot = join(homedir(), ".openclaw", "media", "outbound", "song-cover");
const originKey = Symbol.for("openclaw.hoshino-song-cover.qq-origins.v1");
const origins = process[originKey] ??= new Map();
const utteranceReader = Symbol.for("openclaw.hoshino-song-cover.qq-utterance.v1");
const groupManager = Symbol.for("openclaw.qqControlledMediaJobs.v1");
const guardKey = Symbol.for("openclaw.qqGroupOwnerGuard");
const keyFor = (account, message) => JSON.stringify([account, message]);
const isId = value => typeof value === "string" && value.length > 0 && value.length <= 1024 && !/[\s\x00-\x1f]/u.test(value);
const hexId = /^(?:[a-f0-9]{32}|[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12})$/i;
export const sameId = (a, b) => a === b || (typeof a === "string" && typeof b === "string" &&
  hexId.test(a) && hexId.test(b) && a.toLowerCase() === b.toLowerCase());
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
  return directSession(r.sessionKey,r);
}

function directSession(sessionKey, origin) {
  if (sessionKey === "agent:main:main") return true;
  const direct = /^agent:main:qqbot:(?:([^:]+):)?(?:direct|c2c):([^:]+)$/iu.exec(sessionKey);
  return !!direct && (!direct[1] || direct[1] === origin.accountId) && sameId(direct[2], origin.senderId);
}

function sameSession(sessionKey, origin) {
  if (sessionKey === origin.sessionKey) return true;
  return origin.to.startsWith("qqbot:c2c:") && directSession(sessionKey,origin) && directSession(origin.sessionKey,origin);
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
const directRuns=process[Symbol.for("openclaw.hoshino-song-cover.qq-direct-runs.v1")] ??= new Map();
const coverReceipts=process[Symbol.for("openclaw.hoshino-song-cover.qq-reply-receipts.v1")] ??= new Map();
const groupCoverPrompts=process[Symbol.for("openclaw.hoshino-song-cover.qq-group-prompt-receipts.v1")] ??= new Map();
// Only tiny markers for observers waiting for the original QQ input. Do not
// retain the observer or the host's context in this map.
const pendingCommits = bridge.pendingCommits ??= new Map();
const directRunKey=(account,sender,runId)=>JSON.stringify([account,sender.toLowerCase(),runId]);
function remember(map,key,value) {
  map.delete(key);
  if (map.size>=2048) map.delete(map.keys().next().value);
  map.set(key,value);
}
function rememberRun(runKey, receiptKey, map=bridge.runs, proof) {
  const prior=map.get(runKey);
  const priorKey=typeof prior==="object" && prior ? prior.receiptKey : prior;
  if (priorKey !== undefined && priorKey !== receiptKey) {
    // Invalidate the original direct-message alias as well as this run.
    seal(prior, false);
    remember(map, runKey, null);
    return;
  }
  if (prior && typeof prior === "object" && Object.hasOwn(prior,"receiptable")) return;
  remember(map,runKey,proof ?? prior ?? receiptKey);
}
function verifiedOrigin(key) {
  const origin=origins.get(key);
  return origin && !origin.conflict && recentReceipt(origin.receivedAt) ? origin : undefined;
}
function promptActor(ctx,origin) {
  return origin && (!ctx.senderId || sameId(ctx.senderId,origin.senderId)) &&
    (!ctx.accountId || ctx.accountId===origin.accountId) && sameSession(ctx.sessionKey,origin) &&
    [ctx.channel,ctx.messageProvider].every(c=>!c || c==="qqbot") &&
    (!ctx.trigger || ctx.trigger==="user");
}
export function bindQqCoverPrompt(event,ctx,onBound) {
  if (!isId(ctx.runId) || !isId(ctx.sessionKey)) return;
  function bind(id, rawMessageId, current) {
    const receiptKey=bridge.admissions.get(id), origin=verifiedOrigin(receiptKey);
    if (!promptActor(ctx,origin) || (rawMessageId && rawMessageId!==origin.replyToId)) return;
    const runKey=keyFor(ctx.sessionKey,ctx.runId);
    const proof=current && {receiptKey,sessionId:ctx.sessionId,current};
    rememberRun(runKey,receiptKey,bridge.runs,proof);
    const binding = bridge.runs.get(runKey);
    if (binding === null || (typeof binding === "object" && Object.hasOwn(binding,"receiptable"))) return;
    if (origin.to.startsWith("qqbot:c2c:")) {
      rememberRun(directRunKey(origin.accountId,origin.senderId,ctx.runId),receiptKey,directRuns,proof);
      if (rawMessageId) rememberRun(directRunKey(origin.accountId,origin.senderId,rawMessageId),receiptKey,directRuns,proof);
    }
    const requester = {channel:"qqbot",trigger:"user",accountId:origin.accountId,senderId:origin.senderId,
      sourceMessageId:origin.replyToId,sourceSessionKey:origin.sessionKey,sourceSessionId:ctx.sessionId};
    onBound?.(requester);
    return requester;
  }
  if (!ctx.siteObserveQQCoverCommit) return bind(event.currentUserMessageId);
  // The embedded harness can build the prompt before the transcript append.
  // This host observer is scoped to the original recorder of this run.
  let committed;
  const key = keyFor(ctx.sessionKey, ctx.runId);
  const pending = {sessionId:ctx.sessionId};
  remember(pendingCommits, key, pending);
  ctx.siteObserveQQCoverCommit((id,rawMessageId,current) => {
    if (pendingCommits.get(key) !== pending || typeof current !== "function") return;
    pendingCommits.delete(key);
    committed = bind(id,rawMessageId,current);
  });
  return committed;
}
export function resolveQqCoverRequester(ctx,runId) {
  const r=ctx.requester;
  if (!r || r.channel!=="qqbot" || !isId(r.accountId) || !isId(r.senderId) ||
      !isId(runId) || !isId(ctx.sessionKey) || [ctx.trigger,r.trigger].some(t=>t!=null && t!=="user")) return;
  const exact=bridge.runs.get(keyFor(ctx.sessionKey,runId));
  const binding=exact===undefined ? directRuns.get(directRunKey(r.accountId,r.senderId,runId)) : exact;
  if (binding===null) return;
  if (typeof binding==="object" && (!binding.current() || (ctx.sessionId && ctx.sessionId!==binding.sessionId))) return;
  const bound=typeof binding==="object" ? binding.receiptKey : binding;
  const origin=verifiedOrigin(bound);
  if (bound!==undefined && (!origin || !sameSession(ctx.sessionKey,origin) || origin.accountId!==r.accountId ||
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
  return {...r,trigger:"user",sourceMessageId:r.sourceMessageId || origin.replyToId,sourceSessionKey:origin.sessionKey,
    sourceSessionId:typeof binding === "object" ? binding.sessionId : ctx.sessionId,
    readAssets:Array.isArray(r.readAssets) ? r.readAssets.filter(path=>actual.includes(path)) : actual};
}

export function hasUnavailableQqVoiceTranscript({requester,rawSourceId,sessionKey}) {
  return Boolean(coverOrigin({requester,rawSourceId,sessionKey})?.voiceTranscriptUnavailable);
}

function coverOrigin({requester,rawSourceId,sessionKey,previousOf}) {
  if (requester?.channel !== "qqbot" || !rawSourceId) return;
  if (previousOf) {
    const parent = coverOrigin({requester,rawSourceId:previousOf,sessionKey});
    if (parent?.mergedHistoryIncomplete) return;
    const previous = mergedCoverSources(parent).find(source => source.replyToId === rawSourceId);
    if (!previous) return;
    const received = origins.get(keyFor(requester.accountId,rawSourceId));
    if (!received) return previous;
    if (!received.conflict && received.to === previous.to && sameSession(received.sessionKey,previous) &&
        sameId(received.senderId,previous.senderId) && received.receivedAt === previous.receivedAt &&
        isDeepStrictEqual(received.utterance,previous.utterance)) return previous;
    return;
  }
  const origin = verifiedOrigin(keyFor(requester.accountId,rawSourceId));
  if (origin && sameSession(sessionKey,origin) && sameId(requester.senderId,origin.senderId)) return origin;
}

function mergedCoverSources(origin) {
  return origin?.previous ? [...(origin.earlier ?? []), origin.previous] : [];
}

export function readQqCoverMergedLeadIn(snapshot) {
  const parentId = snapshot.previousOf ?? snapshot.rawSourceId;
  const parent = coverOrigin({...snapshot, rawSourceId:parentId, previousOf:undefined});
  if (!parent || parent.mergedHistoryIncomplete) return null;
  const sources = mergedCoverSources(parent);
  if (!sources.length) return [];
  const boundary = snapshot.previousOf ? sources.findIndex(source => source.replyToId === snapshot.rawSourceId) : sources.length;
  if (boundary < 0) return null;
  const leadIn = [];
  for (const source of sources.slice(0,boundary)) {
    const input = {...snapshot, rawSourceId:source.replyToId, previousOf:parentId, receivedAt:source.receivedAt};
    const utterance = readQqCoverUtterance(input);
    if (!utterance) return null;
    leadIn.push([input,utterance]);
  }
  return leadIn;
}

export function qqCoverDraftIdentity(snapshot) {
  const origin = coverOrigin(snapshot);
  if (!origin) return;
  // A private QQ admission can use either host session alias. Group drafts
  // stay in the verified group session, and a host session reset starts fresh.
  const conversation = origin.to.startsWith("qqbot:c2c:") ? origin.to.toLowerCase() : origin.sessionKey;
  const generation = snapshot.requester.sourceSessionId ?? snapshot.sessionId ?? null;
  return JSON.stringify([conversation, origin.accountId, origin.senderId.toLowerCase(), generation]);
}

export function readQqCoverUtterance(snapshot) {
  const origin = coverOrigin(snapshot);
  if (origin && !origin.voiceTranscriptUnavailable) return origin.utterance;
}

function qqOriginsBetween(earlier, before, includeOrigin) {
  const inputs = [];
  if (!earlier || before === earlier) return inputs;
  let pastEarlier = false;
  let pastBefore = false;
  for (const origin of origins.values()) {
    if (origin === earlier) {
      pastEarlier = true;
    } else if (origin === before) {
      pastBefore = true;
    } else if (includeOrigin(origin) &&
        origin.accountId === earlier.accountId && origin.to === earlier.to &&
        sameSession(earlier.sessionKey, origin) &&
        recentReceipt(origin.receivedAt) && (origin.receivedAt > earlier.receivedAt ||
          (pastEarlier && origin.receivedAt === earlier.receivedAt)) &&
        (!before || origin.receivedAt < before.receivedAt ||
          (!pastBefore && origin.receivedAt === before.receivedAt))) {
      inputs.push(origin);
    }
  }
  return inputs.sort((left,right) => left.receivedAt - right.receivedAt);
}

export function newerQqCoverInputs(snapshot, beforeSourceId) {
  const earlier = coverOrigin(snapshot);
  const before = beforeSourceId && coverOrigin({...snapshot,rawSourceId:beforeSourceId,previousOf:undefined});
  if (!earlier || (beforeSourceId && !before)) return [];
  const direct = qqOriginsBetween(earlier, before, origin => sameId(origin.senderId, earlier.senderId) &&
    (origin.utterance || origin.textUnavailable));
  const known = new Set(direct.map(origin => origin.replyToId));
  const linkedInputs = new Map();
  const parents = before ? [...direct,before] : direct;
  for (const parent of parents) {
    for (const previous of mergedCoverSources(parent)) {
      if (previous.replyToId === earlier.replyToId || before?.replyToId === previous.replyToId ||
          previous.receivedAt < earlier.receivedAt || !sameId(parent.senderId,earlier.senderId)) continue;
      const scoped = {...snapshot, rawSourceId:previous.replyToId, previousOf:parent.replyToId,
        receivedAt:previous.receivedAt};
      if (parent.earlier || !known.has(previous.replyToId) || !coverOrigin(scoped)) {
        linkedInputs.set(previous.replyToId,scoped);
      }
    }
  }
  const inputs = [];
  for (const parent of parents) {
    for (const previous of mergedCoverSources(parent)) {
      const linked = linkedInputs.get(previous.replyToId);
      if (linked?.previousOf === parent.replyToId) inputs.push(linked);
    }
    if (parent !== before && !linkedInputs.has(parent.replyToId)) inputs.push({...snapshot, rawSourceId:parent.replyToId,
      receivedAt:parent.receivedAt, previousOf:undefined});
  }
  return inputs.sort((left,right) => left.receivedAt - right.receivedAt);
}

export function readQqCoverGroupContext(snapshot, earlierId) {
  const current = coverOrigin(snapshot);
  if (!current?.to.startsWith("qqbot:group:")) return {};
  const earlier = coverOrigin({...snapshot, rawSourceId:earlierId});
  if (!earlier || earlier.receivedAt > current.receivedAt) return {};
  const groupReplyContext = qqOriginsBetween(earlier, current, origin => !origin.conflict &&
    origin.utterance?.kind === "text" && !sameId(origin.senderId, current.senderId))
    .slice(-4).map(origin => origin.utterance.text.slice(0, 512));
  const context = groupReplyContext.length ? {groupReplyContext} : {};
  if (!current.quotedSourceId) return context;
  const key = keyFor(current.accountId, current.quotedSourceId);
  const quoted = verifiedOrigin(key);
  if (quoted?.to === current.to && quoted.sessionKey === current.sessionKey && quoted.receivedAt <= current.receivedAt) {
    if (sameId(quoted.senderId, current.senderId)) return context;
    if (quoted.utterance?.kind !== "text") return {...context, groupReplyUnresolved:true};
    return {...context, groupReplyTarget:quoted.utterance.text.slice(0, 512)};
  }
  const prompt = groupCoverPrompts.get(key);
  if (prompt?.sourceId === earlierId && prompt.to === current.to && prompt.sessionKey === current.sessionKey &&
      sameId(prompt.senderId, current.senderId) && prompt.at <= current.receivedAt && recentReceipt(prompt.at)) return context;
  return {...context, groupReplyUnresolved:true};
}

function recentQqCoverPeers(current, earliest = 0) {
  return [...origins.values()].filter(origin =>
    origin.accountId === current.accountId && origin.to === current.to &&
    sameSession(current.sessionKey,origin) && origin.receivedAt >= earliest);
}

export function previousQqCoverText(snapshot, {matchReply = false} = {}) {
  const current = coverOrigin(snapshot);
  if (!current || current.mergedHistoryIncomplete) return;
  const peers = recentQqCoverPeers(current);
  if (peers.at(-1) !== current) return;
  const preceding = peers.at(-2);
  const linked = current.previous;
  // The connector knows the order inside its merge even when QQ reports
  // identical timestamps. An incompatible independently captured event vetoes
  // the link instead of letting us select a different historical song.
  if (linked && preceding && preceding.replyToId !== linked.replyToId &&
      preceding.receivedAt > linked.receivedAt) return;
  if (linked && !coverOrigin({...snapshot, rawSourceId:linked.replyToId, previousOf:current.replyToId})) return;
  const earlier = linked ?? preceding;
  if (earlier?.utterance?.kind !== "text" || earlier.conflict || earlier.voiceTranscriptUnavailable ||
      earlier.receivedAt < current.receivedAt - 90_000 || earlier.receivedAt > current.receivedAt ||
      (matchReply && current.quotedSourceId && current.quotedSourceId !== earlier.replyToId) ||
      !sameId(earlier.senderId,current.senderId)) return;
  return {...snapshot, rawSourceId:earlier.replyToId, receivedAt:earlier.receivedAt,
    ...(earlier === linked ? {previousOf:current.replyToId} : {})};
}

export function hasUnreadableVoiceAfter(snapshot) {
  const earlier = coverOrigin(snapshot);
  if (!earlier) return false;
  let pastEarlier = false;
  for (const origin of origins.values()) {
    if (origin === earlier) {
      pastEarlier = true;
    } else if (origin.voiceTranscriptUnavailable && !origin.conflict &&
        origin.accountId === earlier.accountId && origin.to === earlier.to &&
        sameId(origin.senderId, earlier.senderId) && sameSession(earlier.sessionKey, origin) &&
        (origin.receivedAt > earlier.receivedAt ||
          (pastEarlier && origin.receivedAt === earlier.receivedAt))) {
      return true;
    }
  }
  return false;
}

function coverUtterance(accepted) {
  if (!["text", "voice"].includes(accepted?.kind) || !validUtteranceText(accepted.text)) return;
  const {kind, text, source, alternateText} = accepted;
  if (source === undefined && alternateText === undefined) return Object.freeze({kind, text});
  if (kind !== "voice" || !["asr", "stt", "local-whisper"].includes(source)) return;
  if (alternateText === undefined) return Object.freeze({kind, text, source});
  if (source === "asr" && validUtteranceText(alternateText)) {
    return Object.freeze({kind, text, source, alternateText});
  }
}

function validUtteranceText(text) {
  return typeof text === "string" && text.length <= 2048 && Boolean(text.trim());
}

function unavailableVoiceTranscript(event, sourceId, accepted, utterance) {
  const facts = event.media ?? event.originalMedia;
  if (!Array.isArray(facts)) return false;
  const media = facts.filter(item => item?.messageId === sourceId);
  if (media?.length !== 1) return false;
  const [audio] = media;
  if (typeof audio.contentType !== "string" || !audio.contentType.startsWith("audio/")) return false;
  if (audio.nativeVoice === true) return !utterance;
  if (audio.transcribed === true || accepted) return false;
  // For QQ voice-only input the hook falls back to the rendered QQ envelope
  // because RawBody and BodyForCommands are empty. Require exact media provenance.
  if (typeof event.content !== "string") return false;
  const envelope = /^\[qqbot(?: [^\]\r\n]*)?\] (?:(?:\(sender\)|[^\[\]\r\n]+): )?([^\r\n]+)$/u.exec(event.content.trim());
  return Boolean(envelope && /^\[Voice message(?: \((?:\d+s|\d+:\d{2})\))?\] \[Voice message - transcription (?:unavailable|failed)\]$/u.test(envelope[1]));
}

function unavailableText(event, sourceId, accepted) {
  if (accepted?.kind === "text") return true;
  if (accepted || typeof event.content !== "string" || !event.content.trim()) return false;
  const facts = event.media ?? event.originalMedia;
  const hasCurrentMedia = Array.isArray(facts) && facts.some(item => item?.messageId === sourceId);
  // Rendered content cannot authorize any action. A nonempty non-media input
  // still tells us that the verified sender may have withdrawn pending work.
  return !hasCurrentMedia || event.content.length > 2048;
}

function indexAdmission(record,key,event) {
  const digest=createHash("sha256").update(JSON.stringify(["qqbot",record.accountId.toLowerCase(),record.to,record.replyToId])).digest("hex");
  remember(bridge.admissions,"channel-user:v1:"+digest,key);
  if (!bridge.assets.has(key)) remember(bridge.assets,key,(event.media ?? [])
    .filter(m=>(m.messageId == null || m.messageId === record.replyToId) &&
      !(record.utterance?.kind === "voice" && m.contentType?.startsWith("audio/")))
    .map(m=>m.path).filter(p=>typeof p==="string"));
  if (isId(event.runId)) rememberRun(keyFor(record.sessionKey,event.runId),key);
}

// A host callback may close over the entire projected conversation.
// Keep it only while the originating run can still submit tools. A late
// outbound acknowledgement may use the sealed receipt, never start a job.
const inactiveProof = () => false;
function seal(proof, completed) {
  if (!proof || typeof proof !== "object" || Object.hasOwn(proof, "receiptable")) return;
  let valid = false;
  try { valid = completed && proof.current() === true; } catch { /* deny */ }
  proof.current = inactiveProof;
  proof.receiptable = valid;
}
function canAttribute(proof) {
  if (Object.hasOwn(proof, "receiptable")) return proof.receiptable === true;
  try { return proof.current() === true; } catch { return false; }
}

function endCoverTurn(event, ctx) {
  if (event.runId && ctx.runId && event.runId !== ctx.runId) return;
  if (event.sessionKey && ctx.sessionKey && event.sessionKey !== ctx.sessionKey) return;
  const runId = ctx.runId || event.runId, sessionKey = ctx.sessionKey || event.sessionKey;
  if (!isId(runId) || !isId(sessionKey)) return;
  const key = keyFor(sessionKey, runId);
  const pending = pendingCommits.get(key);
  if (pending && ![ctx.sessionId,event.sessionId].some(id => id && pending.sessionId && id !== pending.sessionId)) {
    pendingCommits.delete(key);
  }
  const proof = bridge.runs.get(key);
  if (!proof || typeof proof !== "object") return;
  if ([ctx.sessionId,event.sessionId].some(id => id && proof.sessionId && id !== proof.sessionId)) return;
  seal(proof, event.success === true);
}

// Runs cancelled before agent_end still lose their callbacks when the
// authenticated source expires. Use the existing recovery poll, not one
// timer per message, which itself could keep the turn's async context alive.
export function sweepQqCoverProofs() {
  for (const map of [bridge.runs, directRuns]) {
    for (const proof of map.values()) {
      if (proof && typeof proof === "object" && !Object.hasOwn(proof, "receiptable") &&
          !verifiedOrigin(proof.receiptKey)) seal(proof, false);
    }
  }
}

export function registerQqCoverOrigins(api) {
  api.on("agent_end", endCoverTurn);
  api.on("run_stopped", (event,ctx) => {
    // A cancellation can bypass agent_end. Only close explicitly named runs.
    if (!Array.isArray(event.runIds)) return;
    const sessions = Array.isArray(event.sessions) && event.sessions.length ? event.sessions : [ctx];
    for (const session of sessions) {
      if (!isId(session?.sessionKey)) continue;
      for (const runId of event.runIds) {
        if (isId(runId)) endCoverTurn({success:false, runId}, session);
      }
    }
  });
  api.on("message_sent", (event, ctx) => {
    if (ctx.channelId !== "qqbot" || event.success !== true || !isId(ctx.accountId) || !isId(event.messageId)) return;
    const sessionKey = event.sessionKey || ctx.sessionKey, runId = event.runId || ctx.runId;
    if (!isId(sessionKey) || !isId(runId)) return;
    const proof = bridge.runs.get(keyFor(sessionKey, runId));
    if (typeof proof === "object" && proof && !canAttribute(proof)) return;
    const origin = verifiedOrigin(typeof proof === "object" && proof ? proof.receiptKey : proof);
    if (!origin?.to.startsWith("qqbot:group:") || origin.sessionKey !== sessionKey ||
        origin.accountId !== ctx.accountId || !sameTarget(event.to, origin.to)) return;
    const receipt = currentCoverReceipt(origin.accountId, sessionKey, runId);
    if (!receipt || receipt.route.replyToId !== origin.replyToId || receipt.text !== event.content ||
        !["missing", "needs_song", "needs_range"].includes(receipt.kind)) return;
    remember(groupCoverPrompts, keyFor(origin.accountId, event.messageId),
      {to:origin.to, sessionKey, senderId:origin.senderId, sourceId:origin.replyToId, at:origin.receivedAt});
  });
  api.on("message_received", (e, ctx) => {
    if (ctx.channelId !== "qqbot" || !recentReceipt(e.timestamp)) return;
    const record = {
      accountId: ctx.accountId, senderId: e.senderId, sessionKey: ctx.sessionKey,
      to: ctx.conversationId, replyToId: e.messageId, receivedAt: e.timestamp,
    };
    if (!validRoute(record) || e.metadata?.originatingTo !== record.to ||
        (e.sessionKey && e.sessionKey !== record.sessionKey)) return;
    const reply = e.metadata.replyToIdFull ?? e.metadata.replyToId;
    if (isId(reply) && reply !== record.replyToId) record.quotedSourceId = reply;
    const accepted = process[utteranceReader]?.(e, ctx);
    record.utterance = coverUtterance(accepted);
    if (record.utterance?.kind === "text" && record.to.startsWith("qqbot:c2c:")) {
      const previous = accepted.previous;
      const earlier = accepted.earlier;
      if (accepted.mergedHistoryIncomplete === true || (earlier !== undefined &&
          (!Array.isArray(earlier) || earlier.length < 1 || earlier.length > 3))) {
        record.mergedHistoryIncomplete = true;
      } else if (previous || earlier) {
        const sources = [...(earlier ?? []),previous];
        const seen = new Set([record.replyToId]);
        let last = record.receivedAt - 90_000;
        const valid = sources.every(source => {
          if (!isId(source?.messageId) || seen.has(source.messageId) || !Number.isFinite(source.timestamp) ||
              source.timestamp < last || source.timestamp > record.receivedAt ||
              !validUtteranceText(source.text) || source.text !== source.text.trim()) return false;
          seen.add(source.messageId);
          last = source.timestamp;
          return true;
        });
        if (valid) {
          const merged = sources.map(source => ({...record, replyToId:source.messageId, receivedAt:source.timestamp,
            utterance:Object.freeze({kind:"text",text:source.text})}));
          record.previous = merged.pop();
          if (merged.length) record.earlier = merged;
        } else if (earlier) record.mergedHistoryIncomplete = true;
      }
    }
    record.voiceTranscriptUnavailable = unavailableVoiceTranscript(e, e.messageId, accepted, record.utterance);
    record.textUnavailable = !record.utterance && !record.voiceTranscriptUnavailable &&
      unavailableText(e, e.messageId, accepted);
    const key = keyFor(record.accountId, record.replyToId);
    const prior = origins.get(key);
    if (prior) {
      if (prior.to !== record.to || !sameId(prior.senderId,record.senderId) || !sameSession(record.sessionKey,prior)) {
        prior.conflict = true;
      }
      if (prior.utterance && record.utterance && !isDeepStrictEqual(prior.utterance, record.utterance)) {
        prior.conflict = true;
      }
      if ((prior.voiceTranscriptUnavailable && record.utterance) ||
          (record.voiceTranscriptUnavailable && prior.utterance)) prior.conflict = true;
      if (prior.quotedSourceId && record.quotedSourceId && prior.quotedSourceId !== record.quotedSourceId) prior.conflict = true;
      if (prior.previous && record.previous && !isDeepStrictEqual(prior.previous,record.previous)) prior.conflict = true;
      if (prior.utterance && record.utterance && (prior.earlier || record.earlier ||
          prior.mergedHistoryIncomplete || record.mergedHistoryIncomplete) &&
          (!isDeepStrictEqual(prior.earlier,record.earlier) ||
            prior.mergedHistoryIncomplete !== record.mergedHistoryIncomplete)) prior.conflict = true;
      if (prior.mergedHistoryIncomplete || record.mergedHistoryIncomplete) prior.mergedHistoryIncomplete = true;
      prior.utterance ??= record.utterance;
      prior.quotedSourceId ??= record.quotedSourceId;
      prior.previous ??= record.previous;
      prior.earlier ??= record.earlier;
      prior.voiceTranscriptUnavailable ||= record.voiceTranscriptUnavailable;
      prior.textUnavailable = !prior.utterance && (prior.textUnavailable || record.textUnavailable);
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

export function matchesQqCoverInvocation(toolContext, snapshot) {
  const r = snapshot?.requester;
  if (!r || r.trigger !== "user" || r.channel !== "qqbot" || !isId(r.senderId) ||
      !isId(r.accountId) || !isId(r.sourceMessageId) || !isId(snapshot.runId) || !toolContext?.sessionKey) return false;
  if ((toolContext.requesterSenderId && !sameId(toolContext.requesterSenderId, r.senderId)) ||
      (toolContext.agentAccountId && toolContext.agentAccountId !== r.accountId) ||
      (snapshot.sessionId && toolContext.sessionId && toolContext.sessionId!==snapshot.sessionId)) return false;
  const executionRun = toolContext.runId;
  if (toolContext.sessionKey===snapshot.sessionKey && (!executionRun || executionRun===snapshot.runId)) return true;
  const origin = verifiedOrigin(keyFor(r.accountId,r.sourceMessageId));
  if (!origin?.to.startsWith("qqbot:c2c:") || !sameSession(snapshot.sessionKey,origin) ||
      !sameSession(toolContext.sessionKey,origin) || r.sourceSessionKey!==origin.sessionKey ||
      toolContext.agentAccountId!==origin.accountId || !sameId(toolContext.requesterSenderId,origin.senderId) ||
      !isId(executionRun)) return false;
  const proof=directRuns.get(directRunKey(r.accountId,r.senderId,executionRun));
  return !!proof && proof.receiptKey===keyFor(r.accountId,r.sourceMessageId) && proof.current();
}

export function storeQqCoverInvocation(calls, id, value) {
  const prior=calls.get(id);
  if (prior===null) return;
  calls.delete(id);
  if (calls.size>=1024) calls.delete(calls.keys().next().value);
  const first=prior?.snapshot, second=value.snapshot;
  const a=first?.requester, b=second.requester;
  const consistent=!first || (a.sourceMessageId===b.sourceMessageId &&
    a.accountId===b.accountId && sameId(a.senderId,b.senderId) &&
    (first.sessionKey===second.sessionKey && first.runId===second.runId ||
      matchesQqCoverInvocation({sessionKey:second.sessionKey,sessionId:second.sessionId,runId:second.runId,
        agentAccountId:b.accountId,requesterSenderId:b.senderId},first)));
  calls.set(id,consistent ? value : null);
}

export function takeQqCoverInvocation(calls, id, toolContext) {
  const value=calls.get(id);
  if (!value || !matchesQqCoverInvocation(toolContext,value.snapshot)) return;
  calls.delete(id);
  return value;
}

export function captureQqCompletionRoute(toolContext, snapshot) {
  if (!matchesQqCoverInvocation(toolContext,snapshot)) return null;
  const r = snapshot.requester;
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
  if (!validRoute(origin) || !recentReceipt(origin.receivedAt) || origin.accountId !== r.accountId ||
      (origin.sessionKey !== snapshot.sessionKey &&
        (r.sourceSessionKey !== origin.sessionKey || !sameSession(snapshot.sessionKey,origin))) ||
      !sameId(origin.senderId, r.senderId) || (r.target && !sameTarget(r.target, origin.to))) return null;
  const delivery = toolContext.deliveryContext;
  if ((delivery?.channel && delivery.channel !== "qqbot") ||
      (delivery?.accountId && delivery.accountId !== r.accountId) ||
      (delivery?.to && !sameTarget(delivery.to, origin.to))) return null;
  const {accountId, sessionKey, to, replyToId, receivedAt} = origin;
  return Object.freeze({accountId, sessionKey, to, replyToId, receivedAt,
    senderId:r.senderId, runId:snapshot.runId, sourceMessageId:r.sourceMessageId});
}

export function rememberQqCoverReceipt(route, result) {
  const candidateList = result.kind === "needs_song" && result.songIds?.length > 0;
  const missingOptions = result.kind === "missing" && result.pendingFields === true;
  if ((candidateList || missingOptions ||
       ["cancelled","collection_cancelled","submission_pending","unverified_intent","unsupported_version","needs_range","needs_continuation","superseded_draft","multiple_songs","started","failed","succeeded"].includes(result.kind)) && validRoute(route) &&
      isId(route.runId) && isId(route.sourceMessageId)) {
    remember(coverReceipts,keyFor(route.accountId,route.runId),
      {route,kind:result.kind,text:result.text,at:Date.now()});
  }
}

export function rememberQqCoverShareReply(snapshot, orderedSourceId, text) {
  const origin = coverOrigin(snapshot);
  if (!origin?.to.startsWith("qqbot:c2c:") || origin.quotedSourceId || origin.previous ||
      origin.mergedHistoryIncomplete || !isId(snapshot.runId)) return false;
  const peers = recentQqCoverPeers(origin,origin.receivedAt - 90_000);
  const previous = peers.at(-2);
  if (peers.at(-1) !== origin || (previous && (previous.replyToId !== orderedSourceId || previous.conflict))) return false;
  const route = {...origin, sourceMessageId:origin.replyToId, runId:snapshot.runId};
  const key = keyFor(route.accountId,route.runId);
  if (!coverReceipts.has(key)) remember(coverReceipts,key,{route,kind:"share_only",text,at:Date.now()});
  return true;
}

function currentCoverReceipt(accountId, sessionKey, runId) {
  if (!isId(accountId) || !isId(sessionKey) || !isId(runId)) return;
  const key=keyFor(accountId,runId);
  const reply=coverReceipts.get(key);
  if (!reply) return;
  if (Date.now()-reply.at>2*minute) {
    coverReceipts.delete(key);
    return;
  }
  const {route}=reply;
  const receiptKey = keyFor(accountId,route.replyToId);
  if (reply.kind === "share_only") {
    const exact = bridge.runs.get(keyFor(sessionKey,runId));
    const binding = exact === undefined ? directRuns.get(directRunKey(accountId,route.senderId,runId)) : exact;
    if (binding !== receiptKey && (binding?.receiptKey !== receiptKey || !canAttribute(binding))) return;
  }
  const origin=verifiedOrigin(receiptKey);
  if (origin && sameSession(sessionKey,origin) && origin.to===route.to &&
      sameId(origin.senderId,route.senderId)) return reply;
}

export function qqCoverToolReply(event,ctx) {
  const tool=event.toolName.replace(/^(?:mcp__openclaw__|openclaw__|openclaw_direct__)/u,"");
  const coverTool=tool==="hoshino_song_cover";
  const args=event.params;
  if (!coverTool && (tool!=="message" || args?.action!=="send" || args.final!==true)) return;
  const runId=ctx.runId || event.runId;
  const reply=currentCoverReceipt(ctx.requester?.accountId,ctx.sessionKey,runId);
  if (!reply) return;
  const r=resolveQqCoverRequester(ctx,runId), {route,text}=reply;
  if (!r || !sameId(r.senderId,route.senderId) || r.sourceMessageId!==route.sourceMessageId) return;
  if (coverTool) {
    if (reply.kind!=="share_only" &&
        (args?.action!=="cancel" || !["cancelled","submission_pending"].includes(reply.kind))) {
      coverReceipts.delete(keyFor(route.accountId,runId));
    }
    return;
  }
  // The message tool is a separate outbound lane. Only rewrite plain text
  // explicitly intended as a final reply in this same QQ conversation.
  if (typeof args.message!=="string" || !args.message.trim() || args.dryRun===true ||
      (args.channel!=null && args.channel!=="qqbot") ||
      (args.accountId!=null && args.accountId!==route.accountId) ||
      [args.target,args.to].some(target=>target!=null && !sameTarget(target,route.to)) ||
      (args.replyTo!=null && args.replyTo!==route.replyToId) ||
      Object.keys(args).some(key=>!["action","channel","accountId","target","to","message","replyTo","final","dryRun","silent","bestEffort"].includes(key))) return;
  return {params:{...args,message:text}};
}

export function qqCoverPayloadReply(event,ctx) {
  const {kind,payload}=event;
  if (!["block","final"].includes(kind) || (event.channel || ctx.channelId)!=="qqbot" ||
      (ctx.channelId && ctx.channelId!=="qqbot") ||
      (event.sessionKey && ctx.sessionKey && event.sessionKey!==ctx.sessionKey) ||
      (event.runId && ctx.runId && event.runId!==ctx.runId) ||
      typeof payload?.text!=="string" || !payload.text.trim()) return;
  const reply=currentCoverReceipt(ctx.accountId,event.sessionKey || ctx.sessionKey,event.runId || ctx.runId);
  if (!reply) return;
  const {route}=reply;
  if ((ctx.conversationId && !sameTarget(ctx.conversationId,route.to)) ||
      (ctx.senderId && !sameId(ctx.senderId,route.senderId)) ||
      (ctx.messageId && ctx.messageId!==route.replyToId && ctx.messageId!==route.sourceMessageId)) return;
  const plain=Object.entries(payload).every(([key,value])=>value==null || key==="text" ||
    (key==="replyToId" && value===route.replyToId) ||
    (["replyToCurrent","replyToTag"].includes(key) && typeof value==="boolean") ||
    (["isError","isReasoning","isCommentary","audioAsVoice","videoAsNote"].includes(key) && value===false) ||
    (["mediaUrls","attachments"].includes(key) && Array.isArray(value) && !value.length) ||
    (key==="channelData" && typeof value==="object" && !Object.keys(value).length));
  if (plain) return {payload:{...payload,text:reply.text}};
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
