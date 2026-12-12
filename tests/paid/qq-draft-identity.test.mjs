import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import test from "node:test";
import { coverPrompt, markCoverChoices, prepareCover } from "../../packages/song-cover/cover-dialog.js";
import {
  bindQqCoverPrompt, captureQqCompletionRoute, previousQqCoverText, qqCoverDraftIdentity, readQqCoverUtterance,
  registerQqCoverOrigins, resolveQqCoverRequester,
} from "../../packages/song-cover/qq-completion.js";

const main = "agent:main:main";
const sender = "a".repeat(32);
const artist = "DJ冷冰冰";
const title = "雨爱";
const reader = Symbol.for("openclaw.hoshino-song-cover.qq-utterance.v1");
let sequence = 0;

function setup(t) {
  const originalReader = process[reader];
  const incomingText = new WeakMap();
  process[reader] = event => incomingText.get(event);
  t.after(() => {
    if (originalReader === undefined) delete process[reader];
    else process[reader] = originalReader;
  });
  let receive;
  registerQqCoverOrigins({ on(name, handler) {
    if (name === "message_received") receive = handler;
  } });
  return (text, {
    accountId = "draft-alias-test", senderId = sender, sessionId = "generation-1",
    ingressSession = main, sessionKey = ingressSession, to = "qqbot:c2c:" + senderId,
    timestamp = Date.now(), kind = "text", previous,
    messageId = "draft-alias-message-" + ++sequence,
  } = {}) => {
    const event = {messageId, senderId, content:text, timestamp, metadata:{originatingTo:to}};
    if (kind) incomingText.set(event, {kind, text, previous});
    receive(event, {channelId:"qqbot", accountId, sessionKey:ingressSession, conversationId:to});
    const canonicalId = "channel-user:v1:" + createHash("sha256")
      .update(JSON.stringify(["qqbot", accountId.toLowerCase(), to, messageId])).digest("hex");
    const promptContext = {sessionKey, sessionId, runId:messageId, channel:"qqbot", trigger:"user", accountId, senderId,
      siteObserveQQCoverCommit: callback => callback(canonicalId, messageId, () => true)};
    const requester = bindQqCoverPrompt({currentUserMessageId:canonicalId}, promptContext);
    assert.ok(requester);
    const resolved = resolveQqCoverRequester({...promptContext, requester:{channel:"qqbot", accountId, senderId}}, messageId);
    assert.ok(resolved);
    return {
      prompt:{...promptContext, requester},
      snapshot:{sessionKey, sessionId, runId:messageId, rawSourceId:messageId, requester:resolved},
      to,
    };
  };
}

test("a verified private session alias retains the typed catalog draft and requires fresh approval", async t => {
  const receive = setup(t);
  const requests = [];
  const api = {pluginConfig:{intentModel:"fixture/intent"}, runtime:{llm:{complete: async request => {
    const data = JSON.parse(request.messages[0].content);
    requests.push(data);
    return {text:JSON.stringify({
      decision:data.proposal.action !== "check_pending_submission" && data.utterance.text.includes("كم") ? "reject" : "accept",
    })};
  }}}};
  const originalFetch = globalThis.fetch;
  globalThis.fetch = async url => {
    const [id] = JSON.parse(url.searchParams.get("ids"));
    return Response.json({songs:[{id, name:title, artists:[{name:artist}]}]});
  };
  t.after(() => { globalThis.fetch = originalFetch; });

  const first = receive("用普通版翻唱 DJ冷冰冰的《雨爱》，第15秒开始试听52秒。");
  const prepared = await prepareCover(api, first.snapshot, {mode:"ordinary", song:title, artist, start:15, seconds:52}, "ordinary", {});
  assert.equal(prepared.kind, "order");
  assert.equal(markCoverChoices(first.snapshot, prepared, ["11001","11002"]), true);

  const direct = "agent:main:qqbot:direct:" + sender;
  const inquiry = receive("كم سعر النسخة الثانية؟", {ingressSession:direct, sessionKey:main});
  assert.match(coverPrompt(inquiry.prompt), /"songIds":\["11001","11002"\]/u);
  const refused = await prepareCover(api, inquiry.snapshot, {choice:2}, "ordinary", {});
  assert.equal(refused.kind, "unconfirmed_intent");

  const selection = receive("二番でお願いします。", {ingressSession:direct, sessionKey:main});
  const selected = await prepareCover(api, selection.snapshot, {choice:2}, "ordinary", {});
  assert.equal(selected.kind, "order");
  assert.deepEqual(selected.args, {song:"11002", start:15, seconds:52});
  assert.deepEqual(requests.at(-1).draft.songIds, ["11001","11002"]);
  assert.equal(requests.at(-1).utterance.text, "二番でお願いします。");
  const route = captureQqCompletionRoute({sessionKey:main, sessionId:selection.snapshot.sessionId,
    runId:selection.snapshot.runId, deliveryContext:{channel:"qqbot", accountId:"draft-alias-test", to:selection.to}},
  selection.snapshot);
  assert.equal(route.sessionKey, direct);
  assert.equal(route.to, selection.to);
});

test("draft identity stays separate by account, peer, QQ group, and host session generation", t => {
  const receive = setup(t);
  const key = options => qqCoverDraftIdentity(receive("继续翻唱。", options).snapshot);
  const direct = "agent:main:qqbot:c2c:" + sender;
  const original = key({});
  assert.equal(original, key({ingressSession:direct, sessionKey:main}));
  assert.notEqual(original, key({accountId:"another-account"}));
  assert.notEqual(original, key({senderId:"b".repeat(32)}));
  assert.notEqual(original, key({ingressSession:direct, sessionId:"generation-2"}));
  const group = id => key({ingressSession:"agent:main:qqbot:group:" + id, to:"qqbot:group:" + id});
  assert.notEqual(original, group("group1"));
  assert.notEqual(group("group1"), group("group2"));
  assert.equal(qqCoverDraftIdentity({sessionKey:main, requester:{channel:"qqbot", accountId:"draft-alias-test",
    senderId:sender, sourceMessageId:"unbound"}}), undefined);
});

