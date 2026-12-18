# 测试

以下命令都在项目根目录的 PowerShell 里运行。环境的准备方法见 [development.md](development.md)。

## 单元测试

```powershell
.\.venv\Scripts\python.exe -m ruff check main.py restore_keys.py galfdesk tests tools evals
$env:QT_QPA_PLATFORM = "offscreen"
.\.venv\Scripts\python.exe -m pytest -q --deselect=tests/test_accessibility.py::test_own_window_uia
Remove-Item Env:QT_QPA_PLATFORM
.\.venv\Scripts\python.exe -m pytest -q tests/test_accessibility.py::test_own_window_uia
```

大部分测试在离屏模式下运行，大约需要一分钟，不会碰真实桌面。有两个例外：
- **`test_own_window_uia`**：需要真实窗口，要单独运行，运行时会短暂弹出一个小窗口。真实应用评测进行时，不要跑这个测试。
- **`tests/test_window_vision.py::test_occluded_private_window_no_activation`**：桌面很忙时偶尔会失败，单独重跑一般能通过。

提交前，以 pytest 的退出码为准，不要只看输出的最后一行。

## 实机检查脚本

`tools/` 目录里是需要真实桌面才能运行的检查脚本，都要手动运行。运行时用虚拟环境里的 Python，例如：

```powershell
.\.venv\Scripts\python.exe -m tools.seed_check --mic
```

| 命令 | 用途 |
| --- | --- |
| `-m tools.seed_check` | 打开本地测试面板，检查画面采集 |
| `-m tools.seed_check --mic` | 打开麦克风，检查采样和丢帧 |
| `-m tools.seed_check --acceptance` | 用系统合成的普通话，在测试面板上检查中途改口和打断 |
| `-m tools.seed_check --live` | 连接真实的豆包服务检查会话（会产生费用） |
| `-m tools.excel_check --output 结果.xlsx` | 在一个新建的独立 Excel 文档上走一遍录入流程。加 `--voice` 会走真实的豆包语音通道（会产生费用） |
| `-m tools.desktop_check --local` | 用两个独立的测试窗口做跨进程检查，确认输入只送到测试窗口 |
| `-m tools.collaboration_check --live` | 把合成语音直接送进输入通道，检查边说边做，不会录现场的声音（会产生费用） |
| `-m tools.native_web_check` | 只读统计一个已打开的 Chrome 或 Edge 窗口里的控件 |

## 真实应用评测

长任务做得好不好，以真实应用评测的结果为准，见 [evals/README.md](../evals/README.md)。

## 人工验收

在没有个人数据的测试窗口里逐项验收。每一项都要看应用里的实际结果，不能只看助手怎么回复。

| 场景 | 怎样算通过 |
| --- | --- |
| 问进度 | 说“能帮我打开这个网页吗”，它会去执行；接着问“打开了吗”，它只回答结果，不会再打开一次 |
| 中途补充 | 搜索时说“对，就是这个”，原任务继续；改口说“等一下，只选第二项”后，不再执行原来的修改 |
| 点击和输入 | 在空白输入框里输入中文夹数字，核对焦点、文字、选中范围和实际输入次数 |
| 滚动 | 在长列表里上下滚动，看列表位置有没有真的变化；页面上的小动画不能算作滚动成功 |
| 表格 | 在临时的空白工作簿里指定一行，写入文字和数字，核对位置、类型和范围；不能另建文件，也不能自动保存 |
| 窗口变化 | 改变缩放比例或移动目标窗口后，旧坐标不会点到别的应用上；遇到登录页时要停下来，等人处理 |

记录下用的模式、系统版本、显示缩放、实际结果和每个环节的耗时即可。不要提交原始日志、密钥、录音和个人截图。
