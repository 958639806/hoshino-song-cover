import { spawn } from "node:child_process";
import { createHash, randomBytes } from "node:crypto";
import { homedir } from "node:os";
import { dirname, isAbsolute, join } from "node:path";
import { fileURLToPath } from "node:url";
import { buildJsonPluginConfigSchema, definePluginEntry } from "openclaw/plugin-sdk/plugin-entry";
import { isDeepStrictEqual } from "node:util";
import { coverPrompt, coverReplyRules, prepareCover, submitCoverOnce, selectCoverSong, offerSpokenChoices,
  markPaidVoiceConfirmation, stageRepeatShareReply, songSourceHelp } from "./cover-dialog.js";
import { intentModelSchema, numericSongId, reviewCoverCollection, songSourceSchema } from "./intent-review.js";
import { bindQqCoverPrompt, resolveQqCoverRequester, captureQqCompletionRoute, registerQqCoverOrigins,
  deliverQqCover, deliverQqCoverFailure as deliverQqCoverText, sendQqCoverUpdate,
  rememberQqCoverReceipt, qqCoverPayloadReply, qqCoverToolReply,
  storeQqCoverInvocation, takeQqCoverInvocation } from "./qq-completion.js";

const id = "hoshino-paid-song-cover";
const name = "hoshino_paid_song_cover";
const description = "按当前 QQ 对话的含义填写翻唱请求。沿用点歌人在本会话已说明的曲目、范围和模式，只有明确选择付费时才占用 Fish 额度。查询、领取和列音色单独调用。";
const schema = {type:"object",additionalProperties:false,properties:{
  action:{type:"string",enum:["order","new","replace","confirm","cancel","status","queue","collect","voices"],description:"默认 order。另开点歌用 new，保留模式和范围换曲用 replace。对现有待确认的付费点歌表示同意时，只传 confirm。status 可省略任务号查询最近一单。明确要求领取或重发成品时才用 collect。"},
  mode:{type:"string",enum:["ordinary","paid"],description:"只传点歌人已明确选择的模式。"},
  song:{type:"string",minLength:1,maxLength:2048,description:"用户指定的歌名、网易云歌曲 ID 或网易云链接。"},
  songSource:songSourceSchema,
  artist:{type:"string",minLength:1,maxLength:160,description:"点歌人指定的歌手。查歌时与 song 分开传入，选择已展示结果时可单独填写。"},
  choice:{type:"integer",minimum:1,maximum:4,description:"点歌人明确从已展示的网易云结果中选第几项，从 1 开始。"},
  start:{type:"number",minimum:0},seconds:{type:"number",exclusiveMinimum:0},full:{type:"boolean"},
  voice:{type:"string",minLength:1,maxLength:2048},louder:{type:"boolean",description:"用户要求加大人声音量。"},
  jobId:{type:"string",pattern:"^[0-9a-f]{24}$"},
}};
const groupGuard = Symbol.for("openclaw.qqGroupOwnerGuard");
const calls = process[Symbol.for("openclaw.hoshino-paid-cover.calls.v1")] ??= new Map();
const stateKey = Symbol.for("openclaw.hoshino-paid-cover.recovery.v1");
const hash = (...fields) => createHash("sha256").update(JSON.stringify(fields)).digest("hex");
const partLabels = { voice:"试听语音", file:"翻唱 MP3", vocals:"原曲人声", backing:"原曲伴奏", converted:"换声人声" };
const labels = {
  queued:"已受理", running:"正在制作", preparing:"正在准备原曲", separating:"Fish 正在分轨",
  converting:"Fish 正在换声", mixing:"正在调响度和混音", exporting:"正在导出",
  waiting_login:"等待 Fish 网页登录", waiting_input:"等待 Fish 网页操作或导入对应音轨",
  uncertain_charge:"Fish 是否接受本次收费请求尚待核对，已暂停自动提交",
  failed:"失败", succeeded:"已完成",
};
const partStates = { pending:"待发送", sending:"发送中", sent:"已送达", rejected:"QQ 拒收", uncertain:"送达待确认" };

