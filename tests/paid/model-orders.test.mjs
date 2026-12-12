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
    registerService(service){this.service=service;},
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
  const text = "用普通版整曲翻唱网易云 11001。";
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
  const quoted='Me dijeron «haz la versión normal»; solo lo estoy citando.';
  const {ops}=mockWorker(t,(op,payload)=>op==="submit" ? {reply:{
    state:"succeeded",jobId:payload.requestKey.slice(0,24),sha256:"a".repeat(64),
    deliveryParts:{voice:"sent",file:"sent"},
  }} : undefined);
  const guard=Symbol.for("openclaw.qqGroupOwnerGuard"), original=process[guard];
  process[guard]={active:true,registerReadContext(){},registerGeneratedAsset(){}};
  t.after(()=>{if(original) process[guard]=original;else delete process[guard]});
  const hosts=[host(ordinary),host(paid)];
  const reviews=[];
  for (const {api} of hosts) api.runtime.llm.complete=async request=>{
    const input=JSON.parse(request.messages[0].content);
    reviews.push(input);
    const reject=input.utterance.text===quoted && input.proposal.action!=="check_pending_submission";
    return {text:JSON.stringify({decision:reject ? "reject":"accept"})};
  };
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
  async function call({ctx},params,mode="ordinary") {
    const {api,hooks}=hosts[mode==="paid" ? 1 : 0], {senderId,runId}=ctx;
    const toolName=mode==="paid" ? "hoshino_paid_song_cover":"hoshino_song_cover";
    const toolCallId=`${runId}-${toolName}`;
    const requester={channel:"qqbot",accountId,senderId,senderIsOwner:senderId===owner};
    const pre=hooks.before_tool_call({toolName,toolCallId,params},{...ctx,requester});
    assert.equal(pre?.block,undefined,pre?.blockReason);
    return api.createTool({agentId:"main",sessionKey,sessionId,runId,requesterSenderId:senderId,
      agentAccountId:accountId,deliveryContext:{channel:"qqbot",accountId,to}}).execute(toolCallId,params);
  }

  const ownerDraft=ingress(owner,`帮我翻唱网易云歌曲 ${ownerSong} 的整首。`);
  assert.equal((await call(ownerDraft,{song:ownerSong,full:true})).details.state,"missing");
  const memberDraft=ingress(member,`Please cover NetEase song ${memberSong} for 45 seconds.`);
  assert.ok(memberDraft.prompts.every(prompt=>!prompt.appendContext.includes(ownerSong)));
  assert.equal((await call(memberDraft,{song:memberSong,seconds:45})).details.state,"missing");

  const quote=ingress(member,quoted);
  assert.match(quote.prompts[0].appendContext, /"song":"11002"/u);
  assert.doesNotMatch(quote.prompts[0].appendContext, /11001/u);
  assert.equal((await call(quote,{mode:"ordinary"})).details.state,"unconfirmed_intent");
  assert.equal(reviews.at(-1).utterance.text,quoted);
  assert.equal(reviews.at(-1).proposal.song,memberSong);
  const paidChoice=ingress(member,"Prefiero la versión de pago.");
  assert.equal((await call(paidChoice,{mode:"paid"},"paid")).details.state,"denied");
  assert.deepEqual(ops,[]);

  const ownerChoice=ingress(owner,"通常版でお願いします。");
  assert.match(ownerChoice.prompts[0].appendContext,/"song":"11001"/u);
  assert.doesNotMatch(ownerChoice.prompts[0].appendContext,/11002/u);
  assert.equal((await call(ownerChoice,{mode:"ordinary"})).details.state,"succeeded");
  const memberChoice=ingress(member,"Entonces, la versión normal.");
  assert.equal((await call(memberChoice,{mode:"ordinary"})).details.state,"succeeded");
  assert.deepEqual(ops.map(({op})=>op),["submit","submit"]);
  assert.deepEqual(ops.map(({payload})=>payload.argv),[["--song=11001","--full"],["--song=11002","--seconds=45"]]);
  assert.deepEqual(ops.map(({payload})=>[payload.route.to,payload.route.senderId,payload.route.replyToId]),
    [[to,owner,ownerChoice.messageId],[to,member,memberChoice.messageId]]);
  assert.notEqual(ops[0].payload.scope,ops[1].payload.scope);
});

