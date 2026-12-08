import json
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

import pytest
from sqlalchemy import select, text

import card_action
import db
import deadline_approval as approval
import feedback
import native_task
import notify
import repo
import worker
from models_db import DeadlineRequest, NotificationOutbox
from tests.helpers import DEADLINE, make_cmd, save_one

OWNER = "ou_zhangsan"
CREATOR = "ou_sender"
MANAGER = "ou_manager"
NOW = DEADLINE.replace(hour=17)


@pytest.fixture(autouse=True)
def fixed_time(monkeypatch):
    monkeypatch.setattr(db, "now", lambda: NOW)


def request(task, body="申请延期：11月20日20:00；原因：等待确认", sender=OWNER,
            message_id="om_extension", parent_id="om_001", chat_type="group"):
    return feedback.apply_feedback(make_cmd(
        text=body, sender_open_id=sender, message_id=message_id, parent_id=parent_id,
        sent_at=NOW, chat_type=chat_type,
    ))


def records(model):
    with db.session_scope() as session:
        return list(session.scalars(select(model)).all())


def test_reply_approval_invalidates_old_reminders_and_resyncs(task, monkeypatch):
    synced = []
    monkeypatch.setattr("calendar_sync.on_transition_async", lambda uid, action: synced.append((uid, action)))
    monkeypatch.setattr("card_sync.sync_async", lambda uid, version: synced.append((uid, version)))
    key = notify.due_key(task, OWNER)
    repo.enqueue_notification(key, OWNER, "{}", kind=notify.KIND_DUE, task_uid=task.uid)
    old_overdue = notify.overdue_key(task, NOW.date().isoformat(), OWNER)
    repo.enqueue_notification(old_overdue, OWNER, "{}", kind=notify.KIND_OVERDUE)
    assert request(task).ok
    assert request(task).ok
    assert len(records(DeadlineRequest)) == 1
    saved = records(DeadlineRequest)[0]
    assert (saved.old_deadline, saved.reason, saved.source_message_id) == (DEADLINE, "等待确认", "om_extension")
    assert repo.get_task(task.uid).deadline_at == DEADLINE
    pending_notice = next(row for row in records(NotificationOutbox) if row.kind == approval.REQUEST_NOTICE)
    button = json.loads(pending_notice.payload)["elements"][-1]["actions"][0]["value"]
    assert not card_action.process(button["act"], button["cid"], OWNER).ok
    assert card_action.process(button["act"], button["cid"], CREATOR).ok
    assert not card_action.process(button["act"], button["cid"], CREATOR).ok
    fresh = repo.get_task(task.uid)
    assert fresh.deadline_at == DEADLINE.replace(hour=20)
    assert (fresh.status, fresh.version) == (task.status, task.version + 1)
    assert synced == [(task.uid, fresh.version), (task.uid, "deadline_changed")]
    assert repo.list_task_logs(task.uid)[-1].operator_open_id == CREATOR
    outbox = {row.dedupe_key: row for row in records(NotificationOutbox)}
    assert outbox[key].status == outbox[old_overdue].status == "skipped"
    assert not worker._refresh_reminder(pending_notice, NOW)
    assert any(row.kind == approval.RESULT_NOTICE and row.receive_id == OWNER for row in outbox.values())
    assert {r.dedupe_key for r in notify.plan_due_reminders(NOW)} == {notify.due_key(fresh, OWNER)}
    previous = NOW - timedelta(minutes=1)
    overdue = notify.plan_overdue_reminders(NOW.replace(hour=21), {task.uid: previous})
    assert any(r.receive_id == OWNER and r.dedupe_key != old_overdue for r in overdue)


def test_private_reply_rejection_preserves_deadline_and_checks_approver(task, monkeypatch):
    monkeypatch.setenv("FEISHU_CHAT_MANAGER_BINDINGS", f"oc_001:{MANAGER},oc_other:ou_other")
    monkeypatch.setenv("AGENT_ADMIN_OPEN_IDS", "ou_admin")
    repo.register_task_card(task.uid, "om_card", OWNER, viewer_open_id=OWNER, version=task.version)
    assert request(task, parent_id="om_card", chat_type="p2p").ok
    saved = records(DeadlineRequest)[0]
    for actor in ("ou_admin", "ou_other", OWNER):
        assert not card_action.process(approval.REJECT, saved.uid, actor).ok
    assert card_action.process(approval.REJECT, saved.uid, MANAGER).ok
    fresh = repo.get_task(task.uid)
    assert (fresh.deadline_at, fresh.version) == (DEADLINE, task.version)
    assert records(DeadlineRequest)[0].decided_by == MANAGER
    assert request(task, message_id="om_second").ok


