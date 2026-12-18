# 开发说明

这份文档写给要改代码的人。安装和日常使用见 [README](../README.md)。

## 目标

做一个接近 OpenAI Skydive 体验的 Windows 桌面智能体。具体要求如下：
- 延迟低。
- 能自己连续做完跨应用的长任务。
- 能理解上下文，以及口语里的补充和改口。
- 用真实的鼠标和键盘操作。
- 每一步都自己核对结果。

不要为某个应用或某个任务写死操作步骤。

## 一条指令经过哪些环节

| 环节 | 主要文件 | 负责的事 |
| --- | --- | --- |
| 启动和悬浮岛 | [main.py](../main.py)、[island.py](../galfdesk/island.py)、[ghost.py](../galfdesk/ghost.py) | 单实例、Qt 事件循环、模型和鼠标模式切换、AI 光标 |
| 实时语音 | [live.py](../galfdesk/live.py)、[seed.py](../galfdesk/seed.py)、[claim_guard.py](../galfdesk/claim_guard.py) | 音视频并发、最终转写、中途补充和打断、实时模型的工具调用，以及超时后转给规划模型 |
| 选择模型 | [model_route.py](../galfdesk/model_route.py)、[decision_flow.py](../galfdesk/decision_flow.py)、[ark_transport.py](../galfdesk/ark_transport.py)、[qwen_live.py](../galfdesk/qwen_live.py) | 实时模型、规划模型、复核模型、千问独立会话 |
| 读取界面 | [window_vision.py](../galfdesk/window_vision.py)、[accessibility.py](../galfdesk/accessibility.py)、[perception.py](../galfdesk/perception.py) | 窗口截图、控件树、OCR、Excel 可见单元格 |
| 决策和派发 | [planner.py](../galfdesk/planner.py)、[control.py](../galfdesk/control.py)、[virtual.py](../galfdesk/virtual.py) | 决定每一步怎么做、检查参数、失败后如何继续、判断任务何时完成 |
| 真实输入 | [screen_input.py](../galfdesk/screen_input.py)、[pointer_events.py](../galfdesk/pointer_events.py)、[keyboard_events.py](../galfdesk/keyboard_events.py) | 核对焦点和落点、点击和按键、向表格整块写入 |
| 核对结果 | [feedback.py](../galfdesk/feedback.py)、[session_reasoning.py](../galfdesk/session_reasoning.py)、[scroll_evidence.py](../galfdesk/scroll_evidence.py)、[sheet_values.py](../galfdesk/sheet_values.py) | 控件和画面的变化、点击前的画面比对、滚动位移、工作表回读 |
| 表格登记 | [sheet_scope.py](../galfdesk/sheet_scope.py) | 根据用户原话，限定登记任务能用哪些工具 |

## 模型和服务

| 启动方式 | 语音和画面 | 规划 | 复核 |
| --- | --- | --- | --- |
| [start-realtime.cmd](../start-realtime.cmd)，即 `--planner-profile realtime` | 豆包 Seed Realtime | `deepseek-v4-1-flash-261214` | `doubao-seed-2-1-pro-260915` |
| [start-deepseek.cmd](../start-deepseek.cmd)，即 `--planner-profile deepseek` | 豆包 Seed Realtime | `deepseek-v4-1-flash-261214` | 和规划用同一个模型 |
| `--planner-profile evolving` | 豆包 Seed Realtime | `doubao-seed-evolving` | 和规划用同一个模型 |
| `--planner-profile turbo` | 豆包 Seed Realtime | `doubao-seed-2-2-turbo-261215` | 和规划用同一个模型 |
| 不带参数，或 `--planner-profile legacy` | 豆包 Seed Realtime | `doubao-seed-2-2-turbo-261215` | `doubao-seed-2-1-pro-260915` |
| [start-qwen.cmd](../start-qwen.cmd)，即 `--qwen` | 百炼 `qwen3.8-omni-flash-realtime`，转写用 `qwen3-asr-flash-realtime` | 由千问通道自己规划，不调用方舟 | 无 |

复核会在两种情况下触发：
- 任务卡住，连续几步都没有进展。
- 比较、筛选、表格这类需要下结论的任务准备结束时。

deepseek、evolving、turbo 这三组是做对比测试用的，规划和复核都用同一个模型。start-deepseek.cmd 和 start-qwen.cmd 默认使用后台模式，需要真实点击时，勾上「系统鼠标」。

| 服务 | 地址 | 配置项 |
| --- | --- | --- |
| 豆包 Seed Realtime | `wss://openspeech.bytedance.com/api/v3/realtime`，会话模型版本 `1.3.0.0` | `VOLCENGINE_SPEECH_API_KEY`，或旧版的 `VOLC_SPEECH_APP_ID` 加 `VOLC_SPEECH_TOKEN` |
| 火山方舟 | `https://ark.cn-beijing.volces.com/api/v3/chat/completions` | `ARK_API_KEY` |
| 阿里云百炼（北京） | `wss://<业务空间标识>.cn-beijing.maas.aliyuncs.com/api-ws/v1/realtime?model=qwen3.8-omni-flash-realtime` | `DASHSCOPE_API_KEY`、`DASHSCOPE_WORKSPACE_ID` |

