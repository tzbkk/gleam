"""Web, search, GitHub, evidence-paging, and report-preview investigation tools."""
# noqa: SIZE_OK — cohesive web/report tool module; plan C2.4 specs ~430 LOC (<= 750).

from __future__ import annotations

import json
import re
from typing import Any
from urllib.parse import urlparse

from gleam.core.result import UsageError
from gleam.core.storage import source_dir_for_label
from gleam.core.transport import FetchOutcome, extract_text

from .ledger import bounded_evidence_text, error_dict
from .prompts import SEARCH_ENGINE
from .validate import collect_dismissals, is_2xx, validate_report

__all__ = [
    "tool_fetch_url",
    "tool_github",
    "tool_inspect_report_state",
    "tool_read_evidence",
    "tool_search_web",
    "tool_validate_report_draft",
]


def tool_inspect_report_state(ctx: Any, args: dict[str, Any]) -> dict[str, Any]:
    del args
    return ctx.report_state()


def tool_validate_report_draft(ctx: Any, args: dict[str, Any]) -> dict[str, Any]:
    draft = args.get("draft")
    if not isinstance(draft, dict):
        return {
            "accepted": False,
            "problems": ["draft must be an object"],
            "ledger": ctx.report_state(),
        }
    problems = validate_report(draft, ctx)
    return {
        "accepted": not problems,
        "problems": problems,
        "ledger": ctx.report_state(dismissed=collect_dismissals(draft, ctx)),
        "message": (
            "draft is ready for finish_investigation"
            if not problems
            else "revise the draft and validate it again; this "
            "preview does not consume a finish repair"
        ),
    }


def _refusal_hint(ctx: Any, kind: str, url: str) -> str | None:
    """A redirect-to-the-right-tool suggestion for a robots refusal:
    gleam-authored constants only, matched by exact host (hostname is
    already lowercased; userinfo, ports and look-alike hosts never
    match). The two path hints additionally require the ``robots-
    disallow`` kind (a host-level unknown refusal turns the alternative
    URL back as well). No match -> None: the payload then carries no
    hint key."""

    host = urlparse(url).hostname
    if host == "github.com":
        if ctx.github_base:
            return (
                "use the github tool (actions repo, releases, commits, "
                "forks, readme) for owner/repo data instead of fetching "
                "github.com pages"
            )
        return (
            "the github tool is disabled in this run; rely on search "
            "snippets and state the uncertainty"
        )
    if host == "bugs.debian.org":
        if ctx.bts_enabled:
            return (
                "use fetch_bug with the bug number from this URL "
                "instead of fetching the page"
            )
        return (
            "fetch_bug is disabled in this run; cite the search "
            "snippet instead"
        )
    if kind != "robots-disallow":
        return None
    path = urlparse(url).path
    if host == "salsa.debian.org" and path.startswith("/-/raw/"):
        return (
            "fetch the same file as a blob page instead: replace "
            "/-/raw/ with /-/blob/ in the path"
        )
    if host == "sourceforge.net" and re.match(
            r"^/p/[^/]+/code/?$", path):
        return (
            "fetch the browser view instead: insert /HEAD/tree after "
            "/code in the path"
        )
    return None


