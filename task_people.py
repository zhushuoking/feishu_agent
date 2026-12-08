"""Encode parsed Feishu assignee identities for Base personnel fields."""
import logging
import re


def valid_open_id(value):
    return isinstance(value, str) and re.fullmatch(r'ou_[A-Za-z0-9_]+', value) is not None


def people(values, task_uid, role='负责人'):
    values = list(dict.fromkeys(values))
    invalid = sum(not valid_open_id(value) for value in values)
    if invalid:
        logging.getLogger(__name__).warning(
            '人员待核查 task=%s field=%s invalid=%d reason=缺少有效 open_id，原值保留在任务库',
            task_uid, role, invalid,
        )
    return [{'id': value} for value in values if valid_open_id(value)]
