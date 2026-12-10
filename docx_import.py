"""将授权群提交的飞书文档段落转成待确认候选。"""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from datetime import datetime
from hashlib import sha256
import json
import os
import re
from urllib.parse import urlsplit

from lark_oapi.api.docx.v1 import ListDocumentBlockRequest
from lark_oapi.api.wiki.v2 import GetNodeSpaceRequest

import cards
import detector
import feishu_api
from models import Mention, MessageCommand
import repo
from schemas import MAX_TASKS_PER_MESSAGE, TaskRecognition

_COMMAND = "识别文档"
_HOST = re.compile(r"(?:[a-z0-9-]+\.)*(?:feishu\.cn|larksuite\.com|larkoffice\.com)")
_TOKEN = r"[a-zA-Z0-9]{1,64}"
_PATH = re.compile(rf"/(docx|wiki)/({_TOKEN})/?")
_TEXT_BLOCKS = ("text", "bullet", "ordered", "quote", "todo", *(f"heading{i}" for i in range(1, 10)))
_POOL = ThreadPoolExecutor(max_workers=2, thread_name_prefix="docx-import")
_MAX_PAGES = 10
_MAX_CHARS = 16000


class DocumentImportError(ValueError):
    """可以直接反馈给发起人的文档导入失败。"""


@dataclass(frozen=True)
class Paragraph:
    key: str
    text: str
    mentions: tuple[Mention, ...]


def _post_text(raw_content: str | None) -> str:
    """飞书富文本中的带标题链接从 a.href 取原始地址。"""
    try:
        payload = json.loads(raw_content)
    except (TypeError, ValueError):
        return ""
    if not isinstance(payload, dict):
        return ""
    rows = payload.get("content")
    if not isinstance(rows, list):
        return ""
    parts = []
    for row in rows:
        if not isinstance(row, list):
            continue
        for element in row:
            if not isinstance(element, dict):
                continue
            value = element.get("href") if element.get("tag") == "a" else element.get("text")
            if isinstance(value, str):
                parts.append(value)
    return " ".join(parts)


def parse_document_link(text: str) -> tuple[str, str, str]:
    markdown = re.fullmatch(r"\[[^\]\n]+\]\((https://[^\s()]+)\)", text)
    try:
        parsed = urlsplit(markdown[1] if markdown else text)
    except ValueError:
        parsed = urlsplit("")
    path = _PATH.fullmatch(parsed.path)
    if parsed.scheme != "https" or not _HOST.fullmatch(parsed.netloc.lower()) or not path:
        raise DocumentImportError("请发送「识别文档 链接」。支持飞书新版文档和知识库文档链接。")
    kind, token = path.groups()
    return kind, token, f"https://{parsed.netloc.lower()}/{kind}/{token}"


def resolve_document_id(kind: str, token: str) -> str:
    if kind == "docx":
        return token

    request = GetNodeSpaceRequest.builder().token(token).obj_type("wiki").build()
    response = feishu_api.get_client().wiki.v2.space.get_node(request)
    if not response.success() or response.data is None or response.data.node is None:
        if response.code in (99991672, 99991679):
            hint = "请在飞书应用后台发布「查看知识空间节点信息」权限（wiki:node:read）。"
        elif response.code == 131005:
            hint = "飞书未找到该节点。请从文档的「分享」重新复制链接，并检查应用的访问权限。"
        else:
            hint = "请确认应用有该知识库节点的阅读权限。"
        raise DocumentImportError(f"无法打开知识库文档（飞书代码 {response.code}）。{hint}")
    node = response.data.node
    if node.obj_type != "docx" or not re.fullmatch(_TOKEN, node.obj_token or ""):
        raise DocumentImportError("请提交指向飞书新版文档的知识库链接。")
    return node.obj_token