function command(api, operation, payload) {
  const root = api.rootDir && isAbsolute(api.rootDir) ? api.rootDir
    : api.source && isAbsolute(api.source) ? dirname(api.source)
    : dirname(fileURLToPath(import.meta.url));
  const script = join(root, "scripts/jobs.py");
  const python = process.env.HOSHINO_COVER_PYTHON || join(homedir(), ".local/share/hoshino-cover/venv/bin/python");
  return new Promise((resolve,reject) => {
    const proc = spawn(python,[script,operation],
      {cwd:root,stdio:["pipe","pipe","ignore"],timeout:15000});
    let output = "";
    proc.stdin.on("error",()=>{});
    proc.stdout.setEncoding("utf8").on("data",chunk=>{output=(output+chunk).slice(-2*1024*1024);});
    proc.once("error",()=>reject(new Error("付费翻唱后台暂时不可用。")));
    proc.once("close",code=>{
      let reply;
      try { reply=JSON.parse(output); } catch { return reject(new Error("付费翻唱后台未返回有效回执。")); }
      if (code || !reply || reply.error && !reply.jobId) return reject(new Error(reply?.error || "付费翻唱后台未完成本次操作。"));
      resolve(reply);
    });
    proc.stdin.end(JSON.stringify(payload));
  });
}

function payer(api,r) {
  return r?.senderIsOwner === true || (api.pluginConfig?.allowedPayers || []).some(
    a => a.accountId === r?.accountId && a.senderId === r.senderId);
}

function sameReceiptSession(binding, session, run, started, details) {
  if (binding===hash(session,run,"qqbot",started.account)) return true;
  // The owner's DM enters via agent:main:main, while the message tool signs
  // the account-qualified direct session. Verify both the routed peer and the
  // entire signed tuple before accepting this alias.
  const peer=started.sender.toLowerCase();
  return session==="agent:main:main" && /^(?:[a-f0-9]{32}|[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12})$/u.test(peer) &&
    details.channel==="qqbot" && typeof details.to==="string" && details.to.toLowerCase()==="qqbot:c2c:"+peer &&
    binding===hash("agent:main:qqbot:"+started.account+":direct:"+peer,run,"qqbot",started.account);
}

