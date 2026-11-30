# CONCURRENCY TEST — 锁定 OracleClient 全局 RLock 的串行化契约。
#
# 同步机制：threading.Event（started/inside/release/done/gate），严禁 time.sleep
# 作为并发窗口依据；所有有界等待均为 Event.wait(timeout)。
#
# 互斥观测原理：fake connection/cursor 只会在"真实锁被持有"的代码窗口内被创建
# 与使用，因此 _FakeConnection.cursor()/_FakeCursor 维护持锁者深度计数
# holder=[tid, depth]：另一线程在持锁窗口内开 cursor / execute 会被立即判为
# RACE-DETECTED 并抛 AssertionError（锁失效时的强断言，不依赖时序运气）。
#
# patch 策略：get_connection 的 patch 统一由主线程包住两个线程的完整生命周期，
# 避免各线程自带 patch 在进入/退出时互相覆盖、偶发打到真 oracledb.connect。
#
# 三个测试（对应完成定义 3）：
#   1. test_two_threads_exclusive_start_finish —— 两线程 atomic 窗口互斥：
#      A 持锁期间 B 必须阻塞在锁外（Event 证明），A commit 后 B 才能进入；
#   2. test_same_thread_reentrant —— 同线程重入：atomic() 窗口内再进
#      query_one / execute / commit / rollback 不死锁（Lock 会死锁，RLock 必须
#      PASS；独立线程 + 15s 有界等待把潜在死锁转成测试失败而非套件挂死）；
#   3. test_crm_path_serialized —— CRM 真实路径：CrmOracleClient（继承锁）+
#      SimCardService.update_attr_value 的 UPDATE→rowcount 校验→SELECT→提交
#      全窗口串行化，T1 事务窗口开启期间 T2 无法完成自己的完整更新。
import threading
import unittest
from unittest.mock import patch

from connections.db_client import CrmOracleClient, OracleClient
from services.sim_card_service import SimCardService


class _FakeCursor:
    """fake cursor：持锁者校验 + 可选 UPDATE 门（Event 控制的阻塞点）。"""

    def __init__(self, log, holder, gate=None):
        self._log = log
        self._holder = holder          # [thread_id_or_None, depth]
        self._gate = gate              # {'armed','announce','release'} 或 None
        self.rowcount = 1
        self.description = [('SIM_CARD_ID',), ('ICCID',)]
        self._rows = [(1, 'X')]

    def execute(self, sql, params=None):
        me = threading.get_ident()
        holder_id = self._holder[0]
        if holder_id is not None and me != holder_id:
            self._log.append((me, sql, 'RACE-DETECTED'))
            raise AssertionError(
                f"thread {me} executed '{sql}' while lock held by {holder_id}")
        if self._gate and self._gate['armed'] and \
                sql.upper().startswith('UPDATE CRM.SIM_CARD_ATTR_VALUE'):
            self._gate['armed'] = False       # 只拦第一次 UPDATE
            self._gate['announce'].set()      # 告知主线程：T1 已在窗口内阻塞
            self._gate['release'].wait(timeout=10)
        self._log.append((me, sql, 'execute'))

    def fetchall(self):
        self._log.append((threading.get_ident(), '-', 'fetchall'))
        return self._rows

    def fetchone(self):
        self._log.append((threading.get_ident(), '-', 'fetchone'))
        return self._rows[0] if self._rows else None

    def close(self):
        me = threading.get_ident()
        if self._holder[0] == me:
            self._holder[1] -= 1
            if self._holder[1] == 0:
                self._holder[0] = None


