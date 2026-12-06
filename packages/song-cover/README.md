# 普通翻唱运行环境

插件使用 Linux 主机上的 Python 3.11+ 和 CPU 调音。默认虚拟环境位置为 `~/.local/share/hoshino-cover/venv`，也可把 `HOSHINO_COVER_PYTHON` 设置为 Python 解释器的绝对路径。环境变量需传入 OpenClaw 网关进程，后台子进程会继承。

```sh
python3 -m venv "$HOME/.local/share/hoshino-cover/venv"
"$HOME/.local/share/hoshino-cover/venv/bin/python" -m pip install -r requirements.txt
```

| 设置 | 用途 |
| --- | --- |
| `FISH_API_KEY`、`HOSHINO_FISH_MODEL` | 当前 Fish 账户的 API 凭据和可调用的 TTS 模型名称。每个缺少缓存的念词会调用 `https://api.fish.audio/v1/tts`，按账户套餐计费。 |
| `HOSHINO_DEFAULT_VOICE_ID` | 可选，设置有权使用的 32 位 Fish 模型 ID。未配置时点歌人需明确给出音色。 |
| `HOSHINO_VOICE_CATALOG` | 可选，指向音色目录 JSON。结构为 `{"voices":[{"id":"<32位模型ID>","title":"我的音色","nicknames":["别名"]}]}`。 |
| `HOSHINO_SEPARATOR_URL`、`HOSHINO_SEPARATOR_MODEL` | 可信的 Gradio 分轨服务 HTTPS 根地址及该服务支持的模型名。兼容端点 `/separate_auto` 接受音频、模型名、`CPU only`，前两个结果依次为人声、伴奏 WAV 的文件对象，支持 `/gradio_api/file=` 下载。原始音频会发给该服务。 |
| `HOSHINO_SONG_SOURCE_URL`、`HOSHINO_SONG_SOURCE_TOKEN` | 网易云按 ID 取完整录音时，指定自有授权来源的 HTTPS 接口及可选 bearer 令牌。未配置该来源时，可以使用自己上传的音频和带时间戳的 LRC。 |
| `HOSHINO_FREEVC_URL` | 仅选用替代的 FreeVC 路线时使用。需要兼容 `/api/predict` 的服务，以及 `~/.local/share/hoshino-cover/voice.wav` 中的授权参考声音。 |

网易云来源通过 `POST` 接收 `id`、`quality=standard`、`use=download`、`relay=1` 查询参数。成功时返回 JSON，`provider` 为 `netease`、`trial` 为 `false`，并给出 `format`（`mp3` 或 `flac`）、正整数 `bytes` 和官方 CDN 的 `url`。可选 `relayUrl` 必须和配置的 HTTPS 接口同源。源码只向配置的接口发送令牌。已缓存录音按大小和 SHA-256 核对。

## CPU 对齐模型

按要唱的语言准备模型，根目录为 `~/.local/share/hoshino-cover/models/`。权重由各模型仓库提供，插件包只含代码。

| 子目录 | 上游仓库 | 文件 |
| --- | --- | --- |
| `ja-phones/` | `air-air/japanese-hubert-base-phoneme-ctc-v4-ONNX` | 将 `onnx/model_q4.onnx` 放成 `model_q4.onnx`，同目录放根下的 `vocab.json`。 |
| `zh-syllables/` | `onnx-community/wav2vec2-large-xlsr-53-chinese-zh-cn-ONNX` | 将 `onnx/model_q4.onnx` 放成 `model_q4.onnx`，同目录放根下的 `vocab.json`。 |
| `zh-whisper-base/` | `Systran/faster-whisper-base` | CTranslate2 模型目录，包括 `config.json`、`model.bin`、`tokenizer.json` 和 `vocabulary.txt`。 |
| `zh-sensevoice/` | `csukuangfj/sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17` | `model.int8.onnx` 和 `tokens.txt`，用于普通话的额外盲听验证。 |

日语还使用 `pyopenjtalk` 的 Open JTalk 词典。请按该依赖的说明安装词典或在首次使用时允许下载。默认模型准入门槛是 Linux `MemAvailable` 至少 2560 MiB。每台主机同时只加载一项普通翻唱调音任务。

## 从命令行验证

```sh
sh scripts/song-cover --help
sh scripts/song-cover \
  --audio "$HOME/.openclaw/media/inbound/my-song.wav" \
  --lyrics "$HOME/.openclaw/media/inbound/my-song.lrc" --full
```

附件位于当前 OpenClaw 账号的 `media/inbound/` 下。首次生产完整演唱需完成以上依赖和声音配置。渲染工作数据和成品缓存保存在 `~/.local/share/hoshino-cover/`。通过 QQ 使用时，还需宿主提供可信消息绑定、队列权限以及能区分原生语音与文件的媒体适配器，详见仓库安装说明。
