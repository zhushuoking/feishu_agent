"""Weekly snapshots and manager-approved group delivery."""

from datetime import datetime, time, timedelta
import os
import uuid

from sqlalchemy import or_, select, update
from sqlalchemy.dialects.sqlite import insert

import cards
import db
from models import TZ_SHANGHAI
from models_db import (
    NOTIFY_SENT, TASK_BLOCKED, TASK_DONE, TASK_IN_PROGRESS, TASK_NEEDS_INFO,
    TASK_TODO, NotificationOutbox, Task, WeeklyReport,
)
import permissions


PREVIEW = "weekly_preview"
PUBLISH = "weekly_publish"
APPROVE = "weekly_approve"
REJECT = "weekly_reject"
SECTIONS = ("上周完成", "当前逾期", "本周到期", "阻塞", "待补充")
ACTIVE = (TASK_TODO, TASK_IN_PROGRESS, TASK_BLOCKED)
MAX_LISTED = 5


def enabled():
    return os.getenv("WEEKLY_REPORT_ENABLED", "0").strip() == "1"


def week_start(now: datetime) -> datetime:
    day = now.astimezone(TZ_SHANGHAI).date()
    return datetime.combine(day - timedelta(days=day.weekday()), time(), TZ_SHANGHAI)


def _snapshot(session, chat, start, now):
    previous = start - timedelta(days=7)
    end = start + timedelta(days=7)
    tasks = session.execute(
        select(Task.title, Task.status, Task.deadline_at, Task.completed_at).where(
            Task.chat_id == chat,
            or_(Task.status.in_((*ACTIVE, TASK_NEEDS_INFO)),
                (Task.status == TASK_DONE) & (Task.completed_at >= previous)
                & (Task.completed_at < start)),
        ).order_by(Task.deadline_at, Task.id)
    )
    sections = {name: {"count": 0, "titles": []} for name in SECTIONS}
    for title, status, deadline, completed in tasks:
        matches = (
            status == TASK_DONE and completed is not None and previous <= completed < start,
            status in ACTIVE and deadline is not None and deadline < now,
            status in ACTIVE and deadline is not None and start <= deadline < end,
            status == TASK_BLOCKED,
            status == TASK_NEEDS_INFO,
        )
        for name, matches_section in zip(SECTIONS, matches):
            if matches_section:
                section = sections[name]
                section["count"] += 1
                if len(section["titles"]) < MAX_LISTED:
                    section["titles"].append(" ".join(title.split())[:120])
    return sections


def _card(report, preview=False):
    def text(content):
        return {"tag": "plain_text", "content": content}

    elements = [{"tag": "div", "text": text(f"统计时间 {report.created_at:%Y-%m-%d %H:%M}")}]
    if preview:
        elements.append({"tag": "div", "text": text(f"发送目标群 {report.chat_id}")})
    for name in SECTIONS:
        section = report.snapshot[name]
        lines = [f"{name} · {section['count']} 条", *(f"• {title}" for title in section["titles"])]
        if section["count"] > len(section["titles"]):
            lines.append(f"另有 {section['count'] - len(section['titles'])} 条")
        elements.append({"tag": "div", "text": text("\n".join(lines))})
    if preview:
        elements.append({"tag": "action", "actions": [
            {"tag": "button", "text": text("确认发送"), "type": "primary",
             "value": {"act": APPROVE, "cid": report.uid}},
            {"tag": "button", "text": text("本周不发送"), "type": "default",
             "value": {"act": REJECT, "cid": report.uid}},
        ]})
    return {
        "config": {"wide_screen_mode": True},
        "header": {"template": "blue",
                   "title": text(f"{'周报预览' if preview else '项目周报'} · {report.week_start} 当周")},
        "elements": elements,
    }


def _key(kind, uid, recipient):
    return f"{kind}:{uid}:{recipient}"


