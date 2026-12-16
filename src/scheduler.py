import os
import sys
import json
import logging
import subprocess
import threading
from datetime import datetime, timedelta
from apscheduler.triggers.interval import IntervalTrigger

from src.activity import ActivityTracker, SnapshotSender
from src.config import ACTIVITY_PATH, LOG_PATH, save_config
from src.conference import detector as conference
from src.gate import ReminderGate
from src.library import LIBRARY, page_settings
from src.logs import DRINKS, MAX_WATER_ML, drinks_today_ml, water_today_ml
from src.session_lock import is_locked
from src.triggers import TriggerServer, ensure_token, trigger_url

# Determine root script directory
script_dir = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))

current_status = {}
current_config = None
paused_until = None


def get_current_status():
    status = dict(current_status)
    if is_paused():
        status["paused_until"] = paused_until.isoformat(timespec="seconds")
    config = current_config or {}
    # Enabled types, so the top bar can offer "<title> now" for each without knowing the library.
    conf = conference.state()
    status["conference"] = {"active": conf["active"], "reasons": conf["reasons"]}
    status["types"] = [{"key": key, "title": entry["title"]}
                       for key, entry in LIBRARY.items() if config.get(key, {}).get("enabled")]
    water = config.get("water", {})
    if water.get("enabled"):
        status["water_today_ml"] = water_today_ml()
        status["water_goal_ml"] = page_settings("water", water).get("daily_goal_ml", 2000)
    return status


def emit(event_type, **fields):
    """Send a webhook event; never raises. Returns the WebhookTask or None."""
    try:
        return conference.send_event(event_type, **fields)
    except Exception as e:
        logging.debug(f"Event {event_type} not sent: {e}")
        return None


def _gate_event(event_type, **fields):
    global _window_seen
    if event_type == "screen":
        activity.set_locked(fields["state"] == "locked")
    elif event_type in ("reminder_shown", "reminder_closed"):
        _window_seen = datetime.now()
        if event_type == "reminder_shown" and fields["trigger"] != "now":
            _last_done[fields["module"]] = _window_seen
    return emit(event_type, **fields)


def _local_iso(moment):
    return moment.astimezone().isoformat(timespec="seconds")


def next_times(now=None):
    """module -> ISO time of its next regular reminder, enabled modules with a regular time only
    (not those whose goal is reached today)."""
    now = (now or datetime.now()).replace(microsecond=0)
    result = {}
    for module in LIBRARY:
        entry = (current_config or {}).get(module) or {}
        minutes = minutes_to_next_regular(module, now)
        if minutes is None or goal_reached(module, entry):
            continue
        result[module] = _local_iso(now + timedelta(minutes=minutes))
    return result


def build_snapshot():
    """The state Home Assistant keeps as sensors (event "snapshot")."""
    drinks = drinks_today_ml()
    goal = page_settings("water", (current_config or {}).get("water", {})).get("daily_goal_ml", 2000)
    return {**trigger_fields(),
            "paused_until": _local_iso(paused_until) if is_paused() else None,
            "conference": "on" if conference.active else "off",
            "today_ml": sum(drinks.values()), "coffee_ml": drinks["coffee"], "goal_ml": goal,
            "active_min_today": activity.minutes, "next": next_times()}


def trigger_fields():
    """trigger_url for the webhook messages while triggers are on, so the receiver needs no
    address of this computer of its own."""
    if trigger_server.port is None:
        return {}
    url = trigger_url((current_config or {}).get("triggers"))
    return {"trigger_url": url} if url else {}


def report_snapshot(snapshot):
    return emit("snapshot", **snapshot)


def report_rating(rating):
    """A posture rating the reminder window just saved (RATING <n>)."""
    if isinstance(rating, bool) or not isinstance(rating, int) or not 1 <= rating <= 5:
        raise ValueError(f"invalid rating {rating!r}")
    return emit("posture_rating", rating=rating)