test("a short group reply cannot fill a cover draft when it answers a member's other question", async t => {
  const accountId="group-ambiguous-reply", owner="4".repeat(32), member="5".repeat(32);
  const group="cover-group", to="qqbot:group:"+group, sessionId="reply-generation";
  const song="11001", question="电脑重装的售后方案你选普通版还是付费版？";
  const outside="隔壁群的消息不能补进本群上下文。";
  const pastedQuote="请按这个引用选择付费翻唱。";
  const shortReply="普通版。", explicitReply="刚才的网易云翻唱请用普通版。";
  const {ops}=mockWorker(t,(op,payload)=>op==="submit" ? {reply:{
    state:"succeeded",jobId:payload.requestKey.slice(0,24),sha256:"c".repeat(64),
    deliveryParts:{voice:"sent",file:"sent"},
  }} : undefined);
  const guard=Symbol.for("openclaw.qqGroupOwnerGuard"), original=process[guard];
  process[guard]={active:true,registerReadContext(){},registerGeneratedAsset(){}};
  t.after(()=>{if(original) process[guard]=original;else delete process[guard]});
  const fixture=host(ordinary), reviews=[];
  fixture.api.runtime.llm.complete=async request=>{
    const input=JSON.parse(request.messages[0].content);
    reviews.push(input);
    const reject=input.proposal.action!=="check_pending_submission" &&
      input.utterance.text===shortReply && input.groupReplyTarget===question;
    return {text:JSON.stringify({decision:reject ? "reject":"accept"})};
  };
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

  const draft=ingress(owner,`帮我整首翻唱网易云歌曲 ${song}。`);
  assert.equal((await call(draft,{song,full:true})).details.state,"missing");
  const peerQuestion=ingress(member,question);
  ingress(member,outside,"separate-group");
  const ambiguous=ingress(owner,shortReply,group,peerQuestion);
  assert.equal((await call(ambiguous,{mode:"ordinary"})).details.state,"unconfirmed_intent");
  const reviewerInput=reviews.find(input=>input.utterance.text===shortReply && input.proposal.action==="order");
  assert.deepEqual(reviewerInput.groupReplyContext,[question]);
  assert.equal(reviewerInput.groupReplyTarget,question);
  assert.ok(!JSON.stringify(reviewerInput).includes(pastedQuote));
  assert.equal(reviewerInput.draft.song,song);
  assert.deepEqual(ops,[]);

  const explicit=ingress(owner,explicitReply);
  assert.equal((await call(explicit,{mode:"ordinary"})).details.state,"succeeded");
  assert.deepEqual(reviews.at(-1).groupReplyContext,[question]);
  assert.equal(reviews.at(-1).groupReplyTarget,undefined);
  assert.deepEqual(ops.map(({op})=>op),["submit"]);
  assert.deepEqual(ops[0].payload.argv,["--song=11001","--full"]);
  assert.equal(ops[0].payload.route.replyToId,explicit.messageId);
});

