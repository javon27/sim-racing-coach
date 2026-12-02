"""Reads LMU's live telemetry/scoring shared memory (Iron Wolf
rF2SharedMemoryMapPlugin buffers) and exposes it as a TelemetrySource.

Struct layout is front-loaded from the on-disk header only -- LMU was not
running while this was written, so none of it has been checked against a
live sim. See rf2structs.py for exactly which parts are verified vs. guessed.
Treat any lap/channel data this module produces as PENDING LIVE VALIDATION
until confirmed at [LUNCH].

ANTI-CHEAT: this module only ever OPENS the sanctioned plugin-published MMFs
read-only (OpenFileMappingW + mmap read access). It must never OpenProcess or
ReadProcessMemory the game -- same footprint as CrewChief/SimHub, which
coexist with LMU anti-cheat.
"""
import ctypes as C
import logging
import math
import mmap
import re
import time
from collections.abc import Iterator
from dataclasses import dataclass, field

import numpy as np

from simcoach.battle import FieldTrace
from simcoach.lmu.live import read_field
from simcoach.lmu.rf2structs import (
    MAX_MAPPED_VEHICLES,
    TelemInfoV01,
    VehicleScoringInfoV01,
    rF2Scoring,
    rF2Telemetry,
)
from simcoach.model_types import LapRecord
from simcoach.race import PARTIAL_START_M, race_sample

# Candidate MMF names, tried in order -- extensible so a future LMU/plugin
# update that renames the interface is a config change here, not a code
# change. Current names are Iron Wolf's rF2SMMP convention (confirmed via
# CrewChief's changelog: as of 4.19.4.0 CrewChief ships renamed *plugin DLLs*
# -- RF2.3.8.SharedMemoryMapPlugin.dll / LMU.3.8.SharedMemoryMapPlugin.dll --
# with a "use legacy shared memory filenames" toggle, implying the MMF names
# themselves may vary by plugin version; the changelog did not name a new MMF
# string, so no name is added here without a confirmed source).
# Native "LMU_Data" is a different layout entirely -- future candidate, needs
# its own struct, not mixed in here.
TELEMETRY_CANDIDATES = ["$rFactor2SMMP_Telemetry$"]
SCORING_CANDIDATES = ["$rFactor2SMMP_Scoring$"]

_kernel32 = C.WinDLL("kernel32", use_last_error=True)
_FILE_MAP_READ = 0x0004

# A backward jump in lap distance larger than this marks a lap boundary (crossing
# start/finish, or a teleport/reset). Smaller dips are off-track/jitter noise.
_LAP_WRAP_M = 500.0

# What separates an out/in/spin lap worth STORING (#77) from a garage return that
# produced nothing to analyse. Both must hold: enough samples, over enough track.
# ponytail: two flat knobs, not a model of the pit lane. A rig session that loses a
# real out-lap (or stores a teleport blip) is what should move them.
_PARTIAL_MIN_SAMPLES = 200
_PARTIAL_MIN_SPAN_M = 200.0

# #181: mFinishStatus turning non-zero this soon into a lap means the lap began at the
# flag (a cool-down), allowing LMU to set it a scoring update or two after the line.
# Not "any time in the lap": LMU rolls the lap over (mLapStartET) a sample BEFORE our
# lap-distance wrap (rig lap 7640), so the flag lap's own last frames may already read
# finished -- a whole-lap check would then call the real last racing lap a cool-down.
_FLAG_GRACE_S = 2.0
# The game clock stepping back by more than this is a new session (livelap._mixed's
# own test, so a buffer that test would refuse is never kept).
_SESSION_CLOCK_BACK_S = 1.0


class _PROCESSENTRY32W(C.Structure):
    _fields_ = [
        ("dwSize", C.c_uint32), ("cntUsage", C.c_uint32), ("th32ProcessID", C.c_uint32),
        ("th32DefaultHeapID", C.c_size_t), ("th32ModuleID", C.c_uint32),
        ("cntThreads", C.c_uint32), ("th32ParentProcessID", C.c_uint32),
        ("pcPriClassBase", C.c_long), ("dwFlags", C.c_uint32), ("szExeFile", C.c_wchar * 260),
    ]


_kernel32.CreateToolhelp32Snapshot.restype = C.c_void_p
_kernel32.Process32FirstW.argtypes = [C.c_void_p, C.POINTER(_PROCESSENTRY32W)]
_kernel32.Process32NextW.argtypes = [C.c_void_p, C.POINTER(_PROCESSENTRY32W)]
_INVALID_HANDLE = C.c_void_p(-1).value
# Same exe the Tauri shell's foreground check matches (voice_input.rs, #112).
_LMU_EXE = "le mans ultimate.exe"
# A 50 Hz reader must not enumerate processes per sample: one snapshot per second.
# ponytail: a flat 1 s TTL; a game that exits is seen as gone at most 1 s late.
_LMU_ALIVE_TTL_S = 1.0
_lmu_alive_cache: tuple[float, bool] = (-_LMU_ALIVE_TTL_S, True)


def _lmu_process_running() -> bool:
    """True if the LMU game process exists. Names only, via a Toolhelp snapshot --
    never OpenProcess on the game (ANTI-CHEAT, module docstring). Fails OPEN: if the
    snapshot itself fails we cannot tell, so keep reading the buffer as before."""
    snap = _kernel32.CreateToolhelp32Snapshot(0x2, 0)  # TH32CS_SNAPPROCESS
    if not snap or snap == _INVALID_HANDLE:
        return True
    try:
        entry = _PROCESSENTRY32W(dwSize=C.sizeof(_PROCESSENTRY32W))
        ok = _kernel32.Process32FirstW(snap, C.byref(entry))
        if not ok:  # the walk itself failed (e.g. a rejected dwSize): can't tell, fail open
            return True
        while ok:
            if entry.szExeFile.lower() == _LMU_EXE:
                return True
            ok = _kernel32.Process32NextW(snap, C.byref(entry))
        return False
    finally:
        _kernel32.CloseHandle(C.c_void_p(snap))


def _lmu_alive() -> bool:
    """_lmu_process_running(), cached for _LMU_ALIVE_TTL_S."""
    global _lmu_alive_cache
    now = time.monotonic()
    stamp, alive = _lmu_alive_cache
    if now - stamp >= _LMU_ALIVE_TTL_S:
        alive = _lmu_process_running()
        _lmu_alive_cache = (now, alive)
    return alive