def report_drink(kind, ml):
    """A drink the reminder window just logged (DRINK <kind> <ml>): sent to the webhook with the
    day's totals from the log, so Home Assistant can keep its sensors. Returns the WebhookTask or
    None (no webhook URL)."""
    if kind not in DRINKS or not 0 < ml <= MAX_WATER_ML:
        raise ValueError(f"invalid drink {kind} {ml}")
    drinks = drinks_today_ml()
    goal = page_settings("water", (current_config or {}).get("water", {})).get("daily_goal_ml", 2000)
    return conference.send_event("drink", kind=kind, ml=ml, today_ml=sum(drinks.values()),
                                 coffee_ml=drinks["coffee"], goal_ml=goal)


def pause(minutes):
    global paused_until
    paused_until = datetime.now() + timedelta(minutes=minutes)
    logging.info(f"Reminders paused until {paused_until:%H:%M}")
    emit("pause", paused_until=_local_iso(paused_until))


def resume():
    global paused_until
    paused_until = None
    logging.info("Reminders resumed")
    emit("pause", paused_until=None)


def is_paused() -> bool:
    return paused_until is not None and datetime.now() < paused_until


# "Later" on a reminder page: the window closes and the daemon brings the reminder back halfway to
# the type's next regular time, so a type that comes every 2 h waits an hour and one that comes every
# 40 min waits 20. A second Later in a row (or a first one with the next regular time under
# SKIP_BELOW minutes away) lets the reminder drop out: the next regular time is the next one shown.
# Other reminders go on meanwhile. A type with no regular time (triggered by hand) comes back once
# after NO_SCHEDULE_SNOOZE minutes.
SKIP_BELOW = 10  # min
NO_SCHEDULE_SNOOZE = 10  # min
_snoozes = {}  # module -> {"count": Laters in a row, "due": datetime the reminder comes back, or None}
_snooze_lock = threading.Lock()


def minutes_to_next_regular(module, now=None):
    """Minutes from now until <module>'s next scheduled time, or None if it has none."""
    config = current_config or {}
    entry = config.get(module) or {}
    reminders = [r for r in entry.get("reminders", []) if isinstance(r, (int, float))]
    interval = config.get("global_interval")
    if not entry.get("enabled") or not reminders or not interval:
        return None
    now = now or datetime.now()
    elapsed = ((now.hour * 60 + now.minute) % interval) * 60 + now.second
    period = interval * 60
    # A time due this very second counts as the next period's.
    return min((r * 60 - elapsed) % period or period for r in reminders) / 60


def snooze(module, now=None):
    """Later was pressed on <module>; returns the minutes until it is shown again: its snooze, or
    its next regular time when it drops out (0 if it has none)."""
    if module not in LIBRARY:
        raise ValueError(f"Unknown reminder module: {module}")
    now = now or datetime.now()
    if not (current_config or {}).get(module, {}).get("enabled"):
        # A demo of a turned-off type (settings window): Later just closes it.
        logging.info(f"{module} is off; Later on its demo snoozes nothing")
        return 0
    gap = minutes_to_next_regular(module, now)
    with _snooze_lock:
        count = _snoozes.get(module, {}).get("count", 0) + 1
        if gap is None:
            minutes = NO_SCHEDULE_SNOOZE if count == 1 else None
        elif count == 1 and gap >= SKIP_BELOW:
            minutes = gap / 2
        else:
            minutes = None
        due = now + timedelta(minutes=minutes) if minutes is not None else None
        _snoozes[module] = {"count": count, "due": due}
    if minutes is not None:
        logging.info(f"{module} snoozed for {minutes:.0f} min (Later #{count} in a row)")
        emit("reminder_snoozed", module=module, minutes=round(minutes), count=count)
        return minutes
    if gap is None:
        logging.info(f"{module} dropped out after Later #{count}; it has no regular time")
        emit("reminder_skipped", module=module, reason="dropped")
        return 0
    logging.info(f"{module} dropped out after Later #{count}; next regular time in {gap:.0f} min")
    emit("reminder_skipped", module=module, reason="dropped")
    return gap


