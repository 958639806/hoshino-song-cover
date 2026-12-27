/** Regression cases for the ordinary QQ order path. All worker effects are simulated. */
import assert from "node:assert/strict";
import test from "node:test";
import {harness,counts,id,lime,peer,shore,version,alt} from "./fixtures/primary-host.mjs";

const byId={song:id,songSource:"id",seconds:45};
const byTitle={song:"蓝沙滩"};
const phrase=voice=>"请用"+voice+"翻唱《蓝沙滩》，网易云歌曲 ID "+id+"，试听 45 秒。";
const prevent = async(h,text,args,options)=>{
  const n=h.submits().length;
  const result=await h.receive(text,options).call(args);
  assert.equal(h.submits().length,n);
  assert.equal(result.details.jobId,undefined);
  assert.equal(h.collects().length,0);
  return result.details.state;
};
function exact(h,argv) {
  assert.equal(h.submits().length,1);
  assert.deepEqual([...h.submits()[0].argv].sort(),["--song="+id,...argv].sort());
  assert.equal(counts.external,0);assert.equal(counts.llm,0);
}
for (const [name,line,args,argv] of [
  ["absolute interval","只要第 15 秒到第 60 秒",{start:15,seconds:45},["--start=15","--seconds=45"]],
  ["join marker","从第15秒唱到第60秒",{start:15,seconds:45},["--start=15","--seconds=45"]],
  ["shared seconds suffix","只要15至60秒",{start:15,seconds:45},["--start=15","--seconds=45"]],
  ["clock endpoints","从 00:15 到 01:00",{start:15,seconds:45},["--start=15","--seconds=45"]],
  ["clock dash","00:15–01:00",{start:15,seconds:45},["--start=15","--seconds=45"]],
  ["fractional endpoints","从12.3秒到42.4秒",{start:12.3,seconds:30.1},["--start=12.3","--seconds=30.1"]],
  ["composite endpoint","从一分十五秒到两分零五秒",{start:75,seconds:50},["--start=75","--seconds=50"]],
  ["relative start","15秒起试听45秒",{start:15,seconds:45},["--start=15","--seconds=45"]],
  ["front half","前半分钟",{start:0,seconds:30},["--start=0","--seconds=30"]],
  ["front half implicit zero","前半分钟",{seconds:30},["--start=0","--seconds=30"]],
  ["offset before half","从15秒开始唱半分钟",{start:15,seconds:30},["--start=15","--seconds=30"]],
  ["new duration","试听 30 秒，不对，改成 45 秒",{seconds:45},["--seconds=45"]],
  ["corrected full","先试听45秒，算了，改成整首",{full:true},["--full"]],
  ["quiet bed","伴奏降3dB",{backingTrimDb:-3},["--backing-trim-db=-3"]],
  ["unicode and gain","前 45 秒，伴奏降低３分贝",{seconds:45,backingTrimDb:-3},["--backing-trim-db=-3","--start=0","--seconds=45"]],
  ["positive gain","背景音乐提高两分贝",{backingTrimDb:2},["--backing-trim-db=2"]],
  ["decimal gain","BGM 调低 2.5 dB",{backingTrimDb:-2.5},["--backing-trim-db=-2.5"]],
  ["signed trim","伴奏 −3 dB",{backingTrimDb:-3},["--backing-trim-db=-3"]],
  ["fixed bed","伴奏固定在 -6 dB",{backingDb:-6},["--backing-db=-6"]],
])test("preserve requested parameters / "+name,async t=>{
  const h=harness(t);
  const r=await h.receive("请翻唱《蓝沙滩》，"+line+"。").call({...byTitle,...args});
  assert.equal(r.details.state,"succeeded");
  exact(h,argv);
});

for(const [name,text,args]of [
  ["wrong end as length","翻唱《蓝沙滩》15秒到60秒",{start:15,seconds:60}],
  ["wrong start","翻唱《蓝沙滩》15秒到60秒",{start:0,seconds:45}],
  ["missing duration","翻唱《蓝沙滩》15秒到60秒",{start:15}],
  ["bad clock","翻唱《蓝沙滩》00:79到02:00",{start:79,seconds:41}],
  ["negative span","翻唱《蓝沙滩》从60秒到15秒",{start:15,seconds:45}],
  ["two spans","翻唱《蓝沙滩》从15秒到60秒和从70秒到90秒",{start:15,seconds:45}],
  ["no invented gain","翻唱《蓝沙滩》，试听30秒",{seconds:30,backingTrimDb:3}],
  ["wrong sign","翻唱《蓝沙滩》，伴奏降低3分贝",{backingTrimDb:3}],
  ["wrong kind","翻唱《蓝沙滩》，伴奏降低3分贝",{backingDb:-3}],
  ["wrong level","翻唱《蓝沙滩》，伴奏 -13 dB",{backingTrimDb:-3}],
  ["wrong source","翻唱《蓝沙滩》，人声降低3分贝",{backingTrimDb:-3}],
  ["no unauthorized fallback","请用青柠翻唱《蓝沙滩》",{voice:"默认音色"}],
  ["cancel after change","翻唱《蓝沙滩》试听45秒，改成整首，算了。",{full:true}],
  ["real cancellation","先翻唱《蓝沙滩》45秒，算了，不唱了。",{seconds:45}],
  ["declined","先别翻唱《蓝沙滩》，前半分钟",{seconds:30}],
])test("reject inconsistent proposal / "+name,async t=>{
  await prevent(harness(t),text,{...byTitle,...args});
});