test("group recovery cannot attach an answer to someone else's question as a cover setting", async t => {
  const accountId="group-recovery-replies", group="recovery-group", to="qqbot:group:"+group;
  const sessionKey=`agent:main:qqbot:${accountId}:group:${group}`, sessionId="group-recovery-generation";
  const peer="f".repeat(32), ordinaryAnswer="通常版でお願いします。", songAnswer="《样例曲》";
  const modeQuestion="パソコンの再セットアップは通常版と有料版のどちらを希望しますか？";
  const songQuestion="给电脑里的测试文件取什么名字？只回复文件名。";
  const {ops}=mockWorker(t);
  const guard=Symbol.for("openclaw.qqGroupOwnerGuard"), original=process[guard];
  process[guard]={active:true,registerReadContext(){},registerGeneratedAsset(){}};
  t.after(()=>{if(original) process[guard]=original;else delete process[guard]});
  const fixture=host(ordinary), recoveryReviews=[];
  fixture.api.runtime.llm.complete=async request=>{
    const input=JSON.parse(request.messages[0].content), {utterance,proposal,draft}=input;
    let verdict={decision:"accept"};
    if (proposal.action==="recover_mode") {
      recoveryReviews.push(input);
      verdict=utterance.text===ordinaryAnswer && input.groupReplyTarget!==modeQuestion ?
        {decision:"accept",modeEvidence:"ordinary"} : {decision:"reject"};
    } else if (proposal.action==="check_pending_submission") {
      verdict={decision:"accept"};
    } else if (utterance.text===ordinaryAnswer) {
      verdict={decision:"reject"};
    } else if (utterance.text===songAnswer && draft?.mode==="ordinary" && !input.interveningMessages?.length) {
      recoveryReviews.push(input);
      verdict={decision:input.groupReplyTarget===songQuestion ? "reject" : "accept"};
    } else if (utterance.text===songAnswer || utterance.text==="普通版翻唱，整首。") {
      verdict={decision:utterance.text===songAnswer ? (draft?.mode ? "accept" : "reject") :
        (draft?.song ? "accept" : "reject")};
    }
    return {text:JSON.stringify(verdict)};
  };
  let sequence=0;
  function ingress(senderId,text,replyToIdFull) {
    const messageId=`recover-group-message-${++sequence}`, runId=`recover-group-run-${sequence}`;
    const event={senderId,messageId,content:text,timestamp:Date.now(),replyToIdFull,metadata:{originatingTo:to,replyToIdFull}};
    const canonicalId="channel-user:v1:"+createHash("sha256")
      .update(JSON.stringify(["qqbot",accountId,to,messageId])).digest("hex");
    const ctx={sessionKey,sessionId,runId,senderId,accountId,channel:"qqbot",trigger:"user"};
    receive(fixture,event,{channelId:"qqbot",accountId,conversationId:to,sessionKey});
    fixture.hooks.before_prompt_build({currentUserMessageId:canonicalId},{...ctx,
      siteObserveQQCoverCommit:callback=>callback(canonicalId,messageId,()=>true),
    });
    return {ctx,messageId};
  }
  async function call({ctx},params) {
    const {api,hooks}=fixture, {senderId,runId}=ctx, toolCallId=runId;
    const requester={channel:"qqbot",accountId,senderId,senderIsOwner:true};
    const pre=hooks.before_tool_call({toolName:"hoshino_song_cover",toolCallId,params},{...ctx,requester});
    assert.equal(pre?.block,undefined,pre?.blockReason);
    return api.createTool({agentId:"main",sessionKey,sessionId,runId,requesterSenderId:senderId,
      agentAccountId:accountId,deliveryContext:{channel:"qqbot",accountId,to}}).execute(toolCallId,params);
  }

  const first="a".repeat(32);
  assert.equal((await call(ingress(first,"/翻唱"),{})).details.state,"missing");
  const questionAboutMode=ingress(peer,modeQuestion);
  ingress(first,ordinaryAnswer,questionAboutMode.messageId);
  assert.equal((await call(ingress(first,songAnswer),{mode:"ordinary",song:"样例曲"})).details.state,"unconfirmed_intent");
  assert.equal(recoveryReviews[0].groupReplyTarget,modeQuestion);
  assert.equal(recoveryReviews[1].utterance.text,songAnswer);
  assert.equal(recoveryReviews[1].proposal.action,"recover_mode");

  const second="b".repeat(32);
  assert.equal((await call(ingress(second,"我想用普通版翻唱一首歌。"),{mode:"ordinary"})).details.state,"missing");
  const questionAboutFileName=ingress(peer,songQuestion);
  ingress(second,songAnswer,questionAboutFileName.messageId);
  const later=ingress(second,"普通版翻唱，整首。");
  assert.equal((await call(later,{mode:"ordinary",song:"样例曲",full:true})).details.state,"unconfirmed_intent");
  assert.equal(recoveryReviews.at(-1).groupReplyTarget,songQuestion);
  assert.deepEqual(ops,[]);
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
