"""Unit and API tests for Multi-Agent SaaS orchestration, tenant remark isolation, and Hybrid RAG."""

from __future__ import annotations

import pandas as pd

from voice_of_store.agents import AgentOrchestrator
from voice_of_store.assistant import Assistant
from voice_of_store.notifications import saas_credential_status
from voice_of_store.rag import HybridRAGIndex, RAGDocument
from voice_of_store.web.security import SecurityConfig
from voice_of_store.web.server import create_app


class _MiniStoreCtx:
    regions = ["North", "South"]
    weeks = ["2026-09-07"]
    store_name = {"ST-AAA11": "Saffron Hyper Alpha", "ST-BBB22": "Saffron Market Beta"}
    store_region = {"ST-AAA11": "North", "ST-BBB22": "South"}

    class _Data:
        taxonomy = pd.DataFrame(
            [
                {
                    "issue_type_id": "IT10",
                    "issue_type": "Refrigeration",
                    "owner_function": "Store Ops",
                    "policy_severity_floor": "high",
                },
                {
                    "issue_type_id": "IT14",
                    "issue_type": "Out of stock",
                    "owner_function": "Supply Chain",
                    "policy_severity_floor": "low",
                },
            ]
        ).set_index("issue_type_id")

    data = _Data()
    rows = pd.DataFrame(
        [
            {
                "feedback_id": "FB-100001",
                "store": "ST-AAA11",
                "channel": "staff_shift_note",
                "itype": "IT10",
                "severity": "high",
                "actionable": 1,
                "week": "2026-09-07",
                "text": "Freezer alarm ringing at Alpha, call 9876543210",
            },
            {
                "feedback_id": "FB-100002",
                "store": "ST-AAA11",
                "channel": "in_app",
                "itype": "IT10",
                "severity": "critical",
                "actionable": 1,
                "week": "2026-09-07",
                "text": "Dairy chiller warm at Alpha store",
            },
            {
                "feedback_id": "FB-100003",
                "store": "ST-BBB22",
                "channel": "online_review",
                "itype": "IT14",
                "severity": "medium",
                "actionable": 1,
                "week": "2026-09-07",
                "text": "Milk shelves empty at Beta store",
            },
        ]
    )

    def meta(self):
        return {
            "regions": self.regions,
            "weeks": self.weeks,
            "test_weeks": self.weeks,
            "channels": ["in_app", "online_review", "staff_shift_note"],
            "issue_types": [
                {"id": "IT10", "name": "Refrigeration", "owner": "Store Ops", "floor": "high"},
                {"id": "IT14", "name": "Out of stock", "owner": "Supply Chain", "floor": "low"},
            ],
            "stores": [
                {"id": "ST-AAA11", "name": "Saffron Hyper Alpha", "region": "North"},
                {"id": "ST-BBB22", "name": "Saffron Market Beta", "region": "South"},
            ],
        }

    def brief(self, region, week):
        if region == "North":
            return [
                {
                    "issue": "Refrigeration",
                    "owner": "Store Ops",
                    "severity": "critical",
                    "tier": "CORROBORATED",
                    "window": "same day",
                    "count": 2,
                    "stores": [("Saffron Hyper Alpha", 2)],
                    "quotes": [("in_app", "Chiller broken at Alpha", "Mon 09:00")],
                    "next_step": "Inspect compressor and log temperatures.",
                    "dedup": {"incidents": 1, "cross_channel": 1},
                    "trend": "↑",
                    "emerging": [],
                    "beyond_top5": False,
                    "safety": True,
                }
            ]
        return []

    def flags_for(self, week):
        return [
            {
                "store_id": "ST-AAA11",
                "store": "Saffron Hyper Alpha",
                "region": "North",
                "issue_type": "IT10",
                "issue": "Refrigeration",
                "owner": "Store Ops",
                "confidence": 0.85,
                "change": {"summary": "2 reports against 0.2 baseline"},
                "evidence": [{"channel": "in_app", "text": "Chiller warm"}],
                "next_step": "Inspect compressor immediately.",
            }
        ]

    def store_overview(self, store_id, week):
        return {
            "store_id": store_id,
            "name": self.store_name[store_id],
            "region": self.store_region[store_id],
            "reports_this_week": 2 if store_id == "ST-AAA11" else 1,
            "reports_previous_week": 0,
            "flags_this_week": [],
            "top": [{"issue": "Refrigeration", "severity": "critical", "count": 2, "previous": 0, "trend": "↑"}],
            "weeks": self.weeks,
        }

    def store_ids_in_text(self, text):
        return []

    def issue_catalogue(self):
        return [
            {
                "id": "IT10",
                "name": "Refrigeration",
                "owner": "Store Ops",
                "floor": "high",
                "description": "Freezer chiller fault",
            },
            {"id": "IT14", "name": "Out of stock", "owner": "Supply Chain", "floor": "low", "description": "Empty shelves"},
        ]

    def validation(self):
        return {"n_pred_actionable": 10, "precision_actionable": 0.95, "ci_actionable": [0.9, 0.98], "issue_macro_f1": 0.9}

    def report_html(self):
        return "<!doctype html><p>ok</p>"

    def report(self):
        return {"validation": {"classification": 0.9}}

    def classify(self, text, channel):
        return {"issue_type": "IT10"}

    def series(self, store_id, issue_type):
        return {"weeks": self.weeks, "store_counts": [1], "chain_counts": [1], "flagged_weeks": []}


