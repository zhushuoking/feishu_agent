import pytest

from task_duplicates import compare
from task_people import people


def task(uid, **overrides):
    return dict(uid=uid, **(dict(status='IN_PROGRESS', owners={'ou_a'}, chat_id='chat',
                              title='完成接口测试并提交报告', description='运行接口用例核对返回结果',
                              deliverable='测试报告', deadline_at='2026-12-04',
                              created_at='2026-12-01') | overrides))


@pytest.mark.parametrize('values, expected', [
    (['ou_a'], ['ou_a']),
    (['ou_a', 'ou_b', 'ou_a'], ['ou_a', 'ou_b']),
    (['ou_a', '同名成员', 'ou_b'], ['ou_a', 'ou_b']),
    ([None], []),
])
def test_personnel_payload(values, expected):
    assert people(values, 'test') == [{'id': value} for value in expected]


def test_same_work_and_deadline_adjustment():
    assert compare(task('a'), task('b'))['confidence_level'] == '高度疑似重复'
    result = compare(task('a'), task('b', deadline_at='2026-12-07'))
    assert '调整截止' in result['suggested_action']


def test_project_version_and_description_exclusions():
    a = task('a', title='A项目 接口测试 v1')
    b = task('b', title='B项目 接口测试 v2', description='组织团队安排发布会')
    assert compare(a, b, audit=True)['exclusion_evidence'][:3] == ['项目不同', '版本不同', '描述明显不同']


def test_shared_owner_and_paraphrase():
    a = task('a', owners={'ou_a', 'ou_b'})
    b = task('b', owners={'ou_b', 'ou_c'}, title='把接口跑完，提交报告')
    assert '1 位' in compare(a, b)['owner_evidence']
    assert compare(a, task('b', owners={'ou_b'}, title='购买设备',
                           description='整理采购预算', deliverable='采购单')) is None


def test_recurrence_and_completed_tasks():
    a = task('a', title='每周提交周报')
    assert compare(a, task('b', title=a['title'], deadline_at='2026-12-11')) is None
    assert compare(task('a', status='DONE'), task('b')) is None


def test_common_words_do_not_make_unrelated_work_a_candidate():
    a = task('a', title='完成论文并提交报告', description=None, deliverable='论文报告')
    b = task('b', title='完成测试并提交报告', description=None, deliverable='测试报告')
    assert compare(a, b) is None


def test_different_owners_can_match_with_specific_evidence():
    result = compare(task('a'), task('b', owners={'ou_other'}, chat_id='another'))
    assert result and result['confidence_level'] == '可能重复'


def test_version_conflict_with_same_deliverable():
    a = task('a', title='接口测试 v1')
    b = task('b', title='接口测试 v2')
    assert compare(a, b) is None
    assert '版本不同' in compare(a, b, audit=True)['exclusion_evidence']


def test_recurring_testing_is_distinct_between_weeks():
    a = task('a', title='每周五进行接口测试')
    b = task('b', title=a['title'], deadline_at='2026-12-11')
    assert '周期不同' in compare(a, b, audit=True)['exclusion_evidence']
