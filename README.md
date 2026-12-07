# UniFi Screens watchdog (BlackDiamondHub app)

An optional BlackDiamondHub store app that watches the UniFi Connect kiosk
screens showing the hub. When a screen stops checking in, it works out why and
recovers it. It replaces the old AppDaemon watchdog. The design is in the hub
repo: `docs/unifi-screens-watchdog-design.md`.

> **Status: 0.2.0b1, dry run only.** This version discovers screens, lets you
> enroll them, runs the full decision engine and watches for frozen screens
> (below). It only **records** what it would do ("would restore kiosk", "would
> reboot", "would PoE power-cycle", "would reboot (frozen)"), with the evidence.
> It never sends a Connect action or a PoE power-cycle. Live actions are
> hard-disabled (`executor.LIVE_ACTIONS_ALLOWED = False`,
> `executor.LIVE_RENDER_REBOOT = False`); one function, `executor.live_allowed`,
> gates both the executor and the Connect client.
>
> Until a version with live frozen-screen reboots is installed, Mercer Island
> keeps its AppDaemon `unifi_screen_watchdog`, which PoE-cycles a screen whose
> hub heartbeat is more than 5 minutes stale. Sun Peaks has no automatic recovery.

## What it does

Every 30 s the worker looks at:

- **H (heartbeat):** has the screen's current IP checked in with the hub in the
  last 5 minutes? It reads this from the hub broker (`displays.status`, permission
  `displays.read`). It never uses the open `/display/api/heartbeats/` endpoint.
- **L (link):** does UniFi Network see the screen as a client, and is its switch
  port up?
- **Connect:** does the device show up in UniFi Connect? This is optional.

A screen that is quiet while its link is up gets a 120 s grace period. Then it
climbs a ladder:

1. Restore the kiosk (needs Connect). Then watch for 120 s.
2. Reboot through Connect. Then watch for 240 s.
3. Power-cycle its PoE switch port. Then watch for 240 s.

After 3 PoE cycles without recovery it gives up and raises an incident. The
escalation resets after 10 minutes of continuous health.

Safety rules:

- **Unknown never acts.** If the broker or the Network console is down, nothing
  happens. After any outage there are 5 minutes of observation first.
- **Circuit breaker.** With two or more enrolled screens, if two or more go
  quiet together while the network still sees them, the hub is the likely
  problem. It raises an alert and touches nothing. With a single enrolled
  screen there is no breaker; hub-wide failures are still covered because H is
  Unknown while the broker is unreachable or the hub has just started, plus the
  caps below.
- **One recovery at a time.** At most one action per screen per observe window,
  and at most 6 PoE cycles per screen per day.
- **PoE interlock.** The approved switch and port must match. The port must be
  PoE-capable and not an uplink. The screen must be the only client on it.
- **Topology changes hold recovery.** If a screen moves to another switch or
  port, recovery stops until an admin re-approves it.
- **Pause.** You can pause for 1 h, for 4 h, or until resumed.

### Frozen screens

A screen can freeze with its page still running: the hub keeps getting
heartbeats while the picture is stuck (the Adreno GPU driver fault seen on
Mercer Island, 2026-12-06). The heartbeat ladder can't see that. BDH Display
1.19 and later send the hub a **signed** render sample every 30 s; the hub keeps
the newest one per wall screen and passes it to this app through
`displays.status()["screens"]` (bdh-sdk 0.65 or later on the hub; an older hub
sends none and this part stays idle).

- **Link each enrolled screen to its hub wall screen** on the Screens page.
  Nothing is joined by IP. One wall screen can be linked to only one enrolled
  screen. Changing the link starts from scratch.
- A sample **counts** when the hub marked it eligible, it is at most 90 s old,
  the screen is on and the kiosk is in front, the kiosk could read its log
  (`log_ok`), and it reported new GPU fault lines. A screen whose log can't be
  read is *Unknown*: never frozen, never "No faults".
- Two counting samples at least 60 s apart within 15 minutes **arm** the screen.
  A newer counting sample then asks the executor for a Connect reboot.
- The executor reserves the action first, then checks the cap (3 per screen per
  24 h, counted by MAC or Connect id so it survives restarts and enrolling
  again; dry runs have their own cap), pause, the link, the Connect identity
  (the enrolled id must be the enrolled MAC) and that Connect offers `reboot`.
  It then reads the newest sample again: anything that no longer counts
  (off, hidden, stale, unknown, a blind log, or no faults) cancels it, and a
  cancelled action isn't counted.
- After a (would-be) reboot it waits 240 s before arming again. After the cap it
  stops and raises "<screen> keeps freezing" until a day has passed since the
  first of them.
- The **Picture** column shows Frozen, Not responding (the kiosk's main thread
  stalled for 30 s or more), Screen off, Unknown, Not reported or No faults.

The kiosk's own **Restart frozen screens** hub setting (off by default) is
separate: it lets a screen kill its own app when its main thread stalls. A wall
screen that can't reach the hub keeps its last setting for up to 2 minutes.

**No on-screen UI, by design.** The app has no tiles, cards, shortcuts or
homepage items. Everything lives on its settings page (**Settings → UniFi Screens
→ Screens**, staff only). Incidents can also go to your phone through a Home
Assistant notify service.

## Setup

1. Install the app from the hub's store. It runs in its own container. It needs
   the broker's `displays.status` operation (bdh-sdk ≥ 0.43 on the hub).
2. **UniFi Network:** in the gateway's UniFi OS, go to *Settings → Control Plane →
   Integrations* and create an API key.
   - The key has **full admin rights on that console**. Treat it like a password.
   - Set `network_url` (for example `https://192.168.1.1`), `network_api_key`,
     and `network_site` if yours isn't `default`.
3. **UniFi Connect (optional):** set `connect_url` (the console running Connect,
   for example `https://192.168.1.26`), `connect_username` and `connect_password`.
   - Use a dedicated local account.
   - Without Connect, only the PoE step is possible.
4. Optional: set `notify_service`, for example `notify.mobile_app_pixel`. Use
   **Send test** on the settings page to check it.
5. Turn `enabled` on.
6. Open the Screens page and trust each console's certificate (see below).
7. Enroll the discovered screens. Discovery joins hub heartbeats to Network
   clients, then to Connect devices. Enrolling approves the switch and port the
   screen is on now.

### Certificate trust (TOFU)

UniFi consoles use self-signed certificates, so the app pins them on first use:

- The first time it connects, it records the certificate's SHA-256 fingerprint
  as *pending*. Nothing else is sent.
- **Compare the fingerprint shown on the settings page with the one on the
  console before you click Trust.** If you trust the wrong one, a device in the
  middle could collect the API key or password.
- After that, every connection checks the fingerprint before any credentials
  are sent. If it changes, the app raises an incident and sends nothing. It
  only re-pins when an admin clicks **Re-pin**.

## Development

Tests run inside a hub checkout the way the reusable CI does:

```
python manage.py test unifi_screens --exclude-tag=selenium
```

## License

MIT