def open_mmap(name: str, size: int) -> mmap.mmap:
    """Open an EXISTING named shared-memory mapping for read.

    Python's mmap.mmap(-1, size, tagname=name) alone would silently CREATE a
    fresh zero-filled mapping if `name` doesn't exist yet (Windows
    CreateFileMapping semantics) -- that would make "LMU isn't running"
    undetectable instead of raising. OpenFileMappingW only succeeds if the
    mapping already exists, so check with that first.

    A mapping that exists is still DEAD if LMU is gone (#147): it outlives the game
    while any other process holds a handle, frozen on the last frame. The writer's
    process is the exact signal -- a paused game (ESC, replay, monitor) is still a
    running process, so a pause can never read as offline, where a "clock stopped
    advancing" timeout could. Every MMF read routes through here, so this is the
    one guard for all of them.
    """
    if not _lmu_alive():
        raise OSError(f"shared memory mapping '{name}' is stale: LMU is not running")
    handle = _kernel32.OpenFileMappingW(_FILE_MAP_READ, False, name)
    if not handle:
        raise OSError(f"shared memory mapping '{name}' does not exist (is LMU running?)")
    _kernel32.CloseHandle(handle)
    return mmap.mmap(-1, size, tagname=name, access=mmap.ACCESS_READ)


def open_first_available(candidates: list[str], size: int, opener=open_mmap):
    """Try each candidate MMF name in order; return (name, handle) for the
    first that opens. `opener` is injectable for tests. Raises a clear
    RuntimeError listing every name tried if none open -- the signal that
    the shared-memory interface was renamed/reshaped (e.g. an LMU update)."""
    errors = []
    for name in candidates:
        try:
            return name, opener(name, size)
        except OSError as exc:
            errors.append(f"{name}: {exc}")
    raise RuntimeError(
        "no candidate shared-memory mapping opened (tried: " + "; ".join(errors) + ")"
    )


def _struct_from_handle(handle, ctype):
    """Copy sizeof(ctype) bytes from an already-open handle (mmap.mmap or
    equivalent) into a filled instance."""
    buf = handle.read(C.sizeof(ctype))
    inst = ctype()
    C.memmove(C.addressof(inst), buf, C.sizeof(ctype))
    return inst


def read_struct(name: str, ctype):
    """Open `name`, copy sizeof(ctype) bytes, and return a filled instance."""
    mm = open_mmap(name, C.sizeof(ctype))
    try:
        return _struct_from_handle(mm, ctype)
    finally:
        mm.close()


def read_consistent(name: str, ctype, retries: int = 6):
    """read_struct, retried while mVersionUpdateBegin != mVersionUpdateEnd
    (a torn read caught mid-write). Best-effort: returns the last read even
    if it never settles within `retries` attempts."""
    inst = read_struct(name, ctype)
    for _ in range(retries):
        if version_ok(inst):
            return inst
        inst = read_struct(name, ctype)
    return inst


def version_ok(tele) -> bool:
    """Named predicate for the torn-read check: True if the wrapper's
    versioning preamble is settled (not mid-write)."""
    return tele.mVersionUpdateBegin == tele.mVersionUpdateEnd


_THROTTLE_BRAKE_RANGE = (-0.01, 1.01)
_MAX_SANE_SPEED_MS = 200.0


def telemetry_is_sane(tele: rF2Telemetry) -> tuple[bool, list[str]]:
    """Pure sanity check on one telemetry frame -- no MMF access. Catches an
    MMF that opened fine but no longer matches our struct layout (garbage
    offsets read back as physically impossible values), which a successful
    OpenFileMappingW alone would not catch."""
    reasons = []
    n = tele.mNumVehicles
    if not (0 <= n <= MAX_MAPPED_VEHICLES):
        reasons.append(f"mNumVehicles out of range: {n}")
        return False, reasons

    if n > 0:
        v = tele.mVehicles[0]
        lo, hi = _THROTTLE_BRAKE_RANGE
        for field_name, value in (
            ("mUnfilteredThrottle", v.mUnfilteredThrottle),
            ("mUnfilteredBrake", v.mUnfilteredBrake),
            ("mUnfilteredSteering", v.mUnfilteredSteering),
        ):
            if not math.isfinite(value):
                reasons.append(f"{field_name} is not finite: {value}")
        if not (lo <= v.mUnfilteredThrottle <= hi):
            reasons.append(f"mUnfilteredThrottle out of range: {v.mUnfilteredThrottle}")
        if not (lo <= v.mUnfilteredBrake <= hi):
            reasons.append(f"mUnfilteredBrake out of range: {v.mUnfilteredBrake}")
        speed = v.mLocalVel.magnitude()
        if not math.isfinite(speed) or speed >= _MAX_SANE_SPEED_MS:
            reasons.append(f"implausible speed: {speed} m/s")

    return len(reasons) == 0, reasons


@dataclass
class CompatStatus:
    ok: bool
    telemetry_mmf: str | None = None
    scoring_mmf: str | None = None
    issues: list[str] = field(default_factory=list)


def compatibility_check(opener=open_mmap) -> CompatStatus:
    """Health probe, does NOT raise: open the first available telemetry (and
    scoring) MMF, read one frame, run version_ok + telemetry_is_sane. Reports
    drift (renamed/reshaped shared-memory interface) instead of silently
    misreading it."""
    issues: list[str] = []
    telemetry_mmf: str | None = None
    scoring_mmf: str | None = None

    try:
        telemetry_mmf, handle = open_first_available(
            TELEMETRY_CANDIDATES, C.sizeof(rF2Telemetry), opener=opener
        )
    except RuntimeError as exc:
        issues.append(f"telemetry: {exc}")
    else:
        try:
            telem = _struct_from_handle(handle, rF2Telemetry)
        finally:
            handle.close()
        if not version_ok(telem):
            issues.append("telemetry frame is torn (version begin != end)")
        sane, reasons = telemetry_is_sane(telem)
        if not sane:
            issues.append(
                "shared-memory interface changed or not sane -- check MMF "
                "names/struct (compare against CrewChief): " + "; ".join(reasons)
            )

    try:
        scoring_mmf, handle = open_first_available(
            SCORING_CANDIDATES, C.sizeof(rF2Scoring), opener=opener
        )
    except RuntimeError as exc:
        issues.append(f"scoring: {exc}")
    else:
        handle.close()

    return CompatStatus(
        ok=not issues, telemetry_mmf=telemetry_mmf, scoring_mmf=scoring_mmf, issues=issues
    )