def _document_blocks(document_id: str, revision_id: int):
    client = feishu_api.get_client()
    page_token = ""
    seen_tokens = set()
    for _ in range(_MAX_PAGES):
        request = (ListDocumentBlockRequest.builder().document_id(document_id).user_id_type("open_id")
                   .document_revision_id(revision_id).page_size(200))
        if page_token:
            request.page_token(page_token)
        response = client.docx.v1.document_block.list(request.build())
        if not response.success() or response.data is None:
            raise DocumentImportError(
                f"读取文档失败（飞书代码 {response.code}）。"
                "请确认应用已发布「查看新版文档」权限，并将本文档共享给应用。"
            )
        yield from response.data.items or ()
        if not response.data.has_more:
            return
        page_token = response.data.page_token
        if not page_token or page_token in seen_tokens:
            raise DocumentImportError("飞书文档分页异常，请稍后重新提交链接。")
        seen_tokens.add(page_token)
    raise DocumentImportError("文档较长，请将待识别的任务段落放到一篇较短的新文档中再提交。")


def _paragraphs(document_id: str, chat_id: str, revision_id: int = -1) -> list[Paragraph]:
    paragraphs = {}
    bot_id = os.getenv("FEISHU_BOT_OPEN_ID", "")
    for block in _document_blocks(document_id, revision_id):
        for field in _TEXT_BLOCKS:
            content = getattr(block, field, None)
            if content is not None:
                break
        else:
            continue
        parts = []
        mentions = {}
        for element in content.elements or ():
            if element.text_run and element.text_run.content:
                parts.append(element.text_run.content)
            user_id = element.mention_user.user_id if element.mention_user else ""
            if user_id and user_id != bot_id and re.fullmatch(r"ou_[A-Za-z0-9_]+", user_id):
                name = "文档成员" + sha256(user_id.encode()).hexdigest()[:12]
                mention = Mention(f"@{name}", name, user_id)
                mentions[user_id] = mention
                parts.append(f" {mention.key} ")
        if not mentions or not block.block_id:
            continue
        text = " ".join("".join(parts).split())
        key = sha256("\0".join((chat_id, document_id, block.block_id, text, *mentions)).encode()).hexdigest()
        paragraphs[key] = Paragraph(key, text, tuple(mentions.values()))
    return list(paragraphs.values())


def _paragraph_batches(paragraphs: list[Paragraph]):
    batch = []
    length = 0
    for paragraph in paragraphs:
        size = len(paragraph.text)
        if size > _MAX_CHARS:
            raise DocumentImportError("有一个含 @ 的段落过长，请将其中的任务拆成更短的段落。")
        if batch and (len(batch) == MAX_TASKS_PER_MESSAGE or length + 1 + size > _MAX_CHARS):
            yield batch
            batch = []
            length = 0
        length += size + (1 if batch else 0)
        batch.append(paragraph)
    if batch:
        yield batch


def _recognize_batches(cmd: MessageCommand, paragraphs: list[Paragraph]):
    text = "\n".join(paragraph.text for paragraph in paragraphs)
    mentions = {mention.open_id: mention for paragraph in paragraphs for mention in paragraph.mentions}
    try:
        result = detector.detect(replace(cmd, text=text, text_raw=text, mentions=list(mentions.values())))
    except detector.TooManyCandidates as exc:
        if len(paragraphs) == 1:
            raise DocumentImportError(f"一个段落超过 {MAX_TASKS_PER_MESSAGE} 条候选，请将其中的任务分段填写。") from exc
    else:
        if len(result.tasks) < MAX_TASKS_PER_MESSAGE or len(paragraphs) == 1:
            yield result, paragraphs
            return
    # 达到模型响应上限时再拆分，避免同一批中排在后面的任务被截掉。
    middle = len(paragraphs) // 2
    yield from _recognize_batches(cmd, paragraphs[:middle])
    yield from _recognize_batches(cmd, paragraphs[middle:])


