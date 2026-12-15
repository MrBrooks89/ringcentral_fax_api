#!/usr/bin/env python3
"""Read-only delivery-state check for a SolarWinds SAM Linux/Unix Script Monitor.

This file is the source-of-record for the script body stored in SAM. It uses
only local service names and the standard spool path; deployment details such
as hostname, IP address, credentials, and SSH account belong in SAM's node and
credential configuration, not in this script.

The check opens the delivery-state SQLite database read-only, inspects the
worker service state, and prints Statistic.* / Message.* output pairs. It
always exits 0 so SAM thresholds determine the component status.
"""

import re
import sqlite3
import subprocess
import sys
import time
from datetime import datetime

DB = "/var/spool/ringcentral-fax/delivery-state/queue.sqlite3"
STALL_SECONDS = 900
ACTIVE_WARN_SECONDS = 1800
NOW = time.time()


def job_epoch(name):
    m = re.match(r"^(\d{8})-(\d{6})-job-\d+\.raw$", name or "")
    if not m:
        return None
    try:
        return datetime.strptime(m.group(1) + m.group(2), "%Y%m%d%H%M%S").timestamp()
    except ValueError:
        return None


def age_text(epoch):
    if not epoch:
        return "unknown age"
    return "%dm" % max(0, int((NOW - epoch) // 60))


def worker_active():
    try:
        if subprocess.run(
            ["systemctl", "is-active", "--quiet", "ringcentral-fax-worker"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5
        ).returncode == 0:
            return True
    except Exception:
        pass
    try:
        return subprocess.run(
            ["pgrep", "-f", "fax_worker.py"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5
        ).returncode == 0
    except Exception:
        return False


def emit(severity, review, blocked, stalled, worker_down, active_trouble, summary):
    pairs = [
        ("severity", severity, summary),
        ("review", len(review), "none" if not review else "; ".join(
            "%s -> %s (%s, %s, %s)" % (
                r["job"], r["recipient"],
                age_text(r["submitted"] or job_epoch(r["job"])),
                r["message_id"] or "no message ID", r["detail"])
            for r in review[:3])),
        ("blocked", len(blocked), "none" if not blocked else
            "%d ready job(s) blocked behind an older review hold" % len(blocked)),
        ("stalled", len(stalled), "none" if not stalled else
            "%d job(s) with no fax in flight for over %dm"
            % (len(stalled), STALL_SECONDS // 60)),
        ("workerDown", worker_down, "worker not active" if worker_down else "worker active"),
        ("activeTrouble", len(active_trouble), "none" if not active_trouble else
            "%d active job(s) with stale or unknown status" % len(active_trouble)),
    ]
    for name, value, message in pairs:
        print("Statistic.%s: %d" % (name, value))
        print("Message.%s: %s" % (name, message))
    sys.exit(0)


try:
    db = sqlite3.connect("file:%s?mode=ro" % DB, uri=True, timeout=5)
    db.row_factory = sqlite3.Row
    rows = db.execute(
        "select rowid, job, recipient, state, attempts, message_id, "
        "due, submitted, detail from jobs").fetchall()
except sqlite3.Error as exc:
    emit(2, [], [], [], 0, [], "cannot read delivery state: %s" % exc)

unfinished = [r for r in rows if r["state"] not in ("completed", "failed")]
review = [r for r in unfinished if r["state"] == "review"]

blocked = []
blocked_ids = set()
for r in unfinished:
    if r["state"] not in ("ready", "retry"):
        continue
    if any(b["recipient"] == r["recipient"]
           and b["state"] == "review"
           and b["rowid"] < r["rowid"] for b in rows):
        blocked.append(r)
        blocked_ids.add(r["rowid"])

in_flight = set()
for r in unfinished:
    if r["state"] in ("active", "submitting"):
        in_flight.add(r["recipient"])
    elif (r["state"] == "retry" and r["due"]
          and NOW - r["due"] <= STALL_SECONDS):
        # A retry that is due soon (or was due within the grace period) is
        # still serializing its destination; ready jobs behind it are normal.
        in_flight.add(r["recipient"])

stalled = []
for r in unfinished:
    if r["state"] not in ("ready", "retry") or r["rowid"] in blocked_ids:
        continue
    if r["recipient"] in in_flight:
        continue
    if r["state"] == "retry":
        if r["due"] and NOW - r["due"] > STALL_SECONDS:
            stalled.append(r)
    else:
        born = job_epoch(r["job"])
        if born and NOW - born > STALL_SECONDS:
            stalled.append(r)

active_trouble = []
for r in unfinished:
    if r["state"] != "active":
        continue
    if (r["submitted"] and NOW - r["submitted"] > ACTIVE_WARN_SECONDS) or \
       (r["detail"] or "").startswith("Status unavailable"):
        active_trouble.append(r)

worker_down = 0 if worker_active() else 1

severity = 0
bits = []
if review:
    severity = 2
    bits.append("%d review hold(s)" % len(review))
if worker_down:
    severity = 2
    bits.append("worker not active")
if blocked:
    severity = max(severity, 1)
    bits.append("%d blocked job(s)" % len(blocked))
if stalled:
    severity = max(severity, 1)
    bits.append("%d stalled job(s)" % len(stalled))
if active_trouble:
    severity = max(severity, 1)
    bits.append("%d active job(s) with status trouble" % len(active_trouble))

summary = "OK - no holds, worker active" if severity == 0 else "; ".join(bits)
emit(severity, review, blocked, stalled, worker_down, active_trouble, summary)
