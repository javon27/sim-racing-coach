"""GET /health and GET /status: the live track/car/session strip (#113)."""
from __future__ import annotations

from ..car_lookup import resolve_car
from .core import export


def register(app, deps) -> None:
    _has_canonical = deps._has_canonical
    _live_map_key = deps._live_map_key
    _ensure_rest = deps._ensure_rest
    _live_session_id = deps._live_session_id
    _latest_is_live = deps._latest_is_live
    _read_live_base = deps._read_live_base

    @app.get("/health")
    def health():
        return {"status": "ok"}

    def _status_view() -> dict:
        # Live track/car from shared memory FIRST, so a track/car change is detected
        # right away. The latest captured lap adds rich context (on_track + session/
        # lap ids) but ONLY while it still matches the live session; once the driver
        # moves to another track/car it's stale, so drop it (else we'd report the old
        # track and, worse, map the new track under the old slug).
        try:
            from ..lmu.smm import plugin_present, read_live_status
            live = read_live_status()  # {track, car, state} | None
            smm_found = True if live is not None else plugin_present()
        except Exception:
            live, smm_found = None, None  # unknown, never "plugin missing" on a read bug
        live_tc = (live["track"], live["car"]) if live else None
        latest = app.state.latest
        base = _read_live_base() if live else None  # one SMM read for both uses below
        matches_live = latest is not None and _latest_is_live(latest["record"], live_tc, base)
        session_id = lap_id = None
        if matches_live:
            record = latest["record"]
            track, car = record.track, record.car
            # #165: the live instance, not a stale latest lap's (sidecar left up > 6 h).
            session_id = (_live_session_id(base) if base else None) or record.session_id
            lap_id = latest["lap_id"]
        elif live:
            track, car = live["track"], live["car"]
            # The live track/car doesn't match the latest stored lap (a track
            # change): report the id the first lap on the new track will be
            # stamped with, so the strip and chat pin move right away instead
            # of waiting on that lap (#127). lap_id stays None -- no lap yet.
            session_id = _live_session_id(base)
        else:
            # No live session and nothing captured this process: the app starts blank
            # (driver, 2026-10-31) -- the last stored session's laps and map no longer
            # open on launch; the Sessions screen picks one. (#137 had fallen back to
            # the newest stored lap "so the strip isn't blank"; the coach keeps its
            # own newest-lap context fallback, coach_ws.)
            track, car = None, None
        # `activity` is the live driving state (track/pits/garage), detected from
        # scoring immediately — not gated on a captured lap. on_track mirrors it.
        activity = live["state"] if live else None
        return {
            "track": track, "car": car,
            "car_model": resolve_car(car) if car else None,
            "on_track": activity == "track",
            "activity": activity,
            "has_map": _has_canonical(*_live_map_key(track, car)),
            "lmu_connected": _ensure_rest() is not None,
            # the rF2 shared-memory plugin's buffers exist; False with lmu_connected
            # True = plugin missing, not "in menus"; None = can't tell
            "smm_found": smm_found,
            "session_id": session_id,
            "lap_id": lap_id,
        }

    @app.get("/status")
    def status():
        return _status_view()

    export(deps, _status_view, status)