def tool_fetch_url(ctx: Any, args: dict[str, Any]) -> dict[str, Any]:
    url = args.get("url")
    max_url = int(ctx.display["max_url_chars"])
    if not isinstance(url, str) or not url.strip():
        return {
            "error": {
                "kind": "argument-invalid",
                "message": "url must be a non-empty string",
            }
        }
    if len(url) > max_url:
        return {
            "error": {
                "kind": "argument-invalid",
                "message": f"url too long (max {max_url} chars)",
            }
        }
    result = ctx.fetcher.fetch(url)
    ctx.cover_github_repos(
        [url, result.final_url]
        + [hop.get("to") for hop in result.redirect_chain]
    )
    obs_id = ctx.observe(
        url=url,
        label="agent-fetch",
        result=result,
        source=source_dir_for_label("agent-fetch"),
    )
    payload: dict[str, Any] = {
        "observation_id": obs_id,
        "requested_url": url,
        "final_url": result.final_url,
        "status": result.status,
        "redirects": result.redirect_chain,
        "content_bytes": result.content_bytes,
        "body_truncated": bool(result.body_truncated),
        "robots": result.robots,
    }
    rich = None
    if result.ok and result.body is not None:
        content_type = ""
        for hop in reversed(result.hops):
            values = (hop.headers or {}).get("content-type")
            if values:
                content_type = values[0]
                break
        rich = extract_text(result.body, content_type, result.final_url or url)
        body_text = rich.text
        cap = int(ctx.limits["max_body_chars"])
        if len(body_text) > cap:
            body_text = (
                body_text[:cap]
                + f" […body text truncated at {cap} chars; "
                f"use read_evidence with offset for more]"
            )
        link_cap = int(ctx.limits["max_links"])
        links = rich.links
        shown, hidden = links[:link_cap], len(links) - link_cap
        anchor_entries = [
            {"text": a["text"], "url": a["url"]}
            for a in rich.anchors
            if a["url"]
        ][:link_cap]
        if is_2xx(result.status):
            for link in shown:
                ctx.discover_github_repo(link)
        payload.update(
            {
                "links": shown,
                "content_type": content_type,
                "body_kind": rich.kind,
                "body_text": body_text,
                "extractor": rich.extractor,
                "attribution": {
                    "metadata": rich.metadata,
                    "anchors": anchor_entries,
                    "mailto": rich.mailtos[: int(ctx.display["mailto_max"])],
                    "copyright_lines": rich.copyright_lines[
                        : int(ctx.display["copyright_max"])
                    ],
                    "footer_lines": rich.footer_lines[
                        : int(ctx.display["footer_max"])
                    ],
                    "captured_before_boilerplate_cleanup": True,
                },
            }
        )
        if rich.notes:
            payload["extraction_notes"] = rich.notes
        if hidden > 0:
            payload["links_note"] = f"{hidden} more links not shown"
        anchors_hidden = max(0, rich.anchors_total - len(anchor_entries))
        if anchors_hidden:
            payload["attribution"]["anchors_note"] = (
                f"{anchors_hidden} more anchors not shown"
            )
    if result.error:
        payload["error"] = result.error
    elif (
        result.ok
        and isinstance(result.status, int)
        and 400 <= result.status < 500
    ):
        payload["error"] = {
            "kind": f"http-{result.status}",
            "message": (
                f"the server answered status {result.status}: "
                f"an error page, not the resource"
            ),
        }
    if payload.get("error"):
        kind = payload["error"].get("kind")
        if kind in ("robots-disallow", "robots-unknown"):
            if kind == "robots-disallow":
                prefix = ""
                if result.redirect_chain:
                    prefix = (
                        f"after {len(result.redirect_chain)} redirect "
                        "hop(s) from the requested URL, "
                    )
                payload["note"] = (
                    f"{prefix}not fetched: {result.robots['detail']}. "
                    "The rule holds for the rest of this run: this URL "
                    "and every URL it covers on that host will be "
                    "refused again without a request."
                )
            else:
                tail = (
                    "; it is re-judged in the next round."
                    if result.robots.get("transient")
                    else "; it holds for the rest of this run."
                )
                payload["note"] = (
                    f"not fetched: {result.robots['detail']}. "
                    "This is a host-level refusal, not a statement "
                    f"about the page{tail}"
                )
            hint = _refusal_hint(ctx, kind, result.final_url or url)
            if hint:
                payload["hint"] = hint
        else:
            payload["note"] = (
                "error means unknown, never proof of absence or death"
            )
    full_text, full_links = "", []
    if rich is not None:
        full_text, full_links = rich.text, rich.links
    ctx.register_evidence(
        obs_id=obs_id,
        requested_url=url,
        final_url=result.final_url,
        redirects=result.redirect_chain,
        ok=result.ok,
        links=full_links,
        full_text=full_text,
        exposed_text=json.dumps(payload, ensure_ascii=False),
    )
    body_text = payload.get("body_text")
    if isinstance(body_text, str) and body_text:
        ctx.expose_segment(obs_id, body_text)
    return payload


