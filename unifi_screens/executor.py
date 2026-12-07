"""The single, serialized executor for (would-be) destructive recovery actions.

Contract (design §9): reserve an :class:`~.models.Action` row first, then
re-check pause, enrollment, caps/budget and the PoE interlock, then dispatch.
In 0.1.0b1 dispatch only records a dry-run decision: ``LIVE_ACTIONS_ALLOWED``
is False and the executor refuses any live dispatch while it is.
"""
import threading
import time
from dataclasses import dataclass, field
from datetime import timedelta

from . import engine, interlock
from .models import Action, Enrollment, Pause

LIVE_ACTIONS_ALLOWED = False
# Frozen-screen reboots (cause render_fault, step REBOOT). 0.2.0b1 is a hard dry run: False.
LIVE_RENDER_REBOOT = False


# The only commands each step may send to a console. A client asked for anything else refuses.
STEP_COMMANDS = {
    engine.RESTORE: ("switch", "launch_app"),
    engine.REBOOT: ("reboot",),
    engine.POE: ("power-cycle",),
}


def live_allowed(step, cause, command=None):
    """The one live gate: every dispatch path here and every destructive call in :mod:`.unifi`.

    Ladder steps (restore, reboot, PoE) stay dry run in every version. A frozen-screen reboot is
    live only when this version allows it (:data:`LIVE_RENDER_REBOOT`) and the step is a reboot.
    ``command``, when given, is the console command about to be sent: it must be one
    :data:`STEP_COMMANDS` lists for ``step``.
    """
    if command is not None and command not in STEP_COMMANDS.get(step, ()):
        return False
    if cause == Action.RENDER_FAULT:
        return bool(LIVE_RENDER_REBOOT) and step == engine.REBOOT
    if cause == Action.LADDER:
        return bool(LIVE_ACTIONS_ALLOWED)
    return False

MAX_POE_PER_DAY = 6
DAY = timedelta(hours=24)
# Statuses that used up the observe window / budget.
COUNTED = (Action.DRY_RUN, Action.DONE, Action.DISPATCHING, Action.POSSIBLY_EXECUTED)

_lock = threading.RLock()


@dataclass
class Outcome:
    status: str
    reason: str = ""
    action_id: int = None
    evidence: dict = field(default_factory=dict)
    # Frozen reboots: the frozen.py decision code ("" for a silent veto), the plain failure kind,
    # and how many frozen reboots this screen has used in 24 h (for the gave-up text).
    code: str = ""
    kind: str = ""
    used: int = 0
    gave_up_until: object = None

    @property
    def dispatched(self):
        return self.status in COUNTED


def _finish(action, status, reason, now, **evidence):
    action.status = status
    action.reason = reason[:300]
    action.updated_at = now
    if evidence:
        action.evidence = {**action.evidence, **evidence}
    action.save(update_fields=["status", "reason", "updated_at", "evidence"])
    return Outcome(status, reason, action.pk, action.evidence)


def pause_state(now):
    """``(active, until)``; an expired timed pause switches itself off."""
    p = Pause.objects.filter(pk=1).first()
    if p is None or not p.active:
        return False, None
    if p.until is not None and p.until <= now:
        p.active = False
        p.save(update_fields=["active"])
        return False, None
    return True, p.until


def pause(now, seconds=None):
    """Pause recovery (``seconds`` None: until resumed).

    Returns once queued reservations are cancelled; the count is of actions
    that were already dispatched (and so can't be taken back).
    """
    with _lock:
        Action.objects.filter(status=Action.RESERVED).update(
            status=Action.CANCELLED, reason="paused", updated_at=now)
        Pause.objects.update_or_create(pk=1, defaults={
            "active": True, "since": now,
            "until": now + timedelta(seconds=seconds) if seconds else None})
        return Action.objects.filter(status=Action.DISPATCHING).count()


def resume():
    with _lock:
        Pause.objects.update_or_create(pk=1, defaults={"active": False, "until": None})


def recover_after_restart(now):
    """Settle actions a previous process left half-done. Never retried blindly."""
    with _lock:
        abandoned = Action.objects.filter(status=Action.RESERVED).update(
            status=Action.ABANDONED, reason="restarted before dispatch", updated_at=now)
        unsure = Action.objects.filter(status=Action.DISPATCHING).update(
            status=Action.POSSIBLY_EXECUTED, reason="restarted during dispatch", updated_at=now)
    return abandoned, unsure


