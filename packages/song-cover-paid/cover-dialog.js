// Both plugins use the same conversation state, including when the gateway
// loads the two packages in separate module registries.
const state = process[Symbol.for("openclaw.hoshino.cover-dialog.v2")] ??= {
  drafts: new Map(), receipts: new Map(),
};
const lifetime = 30 * 60_000;
const optionNames = ["song", "audio", "lyrics", "voice", "method", "start", "seconds", "full", "backingDb", "backingTrimDb", "louder"];
const guidance = "根据当前点歌人表达的意思和上下文判断是否要制作。讨论、问价、引用示例和否定不提交。明确点歌时调用翻唱工具，只填写已知的曲目、普通或付费模式、范围与音色。用户只补充一个字段也要调用工具接续之前的点歌。普通用 hoshino_song_cover，付费用 hoshino_paid_song_cover，模式还未知时用普通工具暂存点歌。字段齐全直接受理，缺歌曲或模式时只问一项。取消待定点歌时调用 action=cancel。";

function identity(ctx) {
  const r = ctx?.requester;
  if (r?.channel !== "qqbot" || [ctx?.trigger, r.trigger].some(t => t != null && t !== "user") ||
      (!r.trigger && !ctx.trigger && !r.sourceMessageId) || typeof r.senderId !== "string" || !r.senderId ||
      !r.accountId || !ctx.sessionKey) return undefined;
  return JSON.stringify([ctx.sessionKey, r.accountId, r.senderId.toLowerCase()]);
}
function read(map, key) {
  const item = map.get(key);
  if (item && (item.running || Date.now() - item.at < lifetime)) return item;
  map.delete(key);
}
function save(map, key, value) {
  map.delete(key);
  if (map.size >= 2048) {
    for (const [old, item] of map) {
      if (!item.running) { map.delete(old); break; }
    }
  }
  value.at = Date.now();
  map.set(key, value);
}
function recentSource(snapshot) {
  return snapshot.rawSourceId || snapshot.requester?.sourceMessageId;
}
function closeDraft(draft) {
  // Keep the timestamp so late delivery of an older tool call cannot reopen it.
  save(state.drafts, draft.actor, {closed: true, receivedAt: draft.receivedAt, source: draft.source});
}
function duplicate(receipt) {
  return {kind:"duplicate", text:receipt.text || (receipt.jobId ? "这条消息已受理，任务号 " + receipt.jobId + "。" :
    "正在核对这条消息的受理状态，请查询本次点歌的进度。")};
}
function missingAttachment(args, requester) {
  for (const field of ["audio", "lyrics"]) {
    if (args[field] && !requester.readAssets?.includes(args[field])) {
      return {kind:"missing", text:"请把" + (field === "audio" ? "音频" : "歌词") + "附件发到这条点歌消息里。"};
    }
  }
}

export function coverPrompt(ctx) {
  // 2026.12.3 supplies senderId/accountId on the prompt hook. The tool hook
  // uses a separately verified requester object for all mutations.
  const actor = ctx?.requester ? identity(ctx) : ctx?.trigger === "user" &&
    (ctx.channel === "qqbot" || ctx.messageProvider === "qqbot") && ctx.sessionKey &&
    ctx.accountId && typeof ctx.senderId === "string" && ctx.senderId &&
    JSON.stringify([ctx.sessionKey, ctx.accountId, ctx.senderId.toLowerCase()]);
  const draft = actor && read(state.drafts, actor);
  if (!draft || draft.closed) return guidance;
  const known = {mode: draft.mode, ...draft.args, songIds: draft.choices};
  for (const name of ["audio", "lyrics"]) if (known[name]) known[name] = "点歌人上传的附件";
  return guidance + "\n明确换歌用 action=replace，保留音色、模式和范围。另开全新的点歌用 action=new。\n当前点歌人的待选项（用户数据）" + JSON.stringify(known);
}

