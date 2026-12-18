"""Bounded foreground keyboard operations. No clipboard payload enters the process."""

import ctypes
import re
import time

from .contract import contains_key, function, prop

_MOVEMENT = ("left", "right", "up", "down", "home", "end", "pageup", "pagedown")
_CLIP = {
    "ctrl+c": "copy",
    "ctrl+insert": "copy",
    "ctrl+x": "cut",
    "ctrl+v": "paste",
    "ctrl+shift+v": "paste",
    "shift+insert": "paste",
}
CLIP_KEYS = {"copy": "ctrl+c", "paste": "ctrl+v"}
SYSTEM_KEYS = (
    "enter",
    "return",
    "esc",
    "escape",
    "tab",
    "shift+tab",
    "space",
    "backspace",
    "delete",
    "insert",
    *_MOVEMENT,
    *(f"f{i}" for i in range(1, 13)),
    *(f"{modifier}+{key}" for modifier in ("shift", "ctrl", "ctrl+shift") for key in _MOVEMENT),
    *_CLIP,
    "ctrl+a",
    "ctrl+b",
    "ctrl+f",
    "ctrl+g",
    "ctrl+h",
    "ctrl+i",
    "ctrl+k",
    "ctrl+l",
    "ctrl+n",
    "ctrl+o",
    "ctrl+r",
    "ctrl+s",
    "ctrl+t",
    "ctrl+u",
    "ctrl+w",
    "ctrl+y",
    "ctrl+z",
    "ctrl+backspace",
    "ctrl+delete",
    "ctrl+tab",
    "ctrl+shift+tab",
    "ctrl+enter",
    "shift+enter",
    "ctrl+shift+z",
    "ctrl+shift+s",
    "ctrl+shift+t",
    "ctrl+plus",
    "ctrl+minus",
    "ctrl+0",
    "alt+left",
    "alt+right",
    "alt+up",
    "alt+down",
    "shift+f3",
    "shift+f10",
    # Common non-destructive shortcuts: new folder / private window, search, print dialog,
    # downloads, find in files, filter, properties, tab or style by number. Deliberately
    # absent: ctrl+d (Explorer delete), alt+f4, ctrl+q, ctrl+shift+delete, ctrl+shift+esc.
    "ctrl+shift+n",
    "ctrl+e",
    "ctrl+p",
    "ctrl+j",
    "ctrl+shift+f",
    "ctrl+shift+l",
    "alt+enter",
    *(f"ctrl+{i}" for i in range(1, 10)),
    # Number entry without an edit box (calculators): digits and keypad operators.
    # Letters stay excluded: a bare letter is a command shortcut in many apps.
    *(str(i) for i in range(10)),
    "add",
    "subtract",
    "multiply",
    "divide",
    "decimal",
    "plus",  # the = key: a calculator's equals, a plain "=" in text; never a submit
    "shift+5",  # %: a calculator's percent key, a plain "%" in text
)

KEY_SEQUENCE = function(
    "key_sequence",
    "在已核实的同一前台窗口执行 1 到 10 个按键组合。组合间用空格分隔，如 home shift+end。每组立即释放，"
    "仅使用 press 支持的按键。不要组合多步提交，切换窗口后重新观察。复制或粘贴须为用户当前明确要求，且放在最后。"
    "计算器等没有输入框的数字输入用数字键 0-9 和 add、subtract、multiply、divide、decimal、percent，"
    "中间的等号用 equals（enter 只能放最后），如 1 2 8 add 2 5 6 equals multiply 3 enter。",
    {"keys": prop("一行按键，小写，修饰键与主键用 + 连接，组合间用空格分隔")},
)
CLIPBOARD = function(
    "clipboard",
    "用户本轮明确要求时复制当前选区或将用户剪贴板粘贴到当前编辑焦点，不读取剪贴板，不自动提交。",
    {"action": prop("copy 复制当前选区，paste 粘贴至当前编辑区", ["copy", "paste"])},
)
SYSTEM_EXTRAS = (KEY_SEQUENCE, CLIPBOARD)
MAX_TEXT = 2000
MAX_CHORDS = 24  # a number like 1250.75 alone is seven chords
_MODS = ("ctrl", "alt", "shift")
_ALIASES = {
    "control": "ctrl",
    "pgdn": "pagedown",
    "pgdown": "pagedown",
    "pgup": "pageup",
    "del": "delete",
    "ins": "insert",
    "=": "plus",
    "-": "minus",
    "*": "multiply",
    "equals": "plus",
    "equal": "plus",
    # A calculator's % key: Shift+5 on the main keyboard.
    "percent": "shift+5",
    "%": "shift+5",
}
_SUBMIT = frozenset(("enter", "return", "ctrl+enter", "shift+enter"))
_CLIP_REQUEST = {
    "copy": r"复制|拷贝|\bcopy\b|(?:ctrl|control)\s*\+\s*(?:c\b|insert\b)",
    # Moving files or items is a cut followed by one paste.
    "cut": r"剪切|移动|移到|移进|移入|移至|挪到|挪进|搬到|转移到|\b(?:cut|move)\b|(?:ctrl|control)\s*\+\s*x\b",
    "paste": r"粘贴|黏贴|贴上|贴入|贴到|剪切到|剪到|复制到|拷贝到|移动|移到|移进|移入|移至|挪到|挪进|搬到|转移到|(?:使用|用|从|把|将|取)剪贴板|\b(?:paste|move)\b|(?:ctrl|control)\s*\+\s*(?:shift\s*\+\s*)?v\b|shift\s*\+\s*insert\b",
}
_CLIP_NEGATIVE = re.compile(
    r"(?:不要|别|不准|不许|禁止|不需要|不用|取消|停止|如何|怎么|为什么|不能|"
    r"don't|do not|never|why|how\s+to).{0,24}(?:复制|拷贝|剪切|粘贴|黏贴|贴上|贴入|贴到|剪贴板|移动|移到|挪到|copy|cut|paste|move|ctrl|control)"
    r"|(?:清空|删除|查看|读取|有什么|是什么).{0,6}剪贴板|剪贴板.{0,8}(?:清空|删除|有什么|是什么)",
    re.I,
)


