"""延期申请、审批及发件箱投递。只有人工审批可以修改正式期限。"""

from uuid import uuid4

from sqlalchemy import or_, select, text, update

import cards
import db
import native_task
import permissions
import repo
from models_db import DeadlineRequest, NotificationOutbox, Task, TaskStatusLog
from models_db import NOTIFY_PENDING, NOTIFY_SKIPPED, TASK_NEEDS_INFO, TASK_TERMINAL

APPROVE = "deadline_approve"
REJECT = "deadline_reject"
REQUEST_NOTICE = "deadline_request"
RESULT_NOTICE = "deadline_result"
LABELS = {"pending": "待审批", "approved": "已批准", "rejected": "已拒绝", "expired": "已失效"}


def eligible(task) -> bool:
    return task.deadline_at is not None and task.status not in (*TASK_TERMINAL, TASK_NEEDS_INFO)


def _approvers(task, requester):
    candidates = [task.creator_open_id, *sorted(permissions.chat_managers(task.chat_id))]
    return [person for person in dict.fromkeys(candidates) if person and person != requester]


def _active(request, task, current):
    return (eligible(task) and request.old_deadline == task.deadline_at
            and request.new_deadline > current and request.requester_open_id in task.owner_open_ids)


def _card(request, task, *, actionable=False):
    fields = [task.title, f"任务编号 {task.uid[:8]}",
              f"原截止时间 {request.old_deadline:%Y-%m-%d %H:%M}",
              f"申请截止时间 {request.new_deadline:%Y-%m-%d %H:%M}", f"原因 {request.reason}"]
    if request.status == "rejected":
        fields.append("原截止时间继续有效。")
    elements = [{"tag": "div", "text": {"tag": "plain_text", "content": item}} for item in fields]
    elements.append({"tag": "div", "text": cards._md(f"申请人 {cards.at(request.requester_open_id)}")})
    if actionable:
        elements.append({"tag": "action", "actions": [
            cards._button("批准延期", "primary", APPROVE, cid=request.uid),
            cards._button("拒绝延期", "danger", REJECT, cid=request.uid),
        ]})
    return {
        "config": {"wide_screen_mode": True, "update_multi": True},
        "header": {"template": "blue", "title": {
            "tag": "plain_text", "content": f"延期申请 · {LABELS[request.status]}",
        }},
        "elements": elements,
    }


def _queue(session, request, task, recipients, kind, current):
    payload = cards.card_to_content(_card(request, task, actionable=kind == REQUEST_NOTICE))
    for person in recipients:
        repo.enqueue_notification(f"{kind}:{request.uid}:{person}", person, payload,
                                  kind=kind, scheduled_at=current, session=session)


def submit(task_uid, requester, proposed, reason, source_message_id):
    reason = reason.strip()
    if not proposed.ok or not reason or not source_message_id:
        return False, "请填写可解析的新截止时间和延期原因。" + cards.DEADLINE_REQUEST_HINT

    with db.session_scope() as session:
        session.execute(text("BEGIN IMMEDIATE"))
        current = db.now()
        task = session.scalar(select(Task).where(Task.uid == task_uid))
        if (task is None or not permissions.chat_enabled(task.chat_id)
                or not permissions.can(task, requester, "request_deadline")):
            return False, "当前账号无权申请该任务延期。"
        duplicate = session.scalar(select(DeadlineRequest).where(
            DeadlineRequest.source_message_id == source_message_id,
        ))
        if duplicate is not None:
            return True, f"这条消息已登记过延期申请，当前{LABELS[duplicate.status]}。"
        if not eligible(task):
            return False, "只有已设截止时间且未结束的任务可以申请延期。"
        if proposed.deadline_at <= max(task.deadline_at, current):
            return False, "新截止时间必须晚于原截止时间，并且尚未到期。"
        approvers = _approvers(task, requester)
        if not approvers:
            return False, "该任务需要由另一位发起人或本群项目经理审批。"
        existing = session.scalar(select(DeadlineRequest).where(
            DeadlineRequest.task_id == task.id, DeadlineRequest.status == "pending",
        ))
        if existing is not None:
            if _active(existing, task, current):
                return False, "这条任务已有待审批的延期申请。"
            existing.status = "expired"
            existing.decided_at = current
            session.flush()
        request = DeadlineRequest(uid=uuid4().hex, task_id=task.id, source_message_id=source_message_id,
                                  requester_open_id=requester, old_deadline=task.deadline_at,
                                  new_deadline=proposed.deadline_at, deadline_text=proposed.raw[:64],
                                  reason=reason[:1000], status="pending", created_at=current)
        session.add(request)
        _queue(session, request, task, approvers, REQUEST_NOTICE, current)

    default_time = "（含默认时间）" if proposed.assumed else ""
    return True, f"已申请延期至 {proposed.deadline_at:%Y-%m-%d %H:%M}{default_time}，审批前原期限有效。"


