#!/usr/bin/env python3
"""Rebuild a world from its ledger, verifying as it goes and refusing on drift.

    ./replay.py preflight --root runs/Ulfsland
    ./replay.py plan      --root runs/Ulfsland
    ./replay.py apply     --root runs/Ulfsland [--from SEQ] [--to SEQ]

WHAT THIS REFUSES TO DO.  There is no repair mode and no fixup mode, by
design.  On drift it stops at the first affected operation and reports.  A
replay that silently substitutes -- a body that resolved to a different file, a
prefab a removed mod used to provide, a delta applied to a height that is no
longer what it was -- produces a world that LOOKS built and is not the world in
the log.  Every silent substitution this project has paid for would have been
cheaper as a refusal.

THE PREAMBLE, and why it is a required recorded step rather than a footnote.
MEASURED by GroundTruth: `ZNet::ServerLoadWorld` branches on
`World::IsChunkedSave()`, and a world CREATED this session has `m_chunkedSave`
false -- so creation takes `ZNet::LoadOldWorld`, ValheimRcon's Harmony
finalizer on `ZNet.LoadWorld` never fires, its listener never starts, and TCP
2458 is absent from `/proc/net/tcp` entirely.  Stopping the server writes the
real chunked save (`_main.N.db2` + `.chunks` + `.fwl2`) and the next boot takes
the chunked path and binds.  A replay runs on exactly a freshly created world,
so it hits this every time, and it reads as "the server is wedged" -- a
diagnosis that was got wrong twice before it was measured.  So:

    RULE: after creating a world from scratch, restart the server once before
    expecting RCON.

The proof of readiness is a successful `players` probe -- a reply proves the
main thread ran a frame -- and never a log read: the heartbeat period is 600 s,
so the log cannot distinguish "quiet" from "dead" inside ten minutes.

VERIFICATION INSTRUMENT, and its one hard rule.  Counts come from Upgrade
World's `objects_count`, read out of the container log, because
`consoleCommand`'s own reply is a fixed echo.  The rule is not "keep replies
under 4050 bytes", it is NEVER ASK A QUESTION WHOSE ANSWER IS LONG: an
`objects_count id=*` over a freshly generated zone answered `Total: 6149`
followed by one line per prefab, went straight to the console sink, and wedged
the server's stdout while the Unity main thread carried on.  So every check
here is scoped to named prefabs or to a small radius, and an unscoped count is
refused by this module before it reaches the wire.

IDEMPOTENCE, honestly stated per op, because resume depends on it:
  zones_generate  yes    SpawnZone skips a zone that IsZoneGenerated
  zones_restore   yes    a zone that already holds its _ZoneCtrl gains none
  objects_clear   yes    removing nothing is a no-op
  terrain_write   yes    it deletes the zone's compiler before spawning
  save            yes
  spawn / spawn_plan / portal / stock   NO -- re-running DUPLICATES.  These are
  guarded: the driver counts what is already at the anchor and SKIPS when the
  world already holds the op's output.  That guard is a measurement, not an
  assumption, and when it cannot measure it stops rather than risking a
  double-built house.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import math
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Sequence

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "terraform"))

try:
    from . import schema
    from .writer import Ledger, fingerprint, mods_digest
    from .schema import LedgerError
except ImportError:  # run as a script
    import schema
    from writer import Ledger, fingerprint, mods_digest
    from schema import LedgerError

TOTAL_RE = re.compile(r"^Total:?\s*(\d+)\s*$", re.M)
COUNT_LINE_RE = re.compile(r"^(\S+):\s*(\d+)\s*$", re.M)
# One `findObjects -detailed` row's ZDO id, for de-duplicating
# overlapping subdivision leaves.
OBJECT_ID_RE = re.compile(r"Id:\s*(-?\d+:-?\d+)")
# `findObjects` DECLARES its own row count before listing them, and the
# listing is SILENTLY TRUNCATED near 4050 bytes -- MEASURED: a disc that
# declared "Found 35 objects" returned 31 rows.  Comparing the declaration
# against the rows actually parsed is the only way to tell a short answer
# from a small world, and a duplicate hunt that skips it makes a co-located
# PAIR read as a single piece.
FOUND_RE = re.compile(r"Found\s+(\d+)\s+objects")
# One row's rotation, as ValheimRcon prints it: "Rotation: (0 270 0)",
# Unity euler x y z -- the SAME order `modifyObject -rotation` parses and
# NOT the `y,x,z` that `spawn_object rot=` takes.
ROTATION_RE = re.compile(r"Rotation:\s*\(([-\d.eE ]+)\)")
# The zone count an Upgrade World zone operation prints WHEN IT IS QUEUED,
# out of `ZoneOperation::OnInit`: "... No player base detection. 1 zones:
# 85134 skipped by the command."  It is the operation's own statement of how
# many zones its target set and its filters left, and it is available before
# `start` executes anything.
ZONE_SELECTED_RE = re.compile(r"(\d+)\s+zones\b")
# Which transport each verb needs.  Three of them, and picking the wrong one
# fails QUIETLY, which is why this is a table rather than a condition at the
# callsite.
#   NATIVE  ValheimRcon's own verbs: sent as a bare RCON command.
#   STAGED  Upgrade World operations that run across frames: they need
#           `stop` / <cmd> / `start`, and the answer immediately after `start`
#           is not the answer.
#   (else)  Server Devcommands / World Edit Commands: through `consoleCommand`.
# `modifyObject` and `findObjects` are ValheimRcon's own verbs, beside
# `deleteObjects` in the same command table (MEASURED from the DLL: all three
# register through `ValheimRcon.Commands.*` and answer a bare RCON frame).
# Sending `modifyObject` through the `consoleCommand` bridge instead answers
# "Unknown command", which is the same silent-no-op that made `spawn_object`
# build nothing.
NATIVE_VERBS = {"save", "players", "deleteObjects", "modifyObject",
                "findObjects"}
# `zones_reset` is in here for a MEASURED reason beyond tidiness: sent bare
# with no `start`, it STAGES a world-wide reset (86 zones, observed) and sits
# in the queue waiting for the next `start` ANYBODY sends.  `uw_check` lists
# the queue and `stop` clears it.
STAGED_VERBS = {"zones_generate", "objects_remove", "objects_reset",
                "zones_reset", "terrain_reset", "zones_restore"}

# The guard radius for a non-idempotent single spawn.  Smaller than the
# closest spacing any two same-prefab pieces will ever have, because the
# guard answers "is THIS op's output present", and a neighbour answering yes
# on its behalf silently drops a piece.
GUARD_EPS_M = 0.5

# How long a staged Upgrade World operation is given to finish before its
# postcondition is called failed.  MEASURED costs to size it against:
# `clear.py apply` is 36.97 s for a 40 m pad WITH generation, 22.57 s
# without, and a ribbon segment generates many more zones than a pad.
STAGED_SETTLE_S = 180.0
# How often a staged operation's postcondition is re-measured while it settles.
STAGED_POLL_S = 5.0

# STAGED_LOCK_DEPENDS_ON: ONE STAGED QUEUE PER SERVER, SO ONE STAGED ROUND TRIP
# AT A TIME ACROSS EVERY PROCESS THAT DRIVES IT.  `_staged` is `stop` / <verb> /
# `start`, and Upgrade World keeps ONE queue for the whole server: `stop` empties
# it, the verb stages into it, `start` runs what is there.  MEASURED in the
# Ulfsland staging server's own log, 2026-10-05, with two builds against it:
#
#   13:02:41 stop                                        (run A)
#   13:02:41 objects_remove id=Beech_small1 ... -> "Removing 1 object."
#   13:02:42 stop                                        (run B: A's staged op is GONE)
#   13:02:42 objects_remove id=FirTree_oldLog,... -> "Removing 4 objects."
#   13:02:43 start -> "Removed 4 ..." and nothing of A's
#   13:02:43 objects_count id=Beech_small1 ... -> "Beech_small1: 1"
#
# Run A's postcondition then read the census count back, `want 0, got 1`, and
# six road_clear units were refused by it -- each failing record within a second
# of the other run's.  So the bracket and the settle that follows it are one
# critical section, held from `stop` until the postcondition has been measured,
# under an `flock` keyed on the server's own endpoint (two worlds on one host
# have two ports and do not wait on each other).  A holder that dies drops it.
# The run-level lock in `pipeline.py` (WRITER_LOCK_DEPENDS_ON) is what stops two
# BUILDS; this is what keeps an ad-hoc tool honest beside one.
# NEUTER `_STAGED_LOCK_MODE = "off"`: the bracket is unprotected again.
STAGED_LOCK_DEPENDS_ON = ("one_staged_queue_per_server",)
_STAGED_LOCK_MODE = "exclusive"     # exclusive | off
# Longer than any staged op's own settle, so waiting is the normal answer to a
# neighbour and a refusal means the neighbour is wedged.
STAGED_LOCK_WAIT_S = 1800.0
_STAGED_LOCK_DIR: Path | None = None    # tests; default is the temp dir

def blob_reader(store):
    """A `read(sha) -> bytes` callable from either legitimate carrier.

    Two callers share this module's executors and they hold DIFFERENT blob
    objects: the replay driver holds a `BlobStore` (`.read`) because it is
    decoupled from the writer, and `live.py`'s `LiveBuilder` holds a
    `writer.Ledger` (`.read_blob`) because it is also appending.  MEASURED by
    SettleBuild mid-build: decoupling the replay side without widening this
    raised `AttributeError: 'Ledger' object has no attribute 'read'` on EVERY
    live `terrain_write`, for every agent.  Both carriers are legitimate, so
    the function takes either rather than the callers converging on one.
    """
    read = getattr(store, "read", None) or getattr(store, "read_blob", None)
    if read is None:
        raise LedgerError(
            f"{type(store).__name__} carries neither `read` nor `read_blob`; "
            f"a blob source is required to materialise a terrain write")
    return read

# A `-detailed` listing is not banned, it is BOUNDED.  MEASURED by
# SiteFinish: a 39-row / ~4.4 KB reply desynchronised the RCON CLIENT and
# deadlocked the console sink.  `RconPeer.TryReceive` parses ONE packet out
# of a 4096-byte buffer and then CLEARS it, so an oversized reply is parsed
# against a zero-padded tail and the stream is poisoned FOR THE NEXT CALLER
# -- RoadNet's run died inside `Rcon.connect()` before sending anything,
# inheriting another agent's desync.  The binding limit is the CLIENT's
# 4096-byte buffer, not the server's 4050-byte payload cap, and the server
# ran the query fine.  Half the buffer is the working budget; at ~110 bytes
# per row that is 18 rows.
MAX_DETAILED_ROWS = 18

# Below this the disc cannot usefully be quartered again.
MIN_DETAILED_RADIUS_M = 0.25


def bounded_detailed(srv, prefab: str, x: float, y: float, z: float,
                     radius: float, *, strict: bool = False) -> tuple[str, int, list]:
    """`findObjects -detailed` over a disc, subdivided until every reply fits.

    Counts with the cheap `objects_count` FIRST, and quarters the disc until
    each leaf holds at most `MAX_DETAILED_ROWS`.  Returns the concatenated
    listings, the number of leaves queried, and any disc that could not be
    made small enough -- which is reported rather than sent, because "I could
    not measure it" is not "it is fine" and a desynced stream costs the next
    agent their window, not this one.

    In code rather than in a docstring on purpose: a rule about reply size is
    a rule the fourth agent breaks.
    """
    # Deduplicated by ZDO id: the quadrant discs deliberately OVERLAP (each
    # carries its quadrant's half-diagonal so the union cannot leave a gap
    # between them), so the same object is listed by more than one leaf.
    # Returning the raw concatenation would make a row count read as a
    # census, and someone would eventually count it.
    seen_ids: set[str] = set()
    out: list[str] = []
    unlisted: list[dict] = []
    leaves = 0
    stack = [(x, z, radius)]
    while stack:
        cx, cz, r = stack.pop()
        n, _ = srv.count(prefab, cx, cz, r)
        if n == 0:
            continue
        if n <= MAX_DETAILED_ROWS:
            leaves += 1
            reply = srv.command(
                f"findObjects -prefab {prefab} -near {cx:.2f} {y:.2f} "
                f"{cz:.2f} {r:.2f} -detailed")
            if strict:
                declared = FOUND_RE.search(reply)
                rows = [line for line in reply.splitlines() if "-Prefab:" in line]
                if declared is None or int(declared.group(1)) != len(rows):
                    raise Drift("Incomplete detailed spawn census; refusing to risk duplicates")
            for line in reply.splitlines():
                m = OBJECT_ID_RE.search(line)
                key = m.group(1) if m else line.strip()
                if key and key not in seen_ids:
                    seen_ids.add(key)
                    out.append(line.strip())
            continue
        if r <= MIN_DETAILED_RADIUS_M:
            unlisted.append({"centre": [cx, cz], "radius_m": r, "rows": n})
            continue
        # Quarter it: four discs at the quadrant centres, each with a radius
        # that still covers its corner (half-diagonal), so the union cannot
        # leave a gap between them.
        h = r / 2.0
        cover = h * 1.4143
        for dx, dz in ((-h, -h), (-h, h), (h, -h), (h, h)):
            stack.append((cx + dx, cz + dz, cover))
    return "\n".join(out), leaves, unlisted


def chain_report(path: Path) -> dict:
    """Walk the ledger in FILE ORDER and report its integrity as DATA.

    Local to the replay side on purpose: `writer.Ledger` raises when the
    chain is broken, because appending to a damaged log is a different
    decision from replaying one, and a replay needs the FACTS about the
    damage rather than an exception.  It reads only `schema.digest`, so it
    does not depend on how the writer chooses to expose this.

    FILE POSITION IS THE ORDER.  MEASURED tonight: three concurrent appends
    raced inside the writer's read-head-compute-prev-write window, two
    branches were written carrying the same `prev`, and seqs 43-46 each
    appear TWICE.  So `seq` is an advisory LABEL from the fork onward and the
    only total order the artefact has is the order its lines were written in
    -- which is also the true causal order here.
    """
    records: list[dict] = []
    if path.exists():
        for raw in path.read_text("utf-8").splitlines():
            raw = raw.strip()
            if raw:
                records.append(json.loads(raw))

    # A fork is documented by a record that NAMES IT CHECKABLY.  Either
    # carrier is accepted -- a first-class `chain_reset` op, or any op whose
    # params carry the three fields -- so the writer side can register a new
    # op or not, as it prefers.  What is NOT accepted is a marker that merely
    # mentions a fork: "a note whose text contains the word fork" documents
    # nothing, cannot be checked against the file, and is precisely the
    # laundering mechanism a confession has to rule out.  The digests are
    # verified against what the file actually holds at that offset below.
    documented: dict[int, dict] = {}
    for rec in records:
        p = rec.get("params") or {}
        if not isinstance(p, dict):
            continue
        if {"broken_at_line", "expected_prev", "actual_prev"} <= set(p):
            documented[int(p["broken_at_line"])] = p

    head = schema.GENESIS_PREV
    forks: list[dict] = []
    seen: dict = {}
    for i, rec in enumerate(records):
        claimed = rec.get("prev")
        if claimed != head:
            reset = documented.get(i)
            # A reset is a confession and it has to be checkable: one whose
            # stated digests do not match what the file actually holds at
            # that offset would turn a detectable fork into a clean lie.
            ok = bool(reset
                      and reset.get("expected_prev") == claimed
                      and reset.get("actual_prev") == head)
            forks.append({"line": i, "seq": rec.get("seq"),
                          "actor": rec.get("actor"), "op": rec.get("op"),
                          "ts": rec.get("ts"), "declared_prev": claimed,
                          "actual_prev": head, "documented": ok,
                          "reset_present": bool(reset)})
        seen.setdefault(rec.get("seq"), []).append(i)
        head = schema.digest(rec)

    return {"records": records, "count": len(records), "head": head,
            "forks": forks,
            "duplicate_seqs": {s: ls for s, ls in seen.items() if len(ls) > 1}}


class BlobStore:
    """Content-addressed payload reads, verified on the way out."""

    def __init__(self, path: Path):
        self.path = Path(path)

    def read(self, sha: str) -> bytes:
        target = self.path / sha
        if not target.exists():
            raise LedgerError(
                f"blob {sha} is referenced by the ledger and missing from "
                f"{self.path}. The replay cannot reproduce that operation and "
                f"will not guess at a substitute.")
        data = target.read_bytes()
        import hashlib
        got = hashlib.sha256(data).hexdigest()
        if got != sha:
            raise LedgerError(
                f"blob {sha} digests to {got}: the stored payload has been "
                f"modified. Refusing to replay it.")
        return data



# --------------------------------------------------------------------------
# Drift
# --------------------------------------------------------------------------

class Drift(RuntimeError):
    """The world or the environment is not the one the ledger was recorded
    against.  Always fatal; never repaired."""


def compare_manifest(recorded: dict, live: dict) -> list[dict]:
    """Every difference that matters, classified by whether it is fatal.

    FATAL means replaying would build something other than what the log says.
    ADVISORY means the difference is real and recorded but cannot change the
    bytes that land in the world.
    """
    out: list[dict] = []

    def cmp(field: str, level: str, why: str, a=None, b=None):
        a = recorded.get(field) if a is None else a
        b = live.get(field) if b is None else b
        if a != b:
            out.append({"field": field, "level": level, "recorded": a,
                        "live": b, "why": why})

    cmp("world", "fatal", "a replay pointed at a different world would build "
                          "into someone else's save")
    cmp("seed_name", "fatal", "every TCData delta in this ledger is relative "
                              "to this seed's generated heights")
    cmp("seed", "fatal", "same, numerically")
    cmp("world_gen_version", "fatal",
        "WorldGenerator output is versioned; a different generator makes the "
        "same delta land at a different absolute height")
    cmp("world_version", "advisory",
        "the save format version; it does not change generated terrain, but a "
        "large jump means a game update nobody validated the mod set against")
    cmp("game_build_anchor", "fatal",
        "the mod set was validated against this build; hostops' start gate "
        "refuses a mismatch for the same reason")

    rec_mods, live_mods = recorded.get("mods", {}), live.get("mods", {})
    if not rec_mods.get("measured"):
        out.append({"field": "mods", "level": "fatal",
                    "recorded": "NOT MEASURED", "live": live_mods.get("digest"),
                    "why": "the ledger header was written without hashing the "
                           "plugin set, so 'the same mods' cannot be asserted. "
                           "Not measured is not the same as no drift."})
    elif rec_mods.get("digest") != live_mods.get("digest"):
        a = {m["path"]: m.get("sha256") for m in rec_mods.get("dlls", [])}
        b = {m["path"]: m.get("sha256") for m in live_mods.get("dlls", [])}
        out.append({
            "field": "mods", "level": "fatal",
            "recorded": rec_mods.get("digest"), "live": live_mods.get("digest"),
            "removed": sorted(set(a) - set(b)),
            "added": sorted(set(b) - set(a)),
            "changed": sorted(k for k in set(a) & set(b) if a[k] != b[k]),
            "why": "ZoneSystem::PlaceLocations runs whatever locations the "
                   "loaded mods registered, so a different mod set generates "
                   "different POIs under the same seed -- and a pad solved "
                   "with a clearance to a location that no longer exists (or "
                   "now does) is a pad that deletes location content"})

    # Modifiers are NEVER in the save: `ZoneSystem::Save` strips every key
    # resolving to a named `GlobalKeys` member before writing, and
    # `SetStartingGlobalKeys` re-derives them each boot from the launch args.
    # So they can only be compared as OBSERVATIONS, and they are fatal because
    # `resources_muchmore` and `portals_casual` change what the built world
    # MEANS even when every coordinate matches: a road justified by hauling
    # ore is a different road in a world where ore teleports.
    rec_mod = (recorded.get("modifiers") or {})
    live_mod = (live.get("modifiers") or {})
    if rec_mod.get("modifiers") is None:
        out.append({"field": "modifiers", "level": "fatal",
                    "recorded": "NOT MEASURED",
                    "live": live_mod.get("modifiers"),
                    "why": "the header recorded no modifier set, so the "
                           "replay cannot assert the world means the same "
                           "thing. An empty global-key list in a save is "
                           "CORRECT and is not evidence of no modifiers."})
    elif sorted(rec_mod["modifiers"]) != sorted(live_mod.get("modifiers") or []):
        out.append({"field": "modifiers", "level": "fatal",
                    "recorded": rec_mod.get("modifiers"),
                    "recorded_source": rec_mod.get("modifiers_source"),
                    "live": live_mod.get("modifiers"),
                    "live_source": live_mod.get("modifiers_source"),
                    "why": "SERVER_ARGS no longer produce the same modifier "
                           "set; portals_casual alone decides whether ore "
                           "travels through a portal (GlobalKeys 35, read by "
                           "Inventory::IsTeleportable)"})

    rec_tool = recorded.get("tool", {})
    live_tool = live.get("tool", {})
    if rec_tool.get("commit") != live_tool.get("commit"):
        out.append({"field": "tool.commit", "level": "advisory",
                    "recorded": rec_tool.get("commit"),
                    "live": live_tool.get("commit"),
                    "why": "replay re-sends recorded wire strings, so the "
                           "current tool version does not change what lands; "
                           "it matters only if you re-derive"})
    if rec_tool.get("dirty"):
        out.append({"field": "tool.dirty", "level": "advisory",
                    "recorded": True, "live": live_tool.get("dirty"),
                    "why": "the ledger was produced by an uncommitted tree, so "
                           "the generator of these operations cannot be "
                           "reconstructed from the commit alone"})
    if rec_tool.get("schema_version") != schema.SCHEMA_VERSION:
        out.append({"field": "schema_version", "level": "fatal",
                    "recorded": rec_tool.get("schema_version"),
                    "live": schema.SCHEMA_VERSION,
                    "why": "the ledger was written against a different schema; "
                           "field meanings may have moved"})
    return out


# --------------------------------------------------------------------------
# Server surface
# --------------------------------------------------------------------------

class Server:
    """RCON + console, with the bounded-question rule enforced here rather
    than remembered at the callsite."""

    def __init__(self, dry: bool = False):
        self.dry = dry
        self.rc = None
        self.sent: list[str] = []

    def __enter__(self) -> "Server":
        if not self.dry:
            from rcon import Rcon  # noqa: PLC0415  -- terraform/rcon.py
            self.rc = Rcon(timeout=30.0)
            self.rc.connect()
        return self

    def __exit__(self, *_exc) -> None:
        if self.rc:
            self.rc.close()

    def probe(self) -> float:
        """Liveness.  `players` is 8 bytes and 32-35 ms, and a reply proves the
        main thread ran a frame.  The log proves nothing inside 600 s."""
        if self.dry:
            return 0.0
        return self.rc.probe()

    def command(self, cmd: str) -> str:
        self.sent.append(cmd)
        if self.dry:
            return "(dry run)"
        return self.rc.command(cmd)

    def console(self, cmd: str, settle: float = 2.0) -> list[str]:
        self.sent.append(cmd)
        if self.dry:
            return []
        from console import run_console  # noqa: PLC0415
        return run_console(self.rc, cmd, settle=settle)

    # CHEATS_DEPENDS_ON: THIS SERVER PROCESS'S OWN `Terminal.m_cheat` FLAG.
    #
    # Every Upgrade World verb this ledger emits -- `zones_generate`,
    # `zones_restore`, `objects_count`, `objects_remove`, `stop`, `start` --
    # is registered with `IsCheat = true`.  MEASURED 2026-09-23 by
    # disassembling the deployed `UpgradeWorld.dll` 1.82: `Helper::Command`
    # constructs `Terminal.ConsoleCommand` with `isCheat` = 1 at IL_0008 for
    # BOTH the ConsoleEvent and the ConsoleEventFailable overload, i.e. for
    # every command the mod registers.  `Terminal.m_cheat` is FALSE in a
    # freshly started server process and is toggled only by `devcommands`.
    #
    # So on any server this toolchain did not already have a human in,
    # `zones_generate` answers "'zones_generate' is not valid in the current
    # context." and `objects_count` prints no `Total:` line at all.  MEASURED
    # on the fresh seed Fresh42, stage 10, first zone: the write returned a
    # successful RCON echo -- `Command 'zones_generate pos=-704,-384 max=32'
    # executed.` -- for a command the game had REFUSED, and only
    # `Server.count`'s "an empty answer is not a zero" stopped the survey
    # from recording 295 generated zones that were never generated.  The
    # session's precondition was satisfied on Ulfsland by a console somebody
    # had typed `devcommands` into long ago; it had never been a declared
    # prerequisite of anything, so a fresh seed could not run stage 10.
    #
    # PROBED, NEVER ASSUMED, BECAUSE `devcommands` IS A TOGGLE.  Sending it
    # unconditionally at session start turns cheats OFF on exactly the
    # servers where they were already on.  The probe is a scoped
    # `objects_count` at the world origin with max=1, which is a cheat
    # command that reads nothing and writes nothing: a `Total:` line means
    # they are on, "not valid in the current context" means they are off.
    CHEAT_PROBE = "objects_count id=_ZoneCtrl pos=0.00,0.00 max=1.00"
    NOT_VALID = "is not valid in the current context"

    def require_cheats(self) -> dict:
        """Leave this session with `Terminal.m_cheat` TRUE, or refuse."""
        if self.dry:
            return {"cheats": "dry", "toggled": False}
        before = self.console(self.CHEAT_PROBE)
        if not any(self.NOT_VALID in ln for ln in before):
            return {"cheats": "already on", "toggled": False,
                    "probe": before[:2]}
        said = self.console("devcommands")
        after = self.console(self.CHEAT_PROBE)
        if any(self.NOT_VALID in ln for ln in after):
            raise LedgerError(
                "this server's console has cheats OFF and `devcommands` did "
                f"not turn them on (it said {said!r}); every Upgrade World "
                "verb -- zones_generate, objects_count, stop, start -- is "
                "registered IsCheat=true and will be REFUSED BY THE GAME "
                "while still returning a successful RCON echo. Refusing to "
                "open a write session whose writes cannot land.")
        return {"cheats": "enabled by this session", "toggled": True,
                "devcommands_said": said[:2], "probe": after[:2]}

    # VERBS_DEPENDS_ON: WHICH PLUGINS THIS SERVER PROCESS HAS LOADED.
    #
    # THE ELEVENTH INSTANCE OF THE KEY CLASS, AND `require_cheats` ABOVE IS
    # THE ONE IT WAS FOUND IN.  `require_cheats` declares "this session's
    # writes can land" and keys it on `Terminal.m_cheat` alone -- a SUBSET of
    # what that depends on.  `Terminal.TryRunCommand` refuses in TWO ways
    # while `RconProxy` still answers `Command '<cmd>' executed.`:
    #
    #     registered, IsCheat, m_cheat false -> "is not valid in the current
    #                                            context"   <- require_cheats
    #     NOT REGISTERED (plugin absent)     -> "is not a recognized command"
    #                                                        <- THIS
    #
    # MEASURED 2026-09-23, stage 12 on the fresh seed Fresh42: cheats probed
    # ON, and `terraform/flatten.py apply` then returned rc 0 for 13 of 13
    # pads while all 33 of its `spawn_object _TerrainCompiler` commands came
    # back `'spawn_object' is not a recognized command.`  Zero terrain moved.
    # `spawn_object` and `deleteObjects` are registered by the
    # `World_Edit_Commands` plugin; Ulfsland's server carries it among 100
    # mods a human installed years ago, and a freshly provisioned server
    # carries three plugins.  It had never been a declared prerequisite of
    # anything -- exactly the shape `devcommands` had.
    #
    # THE PROBE MUST BE INERT AND BOUNDED, AND THE FIRST VERSION WAS NEITHER.
    # MEASURED 2026-09-23 on Fresh42 by running it: a BARE `objects_count`
    # printed the whole world -- `Total: 59380` and ~500 `Console:` lines --
    # which is exactly the main-thread log write `rcon.guard()` exists to
    # refuse, reached by going through `consoleCommand` where that guard does
    # not apply. A precondition check that can wedge the server it is checking
    # is not a precondition check. So every probe is the REAL VERB IN A
    # SCOPED, INERT FORM: a radius of 1 m at the world origin, or the verb's
    # own argument error.
    #
    # AND ONLY THE VERBS THAT GO THROUGH THE CONSOLE ARE PROBED HERE, because
    # only those can be refused by `Terminal` while the socket says otherwise.
    # `deleteObjects`, `save` and `players` are NATIVE `ValheimRcon` verbs
    # sent with `rc.command()` (see terraform/flatten.py: `deletes` go through
    # `rc.command`, `commands` through `run_console`) -- MEASURED on the same
    # server the same minute: `consoleCommand deleteObjects` answered
    # `Unknown command 'deleteObjects'` while `deleteObjects -zone ...` over
    # the native path answered `No objects found matching the provided
    # criteria.` Probing a native verb through the console reports a missing
    # plugin for a verb that works, which is the same defect pointed the other
    # way.
    VERB_PROBES = {
        "spawn_object": "spawn_object",
        "zones_generate": "zones_generate pos=0,0 max=1",
        "zones_restore": "zones_restore pos=0,0 max=1",
        "objects_count": "objects_count id=_ZoneCtrl pos=0.00,0.00 max=1.00",
        "objects_remove": "objects_remove",
    }
    # Which plugin registers what, so a refusal names the FIX and not just
    # the symptom.  MEASURED by listing both servers' plugin directories:
    # Ulfsland has 100, a freshly provisioned server has three.
    VERB_PLUGIN = {"spawn_object": "World_Edit_Commands",
                   "zones_generate": "Upgrade_World",
                   "zones_restore": "Upgrade_World",
                   "objects_count": "Upgrade_World",
                   "objects_remove": "Upgrade_World"}

    def require_verbs(self, verbs: Sequence[str] | None = None) -> dict:
        """Leave this session knowing every verb it emits is REGISTERED.

        Returns the per-verb reading.  Raises `LedgerError` naming the missing
        verbs AND the plugins that register them, because "unrecognised" with
        no plugin name is an instruction to go and find out.
        """
        if self.dry:
            return {"verbs": "dry", "missing": []}
        from console import (UnrecognizedVerb,  # noqa: PLC0415
                             unrecognized_verbs)
        want = tuple(verbs) if verbs is not None else tuple(self.VERB_PROBES)
        seen: dict[str, str] = {}
        missing: list[str] = []
        for verb in want:
            try:
                out = self.console(self.VERB_PROBES.get(verb, verb))
            except UnrecognizedVerb:
                # `run_console` already refused it; that IS the reading.
                missing.append(verb)
                seen[verb] = "NOT RECOGNIZED"
                continue
            # Read the slice directly as well, so this probe does not depend
            # on WHICH of the two paths reported the refusal.
            if unrecognized_verbs(out):
                missing.append(verb)
                seen[verb] = "NOT RECOGNIZED"
            else:
                seen[verb] = (out[0][:60] if out else "registered (no output)")
        if missing:
            plugins = sorted({self.VERB_PLUGIN.get(v, "?") for v in missing})
            raise LedgerError(
                f"this server does not know {missing}: the Terminal answers "
                f"'is not a recognized command' / 'Unknown command' while the "
                f"RCON socket still returns a successful echo, so every "
                f"command using them would be recorded as done and would move "
                f"nothing. The plugin(s) that register them are {plugins} and "
                f"this server has not loaded them. Refusing to open a write "
                f"session whose writes cannot land.")
        return {"verbs": seen, "missing": []}

    def console_echo(self, cmd: str) -> str:
        """Send a console command and CONFIRM IT FROM THE SOCKET REPLY.

        This is the transport for anything whose OUTPUT we do not need --
        `spawn_object` above all -- and it is what `terraform/place.py` has
        used all along.

        WHY NOT `run_console`: that greps the CONTAINER LOG for the command's
        own echo, and MEASURED by SettleBuild, container log lines are
        TRUNCATED at ~150 characters -- a `Command completed: consoleCommand`
        line was cut mid-word at 153.  A batch is up to 3,600 characters of
        joined commands, so its echo CANNOT appear intact, `slice_for` raises
        `OutputNotFound`, and the run aborts AFTER the pieces have landed.  A
        successful placement then reads as a failure and a half-built
        building is left standing.  At one command per trip the same path
        costs 612 round trips for one house and 19,203 for the world.

        The reply comes over the socket, is not subject to the log cap, and
        is compared BYTE-FOR-BYTE -- which is strictly stronger than a log
        grep, because a mismatch also detects a desynchronised stream rather
        than merely a missing line.
        """
        self.sent.append(cmd)
        if self.dry:
            return "(dry run)"
        from rcon import BRIDGE  # noqa: PLC0415
        want = f"Command '{cmd}' executed."
        reply = self.rc.command(BRIDGE + cmd).strip()
        if reply != want:
            raise LedgerError(
                f"console command NOT CONFIRMED. Sent {len(cmd)}B; reply "
                f"{len(reply)}B: {reply[:300]!r}\n"
                f"The command may or may not have run, so nothing is assumed "
                f"about the world here -- the op's postcondition is what "
                f"decides, and this stops before it is measured.")
        return reply

    @staticmethod
    def _count_command(ident: str, x: float, z: float, radius: float,
                       ignore: str = "_*") -> str:
        """Scoped `objects_count`.  `ident='*'` is allowed only inside a small
        radius: an unbounded star over a generated zone is the question whose
        ANSWER is long, and it wedges the console sink."""
        if ident == "*" and radius > 40.0:
            raise LedgerError(
                f"refusing `objects_count id=*` over a {radius:g} m radius: a "
                f"freshly generated zone answers Total: 6149 followed by one "
                f"line per prefab, straight to the console sink, and that is "
                f"what wedged the server's stdout. Scope to named prefabs.")
        # MEASURED by Crossings on the first real emit: an EMPTY `ignore=`
        # is not "no filter", it is an empty id -- the console answers
        # `Error: Entity id  not recognized.` and prints no Total, so the
        # count correctly refuses and the whole op aborts on a command that
        # was malformed rather than on a world that was wrong.  The token has
        # to be absent, not empty.
        # AND THE FILTER MUST NEVER MASK THE THING BEING COUNTED.  MEASURED
        # by RoadBuild on 16 built T3 zones: `objects_count _TerrainCompiler
        # ... ignore=_*` answers 0 at every zone centre while the same query
        # with no ignore answers 1 -- because `_TerrainCompiler` matches the
        # default `_*` glob.  A `prefab_count` check on any underscore prefab
        # therefore reported terrain that is demonstrably on disk as absent,
        # and every future `_ZoneCtrl` check had the same hole waiting.
        #
        # Dropped only for a CONCRETE id: `ident="*"` with `ignore="_*"` is
        # the deliberate "everything except the engine's own objects" query
        # and must keep its filter.
        if ignore and "*" not in ident and "," not in ident:
            import fnmatch  # noqa: PLC0415
            if any(fnmatch.fnmatchcase(ident, pat.strip())
                   for pat in str(ignore).split(",") if pat.strip()):
                ignore = ""
        parts = [f"objects_count id={ident}"]
        if ignore:
            parts.append(f"ignore={ignore}")
        parts.append(f"pos={x:.2f},{z:.2f} max={radius:.2f}")
        return " ".join(parts)

    def _count_result(self, lines: list[str]) -> tuple[int, dict[str, int]]:
        text = "\n".join(lines)
        total = TOTAL_RE.search(text)
        if not total:
            if self.dry:
                return -1, {}
            raise LedgerError(
                f"objects_count printed no Total line; console said {lines!r}. "
                f"An empty answer is not a zero -- that is how a removal gets "
                f"aimed at nothing -- so this is a stop, not a 0.")
        return int(total.group(1)), {n: int(c) for n, c in
                                     COUNT_LINE_RE.findall(text)
                                     if n != "Total"}

    def count(self, ident: str, x: float, z: float, radius: float,
              ignore: str = "_*") -> tuple[int, dict[str, int]]:
        """One scoped count; an absent Total remains UNKNOWN, never zero."""
        cmd = self._count_command(ident, x, z, radius, ignore)
        return self._count_result(self.console(cmd))

    def count_many(self, queries: Sequence[tuple[str, float, float, float, str]]
                   ) -> list[tuple[int, dict[str, int]]]:
        """Measure independent counts in order, sharing only their log settle.

        Small groups of distinct concrete-prefab queries have bounded replies.
        Wildcards, compound ids, long commands and duplicate rendered queries
        keep their individual reads; no observation is cached or deduplicated.
        All query guards run before the first request in this group is sent.
        """
        commands = [self._count_command(*query) for query in queries]
        if self.dry or not commands:
            return [self.count(*query) for query in queries]
        from console import (COUNT_BATCH_MAX, count_query_batchable,  # noqa: PLC0415
                             run_count_queries)
        results = []
        pending = []
        pending_cmds = []

        def flush():
            if len(pending) == 1:
                results.append(self.count(*pending[0]))
            elif pending:
                self.sent.extend(pending_cmds)
                outputs = run_count_queries(self.rc, pending_cmds)
                results.extend(self._count_result(out) for out in outputs)
            pending.clear()
            pending_cmds.clear()

        for query, cmd in zip(queries, commands):
            if not count_query_batchable(cmd):
                flush()
                results.append(self.count(*query))
                continue
            if len(pending) == COUNT_BATCH_MAX or cmd in pending_cmds:
                flush()
            pending.append(query)
            pending_cmds.append(cmd)
        flush()
        return results


def restart_and_wait(world: str, timeout: float = 300.0) -> dict:
    """The mandatory preamble on a freshly created world.

    Creation boots take `ZNet::LoadOldWorld`, so ValheimRcon's listener is
    never started.  One restart writes the chunked save and the next boot
    binds.  Readiness is proved by a `players` reply, not by a log line.
    """
    from rcon import CONTAINER, Rcon  # noqa: PLC0415
    t0 = time.time()
    subprocess.run(["docker", "restart", CONTAINER], check=True,
                   capture_output=True, text=True, timeout=180)
    deadline = time.time() + timeout
    last = ""
    while time.time() < deadline:
        try:
            with Rcon(timeout=10.0) as rc:
                rtt = rc.probe()
                return {"restarted": True, "rcon_rtt_s": round(rtt, 3),
                        "waited_s": round(time.time() - t0, 1),
                        "proof": "players reply -- the main thread ran a frame"}
        except Exception as exc:  # noqa: BLE001 -- the port is simply not up yet
            last = f"{type(exc).__name__}: {exc}"
            time.sleep(5.0)
    raise Drift(f"RCON never bound within {timeout:g}s after a restart of "
                f"{CONTAINER}; last error {last}. On a world created this "
                f"session this is EXPECTED before the first restart and a "
                f"real failure after it.")


# --------------------------------------------------------------------------
# Expectation checks
# --------------------------------------------------------------------------

def _euler_close(a, b, tol_deg: float) -> bool:
    """Two euler triples equal MODULO 360 on each axis.

    Written out because 0 and 360 are the same pose and a plain subtraction
    says they are 360 degrees apart, which would make a correct rotation
    read as a failed one on exactly the axis this check exists for."""
    if len(a) != 3 or len(b) != 3:
        return False
    for u, v in zip(a, b):
        d = abs((u - v) % 360.0)
        if min(d, 360.0 - d) > tol_deg:
            return False
    return True


def check_expect(srv: Server, rec: dict) -> list[dict]:
    """Measure the op's declared postcondition.  Returns one result per check;
    `ok: False` anywhere stops the replay."""
    exp = rec.get("expect") or {}
    results: list[dict] = []

    if "zone_ctrl" in exp:
        # `_ZoneCtrl` is `_`-prefixed, so it must be NAMED: the usual
        # `ignore=_*` would subtract exactly the thing being counted, and an
        # empty `ignore=` is an empty id rather than no filter.
        #
        # PER ZONE, at the zone CENTRE, with max=1.  The earlier form asked
        # one wide `radius + 64` cylinder, which for a 16 m op is an 80 m
        # circle that counts _ZoneCtrl from NEIGHBOURING zones -- so it would
        # have passed for the wrong reason the moment the command worked,
        # which is the defect class this whole project keeps paying for: a
        # check that confidently answers a question it is not measuring.
        # MEASURED by GroundTruth: PlaceZoneCtrl puts the _ZoneCtrl exactly
        # at the zone centre and objects_count's filter is an XZ cylinder, so
        # max=1 is exact and the answer is two lines.
        zones = [tuple(z) for z in rec["params"].get("zones", [])]
        missing = []
        counts = srv.count_many([
            ("_ZoneCtrl", zx * 64.0, zz * 64.0, 1.0, "")
            for zx, zz in zones])
        for (zx, zz), (got, _) in zip(zones, counts):
            if got < 1:
                missing.append([zx, zz])
        results.append({"check": "zone_ctrl", "want": len(zones),
                        "got": len(zones) - len(missing),
                        "ungenerated": missing, "ok": not missing,
                        "why": "one _ZoneCtrl per generated zone, probed at "
                               "each zone centre with max=1 -- exact, and a "
                               "real completion signal for a staged "
                               "operation rather than a sleep"})

    if "zone_ctrl_exact" in exp:
        # `zones_restore`'s OWN postcondition, and a stricter question than
        # `zone_ctrl` above deliberately.  That one passes on `>= 1` per
        # zone, which is the right completion signal for a generate that
        # touches eight zones at once; it is the WRONG one here, because this
        # op exists to turn exactly-zero into exactly-one in a zone that the
        # generate skips, and ">= 1" would also pass on a second stray
        # control object.
        #
        # The disc is drawn at the zone centre and is REFUSED at >= 32 m,
        # which is where a 64 m zone square ends: the census that diagnosed
        # the fault used discs strictly inside each zone precisely so that no
        # neighbour could answer, and a postcondition that reads a
        # neighbour's `_ZoneCtrl` would report the repair as done on a zone
        # nothing was written to.
        c = exp["zone_ctrl_exact"]
        want = int(c.get("count", 1))
        radius = float(c.get("probe_radius_m", 0.0))
        zones = [tuple(z) for z in rec["params"].get("zones", [])]
        if not 0 < radius <= schema.ZONE_INSIDE_MAX_R_M:
            results.append({
                "check": "zone_ctrl_exact", "ok": False, "want": want,
                "probe_radius_m": radius,
                "why": f"probe radius {radius} m is not inside a 64 m zone "
                       f"square (0 < r <= {schema.ZONE_INSIDE_MAX_R_M}); "
                       f"refusing to measure this with a disc that can see "
                       f"another zone's control object"})
        else:
            per = {}
            counts = srv.count_many([
                ("_ZoneCtrl", zx * 64.0, zz * 64.0, radius, "")
                for zx, zz in zones])
            for (zx, zz), (got, _) in zip(zones, counts):
                per[f"{zx},{zz}"] = got
            results.append({
                "check": "zone_ctrl_exact", "want": want, "got": per,
                "probe_radius_m": radius,
                "ok": all(n == want for n in per.values()) or srv.dry,
                "probe": [f"objects_count id=_ZoneCtrl pos={zx * 64:g},"
                          f"{zz * 64:g} max={radius:g}" for zx, zz in zones],
                "why": "EXACTLY one _ZoneCtrl per repaired zone, counted by a "
                       "disc wholly inside that zone's 64 m square so the "
                       "answer is that zone's and nobody else's"})

    if "zone_marked_generated" in exp:
        # THE POSTCONDITION OF AN `empty` MARK, and the only live query that
        # reads the save's generated-zone set.
        #
        # `ZonesGenerate` sets `TargetZones = Ungenerated`, so
        # `Zones.GetZones` hands it only zones NOT in `m_generatedZones`, and
        # the operation PRINTS its selected count when it is QUEUED -- before
        # any `start`, MEASURED: "Generate zones less than 1 meters away from
        # the coordinates 2368,-3328. No player base detection. 1 zones:
        # 85134 skipped by the command."  So re-sending the scoped command
        # and reading that count answers "is this zone in the generated set"
        # directly: 1 means no, 0 means yes.  It is the exact inverse of the
        # reading that diagnosed the fault, which is why it is trusted here.
        #
        # NOTHING IS EXECUTED.  The probe queues and then `stop`s, and the
        # queue is read back with `uw_check` -- because a queued Upgrade
        # World operation sits there waiting for the next `start` ANYBODY
        # sends, and leaving one behind would make a later op do two things.
        zones = [tuple(z) for z in rec["params"].get("zones", [])]
        per, leftover = {}, []
        for zx, zz in zones:
            cx, cz = zx * 64.0, zz * 64.0
            lines = srv.console(f"zones_generate pos={cx:g},{cz:g} max=1")
            m = ZONE_SELECTED_RE.search("\n".join(lines))
            per[f"{zx},{zz}"] = int(m.group(1)) if m else None
            srv.console("stop")
            queue = "\n".join(srv.console("uw_check"))
            if "No operations queued." not in queue:
                leftover.append(queue[:120])
        results.append({
            "check": "zone_marked_generated", "want": 0,
            "got": per, "queue_left_behind": leftover,
            "ok": (all(n == 0 for n in per.values()) and not leftover)
                  or srv.dry,
            "probe": [f"zones_generate pos={zx * 64:g},{zz * 64:g} max=1 "
                      f"(QUEUED ONLY, then stop)" for zx, zz in zones],
            "why": "zones_generate selects only UNGENERATED zones, so a "
                   "selected count of 0 for a scoped probe is the save's "
                   "generated-zone set answering that this zone is now in it"})

    if "objects_count" in exp:
        c = exp["objects_count"]
        got, per = srv.count(c.get("ids", "*"), c["pos"][0], c["pos"][1],
                             float(c["max"]), ignore=c.get("ignore", "_*"))
        tol = int(c.get("tolerance", 0))
        results.append({"check": "objects_count", "want": c["total"],
                        "got": got, "tolerance": tol,
                        "ok": abs(got - int(c["total"])) <= tol,
                        "per_prefab": per})

    if "prefab_count" in exp:
        checks = exp["prefab_count"]
        counts = srv.count_many([
            (c["prefab"], c["pos"][0], c["pos"][1], float(c["max"]), "_*")
            for c in checks])
        for c, (got, _) in zip(checks, counts):
            tol = int(c.get("tolerance", 0))
            results.append({"check": f"prefab_count[{c['prefab']}]",
                            "want": c["count"], "got": got, "tolerance": tol,
                            "ok": abs(got - int(c["count"])) <= tol})

    if "rotation" in exp:
        # A `modify`'s postcondition, AND THE ONLY KIND THAT CAN WORK.  A 180
        # degree yaw moves neither the pivot, nor the footprint, nor the
        # AABB: `objects_count`, `absent`, `prefab_count` and every
        # positional test read IDENTICAL before and after, which is exactly
        # how "349/349 at tolerance 0" was reported over 349 inverted
        # panels.  So the rotation itself is read back off the object's own
        # `findObjects -detailed` line.
        #
        # TRUNCATION IS CHECKED, NOT ASSUMED.  `findObjects -detailed`
        # silently truncates near 4050 bytes -- MEASURED: a disc that
        # declared "Found 35 objects" returned 31 rows.  A truncated reply
        # that happens to contain no row for this pivot is not evidence the
        # rotation is wrong, and it is not evidence it is right either, so
        # the check refuses rather than guessing.
        for c in exp["rotation"]:
            x, y, z = c["pos"]
            r = float(c.get("max", 0.20))
            reply = "" if srv.dry else srv.command(
                f"findObjects -prefab {c['prefab']} -near {x:.2f} {y:.2f} "
                f"{z:.2f} {r:.2f} -detailed")
            declared = FOUND_RE.search(reply)
            rows = [ln for ln in reply.splitlines() if "-Prefab:" in ln]
            want = [round(float(v), 1) for v in c["rotation_deg"]]
            got = []
            for ln in rows:
                m = ROTATION_RE.search(ln)
                if m:
                    got.append([round(float(t), 1)
                                for t in m.group(1).split()])
            intact = (declared is not None
                      and int(declared.group(1)) == len(rows))
            n_want = int(c.get("count", 1))
            ok = (srv.dry
                  or (intact and len(rows) == n_want
                      and sum(1 for g in got
                              if _euler_close(g, want,
                                              float(c.get("tolerance_deg",
                                                          1.0))))
                      == int(c.get("matching", n_want))))
            results.append({
                "check": f"rotation[{c['prefab']}]", "want": want,
                "got": got, "rows": len(rows),
                "declared": None if declared is None else int(declared.group(1)),
                "reply_intact": intact, "ok": ok})

    if "absent" in exp:
        # A retire's postcondition.  Counting to zero is the ONLY honest proof
        # a demolition happened: `deleteObjects` echoes a line per object, so
        # a reply that looks empty is indistinguishable from a reply that was
        # truncated.
        checks = exp["absent"]
        counts = srv.count_many([
            (c["prefab"], c["pos"][0], c["pos"][1], float(c["max"]), "_*")
            for c in checks])
        for c, (got, _) in zip(checks, counts):
            results.append({"check": f"absent[{c['prefab']}]", "want": 0,
                            "got": got, "ok": got == 0})

    if "terrain_compiler" in exp:
        # One compiler per zone, counted at the zone centre inside a radius
        # smaller than half a zone so neighbours cannot leak in.
        entries = rec["params"]["entries"]
        counts = srv.count_many([
            ("_TerrainCompiler", *entry["centre"], 31.0, "")
            for entry in entries])
        for entry, (got, _) in zip(entries, counts):
            results.append({"check": f"terrain_compiler{entry['zone']}",
                            "want": 1, "got": got, "ok": got == 1,
                            "why": "Heightmap::GetAndCreateTerrainCompiler "
                                   "returns the FIRST compiler in a zone, so 2 "
                                   "means one of them is dead weight and the "
                                   "terrain on screen is not the terrain "
                                   "written"})

    if "tag_readback" in exp:
        # COUNT BEFORE YOU LIST.  MEASURED by SiteFinish: a `-detailed`
        # listing of 39 rows / ~4.4 KB desynchronised the RCON client AND
        # deadlocked the console sink -- `RconPeer.TryReceive` parses ONE
        # packet out of a 4096-byte buffer and then clears it, so an
        # oversized reply is parsed against a zero-padded tail and the stream
        # is poisoned for the NEXT caller; `docker restart` then timed out at
        # 180 s because the process could not be signalled.
        #
        # A 3 m radius is not a row bound: in a dense build a single prefab
        # can have twenty pieces inside it.  So the row count is measured
        # with the cheap `objects_count` first, the radius is tightened once,
        # and if it still cannot be listed safely this check FAILS rather
        # than sending the query -- "I could not measure it" is not "it is
        # fine", and a wedged server costs everyone the token.
        p = rec["params"]
        x, y, z = p["pos"]
        tag = p["tag"]
        listed, leaves, unlisted = bounded_detailed(
            srv, p["prefab"], x, y, z, 3.0)
        results.append({
            "check": "tag_readback", "want": tag, "leaves": leaves,
            "unlisted_discs": unlisted,
            "ok": (not unlisted and tag in listed) if not srv.dry else True,
            "got": listed[:400],
            "why": "spawn_object goes through consoleCommand, whose reply is "
                   "a fixed echo, so the tag is read back FROM THE WORLD or "
                   "not at all -- over a disc subdivided until every listing "
                   "fits well inside the client's 4096-byte buffer"})

    if not results:
        results.append({"check": "none", "ok": False,
                        "why": "the op declared an `expect` this driver cannot "
                               "measure; refusing to call it verified"})
    return results


# --------------------------------------------------------------------------
# Guards for non-idempotent ops
# --------------------------------------------------------------------------

def already_present(srv: Server, rec: dict) -> tuple[bool, dict]:
    """Is the op's output already in the world?

    This is what makes a resume safe for `spawn`, `spawn_plan` and `portal`,
    which DUPLICATE when re-run.  It is a measurement; when it cannot measure,
    the caller stops rather than risking a double-built house.
    """
    op, p = rec["op"], rec["params"]
    if op in ("spawn", "portal"):
        x, y, z = p["pos"]
        # MEASURED THE HARD WAY during the round-trip proof: a 2.0 m guard
        # radius saw the portal 2.0 m away as "this op's output already
        # present" and SKIPPED the second end of the pair.  The world then
        # held one portal of a pair -- the exact defect the pair invariant
        # exists to prevent -- and the replay refused at the next
        # postcondition.  The guard must be tighter than the closest spacing
        # between two objects of the same prefab, and since `spawn_object`
        # places at an EXACT position, the honest radius is an epsilon around
        # that position, not a neighbourhood.
        radius = float(p.get("guard_radius_m", GUARD_EPS_M))
        got, _ = srv.count(p["prefab"], x, z, radius)
        return got >= 1, {"probe": f"{p['prefab']} within {radius:g} m of "
                                   f"the recorded position",
                          "count": got}
    if op == "spawn_plan":
        a = p["anchor"]
        # Scope to the plan's own most common prefab: an id=* count at a built
        # site is the long answer that wedges the sink.
        prefab, want = max(p["prefabs"].items(), key=lambda kv: kv[1])
        reach = float(p.get("reach_m", 40.0))
        got, _ = srv.count(prefab, a["x"], a["z"], reach)
        return got >= want, {"probe": f"{prefab} within {reach:g} m of anchor",
                             "count": got, "want": want}
    return False, {"probe": "none"}


def north_spawn_rows(wire):
    """Decode the original source commands, not a reconstructed plan."""
    import shlex
    rows = []
    for command in wire:
        bits = shlex.split(command)
        if len(bits) < 2 or bits[0] != "spawn_object":
            raise Drift("North geometry contains a non-spawn command")
        values = dict(v.split("=", 1) for v in bits[2:] if "=" in v)
        z, x, y = map(float, values["pos"].split(","))
        ry, rx, rz = map(float, values["rot"].split(","))
        rows.append(dict(prefab=bits[1], pos=[x, y, z], rot=[rx, ry, rz]))
    return rows


def reconcile_north_spawns(srv, rec):
    """One-to-one live pose census; return ONLY missing source wire lines.

    Subset execution records retain the immutable full source blob separately.
    Peer geometry permits legitimate dock/lighthouse overlap, never unplanned
    extras. Neither an applied ledger flag nor a coarse guard authorizes a skip.
    """
    from blueprints.to_rcon_plan import euler_to_quat, quat_angle_between
    own = north_spawn_rows(rec["wire"])
    geometry = rec.get("meta", {}).get("north_geometry") or own
    pending, used = [], {}
    # Every source row must belong to the frozen terminal geometry.
    if any(not any(all(row[k] == peer[k] for k in ("prefab", "pos", "rot"))
                   for peer in geometry) for row in own):
        raise Drift("North record differs from its source terminal geometry")
    probes = []
    for check in rec["expect"].get("prefab_count", []):
        prefab, (x, z), radius = check["prefab"], check["pos"], float(check["max"])
        count, _ = srv.count(prefab, x, z, radius)
        text, _, unread = bounded_detailed(srv, prefab, x, 30.0, z, radius,
                                           strict=True)
        if unread:
            raise Drift(f"North {prefab} census cannot be read completely: {unread}")
        actual = []
        for line in text.splitlines():
            if "-Prefab:" not in line:
                continue
            oid = OBJECT_ID_RE.search(line)
            position = re.search(r"Position:\s*\(([-\d.eE+ ]+)\)", line)
            rotation = ROTATION_RE.search(line)
            if not oid or not position or not rotation:
                raise Drift(f"North saved pose is unreadable: {line}")
            pos = [float(v) for v in position.group(1).split()]
            rot = [float(v) for v in rotation.group(1).split()]
            if len(pos) != 3 or len(rot) != 3:
                raise Drift("North census pose does not have three axes")
            if math.hypot(pos[0]-x, pos[2]-z) <= radius+0.01:
                actual.append((oid.group(1), pos, euler_to_quat(*rot)))
        if len(actual) != count:
            raise Drift(f"North {prefab}: count {count} != listed poses {len(actual)}")
        allowed = [r for r in geometry if r["prefab"] == prefab
                   and math.hypot(r["pos"][0]-x, r["pos"][2]-z) <= radius+0.01]
        available = set(range(len(allowed)))
        for oid, pos, quat in actual:
            choices = []
            for k in available:
                row = allowed[k]
                floating = row.get("floating", False)
                distance = math.dist(pos, row["pos"])
                matches = (math.hypot(pos[0]-row["pos"][0], pos[2]-row["pos"][2]) <= 2.0
                           and abs(pos[1]-row["pos"][1]) <= 2.0
                           and quat_angle_between(quat, euler_to_quat(0, row["rot"][1], 0)) <= 15.0
                           if floating else distance <= 0.05
                           and quat_angle_between(quat, euler_to_quat(*row["rot"])) <= 2.0)
                if matches:
                    choices.append((distance, k))
            if not choices:
                raise Drift(f"North undesired/duplicate {prefab} {oid} at {pos}; no building is deleted")
            _, k = min(choices)
            available.remove(k)
            row = allowed[k]
            identity = (row["prefab"], tuple(row["pos"]), tuple(row["rot"]))
            used[identity] = used.get(identity, 0) + 1
        probes.append(dict(prefab=prefab, count=count, authorized=len(allowed)))
    for command, row in zip(rec["wire"], own):
        floating = any(peer.get("floating") and peer["prefab"] == row["prefab"]
                       and peer["pos"] == row["pos"] for peer in geometry)
        probe = dict(op="spawn", params=dict(prefab=row["prefab"], pos=row["pos"],
                                             guard_radius_m=6.0 if floating else GUARD_EPS_M))
        present, _ = already_present(srv, probe)
        identity = (row["prefab"], tuple(row["pos"]), tuple(row["rot"]))
        matched = used.get(identity, 0) > 0
        if matched:
            used[identity] -= 1
        # The XZ-only guard is corroborated by the full position/rotation census.
        if matched and not present:
            raise Drift("North live presence changed during reconciliation")
        if not matched:
            pending.append(command)
    return pending, probes


# --------------------------------------------------------------------------
# Executors
# --------------------------------------------------------------------------

def send_wire(srv: Server, wire: list[str]) -> list:
    """Send a record's literal commands, each by the transport its verb needs.

    THE BUILD PATH AND THE REPLAY PATH BOTH CALL THIS, and that is the point:
    if building used one transport and replaying another, the ledger would be
    a faithful record of commands that were never sent the way they are
    replayed, and the difference would not show up until a regeneration.
    """
    replies = []
    for cmd in wire:
        verb = cmd.split()[0] if cmd.split() else ""
        if verb in STAGED_VERBS:
            replies.append(_staged(srv, [cmd]))
        elif verb in NATIVE_VERBS:
            replies.append(srv.command(cmd))
        else:
            # Everything else is a Server Devcommands / World Edit Commands
            # verb and MUST go through the `consoleCommand` bridge.  MEASURED:
            # `spawn_object` sent as a bare RCON verb answers "Unknown command
            # spawn_object" -- ValheimRcon's own spawn verb is `spawn` and
            # takes no data payload.  Getting this wrong produces a run that
            # sends every line, reports a reply for each, and builds nothing.
            #
            # Confirmed from the SOCKET REPLY, not from the container log:
            # log lines are truncated at ~150 characters, so a batched wire
            # can never verify through the log and a landed placement reads
            # as a failure.  `console_echo` carries that measurement.
            replies.append(srv.console_echo(cmd))
    return replies


CENSUS_RETRY_WINDOWS = 3


def _census_generation_scope(srv: Server, rec: dict) -> bool:
    """Recognize only the exact, non-empty, single-zone Census command."""
    params = rec["params"]
    zones, wire = params.get("zones"), rec["wire"]
    if (srv.dry or rec["op"] != "zones_generate" or params.get("role") != "road_census"
            or rec.get("expect") != {"zone_ctrl": 1} or not zones or len(zones) != 1
            or not wire or params.get("empty")):
        return False
    zx, zz = zones[0]
    x, z = 64.0 * zx, 64.0 * zz
    radius = params.get("max_m")
    if params.get("pos") != [x, z] or radius not in (1, 32):
        return False
    cmd = f"zones_generate pos={x:g},{z:g} max={radius:g}"
    if wire == [cmd]:
        return True
    retry = rec.get("meta", {}).get("census_retry") or {}
    return (radius == 1 and wire == [cmd] * CENSUS_RETRY_WINDOWS
            and retry.get("ungenerated") == zones)


def _census_generation_cursor() -> tuple[str, int] | None:
    from console import sup_log_size  # noqa: PLC0415
    try:
        return sup_log_size()
    except (OSError, subprocess.SubprocessError):
        return None


_CENSUS_NATIVE_EXHAUSTED = "0 generated, 1 error, queue empty"


def _census_queue_empty(srv: Server) -> bool:
    from console import OutputNotFound  # noqa: PLC0415

    try:
        return any(line.strip() == "No operations queued."
                   for line in srv.console("uw_check", settle=0.25))
    except (OutputNotFound, OSError, subprocess.SubprocessError):
        return False


def _census_generation_completion(cmd: str, cursor: tuple[str, int],
                                  windows: int = 1) -> str | None:
    from console import OutputNotFound, sup_log_since  # noqa: PLC0415

    queued = started = False
    completed = 0
    try:
        for raw in sup_log_since(*cursor, require_unrotated=True):
            text = raw.rsplit("Console: ", 1)[-1].strip()
            if text == f"Command '{cmd}' executed.":
                queued, started = True, False
                completed = 0
            elif queued and text == "Command 'start' executed.":
                started = True
            elif started and text.startswith("Generate completed."):
                completed += 1
                if completed == windows:
                    return text
    except (OutputNotFound, OSError, subprocess.SubprocessError):
        # A missing/rotated log is not a measured completion.
        return None
    return None


def verify_expect(srv: Server, rec: dict, *,
                  census_cursor: tuple[str, int] | None = None) -> tuple[list[dict], float | None]:
    """Measure an op's postcondition, WAITING for a staged op to finish.

    THE ONE VERIFY BOTH PATHS USE.  `send_wire` is shared so that the
    transport which built the world is the transport that rebuilds it; this
    is the other half of that premise, and it was missing.  MEASURED by
    RoadBuild: `live.py::emit` called bare `check_expect`, so every live
    `zones_generate` was measured ONCE, immediately after `start` -- the
    answer this module's own docstring calls "not the answer".  Two segments
    failed on it: seq 221 wanted 8 zones and read 7, and a hand probe minutes
    later found the missing zone generated; seq 226 wanted 4 and read 1, and
    aborted T9 after three good batches.  Both records are in the chain as
    failures for work the world actually did.

    A staged Upgrade World operation runs ACROSS FRAMES -- `zones_generate`
    reports progress as a percentage -- so an immediate answer is a guess.
    Polling to a deadline converts a false negative into a wait, while a
    genuine failure still fails when the deadline passes.

    Returns (checks, seconds_waited or None).
    """
    began = time.monotonic()
    deadline = began + STAGED_SETTLE_S
    completion = None
    if census_cursor:
        # Stock Upgrade World gives one zone ten seconds. Watch that operation
        # before asking the server to enumerate controllers; polling RCON
        # while dungeon rooms are loading can delay both completion and retry.
        native_deadline = min(deadline, began + 15.0)
        while time.monotonic() < native_deadline:
            completion = _census_generation_completion(rec["wire"][0], census_cursor)
            if completion is not None:
                break
            time.sleep(0.5)
    checks = check_expect(srv, rec)
    staged = any((c.split()[0] if c.split() else "") in STAGED_VERBS
                 for c in rec.get("wire", []))
    if not staged or all(c["ok"] for c in checks) or srv.dry:
        return checks, None
    if (completion == "Generate completed. 0 zones generated. 1 errors."
            and _census_queue_empty(srv)):
        checks[0]["native_generation"] = _CENSUS_NATIVE_EXHAUSTED
        return checks, round(time.monotonic() - began, 1)
    while (remaining := deadline - time.monotonic()) > 0:
        time.sleep(min(STAGED_POLL_S, remaining))
        checks = check_expect(srv, rec)
        if all(c["ok"] for c in checks):
            return checks, round(time.monotonic() - began, 1)
    return checks, round(time.monotonic() - began, 1)

def staged_lock_path(srv: Server) -> Path | None:
    """The lock file for this server's staged queue, or None when the session
    has no socket (a dry run, an in-memory test server)."""
    rc = getattr(srv, "rc", None)
    if rc is None:
        return None
    key = re.sub(r"[^A-Za-z0-9_.-]", "_", f"{rc.host}-{rc.port}")
    return (_STAGED_LOCK_DIR or Path(tempfile.gettempdir())) \
        / f"vh-staged-{key}.lock"


@contextlib.contextmanager
def staged_exclusive(srv: Server, wire: list[str],
                     wait_s: float | None = None):
    """Hold the server's staged queue for one record: from the `stop` that
    opens the bracket to the end of the postcondition's settle.  A record with
    no staged verb takes nothing.  See STAGED_LOCK_DEPENDS_ON."""
    path = staged_lock_path(srv)
    staged = any((c.split() or [""])[0] in STAGED_VERBS for c in wire)
    if _STAGED_LOCK_MODE == "off" or srv.dry or path is None or not staged:
        yield
        return
    import fcntl                                            # noqa: PLC0415
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o666)
    try:
        deadline = time.time() + (STAGED_LOCK_WAIT_S if wait_s is None
                                  else wait_s)
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.time() >= deadline:
                    raise LedgerError(
                        f"the staged-operation lock {path} is held by "
                        f"{os.pread(fd, 4096, 0).decode('utf-8', 'replace')!r}"
                        f" and was not released within "
                        f"{STAGED_LOCK_WAIT_S if wait_s is None else wait_s:g}"
                        f" s. Another process is driving this server's Upgrade "
                        f"World queue; sending `stop` now would cancel its "
                        f"operation. Nothing has been sent.") from None
                time.sleep(0.05)
        os.ftruncate(fd, 0)
        os.pwrite(fd, json.dumps({
            "pid": os.getpid(), "wire": wire[0][:120],
            "build": [os.environ.get("VH_BUILD_STEP"),
                      os.environ.get("VH_BUILD_UNIT")],
            "since": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        }).encode(), 0)
        yield
    finally:
        os.close(fd)                       # closing drops the flock


def send_and_verify(srv: Server, rec: dict) -> tuple[list, list[dict],
                                                    float | None]:
    """Send a record's wire and measure its postcondition, as ONE staged
    critical section.  `(replies, checks, settled_after_s)`.  THE ONE SEND-AND-
    MEASURE both the live builder and the replay driver use."""
    wire = rec["wire"]
    north = (rec["params"].get("role") == "north_transport"
             and rec["op"] in ("spawn", "spawn_plan"))
    if north:
        wire, _ = reconcile_north_spawns(srv, rec)
    with staged_exclusive(srv, wire):
        census = _census_generation_scope(srv, rec)
        census_cursor = _census_generation_cursor() if census else None
        if census and len(wire) == CENSUS_RETRY_WINDOWS:
            reply, settled = _stage_census_retry(srv, wire, census_cursor)
            return [reply], check_expect(srv, rec), settled
        replies = send_wire(srv, wire)
        if north:
            pending, probes = reconcile_north_spawns(srv, rec)
            checks = [dict(check="north_geometry", ok=not pending,
                           missing_commands=len(pending), census=probes)]
            checks[0]["sent_commands"] = len(wire)
            checks[0]["sent_wire_sha256"] = __import__("hashlib").sha256(
                ("\n".join(wire) + ("\n" if wire else "")).encode()).hexdigest()
            settled = None
        else:
            if census_cursor:
                queued = ZONE_SELECTED_RE.findall("\n".join(replies[0][wire[0]]))
                if queued != ["1"]:
                    census_cursor = None
            checks, settled = verify_expect(srv, rec, census_cursor=census_cursor)
    return replies, checks, settled


def apply_record(srv: Server, blobs, rec: dict) -> dict:
    """Send one op's recorded wire, then measure its postcondition."""
    op = rec["op"]
    spec = schema.OPS[op]
    out: dict = {"seq": rec["seq"], "op": op, "actor": rec["actor"],
                 "role": rec["params"].get("role")}

    if not spec.mutating:
        out["status"] = "record-only"
        return out

    # Blobs the op needs must exist and must digest correctly BEFORE anything
    # is sent: a half-applied terrain write is worse than an unstarted one.
    read = blob_reader(blobs)
    for sha in rec.get("requires", {}).get("blobs", []):
        read(sha)

    if spec.idempotent == "guard" and rec["params"].get("role") != "north_transport":
        # THE GUARD IS ADVISORY; THE POSTCONDITION DECIDES.
        #
        # A bare presence count is one measurement with no corroboration, and
        # its two failure directions are not symmetric: a false NEGATIVE
        # duplicates a building, which is visible and repairable, while a
        # false POSITIVE silently omits one and reports success -- the
        # silent-skip class that has cost this build three separate bugs
        # tonight.  OBSERVED during the round-trip regression: the guard
        # reported two spawns already present at a site a direct probe showed
        # empty moments later, and I could not reproduce the cause.  Rather
        # than trust an unreproducible presence claim, the op's own declared
        # postcondition is now what authorises the skip: if `expect` ALREADY
        # HOLDS the work is genuinely done, and if it does not, the guard was
        # wrong and the op is applied.  That is the same principle the rest
        # of this driver runs on -- measure the thing you actually care
        # about, not a proxy for it.
        present, probe = already_present(srv, rec)
        out["guard"] = probe
        if present:
            confirm = check_expect(srv, rec)
            out["guard_confirmation"] = confirm
            if all(c["ok"] for c in confirm):
                out["status"] = "skipped-already-present"
                out["checks"] = confirm
                return out
            out["guard"]["overruled"] = (
                "presence was reported but the op's postcondition does NOT "
                "hold, so the guard was wrong and the op is being applied")

    if op == "terrain_write":
        _materialise_data_entries(blobs, rec)

    replies, out["checks"], settled = send_and_verify(srv, rec)
    out["replies"] = [str(r)[:200] for r in replies]
    if settled is not None:
        out["settled_after_s"] = settled
    out["status"] = "applied" if all(c["ok"] for c in out["checks"]) \
        else "VERIFICATION FAILED"
    return out


