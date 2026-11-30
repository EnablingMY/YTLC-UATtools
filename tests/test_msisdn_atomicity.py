# ATOMICITY TEST — 锁定 remove_trailing_zero 的"单事务原子"契约（TDD RED→GREEN）。
#
# 演进说明：本文件原为阶段 A 的"两表非原子"characterization 测试
#   （test_first_update_subs_is_committed_before_second_update_fails，锁定
#   execute() 逐条 commit 的现状）。本卡将其重命名为
#   test_second_update_failure_rolls_back_first_update，断言改为原子契约；
#   并新增成功路径测试 test_success_commits_once_after_both_updates。
#
# 契约（与 OracleClient.atomic() 的序列一致）：
#   - 失败路径：两条 UPDATE 都发起（subs 在前、crm.acc_nbr 在后），之后
#     rollback 恰 1 次、commit 0 次 → 第一次 UPDATE 未被独立提交，随事务回滚。
#   - 成功路径：两条 UPDATE 都发起后，commit 恰 1 次、rollback 0 次，
#     且 commit 发生在两条 execute 之后 → 两表同事务、单次提交。
#
# Mock 点：OracleClient.get_connection（连接边界，返回 fake connection/cursor），
#          让真实生产代码的事务边界逻辑原样执行；不 mock
#          service.remove_trailing_zero 本身。不连真实 DB/SSH/Redis。
import threading
import unittest
from unittest.mock import patch

from connections.db_client import OracleClient
from core.errors import DatabaseQueryError
from core.models import MsisdnInfo
from services.msisdn_service import MsisdnService


def _make_info() -> MsisdnInfo:
    return MsisdnInfo(
        msisdn='8613800000000',
        acct_id='1001',
        acct_name='Acct A',
        acct_nbr='8613800000000',
        cust_name='Cust B',
        cust_code='C0001',
        acc_nbr_id='ID-777',          # 走带 ACC_NBR_ID 的第二条 UPDATE 分支
        new_msisdn='861380000000',
    )


class _FakeCursor:
    """fake cursor：默认 crm.acc_nbr UPDATE 抛异常；fail_on_crm=False 时成功。"""

    def __init__(self, log, fail_on_crm=True):
        self._log = log
        self._fail_on_crm = fail_on_crm
        self.rowcount = 1

    def execute(self, sql, params=None):
        self._log.append((sql, 'execute-sql'))
        if self._fail_on_crm and 'crm.acc_nbr' in sql:
            raise RuntimeError('simulated second UPDATE failure (crm.acc_nbr)')

    def close(self):
        pass


class _FakeConnection:
    """fake connection：commit/rollback 记入共享 log，供断言调用序列。"""

    def __init__(self, log, fail_on_crm=True):
        self._log = log
        self._fail_on_crm = fail_on_crm

    def cursor(self):
        return _FakeCursor(self._log, self._fail_on_crm)

    def commit(self):
        self._log.append(('COMMIT', 'commit'))

    def rollback(self):
        self._log.append(('ROLLBACK', 'rollback'))

    def close(self):
        pass


class TestMsisdnRemoveTrailingZeroAtomic(unittest.TestCase):
    """锁定原子契约：两表 UPDATE 同事务，要么一起提交、要么一起回滚。"""

    def test_second_update_failure_rolls_back_first_update(self):
        # -- 安排 --
        info = _make_info()
        db = object.__new__(OracleClient)
        db._lock = threading.RLock()  # object.__new__ 绕过 __init__，补最小锁字段
        service = MsisdnService(db=db)
        log = []  # 按序记录 (内容, 动作类型)，断言调用序列

        with patch.object(OracleClient, 'get_connection',
                          return_value=_FakeConnection(log)):
            # -- 动作：真实 service + 真实事务边界逻辑 --
            with self.assertRaises(DatabaseQueryError) as ctx:
                service.remove_trailing_zero(info)

        self.assertIn('simulated second UPDATE failure', str(ctx.exception))

        # -- 原子契约断言 --
        exec_idx = [i for i, e in enumerate(log) if e[1] == 'execute-sql']
        commit_idx = [i for i, e in enumerate(log) if e[1] == 'commit']
        rollback_idx = [i for i, e in enumerate(log) if e[1] == 'rollback']

        # 1) 两条 UPDATE 都已发起，顺序：subs 在前，crm.acc_nbr 在后；
        self.assertEqual(len(exec_idx), 2, log)
        self.assertIn('subs', log[exec_idx[0]][0])
        self.assertIn('crm.acc_nbr', log[exec_idx[1]][0])

        # 2) rollback 恰 1 次，且两条 execute 都发生在 rollback 之前
        #    → 第一条 UPDATE 未被独立提交，随同一条事务整体回滚；
        self.assertEqual(len(rollback_idx), 1, log)
        self.assertLess(exec_idx[1], rollback_idx[0], log)

        # 3) commit 0 次 → 失败路径不允许任何部分提交；
        self.assertEqual(len(commit_idx), 0, log)

    def test_success_commits_once_after_both_updates(self):
        # -- 安排 --
        info = _make_info()
        db = object.__new__(OracleClient)
        db._lock = threading.RLock()  # object.__new__ 绕过 __init__，补最小锁字段
        service = MsisdnService(db=db)
        log = []

        with patch.object(OracleClient, 'get_connection',
                          return_value=_FakeConnection(log, fail_on_crm=False)):
            # -- 动作：成功路径，不抛异常 --
            service.remove_trailing_zero(info)

        # -- 原子契约断言 --
        exec_idx = [i for i, e in enumerate(log) if e[1] == 'execute-sql']
        commit_idx = [i for i, e in enumerate(log) if e[1] == 'commit']
        rollback_idx = [i for i, e in enumerate(log) if e[1] == 'rollback']

        # 1) 两条 UPDATE 都已发起，顺序：subs 在前，crm.acc_nbr 在后；
        self.assertEqual(len(exec_idx), 2, log)
        self.assertIn('subs', log[exec_idx[0]][0])
        self.assertIn('crm.acc_nbr', log[exec_idx[1]][0])

        # 2) commit 恰 1 次，且发生在两条 execute 之后 → 单次原子提交；
        self.assertEqual(len(commit_idx), 1, log)
        self.assertGreater(commit_idx[0], exec_idx[1], log)

        # 3) rollback 0 次 → 成功路径不回滚；
        self.assertEqual(len(rollback_idx), 0, log)


if __name__ == '__main__':
    unittest.main()