test("adjacent typed history keeps exact QQ origin and excludes other routes, peers, voices and stale input", t => {
  const receive = setup(t);
  const text = "帮我反唱下呗";
  const link = "https://music.163.com/song?id=123";
  const accountId = "adjacent-test";
  const timestamp = Date.now() - 100;
  const direct = "agent:main:qqbot:direct:" + sender;
  const older = receive(text, {accountId, timestamp:timestamp - 90_000}).snapshot;
  receive(text, {accountId:"other-adjacent-test"});
  receive(text, {accountId, senderId:"c".repeat(32)});
  const current = receive(link, {accountId, timestamp, ingressSession:direct, sessionKey:main}).snapshot;
  assert.deepEqual(previousQqCoverText(current),
    {...current, rawSourceId:older.rawSourceId, receivedAt:timestamp - 90_000});
  assert.deepEqual(readQqCoverUtterance(previousQqCoverText(current)), {kind:"text",text});
  receive("算了", {accountId, timestamp:timestamp - 90_001});
  assert.equal(previousQqCoverText(current), undefined);

  const group = {ingressSession:"agent:main:qqbot:group:group1", to:"qqbot:group:group1"};
  receive(text, {...group, accountId});
  receive("单纯聊歌", {...group, accountId, senderId:"c".repeat(32)});
  assert.equal(previousQqCoverText(receive(link, {...group, accountId}).snapshot), undefined);
  for (const [index, options] of [{timestamp:timestamp - 90_001}, {kind:"voice"}, {kind:null}].entries()) {
    const accountId = "adjacent-excluded-" + index;
    receive(text, {accountId, timestamp, ...options});
    assert.equal(previousQqCoverText(receive(link, {accountId, timestamp}).snapshot), undefined);
  }
});

test("a previous source attested on a merged private input is readable only through its current source", t => {
  const receive = setup(t);
  const now = Date.now() - 10;
  const options = {accountId:"preceding-merged-test",timestamp:now};
  const previous = {messageId:"held-message",text:"帮我反唱下呗",timestamp:now-250};
  const latest = receive("https://music.163.com/song?id=123", {...options,previous}).snapshot;
  const adjacent = previousQqCoverText(latest);
  assert.equal(adjacent.previousOf,latest.rawSourceId);
  assert.equal(adjacent.rawSourceId,previous.messageId);
  assert.equal(adjacent.receivedAt,previous.timestamp);
  assert.deepEqual(readQqCoverUtterance(adjacent),{kind:"text",text:previous.text});
  assert.equal(readQqCoverUtterance({...latest,rawSourceId:previous.messageId}),undefined);
  const unbound = {...latest, rawSourceId:previous.messageId, runId:previous.messageId,
    requester:{channel:"qqbot",accountId:options.accountId,senderId:sender}};
  assert.equal(resolveQqCoverRequester(unbound,previous.messageId),undefined);
  assert.equal(captureQqCompletionRoute({sessionKey:main,runId:previous.messageId,sessionId:latest.sessionId,
    deliveryContext:{channel:"qqbot",accountId:options.accountId,to:"qqbot:c2c:" + sender}},unbound),null);
  const independentlyAsserted = receive("另一个 QQ 原消息", {...options,timestamp:now+1}).snapshot;
  assert.equal(previousQqCoverText(latest),undefined);
  assert.equal(readQqCoverUtterance({...adjacent,previousOf:independentlyAsserted.rawSourceId}),undefined);
});

test("the connector-attested predecessor wins over a different message with the same QQ timestamp", t => {
  const receive = setup(t);
  const timestamp = Date.now() - 10;
  const options = {accountId:"merged-equal-time",timestamp};
  receive("不用翻唱上一首。",options);
  const previous = {messageId:"held-message",text:"翻唱这首呗",timestamp};
  const latest = receive("https://music.163.com/song?id=123",{...options,previous}).snapshot;
  const adjacent = previousQqCoverText(latest);
  assert.equal(adjacent.rawSourceId,previous.messageId);
  assert.equal(adjacent.previousOf,latest.rawSourceId);
  assert.deepEqual(readQqCoverUtterance(adjacent),{kind:"text",text:previous.text});
});

test("conflicting independent copies of merged evidence are not usable as QQ history", t => {
  const receive = setup(t);
  const timestamp = Date.now() - 10;
  const previousText = "翻唱这首";
  const previousTime = timestamp - 250;
  for (const [name, text, receivedAt] of [
    ["text","先别翻唱",previousTime],
    ["timestamp",previousText,previousTime-1],
  ]) {
    const accountId = "merged-history-conflict-" + name;
    const previous = {messageId:"held-message-" + name,text:previousText,timestamp:previousTime};
    receive(text,{accountId,timestamp:receivedAt,messageId:previous.messageId});
    const latest = receive("https://music.163.com/song?id=123",{accountId,timestamp,previous}).snapshot;
    assert.equal(previousQqCoverText(latest),undefined,name);
    assert.equal(readQqCoverUtterance({...latest, rawSourceId:previous.messageId,
      previousOf:latest.rawSourceId}),undefined,name);
  }
});
