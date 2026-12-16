# -*- coding: utf-8 -*-
"""微信 4.2.1.11 发送端封装。

wechatauto 内置的 send_text 走 Ctrl+V + Enter 按键模拟，在 4.2.1.11 的
Qt 输入框（mmui::ChatInputField）上按键根本投递不进去（回读为空被安全
拦截，不会误发）。实测可靠路径：

1. 用 ValuePattern.SetValue 写入输入框；
2. 鼠标点击 ChatInputToolbarRightView 里的『发送』按钮。

发送前回读校验内容，发送后校验输入框已清空，避免误发空消息/重复发送。
局限：批量 SetValue 写入的 "@昵称" 只是普通文本，不会变成微信的蓝色
@提及（那需要逐字符键盘输入，4.2 下按键通道不可用）。
"""
from __future__ import annotations

import os
import threading
import time

from wechatauto import rhythm
from wechatauto.uia_driver import WeChatUIA


class WxSender:
    """串行化的发送器；接口在任意线程调用都安全。"""

    def __init__(self) -> None:
        self._uia: WeChatUIA | None = None
        self._lock = threading.RLock()

    @property
    def uia(self) -> WeChatUIA:
        if self._uia is None:
            self._uia = WeChatUIA()
        return self._uia

    def open_chat(self, chat: str) -> bool:
        with self._lock:
            u = self.uia
            if not u.ensure_window():
                return False
            if u.current_chat() == chat:
                return True
            return bool(u.open_chat(chat))

    def send_text(self, chat: str, text: str) -> tuple[bool, str]:
        """打开会话并发一条文本。返回 (是否成功, 说明)。"""
        text = (text or "").strip()
        if not text:
            return False, "空消息"
        with self._lock:
            u = self.uia
            if not u.ensure_window():
                return False, "微信窗口不可用"
            if u.current_chat() != chat:
                if not u.open_chat(chat):
                    # 微信重启/切页时偶发打开失败，稍等重试一次
                    time.sleep(2.0)
                    u.ensure_window()
                    if not u.open_chat(chat):
                        return False, f"打开会话失败: {chat}"
            e = u._chat_input()
            if e is None:
                return False, "找不到聊天输入框"

            u._set_text(e, "")
            time.sleep(0.15)
            if not u._set_text(e, text):
                u._paste_into(e, text, clear=True)
                time.sleep(0.25)
            got = (u._read_edit_value(e) or "").strip()
            if got != text:
                return False, f"内容未落进输入框，已放弃发送（读回={got[:60]!r}）"

            btn = self._find_send_button(u)
            if btn is None:
                return False, "找不到『发送』按钮"
            rhythm.gate("send")
            u._click_ctrl(btn)
            time.sleep(0.9)

            left = (u._read_edit_value(e) or "").strip()
            if left == "":
                return True, "已发送"
            if left == text:
                # 第一下可能没命中按钮，内容还在框里，重试一次
                u._click_ctrl(btn)
                time.sleep(0.9)
                left2 = (u._read_edit_value(e) or "").strip()
                if left2 == "":
                    return True, "已发送（重试点击后成功）"
                return False, "点击『发送』未生效，内容仍在输入框"
            return True, "已发送（输入框内容已变化）"

    @staticmethod
    def _find_send_button(u: WeChatUIA):
        def walk(ctrl, depth=0):
            try:
                if (ctrl.ControlTypeName == "ButtonControl" and ctrl.Name == "发送"
                        and ctrl.BoundingRectangle.width() > 0):
                    return ctrl
            except Exception:
                pass
            if depth < 30:
                try:
                    for ch in ctrl.GetChildren():
                        r = walk(ch, depth + 1)
                        if r is not None:
                            return r
                except Exception:
                    pass
            return None

        win = getattr(u, "_win", None)
        return walk(win) if win is not None else None

    def send_file(self, chat: str, file_path: str) -> tuple[bool, str]:
        """打开会话并通过工具栏『发送文件』按钮发一个本地文件。

        微信没有文件发送 API，这里走 UI 链路：点『发送文件』→ 系统「选择文件」
        对话框（#32770）→ 文件名输入框（aid=1148）填绝对路径 → 点『打开(O)』
        （aid=1）→ 等附件进入输入区 → 点『发送』。
        """
        path = os.path.abspath(file_path)
        if not os.path.isfile(path):
            return False, f"文件不存在: {path}"
        with self._lock:
            u = self.uia
            if not u.ensure_window():
                return False, "微信窗口不可用"
            if u.current_chat() != chat:
                if not u.open_chat(chat):
                    time.sleep(2.0)
                    u.ensure_window()
                    if not u.open_chat(chat):
                        return False, f"打开会话失败: {chat}"

            btn = self._find_button(u, "发送文件")
            if btn is None:
                return False, "找不到『发送文件』按钮"
            rhythm.gate("send")
            u._click_ctrl(btn)

            dlg = self._wait_file_dialog(timeout=8.0)
            if dlg is None:
                return False, "文件选择对话框未出现"
            try:
                edit = dlg.EditControl(searchDepth=6, AutomationId="1148",
                                       ClassName="Edit")
                if not edit.Exists(1):
                    self._close_file_dialog(dlg)
                    return False, "找不到文件名输入框"
                vp = edit.GetValuePattern()
                if vp is None or vp.IsReadOnly:
                    self._close_file_dialog(dlg)
                    return False, "文件名输入框不可写"
                vp.SetValue(path)
                time.sleep(0.3)
                # 「打开(O)」在系统对话框里有时是 Button，有时是 SplitButton
                open_btn = dlg.ButtonControl(searchDepth=4, AutomationId="1")
                if not open_btn.Exists(1):
                    open_btn = dlg.SplitButtonControl(searchDepth=4, AutomationId="1")
                if not open_btn.Exists(1):
                    self._close_file_dialog(dlg)
                    return False, "找不到『打开』按钮"
                open_btn.Click()
            except Exception as exc:
                self._close_file_dialog(dlg)
                return False, f"文件对话框操作失败: {exc}"

            deadline = time.time() + 5.0
            while time.time() < deadline and dlg.Exists(0):
                time.sleep(0.2)
            if dlg.Exists(0):
                self._close_file_dialog(dlg)
                return False, "文件选择对话框未关闭（路径可能无效）"

            time.sleep(1.5)  # 等附件加载进输入区
            send_btn = self._find_send_button(u)
            if send_btn is None:
                return False, "找不到『发送』按钮"
            u._click_ctrl(send_btn)
            time.sleep(1.2)
            return True, "已发送"

    @staticmethod
    def _find_button(u: WeChatUIA, name: str):
        def walk(ctrl, depth=0):
            try:
                if (ctrl.ControlTypeName == "ButtonControl" and ctrl.Name == name
                        and ctrl.BoundingRectangle.width() > 0):
                    return ctrl
            except Exception:
                pass
            if depth < 30:
                try:
                    for ch in ctrl.GetChildren():
                        r = walk(ch, depth + 1)
                        if r is not None:
                            return r
                except Exception:
                    pass
            return None

        win = getattr(u, "_win", None)
        return walk(win) if win is not None else None

    @staticmethod
    def _wait_file_dialog(timeout: float = 8.0):
        from wechatauto import uia
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                # 注意：不能靠 GetRootControl().GetChildren() 枚举——微信进程的
                # #32770 对话框不一定出现在 UIA 根节点子列表里，按类名搜索才行。
                dlg = uia.WindowControl(ClassName="#32770", Name="选择文件",
                                        searchDepth=2)
                if dlg.Exists(0):
                    return dlg
            except Exception:
                pass
            time.sleep(0.3)
        return None

    @staticmethod
    def _close_file_dialog(dlg) -> None:
        try:
            cancel = dlg.ButtonControl(searchDepth=4, AutomationId="2",
                                       ClassName="Button")
            if cancel.Exists(1):
                cancel.Click()
                return
        except Exception:
            pass
        try:
            dlg.GetWindowPattern().Close()
        except Exception:
            pass
