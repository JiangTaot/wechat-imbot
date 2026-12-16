# -*- coding: utf-8 -*-
"""Bot 服务：消息监听 + 规则自动回复 + 入群欢迎。

收听侧走 wechatauto 的本地数据库增量轮询（Listener），
发送侧走 WxSender（SetValue + 点『发送』按钮）。
"""
from __future__ import annotations

import hashlib
import json
import os
import random
import re
import subprocess
import time
from pathlib import Path
from typing import Optional

from wechatauto.db import Listener, WeChatDB

from .sender import WxSender

_SIDECAR_NAME = "claude-sidecar-x86_64-pc-windows-msvc.exe"


def find_claude_sidecar() -> Optional[str]:
    """定位 CC-Haha 自带的 claude sidecar（有登录态）。

    bash 里的 `claude` 是个函数，真正生效的是这个 sidecar；npm 的
    claude 二进制没有登录态，直接调会 401/Not logged in。
    """
    root = os.environ.get("CLAUDE_APP_ROOT")
    if not root:
        return None
    exe = os.path.join(os.path.dirname(root.rstrip("\\/")),
                       "app.asar.unpacked", "src-tauri", "binaries", _SIDECAR_NAME)
    return exe if os.path.exists(exe) else None


def _file_version(path: str) -> str:
    """读取 exe 的 FileVersion（纯 ctypes，无需第三方库）。"""
    import ctypes
    from ctypes import wintypes
    try:
        size = ctypes.windll.version.GetFileVersionInfoSizeW(path, None)
        if not size:
            return ""
        buf = ctypes.create_string_buffer(size)
        if not ctypes.windll.version.GetFileVersionInfoW(path, 0, size, buf):
            return ""
        ptr = ctypes.c_void_p()
        length = wintypes.UINT()
        if not ctypes.windll.version.VerQueryValueW(
                buf, "\\", ctypes.byref(ptr), ctypes.byref(length)):
            return ""

        class VS_FIXEDFILEINFO(ctypes.Structure):
            _fields_ = [
                ("dwSignature", wintypes.DWORD),
                ("dwStrucVersion", wintypes.DWORD),
                ("dwFileVersionMS", wintypes.DWORD),
                ("dwFileVersionLS", wintypes.DWORD),
                ("dwProductVersionMS", wintypes.DWORD),
                ("dwProductVersionLS", wintypes.DWORD),
                ("dwFileFlagsMask", wintypes.DWORD),
                ("dwFileFlags", wintypes.DWORD),
                ("dwFileOS", wintypes.DWORD),
                ("dwFileType", wintypes.DWORD),
                ("dwFileSubtype", wintypes.DWORD),
                ("dwFileDateMS", wintypes.DWORD),
                ("dwFileDateLS", wintypes.DWORD),
            ]

        info = ctypes.cast(ptr, ctypes.POINTER(VS_FIXEDFILEINFO)).contents
        ms, ls = info.dwFileVersionMS, info.dwFileVersionLS
        return f"{ms >> 16}.{ms & 0xFFFF}.{ls >> 16}.{ls & 0xFFFF}"
    except Exception:
        return ""


