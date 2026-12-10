import json
from types import SimpleNamespace
from unittest.mock import Mock

from lark_oapi.api.docx.v1 import Block
import pytest

import db
import docx_import
import main
import repo
import store
from tests.helpers import make_cmd, save_one


URL = "https://example.feishu.cn/docx/DemoDoc"
WIKI_URL = "https://example.feishu.cn/wiki/WikiNode"


def block(block_id, text, owner=None, field="text"):
    elements = [{"text_run": {"content": text}}]
    if owner:
        elements.insert(0, {"mention_user": {"user_id": owner}})
    return Block({"block_id": block_id, field: {"elements": elements}})


def result(evidence, owner):
    return {
        "is_task_candidate": True, "candidate_type": "task", "confidence": 0.95,
        "tasks": [{"title": evidence, "deliverable": "报告", "deadline_text": "明天18点前",
                   "assignee_mention_ids": [owner], "evidence": evidence}],
    }


@pytest.fixture
def entry(database, monkeypatch):
    store.init_db(database)
    monkeypatch.setattr(main, "AUTO_PUSH_CARD", True)
    monkeypatch.setattr(main, "STATS", dict.fromkeys(main.STATS, 0))
    monkeypatch.setattr(docx_import._POOL, "submit", lambda fn, *args: fn(*args))
    callbacks = SimpleNamespace(resolve=Mock(), read=Mock(), reply=Mock(), confirm=Mock(), model=Mock())
    api = SimpleNamespace(
        docx=SimpleNamespace(v1=SimpleNamespace(document_block=SimpleNamespace(list=callbacks.read))),
        wiki=SimpleNamespace(v2=SimpleNamespace(space=SimpleNamespace(get_node=callbacks.resolve))),
    )
    monkeypatch.setattr(docx_import.feishu_api, "get_client", lambda: api)
    monkeypatch.setattr(docx_import.feishu_api, "send_text_to_user", callbacks.reply)
    monkeypatch.setattr(docx_import.feishu_api, "push_confirm_card", callbacks.confirm)
    monkeypatch.setattr(main.detector.llm, "chat_json", callbacks.model)

    def receive(message_id, text, post=None):
        cmd = make_cmd(event_id=f"evt_{message_id}", message_id=message_id,
                       text_raw=text, text=text, message_type="post" if post else "text")
        monkeypatch.setattr(main.models, "parse_event", lambda *_: cmd)
        main.on_message(SimpleNamespace(header=None, event=SimpleNamespace(
            message=SimpleNamespace(content=json.dumps(post) if post else None),
        )))

    def set_document(*pages):
        def read(request):
            assert request.document_id == "DemoDoc" and request.user_id_type == "open_id"
            page = int(request.page_token or 0)
            return SimpleNamespace(success=lambda: True, data=SimpleNamespace(
                items=pages[page], has_more=page + 1 < len(pages), page_token=str(page + 1),
            ))
        callbacks.read.side_effect = read

    return receive, set_document, callbacks


def test_document_import_reads_all_pages_and_only_reprocesses_changed_paragraphs(entry):
    receive, set_document, callbacks = entry
    first = block("p1", "请在明天18点前提交初版报告", "ou_zhangsan", "todo")
    plain_text = block("p2", "@李四 提交旧稿")
    set_document([plain_text], [first])
    callbacks.model.return_value = result("提交初版报告", "ou_zhangsan")

    receive("om_post", "", post={"content": [[{"tag": "text", "text": "识别文档 "},
                                                {"tag": "a", "text": "复盘纪要", "href": URL}]]})
    candidate, = repo.list_candidates()
    assert candidate.assignee_open_ids == ["ou_zhangsan"]
    assert candidate.source_doc_url == URL and candidate.message_id == "om_post"
    assert "查看来源飞书文档" in json.dumps(callbacks.confirm.call_args.args[1], ensure_ascii=False)
    assert "提交旧稿" not in callbacks.model.call_args.args[1]

    receive("om_same_doc", f"识别文档 {URL}?from=share")
    assert callbacks.read.call_count == 4
    callbacks.model.assert_called_once()
    callbacks.confirm.assert_called_once()

    set_document([first, block("p2", "请在明天18点前提交签字版", "ou_lisi")])
    callbacks.model.return_value = result("提交签字版", "ou_lisi")
    receive("om_changed", f"识别文档 {URL}")
    assert len(repo.list_candidates()) == 2
    assert "提交初版报告" not in callbacks.model.call_args.args[1]
    assert repo.count_tasks() == 0


def test_document_cannot_assign_a_person_mentioned_in_another_paragraph(entry):
    receive, set_document, callbacks = entry
    repo.set_auto_create("oc_001", True)
    set_document([block("p1", "提交测试报告", "ou_zhangsan"),
                  block("p2", "核对会议议题", "ou_lisi")])
    callbacks.model.return_value = result("提交测试报告", "ou_lisi")

    receive("om_doc", f"识别文档 {URL}")

    candidate, = repo.list_candidates()
    assert not candidate.assignee_open_ids and "assignee" in candidate.missing_fields
    assert repo.count_tasks() == 0
    callbacks.confirm.assert_called_once()