def sample_from_telem(telem: TelemInfoV01, lap_dist: float) -> dict[str, float]:
    """Pure channel mapping: TelemInfoV01 + player lap distance -> the flat
    per-sample channel dict LapRecord accumulates. No MMF access -- this is
    what tests/test_lmu_smm.py exercises directly on synthetic structs.

    Sign/unit conventions per rf2structs.py docstring, PENDING LIVE VALIDATION:
      speed [km/h] = |mLocalVel| (m/s, z is longitudinal per the header's
        coordinate note) * 3.6 -- the rest of the pipeline (coach prompt,
        analysis.py, fixtures) is km/h-scale.
      lat_g = mLocalAccel.x / 9.80665 (x is lateral in local vehicle coords);
        long_g = mLocalAccel.z / 9.80665 (z is longitudinal; braking/accel).
      tire/brake temps: Kelvin -> Celsius (-273.15).
      elapsed_time / lap_start_et: mElapsedTime / mLapStartET, seconds, as-is;
        time_into_lap = their difference (seconds into the current lap).
      abs_map/tc_map/tc_slip_map/tc_cut_map/motor_map/migration/
        front_antisway/rear_antisway (+ each _max): cockpit map indices, uint8
        as-is -> float. Ordinals, not physical values. MEANING UNVERIFIED.
      rear_brake_bias: mRearBrakeBias, raw, no conversion. SCALE UNVERIFIED
        (fraction vs percent).
      All of the above (the whole electronics block, rear_brake_bias included) read
      NaN until any aid *Max has populated (rig-confirmed: 0-0 at frame 1, filling
      in once on track) -- #33. A value-based range check cannot catch this on its
      own: rear_brake_bias's pre-population 0.5150 is a plausible bias, not an
      out-of-range number.
      per-wheel [fl,fr,rl,rr]: wheel_rot (mRotation, rad/s -- lockup ~ 0 while
        moving), brake_temp, brake_press (mBrakePressure), tire_press
        (mPressure, kPa), tire_wear (mWear, 0..1). gear/rpm/abs_active/tc_active
        read as-is. grip (mGripFract) and tire_load (mTireLoad) are captured raw
        but NEVER POPULATED BY LMU -- rig-confirmed flat 0.0 always (#43); no
        coach output reads them, see the comment at the capture site.
      virtual_energy / soc / battery_charge: read as-is, no unit conversion --
        all three are already fractions/percent-scale per the struct fields
        (mVirtualEnergy, mSoC, mBatteryChargeFraction), unlike fuel (liters)
        or temps (Kelvin) which need conversion.
      [RIG] per-wheel, issue #38 Phase 0/2 capture-only channels -- raw, no
        conversion except Kelvin->C on the tread pair. Whether LMU fills these
        is UNVERIFIED; the first rig lap after this lands settles it. Nothing
        reads them yet:
          ride_height_{w} <- mRideHeight
          susp_defl_{w} <- mSuspensionDeflection
          susp_force_{w} <- mSuspForce
          tire_defl_{w} <- mVerticalTireDeflection
          lat_patch_vel_{w} <- mLateralPatchVel
          camber_{w} <- mCamber
          tire_temp_l_{w} <- mTemperature[0] - 273.15, tire_temp_r_{w} <-
            mTemperature[2] - 273.15. The header's mTemperature is
            left/center/right, NOT inside/center/outside -- for the right-side
            wheels "left" is the outside, so these are named _l/_r, not
            _in/_out. tire_temp_{w} (center, mTemperature[1]) is unchanged.
      [RIG 2026-09-20] damage (#143), rig-confirmed live+populated at Imola
        (Garage 59 #10, 1.3 s after a real hit; mDentSeverity
        [0,0,0,0,0,0,0,1], mLastImpactET 2178.5, mLastImpactMag 365.47,
        mLastImpactPos x=-1.02 y=0.20 z=1.75). That hit was logged as
        front-left and #143 read the axes off it (x<0 left, z>0 front). That
        was a misattribution, corrected in #206: mLastImpactPos is in the rF2
        local vehicle frame, the frame mLocalAccel is verified in (lat_g > 0
        in a left turn -> +x = LEFT; long_g > 0 under braking -> +z = REAR),
        so the Imola sample reads rear-right. The likely mechanism: the field
        keeps only the LAST contact of a sequence, so a front-left hit
        followed by a rear-right one leaves only the rear-right sample behind
        (Long Beach 7759 logged two contacts of one scrape 0.12 s apart).
        Long Beach lap 19 (2026-09-27,
        front-right damage on the game's display after a wall hit) logged
        x -1.08 z -1.83 and x -1.04 z +1.58, front-right + rear-right in
        that frame. The label is owned by analysis._damage_label:
          dent_max <- max(mDentSeverity), dent_total <- sum(mDentSeverity).
            The 8-panel array itself is NOT captured per-element -- which
            index is which panel is UNVERIFIED, so a per-panel number would
            be data we cannot interpret. Revisit if that mapping is ever
            established.
          last_impact_et <- mLastImpactET, last_impact_mag <-
            mLastImpactMagnitude, last_impact_x/z <- mLastImpactPos.x/.z
            (y skipped -- vertical position tells us nothing we interpret).
            The fields hold the LAST impact indefinitely; a rising edge of
            last_impact_et, not the magnitude, is what marks a NEW impact --
            see analysis.damage_events.
          overheating, detached <- mOverheating/mDetached, 0.0/1.0.
          flat_{w}, wheel_detached_{w} <- mFlat/mDetached (per wheel), 0.0/1.0
            -- UNVERIFIED (nothing broke on the rig hit that confirmed the
            other damage fields).
      surface_{w} <- mSurfaceType (#207), uint8 code -> float. Codes per the rF2
        SDK InternalsPlugin.hpp: 0=dry, 1=wet, 2=grass, 3=dirt, 4=gravel,
        5=rumblestrip, 6=special. analysis reads 2/3/4 as off the road (the
        off-track event). UNVERIFIED at the rig: that LMU fills it, and that
        grass/gravel read as 2/4 rather than 0, is settled by the first rig lap
        that puts two wheels on the grass.
      track_limits_steps <- mTrackLimitsSteps (#215), uint8 -> float. [RIG
        2026-10-02, Laguna] live: LMU's session running total of track-limits
        steps -- held across the line, 0 again at a session change, only steps on
        an off that gained time (+1/+2/+3 seen per off). analysis reads a rise.
    """
    wheels = telem.mWheel
    # #33: at frame 1, in the garage, this whole block reads pre-population state --
    # aid indices come back "0 of 0-0", and mRearBrakeBias reads a plausible-looking
    # 0.5150 that a value-based range check cannot catch. Gate on any *Max having
    # populated (rig-confirmed: they fill in once on track) before trusting ANY
    # field here, mRearBrakeBias included even though it has no *Max of its own.
    electronics_ready = any(m > 0 for m in (
        telem.mABSMax, telem.mTCMax, telem.mTCSlipMax, telem.mTCCutMax,
        telem.mMotorMapMax, telem.mMigrationMax,
        telem.mFrontAntiSwayMax, telem.mRearAntiSwayMax,
    ))

    def _electronic(value):
        return float(value) if electronics_ready else math.nan

    sample = {
        "speed": telem.mLocalVel.magnitude() * 3.6,
        "throttle": telem.mUnfilteredThrottle,
        "brake": telem.mUnfilteredBrake,
        "steering": telem.mUnfilteredSteering,
        "lat_g": telem.mLocalAccel.x / 9.80665,
        "long_g": telem.mLocalAccel.z / 9.80665,
        "lap_distance": lap_dist,
        # In-lap time axis (issue #38). lap_distance comes off the SCORING struct
        # and only advances at ~5 Hz, so integrating delta-t as ds/(v/3.6) is
        # coarse -- measured net-delta error median 0.206 s, max 1.212 s. These
        # two fields are declared on TelemInfoV01, the same struct as mLocalVel,
        # so they are EXPECTED to be per-poll fresh at ~50 Hz -- INFERRED FROM
        # STRUCT MEMBERSHIP, NOT MEASURED (they appear in no capture yet). The
        # first rig lap after this lands confirms or refutes it.
        # time_into_lap is stored purely for ergonomics -- lap_start_et is itself
        # per-sample, so elapsed_time - lap_start_et at read time is element-wise
        # identical. It is NOT monotonic either way: samples carrying the next
        # lap's mLapStartET drop back toward zero at the seam.
        "elapsed_time": telem.mElapsedTime,
        "lap_start_et": telem.mLapStartET,
        "time_into_lap": telem.mElapsedTime - telem.mLapStartET,
        # World position for the track-map outline. x/z = horizontal plane;
        # y = elevation (banking, hills) for elevation-aware maps / 3D replay.
        # Appended raw even if non-finite -- the map builder filters.
        "pos_x": telem.mPos.x,
        "pos_y": telem.mPos.y,
        "pos_z": telem.mPos.z,
        "gear": float(telem.mGear),
        "rpm": telem.mEngineRPM,
        "abs_active": 1.0 if telem.mABSActive else 0.0,
        "tc_active": 1.0 if telem.mTCActive else 0.0,
        # Cockpit-adjustable map INDICES + their ceilings (issues #33, #38).
        # Distinct from abs_active/tc_active above, which are engagement flags.
        # WHAT THESE HOLD IS INFERRED FROM NAME AND SHAPE, NOT MEASURED: the
        # struct declares each as a current+ceiling uint8 pair, the same shape as
        # the garage payload's value/maxValue, and the first four line up
        # one-to-one with the garage keys VM_ANTILOCKBRAKESYSTEMMAP,
        # VM_TRACTIONCONTROLMAP, ...POWERCUTMAP and ...SLIPANGLEMAP -- which is
        # why the aid ones are named after those keys. Whether they carry the
        # LIVE on-track index (the real fix for #33, where the coach currently
        # hedges the garage value in the prompt), the garage value, or something
        # else is unknown; the first rig lap after this lands settles it.
        # Captured now regardless: a lap driven without them can never get them back.
        "abs_map": _electronic(telem.mABS),
        "abs_map_max": _electronic(telem.mABSMax),
        "tc_map": _electronic(telem.mTC),
        "tc_map_max": _electronic(telem.mTCMax),
        "tc_slip_map": _electronic(telem.mTCSlip),
        "tc_slip_map_max": _electronic(telem.mTCSlipMax),
        "tc_cut_map": _electronic(telem.mTCCut),
        "tc_cut_map_max": _electronic(telem.mTCCutMax),
        "motor_map": _electronic(telem.mMotorMap),
        "motor_map_max": _electronic(telem.mMotorMapMax),
        "migration": _electronic(telem.mMigration),
        "migration_max": _electronic(telem.mMigrationMax),
        "front_antisway": _electronic(telem.mFrontAntiSway),
        "front_antisway_max": _electronic(telem.mFrontAntiSwayMax),
        "rear_antisway": _electronic(telem.mRearAntiSway),
        "rear_antisway_max": _electronic(telem.mRearAntiSwayMax),
        # Brake bias, the other cockpit dial the garage payload can disagree with
        # (VM_BRAKE_BALANCE, rendered front:rear e.g. "51.5:48.5"). Unlike the
        # uint8 indices above this is a plain double in the offset-anchored region
        # with unambiguous rF2 semantics, so it is the field most likely to settle
        # the brake-balance half of #33. Stored raw, no conversion: the scale
        # (fraction ~0.485 vs percent ~48.5) is INFERRED, NOT MEASURED.
        "rear_brake_bias": _electronic(telem.mRearBrakeBias),
        "fuel": telem.mFuel,
        # #152: a full tank (L), for the pit window's earliest lap. PENDING LIVE
        # VALIDATION: mFuelCapacity's offset has not been checked against a running sim.
        "fuel_capacity": telem.mFuelCapacity,
        "virtual_energy": telem.mVirtualEnergy,
        "soc": telem.mSoC,
        "battery_charge": telem.mBatteryChargeFraction,
        # #143 [RIG 2026-09-20]: see docstring above.
        "dent_max": float(max(telem.mDentSeverity)),
        "dent_total": float(sum(telem.mDentSeverity)),
        "last_impact_et": telem.mLastImpactET,
        "last_impact_mag": telem.mLastImpactMagnitude,
        "last_impact_x": telem.mLastImpactPos.x,
        "last_impact_z": telem.mLastImpactPos.z,
        "overheating": 1.0 if telem.mOverheating else 0.0,
        "detached": 1.0 if telem.mDetached else 0.0,
        "track_limits_steps": float(telem.mTrackLimitsSteps),   # #215, see docstring
    }
    for name, i in (("fl", 0), ("fr", 1), ("rl", 2), ("rr", 3)):
        w = wheels[i]
        sample[f"tire_temp_{name}"] = w.mTemperature[1] - 273.15
        sample[f"tire_press_{name}"] = w.mPressure
        # #43: mTireLoad and mGripFract are never populated by LMU -- rig-confirmed
        # flat 0.0 across 4479 frames (hard braking + a deliberate slide) and swept
        # 157/157 stored laps on 5 cars. No coach output is derived from either.
        # Capture raw anyway and report nothing: it costs nothing, and if a future
        # LMU build ever fills them in, the stored clouds become useful
        # retroactively without re-driving. Do not remove this as "dead code" --
        # it is deliberately unused, not forgotten.
        sample[f"tire_load_{name}"] = w.mTireLoad
        sample[f"tire_wear_{name}"] = w.mWear
        sample[f"grip_{name}"] = w.mGripFract
        sample[f"wheel_rot_{name}"] = w.mRotation
        sample[f"brake_temp_{name}"] = w.mBrakeTemp - 273.15
        sample[f"brake_press_{name}"] = w.mBrakePressure
        # #38 Phase 0: setup-channel capture add, [RIG] UNVERIFIED -- see docstring.
        sample[f"ride_height_{name}"] = w.mRideHeight
        sample[f"susp_defl_{name}"] = w.mSuspensionDeflection
        sample[f"susp_force_{name}"] = w.mSuspForce
        sample[f"tire_defl_{name}"] = w.mVerticalTireDeflection
        sample[f"lat_patch_vel_{name}"] = w.mLateralPatchVel
        sample[f"camber_{name}"] = w.mCamber
        sample[f"tire_temp_l_{name}"] = w.mTemperature[0] - 273.15
        sample[f"tire_temp_r_{name}"] = w.mTemperature[2] - 273.15
        # #143 [RIG 2026-09-20]: UNVERIFIED, see docstring above.
        sample[f"flat_{name}"] = 1.0 if w.mFlat else 0.0
        sample[f"wheel_detached_{name}"] = 1.0 if w.mDetached else 0.0
        # #207: UNVERIFIED at the rig, see docstring above.
        sample[f"surface_{name}"] = float(w.mSurfaceType)
    return sample