class _FakeConnection:
    """fake connection：cursor() 按持锁者深度计数登记；commit/rollback 记 log。"""

    def __init__(self, log, holder, gate=None):
        self._log = log
        self._holder = holder
        self._gate = gate

    def cursor(self):
        me = threading.get_ident()
        holder_id = self._holder[0]
        if holder_id is not None and me != holder_id:
            self._log.append((me, '-', 'RACE-DETECTED'))
            raise AssertionError(
                f"thread {me} opened a cursor while lock held by {holder_id}")
        if holder_id is None:
            self._holder[0] = me
            self._holder[1] = 1
        else:
            self._holder[1] += 1
        return _FakeCursor(self._log, self._holder, self._gate)

    def commit(self):
        self._log.append((threading.get_ident(), '-', 'commit'))

    def rollback(self):
        self._log.append((threading.get_ident(), '-', 'rollback'))

    def close(self):
        pass


class TestOracleClientLockSerializesTransactions(unittest.TestCase):
    """全局 RLock 契约：跨线程互斥、同线程可重入、CRM 路径全窗口串行。"""

    def test_two_threads_exclusive_start_finish(self):
        """两线程各自 atomic()：A 持锁期间 B 阻塞锁外，A commit 后 B 才进入。"""
        log = []
        holder = [None, 0]
        conn = _FakeConnection(log, holder)
        client = OracleClient(config=None)
        errors = []

        a_started = threading.Event()
        a_inside = threading.Event()
        a_release = threading.Event()
        a_done = threading.Event()
        b_started = threading.Event()
        b_inside = threading.Event()
        b_done = threading.Event()

        def run_a():
            a_started.set()
            try:
                with client.atomic() as cur:
                    a_inside.set()
                    cur.execute(
                        "UPDATE subs SET acc_nbr = :1 WHERE acc_nbr = :2",
                        ['x', 'y'])
                    a_release.wait(timeout=10)
                a_done.set()
            except BaseException as e:  # noqa: BLE001 - 转呈主线程断言
                errors.append(e)
                a_done.set()

        def run_b():
            b_started.set()
            try:
                with client.atomic() as cur:
                    b_inside.set()
                    cur.execute(
                        "UPDATE subs SET acc_nbr = :1 WHERE acc_nbr = :2",
                        ['x', 'z'])
                b_done.set()
            except BaseException as e:  # noqa: BLE001 - 转呈主线程断言
                errors.append(e)
                b_done.set()

        # patch 在主线程包住两线程全生命周期；A 先启动并确认进窗口，再启动 B，
        # 保证锁获取顺序确定（消除时序运气）。
        with patch.object(OracleClient, 'get_connection', return_value=conn):
            ta = threading.Thread(target=run_a, daemon=True)
            ta.start()
            self.assertTrue(a_started.wait(timeout=5))
            self.assertTrue(a_inside.wait(timeout=5))

            tb = threading.Thread(target=run_b, daemon=True)
            tb.start()
            self.assertTrue(b_started.wait(timeout=5))

            # B 必须阻塞在锁外：若锁缺失/失效，B 会在该窗口内进入并置位 b_inside。
            self.assertFalse(
                b_inside.wait(timeout=1.0),
                "B entered its atomic() window while A still holds the lock")

            a_release.set()
            self.assertTrue(a_done.wait(timeout=10))
            self.assertTrue(b_inside.wait(timeout=10))
            self.assertTrue(b_done.wait(timeout=10))
            ta.join(timeout=10)
            tb.join(timeout=10)

        self.assertEqual(errors, [])
        # 序列证明：A(execute, commit) 完整结束后才是 B(execute, commit)。
        kinds = [e[2] for e in log]
        self.assertEqual(kinds, ['execute', 'commit', 'execute', 'commit'], log)
        ids = [e[0] for e in log]
        self.assertEqual(ids[:2], [ta.ident, ta.ident], log)
        self.assertEqual(ids[2:], [tb.ident, tb.ident], log)
        self.assertFalse(any(e[2] == 'RACE-DETECTED' for e in log), log)

    def test_execute_blocked_by_open_atomic_window(self):
        """A 的 atomic() 窗口开着（持锁挂起）时，B 的 execute 必须等 A commit。

        语义：B 的 execute 事件不早于 A 的 COMMIT 事件——A 持锁期间 B 连
        execute 都不能发生（Event 证明 B 未完成）；A 释放后 B 正常跑完。
        最终共享 log 序列必须为 A(execute, commit) → B(execute, commit)，
        全程无 RACE-DETECTED。
        """
        log = []
        holder = [None, 0]
        conn = _FakeConnection(log, holder)
        client = OracleClient(config=None)
        errors = []

        a_inside = threading.Event()
        a_release = threading.Event()
        a_done = threading.Event()
        b_done = threading.Event()

        def run_a():
            try:
                with client.atomic() as cur:
                    a_inside.set()
                    cur.execute(
                        "UPDATE subs SET acc_nbr = :1 WHERE acc_nbr = :2",
                        ['x', 'y'])
                    # 在窗口内挂住：锁被 A 持有，事务未提交。
                    a_release.wait(timeout=10)
                a_done.set()
            except BaseException as e:  # noqa: BLE001 - 转呈主线程断言
                errors.append(e)
                a_done.set()

        def run_b():
            try:
                client.execute(
                    "UPDATE subs SET acc_nbr = :1 WHERE acc_nbr = :2",
                    ['x', 'z'])
                b_done.set()
            except BaseException as e:  # noqa: BLE001 - 转呈主线程断言
                errors.append(e)
                b_done.set()

        with patch.object(OracleClient, 'get_connection', return_value=conn):
            ta = threading.Thread(target=run_a, daemon=True)
            ta.start()
            self.assertTrue(a_inside.wait(timeout=5))

            tb = threading.Thread(target=run_b, daemon=True)
            tb.start()

            # A 仍持锁时 B 不得完成（fake 下 execute 是瞬时动作，B 完成即意味着
            # 它的 execute/commit 已发生）→ B 的 execute 不早于 A 的 commit 的
            # 在线证明；Event.wait 有界等待，非 sleep。
            self.assertFalse(
                b_done.wait(timeout=1.0),
                "B finished execute() while A's atomic() window was still open")

            a_release.set()
            self.assertTrue(a_done.wait(timeout=10))
            self.assertTrue(b_done.wait(timeout=10))
            ta.join(timeout=10)
            tb.join(timeout=10)

        self.assertEqual(errors, [])
        # 序列证明：A(execute, commit) 完整结束后才是 B(execute, commit)，
        # 即 B 的 execute（第 3 个事件）晚于 A 的 commit（第 2 个事件）。
        kinds = [e[2] for e in log]
        self.assertEqual(kinds, ['execute', 'commit', 'execute', 'commit'], log)
        ids = [e[0] for e in log]
        self.assertEqual(ids[:2], [ta.ident, ta.ident], log)
        self.assertEqual(ids[2:], [tb.ident, tb.ident], log)
        self.assertFalse(any(e[2] == 'RACE-DETECTED' for e in log), log)

    def test_same_thread_reentrant(self):
        """同线程重入：atomic() 窗口内再进 query_one/execute/commit/rollback。"""
        log = []
        holder = [None, 0]
        conn = _FakeConnection(log, holder)
        client = OracleClient(config=None)
        client._conn = conn   # patch 后 _conn 不会被赋值，commit()/rollback() 需直连 fake 才能记 log
        finished = threading.Event()
        errors = []

        def body():
            try:
                with client.atomic() as cur:
                    cur.execute(
                        "UPDATE subs SET acc_nbr = :1 WHERE acc_nbr = :2",
                        ['x', 'y'])
                    # 同线程重入四个加锁方法；Lock 在此必死锁。
                    row = client.query_one(
                        "SELECT attr_value FROM crm.SIM_CARD_ATTR_VALUE "
                        "WHERE ROWID = :1", ['r1'])
                    assert row == (1, 'X'), row
                    n = client.execute(
                        "UPDATE other SET a = :1 WHERE b = :2", ['x', 'y'])
                    assert n == 1, n
                    client.commit()
                    client.rollback()
                finished.set()
            except BaseException as e:  # noqa: BLE001 - 转呈主线程断言
                errors.append(e)
                finished.set()

        # 独立线程 + 有界等待：死锁 → finished 超时 → 测试失败而非套件挂死。
        t = threading.Thread(target=body, daemon=True)
        with patch.object(OracleClient, 'get_connection', return_value=conn):
            t.start()
            self.assertTrue(finished.wait(timeout=15),
                            "deadlock suspected: re-entrant call never returned")
            t.join(timeout=5)
        self.assertEqual(errors, [])
        # 序列：atomic.execute → query_one(execute, fetchone) →
        #       execute(execute, commit) → commit → rollback → atomic 收尾 commit
        kinds = [e[2] for e in log]
        self.assertEqual(
            kinds,
            ['execute', 'execute', 'fetchone', 'execute',
             'commit', 'commit', 'rollback', 'commit'],
            log)
        self.assertTrue(all(e[0] == t.ident for e in log), log)
        self.assertFalse(any(e[2] == 'RACE-DETECTED' for e in log), log)

    def test_crm_path_serialized(self):
        """CRM 路径：CrmOracleClient（继承锁）+ sim_card 更新全窗口串行化。

        T1 的 update_attr_value 在 UPDATE 处被 fake gate 阻塞（事务窗口开启、
        锁被 T1 持有）；T2 此时发起自己的完整更新必须被锁挡在窗口之外（Event
        证明），T1 提交后 T2 才能跑完。若锁缺失，T2 会在 T1 窗口内完成。
        """
        log = []
        holder = [None, 0]
        gate = {'armed': True,
                'announce': threading.Event(),
                'release': threading.Event()}
        conn = _FakeConnection(log, holder, gate)

        class _Cfg:
            crm_db = {}   # 仅满足 __init__ 存 _section；连接已被 patch，不会真连

        crm = CrmOracleClient(_Cfg())
        svc = SimCardService(crm)
        errors = []
        t1_done = threading.Event()
        t2_done = threading.Event()

        def run_t1():
            try:
                svc.update_attr_value('ROWID-1', 'JAVA')
                t1_done.set()
            except BaseException as e:  # noqa: BLE001 - 转呈主线程断言
                errors.append(e)
                t1_done.set()

        def run_t2():
            try:
                svc.update_attr_value('ROWID-2', 'NATIVE')
                t2_done.set()
            except BaseException as e:  # noqa: BLE001 - 转呈主线程断言
                errors.append(e)
                t2_done.set()

        with patch.object(CrmOracleClient, 'get_connection',
                          return_value=conn):
            t1 = threading.Thread(target=run_t1, daemon=True)
            t1.start()
            # T1 已进入其事务窗口并在 UPDATE 上阻塞（锁被 T1 持有）。
            self.assertTrue(gate['announce'].wait(timeout=5))

            t2 = threading.Thread(target=run_t2, daemon=True)
            t2.start()
            # T2 必须整单被挡：若锁失效，T2 会在 T1 窗口内跑完整个更新。
            self.assertFalse(
                t2_done.wait(timeout=1.0),
                "T2 completed a full CRM update while T1's window was open")

            gate['release'].set()
            self.assertTrue(t1_done.wait(timeout=10))
            self.assertTrue(t2_done.wait(timeout=10))
            t1.join(timeout=10)
            t2.join(timeout=10)

        self.assertEqual(errors, [])
        # 序列证明：T1 的 [UPDATE, SELECT, fetchone, commit] 全部完成后，
        # 才轮到 T2 的同样四步；全程无 RACE-DETECTED。
        kinds = [e[2] for e in log]
        self.assertEqual(
            kinds,
            ['execute', 'execute', 'fetchone', 'commit',
             'execute', 'execute', 'fetchone', 'commit'],
            log)
        ids = [e[0] for e in log]
        self.assertEqual(ids[:4], [t1.ident] * 4, log)
        self.assertEqual(ids[4:], [t2.ident] * 4, log)
        self.assertFalse(any(e[2] == 'RACE-DETECTED' for e in log), log)


if __name__ == '__main__':
    unittest.main()
