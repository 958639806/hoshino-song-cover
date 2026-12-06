# QQ 语音与 MP3 附件

这份适配层由运行 QQ 账号的连接器接入。它使用同一个已登录的机器人客户端，分别上传原生语音和带歌名的 MP3，上传完成后由翻唱插件获取对应的发送权。每条发送结果独立返回 QQ 消息 ID。

连接器维护者可以将下面的方法加入现有的 `outbound` 对象。`getAccount` 和 `withRequestSignal` 需要对接所用连接器的真实实现。

```js
const { createSongCoverBinding } = require("./bind-song-cover.cjs");
const bindSongCoverDelivery = createSongCoverBinding({
  getAccount,         // 返回这个账号的 { bot, signal }
  withRequestSignal,  // (signal, send, checkCurrent) => Promise<QQ 回执>
});
// 导出到连接器的 outbound 对象：
// { ...existingOutboundMethods, bindSongCoverDelivery }
```

- `getAccount(accountId)` 返回的 `bot` 提供 `sendText(target, text)`、`uploadMedia(options)`、`send(options)`。`signal` 必须对应本次账号连接的实际生命周期。停用账号时中止它，重连时更换它。
- `withRequestSignal` 将 `AbortSignal` 传递到连接器的 HTTP 请求，在发送前调用 `checkCurrent()`。请求结果保留 QQ 返回的消息 ID，错误保留状态与原始错误类型，便于区分明确拒收和未知送达。
- `mediaRoot` 默认为 `~/.openclaw/media/outbound/song-cover`。可提供一个绝对路径，使两个插件与连接器使用同一出站目录。
- `bindSongCoverDelivery(origin)` 的 `origin` 来自宿主核验过的 QQ 收件记录。连接器必须通过当前账号实例导出该能力，插件将其用于原会话的进度通知和后台回传。

本机回归可运行 `node --test qq-adapter/bind-song-cover.test.mjs`。该用例使用合成音频及模拟传输。上线后可用各自的机器人账号点歌，分别检查语音、具名 MP3 及其两条 QQ 回执。