def _ground_document_tasks(result: TaskRecognition, paragraphs: list[Paragraph], url: str):
    tasks = []
    sources = []
    for task in result.tasks:
        evidence = task.evidence.strip()
        if not evidence:
            continue
        matches = [paragraph for paragraph in paragraphs if evidence in paragraph.text]
        supported = [paragraph for paragraph in matches if set(task.assignee_mention_ids).issubset(
            mention.open_id for mention in paragraph.mentions
        )]
        # 证据须能定位原文段落。证据唯一时，可保留身份需要人工补齐的候选。
        if len(supported) == 1:
            paragraph = supported[0]
        elif len(matches) == 1:
            paragraph = matches[0]
        else:
            continue
        owners = {mention.open_id for mention in paragraph.mentions}
        filtered = [owner for owner in task.assignee_mention_ids if owner in owners]
        if not filtered or len(filtered) != len(task.assignee_mention_ids):
            task.assignee_mention_ids = filtered
            if "assignee" not in task.missing_fields:
                task.missing_fields.append("assignee")
        tasks.append(task)
        sources.append(repo.DocumentCandidateSource(url, paragraph.key, paragraph.text))
    return result.model_copy(update={"tasks": tasks}), sources


def import_document(cmd: MessageCommand, document_id: str, url: str, *, push_cards: bool,
                    enqueue_cards_at: datetime | None = None, revision_id: int = -1) -> str:
    paragraphs = _paragraphs(document_id, cmd.chat_id, revision_id)
    if not paragraphs:
        return "文档正文里没有可识别的真实 @。请在文档里输入 @ 并从飞书列表选择成员。"
    imported = repo.existing_document_keys({paragraph.key for paragraph in paragraphs})
    pending = [paragraph for paragraph in paragraphs if paragraph.key not in imported]
    if not pending:
        return "这篇文档的 @ 段落已导入。修改或补充任务段落后可重新提交。"

    batches = []
    saturated_paragraph = False
    for paragraphs in _paragraph_batches(pending):
        for result, source_paragraphs in _recognize_batches(cmd, paragraphs):
            saturated_paragraph |= len(result.tasks) == MAX_TASKS_PER_MESSAGE
            batches.append(_ground_document_tasks(result, source_paragraphs, url))
    if not any(result.tasks for result, _ in batches):
        return "带 @ 的段落里暂未识别到明确任务。可以在同一段写上负责人、要做的事、交付物和截止时间。"

    saved = repo.save_document_candidates(batches, cmd, enqueue_cards_at=enqueue_cards_at)
    if not saved:
        return "此次识别的任务段落已导入。"
    if push_cards:
        for candidate in saved:
            feishu_api.push_confirm_card(candidate, cards.build_candidate_card(candidate))
    reply = f"从飞书文档识别到 {len(saved)} 条待确认任务。"
    if saturated_paragraph:
        reply += f"有段落已达到 {MAX_TASKS_PER_MESSAGE} 条候选上限，可拆分该段后补充识别。"
    return reply


def _run(cmd: MessageCommand, kind: str, token: str, url: str, push_cards: bool) -> None:
    try:
        reply = import_document(cmd, resolve_document_id(kind, token), url, push_cards=push_cards)
    except DocumentImportError as exc:
        reply = str(exc)
    except Exception as exc:
        print(f"[DOCX] 文档识别失败：{type(exc).__name__}")
        reply = "飞书文档识别暂时失败，请稍后重新提交链接。"
    feishu_api.send_text_to_user(cmd.sender_open_id, reply, message_key=f"docx-import:{cmd.message_id}")


def route(cmd: MessageCommand, raw_post: str | None, *, push_cards: bool) -> bool:
    if cmd.chat_type != "group" or cmd.message_type not in ("text", "post"):
        return False
    text = _post_text(raw_post) if cmd.message_type == "post" else cmd.text_raw
    parts = text.split(maxsplit=1)
    if not parts or parts[0] != _COMMAND:
        return False
    if not cmd.sender_open_id:
        return True
    try:
        kind, token, url = parse_document_link(parts[1] if len(parts) == 2 else "")
    except DocumentImportError as exc:
        feishu_api.send_text_to_user(cmd.sender_open_id, str(exc), message_key=f"docx-import:{cmd.message_id}")
    else:
        _POOL.submit(_run, cmd, kind, token, url, push_cards)
    return True