def test_rag_tenant_isolation_protects_store_remarks():
    ctx = _MiniStoreCtx()
    rag = HybridRAGIndex(ctx)
    assert rag.doc_count >= 5

    # Store owner of Beta must NEVER retrieve protected remarks of Alpha
    hits_beta = rag.retrieve(
        "Refrigeration Saffron Hyper Alpha",
        scope={"role": "store_owner", "store_id": "ST-BBB22"},
        top_k=5,
    )
    assert all(h["store_id"] in ("", "ST-BBB22") for h in hits_beta)

    # Admin sees Alpha records with citations
    hits_admin = rag.retrieve("Refrigeration Alpha", scope={"role": "head_office_admin"}, top_k=5)
    assert hits_admin and any(h["store_id"] == "ST-AAA11" for h in hits_admin)


def test_assistant_rag_enrichment_and_fallback():
    ctx = _MiniStoreCtx()
    rag = HybridRAGIndex(ctx)
    rag.add_runtime_docs(
        [
            RAGDocument(
                doc_id="agent:custom",
                source_type="agent_analytics",
                title="Chiller compressor audit report",
                content="Refrigeration compressor outage caused dairy spoilage risk score 95.",
                store_id="ST-AAA11",
                region="North",
                sector="Store Ops",
                protected_remark=True,
            )
        ]
    )
    bot = Assistant(ctx, rag=rag)
    res = bot.ask("compressor outage spoilage", scope={"role": "head_office_admin"})
    assert res["intent"] == "rag" and res["rag_grounded"] is True and res["citations"]

    # Out-of-domain unrelated prompt stays honest
    unk = bot.ask("what is the weather on mars", scope={"role": "head_office_admin"})
    assert unk["intent"] == "unknown"


def test_four_agent_orchestrator_end_to_end():
    ctx = _MiniStoreCtx()
    rag = HybridRAGIndex(ctx)
    sent_packets = []

    def fake_dispatch(email, store_name, items):
        sent_packets.append((email, store_name, len(items)))
        return {"channel": "webhook", "status": "dispatched"}

    orch = AgentOrchestrator(ctx, rag=rag, dispatcher=fake_dispatch)
    orch.set_manager("ST-AAA11", "Anita Verma", "anita.verma@saffron.local")
    run = orch.run_pipeline(scope={"week": "2026-09-07"}, auto_dispatch=True)

    assert len(run["traces"]) == 4
    assert run["intake_summary"]["total_gathered"] == 3
    assert run["predictions"][0]["store_id"] == "ST-AAA11"
    assert run["predictions"][0]["risk_score"] >= 80
    assert run["dispatch"]["stores_notified"] >= 1
    assert any(p[0] == "anita.verma@saffron.local" for p in sent_packets)
    assert run["analytics"]["rag_docs_indexed"] >= rag.doc_count

    sched = orch.configure_scheduler(enabled=True, interval_minutes=15)
    assert sched["enabled"] is True and sched["interval_minutes"] == 15
    stopped = orch.configure_scheduler(enabled=False)
    assert stopped["enabled"] is False


def test_agent_and_saas_vault_web_endpoints(monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("R5_WEBHOOK_URL", raising=False)
    ctx = _MiniStoreCtx()
    app = create_app(ctx, SecurityConfig())
    client = app.test_client()

    status = client.get("/api/agents/status").get_json()
    assert status["tenant_isolation"]["active"] is True
    assert status["credentials"]["gemini_configured"] is False
    assert "GEMINI_API_KEY" in status["credentials"]["missing_prompts"]

    # Running with auto_dispatch=True when keys missing prompts the operator cleanly
    run_res = client.post("/api/agents/run", json={"week": "2026-09-07", "auto_dispatch": True}).get_json()
    assert run_res["status"] == "ok"
    assert len(run_res["run"]["traces"]) == 4
    assert run_res["prompt_for_keys"]

    # Store owner tenant isolation on /api/agents/managers
    mgrs = client.get("/api/agents/managers", headers={"X-User-Role": "store_owner", "X-User-Store": "ST-BBB22"}).get_json()
    assert len(mgrs["managers"]) == 1 and mgrs["managers"][0]["store_id"] == "ST-BBB22"

    # Cross-store edit refused for store_owner
    forbidden = client.post(
        "/api/agents/managers",
        json={"store_id": "ST-AAA11", "manager_name": "X", "manager_email": "x@y.com"},
        headers={"X-User-Role": "store_owner", "X-User-Store": "ST-BBB22"},
    )
    assert forbidden.status_code == 403

    # Verify webhook key validation in SaaS vault
    v = client.post("/api/saas/vault/verify", json={"webhook_url": "https://hooks.example.com/abc"}).get_json()
    assert v["verified"]["webhook"]["valid"] is True and v["credentials"]["webhook_configured"] is True

    # Verify credential status helper directly
    cs = saas_credential_status(gemini_key="abc1234567890", webhook_url="https://hooks.example.com/x")
    assert cs["gemini_configured"] is True and cs["dispatch_ready"] is True
