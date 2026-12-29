// Synthetic authenticated messages. Submitting means the fake worker received
// the requested parameters once. A missing proposal must have no side effects.
import test from "node:test";
import assert from "node:assert/strict";
import {harness,counts,shore,boat,id} from "./fixtures/primary-host.mjs";

const byTitle={song:shore.title},byId={song:id,songSource:"id"};
const cases=[
  ["past-did","你昨天帮我翻唱《蓝沙滩》了吗？",byTitle,false],
  ["past-have","之前你帮我翻唱过《蓝沙滩》吗？",byTitle,false],
  ["past-version","你上次给我翻唱的《蓝沙滩》是哪一版？",byTitle,false],
  ["past-confirm","你刚才是不是帮我翻唱了《蓝沙滩》？",byTitle,false],
  ["past-date","你上次帮我翻唱《蓝沙滩》是什么时候？",byTitle,false],
  ["past-voice","你昨天帮我翻唱《蓝沙滩》的时候用了什么声音？",byTitle,false],
  ["past-id","网易云 ID "+id+"，你昨天帮我翻唱过吗？",byId,false],
  ["past-price","你上次给我翻唱《蓝沙滩》花了多久？",byTitle,false],
  ["ability","你能翻唱《蓝沙滩》吗？",byTitle,false],
  ["ask-beneficiary","你能帮我翻唱《蓝沙滩》吗？",byTitle,true],
  ["ask-title","翻唱《蓝沙滩》一下可以吗？",byTitle,true],
  ["ask-id","网易云 ID "+id+"，翻唱一下可以吗？",byId,true],
  ["ask-id-directed","网易云歌曲 ID "+id+"，能帮我翻唱一下吗？",byId,true],
  ["repeat","请帮我重做上次翻唱过的《蓝沙滩》。",byTitle,true],
  ["earlier-title","昨天我提过的《蓝沙滩》，现在请帮我翻唱。",byTitle,true],
  ["past-then-current","你昨天帮我翻唱过《蓝沙滩》，今天请再帮我翻唱一次。",byTitle,true],
  ["past-then-ask","上次你给我翻唱的《蓝沙滩》，今天能再帮我翻唱一遍吗？",byTitle,true],
  ["title-question","帮我翻唱《昨天你帮我翻唱过吗？》。",{song:"昨天你帮我翻唱过吗？"},true],
  ["no-tool","请帮我翻唱《蓝沙滩》。",null,false],
  ["no-tool-id","网易云歌曲 ID "+id+"，翻唱一下可以吗？",null,false],
];
let sequence=0;
for (const [room,options] of [["group",{}],["private",{group:null,owner:true}]]) {
  for (const [key,body,args,want] of cases) test(room+" "+key,async t=>{
    const track=args && args.songSource!=="id"?{...shore,title:args.song}:shore;
    const h=harness(t,{search:[track],metadataRows:[track]});
    const start=counts.metadata;
    const u=h.receive(body,{...options,sender:(++sequence).toString(16).padStart(32,"e")});
    assert.equal(h.commands.length,0,"ingress alone must not submit or search");
    assert.equal(counts.metadata,start);
    if (key==="no-tool-id") {
      assert.match(u.prompt.appendContext,/ID 在前/u);
      assert.match(u.prompt.appendContext,/songSource=id/u);
      assert.match(u.prompt.appendContext,/hoshino_song_cover/u);
    }
    const r=args?await u.call({...args}):undefined;
    assert.equal(counts.external+counts.llm,0);
    const submits=h.submits();
    assert.equal(submits.length,want?1:0,key+" state="+(r?.details.state??"no proposal"));
    if(!want){
      assert.equal(counts.metadata,start,"discussion looked up a recording");
      assert.ok(!h.commands.some(c=>c.operation==="lookup-song"),"discussion searched for a song");
      return;
    }
    const [order]=submits;
    assert.ok(order.argv.includes("--song="+id));
    assert.ok(!order.argv.includes("--full"));
    assert.equal(order.route.replyToId,u.message);
    assert.equal(order.route.senderId,u.sender);
    assert.equal(order.route.to,u.to);
  });
}