def poe_used(mac, mode, now):
    return Action.objects.filter(mac=mac, mode=mode, step=engine.POE, status__in=COUNTED,
                                 created_at__gt=now - DAY).count()


def _in_window(enr, mode, now, exclude):
    for act in (Action.objects.filter(enrollment=enr, mode=mode, status__in=COUNTED)
                .exclude(pk=exclude).order_by("-created_at")[:5]):
        if act.created_at + timedelta(seconds=engine.OBSERVE_S.get(act.step, 240)) > now:
            return act
    return None


def _recheck(action, enrollment_id, step, now, network, connect):
    """Why the reserved action must not go ahead, or "" (fills interlock evidence)."""
    if pause_state(now)[0]:
        return Action.CANCELLED, "paused"
    action.refresh_from_db(fields=["status"])
    if action.status != Action.RESERVED:
        return Action.CANCELLED, "cancelled while queued"
    enr = Enrollment.objects.filter(pk=enrollment_id).first()
    if enr is None:
        return Action.CANCELLED, "no longer enrolled"
    if enr.topology_hold:
        return Action.CANCELLED, "topology changed: needs re-approval"
    earlier = _in_window(enr, action.mode, now, action.pk)
    if earlier is not None:
        return Action.REFUSED, f"cap: action #{earlier.pk} is still in its observe window"
    if step in (engine.RESTORE, engine.REBOOT):
        if connect is None or not enr.connect_id:
            return Action.REFUSED, "Connect not configured for this screen"
        return None, ""
    used = poe_used(enr.mac, action.mode, now)
    action.evidence["poe_used_24h"] = used
    if used >= MAX_POE_PER_DAY:
        return Action.REFUSED, f"budget: {used} PoE cycles in 24 h"
    if network is None:
        return Action.REFUSED, "interlock: Network console unavailable"
    try:
        clients, devices = network.clients(), network.devices()
    except Exception as exc:  # noqa: BLE001 - any read failure refuses
        return Action.REFUSED, f"interlock: fresh read failed ({exc})"
    ok, why, ev = interlock.check(screen_mac=enr.mac, switch_mac=enr.switch_mac,
                                  switch_port=enr.switch_port, clients=clients,
                                  devices=devices, now=now.timestamp())
    action.evidence["interlock"] = {"ok": ok, "reason": why, **ev}
    if not ok:
        return Action.REFUSED, f"interlock: {why}"
    return None, ""


def execute(enrollment_id, step, *, origin, now, evidence=None, network=None, connect=None,
            live=None, _after_reserve=None):
    """Run one ladder ``step`` for an enrolled screen through the full contract."""
    live = live_allowed(step, Action.LADDER) if live is None else bool(live)
    mode = "live" if live else "dry_run"
    with _lock:
        enr = Enrollment.objects.filter(pk=enrollment_id).first()
        if enr is None:
            return Outcome(Action.REFUSED, "not enrolled")
        action = Action.objects.create(
            enrollment=enr, mac=enr.mac, step=step, origin=origin, mode=mode,
            status=Action.RESERVED, evidence=dict(evidence or {}), created_at=now, updated_at=now)
        if _after_reserve:
            _after_reserve(action)
        status, why = _recheck(action, enrollment_id, step, now, network, connect)
        if status:
            return _finish(action, status, why, now)
        if mode == "dry_run":
            return _finish(action, Action.DRY_RUN, f"would {engine.STEP_NAMES[step]}", now)
        if not live_allowed(step, Action.LADDER):
            return _finish(action, Action.REFUSED, "live actions are disabled in this version", now)
        action.status = Action.DISPATCHING
        action.save(update_fields=["status"])
        return _dispatch_live(action, enr, step, now, network, connect)


def _dispatch_live(action, enr, step, now, network, connect):
    from .unifi import UnifiError

    if not live_allowed(step, Action.LADDER):
        return _finish(action, Action.REFUSED, "live actions are disabled in this version", now)
    try:
        if step == engine.POE:
            network.power_cycle(enr.switch_mac, enr.switch_port)
        else:
            # Restore-kiosk / reboot action ids come from the device's supported
            # actions; the mapping lands with live mode (0.1.0b2).
            raise UnifiError("config", f"{engine.STEP_NAMES[step]} is not mapped yet")
    except UnifiError as exc:
        if exc.kind == "unreachable":
            return _finish(action, Action.POSSIBLY_EXECUTED, f"timeout: {exc}", now)
        return _finish(action, Action.FAILED, str(exc), now)
    return _finish(action, Action.DONE, f"did {engine.STEP_NAMES[step]}", now)


