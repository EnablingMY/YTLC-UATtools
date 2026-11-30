# PROGRESS — 索引而非事实源
本文件与代码/手册冲突时以代码/手册为准
仅记录：卡状态 / ADR 索引 / 已知风险；不记录代码细节与完整 diff

## 当前基线

- MSISDN 去尾零改名（subs + crm.acc_nbr）现为单事务原子提交：第二条语句失败时第一条一并回滚，已落地并有测试锁定。
- 数据访问层同时保留两条事务路径：execute()（每次调用独立提交，存量调用方行为不变）与 atomic()（单事务上下文）。
- tests/test_msisdn_atomicity.py 现为 2 个原子行为测试，全部 PASS（成功路径两表一次提交；失败路径两表均回滚）。
- 特征测试沿革：阶段 A 的"两表非原子现状"特征测试在阶段 B 落地后按其文件头约定完成历史使命，已转换为原子行为断言（原 CHARACTERIZATION 标记不再存在）。
- 运行环境基线：Python 3.14.7、pytest 9.1.1（unittest 兜底方案未触发）。
- 事务并发模型：OracleClient 实例级 threading.RLock 串行化 execute / query_one / query_all / commit / rollback / atomic() 的完整方法体（同线程可重入；CrmOracleClient 经继承共享同一把锁，BaseConnection 未动）；cursor() 为明示的绕锁逃生口（docstring 已标注），get_connection() 内部的 CURRENT_SCHEMA 游标在锁外。并发契约由 tests/test_db_client_concurrency.py（3 测试，threading.Event 同步，禁 sleep）锁定，20 次重复运行全 PASS。

## 已完成卡

- 卡 #1 — MSISDN 事务取证 + 特征测试。交付物：tests/test_msisdn_atomicity.py（阶段 A 基线，当时 PASS）。
- 卡 #2 — MSISDN 原子事务改造。交付物：connections/db_client.py 的 atomic() 上下文管理器 + services/msisdn_service.py 改走单事务。
- 卡 #3 — 数据访问层全局锁：OracleClient.__init__ 新增 threading.RLock()，execute/query_one/query_all/commit/rollback/atomic() 方法体整体加锁，cursor() docstring 标注绕锁。过程记录：前置 grep 发现 sim_card_service 裸 cursor() 调用点按卡停卡，经裁决扩入 #4-REV 一并迁移。

## 在飞卡

- 卡 #4-REV — R1 处置落地：sim_card_service 三方法迁移至锁内 API（query_card/query_attrs/update_attr_value）+ 并发回归测试三件套（Event 同步）+ 20 次防 flaky 重复运行 + PROGRESS 四小节更新。

## Backlog

- R1 并发串扰处置方案决策（见 ADR-4 与已知风险）。
- 手册与 docstring 同步性复查（阶段 B 已顺带修正 MSISDN 相关描述，其余章节未逐一核对）。
- 工作区遗留临时文件清理（见已知风险）。

## ADR 索引

- ADR-1 — 用 characterization test 锁"错误现状"：阶段 A 绿色基线，阶段 B 落地后转 FAIL 再更新断言；已执行完毕。
- ADR-2 — atomic() 上下文管理器：单次提交/回滚点，绕过 execute() 的逐语句自动提交。
- ADR-3 — 回滚演练 = mock 验证：在连接边界注入 fake connection/cursor，不连真实 DB/SSH/Redis。
- ADR-4 — R1 并发事务串扰：已确认存在；已决策 A——实例级全局 RLock 串行化所有 DB 方法体（锁放 OracleClient 不放 BaseConnection，CrmOracleClient 经继承共享），cursor() 保留为明示绕锁逃生口。
- ADR-5 — sim_card_service 迁移与 rowcount 语义：query_card 改走 atomic()（保 SELECT * 的 cursor.description 列名，query_one 给不出列名）；update_attr_value 采方案 (i)——rowcount != 1 在事务窗口内抛 BusinessRuleError，由 atomic() 包装为 DatabaseQueryError 抢出（保持校验-回滚-报错单事务语义，不引入静默部分提交；UI 侧已是异常处理路径，无需改）。

## 已知风险

- R1 并发事务串扰（已确认）：多会话并发使用数据访问层时事务可能相互影响；决策卡在飞前，并发场景慎用。
- 加密是混淆级：配置加密仅防明文直接读取，不构成真实安全边界。
- Python 3.12 未验证：当前开发/测试环境为 3.14，3.12 兼容性未测试。
- 工作区遗留文件未清：根目录多个探测/转储临时文件（下划线前缀）待清理。