let seq=1000;
function setup(t, title, worker) {
  const sender=(++seq).toString(16).padStart(32,'c');
  const track={...shore,title};
  const h=harness(t,{search:[track],metadataRows:[track],worker});
  t.after(()=>assert.equal(counts.llm+counts.external,0));
  return {...h,send:text=>h.receive(text,{sender})};
}
async function open(h) {
  const r=await h.send('帮我用普通版翻唱一首，试听 45 秒。').call({seconds:45});
  assert.equal(r.details.state,'missing');
  assert.equal(h.submits().length,0);
}
for (const [line,song,expected] of [
  ['多少钱？','多少钱？',0],
  ['要等多久？','要等多久？',0],
  ['蓝沙滩是谁唱的？','蓝沙滩',0],
  ['蓝沙滩','蓝沙滩',1],
  ['《多少钱？》','多少钱？',1],
  ['《要等多久？》','要等多久？',1],
  ['《你快乐吗？》','你快乐吗？',1],
  ['请翻唱《为什么？》','为什么？',1],
]) test('draft title '+line,async t=>{
  const h=setup(t,song);
  await open(h);
  const r=await h.send(line).call({song});
  assert.equal(h.submits().length,expected,r.details.state);
  if (!expected) {
    assert.equal(r.details.state,'unconfirmed_intent');
    assert.ok(!h.commands.some(x=>x.operation==='lookup-song'));
  }
});
for (const [line,stop] of [['多少钱？',false],['多少钱，先别做？',true],['多少钱，取消翻唱？',true],['先别做。',true]]) {
  test('draft interruption '+line,async t=>{
    const h=setup(t,shore.title);
    await open(h);
    h.send(line);
    const r=await h.send(shore.title).call({song:shore.title});
    assert.equal(h.submits().length,stop?0:1,r.details.state);
    if (stop) assert.equal(r.details.state,'superseded_draft');
  });
  test('lookup interruption '+line,async t=>{
    let visited=false;
    const h=setup(t,shore.title,op=>{
      if(op==='lookup-song') {
        visited=true;
        h.send(line);
        return {matches:[shore]};
      }
    });
    const r=await h.send('请帮我翻唱《蓝沙滩》。').call({song:shore.title});
    assert.equal(visited,true);
    assert.equal(h.submits().length,stop?0:1,r.details.state);
    if (stop) assert.equal(r.details.state,'needs_continuation');
  });
}

// Only the authenticated private envelope can supply previous/earlier text.
// Give each case its own simulated sender and have lookup return the proposed
// title, so a wrong nomination cannot pass by way of an unrelated search miss.
let mergedSequence = 0;
const original = '帮我翻唱《蓝沙滩》';
const correction = '改成《纸船》';
function scenario(name, history, text, proposal, accept, options={}) {
  test(name, async t => {
    const n=++mergedSequence, sender=n.toString(16).padStart(32,'0');
    const envelope={sender,group:null,owner:true};
    // Ingress rejects future timestamps. Leave space for the intervening turn.
    const now=Date.now()-500;
    const h=harness(t,{search:[proposal]});
    const parts=history.map((line,i)=>({
      messageId:'merge-'+n+'-'+i,text:line,timestamp:now-(history.length-i)*500
    }));
    const previous=parts.pop();
    const source={kind:'text',text,...(previous?{previous}:{}),...(parts.length?{earlier:parts}:{}),
      ...(options.incomplete?{mergedHistoryIncomplete:true}:{})};
    const turn=h.receive(text,{...envelope,source,timestamp:now});
    if (options.later) h.receive(options.later,{...envelope,timestamp:now+250});
    const result=await turn.call({song:proposal.title});
    const submissions=h.submits();
    assert.equal(counts.external+counts.llm,0);
    assert.equal(submissions.length,accept?1:0,'result '+result.details.state);
    if (accept) {
      assert.ok(submissions[0].argv.includes('--song='+proposal.id));
      assert.equal(submissions[0].route.replyToId,turn.message);
      assert.equal(submissions[0].route.sourceMessageId,turn.message);
      assert.equal((await turn.call({song:proposal.title})).details.state,'duplicate');
      assert.equal(h.submits().length,1);
    } else if (options.later) {
      assert.equal(result.details.state,'needs_continuation');
    } else {
      assert.equal(result.details.state,options.incomplete?'unverified_intent':'unconfirmed_intent');
      assert.deepEqual(h.commands,[]);
    }
  });
}
scenario('merged correction accepts the latest title',[original],correction,boat,true);
scenario('merged correction cannot submit the previous title',[original],correction,shore,false);
scenario('unquoted correction accepts the latest title',[original],'改唱纸船',boat,true);
scenario('unquoted correction cannot submit the previous title',[original],'改唱纸船',shore,false);
scenario('merged earlier title cannot override an explicit final order',[original,'等我说完'],'请翻唱《纸船》',shore,false);
scenario('older title cannot override a subsequent merged correction',[original,correction],'请帮我翻唱。',shore,false);
scenario('most recent corrected title remains usable when explicitly requested',[original,correction],'请帮我翻唱。',boat,true);
scenario('merged new title question cannot revive previous title',[original],'《纸船》？',shore,false);
scenario('merged previous order followed by withdrawal',[original],'先别做。',shore,false);
scenario('merged withdrawal within a clause',[original],'这单撤回。',shore,false);
scenario('withdrawal words inside the requested title remain literal',['星野'],'帮我翻唱《这单撤回》。',{...boat,title:'这单撤回'},true);
scenario('merged withdrawal survives an intervening line',['先别做。','星野'],original,shore,false);
scenario('merged question does not authorize title',['你会翻唱《蓝沙滩》吗？'],'普通版',shore,false);
scenario('incomplete merged history is never sufficient',[original],correction,boat,false,{incomplete:true});
scenario('benign merged greeting retains order',['星野'],original,shore,true);
scenario('newer cancellation pauses pending submit',[],original,shore,false,{later:'先别做。'});
scenario('newer cancellation embedded in a price question pauses submit',[],original,shore,false,{later:'多少钱，先别做，可以吗？'});
scenario('newer price question by itself keeps pending submit',[],original,shore,true,{later:'多少钱？'});
