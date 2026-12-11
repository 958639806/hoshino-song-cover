import assert from "node:assert/strict";
import {createHash} from "node:crypto";
import child from "node:child_process";
import { EventEmitter } from "node:events";
import { registerHooks, syncBuiltinESMExports } from "node:module";
import { PassThrough, Writable } from "node:stream";
import test from "node:test";

// Keep real QQ receipt validation and both plugins' real authorization hooks.
// The host SDK registers the tool, and the worker I/O below records its payloads.
registerHooks({resolve(specifier,ctx,next) {
  if (specifier !== "openclaw/plugin-sdk/plugin-entry") return next(specifier,ctx);
  const stub = "export const definePluginEntry=entry=>entry, buildJsonPluginConfigSchema=schema=>({jsonSchema:schema})";
  return {url:"data:text/javascript,"+encodeURIComponent(stub),shortCircuit:true};
}});
const paid = (await import("../../packages/song-cover-paid/index.js")).default;
const ordinary = (await import("../../packages/song-cover/index.js")).default;
const readerKey = Symbol.for("openclaw.hoshino-song-cover.qq-utterance.v1");
const sources = new WeakMap();

function host(plugin) {
  const hooks = {};
  const api = {
    on:(name,callback)=>{hooks[name]=callback},
    registerService(){},
    registerTool(factory, {name}) {
      assert.equal(name,plugin.id.replaceAll("-","_"));
      this.createTool=factory;
    },
    pluginConfig:{intentModel:"fixture/reviewer"},
    runtime:{channel:{outbound:{loadAdapter:async()=>null}},
      llm:{complete:async () => ({text:'{"decision":"accept"}'})}},
  };
  plugin.register(api);
  return {api,hooks};
}

function receive(host, event, context, text = event.content) {
  if (typeof text === "string") sources.set(event,{kind:"text",text});
  host.hooks.message_received(event,context);
}

function mockWorker(t, outcome = () => undefined) {
  const jobId = "f".repeat(24), ops = [];
  const original = child.spawn;
  const originalReader = process[readerKey];
  const originalFetch = globalThis.fetch;
  process[readerKey] = event => sources.get(event);
  globalThis.fetch = async url => {
    assert.equal(url.origin,"https://music.163.com");
    const [id] = JSON.parse(url.searchParams.get("ids"));
    return Response.json({songs:[{id,name:"样例曲",artists:[]}]});
  };
  child.spawn = (_exe,argv) => {
    const proc = new EventEmitter();
    proc.stdout = new PassThrough();
    proc.stdin = new Writable({write(data,_,done) {
      const op = argv.at(-1), payload = JSON.parse(data);
      ops.push({op,payload});
      const mocked = outcome(op,payload);
      const reply = op === "lookup-song" ? {matches:[{title:"样例曲",id:"11001"}]} :
        {state:"failed",jobId,error:"测试队列回执"};
      done();
      queueMicrotask(()=>{proc.stdout.end(JSON.stringify(mocked?.reply ?? reply));proc.emit("close",mocked?.code ?? 0)});
    }});
    return proc;
  };
  syncBuiltinESMExports();
  t.after(()=>{
    child.spawn=original;
    globalThis.fetch=originalFetch;
    if (originalReader) process[readerKey]=originalReader;
    else delete process[readerKey];
    syncBuiltinESMExports();
  });
  return {jobId,ops};
}