for(const [where,person]of [["group",{}],["direct",{group:null,owner:true}]]){
  for(const text of [
    "《蓝沙滩》这首歌有翻唱版吗？","你听过《蓝沙滩》的翻唱版吗？","《蓝沙滩》有没有翻唱版本",
    "你会翻唱《蓝沙滩》吗？","星野，你能不能翻唱《蓝沙滩》？","有谁翻唱过《蓝沙滩》？",
    "朋友问：“你会翻唱《蓝沙滩》吗？”","请告诉我有哪些翻唱音色，举例用《蓝沙滩》说明。",
    "星野，请帮我查查《蓝沙滩》有翻唱版吗？","帮我找一下《蓝沙滩》的翻唱版本。",
  ])test(where+" / information is not an order / "+text, async t=>{
    const h=harness(t);
    await prevent(h,text,byTitle,person);
    assert.equal(h.commands.some(x=>x.operation==="lookup-song"),false);
  });
  for(const text of ["能不能帮我翻唱《蓝沙滩》？","麻烦你翻唱《蓝沙滩》","可以帮我翻唱《蓝沙滩》吗？","/翻唱 蓝沙滩"])
    test(where+" / a real request / "+text,async t=>{
      const h=harness(t);
      const r=await h.receive(text,person).call(byTitle);
      assert.equal(r.details.state,"succeeded");exact(h,[]);
    });
}

for(const label of ["默认","默认音色","默认声音","默认声线","默认的音色"])test("default is not a catalog lookup / "+label,async t=>{
  const h=harness(t);
  const r=await h.receive(phrase(label)).call({...byId,voice:label});
  assert.equal(r.details.state,"succeeded");
  exact(h,["--seconds=45"]);
});
test("default, omitted by the model, clears the previous draft voice",async t=>{
  const h=harness(t);
  const draft=await h.receive("请用青柠翻唱，歌名待会儿给。").call({voice:"青柠"});
  assert.ok(!draft.details.jobId);assert.equal(h.submits().length,0);
  const r=await h.receive(phrase("默认音色")).call(byId);
  assert.equal(r.details.state,"succeeded");exact(h,["--seconds=45"]);
});
const rejected=p=>({error:"未识别这个音色。",state:"rejected_before_queue",requestKey:p.requestKey});
const unknown={...byId,voice:"虚构无效名"};
function worker(op,p) {
  if(op==="submit" && p.argv.includes("--voice=虚构无效名"))return rejected(p);
}
test("explicit validation rejection permits an immediate corrected request",async t=>{
  const h=harness(t,{worker});
  const first=await h.receive(phrase(unknown.voice)).call(unknown);
  assert.equal(first.details.state,"not_submitted");assert.equal(first.details.jobId,undefined);
  assert.match(first.content[0].text,/未入队.*音色/u);
  const fixed=await h.receive(phrase("青柠")).call({...byId,voice:"青柠"});
  assert.equal(fixed.details.state,"succeeded");
  assert.equal(h.submits().length,2);
  assert.ok(h.submits()[1].argv.includes("--voice="+lime));
});
test("rejected submission may be cancelled, no pending or phantom order",async t=>{
  const h=harness(t,{worker});
  const first=await h.receive(phrase(unknown.voice)).call(unknown);
  assert.equal(first.details.state,"not_submitted");
  const r=await h.receive("取消刚才的点歌").call({action:"cancel"});
  assert.equal(r.details.state,"cancelled");
  assert.equal(h.submits().length,1);
});
test("unknown custom voice cannot silently fall back; explicitly switching to default works",async t=>{
  const h=harness(t,{worker});
  assert.equal((await h.receive(phrase(unknown.voice)).call(unknown)).details.state,"not_submitted");
  const r=await h.receive(phrase("默认声音")).call(byId);
  assert.equal(r.details.state,"succeeded");
  assert.equal(h.submits().length,2);
  assert.ok(!h.submits()[1].argv.some(a=>a.startsWith("--voice=")));
});
for(const [label,fail]of [
  ["untyped same text",p=>({error:rejected(p).error})],
  ["uncertain transport",()=>({error:"状态暂不可用。" })],
  ["different receipt",p=>({...rejected(p),requestKey:"c".repeat(64)})],
])test("an unclear worker reply still prevents duplicate submission / "+label,async t=>{
  const h=harness(t,{worker:(op,p)=>op==="submit"?fail(p):undefined});
  await assert.rejects(h.receive(phrase("青柠")).call({...byId,voice:"青柠"}));
  const retry=await h.receive(phrase("青柠")).call({...byId,voice:"青柠"});
  assert.equal(retry.details.state,"submission_pending");assert.equal(h.submits().length,1);
});
test("failed same-message retry cannot release an earlier uncertain submission",async t=>{
  let attempt=0;
  const h=harness(t,{worker(op,p){if(op==="submit")return ++attempt===1?{error:"回执缺失"}:rejected(p)}});
  const turn=h.receive(phrase("青柠"));
  const args={...byId,voice:"青柠"};
  await assert.rejects(turn.call(args));
  const second=await turn.call(args);
  assert.equal(second.details.state,"submission_pending");
  assert.equal((await h.receive(phrase("青柠")).call(args)).details.state,"submission_pending");
  assert.equal(attempt,2);
});


