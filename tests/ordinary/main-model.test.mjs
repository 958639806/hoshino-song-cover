/** Offline plugin integration tests. The fixtures supply model proposals to the real plugin. */
import test from "node:test";
import assert from "node:assert/strict";
import {counts,harness, limeMessage, limeArgs, lime, ordinary, shore, version, boat,
  actor, peer, id, alt, other, unavailable, jobId} from "./fixtures/primary-host.mjs";


const sameTurn={song:id,songSource:"id",seconds:45};
const link="https://music.163.com/song?id="+id;
const modeInactive={intentModel:"offline/primary",intentFallbackModel:"offline/fallback"};
const status=r=>r.details?.state;
const stateEquals=(r,k)=>assert.equal(status(r),k,r.content?.[0]?.text);
const assertNoSubmission=h=>{
  assert.equal(h.submits().length,0,"Unexpected new order");
  assert.equal(h.collects().length,0,"Unexpected redelivery");
};
const assertStopped=(h,r)=>{
  assertNoSubmission(h);
  assert.ok(["unconfirmed_intent","unverified_intent","unproven_song_id","unsupported_song_link","catalog_unavailable",
    "needs_song","song_conflict","needs_range","needs_continuation","unsupported_version","conflict","superseded_draft",
    "multiple_songs","missing","host_blocked"].includes(status(r)),r.content?.[0]?.text);
  assert.equal(r.details?.jobId,undefined);
};
function assertOrder(h,turn,args){
  const orders=h.submits();
  assert.equal(orders.length,1,"Exactly one order must be submitted");
  const [order]=orders;
  assert.deepEqual([...order.argv].sort(),[...args].sort());
  assert.ok(order.scope && order.requestKey);
  assert.equal(order.route.senderId,turn.sender);
  assert.equal(order.route.replyToId,turn.message);
  assert.equal(order.route.sourceMessageId,turn.message);
  assert.equal(order.route.sessionKey,turn.sessionKey);
  assert.equal(order.route.to,turn.to);
  assert.equal(order.route.accountId,h.accountId);
  assert.equal(h.collects().length,0);
}

for (const [label,options,person] of [
  ["QQ group owner",{}, {owner:true}],
  ["QQ authorized non-owner",{}, {owner:false}],
  ["private QQ without a runtime LLM",{withLlm:false},{group:null,owner:true}],
  ["old review config still present",{config:modeInactive},{owner:true}],
])test("single decision / "+label+" sends the exact voice, recording, duration and route",async t=>{
  const h=harness(t,options);
  const turn=h.receive(limeMessage,person);
  assertNoSubmission(h);
  const response=await turn.call(limeArgs);
  stateEquals(response,"succeeded");
  assertOrder(h,turn,["--song="+id,"--voice="+lime,"--seconds=45"]);
  assert.match(response.content[0].text,/语音.*MP3|MP3.*语音/u);
  assert.equal(h.contexts.length,1);
});

test("song title, no ID, searches once and preserves full track and explicit singer",async t=>{
  const h=harness(t);
  const turn=h.receive("星野，请用青柠翻唱《蓝沙滩》整首。");
  stateEquals(await turn.call({voice:"青柠",song:"蓝沙滩",full:true}),"succeeded");
  const queries=h.commands.filter(x=>x.operation==="lookup-song");
  assert.equal(queries.length,1);assert.equal(queries[0].payload.title,"蓝沙滩");
  assertOrder(h,turn,["--song="+id,"--voice="+lime,"--full"]);
});
for(const [label,song] of [["link",link],["short link","https://163cn.tv/short"]])test("approved NetEase "+label+" resolves correctly",async t=>{
  const h=harness(t);
  const turn=h.receive("帮我翻唱这首歌，试听 45 秒。"+song);
  stateEquals(await turn.call({song,seconds:45}),"succeeded");
  assertOrder(h,turn,["--song="+id,"--seconds=45"]);
});
test("artist and title queries remain distinct",async t=>{
  const h=harness(t);
  const turn=h.receive("帮我翻唱 潮汐乐队 的《蓝沙滩》，从第 15 秒开始，试听 45 秒。");
  stateEquals(await turn.call({...ordinary,artist:"潮汐乐队",start:15}),"succeeded");
  const q=h.commands.find(x=>x.operation==="lookup-song");
  assert.equal(q.payload.title,"蓝沙滩");assert.equal(q.payload.artist,"潮汐乐队");
  assertOrder(h,turn,["--song="+id,"--start=15","--seconds=45"]);
});

