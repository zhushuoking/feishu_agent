"""从指定飞书文档或云盘文件夹自动生成待确认任务。"""

import argparse
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timedelta
from hashlib import sha256
import os
import re
import sqlite3

from dotenv import load_dotenv
from lark_oapi.api.docx.v1 import GetDocumentRequest
from lark_oapi.api.drive.v1 import ListFileRequest

import db
import docx_import
import feishu_api
from models import MessageCommand, TZ_SHANGHAI
import permissions
import repo


@dataclass(frozen=True)
class DocumentVersion:
    document_id: str
    url: str
    version: int
    saved_at: datetime
    revision_id: int = -1


@dataclass(frozen=True)
class WatchTarget:
    chat_id: str
    recipient: str
    link: tuple[str, str, str] | None
    folder: str


def _configured_target() -> WatchTarget | None:
    url = os.getenv("FEISHU_DOCX_WATCH_URL", "").strip()
    folder = os.getenv("FEISHU_DOCX_WATCH_FOLDER_TOKEN", "").strip()
    if not url and not folder:
        return None
    if url and folder:
        raise docx_import.DocumentImportError("请在 FEISHU_DOCX_WATCH_URL 和 FEISHU_DOCX_WATCH_FOLDER_TOKEN 中选择一项。")
    if folder and not re.fullmatch(r"[A-Za-z0-9]{1,128}", folder):
        raise docx_import.DocumentImportError("FEISHU_DOCX_WATCH_FOLDER_TOKEN 需要填写飞书文件夹 token。")
    chat_id = os.getenv("FEISHU_DOCX_WATCH_CHAT_ID", "").strip()
    if not permissions.chat_enabled(chat_id):
        raise docx_import.DocumentImportError("FEISHU_DOCX_WATCH_CHAT_ID 需要填写一个已启用的授权群。")
    recipient = os.getenv("FEISHU_DOCX_WATCH_RECIPIENT_OPEN_ID", "").strip()
    if not re.fullmatch(r"ou_[A-Za-z0-9_]+", recipient):
        raise docx_import.DocumentImportError("FEISHU_DOCX_WATCH_RECIPIENT_OPEN_ID 需要填写收卡人的 open_id。")
    return WatchTarget(chat_id, recipient, docx_import.parse_document_link(url) if url else None, folder)


def _single_document(link: tuple[str, str, str], now: datetime) -> list[DocumentVersion]:
    kind, token, url = link
    document_id = docx_import.resolve_document_id(kind, token)
    request = GetDocumentRequest.builder().document_id(document_id).build()
    response = feishu_api.get_client().docx.v1.document.get(request)
    document = response.data.document if response.success() and response.data else None
    if not document or document.revision_id is None:
        raise docx_import.DocumentImportError(f"无法读取自动识别文档的版本（飞书代码 {response.code}）")
    return [DocumentVersion(document_id, url, document.revision_id, now, document.revision_id)]


def _folder_documents(folder: str) -> list[DocumentVersion]:
    api = feishu_api.get_client().drive.v1.file
    token = ""
    seen_tokens = set()
    documents = {}
    while True:
        request = ListFileRequest.builder().folder_token(folder).user_id_type("open_id").page_size(200)
        if token:
            request.page_token(token)
        response = api.list(request.build())
        if not response.success() or not response.data:
            raise docx_import.DocumentImportError(
                f"无法列出自动识别文件夹（飞书代码 {response.code}）。"
                "请检查应用的文件夹阅读权限和 space:document:retrieve 授权。"
            )
        for file in response.data.files or ():
            if file.type != "docx" or not file.token or not file.url or not file.modified_time:
                continue
            try:
                _, _, url = docx_import.parse_document_link(file.url)
            except docx_import.DocumentImportError:
                continue
            saved_at = datetime.fromtimestamp(file.modified_time, TZ_SHANGHAI)
            documents[file.token] = DocumentVersion(file.token, url, file.modified_time, saved_at)
        if not response.data.has_more:
            return list(documents.values())
        token = response.data.next_page_token
        if not token or token in seen_tokens:
            raise docx_import.DocumentImportError("自动识别文件夹的分页结果异常")
        seen_tokens.add(token)


def _read_documents(target: WatchTarget, now: datetime) -> list[DocumentVersion]:
    return _single_document(target.link, now) if target.link else _folder_documents(target.folder)


def _scan(now: datetime, target: WatchTarget) -> None:
    location = target.link[2] if target.link else target.folder
    key = sha256("\0".join((os.getenv("FEISHU_APP_ID", ""), target.chat_id, location)).encode()).hexdigest()
    documents = _read_documents(target, now)
    versions = repo.get_docx_watch_versions(key)
    if versions is None and not target.link:
        repo.save_docx_watch_versions(key, {doc.document_id: doc.version for doc in documents})
        print(f"[DOCX] 自动识别文件夹已登记 {len(documents)} 篇现有文档的版本")
        return

    versions = {} if versions is None else versions
    for document in documents:
        if document.version <= versions.get(document.document_id, -1):
            continue
        if not target.link and now - document.saved_at < timedelta(seconds=10):
            continue
        identity = "docx_" + sha256(f"{key}:{document.document_id}:{document.version}".encode()).hexdigest()[:48]
        command = MessageCommand(
            event_id=identity, message_id=identity, chat_id=target.chat_id, chat_type="group",
            sender_open_id=target.recipient, sender_type="user", text_raw="", text="", sent_at=document.saved_at,
        )
        try:
            result = docx_import.import_document(
                command, document.document_id, document.url, push_cards=False,
                enqueue_cards_at=now, revision_id=document.revision_id,
            )
        except docx_import.DocumentImportError as exc:
            print(f"[DOCX] 自动读取文档待重试：{exc}")
            continue
        except Exception as exc:
            print(f"[DOCX] 自动识别文档待重试：{type(exc).__name__}")
            continue
        versions[document.document_id] = document.version
        repo.save_docx_watch_versions(key, versions)
        print(f"[DOCX] 自动识别：{result}")


def tick(now: datetime) -> None:
    try:
        target = _configured_target()
        if target is None:
            return
        with closing(sqlite3.connect(db.current_db_path() + ".docx-watch-lock.db", timeout=0)) as lock:
            lock.execute("BEGIN IMMEDIATE")
            _scan(now, target)
    except sqlite3.OperationalError as exc:
        if exc.sqlite_errorcode not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
            print(f"[DOCX] 自动识别数据库异常：{type(exc).__name__}")
    except docx_import.DocumentImportError as exc:
        print(f"[DOCX] 自动读取失败：{exc}")
    except Exception as exc:
        print(f"[DOCX] 自动识别失败：{type(exc).__name__}")


def main() -> None:
    parser = argparse.ArgumentParser(description="检查飞书文档自动识别的配置和飞书读取权限")
    parser.add_argument("--check", action="store_true", help="验证配置和飞书文档元数据或文件夹清单")
    if not parser.parse_args().check:
        parser.error("请使用 --check")
    load_dotenv()
    try:
        target = _configured_target()
        if target is None:
            raise docx_import.DocumentImportError("当前未配置自动识别的文档或文件夹。")
        documents = _read_documents(target, db.now())
    except docx_import.DocumentImportError as exc:
        parser.exit(1, f"{exc}\n")
    except Exception as exc:
        parser.exit(1, f"飞书连接检查失败（{type(exc).__name__}）。\n")
    if target.link:
        print("文档自动识别配置有效，飞书文档元数据可读取。")
    else:
        print(f"文档自动识别配置有效，已读取文件夹中的 {len(documents)} 篇新版文档。")


if __name__ == "__main__":
    main()
