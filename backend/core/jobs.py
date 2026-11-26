from fastapi import APIRouter, Depends
from psycopg.types.json import Jsonb

from core.access import allow
from core.db import transaction
from core.errors import DomainError

router = APIRouter(tags=["Worker"])
JOB_FIELDS = "id, kind, status, result, error, created_at, completed_at"


def enqueue(conn, kind: str, payload: dict) -> dict:
    return conn.execute(
        "INSERT INTO jobs (kind,payload) VALUES (%s,%s) RETURNING id, kind, status",
        (kind, Jsonb(payload)),
    ).fetchone()


@router.get("/jobs/{job_id}")
def detail(job_id: int, _user=Depends(allow())):
    with transaction() as conn:
        row = conn.execute(
            f"SELECT {JOB_FIELDS} FROM jobs WHERE id=%s", (job_id,)
        ).fetchone()
    if row is None:
        raise DomainError(404, "Job not found")
    return row


@router.post("/jobs/{job_id}", dependencies=[Depends(allow("admin", "operator"))])
@router.post("/jobs/{job_id}/retry", dependencies=[Depends(allow("admin", "operator"))])
@router.post("/jobs/{job_id}/rerun", dependencies=[Depends(allow("admin", "operator"))])
def retry(job_id: int, _user=Depends(allow("admin", "operator"))):
    with transaction() as conn:
        current = conn.execute(
            f"SELECT {JOB_FIELDS} FROM jobs WHERE id=%s FOR UPDATE", (job_id,)
        ).fetchone()
        if current is None:
            raise DomainError(404, "Job not found")
        if current["status"] == "failed":
            conn.execute(
                """UPDATE jobs
                   SET status='queued', result=NULL, error=NULL, completed_at=NULL
                   WHERE id=%s""",
                (job_id,),
            )
            conn.execute(
                """UPDATE dryness_checks
                   SET estimate_status='queued'
                   WHERE estimate_job_id=%s
                      OR id=(SELECT check_id FROM wet_remaining_estimates WHERE job_id=%s)""",
                (job_id, job_id),
            )
            conn.execute(
                "UPDATE drying_slips SET remaining_status='queued' WHERE remaining_job_id=%s",
                (job_id,),
            )
        row = conn.execute(
            f"SELECT {JOB_FIELDS} FROM jobs WHERE id=%s", (job_id,)
        ).fetchone()
        return row