def _invalidate_reminders(session, task, current):
    outbox = NotificationOutbox
    session.execute(update(outbox).where(
        outbox.status == NOTIFY_PENDING, outbox.kind.in_(("due_24h", "overdue")),
        or_(outbox.task_uid == task.uid, outbox.dedupe_key.startswith(f"DUE_24H:{task.uid}:"),
            outbox.dedupe_key.startswith(f"OVERDUE:{task.uid}:")),
    ).values(status=NOTIFY_SKIPPED, last_error="任务状态或提醒条件已改变", updated_at=current))


def decide(request_uid, actor, *, approve):
    with db.session_scope() as session:
        session.execute(text("BEGIN IMMEDIATE"))
        current = db.now()
        request = session.get(DeadlineRequest, request_uid)
        task = session.get(Task, request.task_id) if request else None
        if (task is None or not permissions.chat_enabled(task.chat_id)
                or not permissions.can(task, actor, "decide_deadline")
                or actor == request.requester_open_id):
            return False, "当前账号无权审批这条延期申请。", None
        if request.status != "pending":
            return False, f"申请{LABELS[request.status]}。", _card(request, task)
        if not _active(request, task, current):
            request.status = "expired"
            request.decided_at = current
            return False, "申请已失效，请核对任务状态和截止时间。", _card(request, task)

        request.status = "approved" if approve else "rejected"
        request.decided_at = current
        request.decided_by = actor
        if approve:
            task.deadline_at = request.new_deadline
            task.deadline_text = request.deadline_text
            task.deadline_changed_at = current
            task.version += 1
            task.updated_at = current
            session.add(TaskStatusLog(
                task_id=task.id, from_status=task.status, to_status=task.status, operator_open_id=actor,
                task_version=task.version,
                reason=f"批准延期：{request.old_deadline.isoformat()} → {request.new_deadline.isoformat()}。{request.reason}",
                created_at=current,
            ))
            _invalidate_reminders(session, task, current)
            native_task.queue_deadline_update(session, task, current)
        recipients = dict.fromkeys([request.requester_open_id, *task.owner_open_ids])
        _queue(session, request, task, recipients, RESULT_NOTICE, current)
        card = _card(request, task)

    if approve:
        repo.sync_task_views(task.uid, task.version, "deadline_changed")
    return True, f"申请{LABELS[request.status]}。", card


def valid_delivery(row, current):
    parts = row.dedupe_key.split(":", 2)
    if (len(parts) != 3 or parts[0] != row.kind or parts[2] != row.receive_id
            or row.receive_id_type != "open_id"):
        return False
    _, request_uid, _ = parts
    with db.session_scope() as session:
        request = session.get(DeadlineRequest, request_uid)
        task = session.get(Task, request.task_id) if request else None
        if task is None or not permissions.chat_enabled(task.chat_id):
            return False
        if row.kind == REQUEST_NOTICE:
            return (request.status == "pending" and _active(request, task, current)
                    and row.receive_id in _approvers(task, request.requester_open_id))
        return (request.status in ("approved", "rejected")
                and row.receive_id in {*task.owner_open_ids, request.requester_open_id})
