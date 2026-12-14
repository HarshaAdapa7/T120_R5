"""Specialized SaaS agent workers for intake, risk prediction, dispatch, and analytics.

1. IntakeStructuringAgent: Gathers and structures comments across stores, channels, and sectors.
2. RiskPredictionAgent: Predicts issue risk scores, SLA urgency, and useful remediation actions.
3. ManagerDispatchAgent: Routes scoped action packets to specified store managers.
4. AnalyticsIntelligenceAgent: Computes multi-sector analytics and refreshes the Hybrid RAG index.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import pandas as pd

from . import config as C
from .issues_schema import SLA_HOURS, STATUS_ASSIGNED
from .rag import HybridRAGIndex, RAGDocument
from .routing import SAFETY_TYPES, action_window, next_step
from .text import redact

_SLUG = re.compile(r"[^a-z0-9]+")


def infer_store_format(store_name: str) -> str:
    """Derive retail store format tier from the store name."""
    lower = store_name.lower()
    if "hyper" in lower:
        return "Saffron Hyper"
    if "express" in lower:
        return "Saffron Express"
    return "Saffron Market"


def default_manager_entry(store_id: str, store_name: str, region: str) -> dict[str, str]:
    """Generate a deterministic SaaS store manager routing record."""
    slug = _SLUG.sub("-", store_name.lower()).strip("-")[:24] or store_id.lower()
    return {
        "store_id": store_id,
        "store_name": store_name,
        "region": region,
        "manager_name": f"Store Manager ({store_name.split(' ')[-1]})",
        "manager_email": f"mgr.{slug}@saffron-retail.local",
        "escalation_channel": "email_or_webhook",
    }


class IntakeStructuringAgent:
    """Agent 1: Gathers feedback across all channels, store formats, and sectors cleanly."""

    name = "Agent 1: Intake & Structuring"

    def run(self, state: Any, scope: dict[str, str]) -> dict[str, Any]:
        """Gather, redact, and structure records matching the requested scope."""
        rows = getattr(state, "rows", None)
        data = getattr(state, "data", None)
        weeks = getattr(state, "weeks", [])
        target_week = scope.get("week") or (str(weeks[-1]) if weeks else "")
        if rows is None or data is None:
            return {
                "week": target_week,
                "total_gathered": 0,
                "by_channel": {},
                "by_sector": {},
                "by_format": {},
                "records": [],
            }
        sub = rows[rows["week"] == target_week].copy() if target_week else rows.copy()
        sub = self._filter_scope(sub, state, scope)

        tax = data.taxonomy
        by_channel = {str(k): int(v) for k, v in sub["channel"].value_counts().to_dict().items()}
        sectors: dict[str, int] = {}
        formats: dict[str, int] = {}
        records: list[dict[str, Any]] = []

        for r in sub.itertuples():
            sid = str(r.store) if pd.notna(r.store) else "CHAIN"
            sname = state.store_name.get(sid, sid)
            fmt = infer_store_format(sname) if sid != "CHAIN" else "Chain Digital"
            itype = str(r.itype)
            owner = str(tax.loc[itype, "owner_function"]) if itype in tax.index else "Store Ops"
            sectors[owner] = sectors.get(owner, 0) + 1
            formats[fmt] = formats.get(fmt, 0) + 1
            if scope.get("sector") and owner != scope["sector"]:
                continue
            records.append(
                {
                    "feedback_id": str(r.feedback_id),
                    "store_id": sid,
                    "store_name": sname,
                    "region": state.store_region.get(sid, "Chain-wide"),
                    "store_format": fmt,
                    "sector": owner,
                    "channel": str(r.channel),
                    "itype": itype,
                    "severity": str(getattr(r, "severity", getattr(r, "sev", "medium"))),
                    "actionable": int(r.actionable),
                    "redacted_remark": redact(str(r.text))[:180],
                    "remark_protected": True,
                }
            )
        return {
            "week": target_week,
            "total_gathered": len(records),
            "by_channel": by_channel,
            "by_sector": sectors,
            "by_format": formats,
            "records": records,
        }

    @staticmethod
    def _filter_scope(df: pd.DataFrame, state: Any, scope: dict[str, str]) -> pd.DataFrame:
        if scope.get("store_id"):
            df = df[df["store"] == scope["store_id"]]
        elif scope.get("region"):
            allowed = {sid for sid, reg in state.store_region.items() if reg == scope["region"]}
            df = df[df["store"].isin(allowed)]
        return df


class RiskPredictionAgent:
    """Agent 2: Evaluates ML predictions, CUSUM spikes, risk scores, and useful fixes."""

    name = "Agent 2: Risk & Solution Predictor"
    _sev_base = {"critical": 65, "high": 48, "medium": 28, "low": 12}

    def run(self, state: Any, intake: dict[str, Any]) -> dict[str, Any]:
        """Group structured remarks into actionable risk alerts with remediation steps."""
        week = str(intake.get("week") or "")
        flags = {(f["store_id"], f["issue_type"]): f for f in state.flags_for(week)} if week else {}
        tax = state.data.taxonomy
        grouped: dict[tuple[str, str], list[dict[str, Any]]] = {}
        for rec in intake.get("records", []):
            if rec["actionable"] != 1 or rec["itype"] in C.NON_ISSUE:
                continue
            grouped.setdefault((rec["store_id"], rec["itype"]), []).append(rec)

        predictions = [self._score_group(key, items, flags, tax) for key, items in grouped.items()]
        predictions.sort(key=lambda x: (-x["risk_score"], -x["evidence_count"]))
        high_risk = sum(1 for p in predictions if p["risk_score"] >= 60)
        return {
            "week": week,
            "total_risk_items": len(predictions),
            "high_critical_risk_count": high_risk,
            "predictions": predictions,
        }

    def _score_group(
        self,
        key: tuple[str, str],
        items: list[dict[str, Any]],
        flags: dict[tuple[str, str], dict[str, Any]],
        tax: pd.DataFrame,
    ) -> dict[str, Any]:
        store_id, itype = key
        first = items[0]
        sev = C.SEVERITIES[max(C.SEV_RANK.get(i["severity"], 0) for i in items)]
        is_safety = itype in SAFETY_TYPES
        channels = {i["channel"] for i in items}
        is_emerging = key in flags
        score = self._sev_base.get(sev, 20) + (20 if is_safety else 0) + (15 if len(channels) >= 2 else 0)
        score = min(100, score + (15 if is_emerging else 0) + min(15, len(items) * 3))
        tier = "CRITICAL" if score >= 80 else "HIGH" if score >= 60 else "MODERATE" if score >= 35 else "LOW"
        issue_name = str(tax.loc[itype, "issue_type"]) if itype in tax.index else itype
        owner = first["sector"]
        return {
            "store_id": store_id,
            "store_name": first["store_name"],
            "region": first["region"],
            "store_format": first["store_format"],
            "sector": owner,
            "issue_type_id": itype,
            "title": issue_name,
            "severity": sev,
            "is_safety": is_safety,
            "is_emerging": is_emerging,
            "evidence_count": len(items),
            "channels": sorted(channels),
            "risk_score": score,
            "risk_tier": tier,
            "sla_window": action_window(sev, itype, is_emerging),
            "useful_action": next_step(itype, owner, is_emerging),
            "protected_summary": f"{len(items)} redacted report(s) across {', '.join(sorted(channels))}.",
        }


class ManagerDispatchAgent:
    """Agent 3: Dispatches tenant-scoped risk packets to specified store managers."""

    name = "Agent 3: Manager Dispatch & Ticket Router"

    def run(
        self,
        prediction_batch: dict[str, Any],
        manager_directory: dict[str, dict[str, str]],
        issues_db: Any | None = None,
        dispatcher: Callable[[str, str, list[dict[str, Any]]], dict[str, Any]] | None = None,
        auto_dispatch: bool = False,
        min_risk_score: int = 45,
    ) -> dict[str, Any]:
        """Persist tracked tickets and send sanitized alerts to each store's designated manager."""
        week = str(prediction_batch.get("week") or "")
        by_store: dict[str, list[dict[str, Any]]] = {}
        for pred in prediction_batch.get("predictions", []):
            if pred["risk_score"] >= min_risk_score and pred["store_id"] != "CHAIN":
                by_store.setdefault(pred["store_id"], []).append(pred)

        dispatches: list[dict[str, Any]] = []
        tickets_created = 0
        awaiting_creds = False
        for sid, items in list(by_store.items())[:25]:
            mgr = manager_directory.get(sid) or default_manager_entry(sid, items[0]["store_name"], items[0]["region"])
            created_here = self._sync_tickets(issues_db, week, items, mgr)
            tickets_created += created_here
            send_res = self._try_send(auto_dispatch, dispatcher, mgr, items)
            if send_res.get("status") == "awaiting_credentials":
                awaiting_creds = True
            dispatches.append(
                {
                    "store_id": sid,
                    "store_name": mgr["store_name"],
                    "region": mgr["region"],
                    "manager_name": mgr["manager_name"],
                    "manager_email": mgr["manager_email"],
                    "alert_count": len(items),
                    "top_risk_score": items[0]["risk_score"],
                    "tickets_created": created_here,
                    "delivery_channel": send_res.get("channel", "internal"),
                    "delivery_status": send_res.get("status", "logged"),
                    "remark_isolation": "VERIFIED_SCOPED_TO_STORE",
                }
            )
        return {
            "stores_notified": len(dispatches),
            "tickets_created": tickets_created,
            "awaiting_credentials": awaiting_creds,
            "dispatches": dispatches,
        }

    @staticmethod
    def _try_send(
        auto_dispatch: bool,
        dispatcher: Callable[[str, str, list[dict[str, Any]]], dict[str, Any]] | None,
        mgr: dict[str, str],
        items: list[dict[str, Any]],
    ) -> dict[str, Any]:
        if auto_dispatch and dispatcher is not None:
            return dispatcher(mgr["manager_email"], mgr["store_name"], items)
        return {"channel": "internal_ticket_only", "status": "ticket_logged"}

    def _sync_tickets(self, issues_db: Any | None, week: str, items: list[dict[str, Any]], mgr: dict[str, str]) -> int:
        """Upsert high-risk items into ho_issues without duplicating existing open tickets."""
        if issues_db is None:
            return 0
        existing = {it["id"] for it in issues_db.list_issues({})}
        created = 0
        now_dt = datetime.now(UTC)
        now_iso = now_dt.isoformat()
        for pred in items[:3]:
            tid = f"AG-{week.replace('-', '')[2:]}-{pred['store_id']}-{pred['issue_type_id']}"
            if tid in existing:
                continue
            sla = SLA_HOURS.get(pred["severity"], SLA_HOURS["medium"])
            issues_db.insert_issue(
                {
                    "id": tid,
                    "source_detection_id": f"agent-run-{week}",
                    "title": f"[Auto-Risk {pred['risk_score']}] {pred['title']}",
                    "description": f"{pred['protected_summary']} Remediation: {pred['useful_action']}",
                    "issue_type_id": pred["issue_type_id"],
                    "issue_category": pred["title"],
                    "severity": pred["severity"],
                    "actionability": 1,
                    "is_safety": 1 if pred["is_safety"] else 0,
                    "is_emerging": 1 if pred["is_emerging"] else 0,
                    "store_id": pred["store_id"],
                    "store_name": pred["store_name"],
                    "region": pred["region"],
                    "store_format": pred["store_format"],
                    "owning_department": pred["sector"],
                    "assigned_user_id": mgr["manager_email"],
                    "assigned_team": pred["sector"],
                    "current_status": STATUS_ASSIGNED,
                    "detected_at": now_iso,
                    "ack_deadline": (now_dt + timedelta(hours=sla["ack"])).isoformat(),
                    "res_deadline": (now_dt + timedelta(hours=sla["resolve"])).isoformat(),
                    "verif_deadline": (now_dt + timedelta(hours=sla["verify"])).isoformat(),
                    "confidence": round(pred["risk_score"] / 100.0, 2),
                    "evidence_count": pred["evidence_count"],
                    "next_step": pred["useful_action"],
                }
            )
            created += 1
        return created


