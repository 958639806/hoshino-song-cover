import assert from "node:assert/strict";
import test from "node:test";
import {harness, counts, lime, shore, id, peer} from "./fixtures/primary-host.mjs";

const song=shore.title, link="https://music.163.com/song?id="+id;
function fixture(t,title=song) {
  const row={...shore,title};
  const h=harness(t,{search:[row],metadataRows:[row]});
  t.after(()=>assert.equal(counts.llm+counts.external,0));
  return h;
}
async function accepted(h,line,args,flags=[]) {
  const turn=h.receive(line);
  const reply=await turn.call(args);
  assert.equal(reply.details.state,"succeeded",reply.content[0].text);
  assert.equal(h.submits().length,1);
  const [{argv,route}]=h.submits();
  for(const option of ["--song="+id,...flags]) assert.ok(argv.includes(option),option);
  assert.equal(route.replyToId,turn.message);
  assert.equal(route.senderId,turn.sender);
  return argv;
}
async function prevented(h,line,args) {
  const r=await h.receive(line).call(args);
  assert.equal(h.submits().length,0);
  assert.ok(!["missing","needs_song","succeeded","queued","running"].includes(r.details.state),r.details.state);
}

for(const [kind,message] of [
  ["hypothesis","假如我让你翻唱《蓝沙滩》，你会怎么处理？"],
  ["reported","她说她想翻唱《蓝沙滩》。"],
  ["past","刚才已经翻唱过《蓝沙滩》了。"],
  ["prior","上面说的翻唱是不是《蓝沙滩》？"],
  ["cost","如果要翻唱《蓝沙滩》，得花多少钱？"],
  ["deferred","等周末再帮我翻唱《蓝沙滩》。"],
  ["future","请明天再翻唱《蓝沙滩》。"],
  ["duration","翻唱《蓝沙滩》整首要花多久？"],
  ["lyrics","《蓝沙滩》这首歌讲什么？"],
  ["voice","上次你翻唱的《蓝沙滩》用什么音色？"],
  ["fact","星野，蓝沙滩一般分布在哪儿？只回文字。"],
  ["mention","星野，《蓝沙滩》。"],
  ["price with link","翻唱要多少钱？"+link],
  ["cancelled","帮我翻唱《蓝沙滩》，算了，先别做。"],
  ["not now","等我通知再翻唱《蓝沙滩》。"],
  ["afterthought","翻唱《蓝沙滩》，明天再做。"],
  ["translate","帮我把“翻唱《蓝沙滩》”翻译成英文。"],
  ["speech","我朋友说要翻唱《蓝沙滩》，我只是转述。"],
  ["no action","我喜欢《蓝沙滩》的翻唱版。"],
  ["conversation","我最近在听《蓝沙滩》。"],
  ["mention only","星野，我特别喜欢《蓝沙滩》。"],
  ["deferred request","请明天帮我翻唱《蓝沙滩》。"],
  ["nested question","我发“翻唱《蓝沙滩》”你会受理吗？"],
  ["quoted order","“翻唱《蓝沙滩》”"],
  ["command example","给我解释一下翻唱《蓝沙滩》这个命令。"],
  ["previous recording","之前翻唱的《蓝沙滩》是哪一版？"],
  ["price only","翻唱《蓝沙滩》收费吗？"],
  ["ability","星野，你能翻唱《蓝沙滩》吗？"],
  ["ambiguous","请用青柠或露芽翻唱《蓝沙滩》。"],
]) test("decline an incorrect proposal / "+kind,async t=>{
  await prevented(fixture(t),message,{song:message.includes(link)?link:song});
});

for(const follow of [link,song])test("a hypothetical must not leave a draft / "+(follow===link?"link":"title"),async t=>{
  const h=fixture(t);
  await prevented(h,"假如我让你翻唱，你会怎么处理？",{});
  await prevented(h,follow,{song:follow});
});
test("a fact question does not complete a pending song by substring",async t=>{
  const h=fixture(t);
  assert.equal((await h.receive("帮我翻唱，稍后给你歌名。").call({})).details.state,"missing");
  await prevented(h,"蓝沙滩是什么颜色？",{song});
});
test("same-sender prior share is not consent to a pricing question",async t=>{
  const h=fixture(t);
  h.receive(link);
  await prevented(h,"如果要翻唱刚才那首，得花多少钱？",{song:link});
});
test("a real draft and an exact title that is also a question",async t=>{
  const title="蓝沙滩是什么颜色？";
  const h=fixture(t,title);
  const d=await h.receive("请用青柠帮我翻唱一首，晚点给歌名。").call({voice:"青柠"});
  assert.equal(d.details.state,"missing");
  await h.receive("《蓝沙滩》",{sender:peer}).call({song});
  assert.equal(h.submits().length,0);
  // The worker resolves the label inherited from the approved prior turn.
  await accepted(h,title,{song:title},["--voice=青柠"]);
});
test("cancel the correct draft without submitting a later title",async t=>{
  const h=fixture(t);
  assert.equal((await h.receive("请用青柠的声音帮我翻唱，歌名我稍后给。").call({voice:"青柠"})).details.state,"missing");
  assert.equal((await h.receive("取消点歌。").call({action:"cancel"})).details.state,"cancelled");
  await prevented(h,song,{song});
});
for(const clause of [
  "请用青柠帮我翻唱","请用青柠的声音帮我翻唱","用青柠的声线给我翻唱","请你用青柠音色替我翻唱",
  "能不能用青柠帮我翻唱","请帮我用青柠的声音翻唱","请用青柠，帮我翻唱","用青柠为我普通翻唱",
])test("voice and beneficiary / "+clause, async t=>{
  await accepted(fixture(t),clause+"《蓝沙滩》。",{voice:"青柠",song},["--voice="+lime]);
});
for(const [label,voice]of [["wrong","露芽"],["absent",undefined],["default","默认"],["part","青"]])
  test("no voice substitution / "+label,async t=>{
    await prevented(fixture(t),"请用青柠的声音帮我翻唱《蓝沙滩》。",{song,...(voice?{voice}:{})});
  });
