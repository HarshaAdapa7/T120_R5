"""Flask routes for unstructured document ingestion, LLM structuring, and dataset swapping."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from flask import Flask, Response, abort, jsonify, request

from .ingestion import IngestionValidator, LLMStructurer, parse_file
from .state import AppState


def _format_ingested_records(validated_records: list[Any]) -> list[dict[str, Any]]:
    """Convert validated record objects to serialized dictionaries."""
    return [
        {
            "feedback_id": r.feedback_id,
            "channel": r.channel,
            "created_at": r.created_at,
            "store_id": r.store_id,
            "store_name": r.store_name,
            "region": r.region,
            "text": r.text,
            "source_reference": r.source_reference,
            "status": r.status,
            "notes": r.notes,
        }
        for r in validated_records
    ]


def _register_upload_route(app: Flask, state: AppState) -> None:
    """Register file upload and structuring route."""
    structurer = LLMStructurer()

    @app.post("/api/ingest/upload")
    def ingest_upload() -> Response | tuple[Response, int]:
        if "file" not in request.files:
            return jsonify(error="No file provided"), 400
        f = request.files["file"]
        if not f.filename:
            return jsonify(error="Empty file name"), 400
        raw_bytes = f.read(10 * 1024 * 1024 + 1)
        if len(raw_bytes) > 10 * 1024 * 1024:
            return jsonify(error="File exceeds maximum 10MB limit"), 413
        default_date = request.form.get("default_date") or None
        custom_key = request.headers.get("X-Gemini-API-Key", "").strip().strip("'\"")
        active_structurer = LLMStructurer(api_key=custom_key) if custom_key else structurer
        try:
            chunks = parse_file(f.filename, raw_bytes)
            if not chunks:
                return jsonify(error="No readable text found in document"), 400
            store_names_hint = list(state.store_name.values())
            raw_records = []
            for ch in chunks[:15]:
                raw_records.extend(
                    active_structurer.structure_chunk(ch, store_names_hint=store_names_hint, default_date=default_date)
                )
            validator = IngestionValidator(state.data.stores, state.resolver)
            validated_records, stats = validator.validate_candidate_records(raw_records)
            return jsonify(records=_format_ingested_records(validated_records), stats=stats, filename=f.filename)
        except Exception as e:
            return jsonify(error=str(e)), 500


def _register_dataset_routes(
    app: Flask,
    state: AppState,
    on_dataset_change: Callable[[], Any] | None = None,
) -> None:
    """Register dataset status, swap, reset, and export routes."""

    @app.get("/api/ingest/status")
    def ingest_status() -> Response:
        return jsonify(state.dataset_info())

    @app.post("/api/ingest/analyze")
    def ingest_analyze() -> Response | tuple[Response, int]:
        body = request.get_json(silent=True)
        if not isinstance(body, dict) or "records" not in body:
            abort(400)
        records = body["records"]
        name = body.get("name") or "Custom Upload"
        if not isinstance(records, list) or not records:
            return jsonify(error="No records provided to analyze"), 400
        try:
            df = IngestionValidator.to_feedback_dataframe(records)
            if df.empty:
                return jsonify(error="Records contain no valid data"), 400
            info = state.load_custom_dataset(df, name=name)
            if on_dataset_change is not None:
                on_dataset_change()
            return jsonify(status="ok", dataset=info)
        except Exception as e:
            return jsonify(error=str(e)), 500

    @app.route("/api/ingest/reset", methods=["GET", "POST"])
    def ingest_reset() -> Response:
        info = state.reset_to_default()
        if on_dataset_change is not None:
            on_dataset_change()
        return jsonify(status="ok", dataset=info)

    @app.post("/api/ingest/export")
    def ingest_export() -> Response:
        body = request.get_json(silent=True)
        records = body.get("records", []) if isinstance(body, dict) else []
        if not records:
            abort(400)
        df = IngestionValidator.to_feedback_dataframe(records)
        resp = Response(df.to_csv(index=False), mimetype="text/csv")
        resp.headers["Content-Disposition"] = 'attachment; filename="converted_feedback.csv"'
        return resp


def register_ingest_routes(
    app: Flask,
    state: AppState,
    on_dataset_change: Callable[[], Any] | None = None,
) -> None:
    """Register upload, dataset analysis, reset, and CSV export endpoints."""
    _register_upload_route(app, state)
    _register_dataset_routes(app, state, on_dataset_change)