def tool_search_web(ctx: Any, args: dict[str, Any]) -> dict[str, Any]:
    query = args.get("query")
    max_query = int(ctx.display["max_search_query_chars"])
    if not isinstance(query, str) or not query.strip():
        return {
            "error": {
                "kind": "argument-invalid",
                "message": "query must be a non-empty string",
            }
        }
    if len(query) > max_query:
        return {
            "error": {
                "kind": "argument-invalid",
                "message": f"query too long (max {max_query} chars)",
            }
        }
    if not ctx.search_enabled:
        return {
            "error": {
                "kind": "capability-disabled",
                "message": "search_web was disabled by the operator for "
                "this run (--no-search-web); investigate via "
                "fetch_url instead. This is an honest "
                "capability report, not a search result.",
            }
        }
    client = ctx.get_search_client()
    if client is None:
        return {
            "error": {
                "kind": "capability-unavailable",
                "message": "no search client configured for this run "
                "(operator did not provide --search-base); "
                "this is an honest capability report, not a "
                "result.",
            }
        }
    budget_error = ctx.reserve_shared_request("search_web")
    if budget_error:
        return {"error": budget_error}
    resp = client.search(query)
    error = error_dict(resp.errors[0]) if resp.errors else None
    if resp.http_status is None:
        outcome_result = FetchOutcome(
            ok=False,
            final_url=resp.final_url,
            error=error or {"kind": "search-error", "message": "?"},
        )
    elif 300 <= resp.http_status < 400:
        outcome_result = FetchOutcome(
            ok=False,
            status=resp.http_status,
            final_url=resp.final_url,
            body=resp.raw_body,
            error=error,
        )
    elif (
        resp.http_status >= 500
        or (error or {}).get("kind") == "http-5xx"
    ):
        outcome_result = FetchOutcome(
            ok=False,
            status=resp.http_status,
            final_url=resp.final_url,
            body=resp.raw_body,
            error=error
            or {
                "kind": "http-5xx",
                "message": f"HTTP {resp.http_status} from search endpoint",
            },
        )
    elif resp.status != "ok" and error:
        # The client graded the exchange failed despite a completed
        # HTTP answer (e.g. the ambiguous all-engines-failed-or-empty
        # zero-results-plus-engine-failures grade): the observation must
        # never look like a successful fetch.
        outcome_result = FetchOutcome(
            ok=False,
            status=resp.http_status,
            final_url=resp.final_url,
            body=resp.raw_body,
            error=error,
        )
    else:
        outcome_result = FetchOutcome(
            ok=True,
            status=resp.http_status,
            final_url=resp.final_url,
            body=resp.raw_body,
        )
    obs_id = ctx.observe(
        url=resp.final_url or query,
        label="agent-search",
        result=outcome_result,
        source=source_dir_for_label("agent-search"),
        extra={"query": query},
    )
    payload: dict[str, Any] = {
        "engine": SEARCH_ENGINE,
        "search_base": getattr(client, "base", None),
        "query": query,
        "observation_id": obs_id,
        "final_url": resp.final_url,
        "status": resp.http_status,
        "source_kind": "third-party-search-results",
        "retrieved_at": ctx.deps.utc_now(),
    }
    if resp.status == "ok" or resp.results or error:
        result_cap = int(ctx.limits["max_links"])
        results = resp.results[:result_cap]
        for entry in results:
            if isinstance(entry, dict):
                ctx.discover_github_repo(entry.get("url"))
        payload.update(
            {
                "results": results,
                "result_count": len(resp.results),
                "results_hidden": max(0, len(resp.results) - result_cap),
                "deduped_from_provider_duplicates": resp.deduped_count,
                "number_of_results": resp.number_of_results,
                "unresponsive_engines": resp.unresponsive_engines,
            }
        )
    if error:
        payload["error"] = error
        if resp.results:
            payload["note"] = (
                "partial: the error above is explicit but usable "
                "results were returned (e.g. some engines reported "
                "captcha); these result URLs are still eligible "
                "candidates while snippets remain third-party search "
                "summaries (weaker evidence than fetched page "
                "content); this is not a 'no results' answer"
            )
        else:
            payload["note"] = (
                "search failure is explicit and means unknown; do "
                "not fabricate results or read it as 'no results'"
            )
    else:
        payload["note"] = (
            "result URLs are eligible candidates; "
            "snippets are third-party search summaries "
            "(weaker evidence than fetched page "
            "content; verify by fetching before "
            "concluding identity)"
        )
    ctx.register_evidence(
        obs_id=obs_id,
        requested_url=payload["final_url"],
        final_url=resp.final_url,
        redirects=[],
        ok=not error,
        links=[
            r["url"]
            for r in resp.results
            if isinstance(r, dict) and r.get("url")
        ],
        full_text=resp.rendered_text,
        exposed_text=json.dumps(payload, ensure_ascii=False),
        kind="search",
        extra_urls=[
            r["url"]
            for r in resp.results
            if isinstance(r, dict) and r.get("url")
        ],
    )
    return payload