test("discard a prior offset when the same requester changes the selection to the first half minute",async t=>{
  const h=harness(t,{search:[shore,version]});
  const r=await h.receive("请翻唱《蓝沙滩》，从第15秒开始试听45秒。").call({...byTitle,start:15,seconds:45});
  assert.equal(r.details.state,"needs_song");
  const choose=await h.receive("选第一个，改成前半分钟。").call({choice:1,seconds:30});
  assert.equal(choose.details.state,"succeeded");
  exact(h,["--start=0","--seconds=30"]);
});
test("an excluded default must not be used when the caller omitted a voice",async t=>{
  await prevent(harness(t),"翻唱《蓝沙滩》，不要用默认音色。",byTitle);
});
test("a failed request can switch to a named voice without repeating the song",async t=>{
  const h=harness(t,{worker});
  const bad=await h.receive(phrase(unknown.voice)).call(unknown);
  assert.equal(bad.details.state,"not_submitted");
  const resp=await h.receive("音色换成青柠。").call({voice:"青柠"});
  assert.equal(resp.details.state,"succeeded");
  assert.deepEqual([...h.submits()[1].argv].sort(),["--song="+id,"--voice="+lime,"--seconds=45"].sort());
});
test("two corrections with the same source never submit a second successful job",async t=>{
  const h=harness(t,{worker});
  assert.equal((await h.receive(phrase(unknown.voice)).call(unknown)).details.state,"not_submitted");
  const choice=h.receive(phrase("青柠"));
  const args={...byId,voice:"青柠"};
  assert.equal((await choice.call(args)).details.state,"succeeded");
  assert.equal((await choice.call(args)).details.state,"duplicate");
  assert.equal(h.submits().length,2);
});
test("correction belongs to one sender, and only that sender can use the earlier song",async t=>{
  const h=harness(t,{worker});
  assert.equal((await h.receive(phrase(unknown.voice)).call(unknown)).details.state,"not_submitted");
  await prevent(h,"改用默认音色。",{voice:"默认音色"},{sender:peer});
  assert.equal((await h.receive("改用默认音色。").call({voice:"默认音色"})).details.state,"succeeded");
  assert.deepEqual(h.submits()[1].argv,["--song="+id,"--seconds=45"]);
});


test("an unsolicited placeholder does not become a literal Fish model name",async t=>{
  const h=harness(t);
  assert.equal((await h.receive("请翻唱《蓝沙滩》。").call({...byTitle,voice:"默认音色"})).details.state,"succeeded");
  exact(h,[]);
});
test("the model cannot replace a draft voice with a fabricated default",async t=>{
  const h=harness(t);
  await h.receive("先用青柠翻唱，歌名待会给。").call({voice:"青柠"});
  await prevent(h,"要《蓝沙滩》。",{...byTitle,voice:"默认音色"});
});
test("valid JSON without a task ID is still uncertain, not an argument rejection",async t=>{
  const h=harness(t,{worker:op=>op==="submit"?{state:"queued"}:undefined});
  await assert.rejects(h.receive(phrase("青柠")).call({...byId,voice:"青柠"}),/回执/u);
  const retry=await h.receive(phrase("青柠")).call({...byId,voice:"青柠"});
  assert.equal(retry.details.state,"submission_pending");
  assert.equal(h.submits().length,1);
});
test("voice-like words inside a song title do not clear the active voice",async t=>{
  const h=harness(t,{search:[{...shore,title:"默认音色"}]});
  const r=await h.receive("请用青柠翻唱《默认音色》。").call({song:"默认音色",voice:"青柠"});
  assert.equal(r.details.state,"succeeded");
  exact(h,["--voice="+lime]);
});