def session_phase(m_session: int) -> str:
    """Map the rF2/LMU scoring mSession index to a coarse phase. Standard rFactor2
    convention (0=test day, 1-4=practice, 5-8=qualifying, 9=warmup, 10-13=race),
    PENDING LIVE VALIDATION. Used so laps can be filtered/compared by session type
    instead of pooling qualy hot laps with race stints."""
    if m_session <= 0:
        return "testday"
    if m_session <= 4:
        return "practice"
    if m_session <= 8:
        return "qualifying"
    if m_session == 9:
        return "warmup"
    return "race"


_online_logged: tuple | None = None


def _is_online(scoring: rF2Scoring) -> bool:
    """True on a multiplayer server, even alone on it (#170).

    Primary signal: scoring mGameMode == 2, "client" in LMU's shipped
    InternalsPlugin.hpp (1 = server, 2 = client, 3 = server and client) -- the
    driver's machine on someone else's server. 3 is NOT trusted: the rF2 engine runs
    single-player through its own server+client, so offline may report it. 1 is a
    dedicated server with no local player.

    Fallback: any mapped opponent remote/human (mControl == 2; offline AI is 1, the
    player 0) -- the pre-#170 signal. Covers hosting (3) with others present.

    # ponytail: mGameMode's real values are from the header, not yet read at the rig.
    # If LMU leaves it 0 on a server, alone-on-a-server reads offline exactly as
    # before. The INFO line below (once per change, never per frame) settles it.
    """
    global _online_logged
    game_mode = int(scoring.mScoringInfo.mGameMode)
    n = min(scoring.mScoringInfo.mNumVehicles, MAX_MAPPED_VEHICLES)
    remote = any(scoring.mVehicles[i].mControl == 2 for i in range(max(n, 0)))
    online = game_mode == 2 or remote
    if (game_mode, online) != _online_logged:
        # ponytail: module-global, unlocked -- two threads may both log one change.
        _online_logged = (game_mode, online)
        logging.getLogger(__name__).info(
            "online detection: mGameMode=%d remote_car=%s -> %s",
            game_mode, remote, "online" if online else "offline")
    return online


