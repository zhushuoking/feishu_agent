import json
from types import SimpleNamespace

import pytest

import cards
import db
import events
import feedback
import feishu_api
import main
import repo
import store
import worker
from tests.helpers import make_cmd, make_task


OWNER = "ou_zhangsan"
CREATOR = "ou_sender"
REVIEWER = "ou_reviewer"
CARD = "om_owner_card"


def attachment_rows():
    return [row for row in repo.list_notifications() if row.kind == events.ATTACHMENT_KIND]


def send_attachment(message_id, file_name, parent_id=CARD, sender=OWNER):
    return feedback.apply_attachment(make_cmd(
        chat_type="p2p", parent_id=parent_id, message_id=message_id,
        sender_open_id=sender, message_type="file", attachment_name=file_name,
    ))


@pytest.mark.parametrize(("message_type", "content", "attachment_name"), [
    ("file", {"file_key": "file_example", "file_name": "测试报告.pdf"}, "测试报告.pdf"),
    ("image", {"image_key": "img_example"}, "图片"),
])
def test_attachment_event_binds_once_to_replied_card(
        task, monkeypatch, message_type, content, attachment_name):
    repo.register_task_card(task.uid, CARD, OWNER, viewer_open_id=OWNER, version=task.version)
    acknowledgments = []
    monkeypatch.setattr(feishu_api, "send_text_to_user",
                        lambda recipient, text: acknowledgments.append((recipient, text)))

    def unexpected_dedupe(*args):
        raise AssertionError("Attachment events are deduplicated by their original message ID")

    monkeypatch.setattr(store, "is_new_event", unexpected_dedupe)
    event = SimpleNamespace(
        sender=SimpleNamespace(sender_id=SimpleNamespace(open_id=OWNER), sender_type="user"),
        message=SimpleNamespace(
            message_type=message_type, message_id="om_attachment", chat_type="p2p", chat_id="oc_private",
            content=json.dumps(content),
            mentions=[], parent_id=CARD,
        ),
    )
    data = SimpleNamespace(event=event, header=None)
    main.on_message(data)
    main.on_message(data)

    updated = repo.get_task(task.uid)
    assert updated.version == task.version + 1
    assert updated.status == task.status
    assert [file.file_name for file in updated.current_attachments] == [attachment_name]
    owner_card = json.dumps(cards.build_task_card(updated, OWNER), ensure_ascii=False)
    assert f"交付附件\\n{attachment_name}\\n" in owner_card
    creator_card = json.dumps(cards.build_task_card(updated, CREATOR), ensure_ascii=False)
    assert "交付附件" not in creator_card
    assert len(acknowledgments) == 1
    assert attachment_rows() == []
    assert repo.transition_task(task.uid, "submit", OWNER).ok
    row, = attachment_rows()
    assert (row.receive_id, row.payload) == (CREATOR, "om_attachment")
    assert events.valid_attachment_delivery(row)


def test_only_task_owner_can_attach_to_their_private_card(task):
    repo.register_task_card(task.uid, CARD, OWNER, viewer_open_id=OWNER, version=task.version)
    repo.register_task_card(task.uid, "om_creator_card", CREATOR,
                            viewer_open_id=CREATOR, version=task.version)
    assert not send_attachment("om_wrong_card", "report.pdf", parent_id="om_creator_card").ok
    assert not send_attachment("om_no_reply", "report.pdf", parent_id=None).ok
    denied = send_attachment("om_not_owner", "report.pdf", parent_id="om_creator_card", sender=CREATOR)
    assert not denied.ok and "任务负责人" in denied.text
    assert repo.get_task(task.uid).current_attachments == []


def test_resubmission_replaces_attachment_package_and_delivers_to_creator(database, monkeypatch):
    monkeypatch.setenv("FEISHU_CHAT_REVIEWER_BINDINGS", f"oc_001:{REVIEWER}")
    task = make_task()
    repo.register_task_card(task.uid, CARD, OWNER, viewer_open_id=OWNER, version=task.version)
    assert send_attachment("om_first", "报告初版.pdf").ok
    assert repo.transition_task(task.uid, "submit", OWNER).ok
    first, = attachment_rows()
    assert first.receive_id == CREATOR
    assert events.valid_attachment_delivery(first)
    assert not send_attachment("om_pending", "验收中.pdf").ok

    assert repo.transition_task(task.uid, "reject", REVIEWER, note="修订").ok
    assert not events.valid_attachment_delivery(first)
    assert repo.get_task(task.uid).current_attachments == []
    assert send_attachment("om_new", "报告修订版.pdf").ok
    submitted = repo.transition_task(task.uid, "submit", OWNER)
    assert submitted.ok
    assert [file.file_name for file in submitted.task.current_attachments] == ["报告修订版.pdf"]
    assert repo.transition_task(task.uid, "accept", REVIEWER).ok

    calls = []

    def forward(request):
        calls.append(request)
        succeeded = len(calls) == 2
        return SimpleNamespace(
            success=lambda: succeeded, code=999, get_log_id=lambda: "log",
            data=SimpleNamespace(message_id="om_forwarded") if succeeded else None,
        )

    client = SimpleNamespace(im=SimpleNamespace(v1=SimpleNamespace(message=SimpleNamespace(forward=forward))))
    monkeypatch.setattr(feishu_api, "get_client", lambda: client)
    monkeypatch.setattr(worker.notify, "in_quiet_hours", lambda now: False)
    monkeypatch.setattr(feishu_api, "upsert_task_card", lambda *args: "om_card")
    monkeypatch.setattr(feishu_api, "send_text_to_user", lambda *args, **kwargs: "om_notice")
    worker.drain_outbox(now=db.now())
    worker.drain_outbox(now=db.now())
    worker.drain_outbox(now=db.now())

    assert len(calls) == 2
    assert all(request.message_id == "om_new" for request in calls)
    assert all(request.request_body.receive_id == CREATOR for request in calls)
    assert calls[0].uuid == calls[1].uuid
    assert {row.payload: row.status for row in attachment_rows()} == {
        "om_first": "skipped", "om_new": "sent",
    }


def test_draft_upload_preserves_current_state_notification(task):
    repo.register_task_card(task.uid, CARD, OWNER, viewer_open_id=OWNER, version=task.version)
    result = repo.transition_task(task.uid, "block", OWNER)
    assert result.ok
    notice, = [row for row in repo.list_notifications() if row.kind == "task_event"]
    assert send_attachment("om_draft", "draft.pdf").ok
    assert events.refresh_delivery(notice)
    assert notice.task_version == result.task.version + 1
    assert "draft.pdf" not in notice.payload
