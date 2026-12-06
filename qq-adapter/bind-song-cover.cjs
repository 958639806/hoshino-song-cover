const fs = require("node:fs/promises");
const os = require("node:os");
const path = require("node:path");

const maxDeliveryAge = 48 * 60 * 60 * 1000;
const validId = value => typeof value === "string" && /^[^\s\x00-\x1f\x7f]{1,1024}$/u.test(value);

/**
 * Build an outbound capability for a QQ connector with live account clients.
 * getAccount(accountId) returns { bot, signal }; stop or replace the signal on
 * each account restart. withRequestSignal applies cancellation to the client's
 * real network calls and rechecks checkCurrent before each visible send.
 */
function createSongCoverBinding({ getAccount, withRequestSignal, mediaRoot }) {
  if (typeof getAccount !== "function" || typeof withRequestSignal !== "function") {
    throw new TypeError("Expected the connector's live account accessor and scoped request runner");
  }
  const root = mediaRoot ?? path.join(os.homedir(), ".openclaw", "media", "outbound", "song-cover");
  if (!path.isAbsolute(root)) throw new TypeError("Expected an absolute outbound media directory");

  return function bindSongCoverDelivery(origin) {
    const { accountId, to, replyToId, receivedAt } = origin ?? {};
    if (!validId(accountId) || !validId(replyToId) || typeof to !== "string" ||
        !/^qqbot:(?:c2c|group):[a-zA-Z0-9_-]{6,80}$/u.test(to) ||
        !Number.isSafeInteger(receivedAt) || receivedAt <= 0 || receivedAt > Date.now()) return;
    const { bot, signal } = getAccount(accountId) ?? {};
    if (!bot || !signal || typeof signal.addEventListener !== "function") return;
    const current = () => {
      const live = getAccount(accountId);
      return !signal.aborted && live?.bot === bot && live.signal === signal &&
        Date.now() - receivedAt < maxDeliveryAge;
    };
    if (!current()) return;
    const [, scope, targetId] = to.split(":");
    const target = reply => reply ? {scope, targetId, msgId: replyToId} : {scope, targetId};
    const checkCurrent = () => {
      if (!current()) throw Object.assign(new Error("QQ account binding expired"), {
        code: "COVER_TRANSPORT_RETIRED", sendState: "not-sent",
      });
    };
    const request = fn => {
      checkCurrent();
      return withRequestSignal(AbortSignal.any([signal, AbortSignal.timeout(30_000)]), fn, checkCurrent);
    };
    return Object.freeze({
      current,
      sendText(text, reply) {
        return request(() => bot.sendText(target(reply), text));
      },
      async prepareMedia(artifact, part, silk) {
        checkCurrent();
        if (part !== "voice" && part !== "file") throw new TypeError("Invalid media part");
        const filename = artifact?.path;
        if (typeof filename !== "string" || path.dirname(filename) !== root ||
            !/^[a-f0-9]{24}\.mp3$/u.test(path.basename(filename)) ||
            await fs.realpath(filename) !== filename || !(await fs.stat(filename)).isFile()) {
          throw new TypeError("Invalid outbound MP3");
        }
        if (part === "file" && (typeof artifact.fileName !== "string" ||
            !/^[^\\/:*?"<>|\x00-\x1f\x7f]+\.mp3$/iu.test(artifact.fileName))) {
          throw new TypeError("Invalid MP3 attachment name");
        }
        if (silk != null && (part !== "voice" || !Buffer.isBuffer(silk) ||
            silk.subarray(silk[0] === 2 ? 1 : 0).toString("ascii", 0, 9) !== "#!SILK_V3")) {
          throw new TypeError("Invalid voice data");
        }
        const media = silk ? {buffer: silk, fileName: "cover.silk"} : {localPath: filename};
        if (part === "file") media.fileName = artifact.fileName;
        const upload = await request(() => bot.uploadMedia({
          target: target(false), srvSendMsg: false, fileType: part === "voice" ? 3 : 4, ...media,
        }));
        if (typeof upload?.file_info !== "string" || !upload.file_info) throw new Error("Missing QQ upload receipt");
        // The plugin claims this part in its durable outbox before invoking send.
        return reply => request(() => bot.send({
          target: target(reply), msgType: 7, content: " ", media: {file_info: upload.file_info},
        }));
      },
    });
  };
}

module.exports = { createSongCoverBinding };
