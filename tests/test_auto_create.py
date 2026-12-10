import json
from functools import partial
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

import calendar_sync
import db
import main
import repo
import store
from models_db import TASK_NEEDS_INFO, TASK_TODO
from tests.helpers import SENT_AT


@pytest.fixture
def chat(database, monkeypatch):
    monkeypatch.setenv("FEISHU_ALLOWED_CHAT_IDS", "oc_001,oc_002")
    monkeypatch.setenv("FEISHU_CHAT_MANAGER_BINDINGS", "oc_001:ou_manager")
    monkeypatch.setenv("FEISHU_BOT_OPEN_ID", "ou_bot")
    monkeypatch.setattr(main, "AUTO_PUSH_CARD", True)
    monkeypatch.setattr(main, "STATS", dict.fromkeys(main.STATS, 0))
    store.init_db(database)
    monkeypatch.setattr(store, "is_new_event", partial(store.is_new_event, db_path=database))
    monkeypatch.setattr(store, "count_events", partial(store.count_events, db_path=database))

    notices = SimpleNamespace(reply=Mock(), confirm=Mock(), task_card=Mock(),
                              receipt=Mock(), calendar=Mock())
    monkeypatch.setattr(main.feishu_api, "send_text_to_user", notices.reply)
    monkeypatch.setattr(main.feishu_api, "push_confirm_card", notices.confirm)
    monkeypatch.setattr(main.card_action, "_push_task_card_async", notices.task_card)
    monkeypatch.setattr(main.card_action, "_reply_task_created_async", notices.receipt)
    monkeypatch.setattr(calendar_sync, "on_created_async", notices.calendar)

    def receive(message_id, text, *, chat_id="oc_001", sender="ou_sender", mentions=()):
        main.on_message(SimpleNamespace(
            header=SimpleNamespace(event_id=f"evt_{message_id}"),
            event=SimpleNamespace(
                sender=SimpleNamespace(sender_type="user", sender_id=SimpleNamespace(open_id=sender)),
                message=SimpleNamespace(
                    chat_id=chat_id, chat_type="group", message_id=message_id,
                    message_type="text", content=json.dumps({"text": text}),
                    create_time=str(int(SENT_AT.timestamp() * 1000)),
                    mentions=[SimpleNamespace(key=key, name=name, id=SimpleNamespace(open_id=open_id))
                              for key, name, open_id in mentions],
                ),
            ),
        ))

    return receive, notices


def test_switch_is_per_group_persistent_and_only_managers_can_change_it(chat, database, monkeypatch):
    receive, notices = chat
    detect = Mock()
    monkeypatch.setattr(main.detector, "detect", detect)

    receive("om_status", "/auto status")
    assert "已关闭" in notices.reply.call_args.args[1]
    receive("om_denied", "/auto on")
    assert "只有本群项目经理" in notices.reply.call_args.args[1]
    receive("om_foreign", "/auto on", sender="ou_manager", chat_id="oc_002")
    assert "只有本群项目经理" in notices.reply.call_args.args[1]

    receive("om_on", "@_user_1 /auto on", sender="ou_manager",
            mentions=[("@_user_1", "机器人", "ou_bot")])
    assert "已开启" in notices.reply.call_args.args[1]
    db.configure(database)
    db.init_db()
    assert repo.auto_create_enabled("oc_001")
    assert not repo.auto_create_enabled("oc_002")

    receive("om_off", "/auto off", sender="ou_manager")
    receive("om_on", "/auto on", sender="ou_manager")
    assert not repo.auto_create_enabled("oc_001")
    detect.assert_not_called()


@pytest.mark.parametrize("mode,owner,actual_mention,expected_status", [
    ("off", "ou_other", "ou_other", None),
    ("on", "ou_other", "ou_other", TASK_TODO),
    ("on", "ou_sender", "ou_sender", None),
    ("on", "ou_other", None, None),
    ("on", "ou_unmentioned", "ou_other", None),
    ("on", "ou_bot", "ou_bot", None),
    ("on_missing_deadline", "ou_other", "ou_other", TASK_NEEDS_INFO),
])
def test_message_builds_once_only_for_a_task_with_a_real_other_owner(
    chat, monkeypatch, mode, owner, actual_mention, expected_status,
):
    receive, notices = chat
    if mode.startswith("on"):
        receive("om_on", "/auto on", sender="ou_manager")

    monkeypatch.setattr(main.detector.llm, "chat_json", lambda *_: {
        "is_task_candidate": True,
        "candidate_type": "task",
        "confidence": 0.95,
        "tasks": [{
            "title": "提交报告", "deliverable": "报告", "assignee_mention_ids": [owner],
            "deadline_text": None if mode == "on_missing_deadline" else "明天18点前",
        }],
    })
    mentions = [("@_user_1", "张三", actual_mention)] if actual_mention else []
    text = ("@_user_1" if mentions else "@张三") + " 提交报告"
    receive("om_task", text, mentions=mentions)
    receive("om_task", text, mentions=mentions)

    if expected_status is None:
        assert repo.count_tasks() == 0
        assert repo.count_candidates_by_status() == {"pending": 1}
        notices.confirm.assert_called_once()
        notices.task_card.assert_not_called()
        notices.receipt.assert_not_called()
        notices.calendar.assert_not_called()
    else:
        task, = repo.list_tasks()
        assert task.status == expected_status
        assert task.creator_open_id == "ou_sender"
        assert task.primary_owner_open_id == owner
        assert repo.count_candidates_by_status() == {"confirmed": 1}
        assert repo.list_task_logs(task.uid)[0].reason == "群内 @ 任务自动建单"
        notices.confirm.assert_not_called()
        assert notices.task_card.call_args.args[0].uid == task.uid
        notices.task_card.assert_called_once()
        assert notices.receipt.call_args.args[1].uid == task.uid
        notices.receipt.assert_called_once()
        notices.calendar.assert_called_once_with(task.uid)


def test_switch_off_during_processing_leaves_candidate_pending(chat, monkeypatch):
    receive, notices = chat
    receive("om_on", "/auto on", sender="ou_manager")

    def read_then_close(chat_id):
        repo.set_auto_create(chat_id, False)
        return True

    monkeypatch.setattr(repo, "auto_create_enabled", read_then_close)
    monkeypatch.setattr(main.detector.llm, "chat_json", lambda *_: {
        "is_task_candidate": True,
        "candidate_type": "task",
        "confidence": 0.95,
        "tasks": [{"title": "提交报告", "assignee_mention_ids": ["ou_other"]}],
    })
    receive("om_task", "@_user_1 提交报告", mentions=[("@_user_1", "张三", "ou_other")])

    assert repo.count_tasks() == 0
    assert repo.count_candidates_by_status() == {"pending": 1}
    notices.confirm.assert_called_once()
