"""Frozen screens: a wall screen that keeps reporting the graphics fault that freezes it.

Pure functions over plain dicts and epoch seconds. The input is the newest
**signed** render sample the hub holds for the wall screen an enrollment is
bound to (``bdh_sdk.displays.status()["screens"]``, serialized by
:func:`serialize`). Nothing else (heartbeats, IPs, page beacons) can arm or
trigger a reboot.

A sample *counts* when the hub marked it eligible (it echoed a recent hub
nonce), it is at most :data:`FRESH_S` old, the screen was on and the kiosk in
front, the kiosk's log read worked (``log_ok``), and it carried new fault lines. Two counting samples (different
boot/seq) observed at least :data:`ARM_GAP_S` apart within :data:`WINDOW_S`
arm the screen; a newer counting sample after that asks for a reboot. Off,
hidden, stale, unknown or missing samples are never healthy: they only make
the screen ineligible.
"""
FRESH_S = 90
ARM_GAP_S = 60
WINDOW_S = 15 * 60
STALL_S = 30  # main_stall_s at or above this on a showing screen: "Not responding" (display only)
REBOOT_OBSERVE_S = 240  # after a (would-be) reboot, wait this long before arming again
CAP = 3  # frozen reboots per screen per rolling 24 h
DAY_S = 24 * 3600

COUNT, HEALTHY, OFF, UNKNOWN, NONE = "count", "healthy", "off", "unknown", "none"

# Decision codes (stored in Decision.evidence["code"] and the frozen state).
ARMED = "armed_frozen"
WOULD_REBOOT = "would_reboot_frozen"
REBOOTING = "rebooting_frozen"
GAVE_UP = "gave_up_frozen"
SCREEN_OFF = "screen_off_wait"
IDENTITY = "identity_mismatch"
NO_REBOOT = "no_reboot_action"
DISARMED = "disarmed"
FAILED = "reboot_failed"
RECOVERED = "recovered"
CODES = (ARMED, WOULD_REBOOT, REBOOTING, GAVE_UP, SCREEN_OFF, IDENTITY, NO_REBOOT, DISARMED, FAILED,
         RECOVERED)

# What this release may do with a frozen screen: "b1" only records (hard dry run);
# "off" is b2 with "Reboot frozen screens" off; "live" is b2 with it on.
B1, SETTING_OFF, LIVE = "b1", "off", "live"
STAGE = B1

SETTING_NAME = "\u201cReboot frozen screens\u201d"

DECISION_WORDS = {
    ARMED: "Frozen: checking it again",
    WOULD_REBOOT: {B1: "Would reboot (dry run)",
                   SETTING_OFF: f"Not rebooted: {SETTING_NAME} is off"},
    REBOOTING: "Rebooted (frozen)",
    GAVE_UP: "Keeps freezing: reboots paused",
    SCREEN_OFF: "Screen off: will check when it wakes",
    IDENTITY: "Not rebooted: UniFi Connect lists a different device. Unenroll the screen and enroll it again.",
    NO_REBOOT: "Not rebooted: UniFi Connect can't reboot this screen",
    DISARMED: "Fault stopped: no reboot needed",
    FAILED: "Reboot failed: {why}",
    RECOVERED: "Back to normal",
}

# Plain reasons for a failed reboot (or Connect lookup), by UnifiError kind.
FAIL_WHY = {
    "unreachable": "UniFi Connect didn't answer",
    "auth": "UniFi Connect refused the login",
    "pin": "UniFi Connect's certificate changed",
    "not_found": "UniFi Connect can't find the screen",
    "rate_limited": "UniFi Connect asked us to wait",
    "config": "UniFi Connect isn't set up for this screen",
}
FAIL_OTHER = "UniFi Connect returned an error"


def words(code, stage=None, kind=""):
    """The plain wording of a decision code for the Last decision column."""
    stage = stage or STAGE
    w = DECISION_WORDS[code]
    if isinstance(w, dict):
        return w[SETTING_OFF] if stage == SETTING_OFF else w[B1]
    if code == FAILED:
        return w.format(why=FAIL_WHY.get(kind, FAIL_OTHER))
    return w


