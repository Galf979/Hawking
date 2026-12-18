# 真实场景评测

用真实应用跑长任务，按应用的真实结果判定成败。用于衡量和推进"Windows 版 Skydive"：极致流畅、足够智能、复杂长任务连续有效且高效。

## 运行

```powershell
.\.venv\Scripts\python.exe -m evals.run --trace          # 全部场景，键盘指令路径，系统鼠标模式
.\.venv\Scripts\python.exe -m evals.run web_form calc_chain --repeat 3
.\.venv\Scripts\python.exe -m evals.run --voice note_list # 合成普通话经产品的常开语音通道（悬浮岛的 Duplex）
.\.venv\Scripts\python.exe -m evals.run --voice-utterance note_list # 单句豆包会话（键盘回退的语音路径）
.\.venv\Scripts\python.exe -m evals.run --pointer background
.\.venv\Scripts\python.exe -m evals.run --setup-only     # 只开关应用，不调用模型
.\.venv\Scripts\python.exe -m evals.show 7 --decisions   # 查看最近 7 条记录及每步决策
.\.venv\Scripts\python.exe -m evals.summary              # 按场景汇总通过率、耗时中位数和步数
```

结果追加到 `evals/results/runs.jsonl`（已忽略，不提交）。`--trace` 会记录每次规划请求时模型看到的反馈和它的原始回答，用来定位失败原因。

### 固定决策回放（调试输入层）

`--script 文件.json` 用文件里的决策代替模型，按顺序逐步执行，不调用规划模型。模型失败时，用它把同一串操作在真实应用里稳定复现，判断问题出在模型还是输入层。文件是规划回答的 JSON 数组；`"id": "@focused"` 取观察里标记为焦点的控件，`"id": "@listitem:待办清单.txt"` 取该角色下名称或标签完全相同的第一个控件，找不到就去掉 id（在当前焦点输入）。

```json
[
  {"name": "press", "arguments": {"keys": "ctrl+shift+n"}, "objective": "新建归档文件夹", "criteria": ["存在归档文件夹"]},
  {"name": "observe", "arguments": {}},
  {"name": "write_text", "arguments": {"id": "@focused", "text": "归档", "submit": "enter"}}
]
```

### 记录模型看到的画面

设置环境变量 `EVAL_DUMP_VIEW=文件路径` 后，规划模型每次拿到的观察（窗口列表、控件表、焦点、`page_ocr` 等，不含截图）会逐行追加到该文件，真实模型运行和固定决策回放都适用。控件突然变少、模型凭坐标乱点时，先看这里；再用另一个进程独立读取同一个窗口做对照，能区分是应用本身的状态还是代理的读法出了问题。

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
| long_signup | Edge 本地长注册表 | 只提交一次，字段和复选框全部符合 |
| news_reads | Edge 本地资讯页（点开文章看阅读量） | 回答里有最高的那篇和它的阅读量 |
| excel_formula | Excel | D 列逐行金额与 D12 合计正确 |
| orders_filter | Edge 订单列表（分页）+ 在线记事本 | 记事本里恰好是符合条件的订单号 |
| todo_list（留出） | Edge 本地待办 | 待办状态完全一致 |
| settings_tabs（留出，已用于调试） | Edge 本地设置页（选项卡） | 设置值正确且只保存一次 |
| excel_saveas（留出，已用于调试） | Excel 另存为对话框 | 新文件存在于原文件夹 |
| news_to_excel（留出长任务） | 资讯页五篇文章 → Excel | 标题与阅读量按降序、B6 合计、已保存 |
| explorer_sort（留出长任务） | 资源管理器 | 图片和文档按类型归入两个新文件夹 |
| account_pick（用户反馈） | Edge 画布绘制的账户列表（无控件，悬停高亮） | 只选中了“王羲之”一次 |
| wizard_form（留出3） | Edge 两步向导表单 | 第二步提交一次，字段完全一致 |
| rename_batch（留出3，已用于调试） | 资源管理器 | 三张照片按编号依次改名，另一文件不动 |
| excel_filter（留出3，已用于调试） | Excel | 90 分及以上的姓名按原序写入 E 列并保存 |
| note_edit（留出4） | Edge 在线记事本（已有内容） | 改一行、删一行、其余不动并保存 |
| calc_tip（留出4，已用于调试） | 计算器 + 网页表单 | 小费字段提交 35.775 |
| date_booking（留出4，已用于调试） | Edge 预约页（日期输入框、时间下拉） | 下周三 15:00、会议室 B、备注一致 |
| folder_backup（留出4，已用于调试） | 资源管理器 | 文件夹在原处复制一份并改名“报告备份” |

“留出”场景加入后不按它们的失败调参，用来衡量泛化；“已用于调试”的两个已不再是干净的留出。

## 衡量指标

每条记录包含：是否通过、总耗时、首个动作耗时、动作数与失败数、模型调用耗时（`timing.model_ms`）、观察与输入耗时。改进以这些数字为准，而不是单次通过。

## 当前结果（2026-12-18 下午）

- 系统鼠标、键盘指令路径，20 个场景完整一轮 16/20；之后新增的第四批盲测首轮 1/3（日期输入框、复制后粘贴两处系统问题），修复后 7/8。
- 语音路径（web_form、long_signup、settings_tabs、web_shop）4/4。
- 后台（虚拟光标）模式 7 个场景 1/7：多行文字被拒、UWP 计算器绑定失败、网页输入框只读、Excel 不支持无焦点操作，尚未修。

## 上午结果（2026-12-18，键盘指令路径，系统鼠标模式）

- 14 个场景各两轮：19/28。修复后对其中失败的 6 个各跑 3 遍：13/18（网页类 9/9）。
- 之后的完整验证被中途停止，前 8 个已调参场景 8/8；留出场景、两个新长任务、语音路径和后台（虚拟光标）模式在最新改动后都还没有复测。

## 安全规则

- **不碰你已有的窗口**：开始前所有顶层窗口、以及已有进程之后新开的窗口，都持续加入运行时的排除集合。
- **系统鼠标模式**：只在你空闲 `--idle` 秒（默认 90）后开始，避免在你干活时弹出测试窗口抢焦点；检测到你的真实鼠标或键盘输入立即停止，空闲后重试。测试窗口放在第二块屏幕。
系统鼠标模式下，只要你自己的 Galf Desk 窗口开着，评测就不开始：用语音操作时没有键鼠输入，只看空闲时间会在你说话的任务中途抢走桌面。
- **会恢复个人会话的窗口一律隐藏**：测试中如果出现记事本或 VS Code 的窗口（例如误双击了 txt），不论由谁启动都加入排除集合，模型看不到，记录里会注明。
- **不用会恢复个人会话的应用**：Windows 11 记事本会把你以前的标签页恢复进新窗口，VS Code 会恢复工作区。文本编辑改用本地在线记事本，网页一律使用临时 `--user-data-dir` 的 Edge。
- **Excel** 结束时先经 COM 不保存关闭测试工作簿，再兜底结束进程，避免堆积文档恢复记录。
- 本地站点只监听 127.0.0.1，不访问外网，`/state` 仅供判定使用。
