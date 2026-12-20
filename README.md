# dsh-mobiledive

把 **Mobiledive** 的手机控制能力接入 **DeepSeek Harness（DSH）**：一个纯 Node ESM、零第三方 npm 依赖的 DSH 插件，通过本地 HTTP 控制面调用 Mobiledive，注册 5 个 `mobiledive_*` 工具。Windows / Linux / macOS（ADB 连接手机）和 Android 平板 Debian chroot（scrcpy 主屏流）使用同一份插件包。

仓库同时包含插件本体（仓库根目录，MIT）和 Python 后端 Mobiledive 0.2.0（`backend/`，AGPL-3.0-only）。

## Mobiledive 是什么

**Mobiledive 是一个让 AI 能直接操作真实 Android 手机 / 平板的“手机操作 Agent”后端。** 它不是把手机画面投到电脑上的投屏工具，而是一套“看屏幕 → 做判断 → 执行动作”的完整循环：

1. **看**：通过 scrcpy 主屏流（平板 Debian chroot）或 ADB 截图（Windows/Linux/macOS）持续获取手机当前屏幕；
2. **想**：把画面交给视觉模型，或交给 `gemini-decision-2`（SystemOne）快速判断下一步该点哪里、滑向哪里；
3. **做**：执行点击、滑动、文本输入、按键、打开 App 等动作，并内置敏感操作确认、最大步数限制和每步延迟统计。

它运行在本机或平板的 Debian 环境里，以本地 HTTP 服务（`mobiledive serve`，默认监听 `127.0.0.1:17853`）提供 `/frame`、`/decide`、`/act`、`/loop/*` 等接口。Mobiledive 本身不包含大模型，也不创建虚拟副屏；它负责“眼睛和手”，模型负责“大脑”。

`dsh-mobiledive` 则是它的 DSH 插件：把 Mobiledive 的能力包装成 DSH 里的 5 个工具，让用户在 DSH 对话中可以直接说“看看手机现在是什么页面”“帮我点开设置里的某个开关”，由 DSH 调用 Mobiledive 完成看屏和操作。

## 注册的 DSH 工具

| 工具 | 作用 |
| --- | --- |
| `mobiledive_status` | 查看服务、设备后端、屏幕尺寸、Decision 模型与密钥配置 |
| `mobiledive_screenshot` | 取最新屏幕帧，返回 JPEG 图片附件（或无附件环境下的临时文件路径） |
| `mobiledive_decide` | 把当前屏幕发给 `gemini-decision-2`（SystemOne），做 `choice` / `noul` / `score` 单题决策 |
| `mobiledive_act` | 执行 `tap / swipe / type_text / press_key / open_app / wait / done`，默认走敏感操作确认；动作完成后默认自动附带最新屏幕截图（`screenshot=false` 可关闭） |
| `mobiledive_loop` | 启动 / 查询 / 停止后台 fast loop：每步截屏 → Decision → 固定动作映射 → 执行 → 等新帧 |

## 安装

### 1. 安装 Mobiledive 后端

需要 Python 3.9+（见 `backend/pyproject.toml`）。推荐直接从本仓库的 `backend/` 子目录安装：

```bash
pip install "git+https://github.com/ShuangjieGao/dsh-mobiledive.git#subdirectory=backend"
```

或者克隆仓库后从本地安装：

```bash
git clone https://github.com/ShuangjieGao/dsh-mobiledive.git
pip install ./dsh-mobiledive/backend
```

安装后可用 `mobiledive --help` 检查。Android 平板 Debian chroot 的 scrcpy 后端还需要 `ffmpeg`、`nsenter`（util-linux）以及设备上的 scrcpy-server 4.1 jar；完整说明见 [`backend/README.md`](backend/README.md)。

### 2. 安装 DSH 插件

在装有 DSH（并具备 `pnpm`）的平台上，从 GitHub 安装：

```bash
dsh plugin --profile web add github:ShuangjieGao/dsh-mobiledive
```

也可以使用本地目录或 Release 中的 `.tgz`：

```bash
dsh plugin --profile web add link:/absolute/path/to/dsh-mobiledive
# 或下载 dsh-mobiledive-0.1.0.tgz 后：
dsh plugin --profile web add file:/absolute/path/to/dsh-mobiledive-0.1.0.tgz
```

在 **没有 pnpm 的 Android 平板 Debian chroot** 里，手工安装到 DSH web profile（`$DSH_HOME/profiles/web`）：

1. 把仓库根目录复制到例如 `/opt/mobiledive/dsh-mobiledive`；
2. `profiles/web/package.json` 的 `dsh.bundles`（或 `bundles`）数组追加 `"dsh-mobiledive"`；
3. `profiles/web/node_modules/dsh-mobiledive` 软链到该目录；
4. 在 `profiles/web/cordis.patch.yml` 末尾追加实例配置（见下方示例）；
5. 重启 DSH，日志应出现 `[mobiledive] ready; tools=5; ...; autoStart=true`。

