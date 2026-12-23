"""Typed Debian archive metadata client: ``debian/changelog`` and
``debian/copyright`` for one source version over the transport
domain's public fetcher.

The trusted endpoint is the Debian archive metadata service
(``https://metadata.ftp-master.debian.org``). Every request rides the
full public-URL validation chain (SSRF / DNS pinning / per-hop robots /
byte and request caps) through :class:`gleam.core.transport.Fetcher`.
The host's ``robots.txt`` answers 404 (absent -> allowed), so no
robots exemption is added.

Documents are addressed by exact version:
``/changelogs/{component}/{pool_prefix}/{source}/{source}_{version}_{document}``
where ``pool_prefix`` is the first four characters for ``lib*`` source
names and the first character otherwise (Debian pool convention).
``metadata.ftp-master.debian.org`` has no version listing, so the
caller supplies the Debian version it means (for example the version
UDD's ``sources`` row shows). A 404 means unknown (version not in the
archive metadata tree), never that the package lacks a document.

Both documents keep the raw bytes for observation archival; the
deterministic, bounded digest projections live in
:mod:`gleam.core.sources.metadata_digest`.
"""

from __future__ import annotations

import re
import time
import urllib.parse
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from gleam.core import transport
from gleam.core.result import DiagnosticItem, UsageError
from gleam.core.sources.metadata_digest import (
    CHANGELOG_RECENT_STANZAS,
    CHANGELOG_STANZAS_CAP,
    COPYRIGHT_FIELD_CAP,
    COPYRIGHT_FILES_CAP,
    COPYRIGHT_HEAD_CAP,
    COPYRIGHT_LICENSE_CAP,
    DIGEST_CHAR_CAP,
    apply_digest_budget,
    changelog_digest,
    copyright_digest,
)

__all__ = [
    "CHANGELOG_RECENT_STANZAS",
    "CHANGELOG_STANZAS_CAP",
    "COPYRIGHT_FIELD_CAP",
    "COPYRIGHT_FILES_CAP",
    "COPYRIGHT_HEAD_CAP",
    "COPYRIGHT_LICENSE_CAP",
    "DEFAULT_METADATA_BASE",
    "DIGEST_CHAR_CAP",
    "METADATA_COMPONENTS",
    "METADATA_DOCUMENTS",
    "METADATA_FIXED_HEADERS",
    "METADATA_POLICY_VERSION",
    "MetadataArgError",
    "MetadataClient",
    "MetadataDocumentResult",
    "MetadataError",
    "MetadataPolicy",
    "MetadataResult",
    "WHERE",
    "build_metadata_url",
    "changelog_digest",
    "copyright_digest",
    "pool_prefix",
    "validate_component",
    "validate_metadata_base",
    "validate_source",
    "validate_version",
]

WHERE = "gleam.core.sources.metadata"
DEFAULT_METADATA_BASE = "https://metadata.ftp-master.debian.org"
METADATA_DOCUMENTS = ("changelog", "copyright")
METADATA_COMPONENTS = ("main", "contrib", "non-free", "non-free-firmware")
METADATA_POLICY_VERSION = "metadata-adapter"
METADATA_FIXED_HEADERS = {"Accept": "text/plain"}

_SOURCE_NAME = re.compile(r"[a-z0-9][a-z0-9+.\-]{0,63}\Z")
_VERSION = re.compile(r"[0-9][A-Za-z0-9.+~:\-]{0,199}\Z")


class MetadataError(Exception):
    """Internal fetch error with a stable ``kind`` label."""

    def __init__(self, kind: str, message: str):
        super().__init__(f"{kind}: {message}")
        self.kind = kind
        self.message = message


class MetadataArgError(UsageError, ValueError):
    """Deterministic caller mistake: bad source / version / component /
    document / base (exit 2 at the entry, ValueError for callers)."""

    exit_code = 2


@dataclass(frozen=True)
class MetadataPolicy:
    """Numeric bounds for one client (fixed defaults; no env key)."""

    max_requests: int = 6
    timeout_s: float = 20.0
    min_interval_s: float = 1.0
    max_bytes: int = 2_000_000


def validate_metadata_base(base_url: str) -> urllib.parse.SplitResult:
    """Validate the trusted metadata base (defense in depth)."""

    if not isinstance(base_url, str):
        raise MetadataArgError(
            f"metadata base must be a string, got {type(base_url).__name__}")
    parsed = urllib.parse.urlsplit(base_url.strip())
    if parsed.scheme.lower() not in ("http", "https"):
        raise MetadataArgError(
            f"metadata base scheme must be http(s): {base_url!r}")
    if parsed.username is not None or parsed.password is not None:
        raise MetadataArgError("metadata base must not contain credentials")
    if not parsed.hostname:
        raise MetadataArgError(f"metadata base has no host: {base_url!r}")
    try:
        port = parsed.port
    except ValueError as exc:
        raise MetadataArgError(f"metadata base port invalid: {exc}") from exc
    if port is not None and not (1 <= port <= 65535):
        raise MetadataArgError("metadata base port out of range")
    return parsed


