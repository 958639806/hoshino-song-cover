import assert from "node:assert/strict";
import { mkdtemp, realpath, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import test from "node:test";
import bridge from "./bind-song-cover.cjs";

async function fixture(t) {
  const mediaRoot = await realpath(await mkdtemp(join(tmpdir(), "cover-bridge-")));
  t.after(() => rm(mediaRoot, {recursive: true, force: true}));
  const file = join(mediaRoot, "a".repeat(24) + ".mp3");
  await writeFile(file, Buffer.from("synthetic test fixture"));
  const calls = [];
  const bot = {
    async uploadMedia(args) { calls.push(["upload", args]); return {file_info: "fake-upload"}; },
    async send(args) { calls.push(["send", args]); return {id: "fake-qq-ack"}; },
    async sendText(to, text) { calls.push(["text", to, text]); return {id: "fake-text-ack"}; },
  };
  const ctrl = new AbortController();
  let live = {bot, signal: ctrl.signal};
  const bind = bridge.createSongCoverBinding({
    mediaRoot, getAccount: id => id === "test" ? live : undefined,
    withRequestSignal: async (signal, fn, checkCurrent) => {
      signal.throwIfAborted(); checkCurrent(); return fn();
    },
  });
  const origin = {to: "qqbot:c2c:peer-example", replyToId: "sample-message",
    accountId: "test", receivedAt: Date.now()};
  return {calls, bind, origin, file, ctrl, replace() { live = {bot, signal: new AbortController().signal}; }};
}

test("voice and named MP3 are separate, passively replied after upload", async t => {
  const {bind, origin, file, calls} = await fixture(t);
  const transport = bind(origin);
  const args = {path: file, fileName: "示例歌曲.mp3"};
  const voice = await transport.prepareMedia(args, "voice");
  const mp3 = await transport.prepareMedia(args, "file");
  assert.deepEqual(calls.map(([op, x]) => [op, x.fileType, x.srvSendMsg, x.fileName]), [
    ["upload", 3, false, undefined], ["upload", 4, false, args.fileName],
  ]);
  for (const send of [voice, mp3]) assert.equal((await send(true)).id, "fake-qq-ack");
  for (const [, x] of calls.slice(2)) {
    assert.deepEqual(x.target, {scope: "c2c", targetId: "peer-example", msgId: "sample-message"});
  }
});

test("replacing a live account invalidates prepared sends", async t => {
  const {bind, origin, file, calls, replace} = await fixture(t);
  const transport = bind(origin);
  const send = await transport.prepareMedia({path: file}, "voice");
  replace();
  assert.equal(transport.current(), false);
  assert.throws(() => send(false), {code: "COVER_TRANSPORT_RETIRED"});
  assert.equal(calls.length, 1);
});

test("a group file uses the same verified group for upload and proactive delivery", async t => {
  const {bind, origin, file, calls} = await fixture(t);
  const transport = bind({...origin, to: "qqbot:group:group-example"});
  const send = await transport.prepareMedia({path: file, fileName: "示例歌曲.mp3"}, "file");
  assert.equal((await send(false)).id, "fake-qq-ack");
  assert.deepEqual(calls.map(([, args]) => args.target), [
    {scope: "group", targetId: "group-example"}, {scope: "group", targetId: "group-example"},
  ]);
});

test("invalid destinations, unsafe filenames and unverified voice formats do not send", async t => {
  const {bind, origin, file, calls} = await fixture(t);
  assert.equal(bind({...origin, to: "other:peer-example"}), undefined);
  assert.equal(bind({...origin, receivedAt: Date.now() - 49 * 3600000}), undefined);
  const transport = bind(origin);
  await assert.rejects(transport.prepareMedia({path: file, fileName: "../bad.mp3"}, "file"));
  await assert.rejects(transport.prepareMedia({path: file}, "voice", Buffer.from("MP3")));
  await assert.rejects(transport.prepareMedia({path: join(tmpdir(), "bad.mp3")}, "voice"));
  assert.equal(calls.length, 0);
});
