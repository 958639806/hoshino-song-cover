# 普通翻唱运行环境

插件使用 Linux 主机上的 Python 3.11+ 和 CPU 调音。默认虚拟环境位置为 `~/.local/share/hoshino-cover/venv`，也可把 `HOSHINO_COVER_PYTHON` 设置为 Python 解释器的绝对路径。环境变量需传入 OpenClaw 网关进程，后台子进程会继承。

```sh
python3 -m venv "$HOME/.local/share/hoshino-cover/venv"
"$HOME/.local/share/hoshino-cover/venv/bin/python" -m pip install -r requirements.txt
```

| 设置 | 用途 |
| --- | --- |
| `HOSHINO_COVER_POLISH` | 默认开启普通翻唱的人声优化。设置为 `off` 可恢复旧版混音流程，沿用原版缓存。 |
| `FISH_API_KEY` | 有权使用所选音色的 Fish API 凭据。生成新念词固定使用 `s3-pro-free`，忽略旧配置 `HOSHINO_FISH_MODEL`。命中缓存不请求 Fish。 |
| `HOSHINO_DEFAULT_VOICE_ID` | 可选，设置有权使用的 32 位 Fish 模型 ID。未配置时点歌人需明确给出音色。 |
| `HOSHINO_DEFAULT_VOICE_NAME` | 可选，填写默认音色的完整显示名。模型自行补入该名称而点歌人没提及它时，插件会忽略多余字段。实际默认音色仍由 `HOSHINO_DEFAULT_VOICE_ID` 决定。 |
| `HOSHINO_QQ_BOT_NAME` | 可选，填写机器人在 QQ 的显示名。只称呼机器人并附上单曲链接时，按分享处理。 |
| `HOSHINO_VOICE_CATALOG` | 可选，指向音色目录 JSON。结构为 `{"voices":[{"id":"<32位模型ID>","title":"我的音色","nicknames":["别名"]}]}`。 |
| `HOSHINO_SEPARATOR_URL`、`HOSHINO_SEPARATOR_MODEL` | 可信的 Gradio 分轨服务 HTTPS 根地址及该服务支持的模型名。兼容端点 `/separate_auto` 接受音频、模型名、`CPU only`，前两个结果依次为人声、伴奏 WAV 的文件对象，支持 `/gradio_api/file=` 下载。原始音频会发给该服务。 |
| `HOSHINO_SONG_SOURCE_URL`、`HOSHINO_SONG_SOURCE_TOKEN` | 网易云按歌曲 ID 取完整原曲时，指定有下载授权的 HTTPS 接口及可选 bearer 令牌。歌名搜索或链接解析得到的网易云歌曲 ID 会传给该接口。 |
| `HOSHINO_FREEVC_URL` | 仅选用替代的 FreeVC 路线时使用。需要兼容 `/api/predict` 的服务，以及 `~/.local/share/hoshino-cover/voice.wav` 中的授权参考声音。 |

网易云来源通过 `POST` 接收 `id`、`quality=standard`、`use=download`、`relay=1` 查询参数。成功时返回 JSON，`provider` 为 `netease`、`trial` 为 `false`，并给出 `format`（`mp3` 或 `flac`）、正整数 `bytes` 和官方 CDN 的 `url`。可选 `relayUrl` 必须和配置的 HTTPS 接口同源。源码只向配置的接口发送令牌。已缓存的原曲按大小和 SHA-256 核对。

## 免费念词与限流