def _slug(s: str) -> str:
    return "-".join(re.findall(r"[a-z0-9]+", s.lower())) or "unknown"


def session_id_for(track: str, car: str, online: bool) -> str:
    """Deterministic, URL-safe session id: same (track, car, mode) always yields
    the same id, so a session is one (track, car, online|offline) combo that
    survives sidecar restarts. Used in /sessions/{sid} paths -- no spaces/#/:."""
    return f"{_slug(track)}--{_slug(car)}--{'online' if online else 'offline'}"


def compute_sectors(
    last_s1: float, last_s2: float, last_lap_time: float
) -> list[float] | None:
    """Split a completed lap into [s1, s2, s3], or None if the numbers don't
    reconcile with the lap time.

    # ponytail: mLastSector1 is s1 and mLastSector2 is CUMULATIVE (s1+s2) --
    # the documented rF2/rF2SMMP convention. The real safety here is the all-
    # positive check: if the convention is wrong (e.g. mLastSector2 is isolated
    # s2, so it's < s1), a derived sector goes <= 0 and we store None rather than
    # garbage. The sum-check is belt-and-suspenders (algebraically it always
    # equals last_lap_time under this derivation) -- keep it so a future change
    # to how s3 is sourced still has to reconcile. Live-verify on the rig.
    """
    s1 = last_s1
    s2 = last_s2 - last_s1
    s3 = last_lap_time - last_s2
    if s1 > 0 and s2 > 0 and s3 > 0 and abs((s1 + s2 + s3) - last_lap_time) <= 0.5:
        return [s1, s2, s3]
    return None


def sector_boundary_dists(dists: list[float], sectors: list[int]) -> list[float]:
    """lap_distances at each FORWARD mCurrentSector change (parallel lists). The
    S/F wrap is a DECREASE and is not counted, so a clean lap yields two entries
    (end S1, end S2). Pure; the loop feeds it a lap's accumulated samples."""
    out: list[float] = []
    prev: int | None = None
    for d, s in zip(dists, sectors):
        if prev is not None and s > prev:
            out.append(d)
        prev = s
    return out


def sector_bounds_from(
    sector_dists: list[float], lap_length: float | None
) -> list[float] | None:
    """Two in-lap sector-boundary distances (end of S1, end of S2) from the
    lap_distances captured at forward mCurrentSector transitions, or None if the
    observation isn't clean -- mirrors compute_sectors: ship None over a wrong
    convention rather than a misplaced split.

    # ponytail: the mCurrentSector->sector-number mapping is UNCONFIRMED (rF2 has
    # a known off-by-one). We key only off FORWARD index changes, so a 0/1/2 or a
    # 1/2/3 ordering both yield the same two boundaries; the guard rejects any lap
    # that didn't show exactly two clean, increasing in-bounds transitions. RIG:
    # eyeball that the two distances land at the real S1/S2 split points.
    """
    if lap_length is None or lap_length <= 0 or len(sector_dists) != 2:
        return None
    d1, d2 = sector_dists
    if not (math.isfinite(d1) and math.isfinite(d2)):
        return None
    if not (0 < d1 < d2 < lap_length):
        return None
    return [float(d1), float(d2)]


def player_position(place) -> int | None:
    """The player's live race position (mPlace) as a 1-based int, or None for the
    0/unset sentinel LMU reports when not racing. Guards nonsensical values so a
    stray 0 never lands in the store as a real position."""
    return int(place) if place and place > 0 else None


def build_lap_record(
    sim: str,
    track: str,
    car: str,
    lap_time: float | None,
    invalidated: bool,
    timestamp: float,
    channels: dict[str, list[float]],
    phase: str | None = None,
    session_id: str | None = None,
    sectors: list[float] | None = None,
    position: int | None = None,
    sector_bounds: list[float] | None = None,
    lap_no: int | None = None,
    pit: bool | None = None,
    partial: str | None = None,
) -> LapRecord | None:
    """Pure decision: turn a completed lap's raw fields into a LapRecord, or
    None if the lap shouldn't be stored.

    lap_time <= 0 is LMU's sentinel for "no real lap time" (e.g. -1) -- never
    yield those, or store.best_lap()'s ORDER BY lap_time ASC would treat the
    sentinel as the permanent fastest lap and poison every delta. validity is
    the inverse of mLapInvalidated (cut track / off-track).

    `partial` (#77) is the one case an untimed lap IS stored: an out-lap, in-lap
    or spin the driver really drove, kept so lap numbering never jumps and so the
    corner tools can still read it. It lands with lap_time None and valid False --
    NOT the -1 sentinel, which would still poison `ORDER BY lap_time`, and not
    valid, so every consumer that filters on `valid = 1` skips it unchanged.

    The other is a WHOLE lap the game invalidated (#181): untimed but `invalidated`,
    stored complete (partial None) with lap_time None and valid False -- the same shape
    the result-log import gives an invalid lap, so the two pair on import.
    """
    untimed = lap_time is None or lap_time <= 0
    if partial is None and untimed and not invalidated:
        return None
    return LapRecord(
        sim=sim,
        track=track,
        car=car,
        lap_time=None if partial is not None or untimed else lap_time,
        valid=(not invalidated) and partial is None,
        timestamp=timestamp,
        channels={k: np.array(v) for k, v in channels.items()},
        phase=phase,
        session_id=session_id,
        sectors=sectors,
        position=position,
        sector_bounds=sector_bounds,
        lap_no=lap_no,
        pit=pit,
        partial=partial,
    )