def _staged(srv: Server, wire: list[str]) -> dict:
    """Upgrade World's staged operations need `start`, and they run across
    frames -- the answer immediately after `start` is not the answer.  MEASURED:
    querying too early made a 69-object pad look empty and the removal then ran
    against nothing.

    THE BRACKET GOES OVER THE SOCKET AND ITS REPLY IS RECORDED RATHER THAN
    MATCHED, and both halves of that are measured.  Routing `stop`/`start`
    through the LOG-reading transport killed T4's clearing emit one cylinder
    in: the container log chain had stalled, `console("stop")` raised
    `OutputNotFound`, and the pass died holding a `stop` whose `start` it could
    not confirm.  Matching the reply byte-for-byte with `console_echo` fails
    too, and for an instructive reason -- MEASURED, `consoleCommand start`
    answers `routine is null` on an idle queue instead of ValheimRcon's stock
    `Command 'start' executed.`, so a strict comparison refuses a command that
    ran correctly.

    What makes recording sufficient here is that neither command has an
    OUTPUT this function needs and neither is the thing being verified: a
    reply of any kind proves the main thread ran the command (every
    ValheimRcon reply is main-thread-gated), and whether the staged operation
    actually did its work is decided afterwards by the op's own postcondition.
    The staged COMMAND itself keeps the log transport, because its output is
    the thing being read.
    """
    out = {}
    for cmd in wire:
        out["stop"] = srv.command("consoleCommand stop")
        out[cmd] = srv.console(cmd)
        out["start"] = srv.command("consoleCommand start")
    return {k: (v if isinstance(v, dict) else [str(x)[:120] for x in v])
            for k, v in out.items()}


