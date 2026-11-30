# 与 QQ 通话配套的 Windows 音频工具

`life-qq-call-audio.exe` 读写 16 kHz、单声道、16 位小端有符号 PCM。由 LIFE 核实当前通话和小号专属进程树后启动，通话结束时关闭管道和子进程。适用于支持进程回环录音的 Windows 版本（系统内部版本 20348 或更新）。[Microsoft 应用回环录音示例](https://learn.microsoft.com/en-us/samples/microsoft/windows-classic-samples/applicationloopbackaudio-sample/)

| 命令 | 行为 |
| --- | --- |
| `capture PID [毫秒]` | 只采集指定 QQ 进程及其子进程播放的声音，标准输出为二进制 PCM。启动成功后在标准错误输出一行 `READY`。进程退出或时间到后结束。同一进程树中的其他 QQ 声音也可能被采集。 |
| `list-cables` | 列出当前启用的 VB-Audio Cable 播放设备，返回 UTF-8 JSON，每项含 `id` 和 `name`。未检测到相应设备时返回空数组。 |
| `check-route ENDPOINT_ID` | 核对 Windows 的默认控制台、多媒体和通信播放设备。该虚拟线及其 16 声道播放端点均须独立于这三种默认输出。核验成功返回 0。 |
| `capture-on-cable PID ENDPOINT_ID [毫秒]` | 使用进程回环采集 QQ 声音。正式通话用此命令，启动时及采集中每半秒核对专用线路，设备改变或核验失败即停止。 |
| `wait-call-mic ENDPOINT_ID PID 超时毫秒 [持续毫秒]` | 查询指定 QQ 进程树是否正在使用该专线的录音端。达到要求时输出 `READY`，到期时输出 `NO_ACTIVE_MIC`。提供持续时间时，中途关闭麦克风会重新计时。 |
| `play ENDPOINT_ID FILE.pcm` 或 `play ENDPOINT_ID -` | 将最长五分钟的 PCM 播放至指定虚拟线输入。传入 `-` 可从二进制标准输入直接播放，通话时无需将语音存盘。每次重新核对虚拟线的驱动接口名、设备方向和端点 ID。QQ 需使用该线对应的输出作为通话麦克风。 |
| `play-stream ENDPOINT_ID` | 从标准输入逐块接收最多两分钟的 PCM。首批样本开始渲染时输出 `PLAYING`，输入结束且已播放完后输出 `PLAYED`。 |
| `play-first ENDPOINT_ID` | 接通时即在同一条渲染流持续输出静音，并报告 `PREROLL`。LIFE 等小号的专线麦克风连续启用两秒后送入第一段实际语音，可以是开场白，也可以是听完对方后的第一句回复。之后的语句使用 `play-stream`。 |

收到非零退出码时，具体错误在标准错误输出。采集时请分别读取标准输出与标准错误，避免将文字当作音频。

使用 Visual Studio C++ 工具链和 Windows SDK 运行 `build.ps1`。可指定 `-OutputDirectory`。从仓库根目录验证构建结果：

```powershell
python tools/qq-assistant/native-call/audio/test_audio.py --exe artifacts/native-call/life-qq-call-audio.exe
```

已安装虚拟线时，加上 `--cable-id "端点 ID"` 可验证麦克风持续激活、静音预热、分块播放和完成回执。
