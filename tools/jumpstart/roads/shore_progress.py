"""Durable search telemetry and exact-basis, ordered-prefix shore checkpoints.

Integration (single writer only)::

    basis = {**all_input_and_code_hashes, "requirement_ids": ordered_ids}
    progress = ShoreProgress(checkpoint_path, basis)
    completed = progress.load_completed()  # insertion-ordered id -> site payload
    # Reuse only this prefix, in order, rebuilding the occupied-site list as usual.
    progress({"requirement_id": next_id, "root_index": i, "root_total": n,
              "length": length, "bearing": bearing,
              "counters": actual_cumulative_counters, "elapsed_seconds": elapsed})
    progress.complete_requirement(next_id, accepted_site)
    # A ferry pair is ONE requirement whose payload contains BOTH accepted ends.
    progress({"phase": "done", "elapsed_seconds": elapsed})

Call the event callback at existing search work boundaries, not per terrain sample.
The first event, requirement transitions, the first searchable root, and final
phases flush immediately. Other events use a throttled heartbeat.
Completed requirements always commit immediately. Progress telemetry alone is
never resumed. An immutable writer may separately record consecutively exhausted
roots, tied to its exact basis, accepted prefix, scope and ordered population.
An immutable writer may also reuse a returned native contact result within
the exact root, including a measured road preview. A native adjacency retry
may retain completed negative steps inside an interrupted contact. The
in-flight attempt and exceptions are never resumed; a preview is not a site.

The caller owns the complete semantic basis and site validation: include source,
manifest, fields, code, geometry, nodes, requirements and preset hashes. This is a
crash-recovery checkpoint, not an authentication mechanism for untrusted files.
"""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy
import hashlib
import json
import math
import os
from pathlib import Path
import tempfile
import time
from typing import Any


_VERSION = 1
_FINAL_PHASES = {"done", "failed", "final"}
_POSITION_KEYS = ("requirement_id", "root_index", "length", "bearing")
_adjacency_checkpoint = ContextVar("shore_adjacency_checkpoint", default=None)
_water_checkpoint = ContextVar("shore_water_checkpoint", default=None)


def take_water_checkpoint():
    """Only the original water search, never its guided detour."""
    checkpoint = _water_checkpoint.get()
    if checkpoint is not None:
        _water_checkpoint.set(None)
    return checkpoint


@contextmanager
def water_adjacency(checkpoint, key, field):
    """Scope the native hint prefix to one exact water retry, not its siblings."""
    saved, persist = checkpoint
    pending = "guidance:" + key

    def save(state):
        if getattr(field, "coverage_failure", None) is None:
            persist(pending, state)

    def claim():
        # The receipt belongs to this attempt's first alignment alone.
        _adjacency_checkpoint.set(None)
        return saved.get(pending), save

    token = _adjacency_checkpoint.set(claim)
    try:
        yield
    finally:
        _adjacency_checkpoint.reset(token)


def take_adjacency_checkpoint():
    """Claim the next alignment or water retry in deterministic build order."""
    claim = _adjacency_checkpoint.get()
    return claim() if claim is not None else None


def _json(value: Any) -> str:
    """Canonical JSON, rejecting lossy keys/types and non-finite numbers."""
    def check(item: Any) -> None:
        if item is None or type(item) in (str, bool, int):
            return
        if type(item) is float and math.isfinite(item):
            return
        if type(item) is list:
            for child in item:
                check(child)
            return
        if type(item) is dict and all(type(key) is str for key in item):
            for child in item.values():
                check(child)
            return
        raise ValueError("checkpoint values must be finite, lossless JSON data")
    check(value)
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate checkpoint key: {key}")
        result[key] = value
    return result


def _site_payload(site: Any) -> bool:
    # The parent validates physical geometry. Reject scalars/empty partial payloads.
    return bool(site) and (type(site) is dict or
                          (type(site) is list and
                           all(type(item) is dict and item for item in site)))