function hooks(api) {
  const coverTurns=new Map(), finalReplies=new Map();
  const store=(map,key,value)=>{
    map.delete(key);
    while(map.size>=1024) map.delete(map.keys().next().value);
    map.set(key,value);
  };
  registerQqCoverOrigins(api);
  api.on("before_prompt_build",(event,ctx)=>{
    const ordinaryEnabled = api.config?.plugins?.entries?.["hoshino-song-cover"]?.enabled === true;
    const musicReviewEnabled = api.config?.plugins?.entries?.["hoshino-music-review"]?.enabled === true;
    let shareReply;
    const requester=bindQqCoverPrompt(event,ctx, ordinaryEnabled ? undefined : actor => {
      shareReply = stageRepeatShareReply({...ctx, requester:actor}, musicReviewEnabled);
    });
    if (ordinaryEnabled) return;
    if ([ctx.requester?.channel,ctx.channel,ctx.messageProvider,ctx.channelId].includes("qqbot")) {
      const rules = coverReplyRules(musicReviewEnabled);
      const prependSystemContext = shareReply ? `当前 QQ 消息只分享了刚刚翻唱的同一首歌曲。直接回复「${shareReply}」。\n${rules}` : rules;
      return {prependSystemContext, appendContext:coverPrompt(requester ? {...ctx,requester} : ctx)};
    }
  });
  api.on("before_tool_call",(event,ctx)=>{
    const reply=qqCoverToolReply(event,ctx);
    const tool=event.toolName.replace(/^(?:mcp__openclaw__|openclaw__|openclaw_direct__)/u, "");
    const run=ctx.runId || event.runId, call=event.toolCallId || ctx.toolCallId;
    const runKey=ctx.sessionKey && run && hash(ctx.sessionKey,run);
    if (runKey) finalReplies.delete(runKey);
    const r=resolveQqCoverRequester(ctx,run);
    const fromUser=runKey && r?.channel==="qqbot" && r.accountId && r.senderId && r.sourceMessageId &&
      [r.trigger,ctx.trigger].every(t=>t==null || t==="user");
    const turn=fromUser && hash(ctx.sessionKey,run,r.accountId,r.senderId,r.sourceMessageId);
    const args=event.params;
    if (tool==="message" && turn && call && args?.action==="send" && args.final===true &&
        args.dryRun!==true && typeof args.message==="string" && args.message.trim() &&
        !["media","mediaUrl","mediaUrls","filePath","path","buffer","contentType","attachment","attachments","buttons",
          "components","card","interactive","presentation","channelData"].some(k=>args[k]!=null) &&
        Date.now()-coverTurns.get(turn)<=120000) {
      store(finalReplies,runKey,{call,account:r.accountId,sender:r.senderId,source:r.sourceMessageId,sent:false,at:Date.now()});
    }
    if (tool!==name && tool!=="hoshino_song_cover") return reply;
    if (turn) store(coverTurns,turn,Date.now());
    if (tool!==name) return;
    if (!fromUser || !call) return {block:true,blockReason:"此次付费翻唱工具调用缺少当前 QQ 用户消息的身份与来源。"};
    const snapshot={sessionKey:ctx.sessionKey,sessionId:ctx.sessionId,runId:run,requester:{...structuredClone(r),trigger:"user"}};
    const guard=globalThis[groupGuard] || process[groupGuard];
    if (/:qqbot:(?:[^:]+:)?group:/iu.test(ctx.sessionKey) &&
        (!guard?.active || !guard.registerReadContext || !guard.registerGeneratedAsset))
      return {block:true,blockReason:"付费翻唱暂未取得本群的音频附件授权。"};
    guard?.registerReadContext?.(snapshot);
    storeQqCoverInvocation(calls,call,{snapshot,args:structuredClone(args),at:Date.now()});
  });
  api.on("after_tool_call",(event,ctx)=>{
    if (event.toolName?.endsWith(name)) calls.delete(event.toolCallId || ctx.toolCallId);
    const run=ctx.runId || event.runId, call=event.toolCallId || ctx.toolCallId;
    if (!ctx.sessionKey || !run) return;
    const key=hash(ctx.sessionKey,run), started=finalReplies.get(key);
    if (!started) return;
    if (!/^(?:(?:mcp__openclaw__|openclaw__|openclaw_direct__))?message$/u.test(event.toolName) ||
        event.error || event.result?.isError) {
      // A concurrent tool may finish after the final send and supply a new
      // outcome, even if its before_tool_call preceded the send.
      finalReplies.delete(key);
      return;
    }
    if (started.call!==call) return;
    const result=event.result, details=result?.details, delivery=details?.messageDelivery;
    const proof=delivery?.currentSourceRouteFact;
    if (Date.now()-started.at>120000 ||
        details?.deliveryStatus!=="sent" || details.sourceReplyRoute!=="current-source" ||
        delivery?.status!=="settled" || delivery.partialDelivery!==false || delivery.sourceReplyDelivered!==true ||
        delivery.sourceRouteDelivered!==true || !delivery.primaryPlatformMessageId ||
        proof?.schema!=="qq-current-source-route-delivery-v1" ||
        !sameReceiptSession(proof.bindingSha256,ctx.sessionKey,run,started,details)) return;
    started.sent=true;
    started.at=Date.now();
  });
  api.on("reply_payload_sending",(event,ctx)=>{
    const {kind,payload}=event, run=event.runId || ctx.runId, session=event.sessionKey || ctx.sessionKey;
    if (!["block","final"].includes(kind) || !run || !session || !ctx.accountId ||
        (event.channel || ctx.channelId)!=="qqbot" || (ctx.channelId && ctx.channelId!=="qqbot") ||
        !payload?.text || typeof payload.text!=="string" ||
        payload.isError || (event.sessionKey && ctx.sessionKey && event.sessionKey!==ctx.sessionKey) ||
        (event.runId && ctx.runId && event.runId!==ctx.runId)) return;
    const sent=finalReplies.get(hash(session,run));
    if (!sent?.sent || sent.account!==ctx.accountId || Date.now()-sent.at>120000) {
      return qqCoverPayloadReply(event,ctx);
    }
    const plain=Object.entries(payload).every(([k,v])=>v==null || k==="text" ||
      (k==="replyToId" && v===sent.source) ||
      (["replyToCurrent","replyToTag"].includes(k) && typeof v==="boolean") ||
      (["isError","isReasoning","isCommentary","audioAsVoice","videoAsNote"].includes(k) && v===false) ||
      (["mediaUrls","attachments"].includes(k) && Array.isArray(v) && !v.length) ||
      (k==="channelData" && typeof v==="object" && !Object.keys(v).length));
    if (plain) {
      return {cancel:true,reason:"qq-cover-status-already-delivered"};
    }
  });
  api.on("message_sent",async(event,ctx)=>{
    if (ctx.channelId!=="qqbot" || !ctx.accountId || event.success!==true || typeof event.content!=="string") return;
    const jobId = /\b([a-f0-9]{24})\b/u.exec(event.content)?.[1];
    const runId = event.runId || ctx.runId, sessionKey=event.sessionKey || ctx.sessionKey;
    if (!jobId || !runId || !sessionKey || !event.to || !/受理|等待|暂停|待核对|已完成|失败/u.test(event.content)) return;
    try { await command(api,"submission-replied",{jobId,runId,sessionKey,accountId:ctx.accountId,target:event.to}); }
    catch { api.logger?.debug?.("[paid-song-cover] submission acknowledgement unavailable"); }
  });
}

