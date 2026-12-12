import { isDeepStrictEqual } from "node:util";
import { followsQqCoverInput, hasUnreadableVoiceAfter, hasUnavailableQqVoiceTranscript, previousQqCoverText,
  newerQqCoverInputs, qqCoverDraftIdentity, readQqCoverGroupContext, readQqCoverMergedLeadIn,
  readQqCoverUtterance, rememberQqCoverShareReply } from "./qq-completion.js";
import { containsCoverUrl, isDecimalSong, normalizeNeteaseSongReference, numericSongId, reviewCoverIntent, singleNeteaseSongLink,
  reviewableCoverOptions, songSourceSchema } from "./intent-review.js";

// Both plugins use the same conversation state, including when the gateway
// loads the two packages in separate module registries.
const state = process[Symbol.for("openclaw.hoshino.cover-dialog.v3")] ??= {
  drafts: new Map(), receipts: new Map(),
};
const lifetime = 30 * 60_000;
const optionNames = ["song", "songSource", "artist", "lyrics", "voice", "method", "start", "seconds", "full", "backingDb", "backingTrimDb", "louder"];
const rangeNames = ["start", "seconds", "full"];
const mediaCorrectionFields = [...rangeNames, "voice", "method", "backingDb", "backingTrimDb", "louder"];
export const songSourceHelp = "请发网易云歌曲链接，或告诉我歌名。知道歌手的话也可以一起说。";
const interruptedCover = {
  kind:"needs_continuation",
  text:"刚才有一条语音没听清。先保留已选的歌和设置。还想继续这次翻唱的话，可以在回复里一起告诉我你的选择或更改。",
};
export function coverReplyRules(musicReviewEnabled) {
  return [
    "只有本轮翻唱工具的回执能说明翻唱任务的编号、范围、状态或是否送达。已受理的任务不再等歌曲，不用旧回执回答新的分享。",
    "只要本轮明确在回答待定的点歌选项，回复前先用对应工具记录本轮给出的选项，即使还缺其他项。问价、引用和无关聊天照常回答。",
    musicReviewEnabled ?
      "本轮的明确要求优先。先从整条消息区分主动分析与纯分享。用户说‘纯分享，不用分析’、‘只分享，不用点评’或同义的话时，只用文字回应，不调用任何分析工具。例子：‘纯分享，不用分析。’加网易云单曲链接就是纯分享，不启动后台音乐点评，也不调用空参数。\n紧接本人明确提出但尚未给歌的翻唱请求，或正在补本人已核验的翻唱曲目时，继续翻唱。已经受理的旧翻唱不构成新的点歌请求。没有其他用途或相关翻唱语境时，单独分享的歌曲链接（含网易云 App 分享文案）或音乐文件，默认调用一次 hoshino_music_review 做后台点评。本轮没有指定点评内容时，用空参数 {} 调用，禁止传空的 question 或沿用上一轮的讨论。用户本轮有具体问题时才填写非空 question。用本条消息的音源，等实际工具回执再回复。工具在目录里时用 tool_describe 和 dispatch_action。普通 QQ 语音、视频、歌单或包含链接的无关聊天不能套用这条默认规则。" :
      "只分享网易云歌曲且没有接续点歌时，按分享回应，不提旧任务。",
  ].join("\n");
}
const guidance = [
  "理解本轮 QQ 发言的意思，包括语音转写和不同语言的自然表达。只有当前点歌人要求现在制作，或明确回答本人一项待定点歌设置时，才调用下单工具。聊天、询价、条件付费、假设、引用、转发和延后只用文字回复。只有明确要求取消本人当前的待定点歌时才传 action=cancel，引用或一句带否定的点歌示例不能当作取消。没有待定点歌时，单发「付费」「普通」「第一个」「可以」等短答按聊天处理，不调用翻唱工具，也不追问歌名或翻唱设置。",
  "Read the whole QQ message before deciding on a tool. If the user only agrees to make a cover below a price or on another condition, answer without a tool call. If the user withdraws the same message's request and there is no pending draft, acknowledge without a tool call. If the user chooses a recording from another service, ask for NetEase or permission to search by title before calling a cover tool. If start is negative or preview duration is zero or negative, ask for a valid value before calling. These rules apply in every language.",
  "普通与付费都从网易云选歌，支持网易云歌曲链接或按歌名搜索，可加歌手。QQ 语音及同条语音的候补转写只用来理解点歌人的话。如果点歌人要求翻唱某个上传的音频或其他平台链接，请对方给出网易云歌曲链接或歌名。只有唱歌、朗读歌词或背景音乐时，不视为点歌。保留原语种歌名和音色名。",
  "如果两份转写只在歌名上有出入，而点歌意图、模式、歌手及选项一致，用其中一份原样歌名调用翻唱工具查询网易云候选，将工具查到的版本交给点歌人选择。如果转写在是否点歌、普通或付费、歌手或其他选项上有出入，只核对有疑问的部分。",
  "如果本轮 QQ 原生语音由连接器标明转写失败或不可用，直接说明没听清，请对方发网易云歌曲链接，或用文字补充歌名和翻唱要求。即使没有足够信息调用工具，也要回应。不要依据旧消息猜测本次语音内容或替对方提交翻唱。",
  "理解中文口语、省略、语病和明显错字。结合整条 QQ 原文（包括换行后的分享）判断『翻唱』『帮整一下这个你唱的』『反唱下呗』是否在要求机器人制作。『分享某人的单曲』『来自网易云音乐』是链接附带文字。询问如何翻唱、说先别翻唱、引用点歌示例、单纯发链接都不算点歌。明确选普通用 hoshino_song_cover(mode=\"ordinary\")，即使没说歌也先记录模式。明确选付费用 hoshino_paid_song_cover(mode=\"paid\")。没选模式时调用 hoshino_song_cover 并省略 mode，有网易云歌曲链接会默认普通。仅在整条消息都没有歌和选项时才空参数调用，等工具回执再问歌名或链接。第一行是『翻唱』、后面贴链接时仍要传 song。上一轮明确要翻唱，下一条贴这首链接时传 song，等工具回执。只有点歌人明确同意这次付费才可用付费版。",
  "点歌状态必须以工具回执为准。机器人上一条在问翻唱模式时，即使本轮只回『普通版』或其他语种的模式选项，也须在回话之前用对应的翻唱工具提交该选项；歌名还没给依然要调用。机器人上一条在问歌名时，本轮仅给歌名或链接也须先调用工具。直接写『记下了』没有保存任何选项。",
  "对方先分享网易云歌曲，紧接着明确请求翻唱自己刚贴的那首时，普通翻唱工具的 song 填上一条原样链接。只在本轮确实指向刚分享的歌曲时这样做；仅问『刚才那首能翻唱吗』、引用、否定或缺少可辨认歌曲时不要借旧链接下单。",
  "若付费工具回执为 awaiting_confirmation，将回执里的曲目和范围告诉点歌人，只请他们用文字确认一次。对方下一条文字明确同意时，只向付费工具传 action=\"confirm\"，不用重问或重复传曲目、模式及范围。单独的全新点歌用 action=\"new\"。",
  "如果使用工具目录，先用 tool_describe 读取对应翻唱工具的 schema，再用 dispatch_action 调用。网易云链接原样放在 song。用户指定其他平台的链接或上传音频作为要翻唱的版本时，只请其给出网易云链接或确认按歌名搜网易云。按名称点歌时传原歌名，已指定歌手就另填 artist。只说歌名时直接搜，别猜 ID。已展示多个网易云搜索结果时，只问要哪个歌手或版本。试听 45 秒传 seconds:45，整曲传 full:true。参数超出工具范围时只核对这一项，不截断、不替用户改值或移除。只有用户明确提了音色才传 voice。",
  "纯数字歌名也按原歌名搜。若 song 是《1989》之类的纯数字歌名，传 song=\"1989\", songSource=\"title\"。若数字是点歌人指定的网易云歌曲 ID，传 songSource=\"id\"。根据整句原话区分歌名、ID、选段数字和候选序号。其他语言用同一规则。",
  "用户说「开头 45 秒」「the first 45 seconds」或其他语种的相同表达时，传 start:0 和 seconds:45。只说「试听 45 秒」时只指定时长。续单只说选段时保留原歌和模式。",
  "按翻唱工具的实际回执回复。只有回执明确说明 QQ 账号无权使用付费额度时，才说用户没有付费权限。收到意图核验服务不可用的回执时，说明核验暂时失败和本次没有受理。收到转写分歧或曲目候选时，只核对对应选项。翻唱只通过翻唱工具提交，别改服务文件、直接调用后台脚本或改用其他方式交付。",
  "无法受理时先对照本轮 QQ 原话和刚才传的参数。如果只是漏了明确的歌名类型、音色、选段或混音参数，按原话补全后更正一次。选项仍不清楚时只核对这一项。如果工具不支持用户明确指定的设置，先说明并问是否接受可用设置。",
  "收到 submission_pending 时，按回执说明这单已经开始提交，受理结果暂未确认。收到点歌人明确提出的进度查询后再查询，不重复提交。",
  "收到 needs_range 时，只核对回执列出的选段设置。歌名、版本和模式已保留。用户用文字复述或改正选段时，传对应参数继续，不要重搜或再问歌名。",
  "收到 handoff 时，只在本轮用相同参数调用回执指定的工具。歌名、模式和候选选择已经核验，无需询问点歌人。",
  "每条 QQ 点歌消息只处理一首。如果明确同时要求两首都做，请说明需要每首各发一条，本轮先不提交其中一首。若用户当场撤回前一首并明确只做另一首，只传最后留下的歌和它自己的设置。若一首是无条件主选，另一首只在找不到主选时才考虑，按主选提交；主选不可用时说明原因，等对方确认备用曲目及模式。",
  "收到 superseded_draft 时，此前的待定请求已被取消或改掉。本轮文字本身明确开了新单时，可按这条文字实际给出的选项用 action=new，旧歌和旧设置不带入。单独说模式、时长或序号时，按回执说明并等新的点歌请求。",
  "只用本轮翻唱工具回执报告任务号、曲目、队列状态和 Fish 消耗。取消待定点歌的回执只说明本轮草稿的结果。说明本次取消、核验失败或未入队时，不引用历史任务或猜测其状态和扣费。只有点歌人明确要查询时才调用任务或队列查询。回执没有曲目或实扣数时不猜测。",
].join("\n");

