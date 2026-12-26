import { strict as assert } from "node:assert";
import { createHash } from "node:crypto";
import { registerHooks } from "node:module";
import test from "node:test";
const ctx = (msg, person="owner", extras={})=>({
  sessionKey:"agent:main:qqbot:group:abc123",runId:"run-"+msg,
  requester:{accountId:"qq-default",senderId:person,sourceMessageId:msg,channel:"qqbot",trigger:"user",
    senderIsOwner:person==="owner",...extras},
});
const shim=(s)=>({url:"data:text/javascript,"+encodeURIComponent(s),shortCircuit:true});

registerHooks({resolve(spec,ctx,next){
  if (spec==="openclaw/plugin-sdk/plugin-entry") return shim("export const definePluginEntry=e=>e;");
  return next(spec,ctx);
}});
const callbacks={},rid="b".repeat(24);
const api={on:(type,callback)=>{callbacks[type]=callback;},registerTool(){},registerService(){}};
const guardKey=Symbol.for("openclaw.qqGroupOwnerGuard");
process[guardKey]={active:true,registerReadContext(){},registerGeneratedAsset(){return true;}};
const plugin=(await import("../../packages/song-cover/index.js")).default;plugin.register(api);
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
  const choice=receiptFixture("choice-repeat","翻唱《样例曲》","你想听哪首？",{direct:true});
  assert.equal(choice("想听哪一首呢？",{replyToId:"choice-repeat",replyToCurrent:true,mediaUrls:[],channelData:{}}),true);
  const repeated=receiptFixture("ordinary-echo","普通翻唱 网易云 11001","这首交给我啦。");
  assert.equal(repeated("已经收到，稍后在这里发给你。",{}, {kind:"final"}),true);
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
  const msg="普通翻唱已受理，任务号 "+rid, command="普通翻唱 11001";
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
  const msg="普通翻唱已受理，任务号 "+rid, command="普通翻唱 11001";
  const signedSession="agent:main:qqbot:qq-default:direct:"+peer;
  const opt={direct:true,peer:peer.toUpperCase(),signedSession,details:{channel:"qqbot",to:"qqbot:c2c:"+peer.toUpperCase()}};
  assert.equal(receiptFixture("dm-alias",command,msg,opt)(msg),true);
  for(const [i,change] of [{direct:false},{peer:other},{signedSession:signedSession.replace("qq-default","other")},
      {details:{channel:"qqbot",to:"qqbot:c2c:"+other}},{details:{channel:"qqbot",to:"qqbot:group:"+peer}},
      {details:{channel:"other",to:"qqbot:c2c:"+peer}},{details:{}}].entries()) {
    assert.equal(receiptFixture("wrong-dm-alias-"+i,command,msg,{...opt,...change})(msg),undefined);
  }
});
