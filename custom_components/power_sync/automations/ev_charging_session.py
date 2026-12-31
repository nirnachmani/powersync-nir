"""
EV Charging Session Tracking.

Tracks charging sessions with detailed energy, cost, and source breakdown.
Supports solar surplus vs grid charging attribution.
"""

import asyncio
import logging
import uuid
import json
import math
import os
import tempfile
import threading
import statistics
from dataclasses import dataclass, field, asdict
from datetime import datetime, timedelta, timezone
from typing import Optional, List, Dict, Any, Callable

from homeassistant.util import dt as dt_util
from enum import Enum
from pathlib import Path

_LOGGER = logging.getLogger(__name__)


def _parse_aware(s: str) -> datetime:
    """Parse an ISO timestamp and return a tz-aware datetime in HA's local tz.

    Handles three formats produced by past and current versions:
      - aware with offset (current): ``2026-04-30T22:57:34+09:30``
      - aware with Z (legacy UTC): ``2026-04-30T13:27:34Z``
      - naive (legacy pre-tz-fix): ``2026-04-30T13:27:34`` — assumed HA-local
    """
    parsed = datetime.fromisoformat(s.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt_util.DEFAULT_TIME_ZONE)
    return parsed


class ChargingSource(Enum):
    """Source of charging energy."""
    SOLAR_SURPLUS = "solar_surplus"
    GRID_OFFPEAK = "grid_offpeak"
    GRID_PEAK = "grid_peak"
    MIXED = "mixed"


def _bounded_source_split(source_split: tuple[float, float]) -> tuple[float, float]:
    grid, solar = source_split
    grid = min(max(grid, 0.0), 1.0) if math.isfinite(grid) else 0.0
    solar = min(max(solar, 0.0), 1.0 - grid) if math.isfinite(solar) else 0.0
    return grid, solar


def _reading_source(is_solar: bool | None, source_split: tuple[float, float] | None = None) -> str:
    if source_split is not None:
        grid, solar = _bounded_source_split(source_split)
        if grid >= 1.0 - 1e-9:
            return ChargingSource.GRID_PEAK.value
        if solar >= 1.0 - 1e-9:
            return ChargingSource.SOLAR_SURPLUS.value
        return ChargingSource.MIXED.value
    if is_solar is None:
        return ChargingSource.MIXED.value
    return ChargingSource.SOLAR_SURPLUS.value if is_solar else ChargingSource.GRID_PEAK.value


@dataclass
class ChargingSegment:
    """A continuous charging segment with consistent source."""
    start_time: str  # ISO format
    end_time: Optional[str] = None
    source: str = "solar_surplus"  # ChargingSource value
    energy_kwh: float = 0.0
    avg_power_kw: float = 0.0
    avg_amps: int = 0
    solar_power_kwh: float = 0.0
    grid_power_kwh: float = 0.0
    cost_cents: float = 0.0
    savings_cents: float = 0.0  # vs grid charging

    def to_dict(self) -> dict:
        """Convert to dictionary for JSON serialization."""
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> "ChargingSegment":
        """Create from dictionary."""
        return cls(**data)