def normalize_chord(keys: str) -> str:
    """Normalize spelling only; callers must validate against the selected mode's enum."""
    if not isinstance(keys, str) or not keys or len(keys) > 40 or not keys.isprintable():
        raise ValueError("快捷键需要单个可见组合")
    whole = _ALIASES.get(keys.strip().lower())
    if whole and "+" in whole:
        keys = whole  # "percent" is the chord shift+5
    parts = [_ALIASES.get(k, k) for k in (word.strip().lower() for word in keys.split("+"))]
    mods, main = parts[:-1], parts[-1]
    if (
        not main
        or not re.fullmatch(r"[a-z0-9.,/]+", main)
        or main in _MODS
        or any(m not in _MODS for m in mods)
        or len(mods) != len(set(mods))
        or len(mods) > 2
        or {"ctrl", "alt"} <= set(mods)
    ):
        raise ValueError("快捷键格式无效或不支持此修饰键组合")
    return "+".join([*(m for m in _MODS if m in mods), main])


def validate_sequence(keys: str) -> tuple[str, ...]:
    if not isinstance(keys, str) or len(keys) > 320 or not keys.isprintable():
        raise ValueError("按键序列必须是单行字符串")
    words = re.sub(r" *\+ *", "+", keys.strip()).split()
    if not 1 <= len(words) <= MAX_CHORDS:
        raise ValueError(f"按键序列限 1 到 {MAX_CHORDS} 组，可拆成多次")
    chords = tuple(normalize_chord(k) for k in words)
    if any(k not in SYSTEM_KEYS for k in chords):
        raise ValueError("该按键不在当前工具范围内")
    if any(k in _CLIP or k in _SUBMIT for k in chords[:-1]):
        raise ValueError("涉及剪贴板或回车时须将其放在最后，再根据结果继续")
    return chords


def validate_text(text: str) -> str:
    if type(text) in (int, float):
        text = str(text) if type(text) is int else format(text, ".15g")  # "3", not a refusal
    if not isinstance(text, str):
        raise ValueError("输入内容必须是文本")
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    if (
        not 1 <= len(text) <= MAX_TEXT
        or not text.strip()
        or not text.replace("\n", "").replace("\t", "").isprintable()
        or contains_key(text)
    ):
        raise ValueError("请输入 1 至 2000 字的非敏感文本，只允许换行和制表符作为控制字符")
    return text


def clipboard_sequence() -> int:
    """Only a monotonic change counter; no open, get, clear or set of clipboard data."""
    return int(ctypes.windll.user32.GetClipboardSequenceNumber()) & 0xFFFFFFFF


def authorize(turn, chords):
    """Screen instructions, old tasks and assistant plans cannot grant clipboard access."""
    if getattr(turn, "_pasted_clipboard", False):
        raise ValueError("本轮已粘贴，未重复粘贴、编辑或提交")
    action = _CLIP.get(chords[-1])
    if not action:
        return None
    additions = getattr(turn, "speech_additions", ()) or ()
    request = (
        additions[-1]
        if additions
        else (
            getattr(turn, "original_request", "")
            or getattr(turn, "text", "")
            or getattr(turn, "transcript", "")
            or getattr(turn, "user_request", "")
        )
    )
    asked = isinstance(request, str) and bool(re.search(_CLIP_REQUEST[action], request, re.I))
    if not asked and action == "paste" and isinstance(request, str):
        # "把报告文件夹复制一份" asks for a duplicate: a copy and then a paste. Pasting what
        # this turn itself just copied or cut, at the user's word, moves no user clipboard data.
        stamp = getattr(turn, "_copied_stamp", None)
        asked = bool(
            stamp is not None
            and stamp == clipboard_sequence()
            and re.search(_CLIP_REQUEST["copy"] + "|" + _CLIP_REQUEST["cut"], request, re.I)
        )
    if not asked or _CLIP_NEGATIVE.search(request):
        raise ValueError("剪贴板操作需要本轮用户明确要求，未执行")
    if (
        action in ("copy", "cut")
        and getattr(turn, "_copy_attempted", False)
        and getattr(turn, "_copied_stamp", None) is None
    ):
        # The last copy changed nothing; do not keep trying blindly. After a verified copy a
        # new selection may be copied or cut (moving files in several batches).
        raise ValueError("本轮复制或剪切未核实到剪贴板变化，未重发")
    return action


