/**
 * Local QQ tool fixture. The real plugin and every one of its
 * hooks run unmodified. Only host, catalog and worker boundaries are mocked.
 */
import assert from "node:assert/strict";
import child from "node:child_process";
import net from "node:net";
import tls from "node:tls";
import dgram from "node:dgram";
import {registerHooks, syncBuiltinESMExports} from "node:module";
import {EventEmitter} from "node:events";
import {PassThrough, Writable} from "node:stream";
import {createHash} from "node:crypto";
import {fileURLToPath} from "node:url";
import {readFileSync} from "node:fs";
import {basename} from "node:path";

const rejectExternal = () => { counts.external++; throw new Error("Unmocked network or subprocess not allowed in this fixture") };
net.Socket.prototype.connect = net.connect = net.createConnection = tls.connect = dgram.createSocket = rejectExternal;
for (const k of ["spawn","spawnSync","exec","execSync","fork","execFile","execFileSync"]) child[k]=rejectExternal;
globalThis.fetch = rejectExternal;
syncBuiltinESMExports();
registerHooks({resolve(specifier, context, next) {
  if (specifier !== "openclaw/plugin-sdk/plugin-entry") return next(specifier,context);
  const sdk="export const definePluginEntry=entry=>entry, buildJsonPluginConfigSchema=schema=>({jsonSchema:schema})";
  return {url:"data:text/javascript,"+encodeURIComponent(sdk),shortCircuit:true};
}});

