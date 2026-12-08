import json
from datetime import timedelta
from unittest.mock import Mock

import pytest
from sqlalchemy import select, update

import db
import native_task
import repo
import worker
from models_db import NotificationOutbox, TASK_CANCELLED, Task
from tests.helpers import make_cmd, make_recognition, save_one


def outbox_row():
    with db.session_scope() as session:
        return session.scalars(select(NotificationOutbox)).one_or_none()


def test_native_task_recovers_pending_creation_after_restart(database, monkeypatch):
    now = db.now().replace(hour=10, microsecond=0)
    monkeypatch.setattr(db, "now", lambda: now)
    monkeypatch.setenv("FEISHU_NATIVE_TASK_ENABLED", "1")
    request = Mock(side_effect=[
        (False, {}, "HTTP 500 code=1470422 msg=request is processing"),
        (True, {"task": {"guid": "native-guid"}}, ""),
    ])
    monkeypatch.setattr(native_task, "_request", request)

    candidate = save_one()
    task = repo.confirm_candidate(candidate.uid, "ou_sender")
    assert repo.confirm_candidate(candidate.uid, "ou_sender") is None
    pending = outbox_row()
    assert pending.task_uid == task.uid
    payload = json.loads(pending.payload)
    assert payload["client_token"] == task.uid
    assert payload["due"]["timestamp"] == str(int(task.deadline_at.timestamp() * 1000))
    assert [member["role"] for member in payload["members"]] == ["assignee", "follower"]
    request.assert_not_called()

    assert worker.drain_outbox(now, dry_run=True)["sent"] == 0
    assert outbox_row().first_attempt_at is None
    assert worker.drain_outbox(now)["failed"] == 1
    pending = outbox_row()
    assert pending.first_attempt_at == now
    assert pending.scheduled_at == now + native_task.RETRY_DELAY
    assert worker.drain_outbox(now)["failed"] == 0

    db.get_engine().dispose()
    db.configure(database)
    now += native_task.RETRY_DELAY
    assert worker.drain_outbox(now)["sent"] == 1
    assert worker.drain_outbox(now)["sent"] == 0
    assert request.call_args_list[0] == request.call_args_list[1]
    assert outbox_row().external_id == "native-guid"
    assert outbox_row().last_error is None


def test_native_task_outbox_failure_rolls_back_confirmation(database, monkeypatch):
    monkeypatch.setenv("FEISHU_NATIVE_TASK_ENABLED", "1")
    monkeypatch.setattr(native_task, "serialize_payload", Mock(side_effect=ValueError("payload")))
    candidate = save_one()

    with pytest.raises(ValueError, match="payload"):
        repo.confirm_candidate(candidate.uid, "ou_sender")

    assert repo.get_candidate(candidate.uid).status == "pending"
    assert repo.count_tasks() == 0
    assert outbox_row() is None


def test_expired_idempotency_window_stops_replay(database, monkeypatch):
    now = db.now().replace(hour=10)
    monkeypatch.setattr(db, "now", lambda: now)
    monkeypatch.setenv("FEISHU_NATIVE_TASK_ENABLED", "1")
    request = Mock()
    monkeypatch.setattr(native_task, "_request", request)
    candidate = save_one()
    repo.confirm_candidate(candidate.uid, "ou_sender")

    # 模拟飞书可能已创建，但 Worker 未写入响应就退出。
    repo.note_notification_attempt(outbox_row().uid, now)
    now += native_task.RETRY_WINDOW
    assert worker.drain_outbox(now)["failed"] == 1
    assert outbox_row().status == "failed"
    request.assert_not_called()


def test_native_task_skips_cancelled_task_and_pauses_when_disabled(database, monkeypatch):
    now = db.now().replace(hour=10)
    monkeypatch.setattr(db, "now", lambda: now)
    monkeypatch.setenv("FEISHU_NATIVE_TASK_ENABLED", "1")
    request = Mock()
    monkeypatch.setattr(native_task, "_request", request)
    candidate = save_one()
    task = repo.confirm_candidate(candidate.uid, "ou_sender")
    with db.session_scope() as session:
        session.execute(update(Task).where(Task.uid == task.uid).values(status=TASK_CANCELLED))

    monkeypatch.setenv("FEISHU_NATIVE_TASK_ENABLED", "0")
    assert worker.drain_outbox(now)["skipped"] == 0
    assert outbox_row().status == "pending"
    monkeypatch.setenv("FEISHU_NATIVE_TASK_ENABLED", "1")
    assert worker.drain_outbox(now)["skipped"] == 1
    assert outbox_row().status == "skipped"
    request.assert_not_called()


