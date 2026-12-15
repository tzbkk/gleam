"""Structured Debian and upstream source tools (BTS, UDD, Repology)."""

from __future__ import annotations

import hashlib
import json
from typing import Any

from gleam.core.result import UsageError
from gleam.core.sources.bts import (
    BTS_SOURCES,
    CONTROL_INLINE_MAX,
    control_summary,
    validate_bug_id,
)
from gleam.core.sources.udd import (
    DATASET_NAMES,
    DATASETS,
    UddPolicy,
    list_datasets,
)
from gleam.core.storage import source_dir_for_label
from gleam.core.transport import FetchOutcome, HopResult

from .ledger import bounded_evidence_text, error_dict
from .prompts import (
    BTS_BODY_CAP_CEIL,
    BTS_BODY_CAP_FLOOR,
    BTS_MSG_CAP,
    UDD_RESULT_CHAR_BUDGET,
)

__all__ = [
    "tool_fetch_bug",
    "tool_fetch_udd",
    "tool_repology",
    "udd_candidate_urls",
    "udd_effective_limit",
]


def _render_bts_message(
    m: dict[str, Any], *, body_cap: int, summarize_control: bool,
    bug_id: int, package: str,
) -> tuple[dict[str, Any], str]:
    """The displayed message entry and its full rendered text.

    A control message in summary mode is rendered by
    :func:`control_summary`: a batch of more than
    ``CONTROL_INLINE_MAX`` commands becomes the compact summary (final
    text, never cut, ``body_truncated`` False); anything else is cut
    at ``body_cap`` like every other body.
    """
    public = {
        k: v for k, v in m.items()
        if k != "body_text" and not k.startswith("_")
    }
    text = m["body_text"]
    control = None
    if summarize_control and m.get("_is_control"):
        text, control = control_summary(
            m["_control"], bug_id=bug_id, package=package,
            body=m["body_text"])
    folded = (
        control is not None
        and control["command_total"] > CONTROL_INLINE_MAX
    )
    cut = not folded and len(text) > body_cap
    entry = {
        **public,
        "body_text": text[:body_cap] + (
            f" […truncated at {body_cap} chars]" if cut else ""
        ),
        "body_truncated": (
            False if folded else bool(public.get("body_truncated") or cut)
        ),
    }
    if control is not None:
        entry.update(is_control=True, control=control)
    return entry, text


def udd_effective_limit(
    udd_limit: int | None, udd_policy: UddPolicy
) -> int:
    if udd_limit is not None:
        return int(udd_limit)
    return int(udd_policy.max_rows_per_dataset)


def udd_candidate_urls(result: Any) -> list[str]:
    urls: list[str] = []

    def add(value: Any) -> None:
        if isinstance(value, str) and value.startswith(
            ("http://", "https://")
        ):
            if value not in urls:
                urls.append(value)

    for row, prov in zip(result.rows, result.provenance):
        if not isinstance(prov, str) or not prov.startswith("udd:"):
            continue
        dataset = prov.split("#", 1)[0][len("udd:") :]
        if dataset in ("source", "sources"):
            add(row.get("homepage"))
            add(row.get("vcs_url"))
            add(row.get("vcs_browser"))
        elif dataset == "upstream":
            add(row.get("upstream_url"))
        elif dataset in ("packaging", "vcswatch"):
            add(row.get("url"))
            add(row.get("browser"))
        elif dataset in ("metadata", "upstream_metadata"):
            if row.get("key") in (
                "Repository",
                "Repository-Browse",
                "Homepage",
            ):
                add(row.get("value"))
    return urls


