# Mobiledive

Mobiledive 是一个 **Skydive 式手机操作 Agent**：默认在 **arm64 Debian**（尤其是 Android 平板上的 Debian chroot）里通过 scrcpy 主屏流持续看屏，也可在 Windows/Linux/macOS 上通过 ADB 控制手机。它把最新画面交给视觉模型或 **SystemOne Decision 模型**，模型输出动作后立即执行，并记录每一步延迟。敏感操作会先确认，也支持语音下指令与说话打断。

参考了 [OpenAI Skydive](https://github.com/openai/skydive) 与 [awesome-skydive-alternatives](https://github.com/manuelpaulo/awesome-skydive-alternatives) 中 Freefall、NanoSkydive、DeskDive 等复刻项目的共同形态：**持续屏幕流、命令到达即执行、时钟计时、低延迟输入、可打断**。代码为独立编写，纯 Python 标准库（Pillow/ffmpeg 可选增强）。

> **0.2.0 变更重点（gemini-decision-2 + DSH 插件）**
> - **Decision-2 快链路**：新增 `SystemOneClient`，直接调用 OpenCode Go 的 `/inference/go/systemone/v1/systemone`，默认模型 `gemini-decision-2`；支持 `choice / noul / score` 单题决策、HTTP/HTTPS keep-alive 复用、408/409/425/429/5xx 重试，以及 0-1000 归一化 `crop` 裁剪和 JPEG 缩放。
> - **去掉了指令模型在快循环里的位置**：`mobiledive loop --spec <json>` / `run_fast_loop` 每步「取最新帧 → Decision-2 单题选择 → 固定动作映射 → 执行 → 等新帧」，不再每步回传整段对话。平板 30 步 1024 实测推理 p50 **1.52s**、整步 p50 **1.75s**（约 35 步/分钟，此前 `deepseek-v4.1-flash` 约 6.5s/7 步每分钟）。
> - **跨平台本地控制面**：`mobiledive serve` 在 `127.0.0.1:17853` 提供 `/health`、`/frame`、`/decide`、`/act`、`/loop/*`，把设备差异留在后端（平板 `scrcpy`、PC `adb`、测试 `mock`）。
> - **DSH 插件 `dsh-mobiledive`**：纯 Node ESM、零第三方依赖，注册 `mobiledive_status/screenshot/decide/act/loop` 5 个工具，同一份 `.tgz` 可安装在 Windows/Linux/macOS/Android 平板上的 DSH。详见上级目录的 [插件 README](../README.md)。
>
> **0.1.2 变更重点**
> - **接入 OpenCode Go 模型路由**：新增 `[brain].headers` 自定义请求头；请求 `opencode.ai` 时自动附带稳定的 `x-opencode-session`，可直接使用 `deepseek-v4.1-flash` 的视觉 + 工具调用 + 流式输出。
> - 已在平板用真实视觉模型（`deepseek-v4.1-flash`，OpenCode Go）经 Mobiledive 的 scrcpy 主屏流 + 流式派发实机试玩 1024，端到端 `inference_ms` / 六段延迟与试玩数据见 [第 6 节](#6-用-1024-游戏做无模型-key-的链路测速)。
> **0.1.1 变更重点**
> - **去掉虚拟副屏**：删除了 `phoneuse` / `xfy_phone_use` 副屏后端，不再创建任何 secondary/virtual display（此前的 `new_display` 曾触发 `DeadSystemException`）。
> - 新增 **`scrcpy` 主屏流式后端**：直接镜像手机/平板的主屏（display 0），`scrcpy-server` 输出裸 H.264 → `ffmpeg` 解码 → 内存只保留最新一帧 PNG，`capture()` 立即返回。
> - **低延迟输入**：通过 Debian chroot 的 `nsenter` 直接调用 Android `/system/bin/input`，不再走 ADB 截图/输入往返；帧坐标自动映射到物理屏幕坐标。
> - **流式首动作执行**：`OpenAIBrain.stream_decide()` 在首个工具调用的 JSON 参数闭合时立即产出动作，`AgentSession` 收到就执行，不等待整段流结束。
> - **六段延迟计时 + HUD**：`observation / capture / prepare / inference / safety / dispatch / feedback / total` 写入 JSONL，终端每步打印一行 HUD。
> - 默认动作后等待从 0.6s 降到 0.08s。

---

## 1. 工作方式

```
 Android 主屏 (display 0，不建虚拟屏)
        │  scrcpy-server 4.1  raw_stream=true  H.264
        ▼  abstract AF_UNIX  \0scrcpy_<scid>
   ffmpeg 低延迟解码 ──► FrameBus（只保留最新一帧 PNG + captured_at）
        │
        ▼
 ScrcpyStreamDevice.capture()  ──►  AgentSession
        │                              │ 1. 取最新帧（frame_age 即 observation 延迟）
        │                              │ 2. 缩放/JPEG + prompt（prepare）
        │                              │ 3. 视觉模型流式输出（inference）
        │                              │    └─ 首个完整工具调用到达即返回
        │                              │ 4. 安全规则检查（safety）
        │                              │ 5. nsenter /system/bin/input（dispatch）
        │                              │ 6. 下一帧 captured_at - 动作完成时间（feedback）
        │                              ▼
        └──────────── 输入：tap / swipe / text / keyevent / monkey
```

### 设备后端

| 后端 | 说明 | 依赖 |
| --- | --- | --- |
| `scrcpy`（默认 `auto` 优先） | arm64 Debian chroot 内：`nsenter` 启动 scrcpy-server 主屏流 + `ffmpeg` 解码 + Android `input` 输入；**不创建虚拟副屏** | root、`nsenter`（util-linux）、`ffmpeg`、设备上的 scrcpy-server 4.1 jar |
| `adb` | 通用 Android 控制（每步 `adb exec-out screencap -p` + `adb shell input`），延迟较高，作为兼容兜底 | `adb` 与在线设备 |
| `mock` | 内置虚拟手机，用于离线演示与单元测试 | 无 |

`auto` 选择顺序：检测到 Android `nsenter` 桥且 scrcpy-server jar 存在 → `scrcpy`；否则有在线 adb 设备 → `adb`；否则报错并提示推送 jar 或使用 `--device mock`。

### 关键点：主屏流不创建虚拟屏

`ScrcpyStreamDevice._server_options()` 传给 scrcpy-server 的参数刻意不包含 `new_display=`，也没有 `display_id=`，因此镜像的是默认主屏：

```
4.1 scid=<随机> log_level=info tunnel_forward=true audio=false control=false
raw_stream=true cleanup=false power_on=true video_codec=h264
video_bit_rate=8000000 max_fps=30 max_size=1280
```

- 视频通过抽象 Unix socket `\0scrcpy_<scid>` 直接连接；`raw_stream=true` 输出无元数据的裸 H.264。
- `ffmpeg -f h264 -i pipe:0 ... -c:v png -compression_level 1 -f image2pipe pipe:1` 解码；后台线程按 PNG 块切帧，写入 `FrameBus.latest`，旧帧直接丢弃，不排队。
- `max_size=1280` 在设备端把 2560×1600 主屏缩到 1280×800 编码，显著降低编码、传输、解码和模型图像开销；`capture()` 把归一化坐标换算到帧像素，再按 `wm size` 自动映射回当前横/竖屏物理坐标（`scrcpy_max_size = 0` 可恢复原始分辨率）。
- 输入走 `nsenter -t 1 -m -r -w -- /system/bin/input ...`，滑动时长默认 120ms（`device.scrcpy_swipe_ms` 可调）。中文输入仍回退到 `am broadcast -a ADB_INPUT_TEXT --es msg ...`（需 ADBKeyboard）。

---

## 2. 环境要求

### 运行在 Android 平板的 Debian chroot（scrcpy 后端）

| 项 | 要求 |
| --- | --- |
| 架构 | arm64（aarch64） |
| Python | ≥ 3.9（平板实测 3.13.5） |
| 权限/工具 | root、`/usr/bin/nsenter`（util-linux）、Android `/system/bin/app_process` 可见 |
| 解码 | `ffmpeg`（平板实测 7.1.5） |
| 图像（可选） | `python3-pil`（Pillow） |
| 设备端 | `/data/local/tmp/scrcpy-server-v4.1.jar`（scrcpy-server 4.1；可用 `adb push` 推入，或配 `device.scrcpy_jar`） |

> 普通 Linux 主机/USB 连接手机请用 `--device adb`；scrcpy 后端只支持有 Android `nsenter` 桥的 chroot 环境。

### 通用可选依赖

- 语音：`alsa-utils` 或 `parecord` 或 ffmpeg（麦克风采集）；`espeak-ng` / `piper` / OpenAI 兼容 TTS（播报）；`whisper-cli` 或 OpenAI 兼容 STT（识别）。
- `adb`：仅使用 `adb` 后端时需要。

---

## 3. 快速开始

```bash
# 生成默认配置
mobiledive config init          # -> ~/.config/mobiledive/config.toml

# 检查环境（Python、Pillow、ffmpeg、nsenter 桥、scrcpy-server jar、adb、语音、模型配置）
mobiledive doctor

# 离线演示（mock 手机 + 脚本模型，不联网）
mobiledive demo

# 运行真实任务（auto 优先 scrcpy 主屏流）
mobiledive run -t "打开设置，看看电池电量"
mobiledive run --voice --device scrcpy
mobiledive run -t "打开计算器，计算 24×20" --dry-run --save-frames /tmp/frames
```

环境变量：

| 变量 | 作用 |
| --- | --- |
| `MOBILEDIVE_CONFIG` | 配置文件路径 |
| `MOBILEDIVE_API_KEY` / `OPENAI_API_KEY` | 模型 API key（也可是任意本地端点 + base_url） |
| `MOBILEDIVE_PROVIDER` / `MOBILEDIVE_BASE_URL` / `MOBILEDIVE_MODEL` | 覆盖 `[brain]` |
| `MOBILEDIVE_DEVICE` | 覆盖设备后端：`auto` / `scrcpy` / `adb` / `mock` |
| `MOBILEDIVE_SCRCPY_JAR` | 覆盖设备端 scrcpy-server jar 路径 |
| `MOBILEDIVE_VOICE` | `1` 开启语音模式 |
| `MOBILEDIVE_MAX_STEPS` | 单任务最大步数 |
| `MOBILEDIVE_LOG_DIR` | JSONL 日志目录（默认 `~/.local/state/mobiledive`） |

### 配置模板（节选）

```toml
[brain]
provider = "openai"                       # openai | mock
base_url = "https://api.openai.com/v1"
api_key = ""                              # 留空则读 MOBILEDIVE_API_KEY / OPENAI_API_KEY
model = "gpt-4o-mini"                     # 需支持图片输入 + function calling
stream = true
timeout = 60.0
max_tokens = 1024
temperature = 0.2
# 可选 HTTP 请求头：可用 [brain.headers] 表；opencode.ai 会自动加 x-opencode-session

[device]
backend = "auto"                          # auto | scrcpy | adb | mock
scrcpy_jar = "/data/local/tmp/scrcpy-server-v4.1.jar"
scrcpy_version = "4.1"
scrcpy_max_size = 1280                    # 0 = 原始分辨率
scrcpy_max_fps = 30
scrcpy_bit_rate = 8000000
scrcpy_swipe_ms = 120
scrcpy_start_timeout = 15.0
adb_bin = "adb"
adb_serial = ""
mock_size = "900x1600"

[agent]
post_action_delay = 0.08
max_history = 14
save_frames = false
log_enabled = true
stream_dispatch = true                    # 首个完整工具调用立即执行
hud = true                                # 每步打印六段延迟 HUD

[voice]
enabled = false
stt = "auto"                              # auto | openai | whisper_cpp | termux | none
tts = "auto"                              # auto | openai | espeak_ng | piper | termux | none
language = "zh"
barge_in = true

[safety]
confirm_sensitive = true
dry_run = false
max_steps = 25
extra_patterns = []

[image]
max_side = 1024
jpeg_quality = 70
```

完整模板见 `examples/config.toml` 或 `mobiledive config init`。

### 接入 OpenCode Go（deepseek-v4.1-flash）

OpenCode Go 提供 OpenAI 兼容接口 `https://opencode.ai/inference/go/openai/v1`，模型 `deepseek-v4.1-flash`（支持 text + image、`reasoning_effort` 与流式工具调用）。Mobiledive 可直接使用该路由：

```toml
[brain]
provider = "openai"
base_url = "https://opencode.ai/inference/go/openai/v1"
api_key = ""                      # 不落盘；运行时通过环境变量注入
model = "deepseek-v4.1-flash"
stream = true
timeout = 90.0
max_tokens = 2048
temperature = 0.2
[brain.headers]
User-Agent = "mobiledive/0.2.0"

[brain.extra]
reasoning_effort = "low"          # 可选 off/low/medium/high/max
```

- OpenCode Go 要求 `x-opencode-session` 请求头用于路由与 prompt cache；`OpenAIBrain` 对 `opencode.ai` 端点会自动生成一个进程内稳定的 session id（也可用 `[brain.headers]` 手动指定）。
- 若 key 存在本机 env 文件（`OPENCODE_API_KEY=...`，权限 600），可在启动脚本里读取后通过 `MOBILEDIVE_API_KEY` 或 `BrainConfig.api_key` 传入，**不要写进仓库或配置文件**。
- 1024 试玩里 `reasoning_effort = "off"` 的 `inference_ms` 约 3–4 秒，`"low"` 约 5–7 秒；以实测为准。

---

## 4. 模型工具与安全确认

模型每一步可调用一个工具（0–1000 归一化坐标）：

| 工具 | 参数 | 说明 |
| --- | --- | --- |
| `tap` | `x, y, reason` | 点击归一化坐标 |
| `tap_element` | `element, reason` | 点击屏幕文字元素（仅 mock 后端内置元素；真实截图无 OCR 元素） |
| `swipe` | `x1, y1, x2, y2, reason` | 滑动（scrcpy 后端默认 120ms） |
| `type_text` | `text, reason` | 输入单行文字（ASCII 走 `input text`；中文/Unicode 走 ADBKeyboard 广播） |
| `press_key` | `key, reason` | `back` / `home` / `recents` / `enter` / `del` / `wake` / `power` / `volume_up` / `volume_down` / `notification`（息屏用 `wake`） |
| `open_app` | `package, reason` | 按包名启动应用（`monkey`） |
| `wait` | `seconds, reason` | 等待（可被语音打断） |
| `ask_user` | `question, reason` | 向用户提问（语音或终端） |
| `done` | `summary, reason` | 任务完成 |

`SafetyPolicy` 在执行前检查「动作描述 + 参数文本 + 目标元素文字」是否命中支付、删除、发送、密码等敏感词；命中时先请求确认（`--yes` 自动确认，`--dry-run` 只规划不执行）。

---

## 5. 流式首动作与六段延迟（Skydive 式快循环）

### 流式逐行/首个完整动作

- `Brain.stream_decide(messages, tools, on_text=...)` 是生成器；默认实现把 `decide()` 的结果 yield 一次，兼容 ScriptedBrain/mock。
- `OpenAIBrain.stream_decide()` 解析 SSE 时按 `tool_calls[].index` 聚合参数；**一旦某个工具调用的 arguments 能 `json.loads` 成完整 JSON，就立刻 yield 一个 `BrainResult`**。`AgentSession` 只取 `next(stream)` 后立刻进入安全检查和执行，并关闭剩余流，不等后续文本或其它调用。
- 非流式响应、`stream = false`、没有工具调用时仍按原逻辑解析整段内容（包含正文 JSON 回退）。
- 如需关闭流式派发：配置 `[agent].stream_dispatch = false`。

### 六段时钟

每一步的延迟写入 JSONL 的 `latency` 事件，并在终端打印一行 HUD（`hud = true`）：

```
⏱ HUD #3 tap | obs 32ms (cap 1ms) · prep 8ms · think 420ms · safe 2ms · dispatch 58ms · feedback 45ms · total 565ms
```

| 字段 | 含义 |
| --- | --- |
| `frame_age_ms` | **observation**：`capture()` 拿到的最新帧已经有多旧（流式后端通常只有几十 ms） |
| `capture_ms` | `device.capture()` 调用耗时（流式后端仅取内存最新帧） |
| `prepare_ms` | 缩放/JPEG 编码 + prompt 构造 |
| `inference_ms` | 模型请求到**首个完整动作**的耗时 |
| `safety_ms` | 安全规则检查（含敏感确认时的人工等待） |
| `dispatch_ms` | 动作下发直到输入命令返回 |
| `feedback_ms` | 上一次动作完成 → 下一次观察到的帧 `captured_at`（画面反馈时间） |
| `total_ms` | 单步墙钟总耗时 |

`AgentSession.close()` 额外写入 `latency_summary`（各段 p50/p95/mean/max、`first_action_ms`）。可用 `--save-frames` 同时保留每步截图，便于和 1024 测速靶子对拍。

> 与 Freefall / DeskDive 的六时钟对照：observation≈frame_age+capture，transport 在本地 chroot 内接近 0，inference 对应模型 TTFT→首个完整动作，dispatch 对应输入下发，app response + feedback 对应 `feedback_ms`。

---

## 6. 用 1024 游戏做无模型 key 的链路测速

1024 只是确定性的测速靶子，不是产品目标。可以用自托管 1024 页面与脚本；典型步骤：

1. 主机运行自托管 1024 页面服务（例如监听 `127.0.0.1:18765`），`adb reverse tcp:18765 tcp:18765`，平板浏览器打开 `http://127.0.0.1:18765/`。
2. 配置 `MOBILEDIVE_PROVIDER=mock`（或用你自己的 scripted brain）驱动固定滑动序列，运行 `mobiledive run --device scrcpy --save-frames ...`。
3. 查看日志里的 `latency` 事件或 `latency_summary`，对比：
   - 旧 ADB 后端 1024 实测：capture 平均 ~497ms、execute 平均 ~400ms、0.979 步/秒；
   - scrcpy 流式后端预期：observation（帧龄）数十 ms、capture ~0–2ms、dispatch（nsenter input）约百 ms 级；
   - 公开参照：nneonneo 2048 AI 桌面 5–10 步/秒；NanoSkydive 首动作 1–1.5s；DeskDive 控制循环 ~49ms/步（不含模型）。

> 真实视觉模型实测（OpenCode Go `deepseek-v4.1-flash`）：推理是主要耗时（`reasoning_effort=off` 时 `inference_ms` p50 ≈ 3.5s，`low` 时 ≈ 6.5s），本地 observation/capture/prepare/dispatch/feedback 合计约 0.25–0.35s。详见下方实机试玩记录。

### 平板实测记录（2026-12-20，小米平板 5 Debian 13.7 arm64 chroot）

在真实主屏（未创建任何虚拟副屏）上用 `ScrcpyStreamDevice` 探测：

| 指标 | 实测 |
| --- | --- |
| 启动到首帧 | 0.99–2.0 s |
| 流画面 | 1280×800 PNG（`max_size=1280`，物理屏 2560×1600 横屏） |
| 最新帧龄 `frame_age_ms` | 8.6–85.9 ms（桌面静态/刚按 Home 时 2 秒约 3.5–7.5 fps，静态画面 scrcpy 按变化出帧） |
| `capture()` 调用 | 平均 5.08 ms，最大 14.04 ms（旧 ADB 后端平均 ~497 ms） |
| `nsenter` `input tap` | 43.9–111.0 ms（3 次；旧 ADB `swipe` 平均 ~1783 ms） |
| `nsenter` `input swipe`（120ms） | ~179 ms |
| 坐标映射 | `wm size=1600×2560`（自然竖屏）→ 帧 1280×800 横屏，scale=(2.0, 2.0) |
| 退出清理 | `d.close()` 后 Android 侧无残留 scrcpy-server 进程 |

### 真实视觉模型端到端试玩（2026-12-20）

接入路径：通过环境变量注入 `OPENCODE_API_KEY`（不落盘、不打印），配置 `OpenAIBrain` 指向 `https://opencode.ai/inference/go/openai/v1` + `deepseek-v4.1-flash`，由 Mobiledive 的真实 `AgentSession` + `ScrcpyStreamDevice` 看 1280×800 主屏截图并调用 `swipe` 工具。

| 指标 | `low` 档试玩（`xfy-1024-trial1`） | `off` 档演示（`xfy-1024-demo`） |
| --- | ---: | ---: |
| 时长 / 模型调用步数 | 240 s / 32 次 | 300 s / 71 次 |
| 有效滑动（moves / inputs） | 29 / 30（97%） | 35 / 71（49%） |
| 最高方块 / 得分 | 32 / 184 | 32 / 196 |
| `inference_ms`（中位 / 均值 / 最大） | 6,539 / 6,738 / 14,017 ms | 3,534 / 3,804 / 6,772 ms |
| 单步 `total_ms` 中位 | 6,784 ms | 3,786 ms |
| `frame_age_ms` 中位 / `capture_ms` 中位 | 17.4 / 0.5 ms | 12.9 / 0.5 ms |
| `prepare_ms` 中位 / `dispatch_ms` 中位 | 59.7 / 184.8 ms | 59.7 / 181.0 ms |
| `feedback_ms` 中位 | 165.0 ms | 168.9 ms |
| 首次动作 `first_action_ms` | 5,926 ms | 3,308 ms |

结论：链路完全跑通，模型能从截图读出 4×4 棋盘并做出合理的合并方向选择；但**云端视觉模型推理**占总耗时 ~90%，当前约 3.5–6.7 秒/步、有效滑动约 7 步/分钟，离一局完整 1024（约 480–500 步，纯操作 8.3 分钟）还差 30 分钟以上量级，需要更快的小模型或 Decision/Instruction 分层来缩短 `inference_ms`。`off` 虽更快但常重复无效方向（49% 有效），`low` 的棋盘判断更稳（97% 有效），以实际有效步速看两者接近。

---

## 7. 当前实现进度（按确认的顺序）

| 阶段 | 状态 | 内容 |
| --- | --- | --- |
| 1. scrcpy 流式采集 + 低延迟输入 + 六段计时 | ✅ 已实现 | `device/scrcpy_stream.py`、`latency.py`、`AgentSession` 六段日志与 HUD；**不创建虚拟副屏** |
| 2. 流式逐行命令执行 | ✅ 已实现（首动作） | `OpenAIBrain.stream_decide()` + `AgentSession` 首个完整工具调用即执行 |
| 3. 实时语音 + 双模型 / HUD | ◐ 部分 | HUD 与计时已完成；已接入 OpenCode Go 视觉模型并实机玩 1024；**尚未实现** 持续 partial 转写、快 Decision 模型五项判断、真流式 Realtime 音频、Android overlay HUD |

---

## 8. 单元测试与构建

```bash
# 单元测试（Windows 下会跳过 1 个 POSIX 权限用例；Linux 全通过）
python3 -m unittest discover -s tests -v

# 打包 arm64 .deb（Linux / 云主机 / 平板，需要 dpkg-deb）
bash scripts/build-deb.sh          # -> dist/mobiledive_0.2.0_arm64.deb
ARCH=all bash scripts/build-deb.sh # 架构无关包

# 源码包
tar --exclude=dist --exclude=build --exclude=__pycache__ -czf ../mobiledive-0.2.0-src.tar.gz .
```

当前测试覆盖：配置解析/校验、工具解析、安全规则、OpenAI 兼容接口（非流式/SSE/重试/错误、自定义 headers 与 OpenCode Go session 路由）、**流式首个完整工具调用即时产出**、Agent 主循环、语音分段与确认词、mock 设备、**scrcpy 参数不含 `new_display`、坐标映射、nsenter 输入调用、PNG 流拆帧（含管道短读）、FrameBus、六段延迟汇总与 HUD**，以及 **SystemOne Decision 客户端（stub / 重试 / Bearer key）、图像裁剪、choice fast loop、HTTP 控制面端点**。共 **96 个测试**（跳过 1 个 POSIX 权限用例）。

---

## 9. 已知限制与后续

- **已在真实平板上验证本地链路 + 真实视觉模型**：scrcpy 主屏流、`nsenter input`、PNG 完整性、进程清理，以及 OpenCode Go `deepseek-v4.1-flash` 经 Mobiledive 实机玩 1024 均通过；实测 `inference_ms` 是当前主要耗时（云端模型 3–7 秒/步），本地 observation/capture/dispatch 合计约 0.2–0.3 秒。
- 输入目前走 Android `input` 命令（每个动作启动一次 app_process），实测 tap 约 44–111 ms，比 ADB 快约一个数量级，但还不是 scrcpy 控制 socket 级（~几 ms）；后续可在同一 scrcpy 连接上启用 `control=true` 用 INJECT_TOUCH_EVENT 进一步降低 `dispatch_ms`。
- `scrcpy_server` 版本必须与 `device.scrcpy_version` 一致（默认 4.1）；主屏模式故意不传 `new_display` / `display_id`。
- `scrcpy` 后端无 OCR 元素，模型直接看截图；`tap_element` 仅 mock 后端可用。中文输入依赖 ADBKeyboard 广播。
- `scrcpy` 后端仅支持 arm64 Debian chroot 的 Android `nsenter` 桥；其他 Linux 主机使用 `--device adb`。
- Android overlay HUD、持续 Realtime 语音仍是下一阶段工作。
- 许可证：AGPL-3.0-only，详见 [`LICENSE`](LICENSE)。

---

## 10. gemini-decision-2 快链路与 DSH 插件（0.2.0）

### 10.1 配置

`examples/config.opencode.toml` 已包含 `[decision]` 与 `[server]` 两节。关键默认值：

```toml
[decision]
enabled = true
endpoint = "https://opencode.ai/inference/go/systemone/v1/systemone"
model = "gemini-decision-2"
timeout = 20.0
max_retries = 2
image_side = 720
jpeg_quality = 70
# api_key 建议用 OPENCODE_API_KEY 或 MOBILEDIVE_DECISION_API_KEY 环境变量提供

[server]
host = "127.0.0.1"
port = 17853
# token = ""  # 可选 Bearer token；也可用 MOBILEDIVE_SERVER_TOKEN
```

### 10.2 本地 HTTP 控制面（DSH 插件通过它调用）

```bash
mobiledive serve --config ~/.config/mobiledive/config.toml --device scrcpy
```

| 方法 / 路径 | 说明 |
| --- | --- |
| `GET /health` | 服务、设备后端、屏幕尺寸、Decision 模型/密钥是否就绪 |
| `GET /frame?max_side=720&quality=70&crop=280,300,720,940&fresh_ms=0&raw=1` | 取最新帧；默认返回 base64 JSON，`raw=1` 返回 JPEG 原始字节 |
| `POST /decide` | `{question,type,choices,context,fresh_ms,image_side,crop,text_only}` 单题决策 |
| `POST /act` | `{action,args,confirm}` 执行 `tap/swipe/type_text/press_key/open_app/wait/done` |
| `POST /loop/start` | 启动后台 fast loop，请求体 `{spec: ChoiceLoopSpec}` |
| `GET /loop/status?id=...&full=1` | 查询进度、每步 choice/confidence/耗时统计 |
| `POST /loop/stop` | `{id}` 取消循环 |
| `GET /loops` | 列出所有循环任务 |

### 10.3 平板实测（2026-12-20，Xiaomi Pad 5 / Android 13 / Debian 13.7 chroot）

- `gemini-decision-2` 单次 `/decide`（真实截屏，1280×800 → 720 JPEG）：HTTP 200，`choice=wechat`，confidence 0.649，`capture 9.3ms / prepare 198.9ms / inference 2589.2ms / total 2797.4ms`（首次含裁剪缩放冷启动；后续裁剪路径 prepare 约 31–42ms）。
- 1024 快速循环（background loop，30 步上限，55s 上限，裁剪 480 JPEG，swipe 160ms）：**30 步 / 51.61s 完成**，`inference_ms` p50 **1518.9ms**（mean 1493.5 / p95 2109.0），`step_time_ms` p50 **1751.3ms**（mean 1720.2 / p95 2339.6）；dispatch 约 177–230ms，prepare 约 31–42ms。折合约 **34.8 步/分钟**，较 0.1.2 `deepseek-v4.1-flash`（p50 inference 约 6.5s、有效步速约 7 步/分钟）明显提速。
- 同一轮 1024 中基准页记录 `inputs=30, moves=26, score=156, maxTile=32`（`valid_steps` 统计的是设备动作成功次数，不等于游戏内有效移动数）。
- DSH 0.3.0-rc.4 Web 插件实测：`mobiledive_status` 自动拉起 `mobiledive serve`（`autoStart=true`，scrcpy 后端 ready），`mobiledive_screenshot` 返回 1280×800 截图，`mobiledive_decide` 返回 `choice=game, confidence=0.982`。

### 10.4 DSH 插件安装（所有 DSH 平台）

插件包为 `dsh-mobiledive-0.1.0.tgz`（纯 Node ESM，零第三方依赖）：

```bash
dsh plugin --profile web add file:/absolute/path/to/dsh-mobiledive-0.1.0.tgz
```

- **Android 平板 Debian chroot（已实测）**：因无 pnpm，需按 `dsh-mobiledive/README.md` 手工放入 profile 的 `node_modules`、`package.json` 与 `cordis.patch.yml`；`autoStart=true` 时首次工具调用/诊断路由会自动启动 daemon。
- **Windows / Linux / macOS**：DSH 与 Node 20+ 所在机器安装 Mobiledive（Python 3.10+），连接手机并执行 `adb forward tcp:17853 tcp:17853`，把插件配置的 `command/args` 改为 `python -m mobiledive serve --device adb`（Windows 可用 `python` 或 `py`），即可使用同一套 5 个工具；设备侧仍由 Mobiledive 的 `adb` 后端负责截图与输入。
- 插件详细配置见同仓库 `dsh-mobiledive/README.md`。