@dataclass
class ChargingSession:
    """A complete EV charging session from start to stop."""
    id: str
    vehicle_id: str
    start_time: str  # ISO format
    loadpoint_id: Optional[str] = None
    # ``vehicle_id`` remains the history key; shared loadpoints also record
    # the logical profile that owned this session.
    logical_vehicle_id: Optional[str] = None
    end_time: Optional[str] = None

    # Energy tracking
    total_energy_kwh: float = 0.0
    solar_energy_kwh: float = 0.0
    grid_energy_kwh: float = 0.0
    solar_percentage: float = 0.0

    # Cost tracking
    total_cost_cents: float = 0.0
    grid_cost_avoided_cents: float = 0.0  # What it would have cost at grid rates
    export_revenue_lost_cents: float = 0.0  # FiT we didn't get
    net_savings_cents: float = 0.0

    # Vehicle state
    start_soc: Optional[int] = None
    end_soc: Optional[int] = None
    target_soc: Optional[int] = None
    start_soc_entity: Optional[str] = None
    start_soc_time: Optional[str] = None
    start_soc_source: Optional[str] = None
    end_soc_entity: Optional[str] = None
    end_soc_time: Optional[str] = None
    end_soc_source: Optional[str] = None

    # Session metadata
    mode: str = "solar_surplus"  # or "battery_target", "scheduled", "boost"
    completed: bool = False
    pending: bool = False
    stopped_reason: Optional[str] = None  # "target_reached", "unplugged", "manual", "time_window"

    # Detailed segments
    segments: List[ChargingSegment] = field(default_factory=list)

    # Timestamp of last reading for elapsed time calculation
    last_reading_time: Optional[str] = None

    # Running totals for segment tracking
    _current_segment_start: Optional[str] = field(default=None, repr=False)
    _current_segment_source: Optional[str] = field(default=None, repr=False)
    _current_segment_readings: List[dict] = field(default_factory=list, repr=False)
    _promoted_from_pending: bool = field(default=False, repr=False)
    _solar_discovery_active: bool = field(default=False, repr=False)

    def to_dict(self) -> dict:
        """Convert to dictionary for JSON serialization."""
        data = {
            "id": self.id,
            "vehicle_id": self.vehicle_id,
            "logical_vehicle_id": self.logical_vehicle_id,
            "loadpoint_id": self.loadpoint_id,
            "start_time": self.start_time,
            "end_time": self.end_time,
            "total_energy_kwh": self.total_energy_kwh,
            "solar_energy_kwh": self.solar_energy_kwh,
            "grid_energy_kwh": self.grid_energy_kwh,
            "solar_percentage": self.solar_percentage,
            "total_cost_cents": self.total_cost_cents,
            "grid_cost_avoided_cents": self.grid_cost_avoided_cents,
            "export_revenue_lost_cents": self.export_revenue_lost_cents,
            "net_savings_cents": self.net_savings_cents,
            "start_soc": self.start_soc,
            "end_soc": self.end_soc,
            "target_soc": self.target_soc,
            "start_soc_entity": self.start_soc_entity,
            "start_soc_time": self.start_soc_time,
            "start_soc_source": self.start_soc_source,
            "end_soc_entity": self.end_soc_entity,
            "end_soc_time": self.end_soc_time,
            "end_soc_source": self.end_soc_source,
            "mode": self.mode,
            "completed": self.completed,
            "pending": self.pending,
            "stopped_reason": self.stopped_reason,
            "last_reading_time": self.last_reading_time,
            "segments": [s.to_dict() if isinstance(s, ChargingSegment) else s for s in self.segments],
        }
        return data

    @classmethod
    def from_dict(cls, data: dict) -> "ChargingSession":
        """Create from dictionary."""
        segments = [
            ChargingSegment.from_dict(s) if isinstance(s, dict) else s
            for s in data.get("segments", [])
        ]
        return cls(
            id=data["id"],
            vehicle_id=data["vehicle_id"],
            logical_vehicle_id=data.get("logical_vehicle_id", data["vehicle_id"]),
            start_time=data["start_time"],
            loadpoint_id=data.get("loadpoint_id"),
            end_time=data.get("end_time"),
            total_energy_kwh=data.get("total_energy_kwh", 0.0),
            solar_energy_kwh=data.get("solar_energy_kwh", 0.0),
            grid_energy_kwh=data.get("grid_energy_kwh", 0.0),
            solar_percentage=data.get("solar_percentage", 0.0),
            total_cost_cents=data.get("total_cost_cents", 0.0),
            grid_cost_avoided_cents=data.get("grid_cost_avoided_cents", 0.0),
            export_revenue_lost_cents=data.get("export_revenue_lost_cents", 0.0),
            net_savings_cents=data.get("net_savings_cents", 0.0),
            start_soc=data.get("start_soc"),
            end_soc=data.get("end_soc"),
            target_soc=data.get("target_soc"),
            start_soc_entity=data.get("start_soc_entity"),
            start_soc_time=data.get("start_soc_time"),
            start_soc_source=data.get("start_soc_source"),
            end_soc_entity=data.get("end_soc_entity"),
            end_soc_time=data.get("end_soc_time"),
            end_soc_source=data.get("end_soc_source"),
            mode=data.get("mode", "solar_surplus"),
            completed=data.get("completed", False),
            pending=data.get("pending", False),
            stopped_reason=data.get("stopped_reason"),
            last_reading_time=data.get("last_reading_time"),
            segments=segments,
        )

    @property
    def duration_minutes(self) -> float:
        """Calculate session duration in minutes."""
        try:
            if not self.end_time:
                end = dt_util.now()
            else:
                end = _parse_aware(self.end_time)
            start = _parse_aware(self.start_time)
            return (end - start).total_seconds() / 60
        except (ValueError, TypeError):
            return 0.0

    def start_segment(self, source: str) -> None:
        """Start a new charging segment."""
        # Close any existing segment first
        if self._current_segment_start:
            self.end_segment()

        self._current_segment_start = dt_util.now().isoformat()
        self._current_segment_source = source
        self._current_segment_readings = []

    def add_reading(
        self,
        power_kw: float,
        amps: int,
        is_solar: bool | None,
        import_price_cents: float,
        export_price_cents: float,
        source_split: tuple[float, float] | None = None,
    ) -> None:
        """Add a power reading to the current segment.

        Args:
            power_kw: Current charging power in kW
            amps: Current charging amps
            is_solar: True for solar, False for grid, None for mixed or unknown
            import_price_cents: Grid import price in cents/kWh
            export_price_cents: Feed-in tariff in cents/kWh
            source_split: Meter-based (grid, solar) fractions; the rest is unpriced.
        """
        # Clamp negative power values (sensor glitches)
        power_kw = max(0.0, power_kw)

        if not self._current_segment_start:
            self.start_segment(_reading_source(is_solar, source_split))

        # Calculate elapsed time from last reading
        now = dt_util.now()
        if self.last_reading_time:
            try:
                last = _parse_aware(self.last_reading_time)
                interval_seconds = (now - last).total_seconds()
                # Cap at 120s to avoid huge energy spikes from delayed readings
                interval_seconds = min(interval_seconds, 120.0)
            except (ValueError, TypeError):
                interval_seconds = 30.0
        elif self._promoted_from_pending:
            # Do not extrapolate the first reading into the idle monitor.
            interval_seconds = max(0., min(30., (now - _parse_aware(self.start_time)).total_seconds()))
        else:
            # First reading — default to 30s
            interval_seconds = 30.0
        self.last_reading_time = now.isoformat()

        # Calculate energy for this interval
        energy_kwh = (power_kw * interval_seconds) / 3600

        # Determine cost and savings
        if source_split is not None:
            grid_share, solar_share = _bounded_source_split(source_split)
            grid_kwh = energy_kwh * grid_share
            solar_kwh = energy_kwh * solar_share
            cost_cents = grid_kwh * import_price_cents + solar_kwh * export_price_cents
            savings_cents = solar_kwh * import_price_cents
        elif is_solar:
            # Using solar surplus - cost is the FiT we're not getting
            cost_cents = energy_kwh * export_price_cents
            # Savings is what we would have paid for grid
            savings_cents = energy_kwh * import_price_cents
            solar_kwh = energy_kwh
            grid_kwh = 0.0
        elif is_solar is False:
            # Using grid power
            cost_cents = energy_kwh * import_price_cents
            savings_cents = 0.0
            solar_kwh = 0.0
            grid_kwh = energy_kwh
        else:
            # Count charging energy without inventing its source or cost.
            cost_cents = savings_cents = solar_kwh = grid_kwh = 0.0

        # Store reading for segment aggregation
        self._current_segment_readings.append({
            "timestamp": dt_util.now().isoformat(),
            "power_kw": power_kw,
            "amps": amps,
            "energy_kwh": energy_kwh,
            "solar_kwh": solar_kwh,
            "grid_kwh": grid_kwh,
            "cost_cents": cost_cents,
            "savings_cents": savings_cents,
        })

        # Update session totals
        self.total_energy_kwh += energy_kwh
        self.solar_energy_kwh += solar_kwh
        self.grid_energy_kwh += grid_kwh
        self.total_cost_cents += cost_cents

        # Cost avoided is grid price for solar energy used
        if solar_kwh:
            self.grid_cost_avoided_cents += savings_cents
            self.export_revenue_lost_cents += solar_kwh * export_price_cents

        # Update solar percentage
        if self.total_energy_kwh > 0:
            self.solar_percentage = (self.solar_energy_kwh / self.total_energy_kwh) * 100

        # Calculate net savings
        self.net_savings_cents = self.grid_cost_avoided_cents - self.export_revenue_lost_cents

    def end_segment(self) -> Optional[ChargingSegment]:
        """End the current segment and return it."""
        if not self._current_segment_start or not self._current_segment_readings:
            return None

        readings = self._current_segment_readings

        # Aggregate readings into segment
        segment = ChargingSegment(
            start_time=self._current_segment_start,
            end_time=dt_util.now().isoformat(),
            source=self._current_segment_source or ChargingSource.MIXED.value,
            energy_kwh=sum(r["energy_kwh"] for r in readings),
            avg_power_kw=statistics.mean(r["power_kw"] for r in readings) if readings else 0,
            avg_amps=int(statistics.mean(r["amps"] for r in readings)) if readings else 0,
            solar_power_kwh=sum(r["solar_kwh"] for r in readings),
            grid_power_kwh=sum(r["grid_kwh"] for r in readings),
            cost_cents=sum(r["cost_cents"] for r in readings),
            savings_cents=sum(r["savings_cents"] for r in readings),
        )

        self.segments.append(segment)

        # Reset segment tracking
        self._current_segment_start = None
        self._current_segment_source = None
        self._current_segment_readings = []

        return segment


