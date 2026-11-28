import hashlib
import uuid

from fastapi import HTTPException
from sqlalchemy import and_, or_, select

from src.config.settings import cache, engine
from src.constants.workflow import Status
from src.models.tables import audit, cases, evidence, run_quotas, runs
from src.services import domain, quota
from src.utils.encoding import canonical
from src.utils.time import utc_time


def log(conn, actor, action, reference):
    conn.execute(audit.insert().values(actor=actor, action=action, reference=str(reference), created_at=utc_time()))


def recent(table):
    with engine.connect() as conn:
        return [dict(row) for row in conn.execute(select(table).order_by(table.c.id.desc()).limit(100)).mappings()]


def found(conn, table, identity):
    row = conn.execute(select(table).where(table.c.id == identity)).mappings().first()
    if row is None:
        raise HTTPException(404, '找不到该记录')
    return dict(row)


def make_case(title, payload, actor):
    title = title.strip()
    if not title:
        raise HTTPException(422, '档案名称不能为空')
    try:
        if len(canonical(payload)) > 512 * 1024:
            raise ValueError('业务输入超过 512 KiB')
        if callable(getattr(domain, 'validate', None)):
            domain.validate(payload)
    except (ValueError, TypeError) as exc:
        raise HTTPException(422, str(exc)) from None
    with engine.begin() as conn:
        case_id = conn.execute(cases.insert().values(slug=uuid.uuid4().hex, title=title, payload=payload,
                               author=actor, created_at=utc_time())).inserted_primary_key[0]
        log(conn, actor, 'create_case', case_id)
        return found(conn, cases, case_id)


def enqueue(case_id, actor):
    with engine.begin() as conn:
        case = found(conn, cases, case_id)
        try:
            demand = quota.demand_for(case['payload'])
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None
        quota.ensure_registered(conn, demand)
        run_id = conn.execute(runs.insert().values(case_id=case_id, status=Status.QUEUED,
                              owner=actor, created_at=utc_time())).inserted_primary_key[0]
        conn.execute(run_quotas.insert().values(run_id=run_id, demand=demand, ready=0))
        quota.allocate_queued(conn)
        log(conn, actor, 'enqueue', run_id)
        result = found(conn, runs, run_id)
    try:
        cache.lpush('worker:wake', 'queued')
        cache.ltrim('worker:wake', 0, 99)
    except Exception:
        # The durable database queue is polled even if Redis is temporarily unavailable.
        pass
    return result


def claim():
    stale = and_(runs.c.status == Status.RUNNING, runs.c.started_at < utc_time(-600))
    # 排队执行须已拿齐额度；额度登记上线前的旧执行直接放行。中断恢复的
    # 执行沿用原借额，无需重新分配。
    fresh = and_(runs.c.status == Status.QUEUED,
                 or_(run_quotas.c.ready == 1, run_quotas.c.run_id.is_(None)))
    with engine.begin() as conn:
        candidate = conn.execute(
            select(runs.c.id, runs.c.case_id)
            .select_from(runs.outerjoin(run_quotas, run_quotas.c.run_id == runs.c.id))
            .where(or_(fresh, stale)).order_by(runs.c.id).limit(1)).first()
        if not candidate:
            return None
        locked = conn.execute(
            select(runs.c.id).where(runs.c.id == candidate.id,
                                    or_(runs.c.status == Status.QUEUED, stale))
            .with_for_update(skip_locked=True)).first()
        if not locked:
            return None
        token = str(uuid.uuid4())
        conn.execute(runs.update().where(runs.c.id == candidate.id).values(
            started_at=utc_time(), status=Status.RUNNING, attempt_token=token))
        return candidate.id, token, found(conn, cases, candidate.case_id)['payload']


def finish(run_id, token, result=None, error=None):
    digest = hashlib.sha256(canonical(result)).hexdigest() if result is not None else None
    status = Status.FAILED if error else Status.COMPLETE
    with engine.begin() as conn:
        count = conn.execute(runs.update().where(runs.c.id == run_id,
                        runs.c.attempt_token == token, runs.c.status == Status.RUNNING)
                        .values(status=status, finished_at=utc_time(), error=error)).rowcount
        if not count:
            # 旧进程持过期令牌回来，无权归还借额。
            return
        if result is not None:
            conn.execute(evidence.insert().values(run_id=run_id, report=result, digest=digest))
        quota.release_for_run(conn, run_id)
        # 归还后立刻按队列顺序补额，出借库自己的排队单排在前面。
        quota.allocate_queued(conn)
        log(conn, 'worker', status.value, run_id)


def review(identity, note, actor):
    note = note.strip()
    if not note:
        raise HTTPException(422, '复核意见不能为空')
    with engine.begin() as conn:
        found(conn, evidence, identity)
        count = conn.execute(evidence.update().where(evidence.c.id == identity, evidence.c.reviewed_at.is_(None))
                            .values(review_note=note, reviewer=actor, reviewed_at=utc_time())).rowcount
        if count != 1:
            raise HTTPException(409, '该证据已经复核')
        log(conn, actor, 'review', identity)
        return found(conn, evidence, identity)
