from psycopg.types.json import Jsonb

from core.jobs import enqueue
from core.errors import DomainError
from domain.history_store import compatible_history
from domain.kde import estimate_remaining_window
from domain.slip_store import lock_placement

ESTIMATE_REMAINING = "estimate_remaining_drying_duration"
REMAINING_JOB_KINDS = {
    ESTIMATE_REMAINING,
    "estimate_remaining_window",
    "estimate_remaining_p90",
    "estimate_wet_check_remaining",
    "reestimate_remaining_drying_duration",
}


def newest_check(conn, slip_code):
    return conn.execute(
        """SELECT * FROM dryness_checks WHERE slip_code = %s
           ORDER BY checked_at DESC, id DESC LIMIT 1""",
        (slip_code,),
    ).fetchone()


def queue_remaining_estimate(conn, check):
    """Idempotently attach one remaining-time calculation to a wet check."""
    if check is None or check["outcome"] != "wet":
        return None

    existing = conn.execute(
        """SELECT j.id, j.kind, j.status
           FROM wet_remaining_estimates w JOIN jobs j ON j.id = w.job_id
           WHERE w.check_id = %s""",
        (check["id"],),
    ).fetchone()
    if existing is not None:
        return existing
    if check.get("estimate_job_id") is not None:
        legacy_job = conn.execute(
            "SELECT id, kind, status FROM jobs WHERE id = %s",
            (check["estimate_job_id"],),
        ).fetchone()
        if legacy_job is not None:
            conn.execute(
                """INSERT INTO wet_remaining_estimates (check_id, slip_code, job_id)
                   VALUES (%s, %s, %s) ON CONFLICT (check_id) DO NOTHING""",
                (check["id"], check["slip_code"], legacy_job["id"]),
            )
            return legacy_job

    job = enqueue(conn, ESTIMATE_REMAINING, {
        "check_id": check["id"],
        "wet_check_id": check["id"],
        "slip_code": check["slip_code"],
    })
    conn.execute(
        """INSERT INTO wet_remaining_estimates (check_id, slip_code, job_id)
           VALUES (%s, %s, %s)""",
        (check["id"], check["slip_code"], job["id"]),
    )
    conn.execute(
        """UPDATE dryness_checks
           SET estimate_job_id = %s, estimate_status = 'queued'
           WHERE id = %s""",
        (job["id"], check["id"]),
    )
    conn.execute(
        """UPDATE drying_slips
           SET active_wet_check_id = %s,
               remaining_job_id = %s,
               remaining_status = 'queued',
               remaining_p50_minutes = NULL,
               remaining_p90_minutes = NULL,
               remaining_evidence = NULL,
               remaining_estimated_at = NULL
           WHERE slip_code = %s""",
        (check["id"], job["id"], check["slip_code"]),
    )
    return job


def _resolve_check(conn, payload):
    check_id = payload.get("check_id") or payload.get("wet_check_id")
    slip_code = payload.get("slip_code")
    if check_id is None and isinstance(payload.get("check"), dict):
        check_id = payload["check"].get("id") or payload["check"].get("check_id")
    if check_id is not None:
        check = conn.execute(
            "SELECT * FROM dryness_checks WHERE id = %s", (check_id,)
        ).fetchone()
        if check is None:
            raise DomainError(404, "wet inspection for remaining estimate was not found")
        return check
    if slip_code is not None:
        check = newest_check(conn, slip_code)
        if check is not None and check["outcome"] == "wet":
            return check
    raise DomainError(422, "remaining estimate job is missing its wet inspection reference")