def _stage_census_retry(srv: Server, wire: list[str],
                        cursor: tuple[str, int] | None) -> tuple[dict, float | None]:
    """Prove one contiguous stock queue before starting the scoped retry.

    Hognest exhausted two 10 s windows and completed in the third. Clearing
    or polling the server between windows did not provide that continuation.
    Native Generate skips a zone already in the generated set.
    """
    out = {"stop": srv.command("consoleCommand stop")}
    try:
        selections = []
        for cmd in wire:
            rows = [text.strip() for text in srv.console(cmd)
                    if ZONE_SELECTED_RE.search(text)]
            if len(rows) != 1:
                raise LedgerError(f"Ambiguous native Census selection: {rows!r}")
            selected = ZONE_SELECTED_RE.findall(rows[0])
            if selected == ["0"] and not selections:
                out["already_generated_selection"] = rows[0]
                out["clear_noop"] = srv.command("consoleCommand stop")
                return out, None
            if selected != ["1"]:
                raise LedgerError(f"Expected exactly the one Census zone: {rows[0]}")
            selections.append(rows[0])
        reported = [text.strip() for text in srv.console("uw_check") if text.strip()]
        want = [f"Queued operations ({len(wire)}):",
                *(f"{i}. {line}" for i, line in enumerate(selections, 1))]
        if reported != want:
            raise LedgerError(f"Refusing to start an unverified Census queue: {reported!r}")
        out["queue"] = reported
        out["start"] = srv.command("consoleCommand start")
        began = time.monotonic()
        quiet_deadline = began + 35.0  # three stock 10 s windows plus scheduling
        while time.monotonic() < quiet_deadline:
            if cursor and _census_generation_completion(wire[0], cursor, len(wire)):
                break
            time.sleep(0.5)
        deadline = began + 45.0
        while time.monotonic() < deadline:
            if _census_queue_empty(srv):
                return out, round(time.monotonic() - began, 1)
            time.sleep(0.5)
        raise LedgerError("Native Census retry queue did not drain within 45 s")
    except Exception:
        with contextlib.suppress(Exception):
            srv.command("consoleCommand stop")
        raise