test("QQ text only records an ingress receipt; a model tool call binds exactly that source", async t => {
  const sender="a".repeat(32), session="agent:main:main", account="structured-owner";
  const to="qqbot:c2c:"+sender;
  const p=host(paid), {ops}=mockWorker(t,op=>op==="submit"?{reply:{state:"queued",jobId:"f".repeat(24)}}:undefined);
  const receipt=(id,content,actor=sender)=>{
    const target="qqbot:c2c:"+actor;
    receive(p,{messageId:id,senderId:actor,content,timestamp:Date.now(),metadata:{originatingTo:target}},
      {accountId:account,sessionKey:session,channelId:"qqbot",conversationId:target});
  };
  const call=async(id,args,overrides={},actual=args)=>{
    const requester={channel:"qqbot",accountId:account,senderId:sender,sourceMessageId:id,senderIsOwner:true,trigger:"user",...overrides};
    const ctx={sessionKey:session,runId:"run-"+id,requester};
    const pre=p.hooks.before_tool_call({toolName:"hoshino_paid_song_cover",toolCallId:"call",params:args},ctx);
    if(pre?.block) throw Error(pre.blockReason);
    return p.api.createTool({agentId:"main",sessionKey:session,requesterSenderId:requester.senderId,
      agentAccountId:account,deliveryContext:{channel:"qqbot",accountId:account,to}}).execute("call",actual);
  };
  for(const [i,text] of ["/翻唱 付费 12345 整曲","这首翻唱真好听","我刚才举例，别扣费"].entries()) receipt("alone-"+i,text);
  assert.equal(p.hooks.before_dispatch,undefined);
  assert.equal(ops.length,0);
  const fields={song:"样例曲",full:true,louder:true};
  receipt("song","唱一整首样例曲");
  assert.equal((await call("song",fields)).details.state,"missing");
  receipt("choose","走付费那个");
  const idFor=id=>"channel-user:v1:"+createHash("sha256").update(JSON.stringify(["qqbot",account,to,id])).digest("hex");
  const prompt=(run,id,overrides={})=>p.hooks.before_prompt_build({currentUserMessageId:idFor(id),currentUserMessage:"用户示例"},
    {sessionKey:session,channel:"qqbot",accountId:account,senderId:sender,runId:run,trigger:"user",...overrides});
  receipt("another-message","打断一下");
  prompt("run-choose","choose");
  await assert.rejects(call("forged",{mode:"paid"}),/回传/u);
  await assert.rejects(call("choose",{mode:"paid"},{senderId:"b".repeat(32)}),/来源/u);
  await assert.rejects(call("choose",{mode:"paid"},{trigger:"heartbeat"}),/来源/u);
  await assert.rejects(call("choose",{mode:"paid"},{},{mode:"paid",song:"54321"}),/未绑定/u);
  assert.equal((await call("choose",{mode:"paid"},{sourceMessageId:undefined,trigger:undefined})).details.state,"accepted");
  const admissions=ops.filter(x=>x.op==="submit");
  assert.equal(admissions.length,1);
  assert.equal(admissions[0].payload.full,true);
  assert.equal(admissions[0].payload.louder,true);
  assert.equal(admissions[0].payload.song,"11001");
  assert.equal(admissions[0].payload.route.replyToId,"choose");
  assert.equal(admissions[0].payload.route.to,to);
  assert.equal((await call("choose",{mode:"paid"})).details.state,"duplicate");
  assert.equal(ops.filter(x=>x.op==="submit").length,1);
  receipt("query","刚才那单到了哪一步");
  await call("query",{action:"status"});
  assert.deepEqual(ops.at(-1).payload,{scope:admissions[0].payload.scope,latest:true});
  const jobId=admissions[0].payload.requestKey.slice(0,24);
  const beforeCollect=ops.length;
  assert.equal((await call("query",{action:"collect",jobId})).details.state,"missing");
  assert.equal(ops.length,beforeCollect);
  receipt("collect","请重新发一下付费翻唱成品 "+jobId);
  await call("collect",{action:"collect",jobId});
  assert.equal(ops.at(-1).payload.route.replyToId,"collect");
  await assert.rejects(call("query",{action:"status",song:"7777"}),/单独查询/u);
  await assert.rejects(call("query",{action:"collect"}),/任务号/u);
  const nonOwner={senderIsOwner:false};
  p.api.pluginConfig.allowedPayers=[{accountId:"another-account",senderId:sender}];
  receipt("allowlisted","给网易云歌曲 11001 做个 30 秒付费试听");
  const order={action:"new",mode:"paid",song:"11001",seconds:30};
  const commandsBeforeDenial=ops.length;
  assert.equal((await call("allowlisted",order,nonOwner)).details.state,"denied");
  assert.equal(ops.length,commandsBeforeDenial);
  p.api.pluginConfig.allowedPayers[0].accountId=account;
  assert.equal((await call("allowlisted",order,nonOwner)).details.state,"accepted");
  assert.equal(ops.filter(x=>x.op==="submit").length,2);
  prompt("run-mixed","choose");
  prompt("run-mixed","another-message");
  await assert.rejects(call("mixed",{song:"11001",mode:"paid"},{sourceMessageId:undefined}),/来源/u);
  await assert.rejects(call("unmapped",{song:"11001",mode:"paid"},{sourceMessageId:undefined}),/来源/u);
});

