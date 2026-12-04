import json

import local_feishu_tables as tables
import repo
from task_table_sync import SDKMirror
from tests.helpers import make_task


def test_only_new_application_calendar_tasks_are_mirrored(database, tmp_path, monkeypatch):
    root = tmp_path / "config"
    root.mkdir()
    monkeypatch.setattr(tables, "ROOT", root)
    monkeypatch.setattr(tables, "CONFIG", root / "config.json")
    monkeypatch.setattr(tables, "VERIFIED", root / "verified.json")
    monkeypatch.setenv("FEISHU_APP_ID", "cli_fixture")
    monkeypatch.setenv("CALENDAR_SYNC_MODE", "application")
    monkeypatch.delenv("LIVE_AUTHORIZATION_FILE", raising=False)
    tables.CONFIG.write_text(json.dumps({
        "enabled": True, "chat_id": "oc_001",
        "task_table": {"app_token": "FixtureBase", "table_id": "tblFixture"},
    }))
    fields = [{"field_name": name, "type": kind} for name, kind in tables.TASK_FIELDS.items()]
    next(field for field in fields if field["field_name"] == "状态")["property"] = {
        "options": [{"name": state} for state in ("已进日历", "已完成", "已取消")],
    }
    monkeypatch.setattr(tables, "list_fields", lambda policy: fields)
    old = make_task()
    assert tables.verify() == old.id
    new = make_task(owners=("ou_one", "ou_two"))
    for task in (old, new):
        repo.reserve_calendar_event(task.uid, "calendar_fixture", task.deadline_at)
        repo.mark_calendar_event_created(task.uid, f"event_{task.id}")
        repo.finish_calendar_sync(task.uid, task.version, task.deadline_at)

    writes = []

    def create(self, fields, token):
        writes.append(("create", fields))
        return "rec_fixture"

    def update(self, record, fields):
        writes.append((record, fields))

    monkeypatch.setattr(SDKMirror, "create", create)
    monkeypatch.setattr(SDKMirror, "update", update)
    tables.tick()
    tables.tick()
    assert len(writes) == 1
    assert writes[0][1]["日程ID"] == f"event_{new.id}"
    assert {person["id"] for person in writes[0][1]["负责人"]} == {"ou_one", "ou_two"}

    changed = repo.get_task(new.uid)
    from models_db import Task
    with repo.db.session_scope() as session:
        task = session.get(Task, changed.id)
        task.status = "DONE"
        task.version += 1
    tables.tick()
    assert len(writes) == 1
    repo.finish_calendar_sync(new.uid, changed.version + 1, new.deadline_at)
    tables.tick()
    assert [(action, fields["状态"]) for action, fields in writes] == [
        ("create", "已进日历"), ("rec_fixture", "已完成"),
    ]