密钥可以在悬浮岛的设置里填写，也可以用环境变量或项目根目录下的 `.env`（格式参考 [.env.example](../.env.example)）。读取顺序如下：
- **豆包语音**：先读本机加密配置。
- **方舟**：先读环境变量和 `.env`。
- **千问**：用 [setup-qwen.cmd](../setup-qwen.cmd) 配置，只读环境变量和本机加密配置，不读 `.env`。

本机加密依赖 Windows DPAPI，换电脑或换 Windows 用户后要重新配置，见 [migration.md](migration.md)。

配置的读取逻辑在 [config.py](../galfdesk/config.py) 和 [qwen_config.py](../galfdesk/qwen_config.py) 里。换模型时：
- 改 [model_route.py](../galfdesk/model_route.py) 和 [decision_flow.py](../galfdesk/decision_flow.py)。
- 同步改 [island.py](../galfdesk/island.py) 里显示的模型名称。

[ark_transport.py](../galfdesk/ark_transport.py) 只放行两种模型：当前任务选定的模型，以及规划器为这次调用指定的模型。新增调用方式后，要真的发一次请求，确认能通。单元测试会把模型请求替换掉，测不到这一层。

## 本地组件

| 组件 | 位置 | 用途 |
| --- | --- | --- |
| Vosk 普通话小模型 | `models/vosk-model-small-cn-0.22/` | 豆包的时长配额用完后，改用本地听写 |
| 3D-Speaker CAM++ | `models/3dspeaker_speech_campplus_sv_zh-cn_16k-common.onnx`，运行时用 sherpa-onnx | 可选的「仅本人声音」功能；换电脑后要重新录声纹 |
| Windows OCR | 系统自带，需要安装中文识别语言 | 控件树读不到时，识别窗口里的文字和位置 |
| Windows SAPI | 系统自带的普通话语音 | 播报最终回复；评测时也用它合成测试语音 |

模型的来源和校验值见 [models/NOTICE.txt](../models/NOTICE.txt)。豆包会话的参数在 [seed.py](../galfdesk/seed.py)：输入是 16 kHz PCM 音频和 JPEG 画面，画面每秒最多约两帧。

## 开发环境

在项目根目录打开 PowerShell：

```powershell
py -3.11 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
.\.venv\Scripts\python.exe main.py --planner-profile realtime --show-controls
```

如果装了 uv，也可以用 `uv venv .venv --python 3.11` 建环境，再用 `uv pip install --python .\.venv\Scripts\python.exe -r requirements-dev.txt` 装依赖。测试的跑法见 [testing.md](testing.md)。

## 改代码时守住这几条

- 只有最终转写能触发操作。临时转写、屏幕上的文字、旧任务、助手自己说过的话，都不能当成用户的要求。
- 任务被取消、用户改口或目标窗口换了，之前排队的动作都要作废。换模型接手时，要带上已经执行过的操作记录，避免重复提交。
- 模型使用的坐标是窗口内 0 到 1000 的相对值。派发前，按最新的窗口位置换算，并核对显示器、前台窗口和控件归属。等待模型回复期间，不能有按键处于按下状态。
- 分清三件事：工具调用成功、目标对得上、整个任务完成。连续核对都拿不到新证据时，换一个入口，不要原地重复同一个调用。
- 限制和计数按“连续几次”来设计，一取得进展就清零，不要在整个任务里只增不减。2026-12-18 那批长任务做到一半卡死，大多就是这类计数造成的。
- 拒绝时，要把原因和下一步写清楚。模型只能看到这些文字，原因写错会把它带偏。之前就出过这种事：本地拦截的请求被报成了“模型返回的格式无效”。
- 日志只记录排查需要的分类和耗时，不记录完整指令、凭据、剪贴板内容和私人页面。

## 出问题先看哪里

先在 `.local/execution.jsonl` 里找到对应时间的那条记录，重点看这几个字段：
- `actions`：每个动作，以及它是否成功。
- `failure_counts`：失败分类。常见的有：
  - `point_changed`：点击前的画面比对没通过。
  - `scope_mismatch`：表格登记的范围检查拒绝了操作。
  - `lost_control`：找不到控件。
  - `partial_input`：按键只送出了一部分。
- `system_inputs`：为 0 时，说明一次真实输入都没发出去，所有动作都在派发前被拒了。
- `planner_calls`：每次模型调用的耗时和状态。如果状态是 `format`，耗时却只有 0 到 2 毫秒，说明请求根本没发出去，是本地代码拒绝的。
- `handoff_reason`：语音任务为什么转给了规划模型。

语音没反应时，先查系统的默认录音设备，再查代码。

想在真实应用里稳定复现一个失败，用评测的固定决策回放（`--script`），详见 [evals/README.md](../evals/README.md)。这样可以分清问题出在模型还是输入层。

## 还没解决的问题

- **后台模式很弱**：7 个评测场景只通过 1 个。多行文字被拒，UWP 版计算器绑定不上，网页输入框写不进去，Excel 不接受无焦点操作。
- **Excel 整块写入偶尔失败**：模型有时会自己加一行表头，或者把起始行写错。
- **会动的页面上点击容易被拦**：画面一直在变，点击前的画面比对通不过。
- **语音路径测得少**：只测了 4 个场景。
- **速度**：每一步规划大约 1 秒，触发复核时还要再多等一到几秒。
- **测试文件不好找**：测试按版本号命名，比如 `test_island016.py`，不方便按功能查找。
