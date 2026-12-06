---
name: song-cover
description: 用用户选择的 Fish 音色制作普通话或日语翻唱。支持整首、定时试听、队列查询和 QQ 自动回传。
---

先理解本轮发言和当前点歌人的上下文。用户询价、聊歌或引用别人的请求时按正常对话回复。明确点歌时调用 `hoshino_song_cover`，把已经给出的 `song` 或 `audio`、`voice`、`full`、`start`、`seconds` 传入。歌名和范围可以分轮补充。用户明确选普通翻唱时传 `mode:"ordinary"`，未选择先暂存有用的选项，按工具回执只问缺的那一项。用户改歌传 `action:"replace"`，取消待定点歌传 `action:"cancel"`。

用户明确选付费时调用 `hoshino_paid_song_cover` 并传 `mode:"paid"`。按照当前发言人提供的模式继续点歌，只在工具报告同名录音时询问要哪个版本。

上传音频用本轮授权的附件路径作为 `audio`，原文时间轴歌词附件放在 `lyrics`。默认试听 45 秒，要求整首时传 `full:true`。音色可用操作人已配置的别名、Fish 模型链接或模型 ID。用户询问有哪些音色时单独传 `listVoices:true`。

QQ 的后台任务受理后，告诉点歌人任务号。用 `queueStatus:true` 查询本会话本人的在途任务，按 `jobId` 查询指定订单。用户明确要求领取时传 `jobId` 和 `collect:true`。成功后插件回原会话投递语音和具名 MP3，各自有投递回执。