@pytest.mark.parametrize("create_before_supplement", [True, False])
def test_supplement_updates_native_task_deadline(database, monkeypatch, create_before_supplement):
    now = db.now().replace(hour=10, microsecond=0)
    monkeypatch.setattr(db, "now", lambda: now)
    monkeypatch.setenv("FEISHU_NATIVE_TASK_ENABLED", "1")
    request = Mock(side_effect=[(True, {"task": {"guid": "native-guid"}}, ""), (True, {}, "")])
    monkeypatch.setattr(native_task, "_request", request)
    candidate, = repo.save_candidates(make_recognition(deadline=None), make_cmd())
    task = repo.confirm_candidate(candidate.uid, "ou_sender")
    assert task.deadline_at is None
    if create_before_supplement:
        assert worker.drain_outbox(now, sender=lambda row: True)["sent"] == 1

    deadline = now + timedelta(days=2)
    result = repo.supplement_task(task.uid, "ou_zhangsan", deadline_at=deadline)
    assert result.ok
    worker.drain_outbox(now, sender=lambda row: True)
    worker.drain_outbox(now + native_task.RETRY_DELAY, sender=lambda row: True)
    assert [call.args[0] for call in request.call_args_list] == ["POST", "PATCH"]
    assert request.call_args.args[1] == "/task/v2/tasks/native-guid"
    assert request.call_args.kwargs["body"]["task"]["due"]["timestamp"] == str(int(deadline.timestamp() * 1000))


@pytest.mark.parametrize("creation", ["pending", "created", "unknown"])
def test_cancel_synchronizes_native_task(database, monkeypatch, creation):
    now = db.now().replace(hour=10, microsecond=0)
    monkeypatch.setattr(db, "now", lambda: now)
    monkeypatch.setenv("FEISHU_NATIVE_TASK_ENABLED", "1")
    responses = [
        (True, {"task": {"guid": "native-guid"}}, ""),
        (False, {}, "HTTP 503 code=1470500 msg=try again"),
        (True, {}, ""),
    ]
    if creation == "unknown":
        # 模拟飞书可能已创建，但 Worker 尚未拿到 GUID。
        responses.insert(0, (False, {}, "ReadTimeout"))
    request = Mock(side_effect=responses)
    monkeypatch.setattr(native_task, "_request", request)
    task = repo.confirm_candidate(save_one().uid, "ou_sender")
    if creation != "pending":
        worker.drain_outbox(now)

    result = repo.transition_task(task.uid, "cancel", "ou_sender", note="需求调整")
    assert result.ok
    with db.session_scope() as session:
        cancellation = session.scalar(select(NotificationOutbox).where(
            NotificationOutbox.kind == native_task.CANCEL_KIND,
        ))
        assert cancellation.status == "pending"
        assert cancellation.task_version == result.task.version

    def drain():
        worker.drain_outbox(now, sender=lambda row: True)

    drain()
    for _ in range(3):
        now += native_task.RETRY_DELAY
        drain()

    if creation == "pending":
        request.assert_not_called()
        expected_status = "skipped"
    else:
        expected = ["POST", "DELETE", "DELETE"]
        if creation == "unknown":
            expected.insert(0, "POST")
            assert request.call_args_list[0] == request.call_args_list[1]
        assert [call.args[0] for call in request.call_args_list] == expected
        request.assert_called_with("DELETE", "/task/v2/tasks/native-guid", accepted_codes=(1470404,))
        expected_status = "sent"

    with db.session_scope() as session:
        assert session.scalar(select(NotificationOutbox.status).where(
            NotificationOutbox.uid == cancellation.uid,
        )) == expected_status
