"""Flask routes for Multi-Agent Automation, SaaS Key Vault, Manager Directory, and RAG."""

from __future__ import annotations

from typing import Any

from flask import Flask, Response, jsonify, request

from ..agents import AgentOrchestrator
from ..gemini import GeminiAssistant
from ..issues_schema import ROLE_HEAD_OFFICE_ADMIN, ROLE_REGIONAL_MGR, ROLE_STORE_OWNER
from ..notifications import dispatch_manager_packet, saas_credential_status
from ..rag import HybridRAGIndex


def _tenant_context() -> dict[str, str]:
    """Read caller tenant role, store, region, and department from headers."""
    return {
        "role": request.headers.get("X-User-Role") or ROLE_HEAD_OFFICE_ADMIN,
        "store_id": request.headers.get("X-User-Store") or "",
        "region": request.headers.get("X-User-Region") or "",
        "dept": request.headers.get("X-User-Dept") or "",
    }


def _vault_descriptors(creds: dict[str, Any]) -> list[dict[str, Any]]:
    """Return startup API key prompts and configuration status (no secret values)."""
    return [
        {
            "key_id": "GEMINI_API_KEY",
            "label": "Google Gemini AI Key",
            "required_for": "RAG LLM Chatbot Synthesis & Unstructured PDF/TXT Structuring",
            "configured": creds["gemini_configured"],
            "header_supported": "X-Gemini-API-Key",
            "env_var": "GEMINI_API_KEY",
        },
        {
            "key_id": "R5_WEBHOOK_URL",
            "label": "Store Manager Alert Webhook (HTTPS)",
            "required_for": "Agent 3 Automated Slack / Teams / Webhook Alerts to Store Managers",
            "configured": creds["webhook_configured"],
            "header_supported": "X-Webhook-URL",
            "env_var": "R5_WEBHOOK_URL",
        },
        {
            "key_id": "R5_SMTP_CREDENTIALS",
            "label": "SMTP Email Relay (Host, Sender, Username, Password)",
            "required_for": "Agent 3 Direct Email Dispatch to Store Manager Mailboxes",
            "configured": creds["smtp_configured"],
            "header_supported": "Server .env",
            "env_var": "R5_SMTP_HOST / R5_SMTP_FROM / R5_SMTP_PASSWORD",
        },
        {
            "key_id": "SUPABASE_CREDENTIALS",
            "label": "Supabase Cloud Database (URL + Key)",
            "required_for": "Multi-Tenant Cloud Sync & Persistent Audit History",
            "configured": creds["supabase_configured"],
            "header_supported": "Server .env",
            "env_var": "SUPABASE_URL / SUPABASE_KEY",
        },
        {
            "key_id": "R5_API_KEY",
            "label": "SaaS Write API Guard Key",
            "required_for": "Protecting POST endpoints in production deployments",
            "configured": creds["api_key_configured"],
            "header_supported": "X-API-Key",
            "env_var": "R5_API_KEY",
        },
    ]


def _scoped_scope(ctx: dict[str, str], body: dict[str, Any]) -> dict[str, str]:
    """Enforce store/region isolation on agent execution scopes."""
    scope = {
        "week": str(body.get("week") or ""),
        "region": str(body.get("region") or ""),
        "store_id": str(body.get("store_id") or ""),
        "sector": str(body.get("sector") or ""),
    }
    if ctx["role"] == ROLE_STORE_OWNER and ctx["store_id"]:
        scope["store_id"] = ctx["store_id"]
        scope["region"] = ""
    elif ctx["role"] == ROLE_REGIONAL_MGR and ctx["region"]:
        scope["region"] = ctx["region"]
    return scope


def _scoped_run_view(run: dict[str, Any] | None, ctx: dict[str, str]) -> dict[str, Any] | None:
    """Filter stored agent run outputs so store owners only see their own store's protected remarks."""
    if run is None:
        return None
    if ctx["role"] == ROLE_STORE_OWNER and ctx["store_id"]:
        sid = ctx["store_id"]
        filtered = dict(run)
        filtered["predictions"] = [p for p in run.get("predictions", []) if p.get("store_id") == sid]
        disp = dict(run.get("dispatch", {}))
        disp["dispatches"] = [d for d in disp.get("dispatches", []) if d.get("store_id") == sid]
        filtered["dispatch"] = disp
        return filtered
    return run


def _register_vault_and_rag_routes(app: Flask, rag: HybridRAGIndex) -> None:
    """Register SaaS credential vault and RAG knowledge status routes."""

    @app.get("/api/saas/vault")
    def get_saas_vault() -> Response:
        g_key = request.headers.get("X-Gemini-API-Key", "").strip()
        hook = request.headers.get("X-Webhook-URL", "").strip()
        creds = saas_credential_status(gemini_key=g_key, webhook_url=hook)
        return jsonify(credentials=creds, keys=_vault_descriptors(creds))

    @app.post("/api/saas/vault/verify")
    def verify_saas_vault() -> Response | tuple[Response, int]:
        body = request.get_json(silent=True)
        if not isinstance(body, dict):
            return jsonify(error="Invalid JSON body"), 400
        g_key = (request.headers.get("X-Gemini-API-Key") or str(body.get("gemini_api_key") or "")).strip()
        hook = (request.headers.get("X-Webhook-URL") or str(body.get("webhook_url") or "")).strip()
        results: dict[str, Any] = {}
        if g_key:
            ok, msg = GeminiAssistant(api_key=g_key).verify_key()
            results["gemini"] = {"valid": ok, "message": msg}
        if hook:
            ok_hook = hook.startswith("https://")
            results["webhook"] = {
                "valid": ok_hook,
                "message": "HTTPS webhook URL accepted for session" if ok_hook else "Webhook must start with https://",
            }
        creds = saas_credential_status(gemini_key=g_key, webhook_url=hook)
        return jsonify(verified=results, credentials=creds, keys=_vault_descriptors(creds))

    @app.get("/api/rag/stats")
    def get_rag_stats() -> Response:
        return jsonify(rag.stats())


