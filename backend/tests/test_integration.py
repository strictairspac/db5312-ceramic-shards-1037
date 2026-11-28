"""端到端验证：登记额度 → 提交试算 → 领取/归还 → 中断恢复 → 旧令牌无权归还。

SQLite 文件库 + TestClient，不依赖 MySQL/Redis（enqueue 的 Redis 唤醒失败会被忽略）。
运行前需设置环境变量，见文件底部 main。
"""
import os
import unittest

os.environ.setdefault('AUTH_KEY', 'integration-test-key')
os.environ.setdefault('DB_DRIVER', 'sqlite')
os.environ.setdefault('DB_NAME', f'/tmp/quota-integration-{os.getpid()}.db')
os.environ.setdefault('REDIS_URL', 'redis://127.0.0.1:1/0')
os.environ.setdefault('SEED_DEMO', 'true')

from fastapi.testclient import TestClient
from sqlalchemy import update

from src.config.settings import engine
from src.main import app
from src.models.tables import quota_loans, runs
from src.services import workflow
from src.utils.time import utc_time

CASE = {
    'snapshot_id': 'NIGHT-1', 'round_budget_bytes': 0,
    'nodes': [{'node_id': 'A', 'weight': 1, 'capacity_bytes': 100, 'other_used_bytes': 0},
              {'node_id': 'B', 'weight': 1, 'capacity_bytes': 100, 'other_used_bytes': 0}],
    'batches': [{'batch_id': 'B1', 'current_owner': 'A', 'size_bytes': 15}],
}


class IntegrationTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.client = TestClient(app)
        cls.client.__enter__()
        login = cls.client.post('/login', json={'username': 'operator', 'password': 'Demo-Walkthrough-2026'})
        assert login.status_code == 200, login.text
        cls.auth = {'Authorization': f'Bearer {login.json()["token"]}'}

    @classmethod
    def tearDownClass(cls):
        cls.client.__exit__(None, None, None)

    def quota_of(self, run_id):
        response = self.client.get(f'/runs/{run_id}/quota', headers=self.auth)
        assert response.status_code == 200, response.text
        return response.json()

    def enqueue(self, case_id):
        response = self.client.post(f'/cases/{case_id}/runs', headers=self.auth)
        assert response.status_code == 202, response.text
        return response.json()['id']

    def active_loans(self, run_id):
        with engine.connect() as conn:
            return [dict(row) for row in conn.execute(
                quota_loans.select().where(quota_loans.c.run_id == run_id,
                                           quota_loans.c.returned_at.is_(None))).mappings()]

    def test_night_shift_borrowing_flow(self):
        quotas = self.client.get('/quotas', headers=self.auth).json()
        seeded = {row['node_id']: row['quota_bytes'] for row in quotas}
        self.assertEqual(seeded['NORTH'], 95_000_000)  # 160,000,000 - 65,000,000

        denied = self.client.post('/quotas', json={'node_id': 'A', 'quota_bytes': 10})
        self.assertEqual(denied.status_code, 401)
        for node in ('A', 'B'):
            response = self.client.post('/quotas', json={'node_id': node, 'quota_bytes': 10},
                                        headers=self.auth)
            self.assertEqual(response.status_code, 200, response.text)
        for node in ('EAST', 'NORTH', 'WEST', 'OLD'):
            response = self.client.post('/quotas', json={'node_id': node, 'quota_bytes': 0},
                                        headers=self.auth)
            self.assertEqual(response.status_code, 200, response.text)

        case = self.client.post('/cases', json={'title': '夜班借用', 'payload': CASE}, headers=self.auth)
        self.assertEqual(case.status_code, 201, case.text)
        case_id = case.json()['id']

        # 本库额度不够才借：A 只有 10，需求 15，向 B 借 5。
        first = self.enqueue(case_id)
        detail = self.quota_of(first)
        self.assertTrue(detail['quota_ready'])
        self.assertEqual(detail['demand'], [{'node_id': 'A', 'bytes': 15}])
        self.assertEqual([(l['lender_node'], l['borrower_node'], l['bytes']) for l in detail['loans']],
                         [('B', 'A', 5)])

        # 第二条试算拿不齐额度：A 余量 0，B 可借余量 5，仍缺 10，排队等待。
        second = self.enqueue(case_id)
        detail = self.quota_of(second)
        self.assertFalse(detail['quota_ready'])
        self.assertEqual(detail['loans'], [])
        self.assertEqual(detail['waiting'][0]['node_id'], 'A')
        self.assertEqual(detail['waiting'][0]['short_bytes'], 10)

        # worker 只能领到拿齐额度的第一条。
        job = workflow.claim()
        self.assertEqual(job[0], first)
        workflow.finish(first, job[1], result={'summary': 'ok', 'metrics': {}, 'sections': []})

        # 归还后第二条拿齐额度（A 自有的 10 加 B 借的 5）。
        detail = self.quota_of(second)
        self.assertTrue(detail['quota_ready'])
        self.assertEqual([(l['lender_node'], l['bytes']) for l in detail['loans']], [('B', 5)])

        # 旧进程回来无权归还：错误令牌的 finish 不释放借额。
        job2 = workflow.claim()
        self.assertEqual(job2[0], second)
        workflow.finish(second, 'stale-token', error='不应生效')
        self.assertEqual(len(self.active_loans(second)), 1)
        self.assertEqual(self.quota_of(second)['status'], 'running')
        workflow.finish(second, job2[1], result={'summary': 'ok', 'metrics': {}, 'sections': []})
        self.assertEqual(self.active_loans(second), [])

        # 中断恢复沿用原借额：领取后模拟进程失联，超时后被重新领取。
        third = self.enqueue(case_id)
        job3 = workflow.claim()
        self.assertEqual(job3[0], third)
        loans_before = self.active_loans(third)
        self.assertEqual(len(loans_before), 1)
        with engine.begin() as conn:
            conn.execute(update(runs).where(runs.c.id == third)
                         .values(started_at=utc_time(-700)))
        job3_retry = workflow.claim()
        self.assertEqual(job3_retry[0], third)
        self.assertNotEqual(job3_retry[1], job3[1])
        self.assertEqual(self.active_loans(third), loans_before)  # 借额原样保留
        # 旧进程的令牌已失效，不能归还；新令牌才能结束试算并归还。
        workflow.finish(third, job3[1], error='旧进程回报')
        self.assertEqual(len(self.active_loans(third)), 1)
        workflow.finish(third, job3_retry[1], result={'summary': 'ok', 'metrics': {}, 'sections': []})
        self.assertEqual(self.active_loans(third), [])
        self.assertEqual(self.quota_of(third)['status'], 'complete')

        missing = self.client.get('/runs/99999/quota', headers=self.auth)
        self.assertEqual(missing.status_code, 404)

    def test_demo_case_still_runs_on_own_quota(self):
        for node, quota_bytes in {'EAST': 180_000_000, 'NORTH': 95_000_000,
                                  'WEST': 131_000_000, 'OLD': 150_000_000}.items():
            self.client.post('/quotas', json={'node_id': node, 'quota_bytes': quota_bytes},
                             headers=self.auth)
        demo = next(row for row in self.client.get('/cases', headers=self.auth).json()
                    if row['slug'] == 'demo')
        run_id = self.enqueue(demo['id'])
        detail = self.quota_of(run_id)
        self.assertTrue(detail['quota_ready'])
        self.assertEqual(detail['loans'], [])
        self.assertEqual({row['node_id']: row['bytes'] for row in detail['demand']},
                         {'EAST': 117_000_000, 'OLD': 120_000_000})
        job = workflow.claim()
        self.assertEqual(job[0], run_id)
        workflow.finish(run_id, job[1], result={'summary': 'ok', 'metrics': {}, 'sections': []})
        self.assertEqual(self.quota_of(run_id)['status'], 'complete')


if __name__ == '__main__':
    unittest.main()
