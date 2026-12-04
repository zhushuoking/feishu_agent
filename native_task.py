"""通过发件箱将建单、截止时间变更和取消同步到飞书任务中心。"""

import json
import os
import re
from datetime import timedelta

from sqlalchemy import select

import db
import permissions
from calendar_api import _request
from models_db import NOTIFY_PENDING, TASK_CANCELLED, TASK_TERMINAL, NotificationOutbox

KIND = "native_task_create"
DEADLINE_KIND = "native_task_deadline"
CANCEL_KIND = "native_task_cancel"
TASK_NOT_FOUND = 1470404
RETRY_DELAY = timedelta(minutes=1)
# 飞书创建成功后的 client_token 有效期为 5 分钟，预留请求耗时。
RETRY_WINDOW = timedelta(minutes=4)


def enabled() -> bool:
    return os.getenv("FEISHU_NATIVE_TASK_ENABLED", "0").strip() == "1"


def creation_record(session, task_uid):
    return session.scalar(select(NotificationOutbox).where(
        NotificationOutbox.dedupe_key == f"{KIND}:{task_uid}",
    ))


def queue_deadline_update(session, task, current):
    import repo

    if creation_record(session, task.uid) is not None:
        repo.enqueue_notification(f"{DEADLINE_KIND}:{task.uid}:v{task.version}", task.chat_id, "{}",
                                  kind=DEADLINE_KIND, receive_id_type="chat_id", task_uid=task.uid,
                                  scheduled_at=current, session=session)


def queue_cancellation(session, task, current):
    import repo

    if creation_record(session, task.uid) is not None:
        repo.enqueue_notification(f"{CANCEL_KIND}:{task.uid}", task.chat_id, "{}",
                                  kind=CANCEL_KIND, receive_id_type="chat_id", task_uid=task.uid,
                                  task_version=task.version, scheduled_at=current, session=session)


def _due(deadline):
    return {"timestamp": str(int(deadline.timestamp() * 1000)), "is_all_day": False}


def serialize_payload(task) -> str:
    details = [task.description] if task.description else []
    if task.deliverable:
        details.append(f"交付物：{task.deliverable}")
    if task.acceptance_criteria:
        details.append(f"验收标准：{task.acceptance_criteria}")
    priority = "紧急" if task.priority == "urgent" else "普通"
    details.extend([f"优先级：{priority}", f"任务编号：{task.uid}"])
    body = {
        "summary": task.title,
        "description": "\n\n".join(details),
        "client_token": task.uid,
        "members": [
            {"type": "user", "role": "assignee", "id": owner}
            for owner in dict.fromkeys(task.owner_open_ids)
        ],
    }
    if task.creator_open_id and task.creator_open_id not in task.owner_open_ids:
        body["members"].append({
            "type": "user", "role": "follower", "id": task.creator_open_id,
        })
    if task.deadline_at is not None:
        body["due"] = _due(task.deadline_at)
    return json.dumps(body, ensure_ascii=False)


def deliver(row) -> str:
    """Worker 持有投递锁时调用。返回该条投递的统计类别。"""
    import repo

    task = repo.get_task(row.task_uid)
    if (task is None or not task.owner_open_ids
            or not permissions.chat_enabled(task.chat_id)):
        repo.mark_notification_skipped(row.uid, "任务或所在群已不符合原生任务创建条件")
        return "skipped"

    # 取消与创建响应可能交错。仅对已尝试的请求在幂等窗口内恢复 GUID，供取消投递使用。
    recovering = task.status == TASK_CANCELLED and row.first_attempt_at is not None
    if task.status in TASK_TERMINAL and not recovering:
        repo.mark_notification_skipped(row.uid, "任务已结束")
        return "skipped"

    now = db.now()
    first_attempt = row.first_attempt_at or now
    if now >= first_attempt + RETRY_WINDOW:
        error = "已超过安全重试窗口，请在飞书任务中心核对是否已创建"
        repo.mark_notification_failed(row.uid, error, max_attempts=1)
        print(f"[NATIVE TASK] {row.task_uid} {error}")
        return "failed"

    if row.first_attempt_at is None:
        repo.note_notification_attempt(row.uid, first_attempt)
    try:
        ok, data, error = _request(
            "POST", "/task/v2/tasks", params={"user_id_type": "open_id"},
            body=json.loads(row.payload),
        )
        guid = (data.get("task") or {}).get("guid") if ok else None
    except Exception as exc:
        guid, error = None, type(exc).__name__

    if guid:
        repo.mark_notification_sent(row.uid, external_id=guid)
        print(f"[NATIVE TASK] {row.task_uid} 已同步 guid={guid}")
        return "sent"

    response = re.match(r"HTTP (\d+) code=(-?\d+)", error or "")
    permanent = False
    if response:
        status, code = map(int, response.groups())
        permanent = (400 <= status < 500 and status not in (408, 429)
                     and code != 1470422)
        error = response.group()
    retry_at = db.now() + RETRY_DELAY
    max_attempts = 1 if permanent or retry_at >= first_attempt + RETRY_WINDOW else 3
    error = error or "飞书响应缺少原生任务 GUID"
    status = repo.mark_notification_failed(row.uid, error, max_attempts, retry_at=retry_at)
    print(f"[NATIVE TASK] {row.task_uid} 第 {row.attempts + 1} 次失败：{error} → {status}")
    return "failed"