class ShoreProgress:
    """Atomic JSON checkpoint plus monotonic-time-throttled, flushed heartbeat."""

    def __init__(self, path: str | Path, basis: dict[str, Any], *,
                 interval_seconds: float = 15.0) -> None:
        if not math.isfinite(interval_seconds) or interval_seconds <= 0:
            raise ValueError("interval_seconds must be finite and positive")
        if type(basis) is not dict:
            raise ValueError("basis must be a dict")
        self.path = Path(path)
        self.interval_seconds = interval_seconds
        self._basis_json = _json(basis)
        self.basis = json.loads(self._basis_json)
        ids = self.basis.get("requirement_ids")
        if (type(ids) is not list or any(type(item) is not str or not item for item in ids)
                or len(set(ids)) != len(ids)):
            raise ValueError("basis must contain unique ordered requirement_ids")
        self._ids = ids
        self._completed: list[dict[str, Any]] = []
        self._completed_hash = self._prefix_hash()
        measurement = self.basis.get("immutable_writer_patches_sha256")
        self._resume_roots = (type(measurement) is str and len(measurement) == 64
                              and all(c in "0123456789abcdef" for c in measurement))
        self._root_searches: dict[str, dict[str, Any]] = {}
        self._contact_refusals: dict[str, dict[str, Any]] = {}
        self._active_root: tuple[str, int] | None = None
        self._event: dict[str, Any] = {}
        self._position: tuple[Any, ...] = (None,) * len(_POSITION_KEYS)
        self._counters: dict[str, int | float] = {}
        self._last_flush: float | None = None
        self._started = time.monotonic()
        self._last_advancement: str | None = None
        self._last_counter_advancement: str | None = None
        self._advanced_since_flush = False
        self._load()

    @staticmethod
    def _timestamp() -> str:
        # UTC with subsecond precision; monotonic time, not this clock, throttles IO.
        from datetime import datetime, timezone
        return datetime.now(timezone.utc).isoformat(timespec="milliseconds")

    def _load(self) -> None:
        try:
            text = self.path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return
        except UnicodeError as exc:
            print(f"[shore] checkpoint ignored: {exc}", flush=True)
            return
        try:
            document = json.loads(text, object_pairs_hook=_unique_object)
            if (type(document) is not dict or type(document.get("version")) is not int
                    or document["version"] != _VERSION):
                raise ValueError("unsupported checkpoint")
            if _json(document.get("basis")) != self._basis_json:
                raise ValueError("input/code/geometry/semantic basis differs")
            entries = document.get("completed")
            if type(entries) is not list or len(entries) > len(self._ids):
                raise ValueError("invalid completed prefix")
            for index, entry in enumerate(entries):
                if (type(entry) is not dict or set(entry) != {"id", "site"}
                        or entry["id"] != self._ids[index]
                        or not _site_payload(entry["site"])):
                    raise ValueError("completed requirements are not an ordered prefix")
            _json(document)  # Reject non-finite data anywhere, including sites.
        except (ValueError, TypeError, RecursionError) as exc:
            print(f"[shore] checkpoint ignored: {exc}", flush=True)
            return
        self._completed = entries
        self._completed_hash = self._prefix_hash()
        searches = document.get("exhausted_roots")
        if self._resume_roots and type(searches) is dict:
            self._root_searches = searches
        contacts = document.get("refused_contacts")
        if self._resume_roots and type(contacts) is dict:
            self._contact_refusals = contacts
        print(f"[shore] checkpoint resumed {len(entries)}/{len(self._ids)} requirements",
              flush=True)

    def load_completed(self) -> dict[str, Any]:
        """Return a detached ordered prefix; telemetry is never accepted as a site."""
        return {entry["id"]: json.loads(_json(entry["site"]))
                for entry in self._completed}

    def _prefix_hash(self) -> str:
        return hashlib.sha256(_json(self._completed).encode()).hexdigest()

    def search_roots(self, scope, roots, counters, details=None):
        """Yield ordered roots, recording a negative only when iteration resumes."""
        if not self._resume_roots:
            yield from enumerate(roots, 1)
            return
        if details is None:
            details = {}
        # The mask is part of the ordered population, not merely its length.
        roots = tuple((tuple(root), bool(reached)) for root, reached in roots)
        # Semantic coordinates arrive as tuples; match the basis canonicalization.
        scope_json = json.dumps([self._completed_hash, scope, roots], sort_keys=True,
                                separators=(",", ":"), allow_nan=False)
        key = hashlib.sha256(scope_json.encode()).hexdigest()
        previous = self._root_searches.get(key)
        skip = 0
        if (type(previous) is dict and type(previous.get("through")) is int
                and 0 < previous["through"] <= len(roots)
                and type(previous.get("counters")) is dict
                and set(previous["counters"]) == set(counters)
                and all(type(n) is int and n >= 0 for n in previous["counters"].values())
                and type(previous.get("details")) is dict):
            skip = previous["through"]
            counters.update(previous["counters"])
            details.update(previous["details"])
            print(f"[shore] resumed exhausted roots {skip}/{len(roots)} scope={key}",
                  flush=True)
        for index in range(skip, len(roots)):
            active = self._active_root
            self._active_root = (key, index + 1)
            try:
                yield index + 1, roots[index]
            finally:
                self._active_root = active
            # A return, exception or interrupt in the consumer doesn't reach here.
            self._root_searches[key] = {
                "through": index + 1, "counters": counters.copy(), "details": details.copy()}
            self._contact_refusals.pop(key, None)

    def search_lengths(self, lengths, counters, details):
        """Skip only wholly refused jetty lengths in this immutable root."""
        if self._active_root is None:
            yield from lengths
            return
        scope, rank = self._active_root
        record = self._contact_refusals.get(scope)
        if (not isinstance(record, dict) or record.get("root_rank") != rank
                or not isinstance(record.get("queries"), list)):
            record = {"root_rank": rank, "queries": []}
            self._contact_refusals[scope] = record
        saved = record.get("length_prefix")
        order = [lengths.start, lengths.stop, lengths.step]
        start = 0
        if (isinstance(saved, dict) and saved.get("order") == order
                and type(saved.get("count")) is int and 0 < saved["count"] <= len(lengths)
                and isinstance(saved.get("counters"), dict)
                and saved["counters"].keys() == counters.keys()
                and all(type(v) is int and v >= 0 for v in saved["counters"].values())
                and isinstance(saved.get("details"), dict)):
            start = saved["count"]
            counters.update(saved["counters"])
            details.update(saved["details"])
        for index in range(start, len(lengths)):
            yield lengths[index]
            # An exception, success or interrupted nested ferry search cannot
            # exhaust this length. The ordinary heartbeat flushes the prefix.
            record["length_prefix"] = dict(order=order, count=index + 1,
                counters=counters.copy(), details=details.copy())

    def preview_contact(self, preview, *, graph, surf, **query):
        """Reuse a finished native read without skipping later site validation."""
        if self._active_root is None:
            return preview(graph=graph, surf=surf, **query)
        scope, rank = self._active_root
        # Graph and surface are derived from the immutable scope and its basis.
        # Contact geometry and ownership metadata may differ for the same root.
        signature = hashlib.sha256(json.dumps(query, sort_keys=True,
            separators=(",", ":"), allow_nan=False).encode()).hexdigest()
        record = self._contact_refusals.get(scope)
        if (type(record) is not dict or type(record.get("root_rank")) is not int
                or record["root_rank"] != rank or type(record.get("queries")) is not list):
            record = {"root_rank": rank, "queries": []}
        refused = record["queries"]
        if signature in refused:
            return None
        previews = record.get("previews")
        if type(previews) is not dict:
            previews = record["previews"] = {}
        if signature in previews and type(previews[signature]) is dict:
            return deepcopy(previews[signature])
        pending = record.setdefault("adjacency", {})
        if type(pending) is not dict:
            pending = record["adjacency"] = {}

        def flush_contact():
            self._contact_refusals[scope] = record
            self._last_advancement = self._timestamp()
            self._advanced_since_flush = True
            self._persist(self._completed, time.monotonic())

        water = record.setdefault("water", {})

        def save_water(key, receipt):
            receipts = water.setdefault(signature, {})
            receipts.pop("guidance:" + key, None)
            receipts[key] = receipt
            flush_contact()

        water_token = _water_checkpoint.set((water.get(signature, {}), save_water))
        retry_index = 0

        def claim():
            nonlocal retry_index
            # Keep the original key for the initial alignment. Each water
            # retry also checks its own initial road hash before replay.
            key = signature if not retry_index else f"{signature}:{retry_index}"
            retry_index += 1

            def save_adjacency(state):
                pending[key] = state
                flush_contact()

            return pending.get(key), save_adjacency

        token = _adjacency_checkpoint.set(claim)
        try:
            result = preview(graph=graph, surf=surf, **query)
        finally:
            _adjacency_checkpoint.reset(token)
            _water_checkpoint.reset(water_token)
        for key in tuple(pending):
            if key == signature or key.startswith(signature + ":"):
                del pending[key]
        water.pop(signature, None)
        if not water:
            record.pop("water")
        if result is None:
            refused.append(signature)
        else:
            # road_preview adds attachment metadata to the returned payload.
            # Keep the snapshot independent of that and later candidate edits.
            previews[signature] = deepcopy(result)
        self._contact_refusals[scope] = record
        self._last_advancement = self._timestamp()
        self._advanced_since_flush = True
        self._persist(self._completed, time.monotonic())
        return result


    def _persist(self, completed: list[dict[str, Any]], now: float) -> None:
        record = {
            "version": _VERSION,
            "basis": self.basis,
            "completed": completed,
            "exhausted_roots": (self._root_searches if completed is self._completed else {}),
            "refused_contacts": (self._contact_refusals if completed is self._completed else {}),
            "progress": {
                "event": self._event,
                "updated_at": self._timestamp(),
                "last_advancement_at": self._last_advancement,
                "last_counter_advancement_at": self._last_counter_advancement,
                "work_status": "advanced" if self._advanced_since_flush else "unchanged",
                "process_elapsed_seconds": now - self._started,
            },
        }
        data = (_json(record) + "\n").encode("utf-8")
        # Serialize completely before opening a temporary file. A failure must not
        # damage the previous checkpoint or mutate the accepted in-memory prefix.
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary: str | None = None
        try:
            with tempfile.NamedTemporaryFile(mode="wb", dir=self.path.parent,
                                             prefix=f".{self.path.name}.",
                                             suffix=".tmp", delete=False) as stream:
                temporary = stream.name
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self.path)
            temporary = None
            directory = os.open(self.path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        finally:
            if temporary is not None:
                try:
                    os.unlink(temporary)
                except FileNotFoundError:
                    pass
        self._last_flush = now
        self._advanced_since_flush = False

    def _line(self, status: str) -> None:
        event = self._event
        fields = " ".join(f"{key}={event[key]}" for key in
                          ("requirement_id", "root_index", "root_total", "length",
                           "bearing", "elapsed_seconds", "phase") if key in event)
        counters = " ".join(f"{key}={value}" for key, value in self._counters.items())
        print(f"[shore] {status} completed={len(self._completed)}/{len(self._ids)} "
              f"{fields} {counters}".rstrip(), flush=True)

    def __call__(self, event: dict[str, Any]) -> None:
        """Record actual supplied fields, never invented counts or success states."""
        if type(event) is not dict:
            raise ValueError("progress event must be a dict")
        now = time.monotonic()
        transition = ("requirement_id" in event and
                      event["requirement_id"] != self._event.get("requirement_id"))
        merged = dict(self._event)
        if transition:
            for key in ("root_index", "root_total", "length", "bearing", "phase"):
                merged.pop(key, None)
        merged.update(event)
        first_root = (self._event.get("root_index") is None
                      and merged.get("root_index") is not None)
        counters = event.get("counters", self._counters)
        if (type(counters) is not dict or
                any(type(key) is not str or type(value) not in (int, float)
                    or not math.isfinite(value) for key, value in counters.items())):
            raise ValueError("progress counters must be finite numbers")
        counters = dict(counters)
        merged["counters"] = counters
        position = tuple(merged.get(key) for key in _POSITION_KEYS)
        counter_advanced = any(value > self._counters.get(key, 0)
                               for key, value in counters.items())
        if position != self._position or counter_advanced:
            self._last_advancement = self._timestamp()
            self._advanced_since_flush = True
        if counter_advanced:
            self._last_counter_advancement = self._last_advancement
        self._event, self._position, self._counters = merged, position, counters
        final = event.get("phase") in _FINAL_PHASES
        if (self._last_flush is None or transition or first_root or final
                or now - self._last_flush >= self.interval_seconds):
            status = "advanced" if self._advanced_since_flush else "unchanged"
            self._persist(self._completed, now)
            self._line(status)

    def complete_requirement(self, requirement_id: str, site: Any) -> None:
        """Commit only the next accepted requirement, or an entire accepted pair."""
        index = len(self._completed)
        if index >= len(self._ids) or requirement_id != self._ids[index]:
            raise ValueError("only the next requirement in the ordered prefix can complete")
        if not _site_payload(site):
            raise ValueError("completed requirement needs a nonempty site or site-pair payload")
        detached = json.loads(_json(site))
        completed = self._completed + [{"id": requirement_id, "site": detached}]
        self._last_advancement = self._timestamp()
        self._advanced_since_flush = True
        now = time.monotonic()
        self._persist(completed, now)
        self._completed = completed
        self._completed_hash = self._prefix_hash()
        self._root_searches.clear()
        self._contact_refusals.clear()
        self._line("completed")
