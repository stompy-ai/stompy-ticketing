"""Move presentation and notifications depend on whether a write occurred."""

from stompy_ticketing.ticket_projection import status_change


def move_answer(result, schema, status, notify_resolution):
    if getattr(result, "unchanged", None) is True:
        return {"action": "unchanged", "message": result.message,
                "ticket": status_change(result)}

    if getattr(result, "unchanged", None) is False:
        # Parking details changed. The previous status is still parked.
        return {"action": "updated", "ticket": {**status_change(result), "previous_status": status}}

    # Email notification for bug ticket resolutions in mcp_global
    if (
        notify_resolution
        and schema == "mcp_global"
        and result.type == "bug"
        and status in ("resolved", "wont_fix", "closed")
    ):
        try:
            meta = result.metadata or {}
            reporter_email = meta.get("reporter_email")
            if reporter_email:
                notify_resolution(
                    report={
                        "id": result.id,
                        "title": result.title,
                        "user_email": reporter_email,
                    },
                    new_status=status,
                )
        except Exception:
            pass  # Email failure should not break the transition

    return {"status": "transitioned", "ticket": status_change(result)}
