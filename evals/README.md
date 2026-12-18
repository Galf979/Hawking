# 真实应用评测

在真实应用里跑完整任务，按应用里的实际结果判断成败，不看助手自己怎么说。一个改动有没有用，以这里的数字为准。

## 运行

```powershell
.\.venv\Scripts\python.exe -m evals.run --trace                      # 全部场景：打字下指令，系统鼠标模式
.\.venv\Scripts\python.exe -m evals.run web_form calc_chain --repeat 3
.\.venv\Scripts\python.exe -m evals.run --voice note_list             # 合成普通话，走悬浮岛的常开语音通道
.\.venv\Scripts\python.exe -m evals.run --voice-utterance note_list   # 单句豆包会话，即打字回退时用的语音路径
.\.venv\Scripts\python.exe -m evals.run --pointer background          # 后台模式
.\.venv\Scripts\python.exe -m evals.run --ghost web_form              # 屏幕上显示 AI 光标
.\.venv\Scripts\python.exe -m evals.run --setup-only                  # 只打开和关闭应用，不调用模型
.\.venv\Scripts\python.exe -m evals.show 7 --decisions                # 看最近 7 条记录，以及每一步的决策
.\.venv\Scripts\python.exe -m evals.summary                           # 按场景汇总通过率、耗时中位数和步数
```

结果追加写入 `evals/results/runs.jsonl`，这个目录不提交到仓库。加上 `--trace` 后，每次规划时模型看到的反馈和它的原始回答都会被记下来，排查失败主要靠这些记录。

### 固定决策回放

`--script 文件.json` 会按文件里的决策逐步执行，不调用规划模型。模型跑失败时，用它在真实应用里把同一串操作稳定地重放一遍，就能看出问题出在模型还是输入层。

文件内容是一个 JSON 数组，每一项是一条规划回答。`id` 有几种特殊写法：
- `"id": "@focused"`：取观察结果里标记为焦点的控件。
- `"id": "@listitem:待办清单.txt"`：取该角色下，名称或标签与之完全相同的第一个控件。
- 找不到对应控件时，就去掉 id，直接在当前焦点处输入。

```json
[
  {"name": "press", "arguments": {"keys": "ctrl+shift+n"}, "objective": "新建归档文件夹", "criteria": ["存在归档文件夹"]},
  {"name": "observe", "arguments": {}},
  {"name": "write_text", "arguments": {"id": "@focused", "text": "归档", "submit": "enter"}}
]
```

### 记下模型看到的内容

设置环境变量 `EVAL_DUMP_VIEW=文件路径` 后，规划模型每次拿到的观察结果都会逐行追加到这个文件里。内容包括窗口列表、控件表、焦点、`page_ocr` 等，不包括截图。真实模型运行和固定决策回放都适用。

如果控件突然变少，或者模型开始凭坐标乱点，先看这个文件。再用另一个进程独立读取同一个窗口做对照，就能分清是应用本身的状态变了，还是代理读错了。

## 场景