def run_remaining_estimate(conn, payload):
    check = _resolve_check(conn, payload or {})
    # Locks bay first, matching all other placement mutations.
    _bay, slip = lock_placement(conn, check["slip_code"])
    latest = newest_check(conn, check["slip_code"])

    stale_reason = None
    if check["outcome"] != "wet":
        stale_reason = "referenced inspection is not a wet check"
    elif latest is None or latest["id"] != check["id"]:
        stale_reason = "a newer inspection has already been recorded"
    elif slip["state"] != "hanging" or slip["hung_at"] is None:
        stale_reason = "slip is no longer hanging"

    if stale_reason is not None:
        conn.execute(
            "UPDATE dryness_checks SET estimate_status = 'stale' WHERE id = %s",
            (check["id"],),
        )
        conn.execute(
            """UPDATE drying_slips SET remaining_status = 'stale'
               WHERE active_wet_check_id = %s AND state = 'hanging'""",
            (check["id"],),
        )
        return {
            "status": "stale",
            "stale": True,
            "reason": stale_reason,
            "check_id": check["id"],
            "wet_check_id": check["id"],
            "slip_code": check["slip_code"],
        }

    elapsed = check["checked_at"] - slip["hung_at"]
    elapsed_minutes = elapsed.total_seconds() / 60
    history = compatible_history(conn, _bay["exposure"], slip["textile"])
    evidence = estimate_remaining_window(
        history, slip["weight_g"], slip["humidity_pct"], elapsed_minutes
    )
    remaining_p50 = evidence["remaining_p50_minutes"]
    remaining_p90 = evidence["remaining_p90_minutes"]

    conn.execute(
        """UPDATE dryness_checks
           SET estimate_status = 'succeeded',
               remaining_p50_minutes = %s,
               remaining_p90_minutes = %s,
               estimate_evidence = %s,
               estimated_at = now()
           WHERE id = %s""",
        (remaining_p50, remaining_p90, Jsonb(evidence), check["id"]),
    )
    conn.execute(
        """UPDATE drying_slips
           SET remaining_status = 'succeeded',
               remaining_p50_minutes = %s,
               remaining_p90_minutes = %s,
               remaining_evidence = %s,
               remaining_estimated_at = now()
           WHERE slip_code = %s AND active_wet_check_id = %s""",
        (remaining_p50, remaining_p90, Jsonb(evidence), check["slip_code"], check["id"]),
    )
    return {
        "status": "succeeded",
        "stale": False,
        "check_id": check["id"],
        "wet_check_id": check["id"],
        "slip_code": check["slip_code"],
        **evidence,
    }


def mark_remaining_job_failed(conn, job_id, error):
    row = conn.execute(
        """UPDATE dryness_checks c
           SET estimate_status = 'failed'
           FROM wet_remaining_estimates w
           WHERE w.job_id = %s AND c.id = w.check_id
           RETURNING c.id""",
        (job_id,),
    ).fetchone()
    conn.execute(
        """UPDATE drying_slips
           SET remaining_status = 'failed'
           WHERE remaining_job_id = %s
              OR active_wet_check_id = (
                  SELECT check_id FROM wet_remaining_estimates WHERE job_id = %s
              )""",
        (job_id, job_id),
    )
    if row is not None:
        return row
    # Also tolerate jobs that referenced a check directly but had no mapping row.
    job = conn.execute("SELECT payload FROM jobs WHERE id = %s", (job_id,)).fetchone()
    if job is None:
        return None
    payload = job["payload"] or {}
    check_id = payload.get("check_id") or payload.get("wet_check_id")
    if check_id is not None:
        return conn.execute(
            """UPDATE dryness_checks SET estimate_status = 'failed'
               WHERE id = %s RETURNING id""",
            (check_id,),
        ).fetchone()
    return None


def retry_remaining_for_job(conn, job):
    """Reset a failed calculation without creating a second calculation row."""
    if job["status"] in ("queued", "succeeded"):
        return job
    conn.execute(
        """UPDATE jobs
           SET status = 'queued', result = NULL, error = NULL, completed_at = NULL
           WHERE id = %s""",
        (job["id"],),
    )
    conn.execute(
        """UPDATE dryness_checks SET estimate_status = 'queued'
           WHERE estimate_job_id = %s
              OR id = (SELECT check_id FROM wet_remaining_estimates WHERE job_id = %s)""",
        (job["id"], job["id"]),
    )
    conn.execute(
        "UPDATE drying_slips SET remaining_status = 'queued' WHERE remaining_job_id = %s",
        (job["id"],),
    )
    return conn.execute(
        "SELECT id, kind, status FROM jobs WHERE id = %s", (job["id"],)
    ).fetchone()


def retry_for_slip(conn, slip_code, check_id=None):
    # Serialize retries for all checks under the bay placement lock.
    _bay, _slip = lock_placement(conn, slip_code)
    if check_id is None:
        check = newest_check(conn, slip_code)
    else:
        check = conn.execute(
            "SELECT * FROM dryness_checks WHERE id = %s AND slip_code = %s",
            (check_id, slip_code),
        ).fetchone()
    if check is None or check["outcome"] != "wet":
        raise DomainError(409, "a wet inspection is required before retrying its estimate")

    job = queue_remaining_estimate(conn, check)
    full_job = conn.execute(
        "SELECT id, kind, status FROM jobs WHERE id = %s", (job["id"],)
    ).fetchone()
    return retry_remaining_for_job(conn, full_job)