test("the tool cannot be created in a sandbox or another agent",t=>{
  const h=harness(t);
  assert.equal(h.api.factory({agentId:"main",sandboxed:true}),null);
  assert.equal(h.api.factory({agentId:"other"}),null);
  assertNoSubmission(h);
});
test("an inactive group guard blocks even an owner",async t=>{
  const h=harness(t,{guard:false});
  stateEquals(await h.receive(limeMessage,{owner:true}).call(limeArgs),"host_blocked");
  assert.deepEqual(h.commands,[]);
});
for(const [label,options] of [
  ["synthetic trigger",{context:{trigger:"cron"}}],
  ["requester from a different member",{as:{senderId:peer}}],
  ["unproven message ID",{as:{sourceMessageId:"foreign-message"}}],
  ["request from another QQ account",{as:{accountId:"other"}}],
])test("trusted runtime / deny "+label,async t=>{
  const h=harness(t);
  const turn=h.receive(limeMessage);
  stateEquals(await turn.call(limeArgs,options),"host_blocked");
  assert.deepEqual(h.commands,[]);
});
test("a local lyrics path cannot be injected without a matching attachment", async t=>{
  const h=harness(t);
  const blocked=await h.receive(limeMessage).call({...limeArgs,lyrics:"/untrusted/lyrics.lrc"});
  stateEquals(blocked,"host_blocked");assert.deepEqual(h.commands,[]);
});
test("rendered chat without a channel-proven utterance is insufficient",async t=>{
  const h=harness(t);
  const response=await h.receive(limeMessage,{source:null}).call(limeArgs);
  assertStopped(h,response);
});
test("a trusted source cannot be overridden by pretty-printed text",async t=>{
  const h=harness(t);
  const trusted={kind:"text",text:"只是看看这个歌名，先别翻唱。"};
  assertStopped(h,await h.receive(limeMessage,{source:trusted}).call(limeArgs));
});
test("one-use binding rejects edits after the hook, including retry on the same call ID",async t=>{
  const h=harness(t);
  const x=h.receive(limeMessage).bind(limeArgs);
  assert.equal(x.pre?.block,undefined);
  await assert.rejects(x.run({...limeArgs,seconds:60}),/未绑定/u);
  await assert.rejects(x.run(),/未绑定/u);
  assert.deepEqual(h.commands,[]);
});
test("another delivery room cannot take a verified group request",async t=>{
  const h=harness(t);
  const turn=h.receive(limeMessage);
  const runtime={deliveryContext:{channel:"qqbot",accountId:h.accountId,to:"qqbot:group:wrong"}};
  await assert.rejects(turn.call(limeArgs,{runtime}),/回传地址/u);
  assert.deepEqual(h.commands,[]);
});
test("no call is created just by sending a keyword, request or music link",async t=>{
  const h=harness(t);
  for(const text of ["翻唱","普通翻唱《蓝沙滩》","我刚才看了一个翻唱视频",link,limeMessage])h.receive(text);
  assert.deepEqual(h.commands,[]);assertNoSubmission(h);
});

