"""Tool narration line helpers for the investigate tool runtime."""

from __future__ import annotations

from typing import Any

from gleam.core.verbose import format_count, format_kb

from .prompts import count_phrase


def tool_arg(runtime: Any, name: str, args: dict[str, Any]) -> str:
    match name:
        case "fetch_url":
            url = args.get("url")
            return url if isinstance(url, str) else "?"
        case "search_web":
            query = args.get("query")
            return f"'{query}'" if isinstance(query, str) else "'?'"
        case "github":
            owner, repo = args.get("owner"), args.get("repo")
            if (
                isinstance(owner, str)
                and owner.strip()
                and isinstance(repo, str)
                and repo.strip()
            ):
                return f"repo={owner}/{repo}"
            action = args.get("action")
            return f"action={action}" if isinstance(action, str) else "?"
        case "fetch_bug":
            return f"bug={args.get('bug_id')}"
        case "fetch_udd":
            if args.get("action") == "list":
                return "action=list"
            datasets = args.get("datasets")
            if isinstance(datasets, list) and all(
                isinstance(d, str) for d in datasets
            ):
                return (
                    f"package={runtime.package} "
                    f"datasets={','.join(datasets)}"
                )
            return f"package={runtime.package} datasets=?"
        case "fetch_metadata":
            version = args.get("version")
            text = (
                f"version={version}"
                if isinstance(version, str) else "version=?"
            )
            component = args.get("component")
            if isinstance(component, str) and component:
                text += f" component={component}"
            return text
        case "repology":
            if args.get("action") == "project":
                return f"project={args.get('slug')}"
            if args.get("action") == "search":
                query = args.get("query")
                return (
                    f"search '{query}'"
                    if isinstance(query, str)
                    else "search '?'"
                )
            return "?"
        case "read_evidence":
            obs_id = args.get("observation_id")
            return (
                f"observation_id={obs_id}"
                if isinstance(obs_id, str)
                else "?"
            )
        case "inspect_report_state" | "validate_report_draft":
            return ""
        case _:
            return "?"


def tool_outcome(name: str, payload: dict[str, Any]) -> str:
    match name:
        case "fetch_url":
            return (
                f"{payload.get('status')}, "
                f"{format_kb(int(payload.get('content_bytes') or 0))}"
            )
        case "search_web":
            count = int(payload.get("result_count") or 0)
            return count_phrase(count, "result")
        case "github" | "repology":
            return f"{payload.get('status')}"
        case "fetch_bug":
            return count_phrase(
                int(payload.get("messages_count") or 0), "message"
            )
        case "fetch_udd":
            if payload.get("action") == "list":
                return count_phrase(
                    len(payload.get("catalog") or []), "dataset"
                )
            total = sum(
                int(entry.get("row_count") or 0)
                for entry in (payload.get("datasets_data") or {}).values()
            )
            return count_phrase(total, "row")
        case "fetch_metadata":
            documents = payload.get("documents") or {}
            return ",".join(
                str((documents.get(name) or {}).get("status") or "?")
                for name in ("changelog", "copyright")
            )
        case "read_evidence":
            window = payload.get("body_text_window") or {}
            return count_phrase(int(window.get("chars") or 0), "char")
        case "inspect_report_state":
            count = len(payload.get("uncovered_repositories") or [])
            return (
                f"{format_count(count)} uncovered "
                f"{'repository' if count == 1 else 'repositories'}"
            )
        case "validate_report_draft":
            if payload.get("accepted"):
                return "accepted"
            return count_phrase(
                len(payload.get("problems") or []), "problem"
            )
        case _:
            return "ok"
