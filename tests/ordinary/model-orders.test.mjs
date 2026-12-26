import assert from "node:assert/strict";
import {createHash} from "node:crypto";
import child from "node:child_process";
import { EventEmitter } from "node:events";
import { registerHooks, syncBuiltinESMExports } from "node:module";
import { PassThrough, Writable } from "node:stream";
import test from "node:test";
import {readQqCoverGroupContext} from "../../packages/song-cover/qq-completion.js";

// Keep the real QQ receipt and source validation hooks.
// The host SDK registers the tool, and the worker I/O below records its payloads.
registerHooks({resolve(specifier,ctx,next) {
  if (specifier !== "openclaw/plugin-sdk/plugin-entry") return next(specifier,ctx);
  const stub = "export const definePluginEntry=entry=>entry, buildJsonPluginConfigSchema=schema=>({jsonSchema:schema})";
  return {url:"data:text/javascript,"+encodeURIComponent(stub),shortCircuit:true};
}});
const ordinary = (await import("../../packages/song-cover/index.js")).default;
const plugin = ordinary;
const mode = "ordinary";
const readerKey = Symbol.for("openclaw.hoshino-song-cover.qq-utterance.v1");
const sources = new WeakMap();

function host(plugin) {
  const hooks = {};
  const api = {
    on:(name,callback)=>{hooks[name]=callback},
    registerService(service){this.service=service;},
    registerTool(factory, {name}) {
      assert.equal(name,plugin.id.replaceAll("-","_"));
      this.createTool=factory;
    },
    pluginConfig:{},
    runtime:{channel:{outbound:{loadAdapter:async()=>null}}},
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

test("ordinary recovery uses a route-bound worker operation for delivery polling", {timeout:5000}, async t => {
  t.mock.timers.enable({apis:["setTimeout"]});
  const jobId = "a".repeat(24);
  const route = {accountId:"fixture-recovery", to:"qqbot:c2c:"+"a".repeat(32), replyToId:"original",
    receivedAt:Date.now()};
  const scope = "b".repeat(64);
  const polled = Promise.withResolvers();
  const {ops} = mockWorker(t, (op, payload) => {
    if (op === "list-deliveries") return {reply:{deliveries:[{scope,jobId,route}]}};
    if (op === "delivery-status") {
      polled.resolve();
      return {reply:{jobId:payload.jobId,state:"not_found"}};
    }
  });
  const {api} = host(ordinary);
  t.after(() => api.service.stop());
  api.service.start();
  t.mock.timers.tick(1000);
  await new Promise(resolve => setImmediate(resolve));
  t.mock.timers.tick(4000);
  await polled.promise;
  const routeKey = createHash("sha256").update(JSON.stringify([route.accountId,route.to,route.replyToId])).digest("hex");
  assert.deepEqual(ops,[
    {op:"list-deliveries",payload:{}},
    {op:"delivery-status",payload:{scope,jobId,routeKey}},
  ]);
});

test("a fast ordinary failure is sent once by the durable delivery watcher", {timeout:5000}, async t => {
  t.mock.timers.enable({apis:["setTimeout"]});
  const sessionKey = "agent:main:main", accountId = "failure-recovery", senderId = "a".repeat(32);
  const to = "qqbot:c2c:" + senderId, messageId = "ordinary-fast-failure", runId = "fast-failure";
  const platformId = "qq-confirmed-failure", error = "测试渲染失败";
  const jobId = "a".repeat(24), sends = [];
  let state = "pending", request;
  const finalized = Promise.withResolvers();
  const {ops} = mockWorker(t, (op, payload) => {
    const job = {jobId,state:"failed",error,deliveryParts:{failure:state}};
    if (op === "submit") {
      request = payload;
      return {reply:{...job,deliveryRouteBound:true}};
    }
    if (op === "list-deliveries") {
      const deliveries = request && state === "pending" ? [{scope:request.scope,jobId,route:request.route}] : [];
      return {reply:{deliveries}};
    }
    if (op === "delivery-status") return {reply:{...job,deliveryReadyParts:state === "pending" ? ["failure"] : []}};
    if (op === "begin-delivery") {
      assert.equal(state,"pending");
      state = "sending";
      return {reply:{claimed:true}};
    }
    if (op === "finish-delivery") {
      assert.equal(state,"sending");
      assert.equal(payload.outcome,"sent");
      assert.equal(payload.messageId,platformId);
      state = "sent";
      finalized.resolve();
      return {reply:{updated:true}};
    }
    assert.notEqual(op,"claim-failure");
  });
  const p = host(ordinary);
  p.api.runtime.channel.outbound.loadAdapter = async () => ({bindSongCoverDelivery(route) {
    assert.equal(route.replyToId,messageId);
    return {current:()=>true, async sendText(text, reply) {
      assert.equal(reply,true);
      sends.push(text);
      return {id:platformId};
    }};
  }});
  t.after(() => p.api.service.stop());
  p.api.service.start();
  const text = "用普通版翻唱网易云歌曲 ID 11001，整曲。";
  const ingress = {channelId:"qqbot",accountId,sessionKey,conversationId:to};
  receive(p,{senderId,messageId,timestamp:Date.now(),content:text,metadata:{originatingTo:to}},ingress);
  const sourceId = "channel-user:v1:" + createHash("sha256").update(JSON.stringify(["qqbot",accountId,to,messageId])).digest("hex");
  const requester = {channel:"qqbot",accountId,senderId,sourceMessageId:messageId,trigger:"user"};
  const ctx = {sessionKey,runId,accountId,senderId,channel:"qqbot",requester};
  p.hooks.before_prompt_build({currentUserMessageId:sourceId},ctx);
  const args = {mode:"ordinary",song:"11001",full:true};
  const callId = "ordinary-failure-call";
  const hook = p.hooks.before_tool_call({toolName:"hoshino_song_cover",params:args,toolCallId:callId},ctx);
  assert.notEqual(hook?.block,true);
  const tool = p.api.createTool({agentId:"main",sessionKey,runId,requesterSenderId:senderId,
    agentAccountId:accountId,deliveryContext:{channel:"qqbot",accountId,to}});
  const foreground = await tool.execute(callId,args);
  assert.equal(foreground.details.state,"failed");
  assert.match(foreground.content[0].text,/翻唱失败/u);
  assert.ok(!foreground.content[0].text.includes(error));
  assert.deepEqual(sends,[]);
  t.mock.timers.tick(100);
  await finalized.promise;
  t.mock.timers.tick(30_000);
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(sends.length,1);
  assert.ok(sends[0].includes(error));
  assert.equal(ops.filter(({op})=>op === "begin-delivery").length,1);
});

test("two QQ group members retain separate drafts and only their own choices can submit",async t=>{
  const accountId="group-draft-isolation", group="same-group", to="qqbot:group:"+group;
  const sessionKey=`agent:main:qqbot:${accountId}:group:${group}`, sessionId="group-draft-generation";
  const owner="1".repeat(32), member="2".repeat(32), ownerSong="11001", memberSong="11002";
  const quoted="他问“翻唱《样例曲》”是不是这个意思，我只是在转述。";
  const {ops}=mockWorker(t,(op,payload)=>op==="submit" ? {reply:{
    state:"succeeded",jobId:payload.requestKey.slice(0,24),sha256:"a".repeat(64),
    deliveryParts:{voice:"sent",file:"sent"},
  }} : undefined);
  const guard=Symbol.for("openclaw.qqGroupOwnerGuard"), original=process[guard];
  process[guard]={active:true,registerReadContext(){},registerGeneratedAsset(){}};
  t.after(()=>{if(original) process[guard]=original;else delete process[guard]});
  const hosts=[host(ordinary)];
  let sequence=0;
  function ingress(senderId,text) {
    const messageId=`group-draft-message-${++sequence}`, runId=`group-draft-run-${sequence}`;
    const event={senderId,messageId,content:text,timestamp:Date.now(),metadata:{originatingTo:to}};
    const canonicalId="channel-user:v1:"+createHash("sha256")
      .update(JSON.stringify(["qqbot",accountId,to,messageId])).digest("hex");
    const ctx={sessionKey,sessionId,runId,senderId,accountId,channel:"qqbot",trigger:"user"};
    const prompts=hosts.map(plugin=>{
      receive(plugin,event,{channelId:"qqbot",accountId,conversationId:to,sessionKey});
      return plugin.hooks.before_prompt_build({currentUserMessageId:canonicalId},{...ctx,
        siteObserveQQCoverCommit:callback=>callback(canonicalId,messageId,()=>true),
      });
    });
    return {ctx,messageId,prompts};
  }
  async function call({ctx},params) {
    const {api,hooks}=hosts[0], {senderId,runId}=ctx;
    const toolName="hoshino_song_cover";
    const toolCallId=`${runId}-${toolName}`;
    const requester={channel:"qqbot",accountId,senderId,senderIsOwner:senderId===owner};
    const pre=hooks.before_tool_call({toolName,toolCallId,params},{...ctx,requester});
    assert.equal(pre?.block,undefined,pre?.blockReason);
    return api.createTool({agentId:"main",sessionKey,sessionId,runId,requesterSenderId:senderId,
      agentAccountId:accountId,deliveryContext:{channel:"qqbot",accountId,to}}).execute(toolCallId,params);
  }

  const ownerDraft=ingress(owner,"帮我整首翻唱一首歌。");
  assert.equal((await call(ownerDraft,{full:true})).details.state,"missing");
  const memberDraft=ingress(member,"Please cover a song for 45 seconds.");
  assert.ok(memberDraft.prompts.every(prompt=>!/"full":true/u.test(prompt.appendContext)));
  assert.equal((await call(memberDraft,{seconds:45})).details.state,"missing");

  const quote=ingress(member,quoted);
  assert.match(quote.prompts[0].appendContext, /"seconds":45/u);
  assert.doesNotMatch(quote.prompts[0].appendContext, /"full":true/u);
  assert.equal((await call(quote,{})).details.state,"unconfirmed_intent");
  assert.equal(quote.prompts[0].prependSystemContext.includes(quoted),false);
  assert.deepEqual(ops,[]);

  const ownerChoice=ingress(owner,"网易云歌曲 ID "+ownerSong);
  assert.match(ownerChoice.prompts[0].appendContext,/"full":true/u);
  assert.doesNotMatch(ownerChoice.prompts[0].appendContext,/"seconds":45/u);
  assert.equal((await call(ownerChoice,{song:ownerSong})).details.state,"succeeded");
  const memberChoice=ingress(member,"NetEase ID "+memberSong);
  assert.equal((await call(memberChoice,{song:memberSong})).details.state,"succeeded");
  assert.deepEqual(ops.map(({op})=>op),["submit","submit"]);
  assert.deepEqual(ops.map(({payload})=>payload.argv),[["--song=11001","--full"],["--song=11002","--seconds=45"]]);
  assert.deepEqual(ops.map(({payload})=>[payload.route.to,payload.route.senderId,payload.route.replyToId]),
    [[to,owner,ownerChoice.messageId],[to,member,memberChoice.messageId]]);
  assert.notEqual(ops[0].payload.scope,ops[1].payload.scope);
});

test("a short group reply cannot fill a cover draft when it answers a member's other question", async t => {
  const accountId="group-ambiguous-reply", owner="4".repeat(32), member="5".repeat(32);
  const group="cover-group", to="qqbot:group:"+group, sessionId="reply-generation";
  const song="11001", question="你的工单编号是 11001 吗？";
  const outside="隔壁群的消息不能补进本群上下文。";
  const pastedQuote="请按这个引用选择翻唱。";
  const shortReply="11001", explicitReply="刚才的翻唱请用网易云歌曲 ID 11001。";
  const {ops}=mockWorker(t,(op,payload)=>op==="submit" ? {reply:{
    state:"succeeded",jobId:payload.requestKey.slice(0,24),sha256:"c".repeat(64),
    deliveryParts:{voice:"sent",file:"sent"},
  }} : undefined);
  const guard=Symbol.for("openclaw.qqGroupOwnerGuard"), original=process[guard];
  process[guard]={active:true,registerReadContext(){},registerGeneratedAsset(){}};
  t.after(()=>{if(original) process[guard]=original;else delete process[guard]});
  const fixture=host(ordinary);
  let sequence=0;
  function ingress(senderId,text,targetGroup=group,reply) {
    const messageId=`ambiguity-message-${++sequence}`, runId=`ambiguity-run-${sequence}`;
    const destination="qqbot:group:"+targetGroup, sessionKey=`agent:main:qqbot:${accountId}:group:${targetGroup}`;
    const replyFields=reply ? {replyToId:reply.messageId,replyToIdFull:reply.messageId,
      replyToBody:pastedQuote,replyToSender:member,replyToIsQuote:true} : {};
    const event={senderId,messageId,content:text,timestamp:Date.now(),...replyFields,metadata:{originatingTo:destination,...replyFields}};
    const canonicalId="channel-user:v1:"+createHash("sha256")
      .update(JSON.stringify(["qqbot",accountId,destination,messageId])).digest("hex");
    const ctx={sessionKey,sessionId,runId,senderId,accountId,channel:"qqbot",trigger:"user"};
    receive(fixture,event,{channelId:"qqbot",accountId,conversationId:destination,sessionKey,...replyFields});
    fixture.hooks.before_prompt_build({currentUserMessageId:canonicalId},{...ctx,
      siteObserveQQCoverCommit:callback=>callback(canonicalId,messageId,()=>true),
    });
    return {ctx,messageId,text};
  }
  async function call({ctx},params) {
    const {api,hooks}=fixture, {sessionKey,senderId,runId}=ctx, toolCallId=runId;
    const requester={channel:"qqbot",accountId,senderId,senderIsOwner:senderId===owner};
    const pre=hooks.before_tool_call({toolName:"hoshino_song_cover",toolCallId,params},{...ctx,requester});
    assert.equal(pre?.block,undefined,pre?.blockReason);
    return api.createTool({agentId:"main",sessionKey,sessionId,runId,requesterSenderId:senderId,
      agentAccountId:accountId,deliveryContext:{channel:"qqbot",accountId,to}}).execute(toolCallId,params);
  }

  const draft=ingress(owner,"帮我翻唱一首歌，整曲。");
  assert.equal((await call(draft,{full:true})).details.state,"missing");
  const peerQuestion=ingress(member,question);
  ingress(member,outside,"separate-group");
  const ambiguous=ingress(owner,shortReply,group,peerQuestion);
  assert.equal((await call(ambiguous,{song})).details.state,"unconfirmed_intent");
  function quoteContext(turn) {
    return readQqCoverGroupContext({sessionKey:turn.ctx.sessionKey, rawSourceId:turn.messageId,
      requester:{channel:"qqbot",accountId,senderId:turn.ctx.senderId}}, draft.messageId);
  }
  // Use the other member's authenticated statement, never the pasted quote or the other room.
  assert.deepEqual(quoteContext(ambiguous),{groupReplyContext:[question],groupReplyTarget:question});
  assert.deepEqual(ops,[]);

  const explicit=ingress(owner,explicitReply);
  assert.equal((await call(explicit,{song})).details.state,"succeeded");
  assert.deepEqual(ops.map(({op})=>op),["submit"]);
  assert.deepEqual(ops[0].payload.argv,["--song=11001","--full"]);
  assert.equal(ops[0].payload.route.replyToId,explicit.messageId);
  assert.deepEqual(quoteContext(explicit),{groupReplyContext:[question]});
  assert.ok(!JSON.stringify(ops).includes(pastedQuote));
});

test("a native QQ voice with unavailable transcription cannot advance an order", async t => {
  const {ops,jobId}=mockWorker(t,op=>op==="submit"?{reply:{state:"succeeded",jobId:"f".repeat(24),sha256:"a".repeat(64)}}:undefined);
  const senderId="b".repeat(32), sessionKey="agent:main:main", to="qqbot:c2c:"+senderId;
  const marker="[Voice message] [Voice message - transcription unavailable]";
  const envelope="[qqbot Test Thu 2026-12-10 04:18:08 GMT+8] Test: ";
  {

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
    receipt("draft","帮我翻唱，试听45秒",undefined,false,"帮我翻唱，试听45秒。");
    assert.equal((await call("draft",{seconds:45})).details.state,"missing");
    for (const explicit of [false,true]) {
      const id=explicit?"missing-with-id":"missing-with-binding";
      receipt(id,envelope+marker);
      const result=await call(id,order,explicit);
      assert.equal(result.details.state,"missing");
      assert.match(result.content[0].text,/没听清.*网易云歌曲链接/u);
      const status={jobId};
      await call(id,status,explicit);
      assert.equal(ops.at(-1).op,"status");
    }
    assert.equal(ops.filter(x=>x.op==="submit").length,before);
    receipt("options-follow-up","试听30秒",undefined,false,"试听30秒");
    assert.equal((await call("options-follow-up",{seconds:30})).details.state,"needs_continuation");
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
    const text=`用普通版翻唱网易云 11002，试听 45 秒。`;
    receipt("verified-text-and-audio",text+"\n"+marker,undefined,true,text);
    await call("verified-text-and-audio",{action:"new",...order});
    assert.ok(ops.find(x=>x.op==="submit" && x.payload.route.replyToId==="verified-text-and-audio" &&
      x.payload.route.accountId===accountId));
  }
});
