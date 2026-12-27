"""桃桃漫劇：批量发行流水线。"""


class ItemError(Exception):
    """只影响这一部；记录后继续下一部。"""


class SystemPause(Exception):
    """登录失效、额度用完、空间不足等；保存进度并暂停整批。"""
