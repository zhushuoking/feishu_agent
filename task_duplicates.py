"""Read-only historical business duplicate report. No Agent runtime hooks."""
import argparse
from collections import Counter, defaultdict
from contextlib import closing
from datetime import datetime
from difflib import SequenceMatcher
from itertools import combinations
import json
from pathlib import Path
import re
import sqlite3
import unicodedata

from task_people import valid_open_id

ALIASES = {'把接口跑完': '完成接口测试', '接口跑一遍': '接口测试',
           '最终测试结果': '测试报告', '整理测试结果': '提交测试报告'}
GENERIC = re.compile(r'任务|工作|报告|完成|提交|整理|跟进|处理|测试')
RECURRENCE = re.compile(r'每周|周报|周例会|每日|日报|每月|月报')

TERMINAL = {'DONE', 'CANCELLED'}


def normalize(text):
    text = unicodedata.normalize('NFKC', text or '').casefold()
    for source, target in ALIASES.items():
        text = text.replace(source, target)
    return re.sub(r'[^\w\u3400-\u9fff]+', '', text)


def similarity(a, b):
    a, b = normalize(a), normalize(b)
    if not a or not b:
        return 0.0

    def weights(text):
        result = [1.0] * len(text)
        for match in GENERIC.finditer(text):
            result[match.start():match.end()] = [0.2] * len(match[0])
        return result

    wa, wb = weights(a), weights(b)
    matched = sum(min(wa[i + k], wb[j + k])
                  for i, j, length in SequenceMatcher(None, a, b, autojunk=False).get_matching_blocks()
                  for k in range(length))
    return 2 * matched / (sum(wa) + sum(wb))


def tags(task):
    text = ' '.join(task.get(k) or '' for k in ('title', 'description'))
    project = re.search(r'(?:项目[:：]\s*([\w-]+)|([a-zA-Z][0-9a-zA-Z_-]*)项目)', text)
    version = re.search(r'(?<![\w.])v(\d+(?:\.\d+)*)(?![\d.])', text, re.I)
    return (next(filter(None, project.groups())).casefold() if project else '',
            version[1] if version else '')


def day(value):
    return datetime.fromisoformat(value).date() if value else None