for(const [label,text,args] of [
  ["missing voice",limeMessage,sameTurn],
  ["substituted voice",limeMessage,{...sameTurn,voice:"露芽（示例）"}],
  ["changed duration",limeMessage,{...limeArgs,seconds:60}],
  ["whole track instead of preview",limeMessage,{song:id,songSource:"id",voice:"青柠",full:true}],
  ["forged song ID",limeMessage,{...limeArgs,song:alt}],
  ["foreign ID from a pasted link","翻唱 "+link,{song:other,songSource:"id"}],
  ["different title from current message","请翻唱《纸船》。",{song:"蓝沙滩"}],
  ["different title from catalog ID","请翻唱《纸船》，网易云歌曲 ID "+id+"。",{song:id,songSource:"id"}],
  ["unavailable NetEase metadata","请翻唱网易云 ID "+unavailable+"。",{song:unavailable,songSource:"id"}],
  ["only a pasted link",link,{song:link}],
  ["only a share card","分享 潮汐乐队 的单曲《蓝沙滩》："+link+"（来自网易云音乐）",{song:link}],
  ["withdrawal appended to a request",limeMessage+"等一下，先别做。",limeArgs],
  ["explicit negative","不要翻唱《蓝沙滩》。",{song:"蓝沙滩"}],
  ["retired version","付费翻唱《蓝沙滩》。",{mode:"paid",song:"蓝沙滩"}],
  ["unoffered choice","我要第二个。",{choice:2}],
])test("no submission for "+label,async t=>{
  const h=harness(t);
  assertStopped(h,await h.receive(text).call(args));
});

