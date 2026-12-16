# -*- coding: utf-8 -*-
"""命令行入口。"""
from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

from wechatauto.db import Listener, WeChatDB

from .service import BotService, display_name, is_self, resolve_user


def _fmt_ts(ts: float) -> str:
    try:
        return time.strftime("%m-%d %H:%M:%S", time.localtime(float(ts)))
    except (TypeError, ValueError, OSError):
        return "?"


def _sender_label(db: WeChatDB, msg: dict) -> str:
    if is_self(db, msg):
        return "我"
    u = msg.get("sender_username") or ""
    return db.get_nickname(u) if u else str(msg.get("sender_id"))


def _print_msg(db: WeChatDB, msg: dict) -> None:
    print(f"[{_fmt_ts(msg.get('create_time'))}] {_sender_label(db, msg)} "
          f"({msg.get('type')}) {msg.get('content')}", flush=True)


def _need_user(db: WeChatDB, name: str) -> str:
    user = resolve_user(db, name)
    if not user:
        raise SystemExit(f"找不到会话: {name}（先用 sessions / groups 查看）")
    return user


def cmd_run(args: argparse.Namespace) -> None:
    BotService(args.config).run()


def cmd_sessions(args: argparse.Namespace) -> None:
    db = WeChatDB()
    for s in db.get_sessions(limit=args.limit):
        unread = f" [{s['unread']} 条未读]" if s.get("unread") else ""
        print(f"{s['username']}  | {_fmt_ts(s.get('last_time'))} | "
              f"{s.get('summary') or ''}{unread}", flush=True)


def cmd_groups(args: argparse.Namespace) -> None:
    db = WeChatDB()
    for g in db.get_groups():
        print(f"{g.get('name')}  | {g.get('member_count')} 人 | {g.get('username')}", flush=True)


def cmd_members(args: argparse.Namespace) -> None:
    db = WeChatDB()
    gid = _need_user(db, args.group)
    if not gid.endswith("@chatroom"):
        raise SystemExit(f"不是群聊: {args.group}")
    members = db.get_group_members(gid)
    print(f"{display_name(db, gid)} 共 {len(members)} 人", flush=True)
    for m in members:
        tags = []
        if m.get("is_owner"):
            tags.append("群主")
        if m.get("remark"):
            tags.append(f"备注:{m['remark']}")
        suffix = f"  ({'，'.join(tags)})" if tags else ""
        print(f"{m.get('nick_name') or m.get('username')}{suffix}  | {m.get('username')}", flush=True)


def cmd_messages(args: argparse.Namespace) -> None:
    db = WeChatDB()
    user = _need_user(db, args.chat)
    rows = db.get_messages(user, limit=args.limit)
    for m in reversed(rows):
        _print_msg(db, m)


def cmd_tail(args: argparse.Namespace) -> None:
    db = WeChatDB()
    user = _need_user(db, args.chat)
    print(f"== {display_name(db, user)} 最近消息 ==", flush=True)
    for m in reversed(db.get_messages(user, limit=args.limit)):
        _print_msg(db, m)
    print("== 实时监听中，Ctrl+C 退出 ==", flush=True)
    lst = Listener(db, interval=1.0)
    lst.add_listener(user, lambda msg, _lst: _print_msg(db, msg))
    lst.start()
    try:
        while True:
            time.sleep(1.0)
    except KeyboardInterrupt:
        pass
    finally:
        lst.stop()


def cmd_clean(args: argparse.Namespace) -> None:
    svc = BotService(args.config)
    n = svc.clean_sessions(dry_run=args.dry_run)
    verb = "将清理" if args.dry_run else "已清理"
    print(f"{verb} {n} 个 AI 调用产生的会话", flush=True)


def cmd_send(args: argparse.Namespace) -> None:
    svc = BotService(args.config)
    ok = svc.send(args.chat, args.text, verify_timeout=0 if args.no_verify else 20.0)
    raise SystemExit(0 if ok else 1)


def cmd_send_file(args: argparse.Namespace) -> None:
    svc = BotService(args.config)
    ok = svc.send_file(args.chat, args.path,
                       verify_timeout=0 if args.no_verify else 25.0)
    raise SystemExit(0 if ok else 1)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="imbot",
        description="微信个人号（桌面端）机器人：收发消息 / 自动回复 / 群管理",
    )
    sub = p.add_subparsers(dest="cmd", required=True)

    c = sub.add_parser("run", help="运行 bot：监听 + 自动回复 + 入群欢迎")
    c.add_argument("--config", default=str(Path("config.json")))
    c.set_defaults(func=cmd_run)

    c = sub.add_parser("sessions", help="列出会话")
    c.add_argument("--limit", type=int, default=30)
    c.set_defaults(func=cmd_sessions)

    c = sub.add_parser("groups", help="列出所有群")
    c.set_defaults(func=cmd_groups)

    c = sub.add_parser("members", help="列出群成员")
    c.add_argument("group", help="群名或群 wxid")
    c.set_defaults(func=cmd_members)

    c = sub.add_parser("messages", help="查看某会话最近消息")
    c.add_argument("chat", help="昵称/备注/群名")
    c.add_argument("--limit", type=int, default=20)
    c.set_defaults(func=cmd_messages)

    c = sub.add_parser("tail", help="实时监听某会话并打印")
    c.add_argument("chat")
    c.add_argument("--limit", type=int, default=10)
    c.set_defaults(func=cmd_tail)

    c = sub.add_parser("clean", help="清理 AI 调用残留的桌面端会话记录")
    c.add_argument("--config", default=str(Path("config.json")))
    c.add_argument("--dry-run", action="store_true", help="只统计不删除")
    c.set_defaults(func=cmd_clean)

    c = sub.add_parser("send", help="给某人/某群发文本（会驱动微信窗口）")
    c.add_argument("chat", help="昵称/备注/群名")
    c.add_argument("text", help="消息内容")
    c.add_argument("--no-verify", action="store_true", help="不查数据库确认")
    c.add_argument("--config", default=str(Path("config.json")))
    c.set_defaults(func=cmd_send)

    c = sub.add_parser("send-file", help="给某人/某群发文件（会驱动微信窗口）")
    c.add_argument("chat", help="昵称/备注/群名")
    c.add_argument("path", help="本地文件路径")
    c.add_argument("--no-verify", action="store_true", help="不查数据库确认")
    c.add_argument("--config", default=str(Path("config.json")))
    c.set_defaults(func=cmd_send_file)

    return p


def main(argv: list[str] | None = None) -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except AttributeError:
            pass
    args = build_parser().parse_args(argv)
    args.func(args)