_history_path_locks: dict[str, threading.Lock] = {}
_history_path_locks_guard = threading.Lock()


def _history_path_lock(path: Path) -> threading.Lock:
    """Serialize read/merge/replace across managers and executor threads."""
    with _history_path_locks_guard:
        return _history_path_locks.setdefault(os.path.abspath(path), threading.Lock())


class ChargingSessionManager:
    """Manages charging sessions and calculates statistics."""

    def __init__(self, hass, storage_path: Optional[Path] = None):
        """Initialize the session manager.

        Args:
            hass: Home Assistant instance
            storage_path: Path to store session data (default: HA config dir)
        """
        self.hass = hass
        self.active_sessions: Dict[str, ChargingSession] = {}
        self._storage_path = storage_path
        self._session_lock = asyncio.Lock()
        self._history_load_lock = asyncio.Lock()
        self._history_save_lock = asyncio.Lock()
        self._history_generation = 0
        self._history_saved_generation = 0
        self._history_retry_handle = None
        self._history_task = None
        self._closing = False
        self._pending_history: Dict[str, ChargingSession] = {}
        self.history_last_error = None

        # Load existing sessions on init
        self._sessions_cache: List[ChargingSession] = []
        self._cache_loaded = False
        self._last_cleanup_time: float = 0

    @property
    def storage_path(self) -> Path:
        """Get the storage path for session data."""
        if self._storage_path:
            return self._storage_path
        # Default to HA config directory
        return Path(self.hass.config.config_dir) / "power_sync_ev_sessions.json"

    @property
    def history_dirty(self) -> bool:
        """Whether finalized history still needs to be persisted."""
        return self._history_generation != self._history_saved_generation

    async def _load_sessions(self, *, refresh: bool = False) -> None:
        """Load sessions from storage."""
        if self._cache_loaded and not refresh:
            return

        async with self._history_load_lock:
            if self._cache_loaded and not refresh:
                return
            try:
                def _read_file():
                    try:
                        with open(self.storage_path, "r") as f:
                            return json.load(f)
                    except FileNotFoundError:
                        return {"sessions": []}

                data = await self.hass.async_add_executor_job(_read_file)
                if not isinstance(data, dict) or not isinstance(data.get("sessions"), list):
                    raise ValueError("invalid session history format")
                loaded = [
                    ChargingSession.from_dict(s) for s in data["sessions"]
                ]
                pending_ids = {session.id for session in self._sessions_cache}
                self._sessions_cache = [s for s in loaded if s.id not in pending_ids] + self._sessions_cache
                _LOGGER.info(f"Loaded {len(self._sessions_cache)} charging sessions from storage")
                self._cache_loaded = True
            except Exception as e:
                self.history_last_error = str(e)
                _LOGGER.error("Failed to load sessions from storage; refusing to overwrite history: %s", e)

    def _schedule_history_save(self, delay: float = 0) -> None:
        """Keep at most one timer for pending history work."""
        if self._history_retry_handle is not None:
            return

        def start_save():
            self._history_retry_handle = None
            if self._history_save_lock.locked() or (self._history_task and not self._history_task.done()):
                self._schedule_history_save(30)
                return
            self._history_task = asyncio.create_task(self._save_sessions())

        self._history_retry_handle = asyncio.get_running_loop().call_later(delay, start_save)

    async def _save_sessions(self) -> None:
        """Save sessions, retaining retries even if cancelled before I/O."""
        try:
            await self._save_sessions_locked()
        except asyncio.CancelledError:
            if self.history_dirty:
                self._schedule_history_save(30)
            raise

    async def _save_sessions_locked(self) -> None:
        """Save sessions to storage."""
        async with self._history_save_lock:
            if not self.history_dirty:
                return
            try:
                await self._load_sessions()
                if not self._cache_loaded:
                    raise RuntimeError("history load failed; refusing to overwrite existing history")
                # Keep last 365 days of sessions
                cutoff = dt_util.now() - timedelta(days=365)
                cutoff_str = cutoff.isoformat()

                generation = self._history_generation
                sessions_to_save = [
                    s.to_dict() for s in self._pending_history.values()
                    if s.start_time >= cutoff_str
                ]

                pending_snapshot = dict(self._pending_history)
                pending_ids = set(pending_snapshot)

                def _write_file():
                    path = self.storage_path
                    with _history_path_lock(path):
                        try:
                            with open(path, "r") as f:
                                data = json.load(f)
                        except FileNotFoundError:
                            data = {"sessions": []}
                        if not isinstance(data, dict) or not isinstance(data.get("sessions"), list):
                            raise ValueError("invalid session history format")
                        existing = [ChargingSession.from_dict(s) for s in data["sessions"]]
                        merged = [s.to_dict() for s in existing if s.id not in pending_ids and s.start_time >= cutoff_str] + sessions_to_save
                        name = None
                        try:
                            with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, prefix=f".{path.name}.", delete=False) as f:
                                name = f.name
                                json.dump({"sessions": merged}, f, indent=2)
                                f.flush()
                                os.fsync(f.fileno())
                            os.replace(name, path)
                        finally:
                            if name is not None and os.path.exists(name):
                                os.unlink(name)
                        return merged

                job = asyncio.ensure_future(self.hass.async_add_executor_job(_write_file))
                try:
                    merged = await asyncio.shield(job)
                except asyncio.CancelledError:
                    # An executor cannot be cancelled: drain it and keep dirty.
                    self._schedule_history_save(30)
                    while not job.done():
                        try:
                            await asyncio.shield(job)
                        except asyncio.CancelledError:
                            continue
                        except Exception:
                            break
                    # Retrieve any exception without treating it as a save.
                    if not job.cancelled():
                        job.exception()
                    raise
                for session_id in pending_ids:
                    if self._pending_history.get(session_id) is pending_snapshot[session_id]:
                        self._pending_history.pop(session_id, None)
                # Include other managers' disk history without losing newer work.
                pending = self._pending_history
                self._sessions_cache = [
                    ChargingSession.from_dict(item) for item in merged
                    if item["id"] not in pending
                ] + list(pending.values())
                self._history_saved_generation = generation
                self.history_last_error = None
                _LOGGER.debug(f"Saved {len(sessions_to_save)} charging sessions to storage")
                if self.history_dirty:
                    self._schedule_history_save()
                elif self._history_retry_handle is not None:
                    self._history_retry_handle.cancel()
                    self._history_retry_handle = None
            except Exception as e:
                self.history_last_error = str(e)
                _LOGGER.error("Failed to save charging session history; retrying: %s", e)
                self._schedule_history_save(30)

    async def async_flush_history(self) -> bool:
        """Drain in-flight work; retain failed data and retry in memory."""
        if self._history_retry_handle is not None:
            self._history_retry_handle.cancel()
            self._history_retry_handle = None
        await self._save_sessions()
        return not self.history_dirty

    async def async_close(self) -> bool:
        """Fence starts, finalize active sessions, and flush on integration unload.

        Returns False if history could not be saved; pending data remains in
        memory with its retry scheduled. This does not control any hardware.
        """
        self._closing = True
        async with self._session_lock:
            for key in list(self.active_sessions):
                await self._end_session_unlocked(key, "ha_restart")
        # A scheduled task may not yet have acquired the save lock. Drain it
        # before flushing the remaining generation, not merely the lock owner.
        task = self._history_task
        if task is not None and task is not asyncio.current_task():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                # Only a cancelled child is recoverable; propagate cancellation
                # of this close even if the child was also cancelled.
                current_task = asyncio.current_task()
                if current_task is None or current_task.cancelling() or not task.cancelled():
                    raise
        saved = await self.async_flush_history()
        if not saved:
            _LOGGER.error(
                "EV session history is not saved on unload; retry remains in memory "
                "and history may be lost if Home Assistant stops: %s",
                self.history_last_error,
            )
        return saved

    async def start_session(
        self,
        vehicle_id: str,
        mode: str,
        start_soc: Optional[int] = None,
        target_soc: Optional[int] = None,
        loadpoint_id: Optional[str] = None,
        start_time: datetime | None = None,
        logical_vehicle_id: Optional[str] = None,
        start_soc_entity: Optional[str] = None,
        start_soc_time: Optional[str] = None,
        start_soc_source: Optional[str] = None,
        pending: bool = False,
        continuation_guard: Callable[[], bool] | None = None,
    ) -> ChargingSession:
        """Start a new charging session.

        Args:
            vehicle_id: Vehicle identifier
            mode: Charging mode (solar_surplus, battery_target, scheduled, boost)
            start_soc: Starting state of charge (%)
            target_soc: Target state of charge (%)

        Returns:
            New ChargingSession instance
        """
        async with self._session_lock:
            if self._closing:
                raise RuntimeError("Charging session manager is closing")
            await self._load_sessions()
            if self._closing:
                raise RuntimeError("Charging session manager is closing")
            session_key = loadpoint_id or vehicle_id

            # Reload recovery may only open a new history segment for an
            # unclaimed loadpoint whose live proof still matches after load.
            if continuation_guard is not None and (
                session_key in self.active_sessions or not continuation_guard()
            ):
                raise RuntimeError("Charging session recovery no longer matches the loadpoint")

            # End any existing session for this physical loadpoint.
            if session_key in self.active_sessions:
                await self._end_session_unlocked(session_key, "new_session_started")

            session = ChargingSession(
                id=str(uuid.uuid4()),
                vehicle_id=vehicle_id,
                logical_vehicle_id=logical_vehicle_id or vehicle_id,
                start_time=(start_time or dt_util.now()).isoformat(),
                loadpoint_id=loadpoint_id,
                mode=mode,
                start_soc=start_soc,
                target_soc=target_soc,
                start_soc_entity=start_soc_entity,
                start_soc_time=start_soc_time,
                start_soc_source=start_soc_source,
                pending=pending,
            )

            self.active_sessions[session_key] = session
            _LOGGER.info(f"Started charging session {session.id} for {vehicle_id} (mode={mode})")

            return session

    async def promote_pending_session(
        self, loadpoint_id: str, logical_vehicle_id: str, session_id: str,
        *, still_selected=None, accept_solar_discovery: bool = False,
    ) -> bool:
        """Confirm only the exact pending session belonging to this profile."""
        async with self._session_lock:
            session = self.active_sessions.get(loadpoint_id)
            if (
                session is None
                or session.completed
                or not session.pending
                or session._solar_discovery_active != accept_solar_discovery
                or (session.logical_vehicle_id or session.vehicle_id) != logical_vehicle_id
                or session.id != session_id
                or (still_selected is not None and not still_selected())
            ):
                return False
            # The pending record's clock belongs to the idle monitor, not to
            # charging. Rebase the history start with the exact promotion;
            # leave last_reading_time empty until an actual energy sample.
            session.start_time = dt_util.now().isoformat()
            session._promoted_from_pending = True
            session._solar_discovery_active = False
            session.pending = False
            return True

    async def transfer_idle_session_attribution(
        self,
        loadpoint_id: str,
        from_vehicle_id: str,
        to_vehicle_id: str,
        *,
        fresh_idle: bool,
        history_idle_confirmed: bool = False,
        end_soc: Optional[int] = None,
        end_soc_entity: Optional[str] = None,
        end_soc_time: Optional[str] = None,
        end_soc_source: Optional[str] = None,
    ) -> bool:
        """Close an outgoing logical session after a fresh idle handoff proof.

        Idle proves that the outgoing logical vehicle stopped. It never proves
        the incoming vehicle began, so this deliberately creates no B session.
        """
        if (
            not fresh_idle
            or not loadpoint_id
            or not from_vehicle_id
            or not to_vehicle_id
            or from_vehicle_id == to_vehicle_id
        ):
            return False

        async with self._session_lock:
            session = self.active_sessions.get(loadpoint_id)
            if (
                session is None
                or session.completed
                or session.loadpoint_id != loadpoint_id
                or (session.logical_vehicle_id or session.vehicle_id) != from_vehicle_id
            ):
                return False
            await self._end_session_unlocked(
                loadpoint_id,
                "profile_handoff_idle",
                end_soc,
                end_soc_entity,
                end_soc_time,
                end_soc_source,
                fresh_idle=history_idle_confirmed,
            )
            return True

    async def update_session(
        self,
        vehicle_id: str,
        power_kw: float,
        amps: int,
        is_solar: bool | None,
        import_price_cents: float = 30.0,
        export_price_cents: float = 8.0,
        battery_soc: Optional[int] = None,
        source_split: tuple[float, float] | None = None,
    ) -> Optional[ChargingSession]:
        """Update session with new power reading.

        Called periodically (every 30s) during charging.

        Args:
            vehicle_id: Vehicle identifier
            power_kw: Current charging power in kW
            amps: Current charging amps
            is_solar: True for solar, False for grid, None for mixed or unknown
            import_price_cents: Grid import price (cents/kWh)
            export_price_cents: Feed-in tariff (cents/kWh)
            battery_soc: Current battery SoC (if available)
            source_split: Meter-based (grid, solar) fractions for this reading

        Returns:
            Updated session or None if no active session
        """
        session = self.active_sessions.get(vehicle_id)
        if not session or session.pending or session._solar_discovery_active:
            return None

        source = _reading_source(is_solar, source_split)

        # Check if source changed - if so, end current segment and start new one
        if session._current_segment_source and session._current_segment_source != source:
            session.end_segment()
            session.start_segment(source)
        elif not session._current_segment_start:
            session.start_segment(source)

        # Add the reading
        session.add_reading(
            power_kw=power_kw,
            amps=amps,
            is_solar=is_solar,
            import_price_cents=import_price_cents,
            export_price_cents=export_price_cents,
            source_split=source_split,
        )

        return session

    async def discard_unstarted_monitor(self, loadpoint_id: str, session_id: str, *, still_current) -> bool:
        """Remove only a never-dispatched pending monitor, not a charging record."""
        async with self._session_lock:
            session = self.active_sessions.get(loadpoint_id)
            if not still_current():
                return False
            if session is None:
                return True
            if session.id != session_id or not session.pending or session.last_reading_time is not None:
                return False
            del self.active_sessions[loadpoint_id]
            return True

    async def end_session(
        self,
        vehicle_id: str,
        reason: str,
        end_soc: Optional[int] = None,
        end_soc_entity: Optional[str] = None,
        end_soc_time: Optional[str] = None,
        end_soc_source: Optional[str] = None,
        *,
        fresh_idle: bool = False,
        expected_session_id: Optional[str] = None,
    ) -> Optional[ChargingSession]:
        """End a charging session and persist to storage.

        Args:
            vehicle_id: Vehicle identifier
            reason: Why the session ended
            end_soc: Ending state of charge (%)

        Returns:
            Completed session or None if no active session
        """
        async with self._session_lock:
            current = self.active_sessions.get(vehicle_id)
            if expected_session_id is not None and (
                current is None or current.id != expected_session_id
            ):
                return None
            return await self._end_session_unlocked(
                vehicle_id, reason, end_soc, end_soc_entity, end_soc_time, end_soc_source,
                fresh_idle=fresh_idle,
            )

    async def _end_session_unlocked(
        self,
        vehicle_id: str,
        reason: str,
        end_soc: Optional[int] = None,
        end_soc_entity: Optional[str] = None,
        end_soc_time: Optional[str] = None,
        end_soc_source: Optional[str] = None,
        *,
        fresh_idle: bool = False,
    ) -> Optional[ChargingSession]:
        """End a charging session (caller must hold _session_lock)."""
        session = self.active_sessions.pop(vehicle_id, None)
        if not session:
            return None

        if session.pending and (fresh_idle or session._solar_discovery_active):
            return session

        # Shared logical profiles may never inherit a physical/site or cached
        # SoC value. A valid profile-owned state sample is explicitly marked.
        if (
            str(session.logical_vehicle_id or session.vehicle_id).startswith("shared_ev_profile_")
            and end_soc_source != "state"
        ):
            end_soc = None
            end_soc_entity = None
            end_soc_time = None
            end_soc_source = None

        # End any active segment
        session.end_segment()

        # Finalize session
        session.end_time = dt_util.now().isoformat()
        session.completed = True
        session.stopped_reason = reason
        session.end_soc = end_soc
        session.end_soc_entity = end_soc_entity
        session.end_soc_time = end_soc_time
        session.end_soc_source = end_soc_source

        # Retain the exact completed session; persistence must not delay stop/release.
        self._sessions_cache.append(session)
        self._pending_history[session.id] = session
        self._history_generation += 1
        self._schedule_history_save()

        _LOGGER.info(
            f"Ended charging session {session.id}: "
            f"{session.total_energy_kwh:.2f} kWh "
            f"({session.solar_percentage:.0f}% solar), "
            f"cost=${session.total_cost_cents/100:.2f}, "
            f"saved=${session.net_savings_cents/100:.2f}"
        )

        return session

    async def cleanup_stale_sessions(self, timeout_minutes: int = 30) -> list[str]:
        """End sessions that haven't received an update in timeout_minutes.

        Throttled to run at most once every 5 minutes to avoid overhead.
        """
        import time as _time

        now_mono = _time.monotonic()
        if now_mono - self._last_cleanup_time < 300:  # 5 min throttle
            return []
        self._last_cleanup_time = now_mono

        now = dt_util.now()
        stale: list[tuple[str, ChargingSession]] = []
        for vehicle_id, session in list(self.active_sessions.items()):
            # A waiting controller can legitimately have no readings for hours.
            # Its exact ID remains part of the physical ownership/stop fence.
            if session.pending:
                continue
            last_time_str = session.last_reading_time or session.start_time
            if last_time_str:
                try:
                    last = _parse_aware(last_time_str)
                    if (now - last).total_seconds() >= timeout_minutes * 60:
                        stale.append((vehicle_id, session))
                except (ValueError, TypeError):
                    pass
        ended = []
        for vehicle_id, expected_session in stale:
            async with self._session_lock:
                if self.active_sessions.get(vehicle_id) is not expected_session or expected_session.pending:
                    continue
                _LOGGER.warning(
                    "EV session for %s stale (>%d min since last update) — auto-ending",
                    vehicle_id, timeout_minutes,
                )
                await self._end_session_unlocked(vehicle_id, reason="stale_timeout")
                ended.append(vehicle_id)
        return ended

    async def get_active_session(self, vehicle_id: str) -> Optional[ChargingSession]:
        """Get the active session for a vehicle."""
        return self.active_sessions.get(vehicle_id)

    async def get_session_history(
        self,
        vehicle_id: Optional[str] = None,
        days: int = 30,
        limit: int = 100,
    ) -> List[ChargingSession]:
        """Get historical charging sessions.

        Args:
            vehicle_id: Filter by vehicle (None for all)
            days: Number of days to look back
            limit: Maximum sessions to return

        Returns:
            List of completed sessions, newest first
        """
        # Merge disk history on reads: an older manager may have retried late.
        await self._load_sessions(refresh=True)

        cutoff = dt_util.now() - timedelta(days=days)
        cutoff_str = cutoff.isoformat()

        sessions = [
            s for s in self._sessions_cache
            if s.completed and s.start_time >= cutoff_str
            and (
                vehicle_id is None
                or (s.logical_vehicle_id or s.vehicle_id) == vehicle_id
            )
        ]

        # Sort by start time, newest first
        sessions.sort(key=lambda s: s.start_time, reverse=True)

        return sessions[:limit]

    async def get_statistics(
        self,
        vehicle_id: Optional[str] = None,
        days: int = 30,
    ) -> dict:
        """Calculate charging statistics.

        Args:
            vehicle_id: Filter by vehicle (None for all)
            days: Number of days to analyze

        Returns:
            Dictionary with statistics
        """
        sessions = await self.get_session_history(vehicle_id, days, limit=10000)

        if not sessions:
            return {
                "period_days": days,
                "total_sessions": 0,
                "total_energy_kwh": 0,
                "solar_energy_kwh": 0,
                "grid_energy_kwh": 0,
                "solar_percentage": 0,
                "total_cost_dollars": 0,
                "total_savings_dollars": 0,
                "avg_cost_per_kwh_cents": 0,
                "avg_session_duration_minutes": 0,
                "avg_session_energy_kwh": 0,
                "by_vehicle": {},
                "by_day": [],
            }

        # Calculate totals
        total_energy = sum(s.total_energy_kwh for s in sessions)
        solar_energy = sum(s.solar_energy_kwh for s in sessions)
        grid_energy = sum(s.grid_energy_kwh for s in sessions)
        total_cost = sum(s.total_cost_cents for s in sessions)
        total_savings = sum(s.net_savings_cents for s in sessions)

        # Calculate per-vehicle stats
        by_vehicle: Dict[str, dict] = {}
        for session in sessions:
            vid = session.vehicle_id
            if vid not in by_vehicle:
                by_vehicle[vid] = {
                    "sessions": 0,
                    "energy_kwh": 0,
                    "solar_energy_kwh": 0,
                    "savings_dollars": 0,
                }
            by_vehicle[vid]["sessions"] += 1
            by_vehicle[vid]["energy_kwh"] += session.total_energy_kwh
            by_vehicle[vid]["solar_energy_kwh"] += session.solar_energy_kwh
            by_vehicle[vid]["savings_dollars"] += session.net_savings_cents / 100

        # Add solar percentage to each vehicle
        for vid, stats in by_vehicle.items():
            if stats["energy_kwh"] > 0:
                stats["solar_percentage"] = (stats["solar_energy_kwh"] / stats["energy_kwh"]) * 100
            else:
                stats["solar_percentage"] = 0

        # Calculate daily totals
        by_day: Dict[str, dict] = {}
        for session in sessions:
            day = session.start_time[:10]  # YYYY-MM-DD
            if day not in by_day:
                by_day[day] = {
                    "date": day,
                    "energy_kwh": 0,
                    "solar_kwh": 0,
                    "cost_cents": 0,
                }
            by_day[day]["energy_kwh"] += session.total_energy_kwh
            by_day[day]["solar_kwh"] += session.solar_energy_kwh
            by_day[day]["cost_cents"] += session.total_cost_cents

        # Sort days chronologically
        daily_list = sorted(by_day.values(), key=lambda d: d["date"])

        # Calculate averages
        durations = [s.duration_minutes for s in sessions]
        energies = [s.total_energy_kwh for s in sessions]

        return {
            "period_days": days,
            "total_sessions": len(sessions),
            "total_energy_kwh": round(total_energy, 2),
            "solar_energy_kwh": round(solar_energy, 2),
            "grid_energy_kwh": round(grid_energy, 2),
            "solar_percentage": round((solar_energy / total_energy * 100) if total_energy > 0 else 0, 1),
            "total_cost_dollars": round(total_cost / 100, 2),
            "total_savings_dollars": round(total_savings / 100, 2),
            "avg_cost_per_kwh_cents": round((total_cost / total_energy) if total_energy > 0 else 0, 1),
            "avg_session_duration_minutes": round(statistics.mean(durations) if durations else 0, 1),
            "avg_session_energy_kwh": round(statistics.mean(energies) if energies else 0, 2),
            "by_vehicle": by_vehicle,
            "by_day": daily_list,
            "environmental": {
                "co2_avoided_kg": round(solar_energy * 0.5, 1),  # ~0.5kg CO2 per kWh from grid
                "trees_equivalent": round(solar_energy * 0.5 / 21, 1),  # ~21kg CO2 per tree per year
            },
            "cost_comparison": {
                "equivalent_petrol_dollars": round(self._calculate_petrol_equivalent(total_energy), 2),
            },
        }

    def _calculate_petrol_equivalent(self, energy_kwh: float) -> float:
        """Calculate equivalent petrol cost for same distance.

        Assumes:
        - 6 km/kWh for EV
        - 12 km/L for petrol car
        - $2.00/L petrol price
        """
        ev_km = energy_kwh * 6
        petrol_litres = ev_km / 12
        return petrol_litres * 2.0

    async def get_energy_today(self) -> dict[str, Any] | None:
        """Summarize measured session energy without changing history or ownership."""
        await self._load_sessions()
        if not self._cache_loaded:
            return None
        now = dt_util.now()
        midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
        # Prefilter loosely because legacy timestamps can have a different offset.
        earliest_day = (midnight - timedelta(days=2)).date().isoformat()
        sessions = [session for session in self._sessions_cache
                    if session.completed and (session.end_time or session.start_time) >= earliest_day]
        sessions.extend(self.active_sessions.values())
        return {**energy_in_window(sessions, midnight, now), "since": midnight.isoformat()}