function identity(ctx) {
  const r = ctx?.requester;
  if (r?.channel !== "qqbot" || [ctx?.trigger, r.trigger].some(t => t != null && t !== "user") ||
      (!r.trigger && !ctx.trigger && !r.sourceMessageId) || typeof r.senderId !== "string" || !r.senderId ||
      !r.accountId || !ctx.sessionKey) return undefined;
  return qqCoverDraftIdentity({ ...ctx, rawSourceId:recentSource(ctx) });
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
  save(state.drafts, draft.actor, {closed:true, receivedAt:draft.receivedAt, source:draft.source, sourceId:draft.sourceId});
}
function currentDraftSources(draft) {
  return [...(draft?.approvedSources?.values() ?? []), ...(draft?.contextSources?.values() ?? [])].every(
    ([snapshot, utterance]) => readQqCoverUtterance(snapshot) === utterance,
  );
}
function duplicate(receipt) {
  return {kind:"duplicate", text:receipt.text || (receipt.jobId ? "这条消息已受理，任务号 " + receipt.jobId + "。" :
    "正在核对这条消息的受理状态，请查询本次点歌的进度。")};
}
function missingAttachment(args, requester) {
  if (args.lyrics && !requester.readAssets?.includes(args.lyrics)) {
    return {kind:"missing", text:"请把 LRC 歌词附件发到这条点歌消息里。"};
  }
}

function handoffReply(mode) {
  return {kind:"handoff", mode, text:"已核验歌曲和模式。请在本轮用相同参数调用 " +
    (mode === "paid" ? "hoshino_paid_song_cover" : "hoshino_song_cover") + " 完成点歌。"};
}

function pendingRange(draft) {
  return Object.fromEntries(rangeNames.filter(key => draft?.singleVoiceOptions?.has(key) && draft.args[key] != null)
    .map(key => [key, draft.args[key]]));
}

function rangeLabel(range) {
  return [
    range.start != null && `从第 ${range.start} 秒开始`,
    range.seconds != null && `试听 ${range.seconds} 秒`,
    range.full != null && (range.full ? "整曲" : "试听"),
  ].filter(Boolean).join("，");
}

function candidateRange(draft) {
  const range = draft.mode !== "paid" && rangeLabel(pendingRange(draft));
  return range ? ` 语音里的范围是「${range}」。选歌时也可以直接用文字确认或更正范围。` : "";
}

export function stageRepeatShareReply(ctx, musicReviewEnabled) {
  if (musicReviewEnabled) return;
  const actor = identity(ctx);
  const draft = actor && read(state.drafts,actor);
  const sourceId = recentSource(ctx);
  if (!draft?.closed || !draft.sourceId || draft.sourceId === sourceId ||
      !read(state.receipts,draft.source)?.jobId) return;
  const snapshot = {...ctx, rawSourceId:sourceId};
  const current = readQqCoverUtterance(snapshot);
  const link = current?.kind === "text" && singleNeteaseSongLink(current.text);
  if (!link || normalizeNeteaseSongReference(current.text) !== link) return;
  const ordered = readQqCoverUtterance({...snapshot,rawSourceId:draft.sourceId});
  if (ordered?.kind === "text" && singleNeteaseSongLink(ordered.text) === link &&
      rememberQqCoverShareReply(snapshot,draft.sourceId,"收到分享。")) return "收到分享。";
}