def snoozed(module):
    """Whether <module> waits for its snooze to end."""
    with _snooze_lock:
        return (_snoozes.get(module) or {}).get("due") is not None


def due_snoozes(now=None):
    """Modules whose snooze has ended; they are marked as back (the Later count stays)."""
    now = now or datetime.now()
    with _snooze_lock:
        due = [m for m, s in _snoozes.items() if s.get("due") is not None and s["due"] <= now]
        for m in due:
            _snoozes[m]["due"] = None
    return due


def scheduled_reminder_due(module):
    """The type's own scheduled time came. Returns False to leave it out while it is snoozed;
    otherwise the Later count starts again."""
    with _snooze_lock:
        s = _snoozes.get(module)
        if s and s.get("due") is not None:
            return False
        _snoozes.pop(module, None)
        return True

# Reminders set off from outside (src/triggers.py). A "due" never stacks on another reminder: it
# waits until spacing_min after the last window and is ignored within min_repeat_min of the same
# type. The regular times stay where they are; one is left out when the type was shown or reported
# done within half the gap before it, so a signal does not get a second reminder shortly after.
_last_done = {}  # module -> datetime it was last shown (not by hand) or reported done
_waiting = []    # modules with a "due" that waits for its turn
_window_seen = None  # datetime a reminder window last opened or closed
_trigger_lock = threading.RLock()


def covered(module, slot, when):
    """Whether the regular time `slot` of module, falling at `when`, is left out."""
    config = current_config or {}
    done = _last_done.get(module)
    if done is None or not config.get("triggers", {}).get("enabled"):
        return False
    interval = config["global_interval"]
    slots = config[module].get("reminders", [])
    gap = min(((slot - other) % interval or interval for other in slots), default=interval)
    return when - done < timedelta(minutes=gap / 2)


def _refusal(module):
    """Why a "due" for module would not be shown now or later, or None."""
    entry = (current_config or {}).get(module) or {}
    if not entry.get("enabled"):
        return "disabled"
    if is_paused():
        return "paused"
    if goal_reached(module, entry):
        return "goal_reached"
    if snoozed(module):
        return "snoozed"
    return None


def on_trigger(module, action, now=None):
    """A signal from outside; returns (result, reason) for the caller."""
    now = now or datetime.now()
    with _trigger_lock:
        if action == "done":
            logging.info(f"Trigger: {module} done")
            _last_done[module] = now
            if module in _waiting:
                _waiting.remove(module)
            with _snooze_lock:
                _snoozes.pop(module, None)
            gate.cancel(module)
            return "done", None
        reason = _refusal(module)
        done = _last_done.get(module)
        repeat = (current_config or {}).get("triggers", {}).get("min_repeat_min", 0)
        if not reason and done is not None and now - done < timedelta(minutes=repeat):
            reason = "recent"
        if not reason and (module in _waiting or gate.pending == module):
            reason = "already_waiting"
        if reason:
            logging.info(f"Trigger: {module} due, ignored ({reason})")
            return "ignored", reason
        logging.info(f"Trigger: {module} due")
        _waiting.append(module)
        result = release_waiting(now)
        if module in _waiting:
            return "waiting", "spacing"
        return result, None


def release_waiting(now=None):
    """Hand the oldest waiting "due" to the gate once no window is open and the last one is
    spacing_min old; returns the gate's answer or None."""
    now = now or datetime.now()
    with _trigger_lock:
        if not _waiting or gate.window_open:
            return None
        spacing = (current_config or {}).get("triggers", {}).get("spacing_min", 0)
        if _window_seen is not None and now - _window_seen < timedelta(minutes=spacing):
            return None
        module = _waiting.pop(0)
        reason = _refusal(module)
        if reason:
            emit("reminder_skipped", module=module,
                 reason=reason if reason in ("paused", "goal_reached", "snoozed") else "dropped")
            return "ignored"
        return gate.request(module, current_config[module], trigger="external")


trigger_server = TriggerServer(on_trigger, LIBRARY)


