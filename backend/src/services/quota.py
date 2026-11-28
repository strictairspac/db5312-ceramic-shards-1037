"""窑口库试算额度暂借。

每条执行（试算）按盘点批次的现有归属和字节数，在对应窑口库占用试算额度。
本库余量先抵，不够才向有空闲额度的他库借差额；涉及多库的执行拿齐额度才
允许开跑。出借库一旦有排队执行需要它，就停止出借；已开跑的借额保留到试算
结束，归还后按队列顺序先补给出借库自己的排队单。所有分配在同一数据库事务
内串行（allocator_mutex 单行锁），并发借用同一库的余量不会超发。
"""
from collections import defaultdict

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.dialects.mysql import insert as mysql_insert
from sqlalchemy.dialects.postgresql import insert as postgres_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from src.constants.workflow import Status
from src.models.tables import (allocator_mutex, audit, kiln_quotas, quota_loans,
                               run_quotas, runs)
from src.services.ceramic_snapshot import read_snapshot
from src.utils.time import utc_time

MUTEX_ID = 1


def demand_for(payload):
    """按盘点批次的现有归属汇总每座窑口库被占用的字节数。"""
    snapshot = read_snapshot(payload)
    demand = {}
    for batch in snapshot.batches:
        demand[batch.current_owner] = demand.get(batch.current_owner, 0) + batch.size
    return demand


def _insert_ignore(conn, table, values, key):
    dialect = conn.dialect.name
    if dialect == 'mysql':
        statement = mysql_insert(table).values(**values).on_duplicate_key_update(**{key: table.c[key]})
    elif dialect == 'postgresql':
        statement = postgres_insert(table).values(**values).on_conflict_do_nothing(index_elements=[key])
    elif dialect == 'sqlite':
        statement = sqlite_insert(table).values(**values).on_conflict_do_nothing(index_elements=[key])
    elif conn.execute(select(table.c[key]).where(table.c[key] == values[key])).first() is None:
        statement = table.insert().values(**values)
    else:
        return
    conn.execute(statement)


def _lock_allocator(conn):
    """串行化额度分配：单行互斥锁，并发借用同一库的余量也不会超发。"""
    _insert_ignore(conn, allocator_mutex, {'id': MUTEX_ID, 'note': 'quota-allocator'}, 'id')
    statement = select(allocator_mutex.c.id).where(allocator_mutex.c.id == MUTEX_ID)
    if conn.dialect.name != 'sqlite':
        statement = statement.with_for_update()
    conn.execute(statement).one()


def ensure_registered(conn, demand):
    """执行涉及的窑口库若未登记额度，按零额度登记，等值班组补充。"""
    for node_id in sorted(demand):
        _insert_ignore(conn, kiln_quotas, {'node_id': node_id, 'quota_bytes': 0,
                                           'updated_by': 'system', 'updated_at': utc_time()}, 'node_id')


def upsert_quota(conn, node_id, quota_bytes, actor):
    if not isinstance(node_id, str) or not node_id or node_id.strip() != node_id:
        raise HTTPException(422, '节点编号须为非空文本，且首尾不能有空白')
    if type(quota_bytes) is not int or quota_bytes < 0:
        raise HTTPException(422, '试算额度须为不小于 0 的整数字节数')
    row = conn.execute(select(kiln_quotas).where(kiln_quotas.c.node_id == node_id)).mappings().first()
    if row:
        conn.execute(kiln_quotas.update().where(kiln_quotas.c.node_id == node_id)
                     .values(quota_bytes=quota_bytes, updated_by=actor, updated_at=utc_time()))
    else:
        conn.execute(kiln_quotas.insert().values(node_id=node_id, quota_bytes=quota_bytes,
                                                 updated_by=actor, updated_at=utc_time()))
    return conn.execute(select(kiln_quotas).where(kiln_quotas.c.node_id == node_id)).mappings().first()