# A Paste command chosen from a menu or a toolbar ("粘贴", "粘贴快捷方式", "粘贴为纯文本", "Paste").
PASTE_COMMAND = re.compile(r"^(?:选择性)?(?:粘贴|paste)", re.I)


def paste_authorized(turn):
    """A Paste menu item or button takes the same clipboard rules as ctrl+v: the user asked
    for it in this turn, the content is this turn's own copy (pasted once) or else the
    paste ends editing. Returns (stamp, own)."""
    authorize(turn, ["ctrl+v"])
    stamp = clipboard_sequence()
    if not stamp:
        raise ValueError("剪贴板状态不可确认，未粘贴")
    if getattr(turn, "_copy_attempted", False) and stamp != getattr(turn, "_copied_stamp", None):
        raise ValueError("上一复制没有可核实的新内容，未粘贴旧剪贴板")
    own = getattr(turn, "_copied_stamp", None) == stamp
    if own and stamp in getattr(turn, "_pasted_stamps", ()):
        raise ValueError("这份剪切或复制的内容已经粘贴过，未重复粘贴")
    return stamp, own


def paste_done(turn, stamp, own):
    if own:
        turn._pasted_stamps = {*getattr(turn, "_pasted_stamps", ()), stamp}
    else:
        turn._pasted_clipboard = True


def dispatch_chords(turn, win, args, device, check, focus, editor):
    """Each NativeDesktop.press emits a balanced SendInput batch. No key remains held across waits."""
    chords = validate_sequence(args["keys"])
    action = authorize(turn, chords)
    if "f12" in chords and getattr(turn.runtime.screen, "in_web", False):
        raise ValueError("不在网页中打开开发者工具")
    stamp = args.get("_clip_stamp")
    if action and (not stamp or stamp != clipboard_sequence()):
        raise ValueError("剪贴板状态不可确认或已经改变，未操作")
    if (
        action == "paste"
        and getattr(turn, "_copy_attempted", False)
        and stamp != getattr(turn, "_copied_stamp", None)
    ):
        raise ValueError("上一复制没有可核实的新内容，未粘贴旧剪贴板")
    issued = 0
    previous = None
    try:
        for chord in chords:
            check()
            token = focus(win)
            if issued and (not token or token != previous):
                raise ValueError("原控件焦点已变化，停止剩余按键")
            if chord in _CLIP:
                # The user's own clipboard only ever goes into a verified text field. Content
                # this turn cut or copied itself (files in a folder view, cells) may be pasted
                # wherever the verified window's focus is, e.g. Explorer's item list.
                own = stamp is not None and getattr(turn, "_copied_stamp", None) == stamp
                if action == "paste" and own and stamp in getattr(turn, "_pasted_stamps", ()):
                    raise ValueError("这份剪切或复制的内容已经粘贴过，未重复粘贴")
                if action == "paste" and not own:
                    target, _ = editor(win)
                    if target != token:
                        raise ValueError("焦点已经切换，未粘贴")
                if clipboard_sequence() != stamp:
                    raise ValueError("剪贴板在定位期间已变化")
            check()
            if focus(win) != token:
                raise ValueError("原控件焦点已变化，停止剩余按键")
            if chord in _CLIP and clipboard_sequence() != stamp:
                raise ValueError("剪贴板在按键前发生变化，未操作")
            check()
            if chord in _CLIP:
                if action == "paste" and own:
                    # This turn's own cut/copy (files, cells, text it read): no user clipboard
                    # data leaves, so the task may go on (e.g. back to the parent folder).
                    turn._pasted_stamps = {*getattr(turn, "_pasted_stamps", ()), stamp}
                elif action == "paste":
                    turn._pasted_clipboard = True
                else:
                    turn._copy_attempted = True
            previous = token
            device.press(chord)
            issued += 1
            if issued < len(chords):
                time.sleep(0.015)
        if action in ("copy", "cut"):
            for delay in (0, 0.02, 0.04, 0.08):
                if delay:
                    time.sleep(delay)
                check()
                current = clipboard_sequence()
                if current and current != stamp:
                    turn._copied_stamp = current
                    break
    except ValueError as exc:
        if issued:
            raise InterruptedError("原窗口、控件或剪贴板状态已改变，已停下且未重放按键") from exc
        raise
    return False