def test_long_document_imports_all_batches_without_duplicate_cards(entry):
    receive, set_document, callbacks = entry
    titles = [f"提交 {index:02d} 号联调报告" for index in range(12)]
    set_document([block(f"p{index}", title, "ou_zhangsan") for index, title in enumerate(titles)])

    def recognize(_, prompt):
        tasks = [result(title, "ou_zhangsan")["tasks"][0] for title in titles if title in prompt]
        return {**result(titles[0], "ou_zhangsan"), "tasks": tasks[:10]}

    callbacks.model.side_effect = recognize
    receive("om_long_doc", f"识别文档 {URL}")

    candidates = repo.list_candidates(limit=30)
    assert {candidate.title for candidate in candidates} == set(titles)
    assert sorted(candidate.seq for candidate in candidates) == list(range(1, 13))
    assert callbacks.confirm.call_count == 12
    assert callbacks.model.call_count == 4  # 第一个批次达到上限，继续拆成两个批次。

    receive("om_long_doc_retry", f"识别文档 {URL}")
    assert callbacks.model.call_count == 4
    assert callbacks.confirm.call_count == 12


def test_single_paragraph_over_model_limit_reports_how_to_retry(entry):
    receive, set_document, callbacks = entry
    set_document([block("p1", "提交试验报告", "ou_zhangsan")])
    response = result("提交试验报告", "ou_zhangsan")
    callbacks.model.return_value = {**response, "tasks": response["tasks"] * 11}

    receive("om_over_limit", f"识别文档 {URL}")

    assert "分段填写" in callbacks.reply.call_args.args[1]
    assert repo.list_candidates() == []
    callbacks.confirm.assert_not_called()


def test_failure_in_later_document_batch_does_not_save_partial_results(entry, monkeypatch):
    receive, set_document, callbacks = entry
    monkeypatch.setattr(docx_import, "_MAX_CHARS", 47)
    set_document([block("p1", "提交试验报告", "ou_zhangsan"),
                  block("p2", "提交巡检报告", "ou_zhangsan")])
    callbacks.model.side_effect = [result("提交试验报告", "ou_zhangsan"), RuntimeError("temporary error")]

    receive("om_partial", f"识别文档 {URL}")

    assert callbacks.model.call_count == 2
    assert repo.list_candidates() == []
    callbacks.confirm.assert_not_called()
    assert "暂时失败" in callbacks.reply.call_args.args[1]


def test_document_permission_error_and_invalid_link_are_reported(entry):
    receive, _, callbacks = entry
    callbacks.read.return_value = SimpleNamespace(success=lambda: False, code=99991672)

    receive("om_invalid", "识别文档 https://example.feishu.cn.evil.example/docx/DemoDoc")
    callbacks.read.assert_not_called()
    assert "请发送" in callbacks.reply.call_args.args[1]
    receive("om_doc", f"识别文档 {URL}")
    assert "查看新版文档" in callbacks.reply.call_args.args[1]
    callbacks.model.assert_not_called()
    assert repo.list_candidates() == []


def test_wiki_link_uses_underlying_document_id_and_keeps_original_url(entry):
    receive, set_document, callbacks = entry
    callbacks.resolve.return_value = SimpleNamespace(success=lambda: True, data=SimpleNamespace(
        node=SimpleNamespace(obj_type="docx", obj_token="DemoDoc"),
    ))
    set_document([block("p1", "提交测试报告", "ou_zhangsan")])
    callbacks.model.return_value = result("提交测试报告", "ou_zhangsan")

    receive("om_wiki", f"识别文档 {WIKI_URL}?from=share")
    request = callbacks.resolve.call_args.args[0]
    assert request.token == "WikiNode" and request.obj_type == "wiki"
    candidate, = repo.list_candidates()
    assert candidate.source_doc_url == WIKI_URL
    assert candidate.assignee_open_ids == ["ou_zhangsan"]

    receive("om_direct", f"识别文档 {URL}")
    callbacks.confirm.assert_called_once()
    callbacks.model.assert_called_once()


@pytest.mark.parametrize(("code", "obj_type", "feedback"), [
    (131005, None, "未找到该节点"),
    (131006, None, "节点的阅读权限"),
    (99991672, None, "wiki:node:read"),
    (0, "sheet", "指向飞书新版文档"),
])
def test_wiki_errors_are_reported_before_requesting_document_blocks(entry, code, obj_type, feedback):
    receive, _, callbacks = entry
    data = SimpleNamespace(node=SimpleNamespace(obj_type=obj_type, obj_token="OtherDoc")) if obj_type else None
    callbacks.resolve.return_value = SimpleNamespace(success=lambda: not code, code=code, data=data)

    receive("om_wiki_error", f"识别文档 {WIKI_URL}")

    assert feedback in callbacks.reply.call_args.args[1]
    callbacks.read.assert_not_called()
    callbacks.model.assert_not_called()


def test_database_upgrade_keeps_existing_candidates(database):
    previous = save_one()
    with db.get_engine().begin() as conn:
        conn.exec_driver_sql("ALTER TABLE task_candidate DROP COLUMN source_doc_url")
        conn.exec_driver_sql("ALTER TABLE task_candidate DROP COLUMN source_doc_key")

    db.init_db()

    current = repo.get_candidate(previous.uid)
    assert current.title == previous.title and current.source_doc_url is None
