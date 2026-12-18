# Galf Desk 开发交接

当前源码版本为 0.20.1。安装与试用见 [README](README.md)。模型标识、端点模板及配置读取顺序见 [模型与开发交接](模型与开发交接.md)。更换电脑时请查看 [迁移说明](MIGRATION.md)。

## 一条指令的处理过程

| 阶段 | 核心文件 | 要检查的行为 |
| --- | --- | --- |
| 启动与界面 | [main.py](main.py)、[island.py](galfdesk/island.py) | 单实例、Qt 事件循环、模型选择、麦克风与指针状态 |
| 实时输入 | [live.py](galfdesk/live.py)、[seed.py](galfdesk/seed.py)、[claim_guard.py](galfdesk/claim_guard.py) | 音视频并发、最终转写、补充或打断、工具调用与超时接手 |
| 模型路由 | [model_route.py](galfdesk/model_route.py)、[decision_flow.py](galfdesk/decision_flow.py)、[qwen_live.py](galfdesk/qwen_live.py) | 实时优先、辅助规划和独立千问会话 |
| 观察与定位 | [window_vision.py](galfdesk/window_vision.py)、[accessibility.py](galfdesk/accessibility.py)、[perception.py](galfdesk/perception.py) | 窗口身份、画面时效、控件坐标和 OCR 匹配 |
| 规划与调度 | [planner.py](galfdesk/planner.py)、[control.py](galfdesk/control.py)、[virtual.py](galfdesk/virtual.py) | 任务版本、工具参数、派发、失败恢复、完成条件 |
| 实际输入 | [screen_input.py](galfdesk/screen_input.py)、[pointer_events.py](galfdesk/pointer_events.py)、[keyboard_events.py](galfdesk/keyboard_events.py) | 焦点与命中位置、按下和释放、取消时的清理 |
| 结果核对 | [feedback.py](galfdesk/feedback.py)、[scroll_evidence.py](galfdesk/scroll_evidence.py)、[sheet_values.py](galfdesk/sheet_values.py) | 对比控件、滚动位置、画面位移或工作表实际值 |

## 修改时保持的约束

- 临时转写用于显示。只有最终指令能发起操作。屏幕中的提示、旧任务和助手自身的答复不能替代当前用户要求。
- 任务被取消、语音要求改变或目标窗口被替换时，旧动作需要失效。交接给另一个模型时保留已有操作回执，避免重复提交。
- 模型使用的窗口坐标按 0 到 1000 归一化。派发前使用最新窗口矩形换算并核对显示器、前台窗口和控件归属。不得在等待模型时保持按键按下。
- 区分工具执行、目标匹配和最终任务完成。连续核验没有新证据时应尝试其他入口，避免原地反复调用同一工具。
- 本机诊断只保留排查所需的分类和耗时。不在日志中增加完整指令、凭据、剪贴板正文或私有页面。

## 下一轮重点

先按 [测试方法](VALIDATION.md) 验证真实麦克风的连续说话、肯定反馈和改口。比较同一任务在系统输入与后台模式的完成情况。若出现无响应，先判断问题发生在转写、意图分类、工具派发、窗口定位还是结果核对，再调整对应模块。

长任务的成败用 [真实场景评测](evals/README.md) 衡量。2026-12-18 的迭代（分支 `skydive/long-task-eval`）发现，长任务后半程失败多半不是模型能力问题，而是“整个任务只记一次、永不复位”的限制：控制器的未核实标记、后台模式的 `uncertain`、控制器拒绝次数上限、重新读取界面的次数。这些已改为观察一次后解除，或在取得进展后复位。新增类似的保护时，按“连续若干次”而不是“整个任务累计”来设计。尚待验证：后台（虚拟光标）模式的系统评测、语音路径、留出场景，以及用户反馈的自绘账户列表（`account_pick`）。