function usageText(usage) {
  const stages=[["split","分轨"],["convert","换声"]];
  let total=0, verified=true;
  const detail=stages.map(([key,label])=>{
    const stage=usage?.[key];
    if (Number.isSafeInteger(stage?.credits) && stage.credits>=0) {
      if (stage.kind==="cached" && stage.credits===0) return label+"复用，新增 0 积分";
      if (stage.kind==="actual") {
        total+=stage.credits;
        return label+"实扣 "+stage.credits+" 积分";
      }
      if (stage.kind==="quote") {
        verified=false;
        return label+"报价 "+stage.credits+" 积分，实扣待确认";
      }
    }
    verified=false;
    return label+"实扣待确认";
  });
  const summary=verified?"本单 Fish 实扣 "+total+" 积分":"本单 Fish 实扣总额待确认";
  return summary+"（"+detail.join("；")+"）。";
}

function result(job, submitting) {
  if (job.state==="queue") {
    const lines=["本会话中你的付费翻唱有 "+job.running+" 单制作中、"+job.queued+" 单排队、"+job.paused+" 单暂停。"];
    for (const item of job.jobs) lines.push(item.jobId+"　"+(item.state==="running"?item.stage:labels[item.state])+"。");
    return {content:[{type:"text",text:lines.join("\n")}],details:job};
  }
  if (!job.jobId || job.state==="not_found") return {content:[{type:"text",text:"当前请求人在本会话没有查到对应的付费翻唱任务。"}]};
  const inProduction = job.state==="running" || job.state==="queued";
  if (submitting && inProduction) {
    const receipt = "付费翻唱已受理，任务号 "+job.jobId+"。";
    return {content:[{type:"text",text:"只在最终回复原样发送一次下句。\n"+receipt}],
      details:{state:"accepted",jobId:job.jobId}};
  }
  const phase = (inProduction && (labels[job.stage] || job.stage)) || labels[job.state] || job.state;
  const summary = ["付费翻唱任务 "+job.jobId+"，"+phase+"。"];
  if ((job.state==="failed" || /^(?:waiting_|uncertain_charge)/u.test(job.state)) && job.error) summary.push(job.error);
  if (job.state==="succeeded" && job.parts) for (const [key,label] of Object.entries(partLabels)) {
    if (job.parts[key]) summary.push(label+" "+(partStates[job.parts[key].state] || "待确认"));
  }
  if (!submitting) summary.push(usageText(job.usage));
  summary.push("请告知用户任务号和当前状态。若附有 Fish 用量，请原样保留实扣和报价的区别。成品由插件分别投递。");
  return {content:[{type:"text",text:summary.join("\n")}],details:{state:job.state,jobId:job.jobId,stage:job.stage,usage:job.usage}};
}

async function deliver(api, item) {
  const {scope,jobId,route} = item;
  const job = await command(api,"status",{scope,jobId});
  if (job.state!=="succeeded" && job.state!=="failed") return;
  const routeKey = hash(route.accountId,route.to,route.replyToId);
  const parts = job.state==="failed" ? ["failure"] : [...Object.keys(partLabels),"usage"];
  for (const part of parts) {
    const artifact = job.parts?.[part];
    if (part!=="failure" && artifact?.state!=="pending") continue;
    const attemptId = randomBytes(16).toString("hex");
    let held = false, checked = false;
    const claim = async()=>{
      const r = await command(api,"claim",{scope,jobId,routeKey,attemptId,part,...(part==="usage"?{usage:job.usage}:{})});
      checked = true;
      return held = r.claimed === true;
    };
    let delivery;
    if (part==="usage" || part==="failure") {
      const status=part==="failure"?"失败。"+(job.error||""):"已完成。";
      delivery=await deliverQqCoverText(api,route,"付费翻唱任务 "+jobId+" "+status+usageText(job.usage),claim);
    } else {
      delivery=await deliverQqCover(api,route,artifact,claim,part==="voice"?"voice":"file");
    }
    if (!checked && delivery.state==="rejected") await claim();
    if (held) {
      const outcome = delivery.state==="claimable" || (delivery.state==="rejected" && delivery.retryable) ? "retry" : delivery.state;
      await command(api,"finish",{scope,jobId,part,attemptId,outcome,...(delivery.messageId?{messageId:delivery.messageId}:{})});
    }
  }
}

