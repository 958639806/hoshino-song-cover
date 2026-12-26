import assert from "node:assert/strict";
import {createHash} from "node:crypto";
import test from "node:test";
import {
  bindQqCoverPrompt, registerQqCoverOrigins, rememberQqCoverReceipt,
  resolveQqCoverRequester, sweepQqCoverProofs,
} from "../../packages/song-cover/qq-completion.js";

const hooks = {};
registerQqCoverOrigins({on(name, handler) { hooks[name] = handler; }});
const accountId = "fixture";
const senderId = "a".repeat(32);
const group = "b".repeat(32);
const bridge = process[Symbol.for("openclaw.hoshino-song-cover.qq-source-turns.v2")];
const prompts = process[Symbol.for("openclaw.hoshino-song-cover.qq-group-prompt-receipts.v1")];

function turn(id, {direct = false, deferred = false, runId = "run-" + id} = {}) {
  const to = direct ? "qqbot:c2c:" + senderId : "qqbot:group:" + group;
  const sessionKey = direct ? "agent:main:main" : "agent:main:qqbot:group:" + group;
  const sessionId = "session-" + id;
  const receivedAt = Date.now();
  const requester = {channel:"qqbot", senderId, accountId, trigger:"user"};
  const ctx = {channel:"qqbot", channelId:"qqbot", sessionKey, sessionId, senderId, accountId, runId, requester};
  hooks.message_received({messageId:id, senderId, timestamp:receivedAt, content:"test", metadata:{originatingTo:to}},
    {...ctx, conversationId:to});
  const canonical = "channel-user:v1:" + createHash("sha256")
    .update(JSON.stringify(["qqbot", accountId, to, id])).digest("hex");
  let checks = 0, allowed = true, commit;
  // Only this callback would retain the mock transcript after this run ends.
  const transcript = new Array(256).fill(id);
  const check = () => { checks++; return allowed && transcript[0] === id; };
  bindQqCoverPrompt({}, {...ctx, siteObserveQQCoverCommit(cb) { commit = () => cb(canonical, id, check); }});
  if (!deferred) commit();
  return {
    ctx, commit, check, checks:() => checks, withdraw:() => { allowed = false; },
    proof:() => bridge.runs.get(JSON.stringify([sessionKey, runId])),
    resolve:(run = runId) => resolveQqCoverRequester(ctx,run),
    acknowledge() {
      const route = {accountId, senderId, sessionKey, receivedAt, to, replyToId:id, sourceMessageId:id, runId};
      const text = "请告诉我歌名。";
      rememberQqCoverReceipt(route, {kind:"missing",text,pendingFields:true});
      hooks.message_sent({success:true, content:text, to, messageId:"answer-" + id}, ctx);
      return prompts.get(JSON.stringify([accountId, "answer-" + id]));
    },
  };
}

test("a completed turn releases its context but still accepts the exact delayed QQ acknowledgement", () => {
  const a = turn("ok");
  assert.equal(a.resolve().sourceMessageId, "ok");
  const proof = a.proof();
  assert.equal(proof.current, a.check);
  hooks.agent_end({success:true}, a.ctx);
  assert.notEqual(proof.current, a.check);
  const count = a.checks();
  assert.equal(a.resolve(), undefined);
  assert.equal(a.acknowledge().sourceId, "ok");
  hooks.agent_end({success:false}, a.ctx);
  assert.equal(a.checks(), count);
  assert.equal(proof.receiptable, true);
});

test("a failed, withdrawn or throwing proof can never receive delayed authorization", () => {
  for (const reason of ["failure","withdrawn","throw"]) {
    const t = turn(reason);
    if (reason === "withdrawn") t.withdraw();
    if (reason === "throw") t.proof().current = () => { throw new Error("recorder gone"); };
    hooks.agent_end({success:reason !== "failure"}, t.ctx);
    assert.equal(t.acknowledge(), undefined);
    assert.equal(t.proof().receiptable, false);
    assert.equal(t.resolve(), undefined);
  }
});

test("only the matching turn can invalidate personal-session aliases", () => {
  const t = turn("direct", {direct:true});
  hooks.agent_end({success:true, runId:"different"}, t.ctx);
  hooks.agent_end({success:true}, {...t.ctx,sessionId:"different"});
  hooks.run_stopped({runIds:[t.ctx.runId],sessions:[{sessionKey:"different"}]}, {});
  assert.equal(t.resolve("direct").sourceMessageId, "direct");
  assert.equal(t.resolve().sourceMessageId, "direct");
  hooks.run_stopped({runIds:[t.ctx.runId],sessions:[t.ctx]}, {});
  assert.equal(t.resolve("direct"), undefined);
  assert.equal(t.resolve(), undefined);
  assert.notEqual(t.proof().current, t.check);
});

test("a delayed commit after cancellation cannot recreate a binding", () => {
  const t = turn("late", {deferred:true});
  hooks.run_stopped({runIds:[t.ctx.runId]}, {sessionKey:t.ctx.sessionKey});
  t.commit();
  assert.equal(t.proof(), undefined);
  assert.equal(t.resolve(), undefined);
  assert.equal(t.checks(), 0);
});

test("conflicting direct message evidence revokes both aliases and does not retain either history", () => {
  const first = turn("original", {direct:true});
  const other = turn("disputed", {direct:true,runId:first.ctx.runId});
  assert.equal(first.resolve("original"), undefined);
  assert.equal(first.resolve(), undefined);
  assert.equal(other.resolve("disputed"), undefined);
  assert.equal(first.proof(), null);
});

test("recovery sweep drops an abandoned callback as soon as its source expires", t => {
  const a = turn("abandoned", {direct:true});
  const at = Date.now();
  t.mock.method(Date, "now", () => at + 60 * 60_000 + 1);
  sweepQqCoverProofs();
  assert.notEqual(a.proof().current, a.check);
  assert.equal(a.checks(), 0);
  assert.equal(a.resolve("abandoned"), undefined);
  assert.equal(a.resolve(), undefined);
});
