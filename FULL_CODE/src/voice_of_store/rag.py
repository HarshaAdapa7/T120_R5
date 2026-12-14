"""Tenant-scoped Hybrid RAG engine for grounded retail store intelligence.

Combines TF-IDF dense sparse cosine retrieval with metadata boosting and strict
SaaS tenant isolation (store owners only access their store's protected remarks).
"""

from __future__ import annotations

import logging
import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

from sklearn.feature_extraction.text import TfidfVectorizer

from .issues_schema import (
    ROLE_DEPT_MEMBER,
    ROLE_DEPT_MGR,
    ROLE_REGIONAL_MGR,
    ROLE_STORE_OWNER,
    SLA_HOURS,
)
from .routing import ESCALATION_RULE
from .text import redact

log = logging.getLogger(__name__)
_TOKEN_RE = re.compile(r"[a-z0-9]{4,}")
_STOP_WORDS = frozenset(
    {"what", "when", "where", "which", "with", "that", "this", "from", "have", "about", "there", "their", "your"}
)


@dataclass(frozen=True)
class RAGDocument:
    """One indexed operational knowledge chunk with tenant-isolation metadata."""

    doc_id: str
    source_type: str
    title: str
    content: str
    store_id: str = ""
    region: str = ""
    sector: str = ""
    week: str = ""
    protected_remark: bool = False
    metadata: dict[str, Any] = field(default_factory=dict)


def _normalize_scope(scope: dict[str, Any] | None) -> dict[str, str]:
    """Extract normalized SaaS role and tenant identifiers."""
    s = scope or {}
    return {
        "role": str(s.get("role") or "head_office_admin"),
        "store_id": str(s.get("store_id") or ""),
        "region": str(s.get("region") or ""),
        "dept": str(s.get("dept") or ""),
    }


def _scope_allows(doc: RAGDocument, scope: dict[str, str]) -> bool:
    """Enforce SaaS tenant isolation so protected store remarks never leak across tenants."""
    role = scope["role"]
    if role == ROLE_STORE_OWNER and scope["store_id"]:
        return not doc.store_id and not doc.protected_remark or doc.store_id == scope["store_id"]
    if role == ROLE_REGIONAL_MGR and scope["region"]:
        return not doc.region or doc.region == scope["region"]
    if role in (ROLE_DEPT_MGR, ROLE_DEPT_MEMBER) and scope["dept"]:
        return not doc.protected_remark or not doc.sector or doc.sector == scope["dept"]
    return True


def _entity_boost(query_lower: str, doc: RAGDocument) -> float:
    """Compute exact identifier and metadata match boost for hybrid retrieval."""
    boost = 0.0
    if doc.store_id and doc.store_id.lower() in query_lower:
        boost += 0.45
    if doc.region and doc.region.lower() in query_lower:
        boost += 0.25
    if doc.sector and doc.sector.lower() in query_lower:
        boost += 0.25
    title_words = set(_TOKEN_RE.findall(doc.title.lower()))
    for tok in _TOKEN_RE.findall(query_lower):
        if tok not in _STOP_WORDS and tok in title_words:
            boost += 0.12
    return min(boost, 0.85)


def _append_taxonomy_docs(docs: list[RAGDocument], state: Any) -> None:
    """Index issue taxonomy and SLA escalation policies."""
    docs.append(
        RAGDocument(
            doc_id="policy:escalation",
            source_type="policy",
            title="Corporate Escalation Policy & SLA Windows",
            content=f"{ESCALATION_RULE} SLA targets: critical={SLA_HOURS['critical']}, high={SLA_HOURS['high']}, medium={SLA_HOURS['medium']}.",
        )
    )
    for item in state.issue_catalogue():
        iid = str(item.get("id", ""))
        name = str(item.get("name", ""))
        owner = str(item.get("owner", ""))
        floor = str(item.get("floor", ""))
        desc = str(item.get("description", ""))
        docs.append(
            RAGDocument(
                doc_id=f"taxonomy:{iid}",
                source_type="taxonomy",
                title=f"{iid} - {name} ({owner})",
                content=f"Issue {iid} {name}. Owner sector: {owner}. Policy severity floor: {floor}. Details: {desc}",
                sector=owner,
            )
        )