FIX_NOW = ("To fix it now, reboot it from the UniFi Connect console, "
           "or unplug its cable and plug it back in.")


def frozen_alert(name, stage=None):
    """``(title, message)`` when a frozen screen is (or would be) rebooted."""
    stage = stage or STAGE
    title = f"{name} is frozen"
    if stage == LIVE:
        return title, "Rebooting it now. It's usually back in about a minute."
    if stage == SETTING_OFF:
        return title, f"It wasn't rebooted because {SETTING_NAME} is off in Screens settings."
    return title, "It would be rebooted now, but this test version only records what it would do."


def _times(n):
    return "1 time" if n == 1 else f"{n} times"


def gave_up_alert(name, n, stage=None):
    """``(title, message)`` when the cap is reached. ``n`` is the real count in 24 h."""
    stage = stage or STAGE
    title = f"{name} keeps freezing"
    if stage == LIVE:
        return title, (f"It was rebooted {_times(n)} in the last 24 hours and froze again, so automatic "
                       "reboots are paused for this screen until a day has passed since the first of them. "
                       + FIX_NOW)
    why = (f"It wasn't rebooted, because {SETTING_NAME} is off in Screens settings." if stage == SETTING_OFF
           else "It wasn't rebooted, because this test version only records what it would do.")
    return title, f"It froze {_times(n)} in the last 24 hours. {why} {FIX_NOW}"


# ---- samples -----------------------------------------------------------------------

def _ts(value):
    try:
        return value.timestamp()
    except AttributeError:
        return value if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def serialize(screens):
    """``{wallscreen id: {"name", "render"}}`` from ``displays.status()["screens"]``; ``render`` is
    ``None`` or ``{"observed_at", "received_at", "eligible", "data"}`` with epoch seconds."""
    out = {}
    for s in screens or ():
        if not isinstance(s, dict) or not isinstance(s.get("id"), str) or not s["id"]:
            continue
        r, render = s.get("render"), None
        if isinstance(r, dict) and isinstance(r.get("data"), dict):
            obs, rec = _ts(r.get("observed_at")), _ts(r.get("received_at"))
            if obs is not None and rec is not None:
                render = {"observed_at": obs, "received_at": rec, "eligible": r.get("eligible") is True,
                          "data": dict(r["data"])}
        out[s["id"]] = {"name": s.get("name") if isinstance(s.get("name"), str) else "", "render": render}
    return out


def _int(v):
    return v if isinstance(v, int) and not isinstance(v, bool) else None


def _showing(render, now):
    """OFF, UNKNOWN or "" (fresh, eligible, on and in front) for a sample, NONE without one."""
    if not isinstance(render, dict) or not isinstance(render.get("data"), dict):
        return NONE
    d = render["data"]
    obs = render.get("observed_at")
    if (render.get("eligible") is not True or not isinstance(obs, (int, float)) or isinstance(obs, bool)
            or now - obs > FRESH_S):
        return UNKNOWN
    on, vis = d.get("screen_on"), d.get("visible")
    if on is False or vis is False:
        return OFF
    if on is not True or vis is not True:
        return UNKNOWN
    return ""


def classify(render, now):
    """COUNT, HEALTHY, OFF, UNKNOWN (stale, not eligible, a null flag, an unreadable log) or NONE.

    ``fault_lines`` is log-based evidence: it only counts, either way, when the kiosk says its log
    read worked (``log_ok`` true). A blind log is UNKNOWN: never a fault, never "no faults".
    """
    shown = _showing(render, now)
    if shown:
        return shown
    d = render["data"]
    if d.get("log_ok") is not True:
        return UNKNOWN
    faults = _int(d.get("fault_lines"))
    if faults is None:
        return UNKNOWN
    return COUNT if faults > 0 else HEALTHY


def sample_key(render):
    d = render["data"]
    return [str(d.get("boot_id") or ""), _int(d.get("seq")) or 0, float(render["observed_at"])]


def new_state():
    return {"seen": [], "armed": None, "since": None, "hold_until": None, "gave_up_until": None,
            "acted": False, "code": ""}


