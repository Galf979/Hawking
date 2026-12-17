# 测试与验收

项目使用 Python 3.11。确保已按 [模型与开发交接](模型与开发交接.md) 安装开发依赖。换机时参见 [迁移说明](MIGRATION.md)。以下命令在 Windows PowerShell 的仓库根目录运行。

## 自动化回归

```powershell
.\.venv\Scripts\python.exe -m ruff check main.py galfdesk tests
.\.venv\Scripts\python.exe -m pytest -q
```

部分测试依赖交互式 Windows 桌面。若需要将 Qt 离屏测试与真实 UI Automation 分开运行，可在新的 PowerShell 会话中执行以下命令。

```powershell
.\.venv\Scripts\python.exe -m pytest -q tests/test_accessibility.py::test_own_window_uia
$env:QT_QPA_PLATFORM = "offscreen"
try {
    .\.venv\Scripts\python.exe -m pytest -q --deselect=tests/test_accessibility.py::test_own_window_uia
} finally {
    Remove-Item Env:QT_QPA_PLATFORM -ErrorAction SilentlyContinue
}
```

## 面板自检

| 命令 | 检查内容 |
| --- | --- |
| `.\.venv\Scripts\python.exe seed_check.py` | 本机测试面板和画面采集 |
| `.\.venv\Scripts\python.exe seed_check.py --mic` | 打开麦克风检查采样和丢帧 |
| `.\.venv\Scripts\python.exe seed_check.py --acceptance` | 使用 Windows 合成普通话，在测试面板验证修改和打断 |
| `.\.venv\Scripts\python.exe seed_check.py --live` | 连接真实豆包服务检查会话，可能产生费用 |

## 真实应用验收

在无个人数据的测试窗口中进行。每项都要核对目标应用的实际状态。0.20.1 的语音分句与肯定反馈处理仍需在目标机器用真实麦克风验证。

| 场景 | 通过条件 |
| --- | --- |
| 主动执行与追问 | “能帮我打开这个网页吗”进入执行流程。“打开了吗”只核对结果，不重复打开 |
| 说话中途补充 | 搜索过程中说“对，就是这个”，原任务继续。改为“等一下，只选中第二项”后，不再派发旧任务的修改操作 |
| 点击与输入 | 在空白输入框输入混合中文和数字，核对焦点、文本、选区及实际输入次数 |
| 网页滚动 | 在重复列表中上下滚动，检查滚动容器位置或画面位移。静止页面的局部动画不能当成滚动成功 |
| 表格录入 | 新建临时空白工作簿，指定一行写入测试文字和数值，核对原表、类型与范围。不得另建、绘图或自动保存 |
| 窗口与屏幕变化 | 改变缩放或移动目标窗口，确认旧坐标不会落入另一个应用。登录页测试停在人工接手处 |

记录服务模式、操作系统版本、显示缩放、实际结果和分阶段耗时即可。不要提交原始运行日志、密钥、录音或个人截图。自动化回归不能代替真实服务、用户麦克风和第三方应用兼容性测试。