@pytest.mark.parametrize("body", ["想延到尽快；原因：等待确认", "延到11月20日16点；原因：等待确认",
                                  "申请延期：11月21日或11月22日；原因：等待确认", "延到11月21日",
                                  "延到11月21日25:00；原因：等待确认", "延到2026-11-31 15:00；原因：等待确认"])
def test_invalid_request_never_changes_deadline(task, body):
    assert not request(task, body=body).ok
    assert repo.get_task(task.uid).deadline_at == DEADLINE
    assert not records(DeadlineRequest)


def test_concurrent_decisions_only_apply_once(task, monkeypatch):
    monkeypatch.setenv("FEISHU_CHAT_MANAGER_BINDINGS", f"oc_001:{MANAGER}")
    assert request(task).ok
    uid = records(DeadlineRequest)[0].uid
    with ThreadPoolExecutor(max_workers=2) as pool:
        decisions = list(pool.map(lambda who: approval.decide(uid, who, approve=True), [CREATOR, MANAGER]))
    assert sum(result[0] for result in decisions) == 1
    assert repo.get_task(task.uid).version == task.version + 1


def test_closed_task_invalidates_request(task):
    assert request(task).ok
    assert repo.transition_task(task.uid, "cancel", CREATOR, note="不再需要").ok
    saved = records(DeadlineRequest)[0]
    assert not card_action.process(approval.APPROVE, saved.uid, CREATOR).ok
    assert records(DeadlineRequest)[0].status == "expired"
    assert repo.get_task(task.uid).deadline_at == DEADLINE


def test_old_database_gains_approval_schema(task):
    with db.get_engine().begin() as connection:
        connection.execute(text("DROP TABLE deadline_request"))
        connection.execute(text("ALTER TABLE task DROP COLUMN deadline_changed_at"))
    db.init_db()
    db.init_db()
    assert repo.get_task(task.uid).deadline_at == DEADLINE
    assert request(task, body="延期到2026-12-3 18:00；原因：等待确认").ok
    assert records(DeadlineRequest)[0].new_deadline == DEADLINE.replace(month=12, day=3)


def test_outbox_failure_rolls_back_approval(task, monkeypatch):
    assert request(task).ok
    uid = records(DeadlineRequest)[0].uid

    def fail(*args, **kwargs):
        raise RuntimeError("outbox is unavailable")

    monkeypatch.setattr(repo, "enqueue_notification", fail)
    with pytest.raises(RuntimeError, match="outbox is unavailable"):
        approval.decide(uid, CREATOR, approve=True)
    assert repo.get_task(task.uid).deadline_at == DEADLINE
    assert records(DeadlineRequest)[0].status == "pending"


def test_worker_patches_existing_native_task(database, monkeypatch):
    monkeypatch.setenv("FEISHU_NATIVE_TASK_ENABLED", "1")
    task = repo.confirm_candidate(save_one().uid, CREATOR)
    creation = records(NotificationOutbox)[0]
    repo.mark_notification_sent(creation.uid, external_id="native-guid")
    assert request(task).ok
    assert approval.decide(records(DeadlineRequest)[0].uid, CREATOR, approve=True)[0]
    requests = []

    def api(method, path, **kwargs):
        requests.append((method, path, kwargs["body"]))
        return True, {}, ""

    monkeypatch.setattr(native_task, "_request", api)
    worker.drain_outbox(NOW, sender=lambda row: True)
    expected = str(int(DEADLINE.replace(hour=20).timestamp() * 1000))
    assert requests == [("PATCH", "/task/v2/tasks/native-guid", {
        "task": {"due": {"timestamp": expected, "is_all_day": False}}, "update_fields": ["due"],
    })]