def validate_source(source: Any) -> str:
    """Debian source package name (lowercase policy characters)."""

    if not isinstance(source, str) or not _SOURCE_NAME.fullmatch(source):
        raise MetadataArgError(
            f"invalid Debian source package name {source!r} "
            f"(lowercase policy characters, at most 64)")
    return source


def validate_version(version: Any) -> str:
    """Debian source version: leading digit, safe version characters."""

    if not isinstance(version, str) or not _VERSION.fullmatch(version):
        raise MetadataArgError(
            f"invalid Debian source version {version!r} "
            f"(leading digit, letters/digits/+.-~:, at most 200)")
    return version


def validate_component(component: Any) -> str:
    """Archive component selector."""

    if not isinstance(component, str) or component not in METADATA_COMPONENTS:
        raise MetadataArgError(
            f"component must be one of {list(METADATA_COMPONENTS)}; "
            f"got {component!r}")
    return component


def pool_prefix(source: str) -> str:
    """Debian pool prefix: ``lib*`` -> first four chars, else first
    character (``xonix`` -> ``x``, ``libx11`` -> ``libx``)."""

    validate_source(source)
    if source.startswith("lib") and len(source) >= 4:
        return source[:4]
    return source[:1]


def build_metadata_url(base: str, component: str, source: str,
                       version: str, document: str) -> str:
    """Build the exact document URL; every segment is validated first
    and percent-encoded with nothing safe."""

    validate_component(component)
    validate_source(source)
    validate_version(version)
    if document not in METADATA_DOCUMENTS:
        raise MetadataArgError(
            f"document must be one of {list(METADATA_DOCUMENTS)}; "
            f"got {document!r}")
    parsed = validate_metadata_base(base)
    root = urllib.parse.urlunsplit(
        (parsed.scheme.lower(), parsed.netloc, parsed.path.rstrip("/"),
         "", "")).rstrip("/")
    parts = (
        component,
        pool_prefix(source),
        source,
        f"{source}_{version}_{document}",
    )
    path = "/changelogs/" + "/".join(
        urllib.parse.quote(part, safe="") for part in parts)
    return root + path


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass(frozen=True)
class MetadataDocumentResult:
    """One document fetch outcome (raw bytes plus digest or error)."""

    document: str
    url: str
    status: str
    http_status: int | None = None
    final_url: str | None = None
    content_sha256: str = ""
    content_bytes: int = 0
    body: bytes = b""
    body_truncated: bool = False
    robots: dict[str, Any] | None = None
    digest: dict[str, Any] = field(default_factory=dict)
    error: DiagnosticItem | None = None

    def to_data(self) -> dict[str, Any]:
        """Stable CLI/document field set (raw body excluded)."""

        return {
            "status": self.status,
            "url": self.url,
            "final_url": self.final_url,
            "http_status": self.http_status,
            "content_sha256": self.content_sha256,
            "content_bytes": self.content_bytes,
            "body_truncated": self.body_truncated,
            "robots": self.robots,
            "digest": self.digest,
            "error": (
                {"kind": self.error.code, "message": self.error.message}
                if self.error is not None else None
            ),
        }


@dataclass(frozen=True)
class MetadataResult:
    """Typed adapter result for one metadata query (two documents).

    ``status``: ``ok`` (both ok), ``partial`` (one ok), ``failed``
    (none ok). Every failed document carries a DiagnosticItem in
    ``errors``."""

    status: str
    source: str
    version: str
    component: str
    base_url: str
    documents: tuple[MetadataDocumentResult, ...] = ()
    note: str = ""
    errors: list[DiagnosticItem] = field(default_factory=list)
    diagnostics: list[DiagnosticItem] = field(default_factory=list)
    warnings: list[DiagnosticItem] = field(default_factory=list)
    fetched_at: str = ""
    duration_s: float = 0.0

    def document(self, name: str) -> MetadataDocumentResult | None:
        for doc in self.documents:
            if doc.document == name:
                return doc
        return None

    def to_data(self) -> dict[str, Any]:
        """The ``metadata`` data field set: same keys for every status."""

        return {
            "action": "metadata",
            "source": self.source,
            "version": self.version,
            "component": self.component,
            "base_url": self.base_url,
            "documents": {
                doc.document: doc.to_data() for doc in self.documents
            },
            "note": self.note,
        }