def _window_overlap_fraction(start, end, window_start, window_end) -> float:
    try:
        begin = _parse_aware(start).astimezone(timezone.utc)
        finish = _parse_aware(end).astimezone(timezone.utc) if end else window_end
    except (TypeError, ValueError, AttributeError):
        return 0.0
    if finish < begin:
        return 0.0
    if finish == begin:
        return float(window_start <= begin <= window_end)
    overlap = (min(finish, window_end) - max(begin, window_start)).total_seconds()
    return max(0.0, overlap / (finish - begin).total_seconds())


def energy_in_window(sessions, start: datetime, end: datetime) -> dict[str, Any]:
    """Count open readings by timestamp and prorate closed measured segments."""
    start, end = start.astimezone(timezone.utc), end.astimezone(timezone.utc)

    def energy(value):
        try:
            number = float(value or 0.0)
        except (TypeError, ValueError):
            return 0.0
        return number if math.isfinite(number) and number > 0 else 0.0

    total = solar = grid = 0.0
    seen = set()
    contributing = 0
    for session in sessions:
        if session.pending or session.id in seen:
            continue
        seen.add(session.id)
        measured = session_solar = session_grid = represented = 0.0
        for segment in session.segments:
            amount = energy(segment.energy_kwh)
            represented += amount
            share = _window_overlap_fraction(segment.start_time, segment.end_time, start, end)
            measured += amount * share
            session_solar += energy(segment.solar_power_kwh) * share
            session_grid += energy(segment.grid_power_kwh) * share
        for reading in session._current_segment_readings:
            amount = energy(reading.get("energy_kwh"))
            represented += amount
            try:
                at = _parse_aware(reading["timestamp"]).astimezone(timezone.utc)
            except (KeyError, TypeError, ValueError, AttributeError):
                continue
            if start <= at <= end:
                measured += amount
                session_solar += energy(reading.get("solar_kwh"))
                session_grid += energy(reading.get("grid_kwh"))
        # Old summaries may have a total but no segments. Do not infer the source.
        residual = energy(session.total_energy_kwh) - represented
        if residual > 1e-6:
            measured += residual * _window_overlap_fraction(
                session.start_time, session.end_time or session.last_reading_time, start, end,
            )
        if measured > 1e-6:
            contributing += 1
            total += measured
            solar += session_solar
            grid += session_grid
    return {"energy_kwh": round(total, 3), "solar_energy_kwh": round(solar, 3),
            "grid_energy_kwh": round(grid, 3), "sessions": contributing}


# Global session manager instance (initialized by __init__.py)
_session_manager: Optional[ChargingSessionManager] = None


def get_session_manager() -> Optional[ChargingSessionManager]:
    """Get the global session manager instance."""
    return _session_manager


def set_session_manager(manager: ChargingSessionManager) -> None:
    """Set the global session manager instance."""
    global _session_manager
    _session_manager = manager