def _find_player(scoring: rF2Scoring) -> VehicleScoringInfoV01 | None:
    n = min(scoring.mScoringInfo.mNumVehicles, MAX_MAPPED_VEHICLES)
    for i in range(max(n, 0)):
        v = scoring.mVehicles[i]
        if v.mIsPlayer:
            return v
    return None


def _find_telem_by_id(telem: rF2Telemetry, vehicle_id: int) -> TelemInfoV01 | None:
    n = min(telem.mNumVehicles, MAX_MAPPED_VEHICLES)
    for i in range(max(n, 0)):
        t = telem.mVehicles[i]
        if t.mID == vehicle_id:
            return t
    return None


# Rig 2026-10-31: in LMU's menus (race weekend setup) the game runs but the buffer
# keeps the last session's frame -- read as "on track" at Road Atlanta; #147's process
# check can't see that. LMU's REST game state says it plainly ("Game is not in an
# active session"), and tells a pause apart (vehicle loaded) -- the update counters
# freeze for a pause too, so they can't. Cached: the readers run up to ~5 Hz.
_REST_TTL_S = 1.0
_rest_session_cache: list = [-_REST_TTL_S, None]   # [when read, in_active_session()]


def session_left(scoring=None) -> bool:
    """True when LMU's REST API says no session is active (the menus): the buffer is
    the last session's stale frame. An unreachable REST API, or a state it can't
    read, stays live -- fails open, like #147."""
    now = time.monotonic()
    if now - _rest_session_cache[0] >= _REST_TTL_S:
        from .rest import LmuRest
        _rest_session_cache[:] = [now, LmuRest().in_active_session()]
    return _rest_session_cache[1] is False


def read_session_track_car() -> tuple[str, str] | None:
    """Peek the current player's (track, car) from live shared memory, or None if
    LMU isn't running / no player on track. Used at startup to pick the corner map."""
    try:
        telem = read_consistent(TELEMETRY_CANDIDATES[0], rF2Telemetry)
        scoring = read_consistent(SCORING_CANDIDATES[0], rF2Scoring)
    except Exception:
        return None
    if session_left(scoring):
        return None
    player = _find_player(scoring)
    vt = _find_telem_by_id(telem, player.mID) if player is not None else None
    if vt is None:
        return None
    return (
        vt.mTrackName.decode(errors="replace").strip(),
        vt.mVehicleName.decode(errors="replace").strip(),
    )


def plugin_present() -> bool | None:
    """True when the rF2 Shared Memory Map Plugin's scoring buffer exists. With
    LMU's REST API up but this False, the plugin isn't installed/enabled -- the
    "stuck in menus" case a fresh install without CrewChief/SimHub hits. None
    (unknown) when the LMU process is gone: REST trusts a probe for 2 s after LMU
    exits, and that window must not read as "plugin missing"."""
    if not _lmu_alive():
        return None
    try:
        _, handle = open_first_available(SCORING_CANDIDATES, C.sizeof(rF2Scoring))
    except RuntimeError:
        return False
    handle.close()
    return True


def read_live_status() -> dict | None:
    """Coarse LIVE driving state straight from scoring, independent of whether a
    lap has been captured yet — so the UI can show on-track/garage/pits the moment
    the car is in that state, not only after the first completed lap.

    Returns {"track", "car", "state", "speed"} with state ∈ {"track","pits","garage"}
    and speed in km/h (None without a telemetry row; #175's "is the car moving"), or
    None if LMU isn't running / no player is in the session (menus).

    # PENDING LIVE VALIDATION: mInGarageStall / mInPits offsets are from the
    # header, unconfirmed against a running sim (see module docstring).
    """
    try:
        telem = read_consistent(TELEMETRY_CANDIDATES[0], rF2Telemetry)
        scoring = read_consistent(SCORING_CANDIDATES[0], rF2Scoring)
    except Exception:
        return None
    if session_left(scoring):
        return None
    player = _find_player(scoring)
    if player is None:
        return None
    vt = _find_telem_by_id(telem, player.mID)
    track = vt.mTrackName.decode(errors="replace").strip() if vt is not None else ""
    car = (vt.mVehicleName if vt is not None else player.mVehicleName).decode(errors="replace").strip()
    if player.mInGarageStall:
        state = "garage"
    elif player.mInPits:
        state = "pits"
    else:
        state = "track"
    speed = vt.mLocalVel.magnitude() * 3.6 if vt is not None else None
    return {"track": track, "car": car, "state": state, "speed": speed}


def read_live_session_id() -> str | None:
    """The deterministic base session id (`track--car--online|offline`) for the
    CURRENT live session, or None if LMU isn't running / no player. Identical to the
    id smm assigns captured laps (`session_id_for`), so a coach chat started before
    any lap (in the garage) can be stamped with the session it belongs to."""
    try:
        telem = read_consistent(TELEMETRY_CANDIDATES[0], rF2Telemetry)
        scoring = read_consistent(SCORING_CANDIDATES[0], rF2Scoring)
    except Exception:
        return None
    if session_left(scoring):
        return None
    player = _find_player(scoring)
    vt = _find_telem_by_id(telem, player.mID) if player is not None else None
    if vt is None:
        return None
    track = vt.mTrackName.decode(errors="replace").strip()
    car = vt.mVehicleName.decode(errors="replace").strip()
    if not (track and car):
        return None
    return session_id_for(track, car, _is_online(scoring))