def _append_brief_and_flag_docs(docs: list[RAGDocument], state: Any, latest_week: str) -> None:
    """Index latest regional briefs and emerging CUSUM flags."""
    for reg in getattr(state, "regions", []):
        for entry in state.brief(reg, latest_week):
            quotes = "; ".join(redact(str(q[1]))[:140] for q in entry.get("quotes", [])[:2])
            stores_txt = ", ".join(f"{s[0]} ({s[1]})" for s in entry.get("stores", [])[:4])
            body = (
                f"Region {reg} week {latest_week}: {entry['issue']} severity {entry['severity']}, "
                f"sector {entry['owner']}, tier {entry['tier']}, {entry['count']} reports in {entry['dedup']['incidents']} incidents. "
                f"Stores: {stores_txt}. Next step: {entry.get('next_step', '')}. Remarks: {quotes}"
            )
            docs.append(
                RAGDocument(
                    doc_id=f"brief:{reg}:{entry['issue']}",
                    source_type="weekly_brief",
                    title=f"{reg} Brief: {entry['issue']} ({entry['severity']})",
                    content=redact(body),
                    region=reg,
                    sector=str(entry.get("owner", "")),
                    week=latest_week,
                    protected_remark=True,
                )
            )
    for fl in state.flags_for(latest_week):
        ev_txt = "; ".join(redact(str(e.get("text", "")))[:140] for e in fl.get("evidence", [])[:2])
        body = (
            f"Emerging CUSUM flag at {fl['store']} ({fl['store_id']}, {fl['region']}): "
            f"{fl['issue']} ({fl['issue_type']}) owned by {fl['owner']}. Confidence {fl['confidence']}. "
            f"{fl.get('change', {}).get('summary', '')} Evidence: {ev_txt}"
        )
        docs.append(
            RAGDocument(
                doc_id=f"flag:{fl['store_id']}:{fl['issue_type']}",
                source_type="emerging_flag",
                title=f"Emerging Flag: {fl['issue']} at {fl['store']}",
                content=redact(body),
                store_id=str(fl["store_id"]),
                region=str(fl.get("region", "")),
                sector=str(fl.get("owner", "")),
                week=latest_week,
                protected_remark=True,
            )
        )


def _append_store_docs(docs: list[RAGDocument], state: Any, latest_week: str) -> None:
    """Index per-store weekly status and top issues."""
    store_name = getattr(state, "store_name", {})
    store_reg = getattr(state, "store_region", {})
    for sid, sname in list(store_name.items()):
        reg = str(store_reg.get(sid, ""))
        ov = state.store_overview(sid, latest_week)
        top_txt = "; ".join(f"{t['issue']} ({t['severity']}, {t['count']} reports)" for t in ov.get("top", [])[:3])
        body = (
            f"Store {sname} ({sid}) in {reg} region, week {latest_week}: "
            f"{ov.get('reports_this_week', 0)} actionable reports vs {ov.get('reports_previous_week', 0)} prior week. "
            f"Top issues: {top_txt or 'none'}."
        )
        docs.append(
            RAGDocument(
                doc_id=f"store:{sid}",
                source_type="store_overview",
                title=f"{sname} ({sid}, {reg})",
                content=redact(body),
                store_id=sid,
                region=reg,
                week=latest_week,
                protected_remark=True,
            )
        )