process.env.HOSHINO_VOICE_CATALOG=fileURLToPath(new URL("./main-voices.json",import.meta.url));
const voices=JSON.parse(readFileSync(process.env.HOSHINO_VOICE_CATALOG,"utf8")).voices;
const pluginRoot=new URL("../../../packages/song-cover/", import.meta.url);
export const plugin=(await import(new URL("index.js",pluginRoot))).default;
export const lime=voices[0].id, actor="a".repeat(32), peer="b".repeat(32);
export const id="81001", alt="81002", other="73001", unavailable="99999";
export const shore={id,title:"蓝沙滩",artist:"潮汐乐队"}, version={id:alt,title:"蓝沙滩",artist:"示例乙"};
export const boat={id:other,title:"纸船",artist:"示例甲"};
export const limeMessage="请用青柠翻唱《蓝沙滩》。网易云歌曲 ID 81001，试听 45 秒。";
export const limeArgs={song:id,songSource:"id",voice:"青柠",seconds:45};
export const ordinary={song:"蓝沙滩",seconds:45};
export const jobId="d5".repeat(12);
const sourceKey=Symbol.for("openclaw.hoshino-song-cover.qq-utterance.v1");
const guardKey=Symbol.for("openclaw.qqGroupOwnerGuard");
const hash=s=>createHash("sha256").update(s).digest("hex");
const catalog=new Map([shore,version,boat].map(x=>[x.id,x]));
const sent={state:"succeeded",jobId,sha256:"c".repeat(64),fileName:"蓝沙滩.mp3",deliveryParts:{voice:"sent",file:"sent"},range:{seconds:45,full:false}};
export const counts={llm:0,external:0,metadata:0,operations:{}};
let sequence=0;
const nextId=prefix=>prefix+ ++sequence;
export function harness(t,{guard=true,config={},withLlm=true,worker,search=[shore],metadataRows=[],shortLinks={}}={}) {
  const commands=[],errors=[],sources=new WeakMap(),contexts=[];
  const startingCalls=counts.llm;
  const tracks=new Map(catalog);for(const row of metadataRows)tracks.set(row.id,row);
  const hooks={},accountId=nextId("fixture-");
  const savedGuard=globalThis[guardKey], savedSource=process[sourceKey];
  const schedule=globalThis.setTimeout;
  t.mock.method(globalThis,"setTimeout",(fn,delay,...args)=>schedule(fn,delay===1200 ? 0 : delay,...args));
  globalThis[guardKey]={active:guard,registerReadContext(s){contexts.push(s)},registerGeneratedAsset(){return true}};
  process[sourceKey]=event=>sources.get(event);
  globalThis.fetch=async arg=>{
    try {
      counts.metadata++;
      const url=new URL(arg);
      if (url.origin==="https://163cn.tv" && (url.pathname==="/short" || Object.hasOwn(shortLinks,url.pathname))) {
        return new Response(null,{status:302,headers:{location:"https://music.163.com/song?id="+(shortLinks[url.pathname]??id)}});
      }
      assert.equal(url.origin,"https://music.163.com");
      assert.equal(url.pathname,"/api/song/detail/");
      const [num]=JSON.parse(url.searchParams.get("ids"));
      if (String(num)===unavailable) return new Response(null,{status:503});
      const row=tracks.get(String(num));
      assert.ok(row,"unexpected metadata ID");
      return Response.json({songs:[{id:num,name:row.title,artists:[{name:row.artist}],alias:[],album:{name:row.title}}]});
    } catch (e) {errors.push(e);throw e}
  };
  function reply(op,payload) {
    switch(op) {
      case "voice-identity": {
        const voice=voices.find(v=>[v.title,v.alias,v.id,...v.nicknames].includes(payload.voice));
        return voice ? {id:voice.id,names:[voice.title,voice.alias,...voice.nicknames]} : {};
      }
      case "lookup-song":return {matches:search};
      case "submit":return {state:"queued",jobId,deliveryRouteBound:false};
      case "status":return {...sent,jobId:payload.jobId};
      case "list-voices":return {voices:voices.map(v=>({id:v.id,name:v.title})),defaultId:voices[1].id};
      case "queue-status":return {jobs:[]};
      default:throw new Error("Unexpected worker operation: "+op);
    }
  }
  child.spawn=(_exe,argv)=>{
    assert.equal(basename(argv[0]),"cover_job.py");
    const proc=new EventEmitter();
    proc.stdout=new PassThrough();
    proc.stdin=new Writable({write(data,_,done) {
      const operation=argv.at(-1),payload=JSON.parse(data);
      counts.operations[operation]=(counts.operations[operation]??0)+1;
      commands.push({operation,payload});
      done();
      queueMicrotask(async()=>{
        try {
          const obj=await worker?.(operation,payload) ?? reply(operation,payload);
          proc.stdout.end(JSON.stringify(obj));
          proc.emit("close",obj.error&&!obj.jobId?1:0);
        } catch(e) {errors.push(e);proc.emit("error",e)}
      });
    }});
    return proc;
  };
  syncBuiltinESMExports();
  t.after(()=>{
    if(savedSource===undefined)delete process[sourceKey];else process[sourceKey]=savedSource;
    if(savedGuard===undefined)delete globalThis[guardKey];else globalThis[guardKey]=savedGuard;
    globalThis.fetch=rejectExternal;child.spawn=rejectExternal;syncBuiltinESMExports();
    assert.equal(counts.llm,startingCalls,"Unexpected independent model invocation");
    if(errors.length)throw new AggregateError(errors,"External fixture failed: "+errors[0]);
  });
  const api={
    on(k,cb){hooks[k]=cb},registerTool(factory){this.factory=factory},registerService(){},
    rootDir:fileURLToPath(pluginRoot),
    config:{plugins:{entries:{[plugin.id]:{enabled:true,config},"hoshino-music-review":{enabled:true}}}},
    pluginConfig:config,
    runtime:{channel:{outbound:{loadAdapter:async()=>null}},
      ...(withLlm?{llm:{complete:async ()=>{counts.llm++;throw new Error("Independent review forbidden")}}}:{})},
  };
  plugin.register(api);
  function receive(text,{sender=actor,group="offline-lab",source={kind:"text",text},message=nextId("message-"),
    metadata={},timestamp=Date.now(),owner=false}={}) {
    const to=group?"qqbot:group:"+group:"qqbot:c2c:"+sender;
    const sessionKey=group?"agent:main:qqbot:group:"+group:"agent:main:main";
    const origin={accountId,sessionKey,channelId:"qqbot",conversationId:to};
    const event={messageId:message,senderId:sender,content:text,timestamp,metadata:{originatingTo:to,...metadata},media:[]};
    if (source)sources.set(event,source);
    hooks.message_received(event,origin);
    const runId=nextId("turn-"),ctx={accountId,sessionKey,runId,channel:"qqbot",senderId:sender,trigger:"user"};
    const canonical="channel-user:v1:"+hash(JSON.stringify(["qqbot",accountId,to,message]));
    const prompt=hooks.before_prompt_build({currentUserMessageId:canonical},ctx);
    const requester={channel:"qqbot",accountId,senderId:sender,sourceMessageId:message,senderIsOwner:owner,trigger:"user"};
    const toolContext={agentId:"main",sessionKey,runId,requesterSenderId:sender,agentAccountId:accountId,
      deliveryContext:{channel:"qqbot",accountId,to}};
    function bind(params,{as={},context={},runtime={},callId=nextId("call-")}={}) {
      const pre=hooks.before_tool_call({toolName:"hoshino_song_cover",toolCallId:callId,params},
        {...ctx,requester:{...requester,...as},...context});
      const tool=api.factory({...toolContext,...runtime});
      return {pre,tool,run:(args=params,signal)=>tool.execute(callId,args,signal)};
    }
    async function call(params,options) {
      const {pre,run}=bind(params,options);
      if(pre?.block)return {details:{state:"host_blocked"},content:[{type:"text",text:pre.blockReason}]};
      return await run(params,options?.signal);
    }
    function ack(messageId,content) {hooks.message_sent({to,success:true,messageId,content},{...origin,runId,requester})}
    return {message,runId,sessionKey,sender,to,prompt,call,bind,ack};
  }
  const submits=()=>commands.filter(x=>x.operation==="submit").map(x=>x.payload);
  const collects=()=>commands.filter(x=>x.operation==="status"&&x.payload.collect).map(x=>x.payload);
  return {api,accountId,receive,commands,contexts,submits,collects};
}