def update_status(status):
    global current_status
    if (
        not current_status
        or current_status.get("next_reminder") != status["next_reminder"]
    ):
        if status.get("next_reminder"):
            minutes_to_next = int(status["time_to_next"].split(":")[0])
            logging.info(
                f"Next {status['next_reminder']} reminder in {minutes_to_next} minutes"
            )
    current_status = status

def goal_reached(module, settings, today=None):
    """Water with "Stop at goal" on and today's goal reached: no more water reminders today. A
    reminder shown by hand ("now" in the menu) still opens."""
    if module != "water":
        return False
    settings = page_settings(module, settings)
    if not settings.get("stop_at_goal", True):
        return False
    try:
        goal = float(settings.get("daily_goal_ml") or 2000)
    except (TypeError, ValueError):
        goal = 2000
    today = water_today_ml() if today is None else today
    return today >= goal


def log_goal_skipped(module, settings, today=None, action=""):
    today = water_today_ml() if today is None else today
    try:
        goal = float(page_settings(module, settings).get("daily_goal_ml") or 2000)
    except (TypeError, ValueError):
        goal = 2000
    extra = f" {action}" if action else ""
    logging.info(f"Skipping {module} reminder{extra}: today's goal is reached ({today} / {goal:g} ml)")
    emit("reminder_skipped", module=module, reason="goal_reached")


def trigger_reminder(module, settings):
    # During a video conference the gate defers the reminder until the conference has ended.
    if is_paused():
        logging.info(f"Skipping {module} reminder while paused")
        emit("reminder_skipped", module=module, reason="paused")
        return
    if goal_reached(module, settings):
        log_goal_skipped(module, settings)
        return

    logging.info(f"Triggering {module} reminder")
    current_time = datetime.now()
    trigger_key = (current_time.hour, current_time.minute)

    if not hasattr(trigger_reminder, "last_triggers"):
        trigger_reminder.last_triggers = {}

    if trigger_reminder.last_triggers.get(module) == trigger_key:
        logging.debug(f"Skipping duplicate {module} reminder")
        return

    trigger_reminder.last_triggers[module] = trigger_key

    gate.request(module, settings)


# Windows: a hidden overlay process is started this many seconds before a reminder is due (and on
# PREWARM), so the reminder opens without the ~1.3 s cold start of Python, .NET and WebView2. Idle it
# holds about 200 MB, so it is not kept around all the time.
WARM_OVERLAY = os.name == "nt"
PREWARM_LEAD = 30
_standby = None
_standby_lock = threading.Lock()


def _overlay_command(*args):
    return [sys.executable, os.path.join(script_dir, "notifications.py"), *args]


def _overlay_io():
    """Popen arguments for an overlay: no console window, and native crash output (a .NET exception
    from pywebview's WinForms backend is printed by the runtime, not by Python) kept in a log file."""
    kwargs = {"stdout": subprocess.DEVNULL}
    try:
        kwargs["stderr"] = open(os.path.join(os.path.dirname(LOG_PATH), "overlay-errors.log"), "ab")
    except OSError:
        kwargs["stderr"] = subprocess.DEVNULL
    if os.name == "nt":
        kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
    return kwargs


def prewarm():
    """Start the hidden standby overlay unless one is ready already (Windows only)."""
    global _standby
    if not WARM_OVERLAY:
        return
    with _standby_lock:
        if _standby is not None and _standby.poll() is None:
            return
        io = _overlay_io()
        try:
            _standby = subprocess.Popen(_overlay_command("standby"), stdin=subprocess.PIPE, **io)
            logging.info(f"Warming up an overlay for the next reminder (pid {_standby.pid})")
        except OSError as e:
            _standby = None
            logging.error(f"Could not start a warm overlay: {e}")
        finally:
            if hasattr(io.get("stderr"), "close"):
                io["stderr"].close()