test("omitting a name across a comma cannot silently use the default",async t=>{
  await prevented(fixture(t),"请用青柠，帮我翻唱《蓝沙滩》。",{song});
});
test("a repeated name neither creates ambiguity nor changes the requested voice",async t=>{
  await accepted(fixture(t),"请用青柠帮我翻唱《蓝沙滩》，音色用青柠。",{song,voice:"青柠"},["--voice="+lime]);
});
test("two different names cannot silently pick the first one",async t=>{
  await prevented(fixture(t),"用青柠帮我翻唱《蓝沙滩》，音色用露芽。",{song,voice:"青柠"});
});
test("an explicit voice correction can supersede the old name",async t=>{
  await accepted(fixture(t),"用露芽帮我翻唱《蓝沙滩》，音色改成青柠。",{song,voice:"青柠"},["--voice="+lime]);
});
for(const [title,text] of [
  ["青柠","请翻唱《青柠》。"],
  ["青柠的午后","请翻唱《青柠的午后》。"],
  [song,"@青柠 翻唱《蓝沙滩》。"],
  [song,"请帮我翻唱青柠唱的《蓝沙滩》。"],
])test("unrelated name cannot authorize a custom voice / "+text,async t=>{
  await prevented(fixture(t,title),text,{song:title,voice:"青柠"});
});
test("a voice named independently can also be the title",async t=>{
  await accepted(fixture(t,"青柠"),"用青柠帮我翻唱《青柠》。",{song:"青柠",voice:"青柠"},["--voice="+lime]);
});
test("a trim in decibels is not evidence for an entire song",async t=>{
  await prevented(fixture(t),"翻唱《蓝沙滩》，伴奏降低3分贝。",{song,full:true,backingTrimDb:-3});
});
test("announcing the title later does not schedule the order",async t=>{
  const h=fixture(t);
  assert.equal((await h.receive("帮我翻唱一首，歌名我待会儿再说。").call({})).details.state,"missing");
  await accepted(h,song,{song});
});
test("a fake name must not replace the confirmed voice by prefix",async t=>{
  await prevented(fixture(t),"用青柠派的声音帮我翻唱《蓝沙滩》。",{song,voice:"青柠"});
});
for(const [title,qualifier]of [["青柠","，只用默认音色"],["1990","，歌名就是这几个数字"],["蓝沙滩",""],["明天再翻唱",""]])
  test("discard unrequested full, never send --full / "+title,async t=>{
    const args={song:title,full:true};
    if(/^\d+$/u.test(title))args.songSource="title";
    const argv=await accepted(fixture(t,title),"麻烦翻唱《"+title+"》"+qualifier+"。",args);
    assert.ok(argv.every(x=>!/^--(?:full|voice|start|seconds)\b/u.test(x)));
  });
test("explicit full and backing trim stay intact",async t=>{
  await accepted(fixture(t),"请用默认音色帮我翻唱《蓝沙滩》整曲，伴奏降低 3 分贝。",
    {song,full:true,backingTrimDb:-3},["--full","--backing-trim-db=-3"]);
});
for(const [label,end] of [["range","试听 30 秒"],["start","从 15 秒开始"],["section","只唱副歌"],["ambiguous","整首还是试听呢，我还没确定"]])
  test("conflicting scope is not auto-corrected / "+label,async t=>{
    await prevented(fixture(t),"请翻唱《蓝沙滩》，"+end+"。",{song,full:true});
  });
test("a selected title cannot replace an earlier range with a fabricated full",async t=>{
  const h=fixture(t);
  assert.equal((await h.receive("帮我翻唱一首，试听45秒。").call({seconds:45})).details.state,"missing");
  await prevented(h,"《蓝沙滩》",{song,full:true});
});
test("id-first turns tell the primary model to act, still require a proposal",async t=>{
  const h=fixture(t);
  const u=h.receive("网易云歌曲 ID "+id+"，翻唱 30 秒。");
  assert.match(u.prompt.appendContext,/ID 在前/u);
  assert.match(u.prompt.appendContext,/songSource=id/u);
  assert.equal(h.commands.length,0);
  assert.equal((await u.call({song:id,songSource:"id",seconds:30})).details.state,"succeeded");
  assert.equal(h.submits().length,1);
  assert.ok(h.submits()[0].argv.includes("--seconds=30"));
});
for(const title of ["如果要翻唱，多少钱？","明天再翻唱","你听过这首歌吗？","是谁在唱？"])
  test("a quoted title is data / "+title,async t=>{
    await accepted(fixture(t,title),"星野，请翻唱《"+title+"》。",{song:title});
  });
test("polite phrasing still works",async t=>{
  await accepted(fixture(t),"你能帮我翻唱《蓝沙滩》吗？",{song});
});
test("a question about someone else's singing doesn't authorize a new draft",async t=>{
  await prevented(fixture(t),"你知道他翻唱过哪些歌吗？",{});
});