def github_client(ctx: Any) -> Any:
    """The run's one GitHub client, built on the first ``github`` call:
    its robots cache and request count span the run, and every call
    re-applies the remaining shared budget before querying."""

    if ctx.github_client is None:
        fetch_policy = {
            "max_bytes": int(ctx.fetcher.policy.get("max_bytes", 262144)),
            "timeout_s": float(ctx.fetcher.policy.get("timeout_s", 15.0)),
            "max_redirects": int(ctx.fetcher.policy.get("max_redirects", 3)),
            "min_interval_s": float(
                ctx.fetcher.policy.get("min_interval_s", 1.0)
            ),
        }
        ctx.github_client = ctx.deps.github_client_cls(
            api_base=ctx.github_base,
            policy=ctx.github_policy,
            fetch_policy=fetch_policy,
            verbose=ctx.verbose,
        )
    return ctx.github_client


def tool_github(ctx: Any, args: dict[str, Any]) -> dict[str, Any]:
    if not ctx.github_base:
        return {
            "error": {
                "kind": "capability-disabled",
                "message": "github was disabled by the operator for "
                "this run (--no-github); use fetch_url on "
                "public pages instead. Honest capability "
                "report, not a GitHub verdict.",
            }
        }
    action = args.get("action")
    owner = args.get("owner")
    repo = args.get("repo")
    page = args.get("page")
    per_page = args.get("per_page")
    ctx.cover_github_repo(owner, repo)
    remaining = ctx.remaining_requests()
    if remaining <= 0:
        return {"error": ctx.budget_exhausted_error("github")}
    client = github_client(ctx)
    client.set_request_budget(remaining)
    before = client.request_count
    try:
        result = client.query(
            action, owner, repo, page=page, per_page=per_page
        )
    except UsageError as exc:
        return {
            "error": {"kind": "argument-invalid", "message": str(exc)}
        }
    finally:
        ctx.absorb_requests(client.request_count - before)
    error = error_dict(result.errors[0]) if result.errors else None
    fetch_outcome = FetchOutcome(
        ok=(result.status == "ok"),
        status=result.http_status,
        final_url=result.final_url,
        body=result.body,
        body_truncated=result.body_truncated,
        error=error,
        robots=result.robots,
    )
    github_extra: dict[str, Any] = {"action": action}
    if (
        isinstance(owner, str)
        and owner.strip()
        and isinstance(repo, str)
        and repo.strip()
    ):
        github_extra["repository"] = f"{owner}/{repo}".lower()
    obs_id = ctx.observe(
        url=result.api_url,
        label="agent-github",
        result=fetch_outcome,
        source=source_dir_for_label("agent-github"),
        extra=github_extra,
    )
    payload: dict[str, Any] = {
        "action": action,
        "owner": owner,
        "repo": repo,
        "page": result.page,
        "per_page": result.per_page,
        "observation_id": obs_id,
        "api_url": result.api_url,
        "final_url": result.final_url,
        "status": result.http_status,
        "source_kind": "github-api-structured-data",
        "retrieved_at": result.fetched_at,
    }
    if result.rate_limit:
        payload["rate_limit"] = result.rate_limit
    full_text_parts = [
        f"github api {action} {owner}/{repo}",
        f"api_url: {result.api_url}",
    ]
    if error:
        payload["error"] = error
        payload["note"] = result.note or (
            "transport/robots failure means unknown; never proof "
            "that the repository is dead"
        )
    else:
        payload["data"] = result.view
        payload["note"] = result.note or (
            "GitHub API facts are hosting-account records, not "
            "official-identity proof; verify by fetching pages when "
            "needed"
        )
        full_text_parts.append(
            json.dumps(result.view, ensure_ascii=False, indent=1)
        )
    rendered = bounded_evidence_text(
        "\n".join(full_text_parts), int(ctx.limits["max_body_chars"]) * 4
    )
    ctx.register_evidence(
        obs_id=obs_id,
        requested_url=result.api_url,
        final_url=result.final_url,
        redirects=[],
        ok=(result.status == "ok"),
        links=[],
        full_text=rendered,
        exposed_text=json.dumps(payload, ensure_ascii=False),
        kind="github-api",
        extra_urls=result.evidence_urls,
    )
    data = payload.get("data")
    if action == "readme" and isinstance(data, dict):
        readme_text = data.get("readme_text")
        if isinstance(readme_text, str):
            ctx.expose_segment(obs_id, readme_text)
    return payload