class MetadataClient:
    """Read-only changelog/copyright client over the public fetcher."""

    def __init__(self, base: str = DEFAULT_METADATA_BASE,
                 policy: MetadataPolicy | None = None,
                 operator_exempt_hosts: frozenset[str] = frozenset(),
                 budget_check=None,
                 verbose=None):
        validate_metadata_base(base)
        self.base = base.strip().rstrip("/")
        self.policy = policy if policy is not None else MetadataPolicy()
        self.request_count = 0
        self._budget_check = budget_check
        self._fetcher = transport.Fetcher(
            {
                "timeout_s": float(self.policy.timeout_s),
                "min_interval_s": float(self.policy.min_interval_s),
                "max_bytes": int(self.policy.max_bytes),
                "max_requests": int(self.policy.max_requests) + 4,
                "reject_truncated": True,
            },
            exempt_hosts=frozenset(
                str(host).lower() for host in operator_exempt_hosts),
            verbose=verbose,
        )

    @property
    def fetcher_policy(self) -> dict[str, Any]:
        """The internal fetcher's effective policy (disclosure view)."""

        return dict(self._fetcher.policy)

    def _reserve(self, what: str) -> None:
        if self._budget_check is not None:
            self._budget_check(what)
        cap = int(self.policy.max_requests)
        if self.request_count >= cap:
            raise MetadataError(
                "budget-exhausted",
                f"request cap {cap} reached before {what}")
        self.request_count += 1

    def _error_item(self, code: str, message: str,
                    url: str) -> DiagnosticItem:
        return DiagnosticItem(code=code, message=message, where=WHERE,
                              details={"url": url})

    def _failed_document(self, document: str, url: str,
                         item: DiagnosticItem, **fields
                         ) -> MetadataDocumentResult:
        return MetadataDocumentResult(
            document=document, url=url, status="failed",
            error=item, **fields)

    def _fetch_document(self, document: str, source: str, version: str,
                        component: str) -> MetadataDocumentResult:
        url = build_metadata_url(self.base, component, source, version,
                                 document)
        try:
            self._reserve(document)
        except MetadataError as exc:
            return self._failed_document(
                document, url,
                self._error_item(exc.kind, exc.message, url),
                final_url=url)
        outcome = self._fetcher.fetch(
            url, headers=dict(METADATA_FIXED_HEADERS))
        common = {
            "http_status": outcome.status,
            "final_url": outcome.final_url or url,
            "content_sha256": outcome.content_sha256 or "",
            "content_bytes": outcome.content_bytes or 0,
            "body": outcome.body or b"",
            "body_truncated": outcome.body_truncated,
            "robots": outcome.robots,
        }
        if not outcome.ok:
            error = outcome.error or {"kind": "transport-error",
                                      "message": "?"}
            kind = error.get("kind", "unknown")
            code = ("document-too-large"
                    if kind == "response-too-large" else f"fetch-{kind}")
            item = self._error_item(
                code, str(error.get("message", "fetch failed")), url)
            item.details["fetch_error"] = error
            return self._failed_document(document, url, item, **common)
        status = outcome.status or 0
        if status != 200:
            code = ("http-404" if status == 404 else
                    "http-4xx" if 400 <= status < 500 else "http-error")
            message = (
                f"HTTP {status} from Debian metadata service; "
                + ("version not present in the archive metadata tree "
                   "(unknown)" if status == 404
                   else "failure means unknown"))
            return self._failed_document(
                document, url, self._error_item(code, message, url),
                **common)
        raw = common["body"].decode("utf-8", "replace")
        digest = (changelog_digest(raw) if document == "changelog"
                  else copyright_digest(raw))
        return MetadataDocumentResult(
            document=document, url=url, status="ok", digest=digest,
            **common)

    def query(self, source: str, version: str,
              component: str = "main") -> MetadataResult:
        """Fetch both documents for one source version. Usage mistakes
        raise :class:`MetadataArgError` before any network call."""

        validate_source(source)
        validate_version(version)
        validate_component(component)
        started = time.monotonic()
        fetched_at = _utc_now()
        documents = tuple(
            self._fetch_document(document, source, version, component)
            for document in METADATA_DOCUMENTS
        )
        errors = [doc.error for doc in documents
                  if doc.error is not None]
        ok_count = sum(1 for doc in documents if doc.status == "ok")
        status = ("ok" if ok_count == len(documents) else
                  "failed" if ok_count == 0 else "partial")
        changelog = next(
            (doc.digest for doc in documents
             if doc.document == "changelog" and doc.status == "ok"), None)
        copyright_ = next(
            (doc.digest for doc in documents
             if doc.document == "copyright" and doc.status == "ok"), None)
        if changelog is not None and copyright_ is not None:
            apply_digest_budget(changelog, copyright_)
        note = (
            "Debian archive metadata (changelog and copyright); digest "
            "fields are verbatim excerpts with explicit caps; full text "
            "lives in the observations; failures mean unknown, never "
            "proof of absence")
        return MetadataResult(
            status=status, source=source, version=version,
            component=component, base_url=self.base,
            documents=documents, note=note,
            errors=[item for item in errors if item is not None],
            fetched_at=fetched_at,
            duration_s=time.monotonic() - started)
