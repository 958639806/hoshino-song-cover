import { strict as assert } from "node:assert";
import { createHash } from "node:crypto";
import { registerHooks } from "node:module";
import test from "node:test";


registerHooks({resolve(spec,ctx,next){
  if (spec==="openclaw/plugin-sdk/plugin-entry") return {url:"data:text/javascript,export const definePluginEntry=e=>e",shortCircuit:true};
  return next(spec,ctx);
}});
const plugin=(await import("../../packages/song-cover/index.js")).default;
const owner="A".repeat(32);
function fixture(){
  const hooks={},api={sent:[],on:(type,listener)=>{hooks[type]=listener},registerService(){},registerTool(){}};
  plugin.register(api);
  function receive(content,messageId,overrides={}){
    const origin={sessionKey:"agent:main:main",accountId:"default",senderId:owner,replyToId:messageId,...overrides};
    api.ingress?.({content},origin);
    const ctx={channelId:"qqbot",messageId,senderId:origin.senderId,accountId:origin.accountId,sessionKey:origin.sessionKey,
      runId:"run-"+messageId,requester:{channel:"qqbot",trigger:"user",sourceMessageId:messageId,senderId:origin.senderId,
      accountId:origin.accountId,senderIsOwner:true}};
    return ctx;
  }
  return {hooks,api,receive};
}
function toolDelivery(hooks,ctx,{settled=true}={}){
  const event={toolName:"message",toolCallId:"send-"+ctx.messageId,params:{action:"send",final:true,message:"工具发出的答复",replyTo:ctx.messageId}};
  hooks.before_tool_call(event,ctx);
  const to=ctx.senderId.toLowerCase(), session=`agent:main:qqbot:${ctx.accountId}:direct:${to}`;
  const binding=createHash("sha256").update(JSON.stringify([session,ctx.runId,"qqbot",ctx.accountId])).digest("hex");
  hooks.after_tool_call({...event,result:{details:{channel:"qqbot",to:"qqbot:c2c:"+to,sourceReplyRoute:"current-source",deliveryStatus:"sent",
    messageDelivery:{status:settled?"settled":"unknown",partialDelivery:false,sourceReplyDelivered:true,sourceRouteDelivered:true,
      primaryPlatformMessageId:"tool-result-123",currentSourceRouteFact:{schema:"qq-current-source-route-delivery-v1",bindingSha256:binding}}}}},
    {sessionKey:ctx.sessionKey,runId:ctx.runId});
  return (extra={})=>hooks.reply_payload_sending({kind:"block",channel:"qqbot",sessionKey:ctx.sessionKey,runId:ctx.runId,
    payload:{text:"正常回复改述了同一结果",...extra}},ctx)?.cancel;
}

test("only the final reply for a real cover tool call is eligible for duplicate suppression",()=>{
  const {receive,hooks,api}=fixture();
  const initial=receive("普通翻唱 12345 整曲","request");
  assert.equal(hooks.before_dispatch,undefined);
  assert.equal(api.ingress,undefined);
  assert.equal(toolDelivery(hooks,initial)(),undefined);
  hooks.before_tool_call({toolName:"hoshino_song_cover",toolCallId:"ordinary-call",params:{song:"12345",mode:"ordinary",full:true}},initial);
  assert.equal(toolDelivery(hooks,initial)(),true);
  for(const [i,text] of ["用另一个来源","？","那用付费吧"].entries()) {
    const followup=receive(text,"followup-"+i);
    assert.equal(toolDelivery(hooks,followup)(),undefined);
  }
  assert.deepEqual(api.sent,[]);
});