额度与限制以 [Fish 官方说明](https://docs.fish.audio/developer-guide/models-pricing/pricing-and-rate-limits)和账号状态为准。插件在请求 `https://api.fish.audio/v1/tts` 时显式发送 `model: s3-pro-free`。凭据错误、免费模型拒绝、限流和重定向都不会导致自动改用收费型号。点歌由本轮聊天主模型决定。歌曲来源、分轨等环节有各自的费用和权限要求。

## 速度与缓存

普通版在等待本句 Fish 念词时，最多提前分析下一句的本地原唱。不会提前合成下一句或并发提交念词。每次调音仍按这次演唱的音高、咬字和停顿复核，边界移动后会重新分析。

- 同一录音、歌词时间轴、读音和识别环境下，换音色或从断点继续时可以复用原唱的切句位置。切句记录只含位置和校验摘要，位于对应分轨目录。
- 已有整曲分轨时仍优先从整曲裁切。新版另会在 `cache/stem-ranges/` 记住每份录音最近 32 个直接分轨的试听范围。只有一对轨道完整覆盖所需前后文且校验一致时才可复用。不会把零散试听拼成整曲。
- 首次分轨仍需要等待云端处理。两条音轨可同时下载，确认两条都有效后才交给调音。缓存记录缺失或损坏时会重新计算，不需要手动清库。

### 中断后的断点

后台在处理同一份任务素材时，逐句检查已保存的断点。1.4.3 可以读取由公开版 1.4.1 和 1.4.2 写入的兼容断点。断点读取、调音和渲染三个模块必须来自同一受支持的版本。录音、分轨、语言、读音、音色、选段、调性、相关代码和模型环境都要通过校验。已有念词被替换、断点损坏或输入不匹配时，会重新处理相应内容。请保留整个工作目录，避免只复制单个数据库。

断点用于复用已经完成的调音。升级不会自动重提失败订单。新制作可能需要请求尚未缓存的念词。已完成的订单仍可通过原会话领取。

## 自动选调

普通版会用本次歌词的常规 Fish 念词估计常用音区。能用原调或整八度时，伴奏保持原样。其他调高需要支持 `rubberband` 滤镜的 FFmpeg，插件会先检查 `imageio-ffmpeg` 使用的程序，再尝试 Linux 上的 `/usr/bin/ffmpeg`。两者均不支持时，仍可用原调或整八度。

成品库清单的 `settings.autoKey.vocalSemitones` 和 `settings.autoKey.backingSemitones` 分别表示人声与伴奏相对原曲移动的半音数。例如人声为 `-12`、伴奏为 `0` 时，主唱低一个八度，伴奏保留原调。

## 自动人声优化

普通 Fish 逐句翻唱默认使用这一步，试听和整曲都适用。继续使用原来的点歌方式和音色配置。手工乐谱预设、FreeVC 和旧任务领取保持原来的处理方式。

1. 先完成自动选调、逐句调音、逐字响度和伴奏配平。后台在独立进程中读取本次的人声与同步参考，原唱只用于分析。保留原始轨道采样数，伴奏按原参数参与最后一次混音。
2. 修正短暂的异常音高、拖长的辅音和收尾，保护稳定长音与有参考支持的滑音。只使用本单缓存里内容摘要与音色匹配的念词。普通话同音字头复用还需通过短波形和音节检查。日语使用声学处理，不套用普通话音节。
3. 普通话柔化后，逐一复查原先能与参考人声匹配的音节。若有位置丢失、偏移过多或置信度明显下降，先恢复对应字附近的人声。如果局部恢复后同一处仍不可靠，就连同识别该字用到的前后文一起保护。新出现的问题仍只恢复字附近。最多检查三次，最终仍有风险才撤回这一段的柔化。整个过程只恢复本单已调好的人声，匹配点仅是声学证据。
4. 对于有可靠读音与参考音高的日语片段，修音后复查字音和跳音，保护跨段的持续音。局部恢复仍未达到要求时，会保留该段原先的调音结果。
5. 混音后由原流程检查时长和真峰值。QQ 语音和具名 MP3 由同一份成品交付。用任务号查询进度时，优化阶段显示正在处理的段数。

### 长尾音和混排歌词

普通话短句仍会先尝试原有的时间校正。对于其他普通话和日语句子，如果末音被明显拖晚，插件会检查念词中是否有可持续发声的元音，并把字头、持续发声和收尾分开处理。普通话鼻音收尾只有在原有定位和听辨证据充分时才会调整，鼻音本身保留原速。

部分短句拉长后，渲染器报告的时长可能大于实际输出。检测到采样数在输入长度的三倍处截断时，插件会预留额外工作空间重新合成，裁掉工作区后再核实长度、发声连续性和音高。普通话元音的音高变化较快时，还可在同一段发声内比较相邻周期，分散延长波形相似的部分。

补救沿用原来的念词、句子起止时间和对齐标准。普通话新候选要求独立听辨的音节完整匹配，日语使用两种速度复核音素。原来可靠的对齐点必须保留。没有合格候选时，已有可用版本会保留，无法生成完整音频时会返回具体错误。普通话整句平均时间偏差上限仍为 100 毫秒。

支持普通话、日语及其中部分数字和字母读法。发现无法对齐的文字时，插件会在选调和请求念词前指出所在句子的时间和字符位置。请在 LRC 中为这处文字写出实际读音，普通话用汉字，日语用假名。缩写能被解析也可能因发音或定位不够清晰而未通过复核。

### 人声优化依赖和缓存

升级请按本页开头的命令补齐 `requirements.txt` 中的 SciPy。普通话使用已有的 `zh-syllables` 权重，无需新账号。缺少相应依赖时保留旧版导出流程。优化子进程复用现有的调音任务名额，在启动前释放上一阶段的模型并检查可用内存。长录音按约 45 秒分段处理，两侧留出分析余量，拼接时短暂交叉淡化。首次处理增加 CPU 时间，实际用时取决于录音和主机。

成品库中，`settings.polish` 记录优化版本与分段结果。每段的 `matches` 包含触发保护的位置数 `protected`、复核次数 `checks`、扩展保护的识别窗口数 `context_windows` 和是否整段放弃额外柔化 `rejected`。只有在存在可复核音节时才记录复核次数。未改变的识别窗口可以复用本轮结果，连前后文在内的输入都要一致。

普通话优化缓存使用 `vocal-polish-3`，日语使用 `vocal-polish-4-ja`。升级后第一次重新制作同一首歌时，可能需要重新优化人声。原有分轨、念词、调音和伴奏配平满足条件时仍可复用。更换伴奏增益时会校验并复用同一份优化人声。

遇到时间或资源不足、进程异常、输出无效，工作器使用已调好的人声继续导出。此时 `state` 为 `fallback`，下次新点歌可再试优化。缓存和处理记录保留在本机，安装包不含这些内容。

## CPU 对齐模型

按要唱的语言准备模型，根目录为 `~/.local/share/hoshino-cover/models/`。权重由各模型仓库提供，插件包只含代码。

| 子目录 | 上游仓库 | 文件 |
| --- | --- | --- |
| `ja-phones/` | `air-air/japanese-hubert-base-phoneme-ctc-v4-ONNX` | 将 `onnx/model_q4.onnx` 放成 `model_q4.onnx`，同目录放根下的 `vocab.json`。 |
| `zh-syllables/` | `onnx-community/wav2vec2-large-xlsr-53-chinese-zh-cn-ONNX` | 将 `onnx/model_q4.onnx` 放成 `model_q4.onnx`，同目录放根下的 `vocab.json`。 |
| `zh-whisper-base/` | `Systran/faster-whisper-base` | CTranslate2 模型目录，包括 `config.json`、`model.bin`、`tokenizer.json` 和 `vocabulary.txt`。 |
| `zh-sensevoice/` | `csukuangfj/sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17` | `model.int8.onnx` 和 `tokens.txt`，用于普通话的额外盲听验证。 |

日语还使用 `pyopenjtalk` 的 Open JTalk 词典。请按该依赖的说明安装词典或在首次使用时允许下载。默认模型准入门槛是 Linux `MemAvailable` 至少 2560 MiB。每台主机同时只加载一项普通翻唱调音任务。等待模型或可用内存时每 5 秒检查一次，最多等 10 分钟，并遵守任务剩余时限。内存不足时先释放模型锁，保留已有缓存，满足条件后继续。

## 从命令行验证

```sh
sh scripts/song-cover --help
sh scripts/song-cover --song '歌名' --full
```

首次生产完整演唱需完成以上依赖和声音配置。渲染工作数据和成品缓存保存在 `~/.local/share/hoshino-cover/`。通过 QQ 使用时，用户可发网易云链接或用文字、语音说出歌名。宿主需提供可信消息绑定和成品投递适配器，语音点歌还需宿主提供转写，详见仓库安装说明。
管理员可按原曲文件的 SHA-256，在 `~/.local/share/hoshino-cover/recipes/<SHA-256>/corrected.lrc` 保存已对照录音校正的 UTF-8 歌词。普通版会自动用它处理这版录音的试听和整曲。点歌人随本次请求提供 LRC 时，优先用该附件。