# ---- frozen screens (cause render_fault) -------------------------------------------

def frozen_used(mac, connect_id, mode, now, exclude=None):
    """``(count, oldest created_at)`` of frozen reboots in the last 24 h for this screen.

    Keyed by the screen MAC or its Connect id, not the enrollment, so the cap survives a restart,
    unenrolling and enrolling again. Dry-run rows count toward a separate dry-run cap (``mode``).
    """
    from django.db.models import Q

    who = Q(mac=mac)
    if connect_id:
        who |= Q(connect_id=connect_id)
    rows = (Action.objects.filter(who, cause=Action.RENDER_FAULT, mode=mode, status__in=COUNTED,
                                  created_at__gt=now - DAY)
            .exclude(pk=exclude).order_by("created_at").values_list("created_at", flat=True))
    rows = list(rows)
    return len(rows), (rows[0] if rows else None)


def _frozen_finish(action, status, reason, now, code, kind="", used=0, gave_up_until=None, **ev):
    out = _finish(action, status, reason, now, **ev)
    out.code, out.kind, out.used, out.gave_up_until = code, kind, used, gave_up_until
    return out


def _bound(enrollment_id, wallscreen_id, connect_id):
    """The enrollment if it is still linked to ``wallscreen_id`` with Connect id ``connect_id``."""
    enr = Enrollment.objects.filter(pk=enrollment_id).first()
    if enr is None or not enr.wallscreen_id:
        return None, "no longer linked to a wall screen"
    if enr.wallscreen_id != wallscreen_id or (enr.connect_id or "") != connect_id:
        return None, "relinked while queued"
    return enr, ""