def _materialise_data_entries(blobs, rec: dict) -> None:
    """Write the World Edit Commands data entries a terrain_write's
    `spawn_object ... data=<entry>` refers to.

    The blob IS the TCData byte array; the YAML file is only its delivery
    vehicle, so it is regenerated from the blob rather than stored twice.  The
    data directory is watched (`ServerDevcommands.Yaml::SetupWatcher`), so the
    entry is live shortly after the write; the pause is for the watcher.
    """
    import base64
    import yaml
    import flatten                                          # noqa: PLC0415

    # THE SAME DEFECT AS `terraform/flatten.py:66`, IN THE REPLAY PATH, and it
    # is the more dangerous of the two: a replay exists to rebuild a world that
    # is NOT the one recorded, so the default here is wrong exactly when the
    # tool is being used for its purpose. MEASURED 2026-09-23 by BuildOrch on
    # the flatten side: a fresh seed's entries landed in Ulfsland's watched
    # directory in 101 s and nothing in the tree noticed.
    #
    # AND THE RESOLVER IS NOW ONE FUNCTION, NOT TWO COPIES OF A RULE.  This
    # path and `flatten.py::write_entries` write the SAME YAML files for the
    # same watcher; they had two independent derivations of where, agreeing
    # only by coincidence, and `$WEC_DATA_DIR` was honoured by one of them.
    # MEASURED 2026-09-23 on Fresh42: the flatten side wrote to the world's
    # `config_merged/bepinex/data` while the server watched its install's
    # `<BepInEx>/config/data`, and all 18 `spawn_object ... data=` commands
    # answered `Error: Can't find data entry`. `flatten.data_dir` carries that
    # measurement and the world-scoping guard with it.
    data_dir = flatten.data_dir()
    doc = []
    read = blob_reader(blobs)
    for e in rec["params"]["entries"]:
        blob = read(e["blob_sha256"])
        doc.append({"name": e["data_entry"],
                    "bytes": ["TCData, " + base64.b64encode(blob).decode()]})
    data_dir.mkdir(parents=True, exist_ok=True)
    name = rec["params"]["name"].replace("-", "_")
    path = data_dir / f"terraform_{name}.yaml"
    path.write_text(yaml.safe_dump(doc, default_flow_style=False,
                                   width=10 ** 9, sort_keys=False))
    time.sleep(4)


