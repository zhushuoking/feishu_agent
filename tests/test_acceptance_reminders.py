from datetime import datetime, timedelta

import db
from models import TZ_SHANGHAI
import notify
import repo
from tests.helpers import make_task
import worker


FRIDAY = datetime(2026, 11, 27, 10, tzinfo=TZ_SHANGHAI)
MONDAY = FRIDAY + timedelta(days=3)
OWNER = "ou_zhangsan"
CREATOR = "ou_sender"


def test_acceptance_reminder_workdays_recipient_and_dedup(database, monkeypatch):
    monkeypatch.setenv("ACCEPTANCE_REMINDER_ENABLED", "1")
    monkeypatch.setattr(db, "now", lambda: FRIDAY)
    task = make_task(owners=(OWNER, CREATOR))
    assert repo.transition_task(task.uid, "submit", OWNER, note="已提交").ok
    assert notify.plan_acceptance_reminders(FRIDAY) == []
    assert notify.plan_acceptance_reminders(FRIDAY + timedelta(days=1)) == []
    assert notify.plan_acceptance_reminders(MONDAY.replace(hour=7)) == []
    assert notify.plan_acceptance_reminders(MONDAY) == []

    monkeypatch.setenv("FEISHU_CHAT_MANAGER_BINDINGS", "oc_001:ou_manager")
    sent = []
    monkeypatch.setattr(db, "now", lambda: MONDAY)
    for _ in range(2):
        worker.tick(MONDAY, sender=lambda row: sent.append(row) or True)
    assert [row.receive_id for row in sent] == ["ou_manager"]
    assert sent[0].kind == notify.ACCEPTANCE_KIND
    assert notify.plan_acceptance_reminders(MONDAY + timedelta(days=1)) == []
    assert len(notify.plan_acceptance_reminders(MONDAY + timedelta(days=2))) == 1


def test_previous_acceptance_round_never_sends_after_rejection(database, monkeypatch):
    monkeypatch.setenv("ACCEPTANCE_REMINDER_ENABLED", "1")
    monkeypatch.setattr(db, "now", lambda: FRIDAY)
    task = make_task()
    assert repo.transition_task(task.uid, "submit", OWNER, note="已提交").ok
    first, = notify.plan_acceptance_reminders(MONDAY)
    worker._enqueue_reminders([first], MONDAY, False, "待验收")
    queued, = (row for row in repo.list_notifications() if row.kind == notify.ACCEPTANCE_KIND)
    assert worker._refresh_reminder(queued, MONDAY)
    assert not worker._refresh_reminder(queued, MONDAY + timedelta(days=1))

    monkeypatch.setattr(db, "now", lambda: MONDAY)
    assert repo.transition_task(task.uid, "reject", CREATOR, note="请修改").ok
    assert not worker._refresh_reminder(queued, MONDAY)
    assert repo.transition_task(task.uid, "submit", OWNER, note="修改后提交").ok
    assert not worker._refresh_reminder(queued, MONDAY)
    next_round, = notify.plan_acceptance_reminders(MONDAY + timedelta(days=1))
    assert next_round.dedupe_key != first.dedupe_key
    assert repo.transition_task(task.uid, "accept", CREATOR).ok
    assert notify.plan_acceptance_reminders(MONDAY + timedelta(days=1)) == []
