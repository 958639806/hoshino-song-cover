import { strict as assert } from "node:assert";
import { createHash } from "node:crypto";
import { EventEmitter } from "node:events";
import { registerHooks, syncBuiltinESMExports } from "node:module";
import child from "node:child_process";
import { PassThrough, Writable } from "node:stream";
import test from "node:test";
const ctx = (msg, person="owner", extras={})=>({
  sessionKey:"agent:main:qqbot:group:abc123",runId:"run-"+msg,
  requester:{accountId:"qq-default",senderId:person,sourceMessageId:msg,channel:"qqbot",trigger:"user",
    senderIsOwner:person==="owner",...extras},
});
const shim=(s)=>({url:"data:text/javascript,"+encodeURIComponent(s),shortCircuit:true});
const utterances=globalThis.fishTestUtterances=new Map();
registerHooks({resolve(s,c,next){
  if(s==="openclaw/plugin-sdk/plugin-entry") return shim("export const definePluginEntry=entry=>entry, buildJsonPluginConfigSchema=schema=>({jsonSchema:schema})");
  if(s==="./qq-completion.js")return shim(`export const bindQqCoverPrompt=()=>undefined,resolveQqCoverRequester=c=>c.requester;
    export const hasUnavailableQqVoiceTranscript=()=>false,followsQqCoverInput=()=>false;
    export const previousQqCoverText=()=>undefined;
    export const readQqCoverMergedLeadIn=()=>[];
    export const readQqCoverUtterance=s=>globalThis.fishTestUtterances.get(s.rawSourceId || s.requester.sourceMessageId);
    export const newerQqCoverInputs=()=>[];
    export const hasUnreadableVoiceAfter=()=>false,readQqCoverGroupContext=()=>({});
    export const qqCoverDraftIdentity=s=>JSON.stringify([s.sessionKey,s.requester.accountId,s.requester.senderId,s.sessionId]);
    export const rememberQqCoverReceipt=()=>{},rememberQqCoverShareReply=()=>false,qqCoverPayloadReply=()=>undefined,qqCoverToolReply=()=>undefined;
    export const registerQqCoverOrigins=(a,f)=>{a.received=f};
    export function captureQqCompletionRoute(t,s){return {sessionKey:s.sessionKey,accountId:s.requester.accountId,senderId:s.requester.senderId,replyToId:s.requester.sourceMessageId,to:'qqbot:group:abc123'}}
    export const storeQqCoverInvocation=(calls,id,value)=>calls.set(id,value);
    export function takeQqCoverInvocation(calls,id,context) {
      const value=calls.get(id);
      if (value?.snapshot.sessionKey!==context.sessionKey) return;
      calls.delete(id);
      return value;
    }
    export const deliverQqCover=async(a,r,x,c,p)=>globalThis.fishTestSend(x,c,p);
    export const deliverQqCoverFailure=async(a,r,text,c)=>globalThis.fishTestSend({fileName:text},c,'text');
    export const sendQqCoverUpdate=async(a,r,c)=>{let text=await c(); if(text) globalThis.fishTestNotices.push([r,text]);};`);
  return next(s,c);
}});
const ops=[],outbound=[],callbacks={};
const notices=globalThis.fishTestNotices=[];
let progress=[],waiting=false,submitState;
let usage={split:{kind:"actual",credits:400},convert:{kind:"actual",credits:370}};
const rid="b".repeat(24), parts={};
for(const p of ["voice","file","vocals","backing","converted"]) parts[p]={path:"/safe/"+p,sha256:"a".repeat(64),fileName:p+".mp3",state:"pending"};
parts.usage={state:"pending"};
const original=child.spawn;
child.spawn=(_cmd,argv)=>{
  const p=new EventEmitter();p.stdout=new PassThrough();
  let data="";p.stdin=new Writable({write(c,e,cb){data+=c;cb();},final(cb){
    const op=argv.at(-1),d=JSON.parse(data);ops.push({op,d});
    let r={};
    if(op==="list-voices"){
      assert.match(argv.at(-2),/jobs\.py$/);
      r={defaultId:"one",voices:[{id:"one",name:"参考声"},{id:"two",name:"艾斯贼   老牧师"}]};
    }
    if(op==="lookup-song")r={matches:d.title==="样例曲"?[{title:"样例曲",id:"54321"}]:[{title:d.title,id:"12345",artist:"歌手甲"},{title:d.title,id:"12346"}]};
    if(op==="submit"||op==="status")r={jobId:rid,state:"succeeded",parts,usage};
    if(op==="submit" && submitState)r={jobId:rid,state:submitState,stage:"准备音频"};
    if(op==="pending")r={jobs:[]};
    if(op==="pending" && progress.length)r={jobs:[],progress};
    if(op==="status" && waiting)r={jobId:rid,state:"waiting_login",stage:"Fish 分轨",error:"请登录 Fish。",usage};
    if(op==="claim-progress")r={claimed:d.marker==="waiting_login"};
    if(op==="claim")r={claimed:parts[d.part].state==="pending"};
    if(op==="finish"){parts[d.part].state=d.outcome;r={updated:true};}
    setImmediate(()=>{p.stdout.end(JSON.stringify(r));p.emit("close",0);});cb();
  }});return p;
};
syncBuiltinESMExports();
globalThis.fishTestSend=async(x,c,p)=>{ if(!await c())return{state:"claimable"};outbound.push([p,x.fileName]);return{state:"sent",messageId:"qq-"+outbound.length};};
const api={
  on:(type,f)=>callbacks[type]=f,
  pluginConfig:{intentModel:"fixture/intent-review"},
  runtime:{llm:{async complete(request) {
    assert.equal(request.model,"fixture/intent-review");
    const {utterance,proposal,draft}=JSON.parse(request.messages[0].content);
    assert.equal(utterance.kind,"text");
    const expected = proposal.action === "new" ? `另开一单付费翻唱《${proposal.song}》。` :
      draft ? "这首用付费版。" : "请整曲翻唱网易云歌曲 12345。";
    assert.equal(utterance.text,expected);
    return {text:'{"decision":"accept"}'};
  }}},
  registerService:s=>api.service=s,
  registerTool(factory, {name}) {
    assert.equal(name,"hoshino_paid_song_cover");
    this.createTool=factory;
  },
};
const guardKey=Symbol.for("openclaw.qqGroupOwnerGuard");
process[guardKey]={active:true,registerReadContext(){},registerGeneratedAsset(){return true;}};
const plugin=(await import("../../packages/song-cover-paid/index.js")).default;plugin.register(api);
function receiptFixture(msg, mode, first, {stamp=true, params={}, proof={}, details={}, direct=false, peer, signedSession,
    beforeReceipt, toolError, isError}={}) {
  const c=ctx(msg);
  if (peer) c.requester.senderId=peer;
  if (direct) c.sessionKey="agent:main:main";
  const connector={sessionKey:c.sessionKey,runId:c.runId,channelId:"qqbot",accountId:c.requester.accountId};
  if(mode) callbacks.before_tool_call({toolName:"hoshino_song_cover",toolCallId:"order-"+msg,params:{song:"样例曲"}},c);
  const send={toolName:"openclaw__message",toolCallId:"send-"+msg,params:{action:"send",final:true,message:first,...params}};
  const bindingSha256=createHash("sha256").update(JSON.stringify([signedSession || c.sessionKey,c.runId,"qqbot",connector.accountId])).digest("hex");
  if(stamp) callbacks.before_tool_call(send,c);
  beforeReceipt?.(c);
  callbacks.after_tool_call({...send,error:toolError,result:{isError,details:{deliveryStatus:"sent",sourceReplyRoute:"current-source",
    messageDelivery:{status:"settled",partialDelivery:false,sourceReplyDelivered:true,sourceRouteDelivered:true,
      primaryPlatformMessageId:"qq-id",currentSourceRouteFact:{schema:"qq-current-source-route-delivery-v1",bindingSha256},
      ...proof},...details}}},{sessionKey:c.sessionKey,runId:c.runId});
  return (text, payload={}, event={}, context={})=>callbacks.reply_payload_sending({
    kind:"block",sessionKey:c.sessionKey,runId:c.runId,channel:"qqbot",payload:{text,...payload},...event
  },{...connector,...context})?.cancel;
}
test("one settled final QQ text closes its cover turn regardless of phrasing",()=>{
  const choice=receiptFixture("choice-repeat","翻唱《样例曲》","你想走哪个版本？",{direct:true});
  assert.equal(choice("要普通还是付费呢？",{replyToId:"choice-repeat",replyToCurrent:true,mediaUrls:[],channelData:{}}),true);
  const paid=receiptFixture("paid-repeat","付费翻唱 网易云 11001","这首交给我啦。");
  assert.equal(paid("已经收到，稍后在这里发给你。",{}, {kind:"final"}),true);
  const ordinary=receiptFixture("free-repeat","普通翻唱 网易云 11001","收到。");
  assert.equal(ordinary("《样例曲》开始制作啦。"),true);
  const query=ctx("ordinary-query");
  callbacks.before_tool_call({toolName:"hoshino_song_cover",toolCallId:"query",params:{jobId:rid}},query);
  assert.equal(receiptFixture("ordinary-query",null,"普通翻唱任务 "+rid+" 已完成")("普通翻唱任务 "+rid+" 已完成"),true);
});
test("a new action or concurrent tool outcome reopens this run even when the first send's ACK is late",()=>{
  const mode="普通翻唱 网易云 11001", tool={toolName:"hoshino_song_cover",toolCallId:"status",params:{jobId:rid}};
  const start=c=>callbacks.before_tool_call(tool,c);
  const finish=(c,error)=>callbacks.after_tool_call({...tool,error,result:{details:{state:"mixing"}}},c);
  const phase="正在混音。";
  const c=ctx("new-outcome"), check=receiptFixture("new-outcome",mode,"点歌收到了。");
  start(ctx("other-turn"));
  assert.equal(check(phase),true);
  start(c);
  assert.equal(check(phase),undefined);
  finish(c);
  assert.equal(check(phase),undefined);
  const updated=receiptFixture("new-outcome",mode,phase);
  assert.equal(updated("开始调整伴奏音量了。"),true);
  for(const [i,beforeReceipt] of [start, c=>finish(c), c=>finish(c,"后台失败")].entries()){
    const late=receiptFixture("late-receipt-"+i,mode,"收到。",{beforeReceipt});
    assert.equal(late(phase),undefined);
  }
  const concurrent=ctx("parallel"), late=receiptFixture("parallel",mode,"开始了。");
  finish(concurrent,"后台失败");
  assert.equal(late("服务器报错，生成失败。"),undefined);
});
test("QQ cover echo suppression requires settled current-source delivery and preserves other payloads",()=>{
  const msg="付费翻唱已受理，任务号 "+rid, command="付费翻唱 11001";
  for(const [i,opt] of [{stamp:false},{params:{dryRun:true}},{params:{final:false}},{toolError:"network"},{isError:true},
      {params:{media:"track.mp3"}},{params:{presentation:{}}},{params:{mediaUrls:["mix.mp3"]}},
      {proof:{partialDelivery:true}},{proof:{status:"failed"}},
      {proof:{sourceReplyDelivered:false}},{proof:{sourceRouteDelivered:false}},{proof:{primaryPlatformMessageId:""}},
      {proof:{currentSourceRouteFact:{schema:"qq-current-source-route-delivery-v1",bindingSha256:"0".repeat(64)}}},
      {details:{sourceReplyRoute:"other"}}].entries()) {
    assert.equal(receiptFixture("no-proof-"+i,command,msg,opt)(msg),undefined);
  }
  assert.equal(receiptFixture("unrelated",null,msg)(msg),undefined);
  const check=receiptFixture("must-preserve",command,msg);
  for(const payload of [{isError:true},{mediaUrl:"track.mp3"},{attachments:[{url:"track.mp3"}]},
      {audioAsVoice:true},{presentation:{text:msg}},{interactive:{}},{channelData:{buttons:[]}},
      {replyToId:"another-source"},{isCommentary:true}]) assert.equal(check(msg,payload),undefined);
  for(const event of [{sessionKey:"other-session"},{runId:"other-run"},{channel:"slack"},{kind:"tool"}]) {
    assert.equal(check(msg,{},event),undefined);
  }
  for(const context of [{accountId:"other"},{channelId:"slack"},{sessionKey:"other"},{runId:"other"}]) {
    assert.equal(check(msg,{},{},context),undefined);
  }
  assert.equal(check(msg),true);
});
test("owner DM alias uses the same signed direct peer and account on the active QQ turn",()=>{
  const peer="c".repeat(32), other="d".repeat(32);
  const msg="付费翻唱已受理，任务号 "+rid, command="付费翻唱 11001";
  const signedSession="agent:main:qqbot:qq-default:direct:"+peer;
  const opt={direct:true,peer:peer.toUpperCase(),signedSession,details:{channel:"qqbot",to:"qqbot:c2c:"+peer.toUpperCase()}};
  assert.equal(receiptFixture("dm-alias",command,msg,opt)(msg),true);
  for(const [i,change] of [{direct:false},{peer:other},{signedSession:signedSession.replace("qq-default","other")},
      {details:{channel:"qqbot",to:"qqbot:c2c:"+other}},{details:{channel:"qqbot",to:"qqbot:group:"+peer}},
      {details:{channel:"other",to:"qqbot:c2c:"+peer}},{details:{}}].entries()) {
    assert.equal(receiptFixture("wrong-dm-alias-"+i,command,msg,{...opt,...change})(msg),undefined);
  }
});
test("only a bound model invocation submits, then reports every paid output and its charges",async t=>{
  t.after(()=>{api.service.stop();child.spawn=original;syncBuiltinESMExports();delete process[guardKey];});
  t.mock.method(globalThis,"fetch",async url=>{
    assert.equal(url.origin,"https://music.163.com");
    assert.equal(url.pathname,"/api/song/detail/");
    assert.deepEqual(JSON.parse(url.searchParams.get("ids")),[12345]);
    return Response.json({songs:[{id:12345,name:"同名",artists:[{name:"歌手甲"}]}]});
  });
  assert.equal(callbacks.before_dispatch,undefined);
  assert.equal(callbacks.before_prompt_build({currentUserMessage:"付费翻唱 9999"},{}),undefined);
  const invoke=async(options,c,actual=options)=>{
    const toolCall={toolName:"hoshino_paid_song_cover",params:options,toolCallId:"call"};
    const gate=callbacks.before_tool_call(toolCall,c);
    if (gate?.block) throw Error(gate.blockReason);
    return api.createTool({agentId:"main",sessionKey:c.sessionKey}).execute("call",actual);
  };
  const c=ctx("bound-create");
  await assert.rejects(invoke({action:"voices"},c,{mode:"paid",song:"12345"}),/未绑定/u);
  assert.match((await invoke({mode:"paid",audio:"/wrong/inbound"},c)).content[0].text,/网易云歌曲链接/u);
  assert.equal(ops.length,0);
  const voices=await invoke({action:"voices"},c);
  assert.match(voices.content[0].text,/参考声（默认）/u);
  utterances.set("no-credit",{kind:"text",text:"请整曲翻唱网易云歌曲 12345。"});
  assert.equal((await invoke({mode:"paid",song:"12345"},ctx("no-credit","stranger"))).details.state,"denied");
  assert.equal(ops.filter(v=>v.op==="submit").length,0);
  utterances.set("draft-start",{kind:"text",text:"请整曲翻唱网易云歌曲 12345。"});
  utterances.set("bound-create",{kind:"text",text:"这首用付费版。"});
  assert.equal((await invoke({song:"12345",full:true},ctx("draft-start"))).details.state,"missing");
  api.service.start();
  const r=await invoke({mode:"paid"},c);
  assert.equal(r.details.jobId,rid);
  for(let i=0;i<100 && parts.usage.state==="pending";i++) await new Promise(resolve=>setTimeout(resolve,1));
  assert.deepEqual(outbound.map(e=>e[0]),["voice","file","file","file","file","text"]);
  assert.match(outbound.at(-1)[1],/本单 Fish 实扣 770 积分（分轨实扣 400 积分；换声实扣 370 积分）/u);
  assert.deepEqual(ops.find(x=>x.op==="claim" && x.d.part==="usage").d.usage,usage);
  assert.equal(ops.find(x=>x.op==="submit").d.full,true);
  assert.deepEqual(ops.filter(x=>x.op==="finish").map(x=>x.d.part),Object.keys(parts));
  const repeated=await invoke({mode:"paid"},c);
  assert.equal(repeated.details.state,"duplicate");
  assert.equal(ops.filter(v=>v.op==="submit").length,1);
  await new Promise(resolve=>setTimeout(resolve,5));
  assert.equal(outbound.length,6);
  const viaTitle=(title,ref)=>{
    utterances.set(ref,{kind:"text",text:`另开一单付费翻唱《${title}》。`});
    return invoke({action:"new",mode:"paid",song:title},ctx(ref));
  };
  await viaTitle("样例曲","exact");
  assert.equal(ops.filter(v=>v.op==="submit").at(-1).d.song,"54321");
  const submits=ops.filter(v=>v.op==="submit").length;
  const choices=await viaTitle("同名","ambiguous");
  assert.equal(choices.details.state,"needs_song");
  assert.match(choices.content[0].text,/1\. 同名 · 歌手甲\n2\. 同名/u);
  assert.equal(ops.filter(v=>v.op==="submit").length,submits);
  for(const state of ["queued","running"]){
    submitState=state;
    const launch=await viaTitle("样例曲","start-"+state);
    assert.equal(launch.details.state,"accepted");
    assert.equal(launch.details.stage,undefined);
    assert.equal(launch.content[0].text.split("\n").at(-1),"付费翻唱已受理，任务号 "+rid+"。");
    assert.doesNotMatch(launch.content[0].text,/准备|制作|分轨|排队/);
  }
  submitState="waiting_login";
  const blocked=await viaTitle("样例曲","start-paused");
  assert.equal(blocked.details.state,"waiting_login");
  assert.match(blocked.content[0].text,/等待 Fish 网页登录/);
  submitState=undefined;
  const ack={success:true,content:"付费翻唱已受理，任务号 "+rid+"。",runId:"run-start-running",
    sessionKey:"agent:main:qqbot:group:abc123",to:"qqbot:group:abc123"};
  const dest={channelId:"qqbot",accountId:"qq-default"};
  await callbacks.message_sent({...ack,success:false},dest);
  await callbacks.message_sent({...ack,runId:undefined},dest);
  await callbacks.message_sent(ack,{...dest,channelId:"slack"});
  assert.equal(ops.filter(x=>x.op==="submission-replied").length,0);
  await callbacks.message_sent(ack,dest);
  assert.deepEqual(ops.filter(x=>x.op==="submission-replied").map(x=>x.d),[{jobId:rid,runId:ack.runId,
    sessionKey:ack.sessionKey,accountId:dest.accountId,target:ack.to}]);
  waiting=true;
  const probe=ctx("query-progress"), query={action:"status",jobId:rid};
  usage={split:{kind:"cached",credits:0},convert:{kind:"quote",credits:400}};
  const read=await invoke(query,probe);
  assert.match(read.content[0].text,/等待 Fish 网页登录/);
  assert.doesNotMatch(read.content[0].text,/Fish 分轨/);
  assert.match(read.content[0].text,/实扣总额待确认（分轨复用，新增 0 积分；换声报价 400 积分，实扣待确认）/u);
  for(const [receipt,match] of [
      [{split:{kind:"actual",credits:0},convert:{kind:"cached",credits:0}},/本单 Fish 实扣 0 积分/u],
      [{split:{kind:"cached",credits:0},convert:{kind:"actual",credits:300}},/本单 Fish 实扣 300 积分/u],
      [null,/实扣总额待确认（分轨实扣待确认；换声实扣待确认）/u]
  ]) {
    usage=receipt;
    assert.match((await invoke(query,probe)).content[0].text,match);
  }
  assert.equal(notices.length,0);
  const origin=ops.find(x=>x.op==="submit").d;
  progress=[{scope:origin.scope,jobId:rid,route:origin.route,marker:"waiting_login"}];
  for(let i=0;i<160 && !notices.length;i++) await new Promise(resolve=>setTimeout(resolve,10));
  assert.equal(notices.length,1);
  assert.equal(notices[0][0].replyToId,origin.route.replyToId);
  assert.match(notices[0][1],/等待 Fish 网页登录/);

});