test("invalid or incompatible media arguments stop locally",async t=>{
  const h=harness(t);
  for(const [params,pattern]of [
    [{seconds:-1},/时长/u],
    [{start:-1},/起点/u],
    [{seconds:45,full:true},/整曲|整首|时长/u],
    [{backingDb:-6,backingTrimDb:-3},/伴奏/u],
  ])await assert.rejects(h.receive("翻唱《蓝沙滩》").call({song:"蓝沙滩",...params}),pattern);
  assertNoSubmission(h);
});
test("duplicate from the same QQ source never issues another worker submission",async t=>{
  const h=harness(t);
  const turn=h.receive(limeMessage);
  stateEquals(await turn.call(limeArgs),"succeeded");
  stateEquals(await turn.call(limeArgs),"duplicate");
  assertOrder(h,turn,["--song="+id,"--voice="+lime,"--seconds=45"]);
});
test("ambiguous title requires selection by its own sender from the same group",async t=>{
  const h=harness(t,{search:[shore,version]});
  const open=h.receive("请翻唱《蓝沙滩》，试听 45 秒。");
  const start=await open.call(ordinary);
  stateEquals(start,"needs_song");assert.deepEqual(start.details.songIds,[id,alt]);
  assertNoSubmission(h);
  assertStopped(h,await h.receive("第二个。",{sender:peer}).call({choice:2}));
  assertStopped(h,await h.receive("第二个。",{group:"neighbor"}).call({choice:2}));
  const turn=h.receive("我刚才的翻唱选第二个版本。");
  stateEquals(await turn.call({choice:2}),"succeeded");
  assertOrder(h,turn,["--song="+alt,"--seconds=45"]);
});
test("unselected recording cannot be submitted by guessing a candidate",async t=>{
  const h=harness(t,{search:[shore,version]});
  stateEquals(await h.receive("帮我翻唱《蓝沙滩》，试听 45 秒。").call(ordinary),"needs_song");
  assertStopped(h,await h.receive("歌名是蓝沙滩。").call({song:alt,songSource:"id"}));
});
test("the requester's cancel closes the pending draft before later choices",async t=>{
  const h=harness(t,{search:[shore,version]});
  stateEquals(await h.receive("麻烦翻唱《蓝沙滩》，试听 45 秒。").call(ordinary),"needs_song");
  stateEquals(await h.receive("取消这次翻唱。").call({action:"cancel"}),"cancelled");
  assertStopped(h,await h.receive("选第二个。").call({choice:2}));
});
test("link following the requester's open cover draft retains the duration",async t=>{
  const h=harness(t);
  const open=h.receive("帮我翻唱，试听 45 秒，等我发歌。",{group:null});
  stateEquals(await open.call({seconds:45}),"missing");
  const next=h.receive(link,{group:null});
  stateEquals(await next.call({song:link}),"succeeded");
  assertOrder(h,next,["--song="+id,"--seconds=45"]);
});
test("cancel during catalog lookup prevents the older commit", {timeout:4000},async t=>{
  const gate=Promise.withResolvers(), reply=Promise.withResolvers();
  const h=harness(t,{worker(op){if(op==="lookup-song"){gate.resolve();return reply.promise}}});
  const request=h.receive("请翻唱《蓝沙滩》，试听 45 秒。");
  const pending=request.call(ordinary);
  await Promise.race([gate.promise,pending.then(()=>assert.fail("lookup did not run"))]);
  try {
    stateEquals(await h.receive("取消，别唱了。").call({action:"cancel"}),"cancelled");
  } finally {reply.resolve({matches:[shore]})}
  await assert.rejects(pending,/已更新|已变更|已取消/u);
  assertNoSubmission(h);
});
test("a newer withdrawal at ingress holds submission before its tool call", {timeout:4000},async t=>{
  const gate=Promise.withResolvers(), reply=Promise.withResolvers();
  const h=harness(t,{worker(op){if(op==="lookup-song"){gate.resolve();return reply.promise}}});
  const pending=h.receive("请翻唱《蓝沙滩》，试听 45 秒。").call(ordinary);
  await Promise.race([gate.promise,pending.then(()=>assert.fail("lookup did not run"))]);
  h.receive("等一下，别做了。");
  reply.resolve({matches:[shore]});
  assertStopped(h,await pending);
});
test("a follow-up question from a different sender cannot cancel my approved selection",async t=>{
  const h=harness(t,{search:[shore,version]});
  stateEquals(await h.receive("帮我翻唱《蓝沙滩》，试听 45 秒。").call(ordinary),"needs_song");
  h.receive("别唱了。",{sender:peer});
  const turn=h.receive("我刚才要翻唱的蓝沙滩，选第一项。",{sender:actor});
  stateEquals(await turn.call({choice:1}),"succeeded");
  assertOrder(h,turn,["--song="+id,"--seconds=45"]);
});
test("status default action remains read-only; explicit redelivery uses this room and the same scope",async t=>{
  const h=harness(t);
  const read=h.receive("查翻唱进度 "+jobId);
  stateEquals(await read.call({action:"order",jobId}),"succeeded");
  const status=h.commands.at(-1);
  assert.equal(status.operation,"status");assert.equal(status.payload.collect,undefined);
  const resend=h.receive("请把翻唱任务 "+jobId+" 的成品重新发到本群，语音和 MP3 都要。");
  stateEquals(await resend.call({jobId,collect:true}),"succeeded");
  const [delivery]=h.collects();
  assert.equal(delivery.jobId,jobId);
  assert.equal(delivery.scope,status.payload.scope);
  assert.equal(delivery.route.to,resend.to);
  assert.equal(delivery.route.replyToId,resend.message);
  assert.equal(h.submits().length,0);
});
for(const [label,text] of [
  ["no task ID","帮我重发这个翻唱到当前群。"],
  ["a different task ID","帮我领取翻唱任务 "+"e1".repeat(12)+" 的成品。"],
  ["status only","只查翻唱进度 "+jobId+"。"],
  ["withdrawal","先别重发翻唱任务 "+jobId+"。"],
  ["other group","把翻唱任务 "+jobId+" 的成品发到别的群。"],
  ["only one part","重发翻唱任务 "+jobId+"，只发 MP3，别发语音。"],
])test("redelivery blocked / "+label,async t=>{
  const h=harness(t);
  const result=await h.receive(text).call({jobId,collect:true});
  assertStopped(h,result);
  assert.deepEqual(h.commands,[]);
});

