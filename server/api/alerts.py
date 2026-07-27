"""The timer panel: list, dismiss, snooze, cancel.

The panel and the voice tools drive the same scheduler, so a timer set by speaking appears
here and a timer cancelled here stops the announcement mid-ring. "Dismiss" silences what is
sounding; "cancel" removes one that hasn't fired yet — and cancelling one that IS sounding
means dismissing it, which is what the button does when both are true.
"""
from fastapi import APIRouter, Body

from server.tools import clamp_int

SNOOZE_DEFAULT = 5
SNOOZE_MIN = 1
SNOOZE_MAX = 180


def router(aria):
    scheduler = aria.scheduler
    api = APIRouter(prefix="/api/alerts")

    @api.get("")
    async def api_alerts():
        """Pending + sounding timers/alarms/reminders."""
        return {"items": scheduler.payload()}

    @api.post("/dismiss")
    async def api_alerts_dismiss():
        """Silence everything currently sounding."""
        return {"dismissed": scheduler.dismiss()}

    @api.post("/snooze")
    async def api_alerts_snooze(minutes: int = Body(SNOOZE_DEFAULT, embed=True)):
        """Silence what's sounding and re-arm each one N minutes later."""
        mins = clamp_int(minutes, SNOOZE_MIN, SNOOZE_MAX, SNOOZE_DEFAULT)
        labels = [r["label"] for r in scheduler.ringing.values()]
        scheduler.dismiss()
        for label in labels:
            scheduler.schedule(mins * 60, label)
        return {"snoozed": len(labels), "minutes": mins}

    @api.post("/{aid}/cancel")
    async def api_alert_cancel(aid: int):
        """Cancel one pending alert, or silence it if it's already sounding."""
        if aid in scheduler.ringing:
            scheduler.dismiss(aid)
            return {"ok": True}
        if scheduler.cancel(aid):
            await scheduler.publish()
            return {"ok": True}
        return {"ok": False}

    return api
