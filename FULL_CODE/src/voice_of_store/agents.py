"""Multi-agent SaaS execution orchestrator and scheduler for Voice of Store."""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from .agent_workers import (
    AnalyticsIntelligenceAgent,
    IntakeStructuringAgent,
    ManagerDispatchAgent,
    RiskPredictionAgent,
    default_manager_entry,
)
from .rag import HybridRAGIndex

log = logging.getLogger(__name__)


@dataclass
class AgentStepTrace:
    """Execution telemetry for one agent stage."""

    agent_name: str
    status: str
    duration_ms: int
    summary: str
    handoff_metrics: dict[str, Any] = field(default_factory=dict)


class AgentOrchestrator:
    """Coordinates end-to-end automated execution and recurring SaaS scheduling."""

    def __init__(
        self,
        state: Any,
        issues_db: Any | None = None,
        rag: HybridRAGIndex | None = None,
        dispatcher: Callable[[str, str, list[dict[str, Any]]], dict[str, Any]] | None = None,
    ) -> None:
        self.state = state
        self.issues_db = issues_db
        self.rag = rag
        self.dispatcher = dispatcher
        self._lock = threading.Lock()
        self.agent1 = IntakeStructuringAgent()
        self.agent2 = RiskPredictionAgent()
        self.agent3 = ManagerDispatchAgent()
        self.agent4 = AnalyticsIntelligenceAgent()
        self.manager_directory: dict[str, dict[str, str]] = {
            sid: default_manager_entry(sid, sname, state.store_region.get(sid, ""))
            for sid, sname in getattr(state, "store_name", {}).items()
        }
        self.last_run: dict[str, Any] | None = None
        self.run_history: list[dict[str, Any]] = []
        self._scheduler_enabled = False
        self._interval_minutes = 60
        self._auto_dispatch = False
        self._scheduler_scope: dict[str, str] = {}
        self._timer: threading.Timer | None = None

    def set_manager(self, store_id: str, manager_name: str, manager_email: str) -> dict[str, str]:
        """Update or assign a specific store's manager routing entry."""
        sname = getattr(self.state, "store_name", {}).get(store_id, store_id)
        reg = getattr(self.state, "store_region", {}).get(store_id, "")
        entry = self.manager_directory.get(store_id) or default_manager_entry(store_id, sname, reg)
        entry["manager_name"] = manager_name.strip()[:80] or entry["manager_name"]
        entry["manager_email"] = manager_email.strip()[:120] or entry["manager_email"]
        self.manager_directory[store_id] = entry
        return entry

    def run_pipeline(
        self,
        scope: dict[str, str] | None = None,
        auto_dispatch: bool = False,
        dispatcher_override: Callable[[str, str, list[dict[str, Any]]], dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Execute Agents 1 -> 2 -> 3 -> 4 sequentially with full trace logs."""
        clean_scope = {k: str(v or "") for k, v in (scope or {}).items()}
        with self._lock:
            run_record = self._execute_stages(clean_scope, auto_dispatch, dispatcher_override)
            self.last_run = run_record
            self.run_history = ([run_record] + self.run_history)[:10]
            return run_record

    def _execute_stages(
        self,
        clean_scope: dict[str, str],
        auto_dispatch: bool,
        dispatcher_override: Callable[[str, str, list[dict[str, Any]]], dict[str, Any]] | None,
    ) -> dict[str, Any]:
        t0 = time.perf_counter()
        intake = self.agent1.run(self.state, clean_scope)
        t1 = time.perf_counter()
        predictions = self.agent2.run(self.state, intake)
        t2 = time.perf_counter()
        dispatch = self.agent3.run(
            predictions,
            self.manager_directory,
            issues_db=self.issues_db,
            dispatcher=dispatcher_override or self.dispatcher,
            auto_dispatch=auto_dispatch,
        )
        t3 = time.perf_counter()
        analytics = self.agent4.run(intake, predictions, dispatch, rag=self.rag)
        status3 = "awaiting_credentials" if dispatch["awaiting_credentials"] else "completed"
        traces = [
            self._trace(
                self.agent1.name,
                t0,
                f"Structured {intake['total_gathered']} remarks across {len(intake['by_sector'])} sectors",
                {"by_channel": intake["by_channel"]},
            ),
            self._trace(
                self.agent2.name,
                t1,
                f"Ranked {predictions['total_risk_items']} risk items ({predictions['high_critical_risk_count']} high/critical)",
            ),
            self._trace(
                self.agent3.name,
                t2,
                f"Prepared packets for {dispatch['stores_notified']} store managers ({dispatch['tickets_created']} new tickets)",
                status=status3,
            ),
            self._trace(
                self.agent4.name,
                t3,
                f"Updated multi-sector analytics & refreshed {analytics['rag_docs_indexed']} RAG docs",
            ),
        ]
        return {
            "run_id": f"RUN-{int(time.time())}",
            "timestamp": datetime.now(UTC).isoformat(),
            "scope": clean_scope,
            "auto_dispatch": auto_dispatch,
            "traces": traces,
            "intake_summary": {k: v for k, v in intake.items() if k != "records"},
            "predictions": predictions["predictions"][:20],
            "prediction_totals": {
                "total_risk_items": predictions["total_risk_items"],
                "high_critical_risk_count": predictions["high_critical_risk_count"],
            },
            "dispatch": dispatch,
            "analytics": analytics,
        }

    @staticmethod
    def _trace(
        name: str,
        start: float,
        summary: str,
        metrics: dict[str, Any] | None = None,
        status: str = "completed",
    ) -> dict[str, Any]:
        return {
            "agent": name,
            "status": status,
            "duration_ms": max(1, int((time.perf_counter() - start) * 1000)),
            "summary": summary,
            "metrics": metrics or {},
        }

    def configure_scheduler(
        self,
        enabled: bool,
        interval_minutes: int = 60,
        auto_dispatch: bool = False,
        scope: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        """Start or stop automated recurring execution of the 4-agent pipeline."""
        with self._lock:
            if self._timer is not None:
                self._timer.cancel()
                self._timer = None
            self._scheduler_enabled = bool(enabled)
            self._interval_minutes = max(5, min(1440, int(interval_minutes)))
            self._auto_dispatch = bool(auto_dispatch)
            self._scheduler_scope = {k: str(v or "") for k, v in (scope or {}).items()}
            if self._scheduler_enabled:
                self._schedule_next_unlocked()
            return self.scheduler_status()

    def _schedule_next_unlocked(self) -> None:
        timer = threading.Timer(self._interval_minutes * 60.0, self._tick)
        timer.daemon = True
        timer.start()
        self._timer = timer

    def _tick(self) -> None:
        if not self._scheduler_enabled:
            return
        try:
            self.run_pipeline(scope=self._scheduler_scope, auto_dispatch=self._auto_dispatch)
        except Exception:
            log.exception("Scheduled agent pipeline run failed")
        with self._lock:
            if self._scheduler_enabled:
                self._schedule_next_unlocked()

    def scheduler_status(self) -> dict[str, Any]:
        """Return current SaaS automation scheduler configuration."""
        return {
            "enabled": self._scheduler_enabled,
            "interval_minutes": self._interval_minutes,
            "auto_dispatch": self._auto_dispatch,
            "scope": dict(self._scheduler_scope),
        }