def deliver_deadline(row) -> str:
    import repo

    task = repo.get_task(row.task_uid)
    if (task is None or task.status == TASK_CANCELLED or task.deadline_at is None
            or not permissions.chat_enabled(task.chat_id)):
        repo.mark_notification_skipped(row.uid, "任务或群已不符合原生任务同步条件")
        return "skipped"

    with db.session_scope() as session:
        creation = creation_record(session, task.uid)
    if creation is None or (not creation.external_id and creation.status != NOTIFY_PENDING):
        repo.mark_notification_skipped(row.uid, "没有可更新的原生任务映射")
        return "skipped"

    retry_at = db.now() + RETRY_DELAY
    if not creation.external_id:
        retry_at = max(retry_at, creation.scheduled_at + RETRY_DELAY)
        repo.mark_notification_failed(row.uid, "等待原生任务创建完成", max_attempts=6, retry_at=retry_at)
        return "failed"

    try:
        ok, _, error = _request(
            "PATCH", f"/task/v2/tasks/{creation.external_id}", params={"user_id_type": "open_id"},
            body={"task": {"due": _due(task.deadline_at)}, "update_fields": ["due"]},
        )
    except Exception as exc:
        ok, error = False, type(exc).__name__
    if ok:
        repo.mark_notification_sent(row.uid)
        return "sent"
    repo.mark_notification_failed(row.uid, error or "原生任务期限更新失败", retry_at=retry_at)
    return "failed"


def deliver_cancellation(row) -> str:
    import repo

    task = repo.get_task(row.task_uid)
    if task is None or task.status != TASK_CANCELLED or not permissions.chat_enabled(task.chat_id):
        repo.mark_notification_skipped(row.uid, "任务或群已不符合原生任务取消同步条件")
        return "skipped"

    with db.session_scope() as session:
        creation = creation_record(session, task.uid)
    if creation is None:
        repo.mark_notification_skipped(row.uid, "没有原生任务创建记录")
        return "skipped"

    retry_at = db.now() + RETRY_DELAY
    if not creation.external_id:
        if creation.status == NOTIFY_PENDING:
            retry_at = max(retry_at, creation.scheduled_at + RETRY_DELAY)
            repo.mark_notification_failed(row.uid, "等待原生任务创建结果", max_attempts=6, retry_at=retry_at)
            return "failed"
        if creation.first_attempt_at is not None:
            repo.mark_notification_failed(row.uid, "原生任务创建结果未知，请在飞书任务中心核对", max_attempts=1)
            return "failed"
        repo.mark_notification_skipped(row.uid, "原生任务未创建")
        return "skipped"

    try:
        ok, _, error = _request(
            "DELETE", f"/task/v2/tasks/{creation.external_id}", accepted_codes=(TASK_NOT_FOUND,),
        )
    except Exception as exc:
        ok, error = False, type(exc).__name__
    if ok:
        repo.mark_notification_sent(row.uid)
        return "sent"
    repo.mark_notification_failed(row.uid, error or "原生任务取消同步失败", retry_at=retry_at)
    return "failed"


DELIVERIES = {KIND: deliver, DEADLINE_KIND: deliver_deadline, CANCEL_KIND: deliver_cancellation}
KINDS = tuple(DELIVERIES)
