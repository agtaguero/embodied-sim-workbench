"""One local API process. Only the live Pod may advance the control cursor."""

import base64
import threading
import time

from contracts.api.production import Control, Preview
from workbench.access import Conflict, Denied, Missing, Pod, User, member


def authorize(db, key, actor, *, worker=False):
    row = db.execute(
        """SELECT r.created_by,i.attempt_id,i.pod_uid,d.yielding,d.paused,
        a.mode,a.window_id FROM runs r JOIN instances i ON (r.project,r.id)=(i.project,i.run_id)
        JOIN dispatch d ON (d.project,d.run_id)=(r.project,r.id)
        JOIN native_jobs j ON (j.project,j.run_id)=(i.project,i.run_id) AND j.attempt=i.attempt_id AND j.pod_uid=i.pod_uid CROSS JOIN admission a
        WHERE (r.project,r.id)=(%s,%s) AND r.state='running' AND j.released IS NULL
        AND i.valid_until>clock_timestamp() AND a.mode!='closed'
        AND r.request::jsonb->'config'->>'action_source'='operator'""",
        key,
    ).fetchone()
    if not row:
        raise Missing
    if worker:
        if not isinstance(actor, Pod) or row["pod_uid"] != actor.uid:
            raise Denied
        actor = User(row["created_by"])
    if member(db, key[0], actor, "write", finishing=True) != row["created_by"]:
        raise Denied
    reason = (
        "paused"
        if row["paused"]
        else "maintenance"
        if row["mode"] != "open"
        else "window"
        if row["window_id"]
        else row["yielding"]
    )
    return row["attempt_id"], reason


def fresh(cmd):
    return 0 < cmd.expires_ms - time.time_ns() // 1_000_000 <= 1000


class Channel:
    """No backlog. A timed out HTTP response is recovered by reading the last ack."""

    def __init__(self):
        self.cv = threading.Condition()
        self.frame = None
        self.command = None
        self.delivered = False
        self.touched = time.monotonic()

    def read(self):
        with self.cv:
            if not self.frame:
                raise Missing
            return self.frame

    def send(self, cmd: Control, *, timeout=1):
        with self.cv:
            frame = self.read()
            if (
                self.command
                or frame.attempt != cmd.attempt
                or cmd.sequence != frame.sequence + 1
                or not fresh(cmd)
                or frame.phase == "sealed"
                or (cmd.kind == "start") != (frame.phase == "preview")
                or (cmd.kind == "finish" and not frame.steps)
            ):
                raise Conflict("stale, pending or invalid command")
            self.command = cmd
            self.delivered = False
            self.cv.notify_all()
            if not self.cv.wait_for(lambda: self.command is not cmd, timeout):
                if not self.delivered:
                    self.command = None
                raise Conflict("confirmation pending, read the cursor")
            if self.frame.sequence != cmd.sequence:
                raise Conflict("command expired")
            return self.frame

    def exchange(self, frame: Preview, reason=None, *, wait=0.2):
        try:
            image = base64.b64decode(frame.jpeg, validate=True)
            if not image.startswith(b"\xff\xd8") or not image.endswith(b"\xff\xd9"):
                raise ValueError
        except ValueError as exc:
            raise Conflict("invalid JPEG frame") from exc
        with self.cv:
            previous = self.frame
            if not previous:
                if frame.sequence or frame.steps or frame.phase != "preview":
                    raise Conflict("unknown session, cannot replay input")
            elif self.delivered:
                cmd = self.command
                steps = previous.steps + int(cmd.kind == "step")
                if (
                    frame.attempt != previous.attempt
                    or frame.sequence != cmd.sequence
                    or frame.steps != steps
                    or frame.phase == "preview"
                    or frame.limit != previous.limit
                    or steps > frame.limit
                    or (steps == frame.limit and frame.phase != "sealed")
                    or (cmd.kind == "start" and frame.phase != "recording")
                    or (cmd.kind == "finish" and frame.phase != "sealed")
                ):
                    raise Conflict("wrong acknowledgement")
                self.command = None
                self.delivered = False
            elif frame != previous:
                raise Conflict("unsolicited frame")
            self.touched = time.monotonic()
            self.frame = frame
            self.cv.notify_all()
            if frame.phase == "sealed":
                return {}
            if reason and frame.phase == "preview":
                self.command = None
                self.cv.notify_all()
                return {"yielding": reason}
            self.cv.wait_for(lambda: self.command is not None and not self.delivered, wait)
            if not self.command or self.delivered:
                return {}
            if not fresh(self.command):
                self.command = None
                self.cv.notify_all()
                return {}
            self.delivered = True
            return {"command": self.command}


class Sessions:
    def __init__(self):
        self.channels = {}
        self.lock = threading.Lock()

    def active(self, db, key, actor, attempt=None, *, worker=False):
        current, reason = authorize(db, key, actor, worker=worker)
        if attempt is not None and current != attempt:
            raise Conflict("inactive attempt")
        with self.lock:
            for old, channel in list(self.channels.items()):
                if time.monotonic() - channel.touched > 15:
                    del self.channels[old]
            return self.channels.setdefault((*key, current), Channel()), reason