for (const [label,quote,good] of [
  ["its bot's question","verified-question",true],
  ["an unrelated quoted message","foreign-question",false],
  ["an adjacent unquoted reply",undefined,true],
])test("pending group draft with a pasted link / "+label,async t=>{
  const h=harness(t);
  const first=h.receive("我想让你翻唱一首，试听 45 秒。");
  const reply=await first.call({seconds:45});
  stateEquals(reply,"missing");
  if (quote==="verified-question")first.ack(quote,reply.content[0].text);
  const next=h.receive(link,{metadata:{replyToIdFull:quote}});
  const response=await next.call({song:link});
  if(!good)return assertStopped(h,response);
  stateEquals(response,"succeeded");
  assertOrder(h,next,["--song="+id,"--seconds=45"]);
});
test("an opener from another group member cannot authorize a bare music link",async t=>{
  const h=harness(t);
  stateEquals(await h.receive("请帮我翻唱，试听 45 秒。").call({seconds:45}),"missing");
  assertStopped(h,await h.receive(link,{sender:peer}).call({song:link}));
});
test("a rejected voice omission can be corrected once on this same turn",async t=>{
  const h=harness(t);
  const turn=h.receive(limeMessage);
  assertStopped(h,await turn.call(sameTurn));
  stateEquals(await turn.call(limeArgs),"succeeded");
  assertOrder(h,turn,["--song="+id,"--voice="+lime,"--seconds=45"]);
});
test("old source repeated with contradictory text cannot establish a new order",async t=>{
  const h=harness(t);
  const turn=h.receive(limeMessage);
  h.receive("取消。",{message:turn.message});
  const res=await turn.call(limeArgs).then(value=>({value}),error=>({error}));
  if(res.error)assert.match(res.error.message,/回传地址|未绑定|来源|变更|已变化/u);
  else assertStopped(h,res.value);
  assertNoSubmission(h);
});
test("finishing a lookup after its source becomes disputed never calls submit", {timeout:4000},async t=>{
  const gate=Promise.withResolvers(),reply=Promise.withResolvers();
  const h=harness(t,{worker(op){if(op==="lookup-song"){gate.resolve();return reply.promise}}});
  const turn=h.receive("翻唱《蓝沙滩》，试听 45 秒。");
  const pending=turn.call(ordinary);
  await Promise.race([gate.promise,pending.then(()=>assert.fail("lookup did not run"))]);
  h.receive("取消翻唱。",{message:turn.message});
  reply.resolve({matches:[shore]});
  const terminal=await pending.then(value=>({value}),error=>({error}));
  if(terminal.error)assert.equal(terminal.error.code,"COVER_SOURCE_CHANGED");
  else assertStopped(h,terminal.value);
  assertNoSubmission(h);
});
test("worker receives the original explicit album choice, voice and duration once",async t=>{
  const h=harness(t,{search:[shore,version]});
  const request=h.receive("请用青柠翻唱《蓝沙滩》，试听 45 秒。");
  const unselected=await request.call({...ordinary,voice:"青柠"});
  stateEquals(unselected,"needs_song");assertNoSubmission(h);
  const next=h.receive("选第一个。");
  stateEquals(await next.call({choice:1}),"succeeded");
  const voice=h.submits()[0].argv.find(x=>x.startsWith("--voice="));
  assert.ok(["--voice=青柠","--voice="+lime].includes(voice),"The chosen voice must survive selection");
  assertOrder(h,next,["--song="+id,voice,"--seconds=45"]);
});
test("replace switches songs without retaining the prior song ID or artist",async t=>{
  const h=harness(t,{worker(op,q){if(op==="lookup-song")return {matches:q.title==="纸船"?[boat]:[shore,version]}}});
  stateEquals(await h.receive("用青柠翻唱《蓝沙滩》，试听 45 秒。").call({...ordinary,voice:"青柠"}),"needs_song");
  const next=h.receive("改唱《纸船》，声音和试听长度不变。");
  stateEquals(await next.call({action:"replace",song:"纸船"}),"succeeded");
  const voice=h.submits()[0].argv.find(x=>x.startsWith("--voice="));
  assert.ok(["--voice=青柠","--voice="+lime].includes(voice),"The chosen voice must survive replacement");
  assertOrder(h,next,["--song="+other,voice,"--seconds=45"]);
});
test("scope is per sender and chat even for a status-only tool action",async t=>{
  const h=harness(t);
  const turns=[h.receive("查询翻唱进度 "+jobId),h.receive("查询翻唱进度 "+jobId,{sender:peer}),
    h.receive("查询翻唱进度 "+jobId,{group:null})];
  for(const turn of turns)await turn.call({jobId});
  assert.equal(new Set(h.commands.map(c=>c.payload.scope)).size,3);
  assertNoSubmission(h);
});
test("queue and voice catalog are read-only",async t=>{
  const h=harness(t);
  const queue=await h.receive("现在有几个翻唱任务？").call({queueStatus:true});
  assert.match(queue.content[0].text,/没有排队/u);
  const list=await h.receive("有几种音色？").call({listVoices:true});
  assert.match(list.content[0].text,/青柠/u);
  assert.deepEqual(h.commands.map(c=>c.operation),["queue-status","list-voices"]);
  assertNoSubmission(h);
});
test("queued order gets one grace-period status poll, with actual worker state",async t=>{
  const h=harness(t,{worker(op){if(op==="status")return {state:"running",jobId,progress:{stage:"tuning",completed:1,total:7}}}});
  const turn=h.receive(limeMessage);
  const response=await turn.call(limeArgs);
  stateEquals(response,"running");
  assert.match(response.content[0].text,/1\/7/u);
  assert.equal(h.commands.filter(x=>x.operation==="status").length,1);
  assertOrder(h,turn,["--song="+id,"--voice="+lime,"--seconds=45"]);
});
test("a cached order does not add a second status call or duplicate delivery",async t=>{
  const h=harness(t,{worker(op){if(op==="submit")return {jobId,state:"succeeded",sha256:"a".repeat(64),
    fileName:"蓝沙滩.mp3",range:{seconds:45,full:false},deliveryParts:{voice:"sent",file:"sent"},deliveryRouteBound:true}}});
  const turn=h.receive(limeMessage);
  const response=await turn.call(limeArgs);
  stateEquals(response,"succeeded");
  assert.match(response.content[0].text,/语音已送达，MP3 文件已送达/u);
  assert.equal(h.commands.filter(c=>c.operation==="status").length,0);
  assertOrder(h,turn,["--song="+id,"--voice="+lime,"--seconds=45"]);
});
test("cancellation cannot claim to undo an already-in-flight submission", {timeout:4000},async t=>{
  const gate=Promise.withResolvers(),reply=Promise.withResolvers();
  const h=harness(t,{worker(op){if(op==="submit"){gate.resolve();return reply.promise}}});
  const turn=h.receive("帮我翻唱《蓝沙滩》，试听 45 秒。");
  const pending=turn.call(ordinary);
  await Promise.race([gate.promise,pending.then(()=>assert.fail("submit did not run"))]);
  let cancel;
  try {cancel=await h.receive("取消刚才的翻唱。").call({action:"cancel"})}
  finally {reply.resolve({state:"queued",jobId})}
  await pending;
  stateEquals(cancel,"submission_pending");
  assert.match(cancel.content[0].text,/没有取消|无法确认|已经提交|已开始提交/u);
  assertOrder(h,turn,["--song="+id,"--seconds=45"]);
});