def _register_pipeline_routes(app: Flask, orchestrator: AgentOrchestrator, rag: HybridRAGIndex) -> None:
    """Register pipeline status, execution, and scheduling endpoints."""

    @app.get("/api/agents/status")
    def get_agents_status() -> Response:
        ctx = _tenant_context()
        g_key = request.headers.get("X-Gemini-API-Key", "").strip()
        hook = request.headers.get("X-Webhook-URL", "").strip()
        creds = saas_credential_status(gemini_key=g_key, webhook_url=hook)
        return jsonify(
            scheduler=orchestrator.scheduler_status(),
            credentials=creds,
            keys=_vault_descriptors(creds),
            rag=rag.stats(),
            last_run=_scoped_run_view(orchestrator.last_run, ctx),
            run_count=len(orchestrator.run_history),
            tenant_isolation={"active": True, "role": ctx["role"], "scoped_store": ctx["store_id"]},
        )

    @app.post("/api/agents/run")
    def run_agents_pipeline() -> Response | tuple[Response, int]:
        ctx = _tenant_context()
        body = request.get_json(silent=True) or {}
        if not isinstance(body, dict):
            return jsonify(error="Invalid JSON body"), 400
        auto_dispatch = bool(body.get("auto_dispatch", False))
        scope = _scoped_scope(ctx, body)
        hook = request.headers.get("X-Webhook-URL", "").strip()
        g_key = request.headers.get("X-Gemini-API-Key", "").strip()

        def _session_dispatch(email: str, sname: str, items: list[dict[str, Any]]) -> dict[str, Any]:
            return dispatch_manager_packet(email, sname, items, webhook_url=hook)

        run_rec = orchestrator.run_pipeline(scope=scope, auto_dispatch=auto_dispatch, dispatcher_override=_session_dispatch)
        creds = saas_credential_status(gemini_key=g_key, webhook_url=hook)
        return jsonify(
            status="ok",
            run=_scoped_run_view(run_rec, ctx),
            credentials=creds,
            prompt_for_keys=creds["missing_prompts"] if auto_dispatch and not creds["dispatch_ready"] else [],
        )

    @app.post("/api/agents/schedule")
    def schedule_agents_pipeline() -> Response | tuple[Response, int]:
        ctx = _tenant_context()
        body = request.get_json(silent=True)
        if not isinstance(body, dict):
            return jsonify(error="Invalid JSON body"), 400
        sched = orchestrator.configure_scheduler(
            enabled=bool(body.get("enabled", False)),
            interval_minutes=int(body.get("interval_minutes", 60)),
            auto_dispatch=bool(body.get("auto_dispatch", False)),
            scope=_scoped_scope(ctx, body),
        )
        return jsonify(status="ok", scheduler=sched)


def _register_manager_routes(app: Flask, orchestrator: AgentOrchestrator) -> None:
    """Register Store Manager directory query and update endpoints."""

    @app.get("/api/agents/managers")
    def list_agent_managers() -> Response:
        ctx = _tenant_context()
        entries = list(orchestrator.manager_directory.values())
        if ctx["role"] == ROLE_STORE_OWNER and ctx["store_id"]:
            entries = [e for e in entries if e["store_id"] == ctx["store_id"]]
        elif ctx["role"] == ROLE_REGIONAL_MGR and ctx["region"]:
            entries = [e for e in entries if e["region"] == ctx["region"]]
        entries.sort(key=lambda e: (e["region"], e["store_name"]))
        return jsonify(managers=entries, total=len(entries))

    @app.post("/api/agents/managers")
    def update_agent_manager() -> Response | tuple[Response, int]:
        ctx = _tenant_context()
        body = request.get_json(silent=True)
        if not isinstance(body, dict) or not body.get("store_id"):
            return jsonify(error="store_id is required"), 400
        sid = str(body["store_id"])
        if ctx["role"] == ROLE_STORE_OWNER and ctx["store_id"] and sid != ctx["store_id"]:
            return jsonify(error="Store owners can only manage their own store directory"), 403
        updated = orchestrator.set_manager(sid, str(body.get("manager_name") or ""), str(body.get("manager_email") or ""))
        return jsonify(status="ok", manager=updated)


def register_agent_routes(app: Flask, orchestrator: AgentOrchestrator, rag: HybridRAGIndex) -> None:
    """Register all multi-agent orchestration, manager routing, and SaaS endpoints."""
    _register_vault_and_rag_routes(app, rag)
    _register_pipeline_routes(app, orchestrator, rag)
    _register_manager_routes(app, orchestrator)
