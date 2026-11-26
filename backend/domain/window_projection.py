from datetime import timedelta

from domain.bay_rules import find_bay
from domain.kde import estimate_remaining_window  # re-export for domain callers
from domain.vocabulary import SlipState
from domain.waiting_line import waiting_order

PLACEMENT_FIELDS = ("slip_code", "state", "window_start", "window_end")


def active_schedule_row(conn, bay_code):
    return conn.execute(
        """
        SELECT d.*,
               latest.id AS latest_check_id,
               latest.outcome AS latest_check_outcome,
               latest.checked_at AS latest_check_at,
               wet.id AS wet_check_id,
               wet.checked_at AS wet_check_at,
               wet.remaining_p50_minutes AS check_remaining_p50,
               wet.remaining_p90_minutes AS check_remaining_p90,
               wet.estimate_status AS check_estimate_status,
               wet.estimate_job_id AS check_job_id,
               dry.id AS dry_check_id,
               dry.checked_at AS dry_check_at,
               COALESCE(wre.job_id, wet.estimate_job_id) AS remaining_job_id,
               rj.status AS remaining_job_status,
               rj.result AS remaining_job_result,
               rj.error AS remaining_job_error
        FROM drying_slips d
        LEFT JOIN LATERAL (
            SELECT c.id, c.outcome, c.checked_at
            FROM dryness_checks c
            WHERE c.slip_code = d.slip_code
            ORDER BY c.checked_at DESC, c.id DESC
            LIMIT 1
        ) latest ON true
        LEFT JOIN LATERAL (
            SELECT c.id, c.checked_at, c.remaining_p50_minutes,
                   c.remaining_p90_minutes, c.estimate_status, c.estimate_job_id
            FROM dryness_checks c
            WHERE c.slip_code = d.slip_code AND c.outcome = 'wet'
            ORDER BY c.checked_at DESC, c.id DESC
            LIMIT 1
        ) wet ON true
        LEFT JOIN LATERAL (
            SELECT c.id, c.checked_at
            FROM dryness_checks c
            WHERE c.slip_code = d.slip_code AND c.outcome = 'dry'
            ORDER BY c.checked_at DESC, c.id DESC
            LIMIT 1
        ) dry ON true
        LEFT JOIN wet_remaining_estimates wre ON wre.check_id = wet.id
        LEFT JOIN jobs rj ON rj.id = COALESCE(wre.job_id, wet.estimate_job_id)
        WHERE d.bay_code = %s
          AND d.state IN ('booked', 'hanging', 'ready')
        """,
        (bay_code,),
    ).fetchone()


def _check_id_fields(wet_check_id, dry_check_id):
    latest_check_id = dry_check_id or wet_check_id
    return {
        "wet_check_id": wet_check_id,
        "wet_inspection_id": wet_check_id,
        "used_wet_check_id": wet_check_id,
        "used_check_id": wet_check_id,
        "active_wet_check_id": wet_check_id,
        "basis_wet_check_id": wet_check_id,
        "basis_check_id": wet_check_id,
        "estimate_check_id": wet_check_id,
        "source_check_id": wet_check_id,
        "check_id": wet_check_id,
        "latest_check_id": latest_check_id,
        "inspection_id": wet_check_id,
        "dry_check_id": dry_check_id,
    }


def _tbd_marker(reason, label, *, wet_check_id=None, dry_check_id=None):
    return {
        "status": "pending",
        "schedule_status": "pending",
        "projection_status": "pending",
        "slot_status": "tbd",
        "window_status": "tbd",
        "time_status": "tbd",
        "estimate_status": "pending",
        "pending": True,
        "tbd": True,
        "is_tbd": True,
        "pending_reason": reason,
        "reason": reason,
        "reason_code": reason,
        "pending_status": reason,
        "label": label,
        **_check_id_fields(wet_check_id, dry_check_id),
    }


def _scheduled_marker(*, wet_check_id=None, dry_check_id=None):
    return {
        "status": "scheduled",
        "schedule_status": "scheduled",
        "projection_status": "scheduled",
        "slot_status": "scheduled",
        "window_status": "scheduled",
        "time_status": "scheduled",
        "estimate_status": "succeeded",
        "pending": False,
        "tbd": False,
        "is_tbd": False,
        "pending_reason": None,
        "reason": None,
        "reason_code": None,
        "label": None,
        **_check_id_fields(wet_check_id, dry_check_id),
    }