export function coverPrompt(ctx) {
  const requester = ctx?.requester;
  if (requester?.sourceMessageId &&
      hasUnavailableQqVoiceTranscript({requester, rawSourceId:requester.sourceMessageId, sessionKey:ctx.sessionKey})) {
    return guidance + "\nQQ 已确认当前这条原生语音转写失败。只说明没听清，再请点歌人发网易云歌曲链接，或用文字告诉你歌名和翻唱要求。";
  }
  const actor = identity(ctx);
  const draft = actor && read(state.drafts, actor);
  if (!draft || draft.closed || draft.args.audio || !currentDraftSources(draft)) return guidance;
  const known = {mode: draft.mode, ...draft.args, songIds: draft.choices};
  const openFields = !draft.args.song || !draft.mode ?
    "\n这位点歌人有一条已核验、正在等补充的翻唱草稿。若本轮回答待选项，先调用翻唱工具记录，仅传新给出的选项。即使仍缺其他项也要调用。等工具回执再回复。" +
    (!draft.mode ? " 如果只回复普通版，用 hoshino_song_cover(mode=ordinary)。只回复付费版，用 hoshino_paid_song_cover(mode=paid)。" : "") +
    (!draft.args.song ? " 如果只回复歌名或网易云链接，就传 song。已有模式时用对应工具，未选模式时用普通工具并省略 mode。网易云链接通过核验后可直接受理。" : "") : "";
  if (known.lyrics) known.lyrics = "点歌人上传的 LRC 歌词";
  const pending = draft.choices?.length ?
    "\n当前在等待点歌人从已展示的网易云结果中选歌。选序号时用 choice（从 1 开始），同时确认或更改范围时再传对应范围参数。" +
    (draft.spokenCandidates ? "这些结果来自可能听错的歌名。请等点歌人明确选序号、说出显示的歌名或发对应歌曲链接。" :
      "只回复歌手时传 artist，回复版本名或歌曲链接时传 song。") + "之前的模式和范围会自动保留。" : "";
  const confirmation = draft.paidVoiceConfirmation ?
    "\n当前只等点歌人对已展示的付费翻唱用文字回复。文字同意时调用付费工具 action=confirm。等待的信息（用户数据）" +
    JSON.stringify(draft.paidVoiceConfirmation.text) : "";
  const range = draft.mode !== "paid" && rangeLabel(pendingRange(draft));
  const rangeConfirmation = range ?
    `\n还需要核对单份语音里的范围「${range}」。点歌人可以在选歌时同时更正。当前消息只回答范围时只传对应的 start、seconds 或 full。` : "";
  const interrupted = ctx.requester && hasUnreadableVoiceAfter({
    requester:ctx.requester, rawSourceId:draft.sourceId, sessionKey:ctx.sessionKey,
  });
  const resume = interrupted ? "\n上次点歌后有一条语音没听清。只在点歌人明确继续这次翻唱时接续，单独的序号或选项不足以继续。可以同一句继续并选择或更正设置。取消、新点歌照常。" : "";
  return guidance + "\n明确换歌用 action=replace，保留音色、模式和范围。另开全新的点歌用 action=new。\n当前点歌人的待选项（用户数据）" + JSON.stringify(known) + openFields + pending + confirmation + rangeConfirmation + resume;
}