def _queue(session, report, kind, recipient, now):
    preview = kind == PREVIEW
    session.execute(insert(NotificationOutbox).values(
        uid=uuid.uuid4().hex, dedupe_key=_key(kind, report.uid, recipient),
        kind=kind, receive_id=recipient, receive_id_type="open_id" if preview else "chat_id",
        payload=cards.card_to_content(_card(report, preview=preview)),
        scheduled_at=now, created_at=now, updated_at=now,
    ).on_conflict_do_nothing(index_elements=["dedupe_key"]))


def plan(now, dry_run=False):
    """从周一 09:30 开始补扫当前周，周报和预览同一事务保存。"""
    if not enabled():
        return 0
    import notify

    now = now.astimezone(TZ_SHANGHAI)
    start = week_start(now)
    if now < start + timedelta(hours=9, minutes=30) or notify.in_quiet_hours(now):
        return 0
    week = start.date().isoformat()
    created = 0
    for chat in sorted(permissions.enabled_chat_ids()):
        managers = sorted(permissions.chat_managers(chat))
        if not managers:
            continue
        with db.session_scope() as session:
            report = session.scalar(select(WeeklyReport).where(
                WeeklyReport.chat_id == chat, WeeklyReport.week_start == week,
            ))
            if report is None:
                if dry_run:
                    created += 1
                    continue
                uid = uuid.uuid4().hex
                inserted = session.execute(insert(WeeklyReport).values(
                    uid=uid, chat_id=chat, week_start=week, created_at=now,
                    snapshot=_snapshot(session, chat, start, now),
                ).on_conflict_do_nothing(index_elements=["chat_id", "week_start"]))
                if not inserted.rowcount:
                    continue
                report = session.get(WeeklyReport, uid)
                created += 1
            if report.status == "pending" and not dry_run:
                preview_keys = {_key(PREVIEW, report.uid, manager) for manager in managers}
                queued = set(session.scalars(select(NotificationOutbox.dedupe_key).where(
                    NotificationOutbox.dedupe_key.in_(preview_keys),
                )))
                for manager in managers:
                    if _key(PREVIEW, report.uid, manager) in queued:
                        continue
                    _queue(session, report, PREVIEW, manager, now)
    return created


def decide(uid, operator, approve, now=None):
    now = now or db.now()
    with db.session_scope() as session:
        report = session.get(WeeklyReport, uid)
        if not enabled() or report is None or report.week_start != week_start(now).date().isoformat():
            return False, "这份周报当前不可处理"
        if not permissions.chat_enabled(report.chat_id) or operator not in permissions.chat_managers(report.chat_id):
            return False, "只有本群项目经理可以处理这份周报"
        delivered = session.scalar(select(NotificationOutbox.uid).where(
            NotificationOutbox.dedupe_key == _key(PREVIEW, uid, operator),
            NotificationOutbox.status == NOTIFY_SENT,
        ))
        if delivered is None:
            return False, "请在机器人发给你的周报预览里操作"
        result = session.execute(update(WeeklyReport).where(
            WeeklyReport.uid == uid, WeeklyReport.status == "pending",
        ).values(status="approved" if approve else "rejected",
                 operator_open_id=operator, decided_at=now))
        if not result.rowcount:
            return False, "本周周报已处理"
        if approve:
            _queue(session, report, PUBLISH, report.chat_id, now)
            return True, "已确认，周报等待发送到项目群"
        return True, "已记录，本周周报不发送"


def valid_delivery(row, now):
    _, separator, tail = row.dedupe_key.partition(":")
    if not separator or not enabled():
        return False
    uid, _, _ = tail.partition(":")
    with db.session_scope() as session:
        report = session.get(WeeklyReport, uid)
        if (report is None or report.week_start != week_start(now).date().isoformat()
                or not permissions.chat_enabled(report.chat_id)):
            return False
        managers = permissions.chat_managers(report.chat_id)
        if row.kind == PREVIEW:
            return (report.status == "pending" and row.receive_id_type == "open_id"
                    and row.receive_id in managers
                    and row.dedupe_key == _key(PREVIEW, report.uid, row.receive_id))
        return (report.status == "approved" and report.operator_open_id in managers
                and row.receive_id_type == "chat_id" and row.receive_id == report.chat_id
                and row.dedupe_key == _key(PUBLISH, report.uid, report.chat_id))
