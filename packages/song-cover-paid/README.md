# Fish 网页付费翻唱

`hoshino_paid_song_cover` 在用户明确选择付费后调用 Fish 网页的 Stem Splitter 和 Voice Changer。它复用普通版的网易云音源、音色和成品库，按原唱的人声响度调整换声结果，再与伴奏混音。QQ 插件登记原消息，后台完成后发回语音、`歌名.mp3`、分轨和本单积分记录。

## 安装

1. 在 Linux 的同一个 OpenClaw 用户下安装本仓库的普通版与付费版。两包的 OpenClaw 插件 ID 分别是 `hoshino-song-cover` 和 `hoshino-paid-song-cover`。QQ 媒体适配和群成员工具授权见仓库根目录的安装说明。
2. 准备 Python 3.11 或更高版本的独立环境。安装 `numpy`、`soundfile`、`imageio-ffmpeg`、`requests` 和 `playwright`，再用同一环境运行 `python -m playwright install chromium`。Linux 还需要 Chromium 的系统依赖。网关环境中的 `HOSHINO_COVER_PYTHON` 应为这个环境内 Python 的绝对路径，默认路径是 `~/.local/share/hoshino-cover/venv/bin/python`。
3. `HOSHINO_COVER_SCRIPTS` 可以直接指向普通包里的 `scripts/`。两个插件采用本仓库的相邻目录布局或以插件 ID 为相邻目录名安装时，会自动查找。歌曲来源沿用普通包的设置。Fish 默认音色取自 `HOSHINO_DEFAULT_VOICE_ID`；用户也可指定自己有权使用的模型。这里需要网页账号能使用对应在线工具和音色。
4. 给网关用户准备独立、可写的 Fish 浏览器配置目录。`FISH_WEB_PROFILE` 默认为 `~/.local/share/hoshino-paid-cover/profile`。在使用这个配置的 Chromium 里打开 Fish 工具页并完成登录。页面操作匹配英文 UI。付费步骤使用此会话和该账号的 Fish 网页积分。

如需登录后保持网页窗口开启，使用网关用户、同一个浏览器程序和绝对配置目录启动，以便 worker 连接这一个专用窗口。例如，以下命令可在有桌面的 Linux 主机执行。

```sh
export FISH_WEB_PROFILE="${FISH_WEB_PROFILE:-$HOME/.local/share/hoshino-paid-cover/profile}"
mkdir -p -m 700 "$FISH_WEB_PROFILE"
chromium --user-data-dir="$FISH_WEB_PROFILE" \
  --lang=en-US \
  --remote-debugging-address=127.0.0.1 --remote-debugging-port=0 \
  https://fish.audio/app/stem-splitter/
```

`FISH_WEB_EXECUTABLE` 可以指定 Chromium 可执行文件。`PLAYWRIGHT_BROWSERS_PATH` 使用 Playwright 的标准配置。`HOSHINO_PAID_ROOT` 可更改工单、分轨缓存和积分记录目录。

## 点歌与用量

- 宿主认证的 QQ owner 可提交付费点歌。给其他用户授权时，在本插件的 `allowedPayers` 配置数组中加入真实的 `accountId`、`senderId` 配对。授权信息由管理员保存在自己的配置中。
- 用户可发网易云歌曲链接，或用文字、QQ 语音说出歌名来搜索网易云。可以先点歌再说“用付费版”，也可以先确定模式再补歌名。缺省试听时长是 45 秒，`full:true` 表示整曲。后台分别结算分轨、换声和合计，缓存命中显示当次新增 0 积分。只有报价时会注明实扣待确认。
- 每次可能扣费的提交都有持久化记录。如果网页接收状态不明，工单会暂停。管理员应先在原账号的 Fish 历史中核对该次上传，在本机用 `scripts/fish_web.py --help` 查看如何关联对应的已有任务，然后用 `scripts/jobs.py resume <job-id>` 恢复该工单。