# --------------------------------------------------------------------------
# Driver
# --------------------------------------------------------------------------

class Replay:
    def __init__(self, root: Path, *, dry: bool = False):
        self.root = root
        self.blobs = BlobStore(root / "blobs")
        self.chain = chain_report(root / "ledger.jsonl")
        self.records = self.chain["records"]
        if not self.records:
            raise LedgerError(f"{root}/ledger.jsonl is empty")
        if self.records[0]["op"] != "world_manifest":
            raise LedgerError("the first line must be the world_manifest")

        # STRICTNESS LIVES HERE, not in `open`.  Opening a log to APPEND and
        # opening it to REPLAY are different questions: a reader that refuses
        # to open a damaged log cannot even record that the log is damaged,
        # but a replay from an ambiguous order is not a replay of what was
        # built.  So appending tolerates a labelled wart and replaying does
        # not.
        undocumented = [f for f in self.chain["forks"] if not f["documented"]]
        if undocumented:
            raise Drift(
                f"the chain FORKS and the fork is not documented: "
                f"{json.dumps(undocumented, indent=1)}\n"
                f"Two branches carry the same `prev`, so the log records two "
                f"possible pasts and a replay cannot know which one built the "
                f"world. Append a `chain_reset` naming both digests, or fix "
                f"the log's producer. Nothing is guessed here.")
        if self.chain["forks"]:
            self.crossed_forks = self.chain["forks"]
        else:
            self.crossed_forks = []

        self.manifest = self.records[0]["params"]
        self.dry = dry
        self.progress_path = root / "replay.progress.json"

    # -- progress ----------------------------------------------------------

    def progress(self) -> dict:
        if self.progress_path.exists():
            return json.loads(self.progress_path.read_text("utf-8"))
        return {"ledger_head": self.chain["head"], "applied": {}, "preamble": None}

    def save_progress(self, prog: dict) -> None:
        prog["ledger_head"] = self.chain["head"]
        tmp = self.progress_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(prog, indent=1))
        os.replace(tmp, self.progress_path)

    # -- preflight ---------------------------------------------------------

    def preflight(self, *, world: str | None = None,
                  probe_prefabs: bool = True) -> dict:
        world = world or self.manifest["world"]
        live = fingerprint(world, heavy=True)
        drift = compare_manifest(self.manifest, live)

        blobs = {"missing": [], "corrupt": [], "ok": 0}
        for rec in self.records:
            for sha in rec.get("requires", {}).get("blobs", []):
                try:
                    self.blobs.read(sha)
                    blobs["ok"] += 1
                except LedgerError as exc:
                    key = "missing" if "missing" in str(exc) else "corrupt"
                    blobs[key].append({"seq": rec["seq"], "sha": sha})

        bodies = {"unresolved": [], "mismatched": [], "ok": 0}
        for rec in self.records:
            body = rec["params"].get("body") if rec["op"] == "spawn_plan" else None
            if not body or "corpus_path" not in body:
                continue
            path = Path(body["corpus_path"])
            if not path.is_file():
                bodies["unresolved"].append({"seq": rec["seq"],
                                             "path": str(path)})
                continue
            from writer import sha256_file  # noqa: PLC0415
            got = sha256_file(path)
            if got != body["sha256"]:
                bodies["mismatched"].append({"seq": rec["seq"],
                                             "path": str(path),
                                             "recorded": body["sha256"],
                                             "live": got})
            else:
                bodies["ok"] += 1

        prefabs = sorted({p for rec in self.records
                          for p in rec.get("requires", {}).get("prefabs", [])})
        prefab_result: dict = {"checked": False, "missing": [],
                               "prefabs": prefabs}
        if probe_prefabs and prefabs and not self.dry:
            prefab_result["checked"] = True
            with Server(dry=False) as srv:
                for prefab in prefabs:
                    # `objects_count` on an unknown prefab answers with no
                    # Total; the absence IS the signal, so it is caught rather
                    # than raised.
                    try:
                        srv.count(prefab, 0.0, 0.0, 1.0)
                    except LedgerError:
                        prefab_result["missing"].append(prefab)

        fatal = [d for d in drift if d["level"] == "fatal"]
        report = {
            "root": str(self.root),
            "records": len(self.records),
            "ledger_head": self.chain["head"],
            "recorded_world": {k: self.manifest.get(k) for k in
                               ("world", "seed_name", "seed", "world_version",
                                "world_gen_version", "game_build_anchor")},
            "drift": drift,
            "blobs": blobs,
            "bodies": bodies,
            "prefabs": prefab_result,
            "verdict": "REFUSE" if (fatal or blobs["missing"] or
                                    blobs["corrupt"] or bodies["unresolved"] or
                                    bodies["mismatched"] or
                                    prefab_result["missing"]) else "PROCEED",
        }
        return report

    # -- plan --------------------------------------------------------------

    def plan(self) -> dict:
        prog = self.progress()
        done = set(int(k) for k in prog.get("applied", {}))
        pending = [(i, r) for i, r in enumerate(self.records)
                   if r["op"] in schema.MUTATING and i not in done]
        by_op: dict[str, int] = {}
        for _i, r in pending:
            by_op[r["op"]] = by_op.get(r["op"], 0) + 1
        return {"total": len(self.records), "already_applied": len(done),
                "pending": len(pending), "pending_by_op": by_op,
                "next_line": pending[0][0] if pending else None,
                "next_seq_label": pending[0][1]["seq"] if pending else None,
                "duplicate_seqs": self.chain["duplicate_seqs"],
                "preamble_done": bool(prog.get("preamble"))}

    # -- apply -------------------------------------------------------------

    def apply(self, *, first: int = 0, last: int | None = None,
              skip_preamble: bool = False, trust_progress: bool = False) -> dict:
        pre = self.preflight(probe_prefabs=not self.dry)
        if pre["verdict"] == "REFUSE":
            raise Drift(
                "preflight REFUSED; nothing was sent.\n" +
                json.dumps({k: pre[k] for k in
                            ("drift", "blobs", "bodies", "prefabs")}, indent=1))

        prog = self.progress()
        if prog.get("ledger_head") != self.chain["head"] and prog.get("applied"):
            raise Drift(
                f"the progress file was written against ledger head "
                f"{prog.get('ledger_head')} but the ledger now heads at "
                f"{self.chain['head']}. The ledger changed under a partially "
                f"applied replay; resuming would apply a different build on "
                f"top of a half-built one.")

        if not skip_preamble and not prog.get("preamble") and not self.dry:
            prog["preamble"] = restart_and_wait(self.manifest["world"])
            self.save_progress(prog)

        applied = prog.setdefault("applied", {})
        results = []
        with Server(dry=self.dry) as srv:
            srv.probe()
            # BY FILE INDEX, NOT BY `seq`.  MEASURED: a concurrent-append
            # fork duplicated seqs 43-46 across two branches -- four
            # record-only notes on one, four VERIFIED spawns on the other.
            # Keyed by `seq`, a resume would have seen the notes' labels in
            # the progress file and silently skipped a ferry terminal, its
            # sign, its portal and a Longship, then reported success. File
            # position is the only total order the artefact has.
            for i, rec in enumerate(self.records):
                if i < first or (last is not None and i > last):
                    continue
                if rec["op"] not in schema.MUTATING:
                    continue
                if str(i) in applied:
                    # THE PROGRESS FILE IS A CACHED VERDICT, and it skips work
                    # on exactly the asymmetry that just cost us the presence
                    # guard: a stale or wrong "applied" SILENTLY OMITS an op
                    # and reports success, while re-doing one is visible and
                    # repairable.  The file also cannot know what happened to
                    # the world between two runs -- a crash mid-op, a manual
                    # delete, another agent's build.  So on resume the op's
                    # own postcondition arbitrates, and the cache is only
                    # trusted when it is corroborated.
                    if trust_progress or rec.get("expect") is None:
                        continue
                    recheck = check_expect(srv, rec)
                    if all(c["ok"] for c in recheck):
                        continue
                    results.append({
                        "line": i, "op": rec["op"], "actor": rec["actor"],
                        "status": "progress-overruled",
                        "checks": recheck,
                        "why": "the progress file recorded this as applied "
                               "but its postcondition does not hold; "
                               "re-applying"})
                res = apply_record(srv, self.blobs, rec)
                res["line"] = i
                results.append(res)
                if res["status"] == "VERIFICATION FAILED":
                    self.save_progress(prog)
                    raise Drift(
                        f"file line {i} (seq label {rec['seq']}, {rec['op']}, "
                        f"{rec['actor']}) was sent and its postcondition does "
                        f"NOT hold: {json.dumps(res['checks'], indent=1)}\n"
                        f"Stopping. The world is now partially built and the "
                        f"progress file records every earlier line as "
                        f"applied; fix the cause, then resume.")
                applied[str(i)] = {"status": res["status"],
                                   "seq_label": rec["seq"], "op": rec["op"],
                                   "ts": time.strftime("%FT%TZ",
                                                       time.gmtime())}
                self.save_progress(prog)
            if not self.dry:
                srv.command("save")
        return {"applied": len(results), "results": results,
                "commands_sent": len(srv.sent),
                "crossed_forks": self.crossed_forks}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("op", choices=["preflight", "plan", "apply"])
    ap.add_argument("--root", required=True)
    ap.add_argument("--from", dest="first", type=int, default=0,
                help="first FILE LINE to apply (not a seq: seq is an advisory label after a fork)")
    ap.add_argument("--to", dest="last", type=int,
                help="last FILE LINE to apply")
    ap.add_argument("--dry-run", action="store_true",
                    help="resolve, guard and print, send nothing")
    ap.add_argument("--trust-progress", action="store_true",
                    help="resume WITHOUT re-checking each already-applied "
                         "op's postcondition. Faster, and it reintroduces the "
                         "silent-omission risk the default exists to remove: "
                         "the progress file cannot know what happened to the "
                         "world between two runs.")
    ap.add_argument("--skip-preamble", action="store_true",
                    help="the server has already been restarted since the "
                         "world was created and RCON is proven live")
    args = ap.parse_args()

    rp = Replay(Path(args.root), dry=args.dry_run)
    try:
        if args.op == "preflight":
            report = rp.preflight()
            print(json.dumps(report, indent=1))
            return 0 if report["verdict"] == "PROCEED" else 3
        if args.op == "plan":
            print(json.dumps(rp.plan(), indent=1))
            return 0
        print(json.dumps(rp.apply(first=args.first, last=args.last,
                                  skip_preamble=args.skip_preamble,
                                  trust_progress=args.trust_progress),
                         indent=1))
        return 0
    except (Drift, LedgerError) as exc:
        print(f"REFUSED: {exc}", file=sys.stderr)
        return 4


if __name__ == "__main__":
    raise SystemExit(main())
