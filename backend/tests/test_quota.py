"""窑口库试算额度暂借的单元测试。

SQLite 内存库驱动 src.services.quota 的分配逻辑；生产环境的并发串行化依赖
allocator_mutex 行锁（SQLite 下退化为普通读取），此处验证分配规则本身。
"""
import unittest
import uuid

from sqlalchemy import create_engine, select

from src.constants.workflow import Status
from src.models.tables import cases, kiln_quotas, quota_loans, run_quotas, runs, schema
from src.services import quota
from src.utils.time import utc_time


class QuotaTestCase(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine('sqlite://')
        schema.create_all(self.engine)
        self.conn = self.engine.connect()
        self.conn.begin()

    def tearDown(self):
        self.conn.close()
        self.engine.dispose()

    def set_quota(self, node_id, quota_bytes):
        quota.upsert_quota(self.conn, node_id, quota_bytes, 'test')

    def make_run(self, demand, status=Status.QUEUED, ready=0):
        case_id = self.conn.execute(cases.insert().values(
            slug=uuid.uuid4().hex, title='t', payload={}, author='t',
            created_at=utc_time())).inserted_primary_key[0]
        run_id = self.conn.execute(runs.insert().values(
            case_id=case_id, status=status, owner='t', started_at=utc_time() if status == Status.RUNNING else None,
            created_at=utc_time())).inserted_primary_key[0]
        self.conn.execute(run_quotas.insert().values(run_id=run_id, demand=demand, ready=ready))
        return run_id

    def loans(self, run_id=None, active_only=False):
        statement = select(quota_loans).order_by(quota_loans.c.id)
        if run_id is not None:
            statement = statement.where(quota_loans.c.run_id == run_id)
        if active_only:
            statement = statement.where(quota_loans.c.returned_at.is_(None))
        return [dict(row) for row in self.conn.execute(statement).mappings()]

    def ready(self, run_id):
        return self.conn.execute(select(run_quotas.c.ready)
                                 .where(run_quotas.c.run_id == run_id)).scalar_one()

    def overview(self, node_id):
        return next(row for row in quota.overview(self.conn) if row['node_id'] == node_id)


class DemandTest(QuotaTestCase):
    def test_demand_groups_batches_by_current_owner(self):
        payload = {
            'snapshot_id': 'S1', 'round_budget_bytes': 0,
            'nodes': [{'node_id': 'EAST', 'weight': 1, 'capacity_bytes': 100, 'other_used_bytes': 0},
                      {'node_id': 'OLD', 'weight': 0, 'capacity_bytes': 100, 'other_used_bytes': 0}],
            'batches': [{'batch_id': 'B1', 'current_owner': 'OLD', 'size_bytes': 30},
                        {'batch_id': 'B2', 'current_owner': 'OLD', 'size_bytes': 20},
                        {'batch_id': 'B3', 'current_owner': 'EAST', 'size_bytes': 5}],
        }
        self.assertEqual(quota.demand_for(payload), {'EAST': 5, 'OLD': 50})


class AllocationTest(QuotaTestCase):
    def test_own_quota_covers_demand_without_loans(self):
        self.set_quota('EAST', 200)
        run_id = self.make_run({'EAST': 100})
        quota.allocate_queued(self.conn)
        self.assertEqual(self.ready(run_id), 1)
        self.assertEqual(self.loans(), [])
        self.assertEqual(self.overview('EAST')['own_used_bytes'], 100)

    def test_borrows_only_the_shortfall(self):
        self.set_quota('EAST', 60)
        self.set_quota('WEST', 200)
        run_id = self.make_run({'EAST': 100})
        quota.allocate_queued(self.conn)
        self.assertEqual(self.ready(run_id), 1)
        loans = self.loans(run_id, active_only=True)
        self.assertEqual(len(loans), 1)
        self.assertEqual(loans[0]['lender_node'], 'WEST')
        self.assertEqual(loans[0]['borrower_node'], 'EAST')
        self.assertEqual(loans[0]['bytes'], 40)
        self.assertEqual(self.overview('WEST')['lent_out_bytes'], 40)

    def test_multi_library_run_is_all_or_nothing(self):
        self.set_quota('EAST', 50)
        self.set_quota('WEST', 30)
        run_id = self.make_run({'EAST': 50, 'WEST': 80})
        quota.allocate_queued(self.conn)
        self.assertEqual(self.ready(run_id), 0)
        self.assertEqual(self.loans(), [])
        # 拿不齐就什么都不占，本库余量也不提前扣。
        self.assertEqual(self.overview('EAST')['own_used_bytes'], 0)
        self.assertEqual(self.overview('WEST')['own_used_bytes'], 0)

    def test_concurrent_borrows_never_exceed_lender_spare(self):
        self.set_quota('EAST', 0)
        self.set_quota('NORTH', 0)
        self.set_quota('WEST', 100)
        first = self.make_run({'EAST': 70})
        second = self.make_run({'NORTH': 50})
        quota.allocate_queued(self.conn)
        quota.allocate_queued(self.conn)
        self.assertEqual(self.ready(first), 1)
        self.assertEqual(self.ready(second), 0)
        self.assertEqual(sum(loan['bytes'] for loan in self.loans(active_only=True)), 70)
        self.assertLessEqual(self.overview('WEST')['lent_out_bytes'], 100)

    def test_lender_stops_lending_while_queued_and_is_served_first_on_return(self):
        self.set_quota('EAST', 0)
        self.set_quota('NORTH', 0)
        self.set_quota('WEST', 100)
        borrower = self.make_run({'EAST': 60})
        quota.allocate_queued(self.conn)
        self.assertEqual(self.ready(borrower), 1)
        # 出借库 WEST 自己的试算开始排队。
        lender_run = self.make_run({'WEST': 50})
        quota.allocate_queued(self.conn)
        self.assertEqual(self.ready(lender_run), 0)  # 余量 40，不够 50
        # 出借库有排队单，停止对其他库出借。
        third = self.make_run({'NORTH': 60})
        quota.allocate_queued(self.conn)
        self.assertEqual(self.ready(third), 0)
        self.assertEqual(self.loans(third), [])
        # 已开跑的借额保留到试算结束。
        self.assertEqual(len(self.loans(borrower, active_only=True)), 1)
        # 归还后先给出借库的排队单：WEST 余量 100，排队单要 50，第三方要 60。
        quota.release_for_run(self.conn, borrower)
        quota.allocate_queued(self.conn)
        self.assertEqual(self.ready(lender_run), 1)
        self.assertEqual(self.ready(third), 0)
        self.assertEqual(self.loans(third), [])

    def test_started_loans_survive_until_finish_then_release(self):
        self.set_quota('EAST', 0)
        self.set_quota('WEST', 100)
        run_id = self.make_run({'EAST': 40}, status=Status.RUNNING, ready=1)
        self.conn.execute(quota_loans.insert().values(
            run_id=run_id, borrower_node='EAST', lender_node='WEST', bytes=40,
            created_at=utc_time()))
        self.make_run({'WEST': 90})
        quota.allocate_queued(self.conn)
        # 新排队单不能挤掉已开跑的借额。
        self.assertEqual(len(self.loans(run_id, active_only=True)), 1)
        quota.release_for_run(self.conn, run_id)
        self.assertEqual(self.loans(run_id, active_only=True), [])
        self.assertEqual(len(self.loans(run_id)), 1)  # 流水保留，标记归还时间

    def test_recovery_reuses_existing_loans(self):
        self.set_quota('EAST', 0)
        self.set_quota('WEST', 100)
        run_id = self.make_run({'EAST': 40})
        quota.allocate_queued(self.conn)
        self.assertEqual(self.ready(run_id), 1)
        # 中断恢复：执行重新被领取（仍 RUNNING、ready=1），分配不再重复借。
        self.conn.execute(runs.update().where(runs.c.id == run_id)
                          .values(status=Status.RUNNING, started_at=utc_time()))
        quota.allocate_queued(self.conn)
        self.assertEqual(len(self.loans(run_id, active_only=True)), 1)

    def test_empty_demand_is_ready_immediately(self):
        run_id = self.make_run({})
        quota.allocate_queued(self.conn)
        self.assertEqual(self.ready(run_id), 1)

    def test_unregistered_node_waits_until_quota_is_set(self):
        run_id = self.make_run({'EAST': 50})
        quota.ensure_registered(self.conn, {'EAST': 50})
        quota.allocate_queued(self.conn)
        self.assertEqual(self.ready(run_id), 0)
        self.assertEqual(self.overview('EAST')['quota_bytes'], 0)
        quota.upsert_quota(self.conn, 'EAST', 50, 'operator')
        quota.allocate_queued(self.conn)
        self.assertEqual(self.ready(run_id), 1)


class RunDetailTest(QuotaTestCase):
    def test_detail_reports_lender_amount_and_waiting_reason(self):
        self.set_quota('EAST', 10)
        self.set_quota('WEST', 10)
        first = self.make_run({'EAST': 15})
        quota.allocate_queued(self.conn)
        detail = quota.run_detail(self.conn, first)
        self.assertTrue(detail['quota_ready'])
        self.assertEqual(detail['demand'], [{'node_id': 'EAST', 'bytes': 15}])
        self.assertEqual(detail['own'], [{'node_id': 'EAST', 'bytes': 10}])
        self.assertEqual([(l['lender_node'], l['bytes']) for l in detail['loans']], [('WEST', 5)])
        self.assertEqual(detail['waiting'], [])

        second = self.make_run({'EAST': 15})
        quota.allocate_queued(self.conn)
        detail = quota.run_detail(self.conn, second)
        self.assertFalse(detail['quota_ready'])
        self.assertEqual(detail['loans'], [])
        self.assertEqual(len(detail['waiting']), 1)
        self.assertEqual(detail['waiting'][0]['node_id'], 'EAST')
        self.assertEqual(detail['waiting'][0]['short_bytes'], 10)
        self.assertIn('仍缺 10 字节', detail['waiting'][0]['reason'])

    def test_legacy_run_without_quota_row(self):
        case_id = self.conn.execute(cases.insert().values(
            slug=uuid.uuid4().hex, title='t', payload={}, author='t',
            created_at=utc_time())).inserted_primary_key[0]
        run_id = self.conn.execute(runs.insert().values(
            case_id=case_id, status=Status.QUEUED, owner='t',
            created_at=utc_time())).inserted_primary_key[0]
        detail = quota.run_detail(self.conn, run_id)
        self.assertFalse(detail['managed'])
        self.assertTrue(detail['quota_ready'])

    def test_missing_run_is_404(self):
        with self.assertRaises(Exception) as ctx:
            quota.run_detail(self.conn, 999)
        self.assertEqual(getattr(ctx.exception, 'status_code', None), 404)


if __name__ == '__main__':
    unittest.main()