def spawn_reminder(module, settings):
    """Start the overlay for one reminder in its own process; returns the process. Uses the warm
    standby overlay when there is one."""
    global _standby
    if module not in LIBRARY:
        raise ValueError(f"Unknown reminder module: {module}")
    page = page_settings(module, settings)
    with _standby_lock:
        proc, _standby = _standby, None
    if proc is not None and proc.poll() is None:
        try:
            proc.stdin.write((json.dumps({"module": module, "settings": page}) + "\n").encode())
            proc.stdin.flush()
            logging.info(f"Opening {module} in the warm overlay (pid {proc.pid})")
            return proc
        except OSError as e:
            logging.warning(f"Warm overlay did not take {module} ({e}); starting a new one")
    io = _overlay_io()
    try:
        proc = subprocess.Popen(_overlay_command("show", module, "--settings", json.dumps(page)), **io)
        logging.info(f"Opening {module} with a cold start (pid {proc.pid})")
        return proc
    finally:
        if hasattr(io.get("stderr"), "close"):
            io["stderr"].close()


def launch_reminder(module, settings):
    """Show a reminder on request (TRIGGER, the settings window's test button). Waits like a due
    one while the screen is locked or another reminder is open. Returns "shown", "deferred" or "dropped"."""
    if module not in LIBRARY:
        raise ValueError(f"Unknown reminder module: {module}")
    with _snooze_lock:
        # Shown fresh by hand: a Later on it is a first Later again, and a pending snooze is moot.
        _snoozes.pop(module, None)
    return gate.request(module, settings, manual=True)


def find_missed(since, until):
    """(module, settings) of the latest reminder due after `since` and up to `until` (epoch seconds)."""
    config = current_config
    if not config:
        return None
    interval = config["global_interval"]
    until_minute = datetime.fromtimestamp(until).replace(second=0, microsecond=0)
    elapsed = (until_minute.hour * 60 + until_minute.minute) % interval
    latest = None
    water_skipped = False
    for module in LIBRARY:
        if config.get(module, {}).get("enabled"):
            at_goal = goal_reached(module, config[module])
            for reminder in config[module].get("reminders", []):
                due = until_minute - timedelta(minutes=(elapsed - reminder) % interval)
                if due.timestamp() > since:
                    if at_goal:
                        water_skipped = True
                    elif latest is None or due > latest[0]:
                        latest = (due, module)
    if water_skipped:
        log_goal_skipped("water", config["water"], action="missed during suspend")
    return (latest[1], config[latest[1]]) if latest else None


def skip_reason():
    if is_paused():
        return "paused"
    return None


gate = ReminderGate(spawn_reminder, is_locked=is_locked, find_missed=find_missed, skip_reason=skip_reason,
                    in_conference=lambda: conference.active, on_event=_gate_event)
activity = ActivityTracker(path=ACTIVITY_PATH)
snapshots = SnapshotSender(build_snapshot, report_snapshot)


def start_activity():
    """Daemon start: the activity count begins now, unlocked unless the session says it is locked."""
    try:
        locked = bool(is_locked())
    except Exception:
        locked = False
    activity.reset(locked=locked)