def _load_state(conn):
    quotas = {row.node_id: row.quota_bytes
              for row in conn.execute(select(kiln_quotas.c.node_id, kiln_quotas.c.quota_bytes)).mappings()}
    queue = conn.execute(
        select(run_quotas.c.run_id, run_quotas.c.demand, run_quotas.c.ready, runs.c.status)
        .select_from(run_quotas.join(runs, runs.c.id == run_quotas.c.run_id))
        .where(runs.c.status.in_([Status.QUEUED, Status.RUNNING]))
        .order_by(run_quotas.c.run_id)).mappings().all()
    loans = conn.execute(
        select(quota_loans.c.run_id, quota_loans.c.borrower_node, quota_loans.c.lender_node,
               quota_loans.c.bytes)
        .where(quota_loans.c.returned_at.is_(None))).mappings().all()
    return quotas, queue, loans


def _usage(queue, loans):
    """已拿齐额度的执行对本库的占用，以及各库当前借出的总额。"""
    lent_by_run = defaultdict(lambda: defaultdict(int))
    lent_out = defaultdict(int)
    for loan in loans:
        lent_by_run[loan['run_id']][loan['borrower_node']] += loan['bytes']
        lent_out[loan['lender_node']] += loan['bytes']
    own_used = defaultdict(int)
    for row in queue:
        if not row['ready']:
            continue
        for node_id, size in row['demand'].items():
            own_used[node_id] += size - lent_by_run[row['run_id']][node_id]
    return own_used, lent_out


def _evaluate(demand, blocked_own, protected, quotas, own_used, lent_out):
    """为一条执行试排额度：本库余量先抵，缺口再向未停借的他库按节点编号序借。

    blocked_own：排在前面的等待执行也要用的库，本库余量先留给它们。
    protected：有其他排队执行需求的库，停止出借。
    返回 (本库占用, 借额清单, 缺口明细)；缺口非空表示拿不齐、不能开跑。
    """
    own = {}
    for node_id in sorted(demand):
        available = 0 if node_id in blocked_own else max(
            0, quotas.get(node_id, 0) - own_used[node_id] - lent_out[node_id])
        own[node_id] = min(demand[node_id], available)
    lent = defaultdict(int)
    loans = []
    shortfalls = {}
    for node_id in sorted(demand):
        short = demand[node_id] - own[node_id]
        if short <= 0:
            continue
        for lender in sorted(quotas):
            if lender == node_id or lender in protected:
                continue
            spare = (quotas[lender] - own_used[lender] - lent_out[lender]
                     - own.get(lender, 0) - lent[lender])
            take = min(spare, short)
            if take > 0:
                loans.append({'borrower_node': node_id, 'lender_node': lender, 'bytes': take})
                lent[lender] += take
                short -= take
            if short == 0:
                break
        if short > 0:
            borrowable = sum(max(0, quotas[lender] - own_used[lender] - lent_out[lender]
                                 - own.get(lender, 0) - lent[lender])
                             for lender in quotas if lender != node_id and lender not in protected)
            shortfalls[node_id] = {'short': short, 'borrowable': borrowable}
    return own, loans, shortfalls


def allocate_queued(conn):
    """按执行编号顺序为排队执行分配额度；拿不齐的继续排队，不影响后续执行。"""
    _lock_allocator(conn)
    quotas, queue, loans = _load_state(conn)
    own_used, lent_out = _usage(queue, loans)
    waiting = [row for row in queue
               if not row['ready'] and row['status'] == Status.QUEUED]
    queued_demand = defaultdict(int)
    for row in waiting:
        for node_id in row['demand']:
            queued_demand[node_id] += 1
    blocked_own = set()
    for row in waiting:
        demand = row['demand']
        # 出借库有（本条之外的）试算排队就停借。
        protected = {node_id for node_id, count in queued_demand.items()
                     if count > (1 if node_id in demand else 0)}
        own, loans_new, shortfalls = _evaluate(demand, blocked_own, protected,
                                               quotas, own_used, lent_out)
        if shortfalls:
            blocked_own.update(demand)
            continue
        now = utc_time()
        for loan in loans_new:
            conn.execute(quota_loans.insert().values(run_id=row['run_id'], created_at=now, **loan))
        conn.execute(run_quotas.update().where(run_quotas.c.run_id == row['run_id']).values(ready=1))
        for node_id, size in own.items():
            own_used[node_id] += size
        for loan in loans_new:
            lent_out[loan['lender_node']] += loan['bytes']
        for node_id in demand:
            queued_demand[node_id] -= 1
        if loans_new:
            conn.execute(audit.insert().values(actor='allocator', action='quota_borrow',
                                               reference=str(row['run_id']), created_at=now))


