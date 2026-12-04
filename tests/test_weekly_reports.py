from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
import json

import pytest
from sqlalchemy import select, update

import card_action
import db
import feishu_api
from models import TZ_SHANGHAI
from models_db import TASK_BLOCKED, TASK_DONE, TASK_NEEDS_INFO, Task, WeeklyReport
import repo
from tests.helpers import make_task
import weekly_reports as weekly
import worker


MONDAY = datetime(2026, 11, 30, 9, 30, tzinfo=TZ_SHANGHAI)
MANAGER = "ou_manager"
OTHER_MANAGER = "ou_manager2"


@pytest.fixture
def week(database, monkeypatch):
    monkeypatch.setenv("WEEKLY_REPORT_ENABLED", "1")
    monkeypatch.setenv("FEISHU_CHAT_MANAGER_BINDINGS", f"oc_001:{MANAGER},oc_001:{OTHER_MANAGER}")
    monkeypatch.setattr(db, "now", lambda: MONDAY)
    return database


def test_weekly_snapshot_isolation_restart_approval_and_single_publish(week, monkeypatch):
    completed = make_task(title="上周已完成", status=TASK_DONE)
    make_task(title="逾期且阻塞", status=TASK_BLOCKED, deadline_at=MONDAY - timedelta(days=1))
    make_task(title="本周到期", deadline_at=MONDAY + timedelta(days=1))
    make_task(title="等待补充", status=TASK_NEEDS_INFO)
    other_group = make_task(title="不属于本群")
    with db.session_scope() as session:
        session.execute(update(Task).where(Task.id == completed.id).values(completed_at=MONDAY - timedelta(days=2)))
        session.execute(update(Task).where(Task.id == other_group.id).values(chat_id="oc_other",
                                                                           deadline_at=MONDAY))
    assert weekly.plan(MONDAY - timedelta(minutes=1)) == 0
    assert weekly.plan(MONDAY, dry_run=True) == 1
    assert not repo.list_notifications()
    assert weekly.plan(MONDAY) == 1
    assert weekly.plan(MONDAY + timedelta(minutes=1)) == 0

    with db.session_scope() as session:
        report = session.scalars(select(WeeklyReport)).one()
        uid = report.uid
        assert [report.snapshot[name]["count"] for name in weekly.SECTIONS] == [1, 1, 1, 1, 1]
        assert "不属于本群" not in json.dumps(report.snapshot, ensure_ascii=False)

    sent = []
    monkeypatch.setattr(feishu_api, "send_card_to_user",
                        lambda recipient, card, **kw: sent.append((recipient, card)) or "om_private")
    monkeypatch.setattr(feishu_api, "send_card_to_chat",
                        lambda recipient, card, **kw: sent.append((recipient, card)) or "om_group")
    assert not card_action.process(weekly.APPROVE, uid, MANAGER).ok
    db.configure(week)
    assert worker.drain_outbox(MONDAY)["sent"] == 2
    assert {recipient for recipient, _ in sent} == {MANAGER, OTHER_MANAGER}
    assert not card_action.process(weekly.APPROVE, uid, "ou_member").ok
    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(lambda who: card_action.process(weekly.APPROVE, uid, who).ok,
                                    [MANAGER, OTHER_MANAGER]))
    assert sum(results) == 1
    db.configure(week)
    assert worker.drain_outbox(MONDAY)["sent"] == 1
    assert worker.drain_outbox(MONDAY)["sent"] == 0
    group, = [card for recipient, card in sent if recipient == "oc_001"]
    assert all(element["tag"] != "action" for element in group["elements"])


def test_rejection_and_uncertain_publish(week, monkeypatch):
    first_week = MONDAY
    assert weekly.plan(first_week) == 1
    worker.drain_outbox(first_week, sender=lambda row: True)
    uid = next(row.dedupe_key.split(":")[1] for row in repo.list_notifications())
    assert card_action.process(weekly.REJECT, uid, MANAGER).ok
    assert not card_action.process(weekly.APPROVE, uid, OTHER_MANAGER).ok
    assert not any(row.kind == weekly.PUBLISH for row in repo.list_notifications())

    next_week = first_week + timedelta(days=7)
    monkeypatch.setattr(db, "now", lambda: next_week)
    assert weekly.plan(next_week + timedelta(days=1)) == 1
    worker.drain_outbox(next_week + timedelta(days=1), sender=lambda row: True)
    assert not card_action.process(weekly.APPROVE, uid, MANAGER).ok
    with db.session_scope() as session:
        current = session.scalar(select(WeeklyReport).where(WeeklyReport.uid != uid))
        current_uid = current.uid
    assert card_action.process(weekly.APPROVE, current_uid, MANAGER).ok
    publish, = (row for row in repo.list_notifications() if row.kind == weekly.PUBLISH)
    repo.note_notification_attempt(publish.uid, next_week)
    assert worker.drain_outbox(next_week + timedelta(days=1),
                               sender=lambda row: pytest.fail("uncertain send retried"))["failed"] == 1