def step(state, render, now):
    """One loop for one bound screen. Returns ``(state, code or "", act)``.

    ``act`` True asks the executor for a reboot (it still re-checks everything).
    """
    st = dict(new_state(), **(state or {}))
    st["seen"] = [s for s in st["seen"] if now - s[2] <= WINDOW_S]
    kind = classify(render, now)
    code = ""
    armed = st["armed"]
    if armed and now - armed[2] > WINDOW_S:
        # No newer counting sample within 15 min of arming: stand down.
        st.update(armed=None, seen=[])
        armed = None
        code = DISARMED
    if not armed and not st["seen"]:
        st["since"] = None
    if st["gave_up_until"] and now >= st["gave_up_until"]:
        st["gave_up_until"] = None
    holding = bool(st["hold_until"] and now < st["hold_until"])

    if kind == COUNT and not holding and not st["gave_up_until"]:
        key = sample_key(render)
        if st["since"] is None:
            st["since"] = key[2]
        if not any(s[:2] == key[:2] for s in st["seen"]):
            st["seen"].append(key)
        if armed:
            if key[:2] != armed[:2] and key[2] > armed[2]:
                return _code(st, code), code, True
            return _code(st, code), code, False
        first = min(st["seen"], key=lambda s: s[2])
        if key[2] - first[2] >= ARM_GAP_S:
            st["armed"] = key
            return _code(st, ARMED), ARMED, False
        return _code(st, code), code, False

    if (kind == HEALTHY and st["acted"] and not holding and not st["seen"] and not st["armed"]
            and not st["gave_up_until"]):
        fresh = new_state()
        fresh["code"] = RECOVERED
        return fresh, RECOVERED, False

    if kind == OFF and (st["armed"] or st["seen"]) and st["code"] != SCREEN_OFF:
        return _code(st, SCREEN_OFF), SCREEN_OFF, False
    return _code(st, code), code, False


def _code(st, code):
    if code:
        st["code"] = code
    return st


def after(state, code, now, *, dispatched=False, gave_up_until=None):
    """Apply the executor's outcome. ``code`` is its decision code (or "" for a silent veto)."""
    st = dict(new_state(), **(state or {}))
    if dispatched:
        st.update(seen=[], armed=None, hold_until=now + REBOOT_OBSERVE_S, acted=True)
    elif code == GAVE_UP:
        st.update(seen=[], armed=None, gave_up_until=gave_up_until or now + DAY_S)
    elif code in (IDENTITY, NO_REBOOT, FAILED):
        st.update(hold_until=now + REBOOT_OBSERVE_S)  # don't retry every loop
    elif code in (DISARMED, SCREEN_OFF):
        st.update(armed=None)
    return _code(st, code)


def picture(render, state, now, bound=True, dispatching=False):
    """``(word, kind, detail_ts, detail_label)`` for the Screens page Picture column.

    kind: "frozen" / "stall" / "fault" (amber), "off", "unknown", "none", "ok".
    Priority: Frozen > Not responding > Faults seen > Screen off > Unknown > Not reported >
    No faults. "No faults" only ever means a HEALTHY sample (fresh, showing, readable log, zero
    fault lines); a counting sample on a screen that isn't armed yet is "Faults seen".
    """
    st = dict(new_state(), **(state or {}))
    kind = classify(render, now) if bound else NONE
    if bound and (st["armed"] or dispatching):
        return "Frozen", "frozen", st["since"] or (render or {}).get("observed_at"), "Since"
    if bound and not _showing(render, now):
        # Not responding comes from the stall watchdog, not the log: shown even when log_ok is false.
        stall = _int(render["data"].get("main_stall_s"))
        if stall is not None and stall >= STALL_S:
            return "Not responding", "stall", render["observed_at"] - stall, "Since"
    if kind == COUNT:
        return "Faults seen", "fault", st["since"] or render["observed_at"], "Since"
    if kind == OFF:
        return "Screen off", "off", render["received_at"], "Checked"
    if kind == UNKNOWN:
        return "Unknown", "unknown", render["received_at"], "Last report"
    if kind == NONE:
        return "Not reported", "none", None, ""
    if kind == HEALTHY:
        return "No faults", "ok", render["received_at"], "Checked"
    return "Unknown", "unknown", (render or {}).get("received_at"), "Last report"  # unreachable: every kind above
