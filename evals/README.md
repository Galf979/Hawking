# 真实场景评测

用真实应用跑长任务，按应用的真实结果判定成败。用于衡量和推进"Windows 版 Skydive"：极致流畅、足够智能、复杂长任务连续有效且高效。

## 运行

```powershell
.\.venv\Scripts\python.exe -m evals.run --trace          # 全部场景，键盘指令路径，系统鼠标模式
.\.venv\Scripts\python.exe -m evals.run web_form calc_chain --repeat 3
.\.venv\Scripts\python.exe -m evals.run --voice note_list # 合成普通话经豆包实时模型
.\.venv\Scripts\python.exe -m evals.run --pointer background
.\.venv\Scripts\python.exe -m evals.run --setup-only     # 只开关应用，不调用模型
.\.venv\Scripts\python.exe -m evals.show 7 --decisions   # 查看最近 7 条记录及每步决策
```

结果追加到 `evals/results/runs.jsonl`（已忽略，不提交）。`--trace` 会记录每次规划请求时模型看到的反馈和它的原始回答，用来定位失败原因。

## 场景

| 场景 | 应用 | 判定 |
| --- | --- | --- |
| note_list | Edge 本地在线记事本 | 服务端保存的内容逐行一致 |
| calc_chain | 计算器 | UIA 读回显示值 |
| calc_to_note | 计算器 + 在线记事本 | 保存的内容含 `37×24=888` |
| explorer_organize | 资源管理器（临时目录） | 文件系统状态 |
| web_form | Edge 本地报名表 | 服务端收到的字段完全一致且只提交一次 |
| web_shop | Edge 本地分页商城 | 购物车里只有最便宜的无线耳机，数量为 2 |
| web_to_excel | Edge 表格 + Excel 新工作簿 | Excel COM 读回 A1:B5 |

## 衡量指标

每条记录包含：是否通过、总耗时、首个动作耗时、动作数与失败数、模型调用耗时（`timing.model_ms`）、观察与输入耗时。改进以这些数字为准，而不是单次通过。

## 安全规则

- **不碰你已有的窗口**：开始前所有顶层窗口、以及已有进程之后新开的窗口，都持续加入运行时的排除集合。
- **系统鼠标模式**：只在你空闲 `--idle` 秒（默认 15）后开始；检测到你的真实鼠标或键盘输入立即停止，空闲后重试。测试窗口放在第二块屏幕。
- **不用会恢复个人会话的应用**：Windows 11 记事本会把你以前的标签页恢复进新窗口，VS Code 会恢复工作区。文本编辑改用本地在线记事本，网页一律使用临时 `--user-data-dir` 的 Edge。
- **Excel** 结束时先经 COM 不保存关闭测试工作簿，再兜底结束进程，避免堆积文档恢复记录。
- 本地站点只监听 127.0.0.1，不访问外网，`/state` 仅供判定使用。