| 场景 | 应用 | 判定 |
| --- | --- | --- |
| note_list | Edge 本地在线记事本 | 服务端保存的内容逐行一致 |
| calc_chain | 计算器 | 通过 UIA 读回的显示值 |
| calc_to_note | 计算器 + 在线记事本 | 保存的内容含 `37×24=888` |
| explorer_organize | 资源管理器（临时目录） | 文件系统状态 |
| web_form | Edge 本地报名表 | 服务端收到的字段完全一致，且只提交一次 |
| web_shop | Edge 本地分页商城 | 购物车里只有最便宜的无线耳机，数量为 2 |
| web_to_excel | Edge 表格 + Excel 新工作簿 | Excel COM 读回 A1:B5 |
| long_signup | Edge 本地长注册表 | 只提交一次，字段和复选框全部正确 |
| news_reads | Edge 本地资讯页（要点开文章看阅读量） | 回答里有阅读量最高的那篇和它的阅读量 |
| excel_formula | Excel | D 列逐行金额和 D12 合计正确 |
| orders_filter | Edge 订单列表（分页）+ 在线记事本 | 记事本里恰好是符合条件的订单号 |
| todo_list（留出） | Edge 本地待办 | 待办状态完全一致 |
| settings_tabs（留出，已用于调试） | Edge 本地设置页（选项卡） | 设置值正确，且只保存一次 |
| excel_saveas（留出，已用于调试） | Excel 另存为对话框 | 新文件存在于原文件夹 |
| news_to_excel（留出长任务） | 资讯页五篇文章 → Excel | 标题和阅读量按阅读量降序排列，B6 是合计，已保存 |
| explorer_sort（留出长任务） | 资源管理器 | 图片和文档按类型归入两个新文件夹 |
| account_pick（用户反馈） | Edge 画布绘制的账户列表（没有控件，鼠标悬停时高亮） | 只选中了“王羲之”，且只选了一次 |
| wizard_form（留出3） | Edge 两步向导表单 | 第二步只提交一次，字段完全一致 |
| rename_batch（留出3，已用于调试） | 资源管理器 | 三张照片按编号依次改名，另一个文件不动 |
| excel_filter（留出3，已用于调试） | Excel | 90 分及以上的姓名按原顺序写入 E 列，并已保存 |
| note_edit（留出4） | Edge 在线记事本（已有内容） | 改一行、删一行，其余不动，并已保存 |
| calc_tip（留出4，已用于调试） | 计算器 + 网页表单 | 小费字段提交的是 35.775 |
| date_booking（留出4，已用于调试） | Edge 预约页（日期输入框、时间下拉框） | 下周三 15:00、会议室 B，备注一致 |
| folder_backup（留出4，已用于调试） | 资源管理器 | 文件夹在原处复制一份，并改名为“报告备份” |

“留出”场景加进来以后，不会针对它们的失败去调参，专门用来衡量没见过的任务能做得怎样。标了“已用于调试”的场景调过参，已经不算干净的留出场景。

## 记录的指标

每条记录包括：
- 是否通过
- 总耗时
- 首个动作的耗时
- 动作数和失败数
- 每次模型调用的耗时（`timing.model_ms`）
- 观察和输入的耗时

判断一个改动的效果，要看这些数字，不能只看某一次有没有通过。

## 最近的结果

2026-12-18，系统鼠标模式：
- **打字下指令**：24 个场景跑一轮，通过 19 个。没通过的是 web_to_excel、excel_formula、note_edit、news_to_excel、explorer_sort。
- **语音**：web_form、long_signup、settings_tabs、web_shop 四个场景全部通过。
- **后台模式**：7 个场景只通过 1 个。原因有四个：多行文字被拒、UWP 计算器绑定失败、网页输入框写不进去、Excel 不接受无焦点操作。
- **盲测**：每批新加的盲测场景第一次跑通常只能过一两个，修完后基本都能通过。可见没见过的任务还会碰到新问题。

这之后又修了几个问题，还没有整体复测：Excel 公式写错位置、关闭对话框后整个任务被终止、复核模型的请求被本地拦截。

## 安全规则

- **不碰你已有的窗口**：评测开始前已经打开的顶层窗口，以及已有进程后来新开的窗口，都会被排除在外。
- **不和你抢桌面**：系统鼠标模式下，要等你空闲 `--idle` 秒（默认 90 秒）才开始。一检测到你动了鼠标或键盘，就立刻停下，等你再次空闲后重试。你自己的 Galf Desk 窗口开着时也不会开始，因为用语音操作时没有键鼠输入，只看空闲时间可能会在你说话的任务中途抢走桌面。测试窗口放在第二块屏幕上。
- **不用会恢复个人文件的应用**：记事本和 VS Code 会恢复你以前打开的文件，评测里不用它们。测试中如果出现它们的窗口（比如误双击了 txt 文件），一律隐藏，模型看不到，记录里会注明。文本编辑用本地在线记事本，网页用临时 `--user-data-dir` 启动的 Edge。
- **Excel 收尾**：结束时先通过 COM 关闭测试工作簿（不保存），再兜底结束进程，避免堆积文档恢复记录。
- **本地测试站点**：只监听 127.0.0.1，不访问外网，`/state` 接口只用于判定结果。
