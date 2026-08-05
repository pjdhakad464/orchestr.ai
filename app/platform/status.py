"""Operational status derived from REAL sources only.

Sources:
  * `settings` — presence of a configured key/file tells us honestly whether
    a capability is connected.
  * `validation_history` — the one first-party activity log this app owns.

Anything the platform cannot observe yet (automation runs, workflow queue —
these live in the separate automation service) is returned by
`integration_ready_panels()` as an explicit "not connected" panel, so the UI
can show an integration-ready placeholder instead of a fabricated number.
"""

from __future__ import annotations

from datetime import datetime, timezone

from app.config import settings

try:  # validation history is optional / may be empty on ephemeral hosts
    from app.services.validation_history import list_validation_runs
except Exception:  # pragma: no cover - defensive
    list_validation_runs = None  # type: ignore


def connected_services() -> list[dict]:
    """Honest connection status from configured credentials. 'Available'
    means no key is required (public API); 'Connected' means a key/file is
    present; 'Not configured' means the integration is ready but unset."""
    def state(present: bool) -> str:
        return "Connected" if present else "Not configured"

    return [
        {"name": "IMDb / TMDB Enrichment", "icon": "movie",
         "status": state(bool(settings.tmdb_api_key
                              or settings.tmdb_read_access_token
                              or settings.omdb_api_key))},
        {"name": "Web Search", "icon": "travel_explore",
         "status": state(bool(settings.serpapi_api_key))},
        {"name": "Google Drive", "icon": "folder",
         "status": state(bool(settings.google_service_account_file
                              or settings.google_drive_folder_id))},
        {"name": "IMDb Dataset Index", "icon": "database",
         "status": state(bool(settings.imdb_dataset_dir))},
        {"name": "Wikidata", "icon": "public", "status": "Available"},
    ]


def _runs(limit: int | None = None) -> list:
    if list_validation_runs is None:
        return []
    try:
        return list_validation_runs(limit=limit)
    except Exception:
        return []


def dashboard_summary() -> dict:
    """Counts from real validation history. Zeroes and an `has_data` flag let
    the template show an honest empty state — no invented figures."""
    runs = _runs(limit=500)
    today = datetime.now(timezone.utc).date()
    todays = [r for r in runs if r.created_at.astimezone(timezone.utc).date() == today]
    clean = [r for r in runs if r.issue_count == 0]
    return {
        "has_data": bool(runs),
        "total_validations": len(runs),
        "validations_today": len(todays),
        "clean_runs": len(clean),
        "flagged_runs": len(runs) - len(clean),
        "total_issues": sum(r.issue_count for r in runs),
    }


_TICKET_EVENT = {
    "pending_review": ("Ticket queued for review", "inbox", "info"),
    "approved": ("Ticket approved", "check_circle", "success"),
    "rejected": ("Ticket rejected", "cancel", "warning"),
    "completed": ("Ticket completed", "task_alt", "success"),
}


def _ticket_events(limit: int) -> list[dict]:
    """Real ticket lifecycle events from the ticket store (first-party)."""
    try:
        from app.tickets import get_store
        tickets = get_store().list()
    except Exception:
        return []
    items = []
    for t in tickets[:limit]:
        title, icon, tone = _TICKET_EVENT.get(
            t.status.value, ("Ticket updated", "confirmation_number", "info"))
        items.append({
            "kind": "ticket", "icon": icon, "tone": tone,
            "title": title + " · " + t.request_type,
            "subject": (t.subject or ("#" + t.ticket_id if t.ticket_id else "ticket")),
            "actor": t.client or "—",
            "at": t.updated_at.astimezone(timezone.utc),
            "href": f"/approvals/{t.id}",
        })
    return items


def recent_activity(limit: int = 12) -> list[dict]:
    """Unified activity timeline from real first-party sources (validation
    runs + ticket lifecycle). Returns [] when there is nothing to show."""
    items = []
    for r in _runs(limit=limit):
        clean = r.issue_count == 0
        items.append({
            "kind": "validation",
            "icon": "shield",
            "tone": "success" if clean else "warning",
            "title": "Validation completed"
                     + ("" if clean else f" · {r.issue_count} issue"
                        + ("s" if r.issue_count != 1 else "")),
            "subject": r.original_filename,
            "actor": r.run_by or "—",
            "at": r.created_at.astimezone(timezone.utc),
            "href": f"/api/v1/validate/{r.validation_id}",
        })
    items.extend(_ticket_events(limit))
    items.sort(key=lambda x: x["at"], reverse=True)
    return items[:limit]


def integration_ready_panels() -> list[dict]:
    """Operational surfaces that require the automation service (separate
    deployment). Shown as integration-ready placeholders — never fabricated.
    Wire a real feed by giving each panel a `source` later."""
    return [
        {"key": "automation", "title": "Automation status", "icon": "bolt",
         "note": "Connect the automation service to show today's scheduled runs."},
        {"key": "workflows", "title": "Active workflows", "icon": "account_tree",
         "note": "Live workflow runs appear here once a feed is connected."},
        {"key": "queue", "title": "Queue status", "icon": "queue",
         "note": "Pending and in-flight jobs will surface here."},
        {"key": "reports", "title": "Recent reports", "icon": "description",
         "note": "Generated reports will be listed here when reporting is enabled."},
        {"key": "brandingest", "title": "BrandIngest AI Builder", "icon": "auto_awesome",
         "note": "Generate BrandIngest workbooks from tickets. Open the "
                 "<a href='/brandingest' style='color:var(--brand-primary)'>Builder</a> to start."},
    ]