def _active_projection(active):
    """Return serialized placement, projected clear time, and TBD marker."""
    placement = {key: active[key] for key in PLACEMENT_FIELDS}
    wet_check_id = active["wet_check_id"]
    dry_check_id = active["dry_check_id"]
    placement.update({
        **_check_id_fields(wet_check_id, dry_check_id),
        "remaining_job_id": active["remaining_job_id"],
        "wet_check": {
            "id": wet_check_id,
            "outcome": "wet" if wet_check_id is not None else None,
            "checked_at": active["wet_check_at"],
            "job_id": active["remaining_job_id"],
            "job_status": active["remaining_job_status"],
        } if wet_check_id is not None else None,
    })

    if active["state"] == SlipState.READY:
        marker = _tbd_marker(
            "ready_for_pickup", "验干待取",
            wet_check_id=wet_check_id, dry_check_id=dry_check_id,
        )
        marker["ready_for_pickup"] = True
        marker["awaiting_pickup"] = True
        placement.update(marker)
        placement["estimated_clear"] = None
        placement["projected_window_end"] = None
        return placement, None, marker

    if active["state"] == SlipState.HANGING and wet_check_id is not None:
        job_status = active["remaining_job_status"] or active["check_estimate_status"]
        result = active["remaining_job_result"] or {}
        if active["remaining_job_status"] is None and active["check_estimate_status"] == "succeeded":
            result = {
                "remaining_p90_minutes": active["check_remaining_p90"],
                "remaining_p50_minutes": active["check_remaining_p50"],
            }

        if job_status in (None, "queued"):
            marker = _tbd_marker(
                "estimating", "待算",
                wet_check_id=wet_check_id, dry_check_id=dry_check_id,
            )
            marker["job_status"] = job_status or "missing"
            marker["calculation_status"] = "calculating"
            marker["calculating"] = True
            marker["estimating"] = True
            marker["estimate_status"] = job_status or "missing"
            placement.update(marker)
            placement["estimated_clear"] = None
            placement["projected_window_end"] = None
            return placement, None, marker

        if job_status == "failed":
            error = (active["remaining_job_error"] or "").lower()
            if "long-duration" in error or "long" in error:
                reason, label = "long_samples_insufficient", "长时样本不足"
            else:
                reason, label = "estimate_unavailable", "剩余时长估算不可用"
            marker = _tbd_marker(
                reason, label,
                wet_check_id=wet_check_id, dry_check_id=dry_check_id,
            )
            marker["job_status"] = "failed"
            marker["estimate_status"] = "failed"
            marker["calculation_status"] = reason
            marker[reason] = True
            marker["insufficient_long_samples"] = True
            marker["long_sample_insufficient"] = True
            marker["error"] = active["remaining_job_error"]
            placement.update(marker)
            placement["estimated_clear"] = None
            placement["projected_window_end"] = None
            return placement, None, marker

        remaining_p90 = None
        for key in (
            "remaining_p90_minutes",
            "p90_remaining_minutes",
            "remaining_minutes_p90",
            "remaining_duration_p90_minutes",
            "remaining_p90",
            "p90_remaining",
        ):
            if result.get(key) is not None:
                remaining_p90 = result[key]
                break
        if remaining_p90 is None:
            nested = result.get("remaining_window") or result.get("remaining")
            if isinstance(nested, dict):
                remaining_p90 = nested.get("p90_minutes") or nested.get("p90")
        if remaining_p90 is None:
            remaining_p90 = active["check_remaining_p90"]

        if job_status != "succeeded" or result.get("stale") or remaining_p90 is None:
            marker = _tbd_marker(
                "stale_estimate", "估算已作废",
                wet_check_id=wet_check_id, dry_check_id=dry_check_id,
            )
            marker["estimate_status"] = "stale"
            marker["job_status"] = job_status
            placement.update(marker)
            placement["estimated_clear"] = None
            placement["projected_window_end"] = None
            return placement, None, marker

        remaining_clear = active["wet_check_at"] + timedelta(minutes=int(remaining_p90))
        extension_end = active["window_end"]
        projected_clear = max(extension_end, remaining_clear)
        marker = _scheduled_marker(
            wet_check_id=wet_check_id, dry_check_id=dry_check_id
        )
        marker.update({
            "remaining_p90_minutes": int(remaining_p90),
            "remaining_p50_minutes": result.get("remaining_p50_minutes"),
            "wet_check_at": active["wet_check_at"],
            "remaining_clear": remaining_clear,
            "extension_end": extension_end,
            "estimated_clear": projected_clear,
            "clear_basis": (
                "remaining_p90" if remaining_clear > extension_end
                else "extension" if extension_end > remaining_clear
                else "extension_and_remaining_p90"
            ),
        })
        placement.update(marker)
        placement["stored_window_end"] = active["window_end"]
        placement["window_end"] = projected_clear
        placement["window_end_basis"] = "max(extension_due, wet_check_at + remaining_p90)"
        return placement, projected_clear, marker

    marker = _scheduled_marker(
        wet_check_id=wet_check_id, dry_check_id=dry_check_id
    )
    marker["clear_basis"] = "window_end"
    marker["estimated_clear"] = active["window_end"]
    placement.update(marker)
    return placement, active["window_end"], marker