def schedule_reminders(scheduler, config):
    if not config or not isinstance(config, dict):
        logging.error("schedule_reminders called with invalid config; skipping schedule")
        return

    global current_config
    current_config = config
    conference.configure(config.get("conference"))
    conference.start()
    triggers = config.get("triggers") or {}
    if ensure_token(triggers):
        save_config(config)
    listening_changed = trigger_server.configure(triggers)
    scheduler.remove_all_jobs()
    interval_minutes = config["global_interval"]
    logging.info(f"Scheduling reminders with {interval_minutes} minute intervals")

    # Normalise reminder offsets modulo global_interval to keep them consistent
    for module in LIBRARY:
        if config.get(module, {}).get("enabled"):
            raw_reminders = config[module].get("reminders", [])
            normalised = sorted(set(int(r) % interval_minutes for r in raw_reminders if isinstance(r, (int, float))))
            if normalised != raw_reminders:
                logging.info(f"Normalised {module} reminders to interval {interval_minutes}m: {normalised}")
                config[module]["reminders"] = normalised

    current_time = datetime.now()
    elapsed_minutes = (current_time.hour * 60 + current_time.minute) % interval_minutes

    next_times = []
    for module in LIBRARY:
        if config.get(module, {}).get("enabled") and not goal_reached(module, config[module]):
            for reminder in config[module].get("reminders", []):
                minutes_until = (reminder - elapsed_minutes) % interval_minutes
                next_times.append((minutes_until, module))

    if next_times:
        next_reminder = min(next_times, key=lambda x: x[0])
        logging.info(
            f"First {next_reminder[1]} reminder will trigger in {next_reminder[0]} minutes"
        )
    else:
        logging.info("No enabled reminders found; waiting for configuration reload")

    def check_and_trigger_reminders():
        current_time = datetime.now()
        gate.tick()
        release_waiting()
        try:
            activity.tick()
            snapshots.tick()
        except Exception as e:
            logging.debug(f"Activity or snapshot failed: {e}")
        elapsed_minutes = (
            current_time.hour * 60 + current_time.minute
        ) % interval_minutes
        elapsed_seconds = current_time.second

        next_reminder = None
        next_reminder_type = None
        time_to_next = float("inf")

        today_water = None
        if config.get("water", {}).get("enabled"):
            today_water = water_today_ml()

        for module in LIBRARY:
            if config.get(module, {}).get("enabled"):
                at_goal = goal_reached(module, config[module], today=today_water)
                for reminder in config[module].get("reminders", []):
                    time_to_reminder = (
                        (reminder - elapsed_minutes) % interval_minutes
                    ) * 60 - elapsed_seconds
                    if time_to_reminder < 0:
                        time_to_reminder += interval_minutes * 60

                    due_at = current_time + timedelta(seconds=time_to_reminder)
                    if not at_goal and 0 <= time_to_reminder < time_to_next \
                            and not covered(module, reminder, due_at):
                        time_to_next = time_to_reminder
                        next_reminder = reminder
                        next_reminder_type = module

                    if elapsed_minutes == (reminder % interval_minutes) and elapsed_seconds < 1:
                        if covered(module, reminder, current_time):
                            logging.info(f"Skipping scheduled {module} reminder: done a short while ago")
                            emit("reminder_skipped", module=module, reason="done")
                        elif scheduled_reminder_due(module):
                            trigger_reminder(module, config[module])
                        else:
                            logging.info(f"Skipping scheduled {module} reminder: it is snoozed")
                            emit("reminder_skipped", module=module, reason="snoozed")

        if not is_paused():
            for module in due_snoozes():
                if config.get(module, {}).get("enabled"):
                    if goal_reached(module, config[module], today=today_water):
                        log_goal_skipped(module, config[module], today=today_water, action="after snooze")
                        continue
                    logging.info(f"{module} back after snooze")
                    gate.request(module, config[module], trigger="after_snooze")

        # Not at 0: that is the tick the reminder fires in, which just used the warm overlay.
        if (0 < time_to_next <= PREWARM_LEAD or gate.can_prewarm_pending) and not is_paused():
            prewarm()

        if time_to_next == float("inf"):
            minutes_to_next, seconds_to_next = 0, 0
        else:
            minutes_to_next, seconds_to_next = divmod(int(time_to_next), 60)
        entry = LIBRARY.get(next_reminder_type, {})
        status = {
            "running": True,
            "next_reminder": next_reminder_type,
            "next_title": entry.get("title"),
            "next_icon": entry.get("symbolic_icon"),
            "time_to_next": f"{minutes_to_next:02d}:{seconds_to_next:02d}",
            "total_interval": f"{interval_minutes:02d}",
        }
        update_status(status)

    # First run now, so STATUS names the next reminder right after start or reload.
    scheduler.add_job(check_and_trigger_reminders, IntervalTrigger(seconds=1), next_run_time=datetime.now())
    if listening_changed and trigger_fields():
        report_snapshot(build_snapshot())  # tell the receiver the new URL now