async function sendProgress(api, item) {
  const {scope,jobId,route,marker} = item;
  const phase = labels[marker];
  if (!phase) return;
  const routeKey = hash(route.accountId,route.to,route.replyToId);
  await sendQqCoverUpdate(api,route,async()=>{
    const {claimed} = await command(api,"claim-progress",{scope,jobId,routeKey,marker});
    if (!claimed) return;
    return "付费翻唱任务 "+jobId+"，"+phase+"。";
  });
}

function recovery(api) {
  const active = new Set();
  let generation = 0, timer;
  api.registerService({
    id:"paid-song-cover-qq-delivery",
    start() {
      const gen=++generation;
      const send = async item=>{
        const key=hash(item.scope,item.jobId,item.route.accountId,item.route.replyToId);
        if (active.has(key)) return;
        active.add(key);
        try { await deliver(api,item); }
        catch { api.logger?.warn?.("[paid-song-cover] QQ delivery will be checked again"); }
        finally { active.delete(key); }
      };
      const poll = async()=>{
        try {
          const {jobs,progress=[]} = await command(api,"pending",{});
          if (generation===gen) await Promise.allSettled(jobs.map(send));
          if (generation===gen) await Promise.allSettled(progress.map(item=>sendProgress(api,item)));
        } catch { api.logger?.warn?.("[paid-song-cover] pending delivery check unavailable"); }
        finally { if (generation===gen) timer=setTimeout(poll,12000).unref(); }
      };
      process[stateKey]=send;
      timer=setTimeout(poll,1000).unref();
    },
    stop(){
      generation++; clearTimeout(timer); delete process[stateKey];
    },
  });
}

