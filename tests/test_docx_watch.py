from datetime import timedelta
import json
import sys
from types import SimpleNamespace
from unittest.mock import Mock

from lark_oapi.api.docx.v1 import Block
import pytest

import db
import docx_import
import docx_watch
import repo
import worker


URL = "https://example.feishu.cn/docx/DemoDoc"


def response(**fields):
    return SimpleNamespace(success=lambda: True, data=SimpleNamespace(**fields))


@pytest.fixture
def watch(database, monkeypatch):
    monkeypatch.setenv("FEISHU_DOCX_WATCH_CHAT_ID", "oc_001")
    monkeypatch.setenv("FEISHU_DOCX_WATCH_RECIPIENT_OPEN_ID", "ou_manager")
    monkeypatch.delenv("FEISHU_DOCX_WATCH_URL", raising=False)
    monkeypatch.delenv("FEISHU_DOCX_WATCH_FOLDER_TOKEN", raising=False)
    return db.now()


def test_saved_revision_queues_card_and_unchanged_paragraphs_do_not_repeat(watch, monkeypatch):
    monkeypatch.setenv("FEISHU_DOCX_WATCH_URL", URL)
    monkeypatch.setattr(worker.notify, "in_quiet_hours", lambda now: False)
    state = SimpleNamespace(revision=1, instructions="提交联调报告")
    metadata = Mock(side_effect=lambda _: response(document=SimpleNamespace(revision_id=state.revision)))

    def blocks(request):
        assert request.document_revision_id == state.revision
        return response(items=[Block({"block_id": "p1", "text": {"elements": [
            {"mention_user": {"user_id": "ou_owner"}}, {"text_run": {"content": state.instructions}},
        ]}})], has_more=False)

    monkeypatch.setattr(docx_import.feishu_api, "get_client", lambda: SimpleNamespace(docx=SimpleNamespace(
        v1=SimpleNamespace(document=SimpleNamespace(get=metadata), document_block=SimpleNamespace(list=blocks)),
    )))
    model = Mock(side_effect=lambda *_: {
        "is_task_candidate": True, "candidate_type": "task", "confidence": 0.96,
        "tasks": [{"title": state.instructions, "deliverable": "报告", "deadline_text": "明天18点前",
                   "assignee_mention_ids": ["ou_owner"], "evidence": state.instructions}],
    })
    monkeypatch.setattr(docx_import.detector.llm, "chat_json", model)
    sender = Mock(return_value=True)

    worker.tick(watch, sender=sender)
    candidate, = repo.list_candidates()
    assert candidate.source_doc_url == URL and candidate.assignee_open_ids == ["ou_owner"]
    delivery, = sender.call_args.args
    assert delivery.receive_id == "ou_manager"
    assert delivery.dedupe_key == f"CANDIDATE:{candidate.uid}"
    assert URL in json.dumps(json.loads(delivery.payload))
    assert repo.count_tasks() == 0

    worker.tick(watch + timedelta(seconds=60), sender=sender)
    model.assert_called_once()
    sender.assert_called_once()
    state.revision = 2
    worker.tick(watch + timedelta(seconds=120), sender=sender)
    model.assert_called_once()
    sender.assert_called_once()

    state.revision = 3
    state.instructions = "提交第二版联调报告"
    worker.tick(watch + timedelta(seconds=180), sender=sender)
    assert model.call_count == sender.call_count == 2
    assert len(repo.list_candidates()) == 2


def test_folder_baselines_existing_documents_and_retries_new_ones(watch, monkeypatch):
    monkeypatch.setenv("FEISHU_DOCX_WATCH_FOLDER_TOKEN", "DemoFolder")
    old = docx_watch.DocumentVersion("OldDoc", URL, 1, watch - timedelta(minutes=5))
    new = docx_watch.DocumentVersion("NewDoc", URL, 2, watch + timedelta(seconds=12))
    recent = docx_watch.DocumentVersion("OldDoc", URL, 3, watch + timedelta(seconds=56))
    read_folder = Mock(side_effect=[[old], [new, recent], [new, recent], [new, recent]])
    monkeypatch.setattr(docx_watch, "_folder_documents", read_folder)
    recognize = Mock(side_effect=[RuntimeError("temporary error"), "queued", "queued"])
    monkeypatch.setattr(docx_import, "import_document", recognize)

    docx_watch.tick(watch)
    recognize.assert_not_called()
    docx_watch.tick(watch + timedelta(seconds=60))
    assert [call.args[1] for call in recognize.call_args_list] == ["NewDoc"]
    docx_watch.tick(watch + timedelta(seconds=120))
    assert [call.args[1] for call in recognize.call_args_list] == ["NewDoc", "NewDoc", "OldDoc"]
    docx_watch.tick(watch + timedelta(seconds=180))
    assert recognize.call_count == 3


def test_check_command_validates_settings_and_reads_metadata_only(watch, monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["docx_watch.py", "--check"])
    monkeypatch.setenv("FEISHU_DOCX_WATCH_URL", URL)
    metadata = Mock(return_value=[docx_watch.DocumentVersion("DemoDoc", URL, 1, watch)])
    monkeypatch.setattr(docx_watch, "_single_document", metadata)
    recognize = Mock()
    monkeypatch.setattr(docx_import, "import_document", recognize)

    docx_watch.main()
    assert "文档元数据可读取" in capsys.readouterr().out
    assert metadata.call_args.args[0] == ("docx", "DemoDoc", URL)
    recognize.assert_not_called()

    monkeypatch.setenv("FEISHU_DOCX_WATCH_CHAT_ID", "oc_unlisted")
    with pytest.raises(SystemExit) as exc:
        docx_watch.main()
    assert exc.value.code == 1
    assert "已启用的授权群" in capsys.readouterr().err
    metadata.assert_called_once()
