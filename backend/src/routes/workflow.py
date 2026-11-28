from fastapi import APIRouter, Depends
from sqlalchemy import text

from src.config.settings import cache, engine
from src.controllers.workflow import download
from src.models.tables import audit, cases, evidence, runs
from src.schemas.workflow import CaseForm, LoginForm, QuotaForm, ReviewForm
from src.services import domain, quota, workflow
from src.services.security import current_user, login, operator, reviewer

router = APIRouter()


@router.get('/health')
def health():
    with engine.connect() as conn:
        conn.execute(text('SELECT 1')).scalar_one()
    cache.ping()
    return {'ok': True}


@router.post('/login')
def sign_in(form: LoginForm):
    return login(form.username, form.password)


@router.get('/spec')
def spec(_=Depends(current_user)):
    return domain.SPEC


@router.get('/cases')
def list_cases(_=Depends(current_user)):
    return workflow.recent(cases)


@router.post('/cases', status_code=201)
def create_case(form: CaseForm, actor=Depends(operator)):
    return workflow.make_case(form.title, form.payload, actor)


@router.get('/runs')
def list_runs(_=Depends(current_user)):
    return workflow.recent(runs)


@router.get('/runs/{run_id}/quota')
def run_quota(run_id: int, _=Depends(current_user)):
    with engine.connect() as conn:
        return quota.run_detail(conn, run_id)


@router.get('/quotas')
def list_quotas(_=Depends(current_user)):
    with engine.connect() as conn:
        return quota.overview(conn)


@router.post('/quotas')
def set_quota(form: QuotaForm, actor=Depends(operator)):
    with engine.begin() as conn:
        row = quota.upsert_quota(conn, form.node_id, form.quota_bytes, actor)
        # 额度变化可能让排队执行拿齐额度；调低额度不影响已开跑的借额。
        quota.allocate_queued(conn)
        workflow.log(conn, actor, 'set_quota', form.node_id)
        return dict(row)


@router.post('/cases/{case_id}/runs', status_code=202)
def start_run(case_id: int, actor=Depends(operator)):
    return workflow.enqueue(case_id, actor)


@router.get('/evidence')
def list_evidence(_=Depends(current_user)):
    return workflow.recent(evidence)


@router.get('/evidence/{identity}/download')
def export_evidence(identity: int, _=Depends(current_user)):
    return download(identity)


@router.post('/evidence/{identity}/review')
def review_evidence(identity: int, form: ReviewForm, actor=Depends(reviewer)):
    return workflow.review(identity, form.note, actor)


@router.get('/audit')
def list_audit(_=Depends(current_user)):
    return workflow.recent(audit)