const configSchema={type:"object",additionalProperties:false,properties:{intentModel:intentModelSchema,
  intentFallbackModel:{...intentModelSchema, description:"Fallback reviewer when the primary model is unavailable."},
  allowedPayers:{type:"array",items:{
  type:"object",additionalProperties:false,required:["accountId","senderId"],
  properties:{accountId:{type:"string",minLength:1},senderId:{type:"string",minLength:1}}
}}}};
function createPaidCoverTool(api, toolContext) {
  if (toolContext.agentId!=="main" || toolContext.sandboxed) return null;
  return {name,label:"付费翻唱",description,parameters:schema,async execute(callId,args,signal){
    const bound=takeQqCoverInvocation(calls,callId,toolContext);
    if (!bound || Date.now()-bound.at>30*60000 || !isDeepStrictEqual(args,bound.args))
      throw new Error("此次调用未绑定当前 QQ 消息和工具参数。");
    const checkCurrent=()=>{signal?.throwIfAborted();toolContext.assertInvocationCurrent?.();};
    checkCurrent();
    const {snapshot}=bound, r=snapshot.requester;
    const route=captureQqCompletionRoute(toolContext,snapshot);
    if (!route) throw new Error("缺少经核实的 QQ 原消息回传地址，请在点歌会话重试。");
    snapshot.rawSourceId=route.replyToId;
    snapshot.receivedAt=route.receivedAt;
    const sourceSession=r.sourceSessionKey || snapshot.sessionKey;
    const scope=hash(sourceSession,r.accountId,r.senderId);
    const textResult=(state,text)=>({content:[{type:"text",text}],details:{state}});
    if (Object.hasOwn(args,"audio")) return textResult("missing",songSourceHelp);
    const action=args.action ?? "order";
    if (["status","queue","collect","voices"].includes(action)) {
      const withId=action==="status" || action==="collect";
      if (Object.keys(args).some(k=>k!=="action" && !(k==="jobId" && withId)) ||
          (action==="collect" && (typeof args.jobId!=="string" || !/^[a-f0-9]{24}$/u.test(args.jobId)))) {
        throw new Error("请单独查询或领取任务，领取时需要原任务号。");
      }
      if (action==="voices") {
        const {voices,defaultId}=await command(api,"list-voices",{});
        return textResult("voices",voices.map(v=>v.name+(v.id===defaultId?"（默认）":"")).join("、"));
      }
      if (action==="collect") {
        const refused=await reviewCoverCollection(api,snapshot,args.jobId,"paid",signal);
        checkCurrent();
        if (refused) {
          rememberQqCoverReceipt(route,refused);
          return textResult(refused.kind,refused.text);
        }
      }
      const job=action==="queue" ? await command(api,"queue-status",{scope}) :
        await command(api,"status",{scope,...(args.jobId?{jobId:args.jobId}:{latest:true}),...(action==="collect"?{collect:true,route}:{})});
      if (action==="collect" && ["succeeded","failed"].includes(job.state)) void process[stateKey]?.({scope,jobId:job.jobId,route});
      return result(job,false);
    }
    if (!["order","new","replace","confirm","cancel"].includes(action) || args.jobId!==undefined ||
        Object.keys(args).some(k=>!Object.hasOwn(schema.properties,k))) throw new Error("付费翻唱参数无效。");
    if (Object.hasOwn(args,"start") && (!Number.isFinite(args.start) || args.start < 0)) {
      throw new Error("试听起点须为 0 秒或更晚。请只询问合适的起点。");
    }
    if (Object.hasOwn(args,"seconds") && (!Number.isFinite(args.seconds) || args.seconds <= 0)) {
      throw new Error("试听时长须大于 0 秒。请只询问合适的时长。");
    }
    const prepared=await prepareCover(api,snapshot,args,"paid",{signal,assertCurrent:checkCurrent,allowPaid:()=>payer(api,r)});
    if (prepared.kind!=="order") {
      rememberQqCoverReceipt(route,prepared);
      return textResult(prepared.kind,prepared.text);
    }
    if (!payer(api,r)) return textResult("denied","此 QQ 账号没有使用付费翻唱额度的授权。");
    if (prepared.lookupOnly) {
      const {song:title,artist}=prepared.args;
      const found=await command(api,"lookup-song",{title,artist,spokenCandidates:true});
      checkCurrent();
      const {text,songIds}=offerSpokenChoices(snapshot,prepared,found.matches);
      rememberQqCoverReceipt(route,{kind:"needs_song",text,songIds});
      return textResult("needs_song",text);
    }
    const job = await submitCoverOnce(api, snapshot, prepared, {
      assertCurrent:checkCurrent,
      signal,
      submit:payload => command(api,"submit",payload),
      async plan() {
        const {song, songSource, artist, ...options} = prepared.args;
        const recording = prepared.recording;
        const order = {...options,song:recording?.id ?? song};
        let selected;
        if (songSource === "title" || (!numericSongId(song) && !/^https?:\/\//iu.test(song))) {
          const found = await command(api,"lookup-song",{title:song,...(artist ? {artist} : {}),
            ...(prepared.spokenSong ? {spokenCandidates:true} : {})});
          checkCurrent();
          selected = selectCoverSong(snapshot,prepared,found);
          if (!selected.id) return {reply:{...selected,text:selected.text+"本次未提交收费任务。"}};
          order.song = selected.id;
        }
        if (prepared.needsPaidVoiceConfirmation) {
          checkCurrent();
          const label = selected?.label || (recording ?
            [`《${recording.title}》`, recording.artists[0], recording.album].filter(Boolean).join(" · ") :
            song);
          return {reply:markPaidVoiceConfirmation(snapshot,prepared,order,label,selected?.title || recording?.title || song)};
        }
        return {payload:{...order,scope,requestKey:hash(sourceSession,r.accountId,r.senderId,route.replyToId),route}};
      },
    });
    if (["needs_song","awaiting_confirmation","needs_continuation","submission_pending","unverified_intent"].includes(job.state)) {
      rememberQqCoverReceipt(route,{kind:job.state,text:job.text,songIds:job.songIds});
      return textResult(job.state,job.text);
    }
    if (job.state==="succeeded") void process[stateKey]?.({scope,jobId:job.jobId,route});
    return result(job,true);
  }};
}

export default definePluginEntry({
  id,
  name: "付费翻唱",
  description,
  configSchema: buildJsonPluginConfigSchema(configSchema),
  register(api) {
    hooks(api);
    recovery(api);
    api.registerTool(toolContext => createPaidCoverTool(api, toolContext), { name });
  },
});
