"""Write newly created tasks to one verified Base from the normal Worker."""

import argparse
from contextlib import closing
import json
import os
from pathlib import Path
import re
import sqlite3

import db
import permissions


ROOT = Path(__file__).resolve().parent / ".local" / "feishu-tables"
CONFIG = ROOT / "config.json"
VERIFIED = ROOT / "verified.json"
TASK_FIELDS = {
    "议题": 1, "开始时间": 5, "结束时间": 5, "负责人": 11, "来源群": 1,
    "原始消息ID": 1, "状态": 3, "日程ID": 1, "日历ID": 1,
}


def read_json(path):
    value = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(value, dict):
        raise ValueError(f"{path.name} 必须是 JSON 对象")
    return value


def target_policy(config):
    target = config.get("task_table")
    if not isinstance(target, dict):
        raise ValueError("缺少 task_table 配置")
    app_token, table_id = target.get("app_token"), target.get("table_id")
    if (not isinstance(app_token, str) or not re.fullmatch(r"[A-Za-z0-9]+", app_token)
            or not isinstance(table_id, str) or not re.fullmatch(r"tbl[A-Za-z0-9]+", table_id)):
        raise ValueError("无效的飞书 Base ID 或数据表 ID")
    chat = config.get("chat_id")
    if not isinstance(chat, str) or not permissions.chat_enabled(chat):
        raise ValueError("写表来源群须在已授权群中")
    app_id = os.getenv("FEISHU_APP_ID", "").strip()
    if not app_id:
        raise ValueError("缺少飞书应用 ID")
    return {
        "app_id": app_id, "tenant": os.getenv("FEISHU_TENANT_KEY", "").strip(),
        "chat": chat, "database": str(Path(db.current_db_path()).resolve()),
        "task_table_app": app_token, "task_table_table": table_id,
    }


def list_fields(policy):
    from calendar_api import _request

    path = f"/bitable/v1/apps/{policy['task_table_app']}/tables/{policy['task_table_table']}/fields"
    fields = []
    params = {"page_size": 100}
    while True:
        ok, data, error = _request("GET", path, params=params)
        if not ok:
            raise ValueError(f"飞书字段读取失败：{error}")
        fields.extend(data.get("items") or [])
        if not data.get("has_more"):
            return fields
        page = data.get("page_token")
        if not page or page == params.get("page_token"):
            raise ValueError("飞书字段分页未完整返回")
        params["page_token"] = page


def verify():
    policy = target_policy(read_json(CONFIG))
    fields = {field["field_name"]: field for field in list_fields(policy)}
    invalid = [name for name, kind in TASK_FIELDS.items() if fields.get(name, {}).get("type") != kind]
    if invalid:
        raise ValueError("缺少字段或类型不符：" + "、".join(invalid))
    options = {item["name"] for item in fields["状态"].get("property", {}).get("options", [])}
    if not {"已进日历", "已完成", "已取消"} <= options:
        raise ValueError("测试表缺少已进日历、已完成或已取消状态")
    if VERIFIED.exists():
        existing = read_json(VERIFIED)
        if existing.get("target") != policy:
            raise ValueError("目标已变更，须先处理现有写表配置与账本")
        return existing["cutoff"]
    source = Path(policy["database"]).as_uri() + "?mode=ro"
    with closing(sqlite3.connect(source, uri=True)) as connection:
        cutoff = connection.execute("SELECT coalesce(max(id), 0) FROM task").fetchone()[0]
    with VERIFIED.open("x", encoding="utf-8") as stream:
        json.dump({"target": policy, "cutoff": cutoff}, stream)
    return cutoff


def tick():
    if not CONFIG.exists() or os.getenv("LIVE_AUTHORIZATION_FILE"):
        return
    try:
        config = read_json(CONFIG)
        if config.get("enabled") is not True:
            return
        policy = target_policy(config)
        verification = read_json(VERIFIED)
        cutoff = verification.get("cutoff")
        if verification.get("target") != policy or type(cutoff) is not int or cutoff < 0:
            raise ValueError("写表目标或任务分界尚未核验")
        policy.update(task_table_cutoff=cutoff, task_table_db=str(ROOT / "tasks.sqlite3"),
                      application_calendar=os.getenv("CALENDAR_SYNC_MODE", "application") == "application")
        from task_table_sync import Mirror, SDKMirror

        with closing(sqlite3.connect(ROOT / "worker-lock.sqlite3", timeout=0)) as lock:
            lock.execute("BEGIN IMMEDIATE")
            Mirror(policy).tick(SDKMirror(policy))
    except Exception as exc:
        print(f"[TABLES] 写表未完成：{type(exc).__name__}: {exc}")


if __name__ == "__main__":
    from dotenv import load_dotenv

    parser = argparse.ArgumentParser(description="只读核验飞书写表目标")
    parser.add_argument("--verify", action="store_true", required=True)
    parser.parse_args()
    load_dotenv()
    db.configure()
    try:
        cutoff = verify()
    except (OSError, ValueError, sqlite3.Error) as exc:
        parser.exit(1, f"未通过核验：{exc}\n")
    print(f"字段核验通过。同步范围为新任务（任务 ID > {cutoff}）。")