test("a fabricated duration or a dropped start offset is not supported by the message",async t=>{
  const h=harness(t);
  assertStopped(h,await h.receive("翻唱《蓝沙滩》").call({song:"蓝沙滩",seconds:56}));
  assertStopped(h,await h.receive("翻唱《蓝沙滩》，从第 15 秒开始，试听 45 秒。").call(ordinary));
});
test("a different choice from the user's reply cannot enter the worker",async t=>{
  const h=harness(t,{search:[shore,version]});
  stateEquals(await h.receive("请翻唱《蓝沙滩》，试听 45 秒。").call(ordinary),"needs_song");
  assertStopped(h,await h.receive("选第一个。").call({choice:2}));
});
test("a reply to someone else's question cannot select a version",async t=>{
  const h=harness(t,{search:[shore,version]});
  stateEquals(await h.receive("请翻唱《蓝沙滩》，试听 45 秒。").call(ordinary),"needs_song");
  const question=h.receive("我们今晚去哪家餐厅？第一家还是第二家？",{sender:peer});
  const answer=h.receive("第一个。",{metadata:{replyToIdFull:question.message}});
  assertStopped(h,await answer.call({choice:1}));
});
test("a cancellation at ingress after a redelivery request cannot cause a resend",async t=>{
  const h=harness(t);
  const before=h.receive("请把翻唱任务 "+jobId+" 的语音和 MP3 重新发到本群。");
  h.receive("等等，先别发了。");
  const result=await before.call({jobId,collect:true});
  assertNoSubmission(h);
  assert.ok(["collection_cancelled","unconfirmed_intent","unverified_intent"].includes(status(result)));
});
test("expired ingress cannot serve as a source",async t=>{
  const h=harness(t);
  const obsolete=h.receive(limeMessage,{timestamp:Date.now()-61*60*1000});
  await assert.rejects(obsolete.call(limeArgs),/回传地址|未绑定/u);
  assertNoSubmission(h);
});
test("a current cancellation does not revive a prior command after reconnect",async t=>{
  const h=harness(t,{search:[shore,version]});
  const old=h.receive("请翻唱《蓝沙滩》，试听 45 秒。");
  stateEquals(await old.call(ordinary),"needs_song");
  stateEquals(await h.receive("取消上一单翻唱。").call({action:"cancel"}),"cancelled");
  const repeated=await old.call(ordinary);
  assert.ok(["conflict","duplicate","needs_continuation","unconfirmed_intent","unverified_intent"].includes(status(repeated)),status(repeated));
  assertNoSubmission(h);
});
test("an external platform or local path cannot become a NetEase recording",async t=>{
  const h=harness(t);
  const request=h.receive("请翻唱《蓝沙滩》 https://example.invalid/song?id="+id);
  for (const args of [{song:id,songSource:"id"},{song:shore.title}]) {
    stateEquals(await request.call(args),"unsupported_song_link");
  }
  for (const song of ["/untrusted/demo.wav","W:/untrusted/demo.wav","../demo.wav","file:///demo.wav"]) {
    stateEquals(await h.receive("请翻唱《"+song+"》。").call({song}),"unsupported_song_link");
  }
  assert.deepEqual(h.commands,[]);
});