def tool_fetch_bug(ctx: Any, args: dict[str, Any]) -> dict[str, Any]:
    if not ctx.bts_enabled:
        return {
            "error": {
                "kind": "capability-disabled",
                "message": "fetch_bug was disabled by the operator for "
                "this run (--no-bts); honest capability "
                "report, not a BTS verdict.",
            }
        }
    raw = args.get("bug_id")
    try:
        bug_id = validate_bug_id(raw)
    except UsageError as exc:
        return {"error": {"kind": "argument-invalid", "message": str(exc)}}
    source = args.get("source", "auto")
    if source not in BTS_SOURCES:
        return {
            "error": {
                "kind": "argument-invalid",
                "message": f"source must be one of "
                f"{list(BTS_SOURCES)}; got {source!r}",
            }
        }
    client = ctx.get_bts_client()
    result = client.fetch(bug_id, source=source)
    if result.status == "failed":
        payload: dict[str, Any] = {
            "bug_id": bug_id,
            "source": source,
            "error": error_dict(result.errors[0]),
            "note": (
                "error means unknown; never proof that the bug "
                "or its discussion is absent"
            ),
            "http_requests_so_far": client.request_count,
        }
        if result.attempts:
            payload["error"]["attempts"] = result.attempts
        return payload
    hop = HopResult(
        url=result.url,
        status=result.http_status,
        headers={},
        body=result.body_bytes,
    )
    fetch_outcome = FetchOutcome(
        ok=True,
        status=result.http_status,
        final_url=result.url,
        body=result.body_bytes,
        hops=[hop],
    )
    obs_id = ctx.observe(
        url=result.url,
        label="agent-bts",
        result=fetch_outcome,
        source=source_dir_for_label("agent-bts"),
        extra={"bug_id": bug_id, "source": source},
    )
    raw_ref = ctx.records[-1]["source_document"]["path"]
    body_cap = max(
        BTS_BODY_CAP_FLOOR,
        min(BTS_BODY_CAP_CEIL, int(ctx.limits["max_body_chars"])),
    )
    rendered = [
        _render_bts_message(
            m, body_cap=body_cap, summarize_control=(
                getattr(ctx, "bts_control_mode", "summary") == "summary"
            ),
            bug_id=bug_id, package=ctx.package,
        )
        for m in result.messages
    ]
    shown = [entry for entry, _ in rendered[:BTS_MSG_CAP]]
    evidence_urls = [result.bug_page_url] + [
        u for entry in shown for u in entry.get("urls", [])
        if isinstance(u, str)
    ]
    hidden = result.message_count - len(shown)
    payload = {
        "bug_id": bug_id,
        "observation_id": obs_id,
        "source": result.source,
        "source_selection": result.source_selection,
        "attempts": result.attempts,
        "source_kind": "debian-bts-public-discussion",
        "url": result.url,
        "bug_page_url": result.bug_page_url,
        "status": result.http_status,
        "retrieved_at": result.fetched_at,
        "messages_count": result.message_count,
        "messages": shown,
        "messages_hidden": max(0, hidden),
        "body_truncated": result.body_truncated,
        "robots": result.robots,
        "challenge": result.challenge,
        "raw_ref": raw_ref,
        "http_requests_so_far": client.request_count,
        "note": (
            "public Debian BTS records; attachments are "
            "metadata only (never separately extracted, "
            "written, or executed; the SOAP attachments array "
            "is not extracted); URLs found in message bodies "
            "are eligible candidate evidence for this "
            "observation"
        ),
    }
    if hidden > 0:
        payload["messages_note"] = (
            f"{hidden} more message(s) not shown; read via "
            f"read_evidence {obs_id}"
        )
    full_text = json.dumps(
        [
            {k: v for k, v in entry.items()
             if k not in ("attachments", "is_control", "control")}
            | {"body_text": text}
            for entry, text in rendered
        ],
        ensure_ascii=False,
        indent=1,
    )
    ctx.register_evidence(
        obs_id=obs_id,
        requested_url=result.url,
        final_url=result.url,
        redirects=[],
        ok=True,
        links=[u for m in result.messages for u in m.get("urls", [])],
        full_text=full_text,
        exposed_text=json.dumps(payload, ensure_ascii=False),
        kind="bts",
        extra_urls=evidence_urls,
    )
    for entry in shown:
        body = entry.get("body_text")
        if isinstance(body, str):
            ctx.expose_segment(obs_id, body)
    return payload