def compare(a, b, *, low=0.48, medium=0.62, high=0.80, window=30, audit=False):
    common = a['owners'] & b['owners']
    start, end = day(a['deadline_at']), day(b['deadline_at'])
    difference = abs((start - end).days) if start and end else None
    created_a, created_b = day(a.get('created_at')), day(b.get('created_at'))
    age = abs((created_a - created_b).days) if created_a and created_b else None
    title = similarity(a['title'], b['title'])
    description = similarity(a['description'], b['description'])
    deliverable = similarity(a['deliverable'], b['deliverable'])
    content = max(title, description)
    gates = []
    if a['status'] in TERMINAL or b['status'] in TERMINAL:
        gates.append('含已完成或取消任务')
    if age is not None and age > window:
        gates.append('超出创建时间窗口')
    if start and end:
        for task in (a, b):
            recurring = RECURRENCE.search(task['title'] + (task['description'] or ''))
            if recurring:
                label = recurring[0]
                period = (lambda d: d) if label in ('每日', '日报') else (
                    (lambda d: (d.year, d.month)) if label in ('每月', '月报')
                    else (lambda d: d.isocalendar()[:2]))
                if period(start) != period(end):
                    gates.append('周期不同')
                    break
    if not common and a['chat_id'] != b['chat_id'] and not (content >= .85 and deliverable >= .8):
        gates.append('跨群且无共同负责人，具体内容或交付物证据不足')
    if content < .42:
        gates.append('工作内容相似度不足')
    exclusions = []
    pa, va = tags(a)
    pb, vb = tags(b)
    for label, x, y in [('项目', pa, pb), ('版本', va, vb)]:
        if x and y and x != y:
            exclusions.append(f'{label}不同')
    if a['deliverable'] and b['deliverable'] and deliverable <= 0.50:
        exclusions.append('交付物明显不同')
    if a['description'] and b['description'] and description < 0.25:
        exclusions.append('描述明显不同')
    overlap = len(common) / max(1, len(a['owners'] | b['owners']))
    # Text dominates. Missing details contribute no evidence.
    score = (0.32 * title + 0.23 * description + 0.21 * deliverable +
             0.14 * overlap + 0.05 * (a['chat_id'] == b['chat_id']) +
             0.05 * (difference is not None and difference <= 2))
    if not common:
        score = min(score, max(0, high - 0.0001))
    if exclusions:
        score = min(score, max(0, low - 0.01))
    same_output = deliverable >= .9
    same_work = content >= .65 and same_output
    deadline_changed = bool(a['deadline_at'] and b['deadline_at'] and
                            datetime.fromisoformat(a['deadline_at']) != datetime.fromisoformat(b['deadline_at']))
    followup = any(re.search(r'延期|催办|再跟进|补充', t['title'] + (t['description'] or '')) for t in (a, b))
    adjustment = same_work and (deadline_changed or followup) and not exclusions
    if adjustment and not gates:
        score = max(score, medium)
    if score < low:
        gates.append('低于候选阈值')
    if gates and not audit:
        return None
    level = '高度疑似重复' if score >= high else '可能重复' if score >= medium else '低置信度'
    if gates:
        level = '未命中'
    owner = f'{len(common)} 位真实负责人重叠，占并集 {overlap:.0%}'
    deadline = f'截止日期相差 {difference} 天' if difference is not None else '缺少可比较的截止日期'
    project = '项目一致' if pa and pa == pb else '项目未确认'
    reason = f'{owner}，标题相似度 {title:.0%}，描述相似度 {description:.0%}，交付物相似度 {deliverable:.0%}，{deadline}，{project}'
    if exclusions:
        reason += '。反证：' + '、'.join(exclusions)
    relation = ('not_candidate' if gates else
                'adjustment' if adjustment else
                'duplicate' if same_work and not deadline_changed else 'uncertain')
    action = {
        'not_candidate': '核对是否漏掉同一项工作',
        'adjustment': '核对是否为原任务调整截止时间或补充',
        'duplicate': '核对是否为同一项重复布置的工作',
        'uncertain': '人工核对是否关联原任务',
    }[relation]
    if deadline_changed and difference == 0:
        deadline = '同日但截止时刻不同'
        reason += '。截止时刻不同'
    return dict(task_id=a['uid'], candidate_task_id=b['uid'], similarity_score=round(score, 4),
                confidence_level=level, relation=relation, owner_evidence=owner, title_evidence=f'{title:.0%}',
                description_evidence=f'{description:.0%}', deadline_evidence=deadline,
                project_evidence=project, exclusion_evidence=exclusions + gates, reason=reason, suggested_action=action)


def read_tasks(database):
    uri = Path(database).resolve().as_uri() + '?mode=ro'
    with closing(sqlite3.connect(uri, uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute('PRAGMA query_only=ON')
        conn.execute('BEGIN')
        owners = defaultdict(set)
        for task_id, identity in conn.execute("SELECT task_id, open_id FROM task_assignee WHERE role='owner'"):
            if valid_open_id(identity):
                owners[task_id].add(identity)
        tasks = [dict(row, owners=owners[row['id']]) for row in conn.execute(
            'SELECT id, uid, chat_id, title, description, deliverable, deadline_at, created_at, status FROM task ORDER BY id'
        )]
    return tasks


def scan(database, **options):
    tasks = read_tasks(database)
    pairs = [result for a, b in combinations(tasks, 2) if (result := compare(a, b, **options))]
    return dict(tasks=len(tasks), distribution=dict(Counter(p['confidence_level'] for p in pairs)), candidates=pairs)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('database', type=Path)
    parser.add_argument('--output', type=Path, default=Path('outputs/task_duplicates.json'))
    for name, default in [('low', .48), ('medium', .62), ('high', .80)]:
        parser.add_argument('--' + name, type=float, default=default)
    parser.add_argument('--window', type=int, default=30)
    args = parser.parse_args()
    if not 0 <= args.low < args.medium < args.high <= 1 or args.window < 1:
        parser.error('阈值须递增且在 0 到 1 之间，时间窗口须为正')
    report = scan(args.database, low=args.low, medium=args.medium, high=args.high, window=args.window)
    args.output.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with args.output.open('x', encoding='utf-8') as stream:
        json.dump(report, stream, ensure_ascii=False, indent=2)
    print(json.dumps({'tasks': report['tasks'], 'distribution': report['distribution']}, ensure_ascii=False))


if __name__ == '__main__':
    main()
