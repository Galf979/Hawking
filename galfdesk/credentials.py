"""Local-only credential entry. The program never reads the system clipboard itself."""

import os

from PySide6.QtCore import QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import QDialog, QLineEdit, QVBoxLayout

from .config import ARK_VAULT, CONSOLE, PAIR_VAULT, VAULT, load_ark, load_key, problem, save_key
from .sandbox import button, label, row, stack


class KeyDialog(QDialog):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Galf Desk  ·  豆包语音设置")
        self.setFixedWidth(506)
        self.setStyleSheet("""
        QDialog {background:#f6f8fb;}
        QLabel,QPushButton,QLineEdit {font:14px 'Microsoft YaHei UI';color:#1d3143}
        QLabel#h2 {font-size:21px;font-weight:bold}
        QLabel#meta {color:#526373;font-size:13px}
        QLineEdit {padding:11px;background:white;border:1px solid #9eadb6;border-radius:7px}
        QLineEdit:focus{border-color:#008470}
        QPushButton {background:white;border:1px solid #dde3ea;padding:9px 14px;border-radius:7px;}
        QPushButton#primary {background:#08796a;color:white;border:0}
        QPushButton#link {background:transparent;color:#08796a;border:0;padding:5px 0}
        QPushButton:hover {border:1px solid #008470}
        """)
        box = QVBoxLayout(self)
        box.setContentsMargins(28, 26, 28, 26)
        box.setSpacing(14)
        self.appid = QLineEdit()
        self.appid.setPlaceholderText("旧版控制台填写 APP ID，新版留空")
        self.field = QLineEdit()
        self.field.setEchoMode(QLineEdit.EchoMode.Password)
        self.field.setPlaceholderText("豆包语音 API Key 或旧版 Access Token")
        self.ark = QLineEdit()
        self.ark.setEchoMode(QLineEdit.EchoMode.Password)
        self.ark.setPlaceholderText("方舟 API Key（可选，留空保留原配置）")
        self.note = label(
            "密钥由 Windows 为当前账户加密后保存在项目本机目录。仅在线验证或开启实时语音时连接豆包，可能产生费用。",
            "meta",
            True,
        )
        self.remove = button("清除本机密钥", self.forget, "link")
        self.remove.setVisible(VAULT.exists() or PAIR_VAULT.exists() or ARK_VAULT.exists())
        cancel = button("暂不配置", self.reject)
        confirm = button("加密保存", self.save, "primary")
        visit = button(
            "打开豆包语音密钥管理 ↗", lambda: QDesktopServices.openUrl(QUrl(CONSOLE)), "link"
        )
        for btn in (visit, cancel, self.remove):
            btn.setAutoDefault(False)
        confirm.setDefault(True)
        stack(
            box,
            label("连接豆包 Seed Realtime", "h2"),
            label("请使用已开通实时音视频通话的豆包语音密钥。", "normal", True),
            row(visit, 1, self.remove),
            self.appid,
            self.field,
            label("方舟辅助模型   ·   " + ("已配置" if load_ark() else "可选"), "normal"),
            self.ark,
            self.note,
            row(1, cancel, confirm),
        )

    def save(self):
        key = self.field.text().strip()
        if self.appid.text().strip():
            key = self.appid.text().strip() + ":" + key
        ark = self.ark.text().strip()
        if key.startswith("ark-") or (not key and not ark):
            self.note.setText("语音和方舟凭据需要分别填写，留空可保留现有配置。")
            return
        if msg := problem(key or load_key()):
            self.note.setText(msg)
            return
        if ark and (problem(ark) or ":" in ark):
            self.note.setText("请检查方舟 API Key")
            return
        try:
            if os.name != "nt":
                raise OSError
            if ark:
                save_key(ark, ark=True)
            if key:
                save_key(key)
        except Exception:
            self.note.setText("本机加密失败，请使用 VOLCENGINE_SPEECH_API_KEY 环境变量。")
            return
        self.field.clear()
        self.ark.clear()
        self.accept()

    def forget(self):
        VAULT.unlink(missing_ok=True)
        PAIR_VAULT.unlink(missing_ok=True)
        ARK_VAULT.unlink(missing_ok=True)
        self.remove.hide()
        self.note.setText("已删除本机加密文件。环境变量和 .env 保持不变。")


if __name__ == "__main__":
    from PySide6.QtWidgets import QApplication

    app = QApplication([])
    window = KeyDialog()
    window.show()
    app.exec()
