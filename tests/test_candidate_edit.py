from datetime import datetime
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from lark_oapi.event.callback.model.p2_card_action_trigger import P2CardActionTrigger

import card_action
import cards
import db
import feishu_api
import repo
from models import TZ_SHANGHAI
from models_db import CAND_CONFIRMED, CAND_PENDING, TASK_NEEDS_INFO
from tests.helpers import save_one


def test_editor_loads_members_of_source_group_and_can_go_back(database, monkeypatch):
    candidate = save_one()
    members = Mock(return_value=["ou_new"])
    update = Mock(return_value=True)
    monkeypatch.setattr(feishu_api, "list_group_member_ids", members)
    monkeypatch.setattr(feishu_api, "update_card", update)
    monkeypatch.setattr(card_action, "threading", SimpleNamespace(
        Thread=lambda target, args, **kwargs: SimpleNamespace(start=lambda: target(*args)),
    ))

    denied = card_action.process(cards.ACTION_EDIT, candidate.uid, "ou_other", message_id="om_confirm")
    assert not denied.ok and denied.card is None
    members.assert_not_called()

    result = card_action.process(cards.ACTION_EDIT, candidate.uid, "ou_sender", message_id="om_confirm")
    assert result.ok
    members.assert_called_once_with(candidate.chat_id)
    assert update.call_args.args[0] == "om_confirm"
    editor = update.call_args.args[1]
    form = next(element for element in editor["elements"] if element["tag"] == "form")
    fields = {field["name"]: field for field in form["elements"]}
    assert fields["title"]["default_value"] == candidate.title
    assert fields["assignees"]["selected_values"] == ["ou_zhangsan"]
    assert {"value": "ou_new"} in fields["assignees"]["options"]
    assert fields["edit_submit"]["action_type"] == "form_submit"
    assert fields["edit_submit"]["value"] == {"act": cards.ACTION_EDIT_CONFIRM, "cid": candidate.uid}

    back = card_action.process(cards.ACTION_EDIT_BACK, candidate.uid, "ou_sender")
    assert back.card == cards.build_candidate_card(candidate)
    assert repo.get_candidate(candidate.uid).status == CAND_PENDING


def test_sdk_edit_submission_creates_one_task_and_uses_edited_fields(database, monkeypatch):
    candidate = save_one()
    monkeypatch.setenv("FEISHU_CHAT_MANAGER_BINDINGS", "oc_001:ou_manager")
    push = Mock()
    reply = Mock()
    monkeypatch.setattr(card_action, "_push_task_card_async", push)
    monkeypatch.setattr(card_action, "_reply_task_created_async", reply)
    event = P2CardActionTrigger({"event": {
        "operator": {"open_id": "ou_manager"},
        "context": {"open_message_id": "om_confirm"},
        "action": {
            "tag": "button",
            "value": {"act": cards.ACTION_EDIT_CONFIRM, "cid": candidate.uid},
            "form_value": {
                "title": "修改后的任务",
                "deliverable": "新版报告",
                "acceptance_criteria": "提供对照数据",
                "deadline": "2026-12-05 16:30",
                "assignees": ["ou_zhangsan", "ou_new", "ou_new"],
                "primary_owner": "ou_new",
                "reviewer": "ou_reviewer",
            },
        },
    }})

    assert card_action.handle(event).toast.type == "success"
    assert card_action.handle(event).toast.type == "warning"
    assert repo.count_tasks() == 1
    task = repo.list_tasks()[0]
    assert (task.title, task.deliverable, task.acceptance_criteria) == (
        "修改后的任务", "新版报告", "提供对照数据",
    )
    assert task.deadline_at == datetime(2026, 12, 5, 16, 30, tzinfo=TZ_SHANGHAI)
    assert task.owner_open_ids == ["ou_zhangsan", "ou_new"]
    assert task.primary_owner_open_id == "ou_new"
    assert task.reviewer_open_id == "ou_reviewer"
    assert task.logs[0].operator_open_id == "ou_manager"
    assert task.logs[0].reason == "修改候选后确认建单"
    push.assert_called_once()
    reply.assert_called_once()
    assert push.call_args.args[0].title == task.title
    assert reply.call_args.args[0] == candidate.message_id
    original = repo.get_candidate(candidate.uid)
    assert original.title == candidate.title
    assert original.status == CAND_CONFIRMED


@pytest.mark.parametrize(("form", "message"), [
    (None, "完整"),
    ({"title": " "}, "标题"),
    ({"title": "报告", "assignees": []}, "负责人"),
    ({"title": "报告", "assignees": ["bad"]}, "负责人"),
    ({"title": "报告", "deadline": "2026-02-30 16:00"}, "截止时间"),
    ({"title": "报告", "assignees": ["ou_a", "ou_b"]}, "指定一位主负责人"),
    ({"title": "报告", "primary_owner": "ou_other"}, "所选负责人"),
    ({"title": "报告", "reviewer": ["ou_other"]}, "验收人"),
])
def test_invalid_submission_keeps_candidate_pending(database, form, message):
    candidate = save_one()
    outcome = card_action.process(cards.ACTION_EDIT_CONFIRM, candidate.uid, "ou_sender", form_values=form)
    assert not outcome.ok and outcome.card is None
    assert message in outcome.toast_content
    assert repo.get_candidate(candidate.uid).status == CAND_PENDING
    assert repo.count_tasks() == 0


def test_edit_submission_rechecks_scope_and_expiry(database, monkeypatch):
    candidate = save_one()
    monkeypatch.setenv("FEISHU_CHAT_MANAGER_BINDINGS", "oc_002:ou_other")
    form = {"title": "新标题"}
    denied = card_action.process(cards.ACTION_EDIT_CONFIRM, candidate.uid, "ou_other", form_values=form)
    assert not denied.ok and denied.card is None
    monkeypatch.setattr(db, "now", lambda: candidate.expires_at)
    denied = card_action.process(cards.ACTION_EDIT_CONFIRM, candidate.uid, "ou_sender", form_values=form)
    assert not denied.ok and "过期" in denied.toast_content
    assert repo.count_tasks() == 0


def test_edit_can_clear_optional_fields_and_keeps_confirmed_task_needing_info(database):
    candidate = save_one()
    outcome = card_action.process(
        cards.ACTION_EDIT_CONFIRM, candidate.uid, "ou_sender",
        form_values={"title": "确认标题", "deliverable": "", "deadline": ""},
    )
    assert outcome.ok
    task = repo.list_tasks()[0]
    assert task.status == TASK_NEEDS_INFO
    assert task.deliverable is None and task.deadline_at is None
    assert task.primary_owner_open_id == "ou_zhangsan"