### 3. 配置插件和自动启动

插件默认连接 `http://127.0.0.1:17853`，默认不自动启动后端（`autoStart: false`）。在 `cordis.patch.yml` 的 `id: mobiledive` 节点配置：

```yaml
# Android 平板 Debian chroot + scrcpy 主屏流示例
- id: mobiledive
  name: dsh-mobiledive
  config:
    baseUrl: http://127.0.0.1:17853
    autoStart: true
    command: /usr/bin/python3
    args:
      - -m
      - mobiledive
      - serve
      - --config
      - /home/user/.config/mobiledive/config.toml
      - --device
      - scrcpy
    env:
      HOME: /root
      LANG: C.UTF-8
      # OPENCODE_API_KEY: "..."   # 推荐通过受保护的环境变量或 systemd 注入，不要提交到仓库
    startupTimeoutMs: 25000
```

**Windows / Linux / macOS + ADB 手机**：先确保 `mobiledive` 在 PATH 中，手机通过 ADB 连接并转发控制面：

```bash
adb forward tcp:17853 tcp:17853
```

把 `command` 改为 `mobiledive`（Windows 可用 `python`）、`args` 改为 `["-m","mobiledive","serve","--device","adb"]`，需要时设置 `PYTHONPATH`。测试或离线演示可使用 `--device mock`。

## 配置项

插件配置位于 `cordis.patch.yml` 的 `id: mobiledive` 节点，全部有默认值：

| 键 | 默认 | 说明 |
| --- | --- | --- |
| `enabled` | `true` | 是否注册工具 |
| `baseUrl` | `http://127.0.0.1:17853` | Mobiledive serve 地址 |
| `token` / `tokenEnv` | 空 | 可选的 Bearer 令牌；也可用环境变量提供 |
| `autoStart` | `false` | 为 `true` 时在首次工具调用或诊断路由访问时自动拉起 daemon |
| `command` | `mobiledive` | daemon 命令（Windows 上可用 `python` 或 `py`） |
| `args` | `["serve"]` | daemon 参数，通常追加 `--config <toml>` 与 `--device adb|scrcpy` |
| `env` | `{}` | 传给 daemon 的环境变量 |
| `cwd` | 空 | daemon 工作目录 |
| `startupTimeoutMs` | `60000` | 自动启动等待 `/health` 的上限 |
| `requestTimeoutMs` | `20000` | 普通请求超时 |
| `decideTimeoutMs` | `30000` | Decision 请求超时 |
| `loopStartTimeoutMs` | `15000` | 启动 loop 请求超时 |
| `attachImages` | `true` | `mobiledive_screenshot` 与 `mobiledive_act` 的动作后截图是否通过 DSH 附件返回图片 |

健康状态可通过本机诊断路由 `GET /api/mobiledive/status` 查看（仅接受 loopback 请求）。

## 平台说明

- **Android 平板 Debian chroot（已实测）**：`--device scrcpy`，持续主屏流；首次启动需要屏幕点亮（可先 `input keyevent KEYCODE_WAKEUP; wm dismiss-keyguard`）。
- **Windows / Linux / macOS + ADB**：安装 Python 3.9+ 与 Mobiledive，执行 `adb forward tcp:17853 tcp:17853`，使用 `--device adb`。
- **测试 / 离线**：`--device mock`。

## 环境变量（后端）

- `OPENCODE_API_KEY` 或 `MOBILEDIVE_DECISION_API_KEY`：Decision-2 Bearer key（推荐放在受保护的环境变量文件，不要写进仓库配置）。
- `MOBILEDIVE_DECISION_ENDPOINT` / `MOBILEDIVE_DECISION_MODEL`：覆盖默认 `https://opencode.ai/inference/go/systemone/v1/systemone` 与 `gemini-decision-2`。
- `MOBILEDIVE_SERVER_TOKEN` / `MOBILEDIVE_SERVER_PORT`：覆盖控制面令牌与端口。

## 本地检查

```bash
# DSH 插件
npm run check   # node --check
npm test        # stub HTTP server + mock 工具调用 smoke

# Python 后端
cd backend
python -m unittest discover -s tests -v
```

## 安全说明

- 控制面只应监听 `127.0.0.1`；不要把 `17853` 端口直接暴露到公网。
- `mobiledive_act` 命中支付、删除、发送等敏感词时默认需要 `confirm=true` 二次确认。
- 不要把 API key 或带 token 的配置文件提交到仓库。

## License

- DSH 插件（仓库根目录）：[MIT](LICENSE)
- Mobiledive 后端（`backend/`）：[AGPL-3.0-only](backend/LICENSE)