def release_for_run(conn, run_id):
    """试算结束时归还借额。只在 finish 令牌校验通过的事务里调用。"""
    count = conn.execute(quota_loans.update()
                         .where(quota_loans.c.run_id == run_id, quota_loans.c.returned_at.is_(None))
                         .values(returned_at=utc_time())).rowcount
    if count:
        conn.execute(audit.insert().values(actor='allocator', action='quota_return',
                                           reference=str(run_id), created_at=utc_time()))


def overview(conn):
    quotas, queue, loans = _load_state(conn)
    own_used, lent_out = _usage(queue, loans)
    waiting_demand = defaultdict(int)
    for row in queue:
        if row['ready'] or row['status'] != Status.QUEUED:
            continue
        for node_id, size in row['demand'].items():
            waiting_demand[node_id] += size
    return [
        {'node_id': node_id,
         'quota_bytes': quotas[node_id],
         'own_used_bytes': own_used[node_id],
         'lent_out_bytes': lent_out[node_id],
         'spare_bytes': max(0, quotas[node_id] - own_used[node_id] - lent_out[node_id]),
         'waiting_demand_bytes': waiting_demand[node_id],
         'lending_paused': waiting_demand[node_id] > 0}
        for node_id in sorted(quotas)
    ]


def run_detail(conn, run_id):
    run = conn.execute(select(runs).where(runs.c.id == run_id)).mappings().first()
    if run is None:
        raise HTTPException(404, '找不到该记录')
    loans = [dict(row) for row in conn.execute(
        select(quota_loans).where(quota_loans.c.run_id == run_id)
        .order_by(quota_loans.c.id)).mappings()]
    row = conn.execute(select(run_quotas).where(run_quotas.c.run_id == run_id)).mappings().first()
    if row is None:
        # 额度登记上线前的旧执行，不经额度调度。
        return {'run_id': run_id, 'status': run['status'], 'managed': False,
                'quota_ready': True, 'demand': [], 'own': [], 'loans': loans, 'waiting': []}
    demand = row['demand']
    active_borrowed = defaultdict(int)
    for loan in loans:
        if loan['returned_at'] is None:
            active_borrowed[loan['borrower_node']] += loan['bytes']
    own = [{'node_id': node_id, 'bytes': size - active_borrowed[node_id]}
           for node_id, size in sorted(demand.items())] if row['ready'] else []

    waiting = []
    if run['status'] == Status.QUEUED and not row['ready']:
        quotas, queue, active_loans = _load_state(conn)
        own_used, lent_out = _usage(queue, active_loans)
        queued = [item for item in queue if not item['ready'] and item['status'] == Status.QUEUED]
        blocked_own = {node for item in queued if item['run_id'] < run_id for node in item['demand']}
        protected = {node for item in queued if item['run_id'] != run_id for node in item['demand']}
        _, _, shortfalls = _evaluate(demand, blocked_own, protected, quotas, own_used, lent_out)
        for node_id in sorted(demand):
            detail = shortfalls.get(node_id)
            if not detail:
                continue
            available = max(0, quotas.get(node_id, 0) - own_used[node_id] - lent_out[node_id])
            prefix = '前序排队执行等待本库额度，' if node_id in blocked_own else ''
            waiting.append({
                'node_id': node_id,
                'short_bytes': detail['short'],
                'reason': f'{prefix}本库余量 {available} 字节，他库可借余量 {detail["borrowable"]} 字节，'
                          f'仍缺 {detail["short"]} 字节',
            })
    return {
        'run_id': run_id,
        'status': run['status'],
        'managed': True,
        'quota_ready': bool(row['ready']),
        'demand': [{'node_id': node_id, 'bytes': size} for node_id, size in sorted(demand.items())],
        'own': own,
        'loans': loans,
        'waiting': waiting,
    }