class AnalyticsIntelligenceAgent:
    """Agent 4: Computes multi-sector executive analytics and refreshes Hybrid RAG."""

    name = "Agent 4: Analytics & RAG Intelligence"

    def run(
        self,
        intake: dict[str, Any],
        predictions: dict[str, Any],
        dispatch: dict[str, Any],
        rag: HybridRAGIndex | None = None,
    ) -> dict[str, Any]:
        """Aggregate risk heatmaps by sector/format and update RAG knowledge corpus."""
        by_sector: dict[str, dict[str, int]] = {}
        by_format: dict[str, dict[str, int]] = {}
        for p in predictions.get("predictions", []):
            sec, fmt = p["sector"], p["store_format"]
            by_sector.setdefault(sec, {"issues": 0, "high_risk": 0, "safety": 0})
            by_sector[sec]["issues"] += 1
            by_sector[sec]["high_risk"] += 1 if p["risk_score"] >= 60 else 0
            by_sector[sec]["safety"] += 1 if p["is_safety"] else 0
            by_format.setdefault(fmt, {"issues": 0, "high_risk": 0})
            by_format[fmt]["issues"] += 1
            by_format[fmt]["high_risk"] += 1 if p["risk_score"] >= 60 else 0

        top_stores = [
            {
                "store_id": p["store_id"],
                "store_name": p["store_name"],
                "region": p["region"],
                "risk_score": p["risk_score"],
                "top_issue": p["title"],
                "useful_action": p["useful_action"],
            }
            for p in predictions.get("predictions", [])[:8]
        ]
        docs_refreshed = self._update_rag(rag, intake, predictions, by_sector, dispatch) if rag is not None else 0
        return {
            "week": intake.get("week", ""),
            "by_sector_risk": by_sector,
            "by_format_risk": by_format,
            "top_risk_stores": top_stores,
            "rag_docs_indexed": docs_refreshed,
        }

    @staticmethod
    def _update_rag(
        rag: HybridRAGIndex,
        intake: dict[str, Any],
        predictions: dict[str, Any],
        by_sector: dict[str, dict[str, int]],
        dispatch: dict[str, Any],
    ) -> int:
        week = str(intake.get("week") or "")
        runtime_docs = [
            RAGDocument(
                doc_id="agent:analytics:summary",
                source_type="agent_analytics",
                title=f"Latest Multi-Agent Risk & Sector Analytics ({week})",
                content=(
                    f"Gathered {intake.get('total_gathered', 0)} records across channels {intake.get('by_channel')}. "
                    f"Predicted {predictions.get('total_risk_items', 0)} risk issues ({predictions.get('high_critical_risk_count', 0)} high/critical). "
                    f"Sector risk breakdown: {by_sector}. Dispatched alerts to {dispatch.get('stores_notified', 0)} store managers."
                ),
                week=week,
            )
        ]
        for p in predictions.get("predictions", [])[:15]:
            runtime_docs.append(
                RAGDocument(
                    doc_id=f"agent:risk:{p['store_id']}:{p['issue_type_id']}",
                    source_type="agent_prediction",
                    title=f"Agent Risk {p['risk_score']}/100: {p['title']} at {p['store_name']}",
                    content=(
                        f"Store {p['store_name']} ({p['store_id']}, {p['region']}), sector {p['sector']}: "
                        f"risk tier {p['risk_tier']} ({p['risk_score']}/100), SLA {p['sla_window']}. "
                        f"Useful action: {p['useful_action']}."
                    ),
                    store_id=p["store_id"],
                    region=p["region"],
                    sector=p["sector"],
                    week=week,
                    protected_remark=True,
                )
            )
        rag.add_runtime_docs(runtime_docs)
        return rag.doc_count