export async function prepareCover(api, snapshot, fields, engine, { signal, assertCurrent, allowPaid }) {
  const actor = identity(snapshot), sourceId = recentSource(snapshot);
  if (!actor || !sourceId) throw new Error("翻唱缺少可核验的本轮 QQ 请求。");
  if (fields.action === "confirm" && (engine !== "paid" || Object.keys(fields).length !== 1)) {
    throw new Error("确认这单时只传 action=confirm。");
  }
  if (hasUnavailableQqVoiceTranscript(snapshot)) {
    return {kind:"missing", text:"这条语音没听清。可以发网易云歌曲链接，或打字告诉我歌名和翻唱要求。"};
  }
  const source = JSON.stringify([actor, sourceId]);
  const receipt = read(state.receipts, source);
  if (receipt) {
    // A lost worker reply can only be retried with the same engine, original
    // arguments and durable request key. Switching engines could charge twice.
    if (receipt.uncertain && !receipt.withdrawn && !receipt.order.args.audio && (!fields.action || fields.action === "order" ||
        (fields.action === "confirm" && receipt.order.confirmedPaidVoice)) &&
        engine === receipt.order.mode && (!fields.mode || fields.mode === engine)) {
      return missingAttachment(receipt.order.args, snapshot.requester) || receipt.order;
    }
    return duplicate(receipt);
  }
  const latest = read(state.drafts, actor);
  const receivedAt = snapshot.receivedAt ?? Date.now();
  const conflict = {kind:"conflict", text:"已有更新的点歌消息，请沿用最新选择。"};
  if (latest && (receivedAt < latest.receivedAt || (latest.closed && latest.sourceId &&
      receivedAt === latest.receivedAt && newerQqCoverInputs({...snapshot,rawSourceId:sourceId})
        .some(input => input.rawSourceId === latest.sourceId)))) return conflict;
  const prior = latest?.closed || latest?.args?.audio ? undefined : latest;
  if (fields.action === "new" && prior && !prior.args.song) {
    const current = readQqCoverUtterance(snapshot);
    const link = current?.kind === "text" && singleNeteaseSongLink(current.text);
    if (link && normalizeNeteaseSongReference(current.text) === link &&
        previousQqCoverText(snapshot, {matchReply:true})?.rawSourceId === prior.sourceId) {
      fields = {...fields, action:"order"};
    }
  }
  const proposedAction = fields.action ?? "order";
  const submissionPending = {kind:"submission_pending", text:"上一条点歌已开始提交，暂时无法确认是否受理。这次没有取消，请查询翻唱进度。"};
  function priorSubmission() {
    const submission = prior && read(state.receipts, prior.source);
    if (submission?.submitting || submission?.uncertain) return submission;
  }
  const priorIsCurrent = currentDraftSources(prior);
  const verifiedPrior = priorIsCurrent ? prior : undefined;
  const handoff = verifiedPrior?.handoff;
  if (handoff && verifiedPrior.source === source && handoff.runId === snapshot.runId &&
      ["order", "new", "replace"].includes(proposedAction)) {
    signal?.throwIfAborted();
    assertCurrent?.();
    if (hasUnreadableVoiceAfter({...snapshot,rawSourceId:sourceId})) return interruptedCover;
    const {mode, args} = verifiedPrior;
    if (mode !== engine || !isDeepStrictEqual({...fields, action:proposedAction}, handoff.fields)) return handoffReply(mode);
    if (mode === "paid" && allowPaid && !allowPaid()) {
      return {kind:"denied", text:"此 QQ 账号没有使用付费翻唱额度的授权。"};
    }
    return missingAttachment(args, snapshot.requester) ||
      {kind:"order", ...verifiedPrior, draft:verifiedPrior, recording:handoff.recording};
  }
  const reviewDraft = proposedAction === "new" ? undefined : verifiedPrior;
  const changedSource = {kind:"unverified_intent", text:"前一条点歌消息的来源有变化。请重新发一下这首歌和所选模式。"};
  const unconfirmedIntent = {kind:"unconfirmed_intent", text:"这次工具调用和本轮发言核验未通过，本次未保存新选项或提交任务。按这条消息的实际意思回复。确实在点歌时，只询问有疑问的选项。"};
  const confirmationOrigin = {...snapshot,rawSourceId:sourceId};
  const continuesDraft = verifiedPrior && !["new","cancel"].includes(proposedAction);
  const needsExplicitContinuation = Boolean(continuesDraft && hasUnreadableVoiceAfter({
    ...confirmationOrigin, rawSourceId:verifiedPrior.sourceId,
  }));
  let approvedSources;
  let contextSources;
  let utterance;
  let recording;
  let defaultOrdinary;
  let lookupAuthorized;
  let previousShare;
  let needsSpokenTitle;
  let confirmedRangeFields;
  const checkedIntervening = new Map();
  let historySignal;
  const interveningInputs = () => continuesDraft ? newerQqCoverInputs({
    ...confirmationOrigin, rawSourceId:verifiedPrior.sourceId,
  }, sourceId) : [];
  async function verifyInterveningInputs(proposal, currentUtterance) {
    const pendingSubmission = {mode:verifiedPrior.mode, ...reviewableCoverOptions(verifiedPrior.args),
      ...(verifiedPrior.choices ? {songIds:verifiedPrior.choices} : {})};
    const sameSong = pendingSubmission.song && (proposal.song === pendingSubmission.song ||
      (fields.choice !== undefined && pendingSubmission.songIds?.[fields.choice - 1] === proposal.song));
    const repeatedOptions = proposedAction === "order" && currentUtterance?.kind === "text" &&
      proposal.mode === pendingSubmission.mode && sameSong ?
      Object.fromEntries(mediaCorrectionFields.filter(key => fields[key] !== undefined &&
        proposal[key] === fields[key] && proposal[key] !== pendingSubmission[key]).map(key => [key, proposal[key]])) : {};
    for (const input of interveningInputs()) {
      const context = readQqCoverGroupContext(input, verifiedPrior.sourceId);
      const previous = checkedIntervening.get(input.rawSourceId);
      const earlierUtterance = readQqCoverUtterance(input);
      if (previous && earlierUtterance === previous[1] &&
          isDeepStrictEqual(context, previous[2])) continue;
      const timeout = historySignal ??= AbortSignal.timeout(20_000);
      const reviewSignal = signal ? AbortSignal.any([signal, timeout]) : timeout;
      let outcome = await reviewCoverIntent(api, input, {
        ...context,
        ...(input.previousOf ? {mergedHistoryVeto:true} : {}),
        pendingSubmission, proposal:{action:"check_pending_submission"},
      }, reviewSignal);
      let repeatsCorrection = false;
      if (outcome === "reject" && !priorSubmission() && !input.previousOf && earlierUtterance?.kind === "text" &&
          Object.keys(repeatedOptions).length) {
        outcome = await reviewCoverIntent(api, input, {...context, pendingSubmission,
          repeatedCorrection:{currentText:currentUtterance.text, options:repeatedOptions},
          proposal:{action:"check_repeated_correction"},
        }, reviewSignal);
        repeatsCorrection = Boolean(outcome?.utterance);
      }
      signal?.throwIfAborted();
      assertCurrent?.();
      if (read(state.drafts, actor) !== latest) return conflict;
      if (!currentDraftSources(verifiedPrior)) return changedSource;
      if (readQqCoverUtterance(input) !== earlierUtterance ||
          readQqCoverUtterance(confirmationOrigin) !== currentUtterance) return changedSource;
      if (!isDeepStrictEqual(context, readQqCoverGroupContext(input, verifiedPrior.sourceId))) return conflict;
      if (outcome?.utterance) {
        checkedIntervening.set(input.rawSourceId,[input,outcome.utterance,context,repeatsCorrection]);
        continue;
      }
      const submission = priorSubmission();
      if (submission) {
        if (outcome === "reject") submission.withdrawn = true;
        return submissionPending;
      }
      if (outcome !== "reject") return {kind:"unverified_intent",
        text:"暂时无法核验两条点歌消息之间的发言。本次没有入队。"};
      const sourceId = input.rawSourceId;
      closeDraft({actor, source:JSON.stringify([actor,sourceId]), sourceId, receivedAt:input.receivedAt});
      return {kind:"superseded_draft", text:"此前的翻唱请求已被后续消息取消或更改，这次没有提交。"};
    }
  }
  async function authorize(proposal, rangeToReview, resolvedRecording) {
    signal?.throwIfAborted();
    assertCurrent?.();
    if (proposedAction !== "cancel" && hasUnreadableVoiceAfter(confirmationOrigin)) return interruptedCover;
    const currentUtterance = readQqCoverUtterance(confirmationOrigin);
    const leadIn = readQqCoverMergedLeadIn(confirmationOrigin);
    if (leadIn === null) return changedSource;
    if (engine === "ordinary" && !prior && ["order","new"].includes(proposedAction) &&
        (proposal.mode == null || proposal.mode === "ordinary") && currentUtterance?.kind === "text" &&
        proposal.song && !proposal.songSource && !containsCoverUrl(currentUtterance.text)) {
      const earlier = previousQqCoverText(confirmationOrigin, {matchReply:true});
      const original = earlier && readQqCoverUtterance(earlier);
      const link = original && singleNeteaseSongLink(original.text);
      if (link === proposal.song && normalizeNeteaseSongReference(original.text.trim()) === link &&
          earlier.rawSourceId !== latest?.sourceId &&
          !read(state.receipts, JSON.stringify([actor, earlier.rawSourceId]))) {
        previousShare = {earlier, original};
      }
    }
    if (continuesDraft) {
      const context = await verifyInterveningInputs(proposal, currentUtterance);
      if (context) return context;
    }
    const interveningMessages = [...checkedIntervening.values()]
      .filter(([input, utterance, , repeatsCorrection]) =>
        !input.previousOf && utterance.kind === "text" && !repeatsCorrection)
      .slice(-4).map(([, utterance]) => utterance.text);
    const reviewContextSource = reviewDraft?.sourceId ?? previousShare?.earlier.rawSourceId;
    const groupReplyContext = currentUtterance?.kind === "text" && reviewContextSource ?
      readQqCoverGroupContext(confirmationOrigin, reviewContextSource) : {};
    const confirmation = reviewDraft?.paidVoiceConfirmation;
    const followsConfirmationSource = confirmation && followsQqCoverInput(confirmationOrigin,verifiedPrior.sourceId);
    const draftOptions = reviewDraft && reviewableCoverOptions(reviewDraft.args);
    const reviewedOptions = reviewDraft && {mode:reviewDraft.mode, ...draftOptions};
    const earlierApprovals = [...(reviewDraft?.approvedSources?.values() ?? [])].map(([, evidence]) => evidence);
    const latestContext = [...checkedIntervening.values()].at(-1);
    const preceding = latestContext?.[0].previousOf ? undefined : latestContext;
    let recoveredSong = false;
    let recoveredContext;
    if (proposedAction === "order" && reviewDraft && !reviewDraft.args.song &&
        !needsExplicitContinuation && currentUtterance?.kind === "text" && proposal.song && proposal.mode && preceding) {
      const [input, original] = preceding;
      // Follow-up voice can pause an action but cannot recover a missing choice.
      if (original.kind === "text") {
        recoveredContext = readQqCoverGroupContext(input, reviewDraft.sourceId);
        // A prior planner can answer without saving the choice. Reuse it only
        // when the original sender's immediately preceding text proves it.
        const earlier = reviewDraft.mode ? undefined : await reviewCoverIntent(api, input,
          {...recoveredContext, proposal:{action:"recover_mode"}}, signal);
        if (earlier?.utterance === original && earlier.modeEvidence === proposal.mode) {
          reviewedOptions.mode = proposal.mode;
        } else {
          const song = {song:proposal.song, songSource:proposal.songSource, artist:proposal.artist};
          const earlierSong = await reviewCoverIntent(api, input, {draft:reviewedOptions,
            ...recoveredContext, proposal:{action:"order", ...reviewedOptions, ...song}}, signal, earlierApprovals);
          if (earlierSong?.utterance === original && !earlierSong.songConflict && !earlierSong.lookupOnly &&
              !earlierSong.replacementSong && (!earlierSong.artist || earlierSong.artist === song.artist)) {
            Object.assign(reviewedOptions, song);
            earlierApprovals.push(original);
            recoveredSong = true;
          }
        }
      }
      signal?.throwIfAborted();
      assertCurrent?.();
      if (read(state.drafts, actor) !== latest) return conflict;
      if (!reviewedOptions.mode) {
        // Conversation can disambiguate a reply but cannot supply a mode that
        // neither the verified draft nor the current sender chose.
        const modeChoice = await reviewCoverIntent(api, confirmationOrigin,
          {...groupReplyContext, proposal:{action:"recover_mode"}}, signal);
        signal?.throwIfAborted();
        assertCurrent?.();
        if (read(state.drafts, actor) !== latest) return conflict;
        if (modeChoice === "unavailable") return {kind:"unverified_intent", text:"暂时无法核验本轮选择的翻唱模式，本次没有入队。"};
        if (!modeChoice?.utterance || modeChoice.utterance !== currentUtterance ||
            modeChoice.modeEvidence !== proposal.mode) return unconfirmedIntent;
      }
    }
    const review = {
      ...(reviewDraft ? {draft:{...reviewedOptions,
        ...(rangeToReview && Object.keys(rangeToReview).length ? {pendingRange:rangeToReview} : {}),
        ...(reviewDraft.choices ? {songIds:reviewDraft.choices,
          ...(reviewDraft.spokenCandidates ? {spokenCandidates:true} : {})} : {}),
        ...(confirmation ? {
          awaitingPaidVoiceConfirmation:confirmation.text,
          followsConfirmationSource,
          confirmedSong:confirmation.args.song,
          confirmedTitle:confirmation.title,
          confirmedReference:verifiedPrior.args.song,
        } : {})}} : {}),
      ...(resolvedRecording ? {resolvedRecording} : {}),
      ...(recoveredSong ? {recoveredSong:true} : {}),
      ...(needsExplicitContinuation ? {needsExplicitContinuation:true} : {}),
      ...(interveningMessages.length ? {interveningMessages} : {}),
      ...(previousShare ? {previousSongShare:previousShare.original.text} : {}),
      ...groupReplyContext,
      proposal: {action:proposedAction, ...proposal, ...(fields.choice !== undefined ? {choice:fields.choice} : {})},
    };
    let outcome = await reviewCoverIntent(api, snapshot, review, signal, earlierApprovals);
    let skippedOpening;
    const originalLink = currentUtterance?.kind === "text" && singleNeteaseSongLink(currentUtterance.text);
    if (outcome === "reject" && !prior && ["order","new"].includes(proposedAction) && originalLink &&
        originalLink === proposal.song && (proposal.mode == null || proposal.mode === "ordinary")) {
      const earlier = previousQqCoverText(confirmationOrigin);
      if (earlier && (proposedAction === "order" || earlier.previousOf === sourceId) &&
          earlier.rawSourceId !== latest?.sourceId) {
        const openingContext = readQqCoverGroupContext(earlier, earlier.rawSourceId);
        const openingProposal = {action:"recover_link_opening"};
        let draft = Object.fromEntries(rangeNames.filter(key => proposal[key] !== undefined)
          .map(key => [key, proposal[key]]));
        let opening = await reviewCoverIntent(api, earlier, {...openingContext, proposal:{...openingProposal, ...draft}}, signal);
        // A current message with its own range can follow a plain opener.
        if (Object.keys(draft).length && opening === "reject" &&
            normalizeNeteaseSongReference(currentUtterance.text) !== originalLink) {
          draft = {};
          opening = await reviewCoverIntent(api, earlier, {...openingContext, proposal:openingProposal}, signal);
        }
        if (opening?.utterance) {
          const followUpContext = readQqCoverGroupContext(confirmationOrigin, earlier.rawSourceId);
          outcome = await reviewCoverIntent(api, snapshot, {...review, ...followUpContext, draft,
            proposal:{...review.proposal, action:"order"}},
            signal, [opening.utterance]);
          skippedOpening = {earlier, openingContext, followUpContext, utterance:opening.utterance};
        }
      }
    }
    signal?.throwIfAborted();
    assertCurrent?.();
    const newerReceipt = read(state.receipts, source);
    if (newerReceipt) return duplicate(newerReceipt);
    if (read(state.drafts, actor) !== latest) return conflict;
    if (proposedAction !== "cancel" && hasUnreadableVoiceAfter(confirmationOrigin)) return interruptedCover;
    if (proposedAction === "confirm" && followsConfirmationSource &&
        !followsQqCoverInput(confirmationOrigin,verifiedPrior.sourceId)) return conflict;
    if (proposedAction !== "new" && !currentDraftSources(verifiedPrior)) return changedSource;
    if (currentUtterance?.kind === "text" && reviewContextSource &&
        !isDeepStrictEqual(readQqCoverGroupContext(confirmationOrigin, reviewContextSource), groupReplyContext)) return conflict;
    if (previousShare &&
        (previousQqCoverText(confirmationOrigin, {matchReply:true})?.rawSourceId !== previousShare.earlier.rawSourceId ||
         readQqCoverUtterance(previousShare.earlier) !== previousShare.original)) return conflict;
    if (skippedOpening) {
      const {earlier, openingContext, followUpContext, utterance} = skippedOpening;
      if (previousQqCoverText(confirmationOrigin)?.rawSourceId !== earlier.rawSourceId ||
          readQqCoverUtterance(earlier) !== utterance ||
          !isDeepStrictEqual(readQqCoverGroupContext(earlier, earlier.rawSourceId), openingContext) ||
          !isDeepStrictEqual(readQqCoverGroupContext(confirmationOrigin, earlier.rawSourceId), followUpContext)) return conflict;
    }
    if (recoveredContext &&
        !isDeepStrictEqual(readQqCoverGroupContext(preceding[0], reviewDraft.sourceId), recoveredContext)) return conflict;
    if (continuesDraft && interveningInputs().some(input =>
      checkedIntervening.get(input.rawSourceId)?.[1] !== readQqCoverUtterance(input))) {
      return conflict;
    }
    if (readQqCoverUtterance(confirmationOrigin) !== currentUtterance ||
        leadIn.some(([input, original]) => readQqCoverUtterance(input) !== original) ||
        [...checkedIntervening.values()].some(([input, utterance, context]) =>
          readQqCoverUtterance(input) !== utterance ||
          !isDeepStrictEqual(context, readQqCoverGroupContext(input, verifiedPrior.sourceId)))) return changedSource;
    if (outcome === "transcript_disagreement") return {kind:"transcript_disagreement", text:"这条语音有两份转写，对这次点歌的理解有出入。根据当前会话，只核对可能听错的选项。这次还未提交。"};
    if (outcome === "needs_continuation") return interruptedCover;
    if (outcome === "paid_confirmation_song_needed") return {kind:"awaiting_confirmation",
      text:`确认付费翻唱时，请在文字里带上《${confirmation.title}》或对应网易云链接。选段和音色已经保留。`};
    if (outcome === "unsupported_song_link") return {kind:outcome, text:songSourceHelp};
    if (outcome === "multiple_songs") return {kind:outcome,
      text:"一条点歌消息可以翻唱一首。请把要翻唱的歌分开发。这次还没有提交。"};
    if (outcome === "unproven_song_id") return {kind:"unproven_song_id", text:"当前点歌消息没有核验到这个歌曲 ID 或链接。歌名清楚时请用原歌名重新调用，其他选项照旧。歌名也不清楚时，只核对歌曲。"};
    if (outcome === "reject") return unconfirmedIntent;
    if (outcome === "catalog_unavailable") return {kind:"catalog_unavailable", text:"暂时查不到这个网易云 ID 或链接对应的歌曲，本次未提交。"};
    if (outcome === "voice_review_required") return {kind:"unverified_intent",
      text:"语音点歌还未配置意图核验。可以发网易云歌曲链接，或用文字告诉我歌名和翻唱要求。本次没有入队。"};
    if (outcome === "text_review_required") return {kind:"unverified_intent",
      text:"这台机器人尚未配置翻唱意图核验。本次没有入队。"};
    if (outcome === "source_unavailable") return {kind:"unverified_intent",
      text:"暂时无法核对这条 QQ 原消息，本次没有入队。可以重新发一下点歌请求。"};
    if (outcome === "unavailable") return {kind:"unverified_intent", text:"翻唱工具已收到这次请求，但意图核验服务暂时不可用。这次没有入队，请稍后再试。"};
    if (!["new","cancel"].includes(proposedAction) && priorSubmission()) {
      return {kind:"submission_pending", text:"上一条点歌已开始提交，暂时无法确认是否受理。这次未重复提交，请查询翻唱进度。"};
    }
    if (outcome.utterance) {
      utterance = outcome.utterance;
      recording = outcome.recording;
      defaultOrdinary = outcome.defaultOrdinary === true;
      confirmedRangeFields = outcome.confirmedRangeFields;
      lookupAuthorized = outcome.lookupOnly === true;
      const {accountId, channel, senderId} = snapshot.requester;
      const origin = {rawSourceId:sourceId, sessionKey:snapshot.sessionKey,
        requester:{accountId, channel, senderId, sourceMessageId:sourceId}};
      approvedSources = new Map(proposedAction === "new" ? undefined : verifiedPrior?.approvedSources);
      if (skippedOpening) {
        const {earlier, utterance} = skippedOpening;
        approvedSources.set(earlier.rawSourceId, [earlier, utterance]);
      }
      approvedSources.set(source, [origin, outcome.utterance]);
      contextSources = new Map(reviewDraft?.contextSources);
      for (const evidence of leadIn) contextSources.set(evidence[0].rawSourceId,evidence);
      if (previousShare) {
        const {earlier, original} = previousShare;
        contextSources.set(earlier.rawSourceId, [earlier, original]);
      }
      for (const [id, evidence] of checkedIntervening) contextSources.set(id,evidence);
      if (outcome.replacementSong) {
        delete args.songSource;
        Object.assign(args,outcome.replacementSong);
      }
      if (outcome.unprovenSpokenTitle) {
        needsSpokenTitle = true;
        delete args.song;
        delete args.songSource;
        delete args.lyrics;
      }
      if (outcome.artist) args.artist = outcome.artist;
      if (outcome.dropVoice) delete args.voice;
    }
    if (outcome.songConflict) return outcome;
  }
  if (proposedAction === "confirm") {
    const confirmation = verifiedPrior?.paidVoiceConfirmation;
    if (!confirmation) return prior && !priorIsCurrent ? changedSource :
      {kind:"missing", text:"当前没有等待确认的付费翻唱。"};
    if (verifiedPrior.sourceId === sourceId || readQqCoverUtterance(snapshot)?.kind !== "text") {
      return {kind:"awaiting_confirmation", text:confirmation.text};
    }
    const rejected = await authorize({mode:"paid"});
    if (rejected) return rejected;
    if (utterance?.kind !== "text") return {kind:"unverified_intent", text:"无法核验这条文字确认，本次未提交。"};
    if (allowPaid && !allowPaid()) return {kind:"denied", text:"此 QQ 账号没有使用付费翻唱额度的授权。"};
    const draft = {actor, source, sourceId, mode:"paid", args:confirmation.args,
      receivedAt, approvedSources, contextSources, confirmedPaidVoice:true};
    save(state.drafts, actor, draft);
    return {kind:"order", ...draft, draft};
  }
  if (fields.action === "cancel") {
    if (Object.keys(fields).some(k => k !== "action")) throw new Error("取消待定点歌时只传 action=cancel。");
    const rejected = await authorize({});
    if (rejected) return rejected;
    const submission = priorSubmission();
    if (submission) {
      submission.withdrawn = true;
      return submissionPending;
    }
    const text = prior ? "这次待定点歌已取消。" : "当前没有待定点歌。";
    closeDraft({actor, source, sourceId, receivedAt});
    save(state.receipts, source, {text});
    return {kind:"cancelled", text};
  }
  if ((fields.mode != null && !["ordinary", "paid"].includes(fields.mode)) ||
      (fields.action != null && !["order", "new", "replace"].includes(fields.action))) throw new Error("点歌模式或动作无效。");
  if (fields.songSource !== undefined &&
      (!songSourceSchema.enum.includes(fields.songSource) || !isDecimalSong(fields.song) ||
       (fields.songSource === "id" && !numericSongId(fields.song)))) {
    throw new Error("只有纯数字歌名或有效的网易云歌曲 ID 可以指定 songSource。");
  }
  if (!priorIsCurrent && proposedAction !== "new" &&
      (proposedAction === "replace" || !fields.mode || !fields.song)) return changedSource;
  const base = fields.action === "new" ? undefined : verifiedPrior;
  let mode = fields.mode ?? base?.mode;
  const args = {...base?.args};
  const replacing = fields.action === "replace";
  if (replacing) {
    delete args.song;
    delete args.songSource;
    delete args.artist;
    delete args.lyrics;
  }
  if (fields.full === true && fields.seconds != null) throw new Error("请选择整曲或试听时长。");
  if (fields.backingDb != null && fields.backingTrimDb != null) throw new Error("请选择固定伴奏增益或自动微调。");
  const currentText = readQqCoverUtterance(confirmationOrigin);
  const originalLink = fields.choice === undefined && fields.songSource === undefined &&
    (!base?.args.song || fields.song != null) && currentText?.kind === "text" ?
    singleNeteaseSongLink(currentText.text, fields.song) : undefined;
  const song = originalLink ?? normalizeNeteaseSongReference(fields.song);
  const changedSong = song && args.song && (song !== args.song ||
    (fields.songSource !== undefined && (fields.songSource === "title") !== (args.songSource === "title")));
  if (changedSong) {
    delete args.artist;
    delete args.songSource;
  }
  if (fields.full === true) {
    if (!base?.args.full) delete args.start;
    delete args.seconds;
  }
  if (fields.seconds != null) delete args.full;
  if (fields.backingDb != null) delete args.backingTrimDb;
  if (fields.backingTrimDb != null) delete args.backingDb;
  for (const key of optionNames) if (fields[key] != null) args[key] = fields[key];
  if (song != null) args.song = song;
  const unsupported = mode === "paid" ? ["lyrics", "method", "backingDb", "backingTrimDb"] :
    mode === "ordinary" ? ["louder"] : [];
  for (const key of unsupported) delete args[key];
  const choices = !replacing && base?.choices;
  const replacesSearch = changedSong && args.songSource !== "title" &&
    (/^https?:\/\//iu.test(song) || numericSongId(song));
  if (fields.choice !== undefined) {
    if (fields.song || fields.artist || !Number.isSafeInteger(fields.choice) || !choices?.[fields.choice - 1]) {
      return {kind:"needs_song", text:"请用刚列出的网易云搜索结果的序号选歌，或发对应的歌曲链接。"};
    }
    args.song = choices[fields.choice - 1];
    delete args.songSource;
    delete args.artist;
  }
  const priorRange = mode !== "paid" ? pendingRange(base) : {};
  const rangeToReview = {};
  for (const [key, value] of Object.entries(priorRange)) {
    if (args[key] != null) rangeToReview[key] = value;
    else if (args.full === true) rangeToReview.full = true;
    else if (key === "full" && args.seconds != null) rangeToReview.seconds = args.seconds;
  }
  const resolvedRecording = proposedAction === "order" && args.songSource !== "title" &&
    fields.artist == null && fields.choice == null &&
    (song == null || song === base?.resolvedRecording?.id) ? base?.resolvedRecording : undefined;
  const rejected = await authorize({mode, ...reviewableCoverOptions(args)}, rangeToReview, resolvedRecording);
  if (rejected && !rejected.songConflict) return rejected;
  if (!rejected && mode === undefined && defaultOrdinary) mode = "ordinary";
  if (mode === "paid" && engine === "paid" && args.song && allowPaid && !allowPaid()) {
    return {kind:"denied", text:"此 QQ 账号没有使用付费翻唱额度的授权。"};
  }
  const singleVoiceOptions = new Set(base?.singleVoiceOptions);
  const speech = utterance ?? readQqCoverUtterance(snapshot);
  const singleVoice = speech?.kind === "voice" &&
    (!speech.alternateText || speech.alternateText.trim() === speech.text.trim());
  const needsPaidVoiceConfirmation = Boolean(base?.needsPaidVoiceConfirmation || singleVoice);
  for (const key of ["mode", ...optionNames]) {
    const value = key === "mode" ? mode : args[key];
    const previous = key === "mode" ? base?.mode : base?.args[key];
    if (value == null) singleVoiceOptions.delete(key);
    else if (confirmedRangeFields?.includes(key)) singleVoiceOptions.delete(key);
    else if (Object.hasOwn(rangeToReview, key) || (value !== previous && singleVoice)) singleVoiceOptions.add(key);
    else if (value !== previous) singleVoiceOptions.delete(key);
  }
  if (rejected?.songConflict) {
    const {id, title} = rejected.songConflict;
    for (const key of ["song", "songSource", "artist", "lyrics"]) {
      delete args[key];
      singleVoiceOptions.delete(key);
    }
    save(state.drafts, actor, {actor, source, sourceId, mode, args, receivedAt, approvedSources, contextSources,
      singleVoiceOptions, needsPaidVoiceConfirmation});
    return {kind:"song_conflict", text:`这条网易云链接或歌曲 ID ${id} 指向《${title}》。请确认用该歌曲，还是按你说的歌名搜索。其他选项已保留。`};
  }
  if (choices && (args.songSource === "title" || !choices.includes(args.song)) && !replacesSearch) {
    // Keep the existing search and newly supplied range or voice.
    args.song = base.args.song;
    if (base.args.songSource) args.songSource = base.args.songSource;
    else delete args.songSource;
    save(state.drafts, actor, {actor, source, sourceId, mode, args, receivedAt, choices, approvedSources, contextSources,
      singleVoiceOptions, needsPaidVoiceConfirmation, spokenSong:base.spokenSong,
      spokenCandidates:base.spokenCandidates, lookupOnly:base.lookupOnly});
    const text = base.spokenCandidates ?
      "请从刚才的网易云候选中选一项，或发对应的网易云歌曲链接。其他选项已保留。" :
      "已保留这首歌和其他选项。请从刚才的网易云搜索结果里选一个歌手或版本。";
    return {kind:"needs_song", text:text + candidateRange({mode,args,singleVoiceOptions})};
  }
  if (base?.paidVoiceConfirmation && mode === "paid" && optionNames.every(key => args[key] === base.args[key])) {
    return {kind:"awaiting_confirmation", text:base.paidVoiceConfirmation.text};
  }
  const spokenSong = Boolean(args.song && fields.choice === undefined &&
    (args.song === base?.args.song ? base.spokenSong : utterance?.kind === "voice"));
  const lookupOnly = Boolean(lookupAuthorized || (!choices && args.song === base?.args.song && base?.lookupOnly));
  const pinned = !lookupOnly && recording && recording.id === args.song ? {id:recording.id} : resolvedRecording;
  const draft = {actor, source, sourceId, mode, args, receivedAt, approvedSources, contextSources, singleVoiceOptions,
    needsPaidVoiceConfirmation, spokenSong, lookupOnly, ...(pinned ? {resolvedRecording:pinned} : {})};
  if (args.song && mode && mode !== engine && !needsSpokenTitle && snapshot.runId) {
    draft.handoff = {runId:snapshot.runId, fields:{...fields, action:proposedAction}, recording};
  }
  save(state.drafts, actor, draft);
  if (needsSpokenTitle) return {kind:"needs_song",
    text:"这条语音里的歌名暂时无法确认。可以再说一次歌名、打字告诉我歌名，或发网易云歌曲链接。已核对的翻唱设置会保留。"};
  if (!args.song || !mode) {
    const text = !args.song && !mode ?
      "想翻唱哪首？发网易云链接就可以，默认普通版。也可以告诉我歌名或指定付费版。" :
      !args.song ? songSourceHelp : "这首用普通翻唱还是付费翻唱？";
    return {kind:"missing", text, pendingFields:true};
  }
  if (mode !== engine) return handoffReply(mode);
  return missingAttachment(args, snapshot.requester) || {kind:"order", ...draft, draft, recording};
}

export function markPaidVoiceConfirmation(snapshot, prepared, args, label, title) {
  assertPreparedCoverCurrent(snapshot, prepared);
  const range = args.full ? (args.start ? `从第 ${args.start} 秒唱到结尾` : "整曲") :
    `从第 ${args.start ?? 0} 秒起试听 ${args.seconds ?? 45} 秒`;
  const voice = args.voice ? `，音色 ${args.voice}` : "";
  const text = `听到的是付费翻唱 ${label}，${range}${voice}。这条语音只有一份转写。确定的话，文字说一声可以付费就行。`;
  save(state.drafts, prepared.actor, {...prepared.draft, paidVoiceConfirmation:{args:Object.freeze({...args}),text,title}});
  return {state:"awaiting_confirmation", text};
}

export function holdCoverRange(snapshot, prepared, selected) {
  const range = rangeLabel(pendingRange(prepared));
  if (!range) return;
  assertPreparedCoverCurrent(snapshot, prepared);
  if (selected) {
    const args = {...prepared.args, song:selected.id};
    delete args.songSource;
    delete args.artist;
    save(state.drafts, prepared.actor, {...prepared.draft, args, spokenSong:false,
      resolvedRecording:{id:selected.id}});
  }
  const label = selected?.label || (selected?.title && `《${selected.title}》`);
  return {state:"needs_range",
    text:`已选${label ? ` ${label}` : "好歌曲"}。我听到的是「${range}」。请打字回复所需的范围。`};
}

export function markCoverChoices(snapshot, prepared, choices, spokenCandidates = false) {
  const actor = identity(snapshot), current = read(state.drafts, actor);
  if (!actor || current !== prepared.draft || !Array.isArray(choices) ||
      choices.length < (spokenCandidates ? 1 : 2) || choices.length > 4 ||
      choices.some(id => typeof id !== "string" || !/^[1-9]\d{0,14}$/u.test(id)) || new Set(choices).size !== choices.length) return;
  save(state.drafts, actor, {...current, choices:[...choices], spokenCandidates});
  return true;
}

export function offerSpokenChoices(snapshot, prepared, matches) {
  assertPreparedCoverCurrent(snapshot,prepared);
  const candidates = Array.isArray(matches) ? matches.slice(0,4) : [];
  const songIds = candidates.map(match => String(match.id));
  const saved = markCoverChoices(snapshot,prepared,songIds,true);
  if (!saved) return {text:"网易云暂时没找到可以核对的歌曲。请发网易云歌曲链接，或用文字说一下歌名。"};
  const list = candidates.map((match,index) => `${index+1}. ${match.label || `《${match.title}》`}`).join("\n");
  return {text:`按语音里的歌名，网易云搜到了这些可能的曲目。\n${list}\n可以回复序号、显示的歌名或网易云歌曲链接。已选的翻唱设置会保留。${candidateRange(prepared)}`,songIds};
}

export function selectCoverSong(snapshot, prepared, found) {
  assertPreparedCoverCurrent(snapshot, prepared);
  const matches = (found.matches || []).filter(match => /^[1-9]\d{0,14}$/u.test(String(match.id))).slice(0, 4);
  const [first] = matches;
  const {song, artist} = prepared.args;
  if (matches.length === 1 && first.spokenCandidate !== true) {
    return {id:String(first.id), title:first.title || song, label:first.label || `《${first.title || song}》`};
  }
  if (!first) {
    const label = `${artist ? `${artist}的` : ""}《${song}》`;
    return {state:"needs_song", text:`网易云没有找到${label}。可以发网易云歌曲链接，或换个歌名再搜。`};
  }
  if (matches.some(match => match.spokenCandidate === true)) {
    return {state:"needs_song", ...offerSpokenChoices(snapshot, prepared, matches)};
  }
  const songIds = matches.map(match => String(match.id));
  const saved = markCoverChoices(snapshot, prepared, songIds);
  const list = matches.map((match, index) => `${index + 1}. ${String(
    match.label || [match.title, match.artist].filter(Boolean).join(" · "),
  ).slice(0, 300)}`).join("\n");
  return {state:"needs_song",
    text:`网易云搜到多个同名结果。\n${list}\n可以直接回复序号、歌手或版本。之前选的模式、音色和范围会保留。${candidateRange(prepared)}`,
    ...(saved ? {songIds} : {})};
}

export function assertPreparedCoverCurrent(snapshot, prepared) {
  if (read(state.drafts, prepared.actor) !== prepared.draft) {
    throw Object.assign(new Error("点歌选项已更新，请按最新选择继续。"), {code:"COVER_DRAFT_CHANGED"});
  }
  if (!currentDraftSources(prepared)) {
    throw Object.assign(new Error("QQ 原消息来源已变更，请重新点歌。"), {code:"COVER_SOURCE_CHANGED"});
  }
}

export async function submitCoverOnce(api, snapshot, prepared, {plan, assertCurrent, submit, signal}) {
  const actor = identity(snapshot);
  if (!actor || prepared.actor !== actor || prepared.sourceId !== recentSource(snapshot)) {
    throw new Error("点歌与当前 QQ 请求不一致。");
  }
  const previous = read(state.receipts, prepared.source);
  if (previous?.running) return previous.running;
  if (previous?.result) return previous.result;
  if (previous && (!previous.uncertain || previous.order !== prepared)) throw new Error("这条消息的受理状态已更新。");
  if (!previous) assertPreparedCoverCurrent(snapshot,prepared);
  const entry = previous ?? {order:prepared};
  entry.running = Promise.resolve().then(async () => {
    let planned;
    if (!entry.payload) {
      planned = await plan();
    }
    assertCurrent();
    if (hasUnreadableVoiceAfter(snapshot)) {
      if (entry.uncertain) return {state:"submission_pending", text:duplicate(entry).text};
      return {state:interruptedCover.kind, text:interruptedCover.text};
    }
    if (planned?.reply) return planned.reply;
    if (planned) entry.payload = planned.payload;
    assertPreparedCoverCurrent(snapshot, prepared);
    const checked = new Map();
    const nextInput = () => newerQqCoverInputs(snapshot).find(input => !checked.has(input.rawSourceId));
    let input = nextInput();
    if (input) {
      const timeout = AbortSignal.timeout(20_000);
      const reviewSignal = signal ? AbortSignal.any([signal, timeout]) : timeout;
      const pendingSubmission = {mode:prepared.mode, ...reviewableCoverOptions(prepared.args)};
      // Ingress can receive a withdrawal before that newer turn calls its tool.
      // Recheck after each awaited review, then start the worker synchronously.
      do {
        const context = readQqCoverGroupContext(input, prepared.sourceId);
        const outcome = await reviewCoverIntent(api, input, {
          ...context,
          ...(input.previousOf ? {mergedHistoryVeto:true} : {}),
          pendingSubmission, proposal:{action:"check_pending_submission"},
        }, reviewSignal);
        assertCurrent();
        assertPreparedCoverCurrent(snapshot, prepared);
        const contextChanged = !isDeepStrictEqual(context, readQqCoverGroupContext(input, prepared.sourceId));
        if (!outcome?.utterance || contextChanged) {
          if (entry.uncertain) return {state:"submission_pending", text:duplicate(entry).text};
          const result = outcome === "reject" && !contextChanged ? {
            state:"needs_continuation",
            text:"已收到后续要求，上一条翻唱尚未提交。",
          } : {
            state:"unverified_intent",
            text:"暂时无法核验后续消息，上一条翻唱尚未提交。",
          };
          entry.result = result;
          entry.text = result.text;
          return result;
        }
        checked.set(input.rawSourceId, [input,outcome.utterance,context]);
        input = nextInput();
      } while (input);
      if (hasUnreadableVoiceAfter(snapshot)) {
        if (entry.uncertain) return {state:"submission_pending", text:duplicate(entry).text};
        return {state:interruptedCover.kind, text:interruptedCover.text};
      }
      if ([...checked.values()].some(([input, utterance, context]) =>
        readQqCoverUtterance(input) !== utterance ||
        !isDeepStrictEqual(context, readQqCoverGroupContext(input, prepared.sourceId)))) {
        if (entry.uncertain) return {state:"submission_pending", text:duplicate(entry).text};
        return {state:"unverified_intent", text:"后续消息的来源或引用发生变化，上一条翻唱尚未提交。"};
      }
    }
    entry.submitting = true;
    return submit(entry.payload);
  });
  save(state.receipts, prepared.source, entry);
  try {
    const response = await entry.running;
    if (response?.jobId) {
      entry.jobId = response.jobId;
      entry.result = response;
      if (read(state.drafts, actor) === prepared.draft) closeDraft(prepared);
    } else if (!entry.uncertain && !entry.result) {
      state.receipts.delete(prepared.source);
    }
    return response;
  } catch (err) {
    if (entry.submitting) entry.uncertain = true;
    if (!entry.uncertain) state.receipts.delete(prepared.source);
    throw err;
  } finally {
    delete entry.submitting;
    delete entry.running;
  }
}