test("a 12.3 QQ group order stays with the admitted member and group",async t=>{
  const {ops}=mockWorker(t,op=>op==="submit" ? {reply:{state:"queued",jobId:"d".repeat(24)}} : undefined);
  const p=host(paid), accountId="group-test", senderId="2".repeat(32), group="group-one", to="qqbot:group:"+group;
  const sessionKey=`agent:main:qqbot:${accountId}:group:${group}`, runId="group-submit", messageId="qq-source-entry";
  const guard=Symbol.for("openclaw.qqGroupOwnerGuard"), original=process[guard];
  t.after(()=>{if(original) process[guard]=original;else delete process[guard]});
  const ingress={channelId:"qqbot",accountId,conversationId:to,sessionKey};
  receive(p,{senderId,messageId,timestamp:Date.now(),content:"用付费版整曲翻唱网易云 11002。",metadata:{originatingTo:to}},ingress);
  const stamp="channel-user:v1:"+createHash("sha256").update(JSON.stringify(["qqbot",accountId,to,messageId])).digest("hex");
  p.hooks.before_prompt_build({currentUserMessageId:stamp},{sessionKey,runId,channel:"qqbot",senderId,accountId,trigger:"user"});
  const requester={channel:"qqbot",senderId,accountId,senderIsOwner:true};
  const call=async(r,destination=to)=>{
    const args={song:"11002",mode:"paid",full:true};
    const pre=p.hooks.before_tool_call({toolName:"hoshino_paid_song_cover",params:args,toolCallId:"group"},{sessionKey,runId,requester:r,trigger:"user"});
    if(pre?.block) throw Error(pre.blockReason);
    const tool=p.api.createTool({agentId:"main",sessionKey,runId,requesterSenderId:r.senderId,
      agentAccountId:r.accountId,deliveryContext:{channel:"qqbot",accountId,to:destination}});
    return tool.execute("group",args);
  };
  await assert.rejects(call(requester),/本群/u);
  process[guard]={active:true,registerReadContext(){},registerGeneratedAsset(){}};
  await assert.rejects(call({...requester,senderId:"3".repeat(32)}),/来源/u);
  await assert.rejects(call(requester,"qqbot:group:group-other"),/回传/u);
  assert.equal(ops.length,0);
  assert.equal((await call(requester)).details.state,"accepted");
  assert.equal(ops[0].payload.route.replyToId,messageId);
  assert.equal(ops[0].payload.route.senderId,senderId);
  assert.equal(ops[0].payload.route.to,to);
});

