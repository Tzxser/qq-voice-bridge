# QQ 声桥

QQ 声桥让 Windows 上的 LIFE 融合版助手接听配对主号的 QQ 原生语音、给主号回拨，或加入已有的 QQ 群语音。开发者为 Tzxser。AstrBot 从好友私聊接收控制指令，Windows 引擎核对官方 QQ 的账号和通话窗口并接通，语音识别和合成沿用 LIFE 中的配置。

## 环境

- 同一台 Windows 电脑上的两个好友 QQ 账号，助手和主号分别登录桌面客户端。系统内部版本至少为 20348，需要交互式桌面。
- 已配置语音服务、模型桥和 AstrBot/OneBot 的 LIFE 融合版 QQ 助手。请先在融合版登录助手的消息服务并完成语音设置。插件会使用本机的 LIFE 运行目录。
- 助手 QQ 的通话麦克风选用 VB-CABLE 的 CABLE Output，系统默认播放设备另外选择。构建原生音频组件还需要 Visual Studio C++ 工具和 Windows SDK。

## 安装和使用

可从 [GitHub Releases](https://github.com/Tzxser/qq-voice-bridge/releases) 下载并解压 `qq-voice-bridge-windows-x64.zip`。该包附带预编译的音频组件和校验过的 comtypes，跳过构建命令，直接运行 `scripts/setup-qq-call.ps1` 即可安装 Windows 引擎。

1. 在 Windows 上克隆本仓库。从仓库根目录运行以下 PowerShell 命令，编译音频组件、下载并校验指定版本的 comtypes，安装到本机 LIFE 通话目录。若已在使用匹配版本的融合版通话组件，可直接安装 AstrBot 插件。
2. 在融合版专用 AstrBot 控制台的插件管理中，从本仓库链接安装 QQ 声桥。已内置 QQ 声桥的融合版可以直接启用。使用自定义插件允许列表时，在主号的私聊配置中允许 `astrbot_plugin_qq_voice_bridge`。
3. 运行通话菜单。首次使用选 10，输入助手和主号的两个数字 QQ 号，让两个 QQ 主窗口保持可见。声桥会读取两端自己的 QQ 资料卡，并与当前登录的 OneBot 助手账号核对。已有配对会保留。选 1 核对设备。用主号私聊助手发送 `/QQ电话` 请求回拨。要守候来电，在菜单选择 5。主号使用 QQ 原生语音拨给助手时，核验通过后才会接听。菜单 6 暂停守候。禁用 AstrBot 插件会关闭聊天指令，后台来电守候在菜单中单独管理。
4. 让群成员发起群语音，在助手端打开目标群，再用配对主号私聊助手发送 `/加入群通话 群号`。助手会在确认已入群语音后回执。群语音功能处于试用阶段，桌面 QQ 布局、音频线路或连接变化都可能导致中断。

```powershell
.\scripts\prepare-qq-call.ps1
.\scripts\setup-qq-call.ps1
.\scripts\open-qq-call.ps1
```

通话期间，远端语音会送到已配置的 ElevenLabs 语音识别服务，回复经过本机模型桥和所选合成服务。私聊通话遵循融合版的个人记忆设置。群语音使用独立上下文。安装包只含程序源码和测试，不包含配对资料、令牌、对话录音或个人配置。

## 验证

在已安装 LIFE 的开发机上运行。前两个命令使用临时事件和文件验证通话逻辑及命令处理，最后的测试会调用本机构建的音频程序。要验证对端实际能听清，仍需在两端完成实通话。

```powershell
$python = Join-Path $env:LOCALAPPDATA 'LIFE-QQ/astrbot/Scripts/python.exe'
& $python -X utf8 -m unittest discover -s tools/qq-assistant/native-call
& $python -X utf8 tests/test_plugin.py
& $python -X utf8 tools/qq-assistant/native-call/audio/test_audio.py --exe artifacts/native-call/life-qq-call-audio.exe
```

核验通话控件的部分逻辑参考 OhWhale，许可和署名见 [OhWhale-LICENSE.txt](tools/qq-assistant/native-call/OhWhale-LICENSE.txt)。