class HybridRAGIndex:
    """In-memory hybrid TF-IDF + entity RAG index with strict tenant remark protection."""

    def __init__(self, state: Any | None = None, issues_db: Any | None = None) -> None:
        self._state = state
        self._issues_db = issues_db
        self._extra_docs: list[RAGDocument] = []
        self._docs: list[RAGDocument] = []
        self._vectorizer: TfidfVectorizer | None = None
        self._matrix: Any = None
        if state is not None:
            self.rebuild(state, issues_db)

    @property
    def doc_count(self) -> int:
        """Number of indexed RAG knowledge chunks."""
        return len(self._docs)

    def add_runtime_docs(self, docs: Iterable[RAGDocument]) -> None:
        """Append or refresh runtime analytics documents and re-vectorize."""
        incoming = list(docs)
        incoming_ids = {d.doc_id for d in incoming}
        kept = [d for d in self._extra_docs if d.doc_id not in incoming_ids]
        self._extra_docs = kept + incoming
        if self._state is not None:
            self.rebuild(self._state, self._issues_db)
        else:
            self._vectorize(list(self._extra_docs))

    def rebuild(self, state: Any, issues_db: Any | None = None) -> int:
        """Rebuild the full operational RAG index from state, issues DB, and agent outputs."""
        self._state = state
        self._issues_db = issues_db
        docs: list[RAGDocument] = []
        _append_taxonomy_docs(docs, state)
        weeks = getattr(state, "weeks", [])
        if weeks:
            latest_week = str(weeks[-1])
            _append_brief_and_flag_docs(docs, state, latest_week)
            _append_store_docs(docs, state, latest_week)
        if issues_db is not None:
            for iss in issues_db.list_issues({}):
                body = (
                    f"Tracked ticket {iss['id']} at {iss['store_name']} ({iss['store_id']}, {iss['region']}): "
                    f"{iss['title']}. Sector: {iss['owning_department']}, severity: {iss['severity']}, "
                    f"status: {iss['current_status']}. Next step: {iss.get('next_step') or ''}. "
                    f"Latest action: {iss.get('latest_action_desc') or 'pending'}."
                )
                docs.append(
                    RAGDocument(
                        doc_id=f"ticket:{iss['id']}",
                        source_type="ho_ticket",
                        title=f"{iss['id']} {iss['title']} ({iss['store_name']})",
                        content=redact(body),
                        store_id=str(iss["store_id"]),
                        region=str(iss["region"]),
                        sector=str(iss["owning_department"]),
                        protected_remark=True,
                    )
                )
        docs.extend(self._extra_docs)
        self._vectorize(docs)
        return len(self._docs)

    def _vectorize(self, docs: list[RAGDocument]) -> None:
        """Fit TF-IDF over document titles and contents."""
        self._docs = docs
        if not docs:
            self._vectorizer = None
            self._matrix = None
            return
        corpus = [f"{d.title}. {d.content}" for d in docs]
        vec = TfidfVectorizer(ngram_range=(1, 2), sublinear_tf=True, max_features=8000, stop_words="english")
        self._matrix = vec.fit_transform(corpus)
        self._vectorizer = vec

    def stats(self) -> dict[str, Any]:
        """Return index counts broken down by source category."""
        by_type: dict[str, int] = {}
        for d in self._docs:
            by_type[d.source_type] = by_type.get(d.source_type, 0) + 1
        return {"total_docs": len(self._docs), "by_source": by_type, "tenant_isolation": True}

    def retrieve(self, query: str, scope: dict[str, Any] | None = None, top_k: int = 5) -> list[dict[str, Any]]:
        """Retrieve top-K tenant-scoped operational chunks with hybrid similarity scores."""
        if not self._docs or self._vectorizer is None or self._matrix is None:
            return []
        norm_scope = _normalize_scope(scope)
        q_clean = redact(query).strip()
        if not q_clean:
            return []
        q_vec = self._vectorizer.transform([q_clean])
        sims = (self._matrix @ q_vec.T).toarray().ravel()
        q_lower = q_clean.lower()
        scored: list[tuple[float, RAGDocument]] = []
        for idx, doc in enumerate(self._docs):
            if not _scope_allows(doc, norm_scope):
                continue
            score = float(sims[idx]) + _entity_boost(q_lower, doc)
            if score > 0.04:
                scored.append((score, doc))
        scored.sort(key=lambda pair: -pair[0])
        return [
            {
                "doc_id": doc.doc_id,
                "source_type": doc.source_type,
                "title": doc.title,
                "snippet": redact(doc.content)[:260],
                "store_id": doc.store_id,
                "region": doc.region,
                "sector": doc.sector,
                "score": round(min(score, 1.0), 3),
            }
            for score, doc in scored[:top_k]
        ]

    def answer_local(self, query: str, scope: dict[str, Any] | None = None, top_k: int = 5) -> dict[str, Any]:
        """Construct a deterministic citation-backed RAG answer when rule templates miss."""
        hits = self.retrieve(query, scope=scope, top_k=top_k)
        if not hits:
            return {
                "intent": "rag",
                "reply": (
                    "No matching tenant-scoped operational records were found for that query. "
                    "Try naming a store, region, department sector, or issue topic."
                ),
                "items": [],
                "citations": [],
                "rag_grounded": True,
                "docs_indexed": len(self._docs),
                "source": f"Hybrid RAG ({len(self._docs)} indexed docs)",
            }
        lead = hits[0]
        reply = f"RAG Retrieval ({len(hits)} grounded records from {len(self._docs)} indexed docs): {lead['snippet']}"
        items = [
            {
                "title": f"[{h['source_type']}] {h['title']}",
                "lines": [h["snippet"], f"Relevance score: {h['score']} | Tenant scope verified"],
            }
            for h in hits[:4]
        ]
        return {
            "intent": "rag",
            "reply": reply,
            "items": items,
            "citations": hits,
            "rag_grounded": True,
            "docs_indexed": len(self._docs),
            "source": f"Hybrid RAG ({len(self._docs)} indexed docs)",
        }


def rag_enrich(
    rag: HybridRAGIndex | None, res: dict[str, Any], query: str, scope: dict[str, Any] | None = None
) -> dict[str, Any]:
    """Attach tenant-scoped RAG citations onto an existing deterministic assistant reply."""
    if rag is None:
        return res
    hits = rag.retrieve(query, scope=scope, top_k=4)
    if hits:
        res["citations"] = hits
        res["rag_grounded"] = True
        res["docs_indexed"] = rag.doc_count
    return res


def rag_fallback(rag: HybridRAGIndex | None, query: str, scope: dict[str, Any] | None = None) -> dict[str, Any] | None:
    """Return a grounded RAG answer when similarity meets the retail-domain threshold."""
    if rag is None:
        return None
    hits = rag.retrieve(query, scope=scope, top_k=5)
    if hits and hits[0]["score"] >= 0.16:
        return rag.answer_local(query, scope=scope, top_k=5)
    return None
