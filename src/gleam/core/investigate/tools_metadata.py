"""Managed ``fetch_metadata`` tool: Debian changelog/copyright digests."""

from __future__ import annotations

import json
import re
from typing import Any

from gleam.core.result import UsageError
from gleam.core.storage import source_dir_for_label
from gleam.core.transport import FetchOutcome

from .ledger import error_dict

__all__ = ["tool_fetch_metadata"]

_URL_RE = re.compile(r"https?://[^\s<>\"'`)\]]+")
_URL_TRAILING = ".,;:!?)]"
_URL_CAP = 60


def _extract_urls(text: str) -> list[str]:
    urls: list[str] = []
    for match in _URL_RE.finditer(text):
        url = match.group(0).rstrip(_URL_TRAILING)
        if url and url not in urls:
            urls.append(url)
        if len(urls) >= _URL_CAP:
            break
    return urls


def _digest_segments(document: str, digest: dict[str, Any]) -> list[str]:
    segments: list[str] = []

    def add(value: Any) -> None:
        if isinstance(value, str) and value and value not in segments:
            segments.append(value)

    if document == "changelog":
        for stanza in digest.get("stanzas") or []:
            add(stanza.get("text"))
        add(digest.get("head_excerpt"))
    else:
        for key in ("upstream_name", "upstream_contact", "comment",
                    "head_excerpt"):
            add(digest.get(key))
        for entry in digest.get("files") or []:
            for key in ("files", "copyright", "license"):
                add(entry.get(key))
    return segments


def tool_fetch_metadata(ctx: Any, args: dict[str, Any]) -> dict[str, Any]:
    if not ctx.metadata_enabled:
        return {
            "error": {
                "kind": "capability-disabled",
                "message": "fetch_metadata was disabled by the operator "
                "for this run (--no-metadata); honest capability "
                "report, not a metadata verdict.",
            }
        }
    version = args.get("version")
    if not isinstance(version, str) or not version.strip():
        return {
            "error": {
                "kind": "argument-invalid",
                "message": "version must be a non-empty string (the "
                "Debian source version, e.g. 1.5-5, as shown by "
                "fetch_udd sources)",
            }
        }
    component = args.get("component", "main")
    if component is None:
        component = "main"
    if not isinstance(component, str):
        return {
            "error": {
                "kind": "argument-invalid",
                "message": "component must be one of main, contrib, "
                "non-free, non-free-firmware",
            }
        }
    client = ctx.get_metadata_client()
    try:
        result = client.query(
            source=ctx.package, version=version, component=component)
    except UsageError as exc:
        return {"error": {"kind": "argument-invalid", "message": str(exc)}}
    observation_ids: dict[str, str] = {}
    raw_texts: dict[str, str] = {}
    for document in result.documents:
        error = (error_dict(document.error)
                 if document.error is not None else None)
        outcome = FetchOutcome(
            ok=(document.status == "ok"),
            status=document.http_status,
            final_url=document.final_url or document.url,
            body=document.body,
            body_truncated=document.body_truncated,
            error=error,
            robots=document.robots,
        )
        observation_ids[document.document] = ctx.observe(
            url=document.url,
            label="agent-metadata",
            result=outcome,
            source=source_dir_for_label("agent-metadata"),
            extra={
                "document": document.document,
                "source": result.source,
                "version": result.version,
                "component": result.component,
            },
            policy=client.fetcher_policy,
        )
        raw_texts[document.document] = document.body.decode(
            "utf-8", "replace")
    documents_payload: dict[str, Any] = {}
    for document in result.documents:
        data = document.to_data()
        data["observation_id"] = observation_ids[document.document]
        documents_payload[document.document] = data
    payload: dict[str, Any] = {
        "source": result.source,
        "version": result.version,
        "component": result.component,
        "status": result.status,
        "observation_ids": observation_ids,
        "documents": documents_payload,
        "note": result.note,
    }
    if result.errors:
        payload["errors"] = [error_dict(item) for item in result.errors]
    exposed = json.dumps(payload, ensure_ascii=False)
    for document in result.documents:
        obs_id = observation_ids[document.document]
        raw_text = raw_texts[document.document]
        urls = (_extract_urls(raw_text)
                if document.status == "ok" else [])
        for link in urls:
            ctx.discover_github_repo(link)
        qualifying = [document.url]
        if document.final_url and document.final_url not in qualifying:
            qualifying.append(document.final_url)
        for link in urls:
            if link not in qualifying:
                qualifying.append(link)
        ctx.register_evidence(
            obs_id=obs_id,
            requested_url=document.url,
            final_url=document.final_url or document.url,
            redirects=[],
            ok=(document.status == "ok"),
            links=[],
            full_text=raw_text,
            exposed_text=exposed,
            kind="metadata",
            extra_urls=qualifying,
        )
        for segment in _digest_segments(document.document,
                                        document.digest):
            ctx.expose_segment(obs_id, segment)
    return payload