test("the main model may repeat the current displayed search term with a matching index",async t=>{
  const h=harness(t,{search:[shore,version]});
  stateEquals(await h.receive("帮我翻唱《蓝沙滩》，试听 45 秒。").call(ordinary),"needs_song");
  const turn=h.receive("第二个。");
  stateEquals(await turn.call({action:"order",...ordinary,choice:2}),"succeeded");
  assertOrder(h,turn,["--song="+alt,"--seconds=45"]);
});
test("a conflicting title must not accompany a displayed choice",async t=>{
  const h=harness(t,{search:[shore,version]});
  stateEquals(await h.receive("帮我翻唱《蓝沙滩》，试听 45 秒。").call(ordinary),"needs_song");
  assertStopped(h,await h.receive("选第二个。").call({action:"order",song:"纸船",choice:2}));
});
for(const [title,spoken,seconds] of [
  ["one minute","来个《蓝沙滩》翻唱，试听一分钟，不用整首。",60],
  ["45 seconds","帮我翻唱《蓝沙滩》，不要整曲，只试听 45 秒。",45]
])test("negated full length retains a positive preview / "+title,async t=>{
  const h=harness(t);
  const turn=h.receive(spoken);
  stateEquals(await turn.call({song:"蓝沙滩",seconds}),"succeeded");
  assertOrder(h,turn,["--song="+id,"--seconds="+seconds]);
});
test("a retracted first title does not prevent a clear request for the second",async t=>{
  const h=harness(t);
  const turn=h.receive("别翻唱《纸船》，我要你翻唱的是《蓝沙滩》，整首。");
  stateEquals(await turn.call({song:"蓝沙滩",full:true}),"succeeded");
  assertOrder(h,turn,["--song="+id,"--full"]);
});
test("a retracted first title cannot be submitted instead of the replacement",async t=>{
  const h=harness(t,{search:[boat]});
  assertStopped(h,await h.receive("别翻唱《纸船》，我要你翻唱的是《蓝沙滩》，整首。").call({song:"纸船",full:true}));
});
test("a final withdrawal cancels even a corrected title",async t=>{
  const h=harness(t);
  assertStopped(h,await h.receive("别翻唱《纸船》，我要你翻唱的是《蓝沙滩》，等一下，先别做。").call({song:"蓝沙滩"}));
});
test("the main model may copy a Chinese voice descriptor alongside its unique label",async t=>{
  const h=harness(t);
  const turn=h.receive("想听青柠的声音，帮我翻唱《蓝沙滩》，试听45秒。");
  stateEquals(await turn.call({...ordinary,voice:"青柠的声音"}),"succeeded");
  assertOrder(h,turn,["--song="+id,"--voice="+lime,"--seconds=45"]);
  assert.deepEqual(h.commands.filter(c=>c.operation==="voice-identity").map(c=>c.payload.voice),["青柠的声音","青柠"]);
});
test("an unsettled voice selection cannot render a default take",async t=>{
  const h=harness(t);
  assertStopped(h,await h.receive("帮我翻唱《蓝沙滩》，声音选谁我还没想好。").call({song:"蓝沙滩"}));
});
test("a text title can be explicitly typed without treating it as an ID",async t=>{
  const h=harness(t);
  const turn=h.receive("帮我翻唱《蓝沙滩》，试听45秒。");
  stateEquals(await turn.call({...ordinary,songSource:"title"}),"succeeded");
  assertOrder(h,turn,["--song="+id,"--seconds=45"]);
});
test("a discarded link must never supply a missing draft song",async t=>{
  const h=harness(t);
  const first=h.receive("链接贴错了，我想要翻唱，歌名稍后告诉你。"+link);
  stateEquals(await first.call({action:"order"}),"missing");
  assertNoSubmission(h);
});
test("an explicit first segment retains its zero anchor",async t=>{
  const h=harness(t);
  const turn=h.receive("请翻唱《蓝沙滩》，前45秒。");
  stateEquals(await turn.call(ordinary),"succeeded");
  assertOrder(h,turn,["--song="+id,"--start=0","--seconds=45"]);
});

test("a configured addressee or an @mention plus a bare link never creates an order",async t=>{
  const saved=process.env.HOSHINO_QQ_BOT_NAME;
  process.env.HOSHINO_QQ_BOT_NAME="示例小助手";
  t.after(()=>{
    if(saved === undefined) delete process.env.HOSHINO_QQ_BOT_NAME;
    else process.env.HOSHINO_QQ_BOT_NAME=saved;
  });
  const h=harness(t);
  for (const text of ["示例小助手，"+link,"@示例小助手 "+link,"@其他称呼 "+link]) {
    assertStopped(h,await h.receive(text).call({song:link}));
  }
});

test.after(()=>{
  assert.equal(counts.external,0,"Network or unmocked worker call was attempted");
  assert.equal(counts.llm,0,"Independent review was attempted");
});