def bay_schedule(conn, bay_code):
    bay = find_bay(conn, bay_code)
    active = active_schedule_row(conn, bay_code)
    placement, cursor, active_marker = (
        _active_projection(active) if active is not None else (None, None, None)
    )

    projections = []
    waiters = waiting_order(conn, bay_code)
    if cursor is None and active is not None:
        # The current placement cannot provide a reliable clear time. Every
        # absolute waiter window is therefore TBD while ticket order is retained.
        for ticket in waiters:
            item = {
                "ticket_no": ticket["ticket_no"],
                "slip_code": ticket["slip_code"],
                "estimated_start": None,
                "estimated_clear": None,
            }
            item.update(active_marker)
            projections.append(item)
    else:
        for ticket in waiters:
            start = max(cursor, ticket["intake_at"]) if cursor is not None else ticket["intake_at"]
            clear = start + timedelta(minutes=ticket["p90_minutes"])
            item = {
                "ticket_no": ticket["ticket_no"],
                "slip_code": ticket["slip_code"],
                "estimated_start": start,
                "estimated_clear": clear,
            }
            marker = _scheduled_marker(
                wet_check_id=(active_marker or {}).get("wet_check_id"),
                dry_check_id=(active_marker or {}).get("dry_check_id"),
            )
            item.update(marker)
            cursor = clear
            projections.append(item)

    schedule_pending = active is not None and cursor is None
    context = active_marker or {}
    wet_check_id = context.get("wet_check_id")
    wet_check = None
    estimate = None
    if wet_check_id is not None and active is not None:
        remaining_p90 = (placement or {}).get(
            "remaining_p90_minutes", active["check_remaining_p90"]
        )
        wet_check = {
            "id": wet_check_id,
            "outcome": "wet",
            "checked_at": active["wet_check_at"],
            "remaining_p50_minutes": active["check_remaining_p50"],
            "remaining_p90_minutes": remaining_p90,
            "job_id": active["remaining_job_id"],
            "job_status": active["remaining_job_status"],
        }
        estimate = {
            "kind": "wet_check_remaining_p90",
            "type": "wet_check_remaining_p90",
            "wet_check_id": wet_check_id,
            "check_id": wet_check_id,
            "job_id": active["remaining_job_id"],
            "job_status": active["remaining_job_status"],
            "estimate_status": context.get("estimate_status"),
            "status": context.get("pending_reason") if schedule_pending else "succeeded",
            "state": context.get("status", "scheduled"),
            "schedule_status": context.get("schedule_status", "scheduled"),
            "pending": schedule_pending,
            "tbd": schedule_pending,
            "reason": context.get("reason") if schedule_pending else None,
            "pending_reason": context.get("pending_reason") if schedule_pending else None,
            "remaining_p50_minutes": (placement or {}).get("remaining_p50_minutes"),
            "remaining_p90_minutes": remaining_p90,
            "estimated_clear": (placement or {}).get("estimated_clear"),
        }
        if placement is not None:
            placement["estimate"] = estimate
    return {
        "bay": bay,
        "placement": placement,
        "waiting": projections,
        "schedule_status": "pending" if schedule_pending else "scheduled",
        "status": "pending" if schedule_pending else "scheduled",
        "estimate_status": context.get("estimate_status") if active is not None else None,
        "calculation_status": context.get("calculation_status"),
        "pending": schedule_pending,
        "tbd": schedule_pending,
        "is_tbd": schedule_pending,
        "pending_reason": context.get("pending_reason") if schedule_pending else None,
        "reason": context.get("reason") if schedule_pending else None,
        "reason_code": context.get("reason_code") if schedule_pending else None,
        "label": context.get("label") if schedule_pending else None,
        "wet_check": wet_check,
        "estimate": estimate,
        **_check_id_fields(wet_check_id, context.get("dry_check_id")),
    }