def execute_frozen(enrollment_id, *, now, evidence=None, connect=None, connect_devs=None, reread=None,
                   wallscreen_id=None, connect_id=None, clock=time.time, _after_reserve=None):
    """Reboot (or, in this version, record a dry run of rebooting) a frozen screen.

    Order: reserve an :class:`Action` before any I/O; cap (3 per 24 h per screen); pause and
    enrollment; the Connect identity must match the enrollment and offer ``reboot``; re-read the
    newest signed sample for the bound wall screen (anything but a sample that still counts
    vetoes, and the reservation is cancelled, not counted); then dispatch only if
    :func:`live_allowed`. ``reread(wallscreen_id)`` returns that sample (``frozen.serialize``
    form) or None.

    Binding: the reservation is for one wall screen and one Connect id (``wallscreen_id`` /
    ``connect_id``, the link the caller's decision was made on; default the enrollment's now).
    Both are checked after reserving and again after the re-read, right before dispatch: a relink
    or a new Connect id cancels. Freshness is measured with ``clock()`` at the re-read and again
    at dispatch, never with the tick's ``now``.
    """
    from . import frozen
    from .interlock import norm_mac
    from .unifi import UnifiError, connect_action_id, connect_mac

    live = live_allowed(engine.REBOOT, Action.RENDER_FAULT)
    mode = "live" if live else "dry_run"
    with _lock:
        enr = Enrollment.objects.filter(pk=enrollment_id).first()
        if enr is None:
            return Outcome(Action.REFUSED, "not enrolled")
        bound_ws = enr.wallscreen_id if wallscreen_id is None else wallscreen_id
        bound_cid = (enr.connect_id or "") if connect_id is None else connect_id
        action = Action.objects.create(
            enrollment=enr, mac=enr.mac, connect_id=bound_cid, step=engine.REBOOT,
            cause=Action.RENDER_FAULT, origin="auto", mode=mode, status=Action.RESERVED,
            evidence={"wallscreen_id": bound_ws, **(evidence or {})},
            created_at=now, updated_at=now)
        if _after_reserve:
            _after_reserve(action)

        used, first = frozen_used(enr.mac, enr.connect_id, mode, now, exclude=action.pk)
        if used >= frozen.CAP:
            return _frozen_finish(action, Action.REFUSED, f"cap: {used} frozen reboots in 24 h", now,
                                  frozen.GAVE_UP, used=used, gave_up_until=first + DAY, used_24h=used)
        if pause_state(now)[0]:
            return _frozen_finish(action, Action.CANCELLED, "paused", now, "")
        action.refresh_from_db(fields=["status"])
        if action.status != Action.RESERVED:
            return _frozen_finish(action, Action.CANCELLED, "cancelled while queued", now, "")
        enr, why = _bound(enrollment_id, bound_ws, bound_cid)
        if enr is None:
            return _frozen_finish(action, Action.CANCELLED, why, now, "")
        if enr.topology_hold:
            return _frozen_finish(action, Action.CANCELLED, "topology changed: needs re-approval", now, "")
        earlier = _in_window(enr, mode, now, action.pk)
        if earlier is not None:
            return _frozen_finish(action, Action.CANCELLED,
                                  f"action #{earlier.pk} is still in its observe window", now, "")

        # Connect identity: the device with the enrolled id must be the enrolled MAC.
        if connect is None or connect_devs is None:
            return _frozen_finish(action, Action.FAILED, "Connect unavailable", now, frozen.FAILED,
                                  kind="unreachable")
        if not bound_cid:
            return _frozen_finish(action, Action.FAILED, "no Connect id enrolled", now, frozen.FAILED,
                                  kind="config")
        mac = norm_mac(enr.mac)
        by_id = next((d for d in connect_devs if str(d.get("id")) == bound_cid), None)
        by_mac = next((d for d in connect_devs if connect_mac(d) == mac), None)
        if by_id is None and by_mac is None:
            return _frozen_finish(action, Action.FAILED, "screen not in Connect", now, frozen.FAILED,
                                  kind="not_found")
        if by_id is None or by_mac is None or by_id is not by_mac:
            return _frozen_finish(action, Action.REFUSED, "Connect id and MAC disagree", now, frozen.IDENTITY,
                                  connect={"id_found": by_id is not None, "mac_found": by_mac is not None})
        reboot_id = connect_action_id(by_id, "reboot")
        if not reboot_id:
            return _frozen_finish(action, Action.REFUSED, "Connect lists no reboot action", now,
                                  frozen.NO_REBOOT)

        # Re-read: only a sample that still counts (fresh, on, in front, readable log, faults) lets it
        # through. Off, hidden, unknown, stale, missing, or a newer one with no faults vetoes.
        latest = reread(bound_ws) if reread else None
        kind = frozen.classify(latest, clock())
        action.evidence["reread"] = kind
        if kind != frozen.COUNT:
            return _frozen_finish(action, Action.CANCELLED, f"veto: newest sample is {kind}", now,
                                  frozen.SCREEN_OFF if kind == frozen.OFF else "")

        # Final checks, right before dispatch: the same link and Connect id as reserved, still
        # queued, not paused, and the sample still fresh by the clock now (the re-read can be slow).
        enr, why = _bound(enrollment_id, bound_ws, bound_cid)
        if enr is None:
            return _frozen_finish(action, Action.CANCELLED, why, now, "")
        action.refresh_from_db(fields=["status"])
        if action.status != Action.RESERVED or pause_state(now)[0]:
            return _frozen_finish(action, Action.CANCELLED, "cancelled while queued", now, "")
        if frozen.classify(latest, clock()) != frozen.COUNT:
            action.evidence["expired_at_dispatch"] = True
            return _frozen_finish(action, Action.CANCELLED, "veto: sample expired before dispatch", now, "")

        if mode == "dry_run":
            return _frozen_finish(action, Action.DRY_RUN, "would reboot (frozen)", now, frozen.WOULD_REBOOT,
                                  used=used + 1)
        if not live_allowed(engine.REBOOT, Action.RENDER_FAULT):
            return _frozen_finish(action, Action.REFUSED, "live actions are disabled in this version", now,
                                  frozen.WOULD_REBOOT)
        action.status = Action.DISPATCHING
        action.save(update_fields=["status"])
        try:
            connect.action(bound_cid, reboot_id, "reboot", step=engine.REBOOT,
                           cause=Action.RENDER_FAULT)
        except UnifiError as exc:
            if exc.kind == "unreachable":
                return _frozen_finish(action, Action.POSSIBLY_EXECUTED, f"timeout: {exc}", now,
                                      frozen.FAILED, kind=exc.kind, used=used + 1)
            return _frozen_finish(action, Action.FAILED, str(exc), now, frozen.FAILED, kind=exc.kind)
        return _frozen_finish(action, Action.DONE, "rebooted (frozen)", now, frozen.REBOOTING, used=used + 1)