def tool_fetch_udd(ctx: Any, args: dict[str, Any]) -> dict[str, Any]:
    action = args.get("action")
    if action not in ("list", "fetch"):
        return {
            "error": {
                "kind": "argument-invalid",
                "message": "action must be 'list' or 'fetch'",
            }
        }
    if action == "list":
        return {
            "action": "list",
            "catalog": list_datasets(),
            "note": (
                "catalog only; no database query was made. Use "
                "action='fetch' with datasets=[...]"
            ),
        }
    if not ctx.udd_enabled:
        return {
            "error": {
                "kind": "capability-disabled",
                "message": "fetch_udd was disabled by the operator for "
                "this run (--no-udd); honest capability "
                "report, not a UDD verdict.",
            }
        }
    datasets = args.get("datasets")
    if (
        isinstance(datasets, str)
        or not isinstance(datasets, list)
        or not datasets
    ):
        return {
            "error": {
                "kind": "argument-invalid",
                "message": "datasets must be a non-empty list of "
                "dataset names (see action='list')",
            }
        }
    seen: list[str] = []
    for item in datasets:
        if not isinstance(item, str) or item not in DATASET_NAMES:
            return {
                "error": {
                    "kind": "argument-invalid",
                    "message": f"unknown dataset {item!r}; allowed "
                    f"datasets: {list(DATASET_NAMES)}",
                }
            }
        if item not in seen:
            seen.append(item)
    if len(seen) > int(ctx.udd_policy.max_datasets):
        return {
            "error": {
                "kind": "argument-invalid",
                "message": f"{len(seen)} datasets exceed the per-query "
                f"dataset cap {int(ctx.udd_policy.max_datasets)}",
            }
        }
    if ctx.udd_dataset_scope and any(
        name not in ctx.udd_dataset_scope for name in seen
    ):
        return {
            "error": {
                "kind": "argument-out-of-scope",
                "message": f"dataset selection {seen} leaves the "
                f"operator-configured scope for this run "
                f"({list(ctx.udd_dataset_scope)}); select "
                f"within the configured datasets "
                f"(call-level overrides do not exist)",
            }
        }
    if args.get("release") is not None or args.get("limit") is not None:
        override_note: str | None = (
            "call-level release/limit arguments are "
            "not honored: the run-fixed "
            "operator configuration applies"
        )
    else:
        override_note = None
    limit = udd_effective_limit(ctx.udd_limit, ctx.udd_policy)
    projected = sum(
        min(limit, DATASETS[d]["row_cap"] or limit) for d in seen
    )
    budget_error = ctx.check_udd_budget(projected)
    if budget_error:
        return {"error": budget_error}
    try:
        result = ctx.get_udd_client().query(
            seen,
            source=ctx.package,
            release=ctx.default_release,
            limit=limit,
        )
    except UsageError as exc:
        return {
            "error": {"kind": "argument-invalid", "message": str(exc)},
            "note": (
                "error means unknown; never proof that the "
                "package lacks UDD rows or bugs"
            ),
        }
    ctx.record_udd_call()
    ok = result.status == "ok"
    error = error_dict(result.errors[0]) if result.errors else None
    field_cap = int(ctx.display["field_char_cap"])
    datasets_data: dict[str, dict[str, Any]] = {}
    document_rows: dict[str, list[list[Any]]] = {}
    for name in result.datasets:
        columns = list(DATASETS[name]["columns"])
        pair = [
            (row, prov)
            for row, prov in zip(result.rows, result.provenance)
            if prov.startswith(f"udd:{name}#")
        ]
        rows: list[list[Any]] = []
        full_rows: list[list[Any]] = []
        provenance: list[str] = []
        for row, prov in pair:
            out_row = []
            for col in columns:
                value = row.get(col, "")
                if isinstance(value, str) and len(value) > field_cap:
                    value = (
                        value[:field_cap]
                        + f" […field truncated at {field_cap} "
                        f"chars; full value in the raw response]"
                    )
                out_row.append(value)
            rows.append(out_row)
            full_rows.append([row.get(col, "") for col in columns])
            provenance.append(prov)
        info = result.dataset_info.get(name, {})
        entry = {
            "status": result.status,
            "columns": columns,
            "rows": rows,
            "provenance": provenance,
            "row_count": info.get("row_count", len(rows)),
            "limit": info.get("limit", limit),
            "more_available": info.get("more_available", False),
            "hidden_row_count": info.get("hidden_row_count", 0),
        }
        datasets_data[name] = entry
        document_rows[name] = full_rows
    stored = None
    record_extra = None
    if ok:
        document_datasets = {
            name: {
                "columns": entry["columns"],
                "rows": document_rows[name],
                "provenance": entry["provenance"],
                "truncated": bool(entry["more_available"]),
            }
            for name, entry in datasets_data.items()
        }
        datasets_json = json.dumps(
            document_datasets,
            sort_keys=True,
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")
        document = {
            "source": "fetch_udd",
            "requested_url": result.dsn_display,
            "url": result.dsn_display,
            "status": "ok",
            "hops": [],
            "content_sha256": hashlib.sha256(datasets_json).hexdigest(),
            "content_bytes": len(datasets_json),
            "truncated": any(
                dataset["truncated"]
                for dataset in document_datasets.values()
            ),
            "body": "",
            "extra": {
                "query": {
                    "package": ctx.package,
                    "datasets": list(seen),
                    "release": ctx.default_release,
                    "limit": limit,
                },
                "datasets": document_datasets,
            },
        }
        stored = ctx.store.write_source_document("fetch_udd", document)
        record_extra = {
            "row_counts": {
                name: {
                    "row_count": len(entry["rows"]),
                    "truncated": bool(entry["more_available"]),
                }
                for name, entry in datasets_data.items()
            }
        }
    fetch_outcome = FetchOutcome(
        ok=ok,
        status=None,
        final_url=result.dsn_display,
        body=b"",
        error=error,
    )
    obs_id = ctx.observe(
        url=result.dsn_display,
        label="agent-udd",
        result=fetch_outcome,
        source=source_dir_for_label("agent-udd"),
        method="PG8000-READONLY",
        stored_document=stored,
        record_extra=record_extra,
    )
    payload: dict[str, Any] = {
        "action": "fetch",
        "package": ctx.package,
        "observation_id": obs_id,
        "source_kind": "udd-mirror-readonly-rows",
        "endpoint": result.dsn_display,
        "template_version": result.template_version,
        "retrieved_at": result.fetched_at,
        "server": result.server,
        "release": result.release,
        "datasets": list(result.datasets),
        "datasets_data": datasets_data,
        "notes": result.notes,
        "note": (
            "rows are live UDD database facts (weaker than "
            "fetched page content for identity claims); row "
            "timestamps are source-side data, retrieved_at is "
            "client-side; URL fields from these rows are "
            "eligible candidate URLs for this observation; "
            "each row's provenance entry is its "
            "udd:<dataset>#row=N citation (copy exactly into "
            "finish_investigation fact_evidence)"
        ),
    }
    if override_note:
        payload["call_override_note"] = override_note
    if not ok:
        payload["error"] = error
        payload["note"] = (
            "UDD query failed honestly; never read as 'no rows' or 'no bugs'"
        )
    full_text = json.dumps(datasets_data, ensure_ascii=False, indent=1)
    trim_note = (
        f"trimmed to fit {UDD_RESULT_CHAR_BUDGET}-char "
        f"tool-result budget; refetch with smaller limit/"
        f"dataset subset"
    )
    guard = 0
    while (
        len(json.dumps(payload, ensure_ascii=False)) > UDD_RESULT_CHAR_BUDGET
        and guard < 4000
    ):
        guard += 1
        target = None
        for name in reversed(list(payload["datasets_data"])):
            if payload["datasets_data"][name]["rows"]:
                target = name
                break
        if target is None:
            break
        entry = payload["datasets_data"][target]
        entry["rows"].pop()
        entry["provenance"].pop()
        entry["row_count"] = len(entry["rows"])
        entry["hidden_row_count"] = entry.get("hidden_row_count", 0) + 1
        entry["more_available"] = True
        entry["note"] = trim_note
        payload["trimmed"] = True
        payload["trim_note"] = trim_note
    ctx.record_udd_rows(
        sum(
            int(entry.get("row_count", 0))
            for entry in payload["datasets_data"].values()
        )
    )
    for entry in payload["datasets_data"].values():
        for citation in entry["provenance"]:
            ctx.record_fact_citation(citation, obs_id)
    evidence_urls = udd_candidate_urls(result)
    ctx.register_evidence(
        obs_id=obs_id,
        requested_url=result.dsn_display,
        final_url=result.dsn_display,
        redirects=[],
        ok=ok,
        links=[],
        full_text=full_text,
        exposed_text=json.dumps(payload, ensure_ascii=False),
        kind="udd",
        extra_urls=evidence_urls,
    )
    for entry in payload["datasets_data"].values():
        columns = entry.get("columns", [])
        for row in entry.get("rows", []):
            lines = []
            for column, value in zip(columns, row):
                rendered = (
                    value
                    if isinstance(value, str)
                    else json.dumps(value, ensure_ascii=False)
                )
                lines.append(f"{column}: {rendered}")
            ctx.expose_segment(obs_id, "\n".join(lines))
    return payload


def tool_repology(ctx: Any, args: dict[str, Any]) -> dict[str, Any]:
    if not ctx.repology_enabled:
        return {
            "error": {
                "kind": "capability-disabled",
                "message": "repology was disabled by the operator for "
                "this run (--no-repology); honest capability "
                "report, not a Repology verdict.",
            }
        }
    action = args.get("action")
    if action not in ("search", "project"):
        return {
            "error": {
                "kind": "argument-invalid",
                "message": f"action must be 'search' or 'project'; "
                f"got {action!r}",
            }
        }
    client = ctx.get_repology_client()
    try:
        result = client.query(
            action, query=args.get("query"), slug=args.get("slug")
        )
    except UsageError as exc:
        return {"error": {"kind": "argument-invalid", "message": str(exc)}}
    error = error_dict(result.errors[0]) if result.errors else None
    final_url = result.final_url or result.api_url
    fetch_outcome = FetchOutcome(
        ok=(result.status == "ok"),
        status=result.http_status,
        final_url=final_url,
        body=result.body,
        body_truncated=result.body_truncated,
        error=error,
        robots=result.robots,
    )
    digest = result.digest
    document_extra: dict[str, Any] = {"action": result.action}
    if result.action == "project":
        document_extra["slug"] = result.slug
        summary: dict[str, Any] = {
            "entries": digest.get("total_entries", 0),
            "versions": [
                tier.get("version") for tier in digest.get("versions", [])
            ],
        }
    else:
        document_extra["query"] = result.query
        summary = {
            "slugs": [
                row.get("slug") for row in digest.get("projects", [])
            ],
            "more": digest.get("more", 0),
        }
    document_extra["result_summary"] = summary if digest else None
    obs_id = ctx.observe(
        url=result.api_url,
        label="agent-repology",
        result=fetch_outcome,
        source=source_dir_for_label("agent-repology"),
        extra=document_extra,
        policy=client.fetcher_policy,
    )
    payload: dict[str, Any] = {
        "action": action,
        "query": result.query,
        "slug": result.slug,
        "observation_id": obs_id,
        "api_url": result.api_url,
        "status": result.http_status,
        "source_kind": "repology-api-structured-data",
        "retrieved_at": result.fetched_at,
    }
    if error:
        payload["error"] = error
        payload["note"] = result.note or (
            "failure means unknown; never proof that the project is absent"
        )
    else:
        payload["digest"] = result.digest
        payload["note"] = result.note or (
            "cross-distro packaging facts (Repology); weaker than "
            "fetched page content for identity claims"
        )
    full_text = bounded_evidence_text(
        json.dumps(result.digest, ensure_ascii=False, indent=1),
        int(ctx.limits["max_body_chars"]) * 4,
    )
    ctx.register_evidence(
        obs_id=obs_id,
        requested_url=result.api_url,
        final_url=final_url,
        redirects=[],
        ok=(result.status == "ok"),
        links=[],
        full_text=full_text,
        exposed_text=json.dumps(payload, ensure_ascii=False),
        kind="repology-api",
        extra_urls=[],
    )
    return payload