def _find_weixin_exe() -> str:
    """从卸载注册表/常见路径定位微信主程序。"""
    import winreg
    for root in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
        for sub_path in (r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall",
                         r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall"):
            try:
                base = winreg.OpenKey(root, sub_path)
            except OSError:
                continue
            try:
                for i in range(winreg.QueryInfoKey(base)[0]):
                    try:
                        with winreg.OpenKey(base, winreg.EnumKey(base, i)) as sub:
                            try:
                                disp = str(winreg.QueryValueEx(sub, "DisplayName")[0])
                            except OSError:
                                continue
                            if not any(k in disp for k in ("微信", "WeChat", "Weixin")):
                                continue
                            try:
                                loc = str(winreg.QueryValueEx(sub, "InstallLocation")[0]).strip('"')
                            except OSError:
                                continue
                            for exe in ("Weixin.exe", "WeChat.exe"):
                                p = os.path.join(loc, exe)
                                if os.path.exists(p):
                                    return p
                    except OSError:
                        continue
            finally:
                winreg.CloseKey(base)
    for p in (r"D:\app\WX\WeiXin\Weixin.exe",
              r"C:\Program Files\Tencent\WeChat\WeChat.exe",
              r"C:\Program Files\Tencent\Weixin\Weixin.exe"):
        if os.path.exists(p):
            return p
    return ""

SELF_SENDER_ID = 2  # 微信 3/4.1 里"我"的 sender_id；4.2 实测可能为 1，需配合 username 判断
_FILEHELPER = {"文件传输助手": "filehelper"}
_GROUP_PREFIX = re.compile(r"^([A-Za-z0-9_\-@.]{4,})\s*[:：]\s*\n?")
# 召唤词 CC：任意位置、大小写不敏感，前后不能紧邻英文字母（避免 success 之类误触发）
_CC_RE = re.compile(r"(?i)(?<![a-z])cc(?![a-z])")


def is_self(db: WeChatDB, msg: dict) -> bool:
    """判断消息是否自己发的（4.2 的 sender_id 不可靠，以 username 为准）。"""
    if msg.get("sender_id") == SELF_SENDER_ID:
        return True
    su = (msg.get("sender_username") or "").lower()
    wxid = (db.wxid or "").lower()
    return bool(su and wxid and su == wxid)


def resolve_user(db: WeChatDB, name: str) -> Optional[str]:
    """把会话名（昵称/备注/群名）解析成 username（wxid / xxx@chatroom）。"""
    name = (name or "").strip()
    if not name:
        return None
    if name in _FILEHELPER:
        return _FILEHELPER[name]
    if ("@" in name and " " not in name) or name.startswith("wxid_"):
        # 原生 username：wxid_xxx / xxx@chatroom / xxx@weclaw 等
        return name
    for fn in (db.group_name_to_id, db.username_by_nickname):
        try:
            u = fn(name)
        except Exception:
            u = None
        if u:
            return u
    return None


def display_name(db: WeChatDB, user: str) -> str:
    try:
        if user.endswith("@chatroom"):
            return db.group_id_to_name(user) or user
        if user == "filehelper":
            return "文件传输助手"
        return db.get_nickname(user) or user
    except Exception:
        return user


class BotService:
    def __init__(self, config_path: str | Path = "config.json") -> None:
        self.cfg = json.loads(Path(config_path).read_text(encoding="utf-8"))
        self.db = WeChatDB()
        self.sender = WxSender()
        info = self.db.get_self_info() or {}
        self.my_nick = info.get("nick_name") or info.get("nickname") or ""
        reply_cfg = self.cfg.get("reply") or {}
        self._sidecar = find_claude_sidecar()
        self._ai_timeout = float(reply_cfg.get("ai_timeout", 120))
        self._names: dict[str, str] = {}          # username -> 展示名
        self._cooldowns: dict[str, float] = {}    # (user|rule_id) -> 上次回复时间
        self._reply_times: list[float] = []       # 全局回复时间窗
        self._watchers: list[tuple[str, str, object]] = []
        self._last_welcome_tick = 0.0
        self._media_dir = str(Path(__file__).resolve().parent.parent / "media_cache")
        self._own_replies: list[str] = []  # 最近自动回复的内容哈希（防自触发循环）

    # ------------------------------------------------------------------ 名字解析
    def _resolve_user(self, name: str) -> Optional[str]:
        return resolve_user(self.db, name)

    def display_name(self, user: str) -> str:
        return self._names.get(user) or display_name(self.db, user)

    # ------------------------------------------------------------------ 启动
    def _check_wechat_version(self) -> None:
        """启动自检：预期微信版本不符时告警（自动更新会导致机器人失效）。"""
        wc = self.cfg.get("wechat") or {}
        expected = str(wc.get("expected_version") or "").strip()
        if not expected:
            return
        exe = str(wc.get("exe_path") or "")
        if not exe or not os.path.exists(exe):
            exe = _find_weixin_exe()
            if not exe:
                print("[bot] ⚠ 未找到微信客户端，跳过版本自检", flush=True)
                return
        actual = _file_version(exe)
        if not actual:
            print(f"[bot] ⚠ 无法读取微信版本: {exe}", flush=True)
            return
        if actual != expected:
            print(f"[bot] ⚠⚠ 微信版本已是 {actual}（预期 {expected}），"
                  "可能被自动更新，机器人功能随时失效！", flush=True)
        else:
            print(f"[bot] 微信版本自检通过: {actual}", flush=True)

    def run(self) -> None:
        self._check_wechat_version()
        listen = self.cfg.get("listen") or {}
        lst = Listener(self.db, interval=float(listen.get("interval", 1.0)))
        if listen.get("all"):
            lst.add_all(self._on_msg)
            print("[bot] 监听全部会话", flush=True)
        else:
            chats = listen.get("chats") or ["文件传输助手"]
            for name in chats:
                user = self._resolve_user(name)
                if not user:
                    print(f"[bot] ⚠ 找不到会话: {name}（先跑 `sessions` 看用户名）", flush=True)
                    continue
                self._names[user] = name
                lst.add_listener(user, self._on_msg)
                print(f"[bot] 监听: {name} ({user})", flush=True)
        self._setup_welcome()

        print(f"[bot] 账号: {self.my_nick or self.db.wxid}，Ctrl+C 退出", flush=True)
        lst.start()
        clean_interval = float((self.cfg.get("cleanup") or {}).get("interval", 600))
        last_clean = 0.0
        try:
            interval = max(3.0, float((self.cfg.get("welcome") or {}).get("interval", 10)))
            while True:
                now = time.time()
                if self._watchers and now - self._last_welcome_tick >= interval:
                    self._last_welcome_tick = now
                    self._welcome_tick()
                if now - last_clean >= clean_interval:
                    last_clean = now
                    removed = self.clean_sessions()
                    if removed:
                        print(f"[bot] 已清理 {removed} 个 AI 测试会话", flush=True)
                time.sleep(1.0)
        except KeyboardInterrupt:
            print("\n[bot] 正在停止…", flush=True)
        finally:
            lst.stop()
            lst.save_watermark(force=True)

    # ------------------------------------------------------------------ 收消息
    def _on_msg(self, msg: dict, _lst: Listener) -> None:
        user = msg.get("username") or ""
        content = (msg.get("content") or "").strip()
        if user.endswith("@chatroom"):
            m = _GROUP_PREFIX.match(content)
            if m:
                # 群消息正文形如 "wxid_xxx: 内容"，发送者 wxid 藏在前缀里
                if not msg.get("sender_username"):
                    msg = dict(msg, sender_username=m.group(1))
                content = content[m.end():].strip()
        if is_self(self.db, msg):
            # 自己账号默认跳过（防自问自答）；但带 CC 召唤的自己的消息允许触发，
            # 除非这条内容就是机器人刚自动发出的回复（防 AI 回复含 CC 形成循环）。
            if not self._is_cc_trigger(content) or self._is_own_reply(content):
                return
        if msg.get("type") != "文本" or not content:
            return

        reply_cfg = self.cfg.get("reply") or {}
        rules = reply_cfg.get("rules") or []
        display = self.display_name(user)
        for idx, rule in enumerate(rules):
            if not self._rule_matches(rule, user, display, content):
                continue
            key = f"{user}|{idx}"
            cooldown = float(rule.get("cooldown", reply_cfg.get("cooldown", 10)))
            now = time.time()
            if now - self._cooldowns.get(key, 0.0) < cooldown:
                continue
            if not self._rate_ok(reply_cfg):
                print(f"[bot] {display}: 触发规则{idx}但超过发送频率上限，跳过", flush=True)
                return
            if self._quiet_now(reply_cfg):
                print(f"[bot] {display}: 夜间静默时段（{reply_cfg.get('quiet_hours')}），跳过回复", flush=True)
                return
            reply = ""
            if rule.get("ai"):
                prompt = self._render(rule.get("ai_prompt", ""), msg, content, display)
                if prompt:
                    hist = self._history_context(user)
                    if hist:
                        prompt += ("\n\n【最近的群聊记录（来自本地微信数据库，时间升序）】\n"
                                   + hist
                                   + "\n【记录结束】如果对方问的是聊天内容/之前说过什么，"
                                     "请依据这份记录总结回答，不要编造记录里没有的事。")
                    media = self._collect_recent_media(user, msg.get("create_time"))
                    if media:
                        parts = ["\n\n【用户随消息发来的附件（已从微信本地数据库下载解密，请用 Read 工具读取）】"]
                        for rtype, p in media:
                            parts.append(f"- {rtype}: {p}")
                        parts.append("请先用 Read 工具读取这些附件再作答；"
                                     "只允许读取上面列出的文件，不要读取其他路径。")
                        prompt += "\n".join(parts)
                    print(f"[bot] {display}: AI 思考中（{content[:30]!r}）…", flush=True)
                    reply = self._ai_answer(prompt)
            if not reply:
                reply = self._render(rule.get("reply", ""), msg, content, display)
            if not reply:
                continue
            self._throttle(reply_cfg)
            ok, detail = self.sender.send_text(user, reply)
            self._cooldowns[key] = time.time()
            if ok:
                self._reply_times.append(time.time())
                self._remember_own_reply(reply)
                print(f"[bot] {display} ← {content[:40]!r} → 已回复", flush=True)
            else:
                print(f"[bot] {display}: 回复失败: {detail}", flush=True)
            return  # 一条消息只命中第一条规则

    def _rule_matches(self, rule: dict, user: str, display: str, content: str) -> bool:
        chat = rule.get("chat", "*")
        if chat not in ("*", None, user, display):
            return False
        if rule.get("require_at"):
            # @ 可能在消息开头、中间或末尾，全文包含即可；昵称未知时 fail-closed
            if not self.my_nick or f"@{self.my_nick}" not in content:
                return False
        mode = rule.get("match", "contains")
        kw = rule.get("keyword", "")
        try:
            if mode == "contains":
                return kw in content
            if mode == "exact":
                return content == kw
            if mode == "regex":
                return re.search(kw, content) is not None
        except re.error:
            return False
        return False

    def _rate_ok(self, reply_cfg: dict) -> bool:
        """全局发送保险丝：每分钟/每小时/每日上限（滚动窗口）。"""
        now = time.time()
        self._reply_times = [t for t in self._reply_times if now - t < 86400]
        checks = (
            (60, int(reply_cfg.get("max_replies_per_minute", 0) or 0)),
            (3600, int(reply_cfg.get("max_sends_per_hour", 0) or 0)),
            (86400, int(reply_cfg.get("max_sends_per_day", 0) or 0)),
        )
        for window, limit in checks:
            if limit > 0 and sum(1 for t in self._reply_times if now - t < window) >= limit:
                return False
        return True

    @staticmethod
    def _is_cc_trigger(content: str) -> bool:
        return bool(_CC_RE.search(content or ""))

    def _is_own_reply(self, content: str) -> bool:
        """这条内容是不是机器人刚自动发出的回复（按内容哈希识别）。"""
        key = hashlib.sha1((content or "").strip().encode("utf-8")).hexdigest()
        return key in self._own_replies

    def _remember_own_reply(self, text: str) -> None:
        key = hashlib.sha1((text or "").strip().encode("utf-8")).hexdigest()
        self._own_replies.append(key)
        if len(self._own_replies) > 50:
            del self._own_replies[:-50]

    def _quiet_now(self, reply_cfg: dict) -> bool:
        """夜间静默时段（如 "23:30-08:00"，支持跨天；空串=不启用）。"""
        spec = (reply_cfg.get("quiet_hours") or "").strip()
        if not spec:
            return False
        try:
            start_s, end_s = spec.split("-", 1)
            sh, sm = (int(x) for x in start_s.strip().split(":"))
            eh, em = (int(x) for x in end_s.strip().split(":"))
        except (ValueError, AttributeError):
            return False
        start, end = sh * 60 + sm, eh * 60 + em
        if start == end:
            return False
        lt = time.localtime()
        cur = lt.tm_hour * 60 + lt.tm_min
        if start < end:
            return start <= cur < end
        return cur >= start or cur < end

    def _throttle(self, reply_cfg: dict) -> None:
        """发送前节流：相邻自动发送间隔 ≥ min_send_interval × [1, 1+send_jitter]。"""
        base = float(reply_cfg.get("min_send_interval", 0) or 0)
        if base <= 0 or not self._reply_times:
            return
        jitter = max(0.0, float(reply_cfg.get("send_jitter", 0.3) or 0))
        target = base * random.uniform(1.0, 1.0 + jitter)
        delta = target - (time.time() - self._reply_times[-1])
        if delta > 0:
            time.sleep(delta)

    def _render(self, reply, msg: dict, content: str, chat_display: str) -> str:
        """渲染回复模板。reply 可以是字符串或模板列表（随机选一条）。

        可用变量：{name} 发送者昵称（群聊里是群名片/昵称）、{content} 消息正文
        （已去掉开头的 @我 前缀）、{chat} 会话名、{sender} 同 {name}（兼容旧写法）。
        """
        if isinstance(reply, (list, tuple)):
            template = random.choice(list(reply)) if reply else ""
        else:
            template = reply or ""
        sender_u = msg.get("sender_username") or ""
        name = ""
        if sender_u:
            try:
                name = self.db.get_nickname(sender_u) or ""
            except Exception:
                name = ""
        name = name or sender_u or "朋友"
        body = content
        if self.my_nick:
            body = body.replace(f"@{self.my_nick}", "").strip()
        body = re.sub(r"(?i)^cc\s+", "", body).strip()
        return (template
                .replace("{name}", name)
                .replace("{content}", body)
                .replace("{chat}", chat_display)
                .replace("{sender}", name)
                .strip())

    def clean_sessions(self, dry_run: bool = False) -> int:
        """删除 bot AI 调用在 CC-Haha 会话库里留下的会话文件，返回数量。

        判定：会话首条用户消息以某个 ai_prompt 的固定前缀开头（或命中
        cleanup.markers）。最近 2 分钟内写过的文件跳过，避免误伤正在写的会话。
        """
        cfg = self.cfg.get("cleanup") or {}
        if not cfg.get("enabled", True):
            return 0
        config_dir = (os.environ.get("CLAUDE_CONFIG_DIR")
                      or str(Path.home() / ".claude"))
        cwd = str(Path(__file__).resolve().parent.parent)
        proj_dir = Path(config_dir) / "projects" / re.sub(r"[^A-Za-z0-9]", "-", cwd)
        if not proj_dir.is_dir():
            return 0
        markers = [m for m in (cfg.get("markers") or []) if m]
        for rule in ((self.cfg.get("reply") or {}).get("rules") or []):
            prefix = (rule.get("ai_prompt") or "").split("{")[0].strip()
            if prefix:
                markers.append(prefix[:20])
        markers = list(dict.fromkeys(markers))
        if not markers:
            return 0
        removed = 0
        now = time.time()
        for f in proj_dir.glob("*.jsonl"):
            try:
                if now - f.stat().st_mtime < 120:
                    continue
                first = ""
                with open(f, encoding="utf-8", errors="replace") as fh:
                    for i, line in enumerate(fh):
                        if i > 30:
                            break
                        try:
                            rec = json.loads(line)
                        except Exception:
                            continue
                        if rec.get("type") == "user":
                            c = (rec.get("message") or {}).get("content")
                            if isinstance(c, list):
                                c = " ".join(x.get("text", "") for x in c
                                             if isinstance(x, dict))
                            first = c or ""
                            break
                if any(first.lstrip().startswith(m) for m in markers):
                    if not dry_run:
                        f.unlink()
                    removed += 1
            except OSError:
                continue
        return removed

    def _collect_recent_media(self, user: str, trigger_ts,
                              window: float = 120.0) -> list[tuple[str, str]]:
        """下载与触发消息时间接近（±window 秒）的图片/文件，供 AI 用 Read 分析。

        微信里媒体消息本身不带 @ 不会触发规则，所以这里以「@ 文本消息」为锚点，
        把前后两分钟内同会话的图片、文件解密下载到 media_cache/。
        """
        try:
            base_ts = float(trigger_ts or 0)
        except (TypeError, ValueError):
            return []
        if base_ts <= 0:
            return []
        try:
            rows = self.db.get_messages(user, limit=40)
        except Exception:
            return []
        out: list[tuple[str, str]] = []
        md = None
        for r in rows:
            rtype = r.get("type")
            if rtype not in ("图片", "文件/链接/卡片"):
                continue
            try:
                ts = float(r.get("create_time") or 0)
            except (TypeError, ValueError):
                continue
            if abs(ts - base_ts) > window:
                continue
            if md is None:
                try:
                    from wechatauto import MediaDownloader
                    md = MediaDownloader(self.db)
                    os.makedirs(self._media_dir, exist_ok=True)
                except Exception:
                    return []
            try:
                path = md.download_media(user, r.get("local_id"),
                                         save_dir=self._media_dir)
            except Exception as exc:
                print(f"[bot] 附件下载失败({rtype}): {exc}", flush=True)
                continue
            if path and os.path.exists(path):
                out.append((rtype, path))
                if len(out) >= 2:
                    break
        return out

    def _history_context(self, user: str, limit: int = 120, max_chars: int = 6000) -> str:
        """把会话最近的文本消息整理成带时间的转录（升序），作为 AI 上下文。"""
        try:
            rows = self.db.get_messages(user, limit=limit)
        except Exception:
            return ""
        is_group = user.endswith("@chatroom")
        lines = []
        for m in reversed(rows):
            mtype = m.get("type")
            c = (m.get("content") or "").strip()
            su = m.get("sender_username") or ""
            if is_group:
                mm = _GROUP_PREFIX.match(c)
                if mm:
                    if not su:
                        su = mm.group(1)
                    c = c[mm.end():].strip()
            if mtype != "文本":
                c = f"[{mtype}]"
            if not c:
                continue
            who = "我" if is_self(self.db, m) else (
                self.db.get_nickname(su) if su else "群友")
            ts = time.strftime("%m-%d %H:%M",
                               time.localtime(float(m.get("create_time") or 0)))
            lines.append(f"{ts} {who}: {c[:100]}")
        text = "\n".join(lines)
        return text[-max_chars:]

    def _ai_answer(self, prompt: str) -> str:
        """调用带登录态的 claude CLI（仅 WebSearch 工具）生成回答。失败返回 ''。"""
        if not self._sidecar:
            return ""
        root = os.environ.get("CLAUDE_APP_ROOT", "")
        try:
            r = subprocess.run(
                [self._sidecar, "cli", "--app-root", root, "-p", prompt,
                 "--no-session-persistence", "--allowedTools", "WebSearch,Read"],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
                timeout=self._ai_timeout, stdin=subprocess.DEVNULL,
                cwd=str(Path(__file__).resolve().parent.parent),
            )
        except (subprocess.TimeoutExpired, OSError) as exc:
            print(f"[bot] AI 调用失败: {exc}", flush=True)
            return ""
        if r.returncode != 0:
            print(f"[bot] AI 返回错误: {(r.stderr or '')[:120]}", flush=True)
            return ""
        text = (r.stdout or "").strip()
        text = re.split(r"\n\s*Sources?:", text)[0]
        text = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", text)
        text = re.sub(r"\*\*|__|`|#+\s", "", text)
        text = re.sub(r"\s+", " ", text).strip()
        return text[:280]

    # ------------------------------------------------------------------ 入群欢迎
    def _setup_welcome(self) -> None:
        w = self.cfg.get("welcome") or {}
        if not w.get("enabled"):
            return
        for gname in w.get("groups") or []:
            gid = self._resolve_user(gname)
            if not gid or not gid.endswith("@chatroom"):
                print(f"[bot] ⚠ 欢迎功能找不到群: {gname}", flush=True)
                continue
            watcher = self.db.get_group_member_watcher(gid)
            watcher.capture()
            self._watchers.append((gid, gname, watcher))
            print(f"[bot] 群成员监测: {gname}", flush=True)

    def _welcome_tick(self) -> None:
        template = (self.cfg.get("welcome") or {}).get("template", "欢迎 {name} 加入本群")
        for gid, gname, watcher in self._watchers:
            try:
                diff = watcher.poll()
            except Exception as exc:
                print(f"[bot] 群成员轮询失败 {gname}: {exc}", flush=True)
                continue
            joined = diff.get("joined") or []
            if not joined:
                continue
            names = []
            for u in joined:
                try:
                    names.append(self.db.get_nickname(u) or u)
                except Exception:
                    names.append(u)
            text = template.format(name="、".join(names))
            self._throttle(self.cfg.get("reply") or {})
            ok, detail = self.sender.send_text(gid, text)
            print(f"[bot] {gname} 新成员 {names}: {'已欢迎' if ok else '欢迎失败: ' + detail}", flush=True)
            if ok:
                self._reply_times.append(time.time())
                watcher.capture()  # 欢迎成功后推进基线，避免重复欢迎

    # ------------------------------------------------------------------ 发送（外部调用）
    def send(self, chat_name: str, text: str, verify_timeout: float = 20.0) -> bool:
        user = self._resolve_user(chat_name)
        if not user:
            print(f"找不到会话: {chat_name}", flush=True)
            return False
        ok, detail = self.sender.send_text(user, text)
        print(f"发送{'成功' if ok else '失败'}: {detail}", flush=True)
        if ok and verify_timeout > 0:
            deadline = time.time() + verify_timeout
            while time.time() < deadline:
                try:
                    rows = self.db.get_messages(user, limit=3)
                except Exception:
                    rows = []
                for r in rows:
                    if is_self(self.db, r) and text.strip() in (r.get("content") or ""):
                        print("数据库确认：消息已入库 ✔", flush=True)
                        return True
                time.sleep(1.5)
            print("⚠ 数据库暂时没查到这条消息（可能还没落盘）", flush=True)
        return ok

    def send_file(self, chat_name: str, file_path: str,
                  verify_timeout: float = 20.0) -> bool:
        """给会话发一个本地文件（走微信『发送文件』UI 链路）。"""
        user = self._resolve_user(chat_name)
        if not user:
            print(f"找不到会话: {chat_name}", flush=True)
            return False
        path = os.path.abspath(file_path)
        if not os.path.isfile(path):
            print(f"文件不存在: {path}", flush=True)
            return False
        ok, detail = self.sender.send_file(user, path)
        print(f"发送{'成功' if ok else '失败'}: {detail}", flush=True)
        if ok and verify_timeout > 0:
            filename = os.path.basename(path)
            deadline = time.time() + verify_timeout
            while time.time() < deadline:
                try:
                    rows = self.db.get_messages(user, limit=3)
                except Exception:
                    rows = []
                for r in rows:
                    if is_self(self.db, r) and filename in (r.get("content") or ""):
                        print("数据库确认：文件消息已入库 ✔", flush=True)
                        return True
                time.sleep(1.5)
            print("⚠ 数据库暂时没查到文件消息（可能还没落盘）", flush=True)
        return ok
