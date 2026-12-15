"""One activity entry per interruption of the selected torrent route."""

import asyncio
import logging
import time

from sqlalchemy import select

from mediahub.db import Activity, Event, Notification, Setting, now
from mediahub.errors import DomainError

EVENT = "vpn.torrent_connection"
KEY = "vpn.torrent_monitor"
APPS = ["MediaVPN", "MediaSeed", "qBittorrent"]
MESSAGES = {
    "blocked": "The VPN route could not be verified. Torrent transfers are blocked.",
    "recovered": "The VPN route and torrent client are verified again.",
    "disabled": "The VPN connection was switched off. Torrent transfers remain blocked.",
}


def incident_details(event):
    if event.type != EVENT:
        return {}
    payload = event.payload
    return {
        "incident": {
            "startedAt": event.created_at,
            "resolvedAt": payload.get("resolvedAt"),
            "state": payload.get("state"),
            "apps": APPS,
        }
    }


class TorrentConnectionMonitor:
    def __init__(self, svc):
        self.svc = svc

    def observe(self, sample):
        # Only the state and the open event ID are stored, never profile names,
        # addresses or third-party error messages. Persist across Core restarts.
        with self.svc.sessions.begin() as db:
            row = db.scalar(select(Setting).where(Setting.key == KEY))
            previous = row.value if row else {}
            if sample and sample.get("enabled") is False:
                state = "disabled"
            elif sample and sample.get("enabled") is True and sample.get("profileId"):
                at = sample.get("checkedAt")
                fresh = type(at) in {int, float} and -5 <= time.time() - at < 60
                verified = (
                    fresh
                    and sample.get("vpn") == "verified"
                    and sample.get("ready") is True
                    and sample.get("downloadsEnabled") is True
                )
                state = "recovered" if verified else "blocked"
            elif previous.get("watching"):
                state = "blocked"
            else:
                return
            event = db.get(Event, previous["open"]) if previous.get("open") else None
            if event and (event.type != EVENT or event.payload.get("state") != "blocked"):
                event = None
            if event is None and state != "blocked":
                watching = state != "disabled"
                if not row and watching:
                    db.add(Setting(key=KEY, value={"watching": True}))
                elif row and previous != {"watching": watching}:
                    row.value = {"watching": watching}
                return
            if event is not None and state == "blocked":
                return
            if event is None:
                event = Event(
                    type=EVENT,
                    source="MediaVPN",
                    severity="warning",
                    message=MESSAGES[state],
                    payload={"state": state},
                )
                db.add(event)
                db.flush()
                db.add(Activity(event_id=event.id))
                db.add(Notification(event_id=event.id, state="pending"))
                marker = {"open": event.id, "watching": True}
                if not row:
                    db.add(Setting(key=KEY, value=marker))
                else:
                    row.value = marker
            else:
                event.severity = "info"
                event.message = MESSAGES[state]
                event.payload = {"state": state, "resolvedAt": now()}
                row.value = {"watching": state != "disabled"}
                for note in db.scalars(
                    select(Notification).where(Notification.event_id == event.id)
                ):
                    note.state = "read"
            data = {
                "id": event.id,
                "event": EVENT,
                "source": event.source,
                "message": event.message,
                "severity": event.severity,
                "timestamp": event.created_at,
                **incident_details(event),
            }
        self.svc.events.publish(EVENT, data)

    async def check(self):
        if not self.svc.shared_vpn.seed_installed():
            self.observe({"enabled": False})
            return
        try:
            sample = await self.svc.shared_vpn.vpn(path="/status", shared=False)
        except DomainError:
            sample = None
        self.observe(sample)

    async def poll(self):
        while True:
            try:
                await self.check()
            except Exception:
                logging.getLogger(__name__).warning("Could not record torrent connection status")
            await asyncio.sleep(20)