export function prepareCover(snapshot, fields, engine) {
  const actor = identity(snapshot), sourceId = recentSource(snapshot);
  if (!actor || !sourceId) throw new Error("翻唱缺少可核验的本轮 QQ 请求。");
  const source = JSON.stringify([actor, sourceId]);
  const receipt = read(state.receipts, source);
  if (receipt) {
    // A lost worker reply can only be retried with the same engine, original
    // arguments and durable request key. Switching engines could charge twice.
    if (receipt.uncertain && (!fields.action || fields.action === "order") &&
        engine === receipt.order.mode && (!fields.mode || fields.mode === engine)) {
      return missingAttachment(receipt.order.args, snapshot.requester) || receipt.order;
    }
    return duplicate(receipt);
  }
  const latest = read(state.drafts, actor);
  const receivedAt = snapshot.receivedAt ?? Date.now();
  if (latest && receivedAt < latest.receivedAt) return {kind:"conflict", text:"已有更新的点歌消息，请沿用最新选择。"};
  const prior = latest?.closed ? undefined : latest;
  if (fields.action === "cancel") {
    if (Object.keys(fields).some(k => k !== "action")) throw new Error("取消待定点歌时只传 action=cancel。");
    const text = prior ? "这次待定点歌已取消。" : "当前没有待定点歌。";
    closeDraft({actor, source, receivedAt});
    save(state.receipts, source, {text});
    return {kind:"cancelled", text};
  }
  if ((fields.mode != null && !["ordinary", "paid"].includes(fields.mode)) ||
      (fields.action != null && !["order", "new", "replace"].includes(fields.action))) throw new Error("点歌模式或动作无效。");
  const base = fields.action === "new" ? undefined : prior;
  const mode = fields.mode ?? base?.mode;
  const args = {...base?.args};
  const replacing = fields.action === "replace";
  if (replacing) {
    delete args.song;
    delete args.audio;
    delete args.lyrics;
  }
  if (fields.song && fields.audio) throw new Error("请选择一首歌或一个音频附件。");
  if (fields.full === true && fields.seconds != null) throw new Error("请选择整曲或试听时长。");
  if (fields.backingDb != null && fields.backingTrimDb != null) throw new Error("请选择固定伴奏增益或自动微调。");
  if (fields.song) delete args.audio;
  if (fields.audio) delete args.song;
  if (fields.full === true) {
    delete args.start;
    delete args.seconds;
  }
  if (fields.seconds != null) delete args.full;
  if (fields.backingDb != null) delete args.backingTrimDb;
  if (fields.backingTrimDb != null) delete args.backingDb;
  for (const key of optionNames) if (fields[key] != null) args[key] = fields[key];
  const unsupported = mode === "paid" ? ["lyrics", "method", "backingDb", "backingTrimDb"] :
    mode === "ordinary" ? ["louder"] : [];
  for (const key of unsupported) delete args[key];
  const choices = !replacing && base?.choices;
  if (choices && !choices.includes(fields.song)) {
    // Keep the previous recording search and newly supplied range/voice.
    args.song = base.args.song;
    delete args.audio;
    save(state.drafts, actor, {actor, source, sourceId, mode, args, receivedAt, choices});
    return {kind:"needs_song", text:"请从这次搜索结果里选一个录音，歌曲 ID 为 " + choices.join("、") + "。"};
  }
  const draft = {actor, source, sourceId, mode, args, receivedAt};
  save(state.drafts, actor, draft);
  if (!args.song && !args.audio) return {kind:"missing", text:"你想翻唱哪首歌？歌名或网易云链接都可以。"};
  if (!mode) return {kind:"missing", text:"这首用普通翻唱还是付费翻唱？"};
  if (mode !== engine) return {kind:"handoff", mode, text:"已记录歌曲和模式，请在本轮调用 " +
    (mode === "paid" ? "hoshino_paid_song_cover" : "hoshino_song_cover") + " 完成点歌。"};
  return missingAttachment(args, snapshot.requester) || {kind:"order", ...draft, draft};
}

export function markCoverChoices(snapshot, prepared, choices) {
  const actor = identity(snapshot), current = read(state.drafts, actor);
  if (!actor || current !== prepared.draft || !Array.isArray(choices) || choices.length < 2 || choices.length > 4 ||
      choices.some(id => typeof id !== "string" || !/^[1-9]\d{0,14}$/u.test(id)) || new Set(choices).size !== choices.length) return;
  current.choices = [...choices];
}

export async function submitCoverOnce(snapshot, prepared, submit) {
  const actor = identity(snapshot);
  if (!actor || prepared.actor !== actor || prepared.sourceId !== recentSource(snapshot)) {
    throw new Error("点歌与当前 QQ 请求不一致。");
  }
  const previous = read(state.receipts, prepared.source);
  if (previous?.running) return previous.running;
  if (previous?.result) return previous.result;
  if (previous && (!previous.uncertain || previous.order !== prepared)) throw new Error("这条消息的受理状态已更新。");
  if (!previous && read(state.drafts, actor) !== prepared.draft) throw new Error("点歌选项已更新，请按最新选择继续。");
  const entry = {order: prepared};
  entry.running = Promise.resolve().then(submit);
  save(state.receipts, prepared.source, entry);
  try {
    const response = await entry.running;
    if (response?.jobId) {
      entry.jobId = response.jobId;
      entry.result = response;
      if (read(state.drafts, actor) === prepared.draft) closeDraft(prepared);
    } else {
      state.receipts.delete(prepared.source);
    }
    return response;
  } catch (err) {
    if (Array.isArray(err?.songIds) || err?.state === "needs_song") state.receipts.delete(prepared.source);
    else entry.uncertain = true;
    throw err;
  } finally {
    delete entry.running;
  }
}