class LmuSource:
    """TelemetrySource backed by LMU's live shared memory.

    NOT validated against a running sim -- see module docstring. Calling
    laps() when LMU isn't running (or the mapping doesn't exist) raises
    RuntimeError immediately rather than yielding garbage.
    """

    def __init__(self, poll_hz: float = 50.0, now_fn=time.time):
        self.poll_hz = poll_hz
        # Injectable so tests can drive the "is this lap freshly timed" commit
        # decision at controlled instants instead of racing a real writer thread's
        # sleep-based cadence against this thread's own poll_hz sleep -- see
        # _poll_once, which is the single-step unit both laps() and tests use.
        self._now = now_fn
        # A "session" is one (track, car, online|offline) combo with a stable,
        # deterministic id -- all sim phases merge, and the id survives sidecar
        # restarts. mSession still gives the per-lap phase label.
        self._reset()

    def _reset(self) -> None:
        """(Re)initialise per-capture-run state. Called from __init__ AND from the
        top of laps() -- a long-lived capture loop reuses ONE LmuSource across LMU
        drop/reconnect cycles via `while True: for lap in source.laps()`,
        and a generator's local variables would reset on each such call but instance
        attributes would not. Without this, a reconnect mid-lap resumes with the
        pre-drop buffer still attached: stale _prev_dist can read as a finish-line
        wrap and stale _committed_time can let it commit as a real lap the car never
        finished."""
        # Buffer the in-progress lap; only COMMIT it when the car genuinely crosses
        # the finish line (a downward lap-distance wrap) AND the sim posted a fresh
        # lap time for it. A teleport, pit exit, pause, or out-lap wraps the distance
        # too but posts no new time -- those buffers are discarded, so half-driven /
        # frozen / abandoned laps never reach the store or the coach.
        self._channels: dict[str, list[float]] = {}
        self._prev_dist: float | None = None
        self._committed_time: float | None = None
        # Per-lap mCurrentSector sample, parallel to channels["lap_distance"];
        # forward changes become the sector boundaries at commit (see
        # sector_boundary_dists / sector_bounds_from).
        self._sector_seq: list[int] = []
        # True if mInPits was ever true at any polled instant during the in-progress
        # lap (issue #77/#69) -- reset alongside _channels/_sector_seq at each commit.
        self._pit_during_lap: bool = False
        # mInPits on the FIRST polled frame of the in-progress lap, which is what
        # makes a stored fragment an OUT-lap rather than a spin (#77). None until
        # that first frame lands.
        self._pit_at_lap_start: bool | None = None
        # #181: the player's mFinishStatus was set (flag taken) within _FLAG_GRACE_S of
        # this lap's first frame -- a lap begun after the flag is the cool-down, never a
        # racing lap.
        self._finished_at_lap_start = False
        # #152 get_battle: the same-class field over this lap, from each NEW scoring
        # frame. _trace_key/_trace_laps detect a new session or race (see _feed_trace).
        self._trace = FieldTrace()
        self._trace_key: tuple | None = None
        self._trace_laps: int | None = None
        self._trace_warned = False
        # #160: (meta, the in-progress lap's OWN channel dict), set once per lap on its
        # first sample -- never copied per poll. livelap.LiveLap reads it off this thread;
        # the lists only ever grow, and a wrap swaps in a new dict rather than clearing.
        self.live_lap: tuple[dict, dict] | None = None

    def _feed_trace(self, scoring, player, vt) -> None:
        """Feed the battle trace from the scoring frame already in hand -- no second
        reader. Only on a NEW frame: scoring updates at a few Hz, this polls at 50, and
        read_field walks every car. Never raises: the battle read is a nice-to-have,
        the lap commit is not (logged once per trace, not every frame).

        A new session, track, car or phase, or the scoring clock or the driver's lap
        count going BACKWARDS (a new race in the same sitting), starts a fresh trace:
        the old samples sit later / laps ahead, and FieldTrace drops every new sample
        that reads as going backwards."""
        try:
            et = float(scoring.mScoringInfo.mCurrentET)
            if et == self._trace.last_t:
                return
            key = (bytes(vt.mTrackName), bytes(vt.mVehicleName),
                   int(scoring.mScoringInfo.mSession), _is_online(scoring))
            laps = int(player.mTotalLaps)
            last_t = self._trace.last_t
            if (key != self._trace_key or (last_t is not None and et < last_t)
                    or (self._trace_laps is not None and laps < self._trace_laps)):
                self._trace = FieldTrace()
                self._trace_warned = False
            self._trace_key, self._trace_laps = key, laps
            self._trace.feed(et, read_field(scoring))
        except Exception:
            if not self._trace_warned:
                self._trace_warned = True
                logging.getLogger(__name__).warning(
                    "field trace not fed (get_battle loses this lap)", exc_info=True)

    def _partial_kind(self, player) -> str | None:
        """The kind of unfinished lap the buffered fragment is ('out'/'in'/'partial'),
        or None when there is not enough of it to be worth storing.

        Called at a wrap that did NOT commit. 'out' when the car was in the pits on
        the fragment's FIRST frame (a stint's first lap out of the box), 'in' when it
        is in the pits on this wrap frame, else 'partial' (a spin, an off, a teleport).
        """
        d = self._channels.get("lap_distance") or []
        if len(d) < _PARTIAL_MIN_SAMPLES or (max(d) - min(d)) <= _PARTIAL_MIN_SPAN_M:
            return None
        if self._pit_at_lap_start:
            return "out"
        return "in" if player.mInPits else "partial"

    def _whole_lap(self, player, scoring) -> bool:
        """#181: the untimed buffer is a WHOLE racing lap -- LMU gives an invalidated lap
        no time (its result log prints `--.----`), so it wraps untimed like a fragment.
        Whole = the samples start at the line and reach the line again (within
        PARTIAL_START_M, the same tolerance `picked_up_mid_lap` uses, of both ends of the
        track's mLapDist length), never in the pits at any sampled frame or the wrap (an
        ESC to the garage a few hundred metres in jumps back < _LAP_WRAP_M, so no wrap
        fires and the garage + drive-out + line crossing is one buffer), and begun
        before the flag. An unknown length (0) can't be confirmed: a fragment, as before.
        Never race lap 0 (#180, mTotalLaps 0 at the wrap): the formation lap starts on
        the grid ~2 km BEHIND the line (-2038 m on the real Sarthe rows) and reaches it."""
        d = self._channels.get("lap_distance") or []
        length = float(scoring.mScoringInfo.mLapDist)
        return (bool(d) and length > 0 and abs(d[0]) <= PARTIAL_START_M
                and player.mTotalLaps >= 1
                and max(d) >= length - PARTIAL_START_M
                and not self._pit_at_lap_start and not self._pit_during_lap
                and not player.mInPits
                and not self._finished_at_lap_start)

    def _poll_once(self, telemetry_name: str, scoring_name: str):
        """One read-and-decide step: read the current telemetry/scoring snapshot,
        update the in-progress lap buffer, and return a committed LapRecord if this
        read crossed the finish line with a fresh time (else None).

        Pulled out of laps() as its own unit so tests can call it directly, once per
        write(), with no thread/sleep involved -- the flakiness this replaced came
        from two real OS threads racing sleep-based cadences under system load, not
        from anything about the decision logic itself.
        """
        telem = read_consistent(telemetry_name, rF2Telemetry)
        scoring = read_consistent(scoring_name, rF2Scoring)

        player = _find_player(scoring)
        vt = _find_telem_by_id(telem, player.mID) if player is not None else None
        if player is None or vt is None:
            return None

        self._feed_trace(scoring, player, vt)

        record = None
        dist = player.mLapDist
        # A new session loaded (qualifying -> race, a restart, the race start after the
        # formation): the game clock steps back. Rig 2026-10-31: with no lap wrap the
        # buffer held both sessions, so livelap refused it (_mixed) and "I spun out" on
        # the race's first lap got nothing until the next wrap. It is a lap boundary
        # like a wrap -- the SAME decision below, so a lap timed on the switch frame
        # still commits (review: rig 7843, 7475, 8246) and a fragment is stored (#77) --
        # and the new session's lap is live from its first sample.
        et = self._channels.get("elapsed_time")
        clock_back = bool(et) and vt.mElapsedTime < et[-1] - _SESSION_CLOCK_BACK_S
        # Finish line / lap boundary: lap distance jumped backward a long way.
        if self._prev_dist is not None and (dist < self._prev_dist - _LAP_WRAP_M or clock_back):
            # #152: hand over the lap's field trace at EVERY wrap, committed or not, so a
            # trace never spans two of the driver's laps.
            trace = self._trace.take()
            lap_time = player.mLastLapTime
            # A completed, freshly-timed lap COMMITS. A teleport/exit/out-lap also
            # wraps here but carries a stale or sentinel (<=0) lap time -- those used
            # to be dropped outright, which made the app's lap numbering jump past
            # every out-lap, in-lap and garage return (#77). One that holds a real
            # fragment of driving is now stored too, flagged with its kind and no lap
            # time; anything shorter (a garage return with a handful of samples) has
            # nothing to analyse and is still dropped.
            fresh = bool(self._channels) and lap_time > 0 and lap_time != self._committed_time
            # #181: an untimed WHOLE lap is a completed racing lap LMU invalidated --
            # stored complete (partial NULL), invalid, with no time (LMU gave none).
            whole = not fresh and self._whole_lap(player, scoring)
            partial = None if fresh or whole else self._partial_kind(player)
            if fresh or whole or partial is not None:
                track = vt.mTrackName.decode(errors="replace")
                car = vt.mVehicleName.decode(errors="replace")
                phase = session_phase(scoring.mScoringInfo.mSession)
                session_id = session_id_for(track, car, _is_online(scoring))
                sectors = compute_sectors(
                    player.mLastSector1, player.mLastSector2, lap_time
                ) if fresh else None
                position = player_position(player.mPlace)
                lap_dists = self._channels.get("lap_distance") or []
                lap_len = max(lap_dists or [0.0])
                sector_bounds = sector_bounds_from(
                    sector_boundary_dists(lap_dists, self._sector_seq), lap_len
                )
                # The game's own lap number: scoring mTotalLaps, read from the SAME
                # frame as mLastLapTime above, equals the result XML `num` of the lap
                # that just finished (issue #77 rig log). [RIG] unverified whether
                # mTotalLaps resets across a session phase change (practice ->
                # qualifying) -- the logged run never left practice.
                lap_no = int(player.mTotalLaps)
                record = build_lap_record(
                    sim="lmu", track=track, car=car,
                    lap_time=lap_time if fresh else None,
                    invalidated=vt.mLapInvalidated or whole, timestamp=self._now(),
                    channels=self._channels, phase=phase, session_id=session_id,
                    sectors=sectors, position=position, sector_bounds=sector_bounds,
                    lap_no=lap_no, pit=self._pit_during_lap, partial=partial,
                )
                if record is not None:
                    # #152: the race situation at this commit, from the SAME scoring
                    # frame -- no second reader. read_field is pure (no I/O). A failure
                    # here costs the race tools one sample, never the lap.
                    try:
                        record.race = race_sample(read_field(scoring))
                    except Exception:
                        logging.getLogger(__name__).warning(
                            "race sample not built for this lap", exc_info=True)
                    record.field_trace = trace
                    # #160: this buffer's provisional key, so the commit supersedes
                    # exactly its rows (a partial is numbered mTotalLaps, not +1).
                    record.live_meta = self.live_lap[0] if self.live_lap else None
                if record is not None and fresh:
                    self._committed_time = lap_time
            self._channels = {}  # start the next lap fresh (committed or discarded)
            self._sector_seq = []
            self._pit_during_lap = False
            self._pit_at_lap_start = None
            self._finished_at_lap_start = False

        sample = sample_from_telem(vt, dist)
        # Track-width usage lives on SCORING, not telemetry: path_lateral is the
        # car's own lateral offset from the racing line's centre path, taken at the
        # car's CENTRE (not its outer wheels); track_edge is that SAME centre path's
        # offset to the track edge on the car's side (~= half the track width there)
        # -- NOT the car's distance to the edge.
        # Distance-to-edge = |track_edge| - |path_lateral|, computed downstream
        # in analysis.py where both channels are available together.
        # PENDING LIVE VALIDATION: mPathLateral/mTrackEdge units + sign.
        sample["path_lateral"] = player.mPathLateral
        sample["track_edge"] = player.mTrackEdge
        first = self._pit_at_lap_start is None
        if first:
            self._pit_at_lap_start = bool(player.mInPits)
        for k, v in sample.items():
            self._channels.setdefault(k, []).append(v)
        if (player.mFinishStatus != 0
                and vt.mElapsedTime - self._channels["elapsed_time"][0] <= _FLAG_GRACE_S):
            self._finished_at_lap_start = True
        if first:
            # #160: published AFTER the first append, so every key already exists.
            # mTotalLaps counts FINISHED laps (a commit's lap_no), so this one is +1.
            track = vt.mTrackName.decode(errors="replace")
            car = vt.mVehicleName.decode(errors="replace")
            self.live_lap = ({
                "track": track, "car": car,
                "phase": session_phase(scoring.mScoringInfo.mSession),
                "session_id": session_id_for(track, car, _is_online(scoring)),
                "lap_no": int(player.mTotalLaps) + 1, "start_ts": self._now(),
            }, self._channels)
        self._prev_dist = dist
        # mCurrentSector lives on the TELEM struct (vt), not scoring.
        self._sector_seq.append(int(vt.mCurrentSector))  # parallel to lap_distance
        if player.mInPits:
            self._pit_during_lap = True

        return record

    def laps(self) -> Iterator[LapRecord]:
        self._reset()  # a reused instance must not resume a prior run's buffer
        try:
            telemetry_name, handle = open_first_available(
                TELEMETRY_CANDIDATES, C.sizeof(rF2Telemetry)
            )
            handle.close()
            scoring_name, handle = open_first_available(
                SCORING_CANDIDATES, C.sizeof(rF2Scoring)
            )
            handle.close()
        except RuntimeError as exc:
            raise RuntimeError(
                "LMU shared memory not found (is LMU running? did an update "
                f"rename the interface?): {exc}"
            ) from exc
        logging.getLogger(__name__).info("live capture connected (%s)", scoring_name)

        period = 1.0 / self.poll_hz
        while True:
            record = self._poll_once(telemetry_name, scoring_name)
            if record is not None:
                yield record
            time.sleep(period)
