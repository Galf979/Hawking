"""Synthetic turns only. The migration test supplies its own in-memory DPAPI stub."""

import json
import sys
import time
from types import SimpleNamespace as NS
from unittest.mock import Mock

import pytest

from galfdesk import session_reasoning, task_memory
from galfdesk.task_memory import TaskMemory


def exported(memory):
    return json.dumps(
        [
            memory.recent(),
            memory.related("继续刚才的任务"),
            session_reasoning.context(NS(memory=memory)),
        ],
        ensure_ascii=False,
    )


@pytest.mark.parametrize(
    "private",
    [
        "我的验证码是 123456",
        "验 证 码是 １２３４",
        "找联系人小甲",
        "把消息发给小甲",
        "给小甲发送一句问候",
        "查看小甲的邮件",
        "send a message to example",
        "回复 @someone",
        "请核对 12345678",
        "号码是 １３８ (１２３４) ５６７８",
        "号码幺三八一二三四五六七八",
        "这是 123,456,789",
        "请打开 HTTP://invalid.local/path",
        "请打开 https：//invalid.local",
        "访问 docs.example.org",
        "查看示例.中国",
        "查看 sk-EXAMPLEONLY",
        "Access Token: example",
        "授权码：示例",
        "C:\\private\\sample",
        "无" * 510 + "密码",
    ],
)
def test_no_metadata_for_sensitive_original_words(private):
    memory = TaskMemory()
    memory.remember(private, "回复可以公开", "desktop", verified_facts=["目标有变化"])
    memory.remember(private, "token=private", "failed")
    assert not memory.records and not memory.task_anchor()
    memory.remember("查看报告", "已打开", "desktop")
    assert not memory.related("继续 " + private)


def test_five_turns_survive_two_unsafe_replies_without_carrying_their_contents():
    memory = TaskMemory()
    memory.remember("查找资料", "有三项候选。", "answer")
    memory.remember(
        "打开第二份报告",
        "内容在 https://fixture.invalid/report",
        "desktop",
        category="Planner",
        steps=["observe", "open_app", "contact_name"],
        app="未核实的应用",
        relation="continue",
        goal="不应保留的目标",
        criteria=["不应保留的条件"],
        launch={"via": "desktop", "name": "不应保留的入口"},
        verified_facts=["已核实应用窗口", "包含联系人小甲", "https://fixture.invalid"],
    )
    memory.remember("哪一份？", "上一次的记录。", "answer")
    memory.remember(
        "读取最近修改日期",
        "需登录，账号为样例",
        "failed",
        failed_steps=["click_control", "bad(value)"],
        verified_facts=["订单编号 1234567890"],
    )
    memory.remember("你还在吗", "在。", "answer")
    rows = memory.recent()
    assert len(rows) == 5
    assert rows[1]["state"] == "desktop" and not rows[1]["uncertain"]
    assert rows[1]["steps"] == ["observe", "open_app"]
    assert rows[1]["verified_facts"] == ["已核实应用窗口"]
    assert rows[1]["relation"] == "continue" and rows[1]["type"] == "Planner"
    assert rows[3]["state"] == "failed" and rows[3]["uncertain"]
    assert rows[3]["failed_steps"] == ["click_control"]
    assert memory.task_anchor()["request"] == "读取最近修改日期"
    view = session_reasoning.context(NS(memory=memory))
    assert len(view) == 5
    assert "unverified" not in view[1] and view[3]["unverified"]
    assert "verified_facts" not in view[3]
    value = exported(memory)
    for value_to_drop in (
        "fixture",
        "联系人",
        "小甲",
        "登录",
        "账号",
        "1234567890",
        "未核实的应用",
        "不应保留",
        "contact_name",
    ):
        assert value_to_drop not in value


@pytest.mark.parametrize("result", ["", None, "内容：" + "甲" * 500 + "口令"])
def test_missing_or_private_result_does_not_claim_verified_success(result):
    memory = TaskMemory()
    memory.remember("查看结果", result, "desktop", steps=["open_app"])
    memory.remember("查看结果", result, "desktop", steps=["open_app"])
    assert len(memory.records) == 1
    assert memory.task()["uncertain"] and "verified_facts" not in memory.task()
    assert session_reasoning.context(NS(memory=memory))[0]["unverified"]


def test_safe_result_cannot_smuggle_data_in_other_fields():
    memory = TaskMemory()
    memory.remember(
        "查看工作簿",
        "已打开 report.xlsx",
        "desktop",
        app="wps.exe",
        category="收件人 小甲",
        goal="打开 https://hidden.test/",
        launch={"name": "联系人 小甲", "via": "direct"},
        criteria=["保留第一列", "密码是秘密"],
        remaining="还要回复消息",
        verified_facts=["已核实单个窗口状态 maximize", "小甲的手机号"],
    )
    row = memory.task()
    assert row["app"] == "wps.exe" and row["result"].endswith("report.xlsx")
    assert row["criteria"] == ["保留第一列"]
    assert row["verified_facts"] == ["已核实单个窗口状态 maximize"]
    assert "goal" not in row and "launch" not in row and "remaining" not in row
    assert "小甲" not in exported(memory)


def test_ordinary_application_and_workbook_labels_survive():
    for label in ("WPS 表格", "Galf.Desk.exe", "实验报告.xlsx", "Report.xlsx", "示例文件.pdf"):
        assert task_memory._safe(label, 64) == label


def test_legacy_list_is_filtered_before_use_and_rewritten_once(monkeypatch):
    stamp = time.time() - 1
    rows = [
        {"at": stamp, "request": "上一项工作", "result": "已完成", "state": "desktop"},
        {"at": stamp, "request": "私信小乙", "result": "旧记录", "state": "desktop"},
        {
            "at": stamp,
            "request": "第二项",
            "result": "https://old.invalid",
            "state": "interrupted",
            "untrusted": "联系人小乙",
            "goal": "不应进入上下文",
        },
        None,
        {"at": stamp, "request": "旧项", "result": "无", "state": "消息小乙"},
        {"at": stamp - 8 * 86400, "request": "已过期", "result": "无", "state": "answer"},
    ]
    saved = [json.dumps(rows, ensure_ascii=False).encode("utf8")]
    path = Mock()
    path.parent.is_symlink.return_value = False
    path.read_bytes.side_effect = lambda: saved[-1]
    path.with_suffix.return_value.write_bytes.side_effect = saved.append
    crypto = NS(
        CryptUnprotectData=lambda payload, *_: ("Galf Desk recent tasks", payload),
        CryptProtectData=lambda payload, *_: payload,
    )
    monkeypatch.setitem(sys.modules, "win32crypt", crypto)
    monkeypatch.setattr(task_memory, "os", NS(replace=Mock()))
    migrated = TaskMemory(path)
    assert not migrated.failed and [r["request"] for r in migrated.recent()] == ["上一项工作", "第二项"]
    assert migrated.task()["uncertain"]
    assert len(saved) == 2
    cleaned = saved[-1].decode("utf8")
    for secret in ("小乙", "old.invalid", "不应进入上下文", "已过期"):
        assert secret not in cleaned and secret not in exported(migrated)
    reloaded = TaskMemory(path)
    assert reloaded.recent() == migrated.recent() and len(saved) == 2