test("a native QQ voice with unavailable transcription cannot advance an order", async t => {
  const {ops,jobId}=mockWorker(t,op=>op==="submit"?{reply:{state:"queued",jobId:"f".repeat(24)}}:undefined);
  const senderId="b".repeat(32), sessionKey="agent:main:main", to="qqbot:c2c:"+senderId;
  const marker="[Voice message] [Voice message - transcription unavailable]";
  const envelope="[qqbot Test Thu 2026-12-10 04:18:08 GMT+8] Test: ";
  for (const [plugin,mode] of [[ordinary,"ordinary"],[paid,"paid"]]) {
    const p=host(plugin), accountId="voice-"+mode, toolName=plugin.id.replaceAll("-","_");
    const receipt=(id,content,mediaSource=id,includeAudio=true,verifiedText)=>{
      const media=includeAudio?[{url:"https://example.invalid/voice.silk",contentType:"audio/silk",messageId:mediaSource}]:[];
      receive(p,{messageId:id,senderId,content,media,timestamp:Date.now(),metadata:{originatingTo:to}},
        {accountId,sessionKey,channelId:"qqbot",conversationId:to},verifiedText ?? null);
    };
    const call=async (id,args,explicit=false)=>{
      const runId="native-voice-"+mode+"-"+id;
      const stamp="channel-user:v1:"+createHash("sha256").update(JSON.stringify(["qqbot",accountId,to,id])).digest("hex");
      if (!explicit) p.hooks.before_prompt_build({currentUserMessageId:stamp},
        {sessionKey,runId,channel:"qqbot",senderId,accountId,trigger:"user"});
      const requester={channel:"qqbot",senderId,accountId,senderIsOwner:true,trigger:"user",
        ...(explicit?{sourceMessageId:id}:{})};
      const callId="call-"+id;
      const pre=p.hooks.before_tool_call({toolName,params:args,toolCallId:callId},{sessionKey,runId,requester,trigger:"user"});
      if(pre?.block) throw Error(pre.blockReason);
      return p.api.createTool({agentId:"main",sessionKey,runId,requesterSenderId:senderId,
        agentAccountId:accountId,deliveryContext:{channel:"qqbot",accountId,to}}).execute(callId,args);
    };
    const before=ops.filter(x=>x.op==="submit").length;
    const order={song:"11002",mode,seconds:45};
    receipt("draft","帮我翻唱这首歌",undefined,false,"帮我翻唱网易云歌曲 11003。");
    assert.equal((await call("draft",{song:"11003"})).details.state,"missing");
    for (const explicit of [false,true]) {
      const id=explicit?"missing-with-id":"missing-with-binding";
      receipt(id,envelope+marker);
      const result=await call(id,order,explicit);
      assert.equal(result.details.state,"missing");
      assert.match(result.content[0].text,/没听清.*网易云歌曲链接/u);
      const status=mode==="ordinary"?{jobId}:{action:"status"};
      await call(id,status,explicit);
      assert.equal(ops.at(-1).op,"status");
    }
    assert.equal(ops.filter(x=>x.op==="submit").length,before);
    receipt("mode-only-follow-up","选 "+mode,undefined,false,"选 "+mode);
    assert.equal((await call("mode-only-follow-up",{mode})).details.state,"needs_continuation");
    assert.equal(ops.filter(x=>x.op==="submit").length,before);
    for (const [id,content,mediaSource,includeAudio] of [
      ["positive-voice",envelope+"[Voice message] Sing song 11002, please."],
      ["typed-marker",marker],
      ["unproven-media",envelope+marker,"another-source"],
      ["typed-envelope",envelope+marker,undefined,false],
    ]) {
      receipt(id,content,mediaSource,includeAudio);
      assert.equal((await call(id,{action:"new",...order})).details.state,"unverified_intent",id);
    }
    const text=`用${mode === "paid" ? "付费" : "普通"}版翻唱网易云 11002，试听 45 秒。`;
    receipt("verified-text-and-audio",text+"\n"+marker,undefined,true,text);
    await call("verified-text-and-audio",{action:"new",...order});
    assert.ok(ops.find(x=>x.op==="submit" && x.payload.route.replyToId==="verified-text-and-audio" &&
      x.payload.route.accountId===accountId));
  }
});
