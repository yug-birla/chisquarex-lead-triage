"""Execution timeline assembled from persisted records only (PS §2.5 audit trace).

Every entry is grounded in a stored row (submission, LLM call log, extraction result,
enrichment check, audit event, webhook delivery/attempt, review version). A stage is shown as
``completed`` only when a record proves it; scheduled-but-not-run work is ``pending``.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

ItemStatus = Literal["completed", "failed", "pending", "skipped"]

# Tie-break order for records persisted in the same transaction (same timestamp).
_STAGE_ORDER = {
    "intake": 0, "dedup": 1, "run": 2, "llm": 3, "validation": 4, "enrichment": 5,
    "triage": 6, "persist": 7, "error": 8, "webhook": 9, "review": 10, "pending": 11,
}  # fmt: skip


_CHANNELS = {"API": "the API", "FORM": "web form", "CSV": "CSV upload"}


def _item(at, stage, status: ItemStatus, title, detail=None, **meta) -> dict[str, Any]:
    return {"at": at, "stage": stage, "status": status, "title": title, "detail": detail, **meta}


def build_timeline(trace: dict[str, Any]) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []

    for index, sub in enumerate(trace["submissions"]):
        origin = f"source {sub['source']}" + (
            f", external ID {sub['external_id']}" if sub["external_id"] else ""
        )
        items.append(
            _item(
                sub["received_at"],
                "intake",
                "completed",
                f"Submission received via {_CHANNELS.get(sub['channel'], sub['channel'])}",
                origin,
                submission_id=sub["id"],
            )
        )
        if sub["is_duplicate"]:
            reason = sub["duplicate_match_reason"].lower().replace("_", " ")
            detail = (
                f"Matched the existing lead by {reason}; no new extraction or enrichment was run."
            )
            items.append(
                _item(sub["received_at"], "dedup", "completed", "Duplicate linked", detail)
            )
        else:
            detail = (
                "No existing lead matched, so a new lead was created."
                if index == 0
                else ("No match; reprocessing requested.")
            )
            if sub["dedupe_conflict"]:
                detail += (
                    " The external ID was already used with different text (conflict recorded)."
                )
            items.append(_item(sub["received_at"], "dedup", "completed", "Duplicate check", detail))

    for run in trace["pipeline_runs"]:
        items.append(
            _item(
                run["started_at"],
                "run",
                "completed",
                f"Pipeline run started ({run['trigger'].lower()})",
                None,
                pipeline_run_id=run["id"],
            )
        )
        for call in run["llm_calls"]:
            status: ItemStatus = (
                "completed" if call["outcome"] == "SUCCESS"
                else "skipped" if call["outcome"] == "SKIPPED_COOLDOWN"
                else "failed"
            )  # fmt: skip
            parts = [call["outcome"].replace("_", " ").lower()]
            if call["http_status"]:
                parts.append(f"HTTP {call['http_status']}")
            if call["latency_ms"] is not None:
                parts.append(f"{call['latency_ms']} ms")
            if call["error_message"] and status != "completed":
                parts.append(call["error_message"])
            items.append(
                _item(
                    call["created_at"],
                    "llm",
                    status,
                    f"LLM call {call['attempt_no'] or '-'}: {call['provider']}",
                    ", ".join(parts),
                    provider=call["provider"],
                    model=call["model"],
                    attempt_no=call["attempt_no"],
                )
            )
        extraction = run["extraction"]
        if extraction is not None:
            if extraction["outcome"] == "VALID":
                notes = extraction["normalizations"] or []
                detail = "Model output matched the strict schema." + (
                    f" {len(notes)} backend correction(s): " + ", ".join(n["code"] for n in notes)
                    if notes
                    else ""
                )
                items.append(
                    _item(
                        extraction["created_at"],
                        "validation",
                        "completed",
                        "Schema validation passed",
                        detail,
                        provider=extraction["provider"],
                        model=extraction["model"],
                    )
                )
            else:
                items.append(
                    _item(
                        extraction["created_at"],
                        "validation",
                        "failed",
                        "No valid model output",
                        "A safe fallback extraction was stored and the lead was routed to review.",
                    )
                )
        for check in run["enrichment_checks"]:
            items.append(_enrichment_item(check))
        for event in trace["audit_events"]:
            if event["pipeline_run_id"] != run["id"]:
                continue
            if event["event_type"] == "LEAD_ROUTED":
                items.append(
                    _item(
                        event["occurred_at"],
                        "triage",
                        "completed",
                        f"Deterministic triage: {event['outcome']}",
                        (event["metadata"] or {}).get("routing_reason"),
                    )
                )
            elif event["event_type"] in ("PIPELINE_ERROR", "PIPELINE_UNRECOVERABLE"):
                meta = event["metadata"] or {}
                detail = meta.get("error_type") or meta.get("error_code")
                title = (
                    "Processing error; retry scheduled for the worker"
                    if event["outcome"] == "RETRY_SCHEDULED"
                    else "Processing failed; lead routed to review"
                )
                items.append(_item(event["occurred_at"], "error", "failed", title, detail))
        if run["status"] == "COMPLETED" and run["finished_at"]:
            items.append(
                _item(
                    run["finished_at"],
                    "persist",
                    "completed",
                    "Result persisted",
                    "Lead status, extraction and enrichment were committed in one transaction.",
                )
            )
        elif run["status"] in ("PENDING", "PROCESSING"):
            items.append(
                _item(
                    None,
                    "pending",
                    "pending",
                    "Processing not finished",
                    f"Current stage: {run['current_stage'].lower()}.",
                )
            )

    for delivery in trace["webhook_deliveries"]:
        if delivery["attempts"]:
            items.append(
                _item(
                    delivery["created_at"],
                    "webhook",
                    "completed",
                    f"Webhook delivery created ({delivery['event_type']})",
                )
            )
        else:
            items.append(
                _item(
                    delivery["created_at"],
                    "webhook",
                    "pending",
                    f"Webhook delivery queued ({delivery['event_type']})",
                    "No delivery attempt has been made yet.",
                )
            )
        for attempt in delivery["attempts"]:
            ok = attempt["status_code"] is not None and 200 <= attempt["status_code"] < 300
            detail = (
                f"HTTP {attempt['status_code']}"
                if attempt["status_code"]
                else attempt["error_code"]
            )
            items.append(
                _item(
                    attempt["started_at"],
                    "webhook",
                    "completed" if ok else "failed",
                    f"Webhook attempt {attempt['attempt_no']} ({attempt['trigger'].lower()})",
                    detail,
                )
            )
        if delivery["attempts"] and delivery["status"] == "PENDING":
            items.append(
                _item(
                    delivery["next_attempt_at"],
                    "webhook",
                    "pending",
                    "Webhook retry scheduled",
                    "Not delivered yet; another attempt is queued.",
                )
            )

    for review in trace["review_versions"]:
        changed = [c["field"] for c in review["changes"] or []]
        items.append(
            _item(
                review["created_at"],
                "review",
                "completed",
                f"Reviewer {review['action'].lower()}d (v{review['version']})",
                f"By {review['reviewer_label']}"
                + (f"; edited {', '.join(changed)}" if changed else ""),
            )
        )

    def key(entry: tuple[int, dict[str, Any]]):
        index, item = entry
        timestamp = datetime.fromisoformat(item["at"]).timestamp() if item["at"] else 0.0
        return (item["at"] is None, timestamp, _STAGE_ORDER[item["stage"]], index)

    return [item for _, item in sorted(enumerate(items), key=key)]


def _enrichment_item(check: dict[str, Any]) -> dict[str, Any]:
    errors = check["errors"] or []
    if check["check_type"] == "EMAIL_DOMAIN":
        title = "Email domain check (DNS/MX)"
        if check["status"] == "SKIPPED":
            detail = "No email was extracted."
        elif check["domain_valid"]:
            detail = f"{check['target']} has MX records" + (
                "; free email provider" if check["is_free_email"] else ""
            )
        else:
            detail = errors[0]["message"] if errors else f"{check['target']}: no valid MX"
    else:
        title = "Company website check (HTTP)"
        if check["status"] == "SKIPPED":
            detail = "No company domain was extracted."
        elif check["website_live"]:
            detail = f"HTTP {check['website_status_code']}" + (
                f", title “{check['website_title']}”" if check["website_title"] else ""
            )
        else:
            detail = errors[0]["message"] if errors else "Website not live"
    status: ItemStatus = {
        "OK": "completed", "NEGATIVE": "completed", "SKIPPED": "skipped",
        "ERROR": "failed", "BLOCKED": "failed",
    }[check["status"]]  # fmt: skip
    return _item(check["created_at"], "enrichment", status, title, detail,
                 check_status=check["status"])  # fmt: skip