def tool_read_evidence(ctx: Any, args: dict[str, Any]) -> dict[str, Any]:
    obs_id = args.get("observation_id")
    entry = ctx.evidence.get(obs_id) if isinstance(obs_id, str) else None
    if entry is None:
        known = sorted(ctx.evidence)[:20]
        return {
            "error": {
                "kind": "unknown-observation",
                "message": f"no observation {obs_id!r} in this run; "
                f"known ids (first 20): {known}",
            }
        }
    total = len(entry["full_text"])
    offset = args.get("offset", 0)
    links_offset = args.get("links_offset", 0)
    for name, value, bound in (
        ("offset", offset, total),
        ("links_offset", links_offset, len(entry["links"])),
    ):
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            return {
                "error": {
                    "kind": "argument-invalid",
                    "message": f"{name} must be a non-negative integer",
                }
            }
        if value > bound:
            return {
                "error": {
                    "kind": "argument-invalid",
                    "message": f"{name} {value} is beyond the end "
                    f"(bound {bound}); pass a smaller value",
                }
            }
    window = int(ctx.limits["max_body_chars"]) * 2
    body_text = entry["full_text"][offset : offset + window]
    next_offset = (
        offset + len(body_text) if offset + len(body_text) < total else None
    )
    link_window = int(ctx.limits["max_links"]) * 2
    links = entry["links"][links_offset : links_offset + link_window]
    next_links_offset = (
        links_offset + len(links)
        if links_offset + len(links) < len(entry["links"])
        else None
    )
    payload = {
        "observation_id": obs_id,
        "evidence_kind": entry.get("kind", "page-fetch"),
        "requested_url": entry["requested_url"],
        "final_url": entry["final_url"],
        "body_text": body_text,
        "body_text_window": {
            "offset": offset,
            "chars": len(body_text),
            "total_chars": total,
            "window_chars": window,
        },
        "next_offset": next_offset,
        "links": links,
        "links_window": {
            "offset": links_offset,
            "count": len(links),
            "total_links": len(entry["links"]),
        },
        "next_links_offset": next_links_offset,
        "record": ctx.record_for(obs_id),
    }
    ctx.expose_segment(obs_id, json.dumps(payload, ensure_ascii=False))
    ctx.expose_segment(obs_id, body_text)
    return payload
