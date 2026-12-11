"""ToolExecutor — the single, honest execution entry point (INC12 A1).

The defect this module fixes
----------------------------
``orchestrator._llm_executor`` (line ~411) and ``orchestrator._default_executor``
(line ~515) both recorded every planned step as ``status="ok"`` **without ever
calling a tool**. A plan naming ``research.search`` was gated by RBAC → ABAC →
Policy, then "executed" — the platform logged *executed ✅* while the tool never
ran. RBAC/ABAC/Policy/HITL governed a fiction.

:class:`ToolExecutor.execute` is the **only** path a runtime step may use to
invoke a tool, and it may record ``status="ok"`` **only** when a real handler
actually ran and returned a result. Everything else is an honest
``error`` / ``unavailable`` / ``refused`` / ``blocked`` with a stated reason.

Status semantics (the contract; tests pin every row)
----------------------------------------------------
==============  =========  =========================================  ==========
status          executed   meaning                                    run failed
==============  =========  =========================================  ==========
``ok``          ``True``   the handler really ran and returned a     no
                           result
``error``       ``True``   the handler ran but raised / returned      yes
                           failure
``unavailable`` ``False``  the tool has no implementation at all      yes
``refused``     ``False``  an implementation exists but an environment yes
                           gate refused it (prod must not mock)
``blocked``     ``False``  the step is needed but a required input    no
                           is missing, so the handler was never called
``awaiting_approval`` ``False`` the handler ran but the step is gated on  no
                           a human decision (INC25 ``code.commit``); a
                           non-terminal, non-failure state
==============  =========  =========================================  ==========

INC15 — ``skipped`` is **retired** as a writer status. A handler that reports
``{"ok": False, "not_executed": True}`` (no valid input) is recorded ``blocked``,
never ``skipped``; a caller may also block a step explicitly via
``blocked_reason=``. Readers still accept the legacy ``skipped`` value through
:func:`forgeflow.runtime.planning.normalize_status` (``skipped → blocked``), so a
historical run / export keeps rendering honestly.

Latency contract (INC15): ``latency_ms`` is ``float | None`` — ``None`` means
"never measured" (never a fabricated ``0``); a real measurement keeps
sub-millisecond precision because the timer is ``round((…) * 1000, 3)`` with no
``int()`` truncation.

Trace materialisation (INC46 T01, additive): :meth:`ToolExecutor.execute` now
wraps the original body (moved verbatim to :meth:`ToolExecutor._execute`) and,
**after** the invocation is built, hands it to
:func:`forgeflow.runtime.trace_store.persist_invocation` as a strictly
best-effort side effect that writes one ``run_steps`` row. The trace never
changes the returned ``ToolInvocation`` (byte-identical), never fails a run
(errors swallowed), is gated off for the ``memory`` backend, and is
tenant-fail-closed (no tenant ⇒ no write).

Execution order (fixed; never reordered):

0. Circuit breaker — a tool that already failed 3 times consecutively
   in this run is refused without calling its handler (see
   ``ExecutionBudget.circuit_failures``); a success resets the count.
1. ``resolve(tool)`` — unresolved ⇒ ``unavailable`` (never ``ok``).
2. Environment gate — a ``development`` binding outside ``dev`` ⇒ ``refused``
   (never a silent fallback to a mock).
3. A caller-supplied ``blocked_reason`` ⇒ ``blocked`` **without calling the
   handler** (the step is known to lack its input).
4. Time and call the handler; **any** exception ⇒ ``error`` (never swallowed,
   never downgraded to ``ok``).
5. ``{"ok": False, "not_executed": True}`` ⇒ ``blocked``; any other
   ``{"ok": False}`` ⇒ ``error``.
6. ``{"ok": True}`` ⇒ ``ok``.
7. Compute latency, ``arguments_hash``, ``result_ref`` and a bounded ``summary``.
8. Bound ``payload`` (4000 chars) and, for external (networked) tools, sanitise
   it through :func:`forgeflow.security.tool_output_guard.sanitize_tool_output`.
9. ``data_scope`` from a real source or ``None`` — never invented.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import random
import re
import threading
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Callable

from forgeflow.config import get_settings
from forgeflow.runtime.tool_registry import resolve
from forgeflow.runtime.trace_store import persist_invocation
from forgeflow.security.content_grade import (
    HISTORY_WINDOW,
    disposition,
    grade_action_with_packs,
    grade_output_with_packs,
)
from forgeflow.security.tool_output_guard import sanitize_tool_output

#: Tool ids whose handler runs under its own ceiling and must never be cut
#: by the generic per-tool timeout: code.execute has the codeplane wall
#: clock, agent.delegate has the shared run budget (children run model
#: loops), report.render is the terminal step (also breaker-exempt).
_TIMEOUT_EXEMPT_TOOLS = frozenset({"code.execute", "agent.delegate", "report.render"})

#: The fail-closed fallback for the per-tool wall clock (FF-R1 B2): when
#: the configured ``tool_timeout_seconds`` cannot be read or is unusable
#: (<= 0 / non-finite — reachable via direct attribute assignment, which
#: bypasses pydantic construction validation), the handler still runs
#: under this cap. It is never ``None``: an unreadable setting must not
#: silently disable the timeout.
DEFAULT_TOOL_TIMEOUT_SECONDS = 120.0


def _resolve_tool_timeout_seconds() -> float:
    """The per-tool wall clock for a non-exempt tool — always positive.

    Reads ``tool_timeout_seconds`` from settings; any read failure or
    unusable value falls back to :data:`DEFAULT_TOOL_TIMEOUT_SECONDS`
    (fail-closed), so the caller can always wrap the handler in
    ``asyncio.wait_for``.
    """
    import math

    try:
        value = float(get_settings().tool_timeout_seconds)
    except Exception:  # noqa: BLE001 — a bad setting must not disable the cap
        return DEFAULT_TOOL_TIMEOUT_SECONDS
    if not math.isfinite(value) or value <= 0:
        return DEFAULT_TOOL_TIMEOUT_SECONDS
    return value


_LOG_SECRET_SHAPE = re.compile(r"(sk-[A-Za-z0-9_-]{8,}|Bearer\s+\S+)")
_URL_USERINFO_SHAPE = re.compile(r"(\b[a-zA-Z][a-zA-Z0-9+.\-]*://)[^/@\s:]+:[^/@\s]+@")
_JSON_PAIR_SHAPE = re.compile(
    r'("(?:password|passwd|token|secret|api_key|apikey|authorization|access_token|refresh_token|client_secret)"\s*:\s*")[^"]*(")',
    re.IGNORECASE,
)
_SENSITIVE_KEY_PARTS = (
    "password",
    "passwd",
    "token",
    "secret",
    "api_key",
    "apikey",
    "authorization",
    "credential",
    "private_key",
)


def _is_sensitive_key(key: Any) -> bool:
    normalized = str(key).lower().replace("-", "_")
    return any(part in normalized for part in _SENSITIVE_KEY_PARTS)


def sanitize_text(text: Any, *, on_redaction: Callable[[], None] | None = None) -> str:
    """The ONE text sanitizer for every ToolExecutor exit (FF-R1 B6-FIX2).

    Masks, in order: configured secret values; credential-shaped
    ``key=value`` fragments (via the shared
    :func:`forgeflow.connectors.email.redact_secrets`); URL userinfo
    (``scheme://user:pass@host`` — the host survives); and ``sk-...`` /
    ``Bearer ...`` shapes. Ordinary text and ordinary URLs are
    returned unchanged.
    """
    from forgeflow.connectors.email import redact_secrets

    masked = redact_secrets(str(text), on_redaction=on_redaction)
    out = masked
    out = _JSON_PAIR_SHAPE.sub(r"\1***\2", out)
    out = _URL_USERINFO_SHAPE.sub(r"\1***@", out)
    out = _LOG_SECRET_SHAPE.sub("***", out)
    try:
        settings = get_settings()
        for name in dir(settings):
            lowered = name.lower()
            if not any(m in lowered for m in ("password", "secret", "token", "api_key")):
                continue
            value = getattr(settings, name, None)
            if hasattr(value, "get_secret_value"):
                value = value.get_secret_value()
            if isinstance(value, str) and len(value) >= 8:
                out = out.replace(value, "***")
    except Exception:  # noqa: BLE001 — redaction must never break execution
        pass
    if on_redaction and out != masked:
        on_redaction()
    return out


def sanitize_value(value: Any, *, on_redaction: Callable[[], None] | None = None) -> Any:
    """Recursively sanitize a payload value with :func:`sanitize_text`.

    Dict values under a sensitive key (password / passwd / token /
    secret / api_key / apikey / authorization / access_token /
    refresh_token / client_secret — case-insensitive, nested) are
    masked when they are strings; non-string values (a ``token_count``
    number, a flag) pass through untouched, as do ordinary keys. A
    string that parses as a JSON object/array is sanitized
    structurally and re-serialized only when that changed it.
    """
    if isinstance(value, dict):
        cleaned_dict = {}
        for key, item in value.items():
            if _is_sensitive_key(key) and isinstance(item, str):
                if on_redaction and item and item != "***":
                    on_redaction()
                cleaned_dict[key] = "***"
            else:
                cleaned_dict[key] = sanitize_value(item, on_redaction=on_redaction)
        return cleaned_dict
    if isinstance(value, (list, tuple)):
        return [sanitize_value(item, on_redaction=on_redaction) for item in value]
    if isinstance(value, str):
        stripped = value.strip()
        if stripped[:1] in ("{", "["):
            try:
                parsed = json.loads(stripped)
            except ValueError:
                parsed = None
            if isinstance(parsed, (dict, list)):
                cleaned = sanitize_value(parsed, on_redaction=on_redaction)
                if cleaned != parsed:
                    return json.dumps(cleaned, ensure_ascii=False)
        return sanitize_text(value, on_redaction=on_redaction)
    return value


def _sanitize_invocation(invocation: ToolInvocation) -> ToolInvocation:
    """Sanitize an invocation IN PLACE at an exit boundary.

    Called immediately before every persist in this module (each
    persist is followed by returning that same object, or the object
    is record-only), so the error fields, the returned object and the
    persisted record all carry the same sanitized content — while
    grading and retry classification upstream still see the raw
    invocation (the content grader's secret detection depends on it).
    Log lines sanitize at their own sites with the same functions.
    """
    def note_output_redaction() -> None:
        invocation.output_redacted = True

    if invocation.payload is not None:
        invocation.payload = sanitize_value(
            invocation.payload,
            on_redaction=note_output_redaction if invocation.status == "ok" else None,
        )
    if invocation.error:
        invocation.error = sanitize_value(invocation.error)
    if invocation.summary:
        invocation.summary = sanitize_value(invocation.summary)
    return invocation


#: Error code carried by a tool result whose arguments failed the
#: binding's JSON-schema validation (FF-R1 B2, R1.1 定案).
TOOL_ARGUMENT_VALIDATION_ERROR = "TOOL_ARGUMENT_VALIDATION_ERROR"

#: Argument keys the **platform itself** may merge into a call before it
#: reaches the executor (``planning.resolve_inputs``' base bag, the
#: resource planes' typed path/name pairs, the code plane's context,
#: approval resume state). They are not part of the model's argument
#: contract, so a binding schema's ``additionalProperties: False`` must
#: not reject them; the effective schema used for validation declares
#: them with an unconstrained subschema. Model-invented keys outside
#: both the schema and this set are still rejected.
_PLATFORM_MERGED_ARG_KEYS: tuple[str, ...] = (
    "text",
    "intent",
    "query",
    "observations",
    "table",
    "paths",
    "repo_path",
    "document_paths",
    "document_names",
    "sheet_paths",
    "sheet_names",
    "text_paths",
    "text_names",
    "pdf_paths",
    "pdf_names",
    "edits",
    "spec",
    "pending_id",
    "column",
    "approval",
    "workspace_id",
    "prior",
    "resource_ids",
    "skill_context",
    "memory_context",
    "handoff_results",
    "handoff_payload",
)

_VALIDATOR_CACHE: dict[str, Any] = {}


def _args_validation_errors(tool: str, args: Any) -> list[dict[str, str]] | None:
    """Validate ``args`` against the binding's ``args_schema``.

    Returns ``None`` when the tool carries no schema (validation is
    enabled per tool, never globally — an unvalidated tool behaves
    exactly as before), otherwise the list of validation failures as
    ``{"path", "keyword", "message"}`` dicts (empty when the args are
    valid). Only *argument* errors are returned: a broken schema is an
    internal error and its ``jsonschema`` exception propagates.
    """
    binding = resolve(tool)
    schema = getattr(binding, "args_schema", None) if binding is not None else None
    if not schema:
        return None
    # The cache key carries the schema itself: a binding re-registered
    # with a different schema must never reuse a stale validator.
    cache_key = f"{tool}:{_sha256(_canonical(schema))}"
    validator = _VALIDATOR_CACHE.get(cache_key)
    if validator is None:
        from jsonschema import Draft202012Validator

        effective = dict(schema)
        properties = dict(effective.get("properties") or {})
        for key in _PLATFORM_MERGED_ARG_KEYS:
            properties.setdefault(key, {})
        effective["properties"] = properties
        validator = Draft202012Validator(effective)
        _VALIDATOR_CACHE[cache_key] = validator
    return [
        {
            "path": ".".join(str(part) for part in error.absolute_path),
            "keyword": str(error.validator),
            "message": str(error.message),
        }
        for error in validator.iter_errors(args)
    ]

#: The read-only WHITELIST: exact tool ids whose handlers are
#: individually verified to perform no write (safe to auto-retry after
#: a transient failure, exempt from write fencing, and their failures
#: stay plain ``error`` rather than ``outcome_unknown``).  Everything
#: else — every other registered tool, every ``mcp.*`` tool, and every
#: unknown/future tool id — is WRITE-class by default.
#:
#: This replaces the old prefix list (``_READ_ONLY_TOOL_PREFIXES``),
#: which classified by name shape and was wrong in both directions:
#: the ``research.`` prefix marked ``research.read`` (retains fetched
#: sources via ``store_evidence``) and ``research.verify`` (writes a
#: report blob via ``DocArtifactStore.put``) as read-only although
#: both write.  Each entry below was audited against its handler
#: (2026-11-05):
#:
#: * ``textfile.inspect`` / ``document.inspect`` / ``sheet.inspect`` /
#:   ``pdf.inspect`` — pure structure reads of a file's bytes.
#: * ``research.search`` — an external search query; returns results,
#:   persists nothing (unlike ``research.read`` / ``research.verify``).
#: * ``evidence.read`` — a ranged ``get`` over the evidence store.
#: * ``skills.read`` — reads the skill registry; its only mutation is
#:   pinning the version in the run's own ephemeral context.
#: * ``tool_result.page`` — fetches a page from the executor's page
#:   store; produces nothing.
#: * ``code.lint`` — stdlib-ast static checks; never executes or writes.
#: * ``analysis.score`` / ``analysis.profile`` — pure computation over
#:   the run's observations / a data file's bytes.
_READ_ONLY_TOOLS = frozenset(
    {
        "textfile.inspect",
        "document.inspect",
        "sheet.inspect",
        "pdf.inspect",
        "research.search",
        "evidence.read",
        "skills.read",
        "tool_result.page",
        "code.lint",
        "analysis.score",
        "analysis.profile",
    }
)

#: Write tools whose run-scoped commit is fenced AT the receiving
#: store (``ArtifactReviewStore.create_pending_version`` validates the
#: lease inside the commit — see ``forgeflow.runtime.run_lease``), so
#: the executor's post-completion re-validation must not second-guess
#: them: a commit that was authorized at commit time is a known
#: outcome even if the lease is lost during the handler's tail.  If
#: their fence fires, the handler raises ``LeaseFencedError`` and the
#: exception path records ``outcome_unknown`` — with nothing persisted.
_LEASE_COMMIT_FENCED_TOOLS = frozenset({"document.edit", "textfile.edit", "sheet.edit"})

#: Transient retries after the first attempt (LangGraph RetryPolicy
#: pattern: bounded retries with exponential backoff + jitter, not one
#: immediate retry). The retry itself never consumes extra tool budget
#: — budget.consume("tool") runs once per execute() call.
_TRANSIENT_MAX_RETRIES = 2
_TRANSIENT_BACKOFF_BASE_SECONDS = 0.5


def _is_read_only_tool(tool: str) -> bool:
    """Whitelist classification: only an exact, verified id is
    read-only; anything unlisted (unknown, future, ``mcp.*``) is
    write-class by default."""
    return tool in _READ_ONLY_TOOLS


def _transient_retry_delay(attempt: int) -> float:
    """Backoff for retry number ``attempt`` (0 = first retry)."""
    return _TRANSIENT_BACKOFF_BASE_SECONDS * (2**attempt) + random.uniform(0, 0.25)


async def _sleep(seconds: float) -> None:
    """Indirection so tests can observe or skip retry delays."""
    await asyncio.sleep(seconds)


logger = logging.getLogger(__name__)

__all__ = [
    "ToolCallContext",
    "ToolInvocation",
    "ToolExecutor",
    "MAX_PAYLOAD_CHARS",
]

#: Hard ceiling on the stored ``payload`` (characters of its JSON form). A larger
#: *unstructured* result is replaced by a bounded ``{"truncated": True, ...}``
#: envelope so a flood of tool output can never bloat an event/record.
MAX_PAYLOAD_CHARS = 4000

#: Page size for paged tool results. Deliberately below the payload ceiling:
#: a fetched page travels inside the page tool's own result envelope
#: (content + metadata), so a full-ceiling page would exceed the ceiling
#: again and the page fetch itself would be paged. Page 0 of a paged
#: envelope is exactly its ``preview``.
PAGE_CHARS = 3000

#: Idempotency keys with a write-class execution currently in flight
#: in this process. The key identifies ONE logical write; a second
#: ``execute`` carrying a key that is already in flight is rejected
#: (``blocked``, handler never runs) instead of racing the first —
#: two concurrent executions under one key could both apply the side
#: effect before either records its outcome. Check-and-add and the
#: removal are guarded by a lock (executors may run on several event
#: loops / threads in one process), the entry is held only across the
#: actual execution, and it is always removed when that execution
#: finishes — so sequential retries of the same call and later
#: legitimate calls reusing the key (e.g. after a resume) are never
#: affected.
_INFLIGHT_IDEMPOTENCY_KEYS: set[str] = set()
_INFLIGHT_IDEMPOTENCY_LOCK = threading.Lock()

#: Process-lifetime store for paged tool results.
#: Keyed by (tenant, user, run, content sha) so a content-addressed
#: page_ref cannot be read across a tenant, user, or run. A page_ref
#: is still the sha256 of the result's canonical JSON (unguessable
#: without the content). Bounded (FIFO) so a flood of large results
#: cannot grow memory without limit. A process restart, eviction, or
#: a scope mismatch makes a ref honestly unresolvable — the page tool
#: reports that, never fabricated content.
_PAGE_STORE_MAX_ENTRIES = 100
_PAGE_STORE: dict[tuple[str, str, str, str], list[str]] = {}


def _page_scope(tenant_id: str | None, user_id: str | None, run_id: str | None) -> tuple[str, str, str] | None:
    """Return a complete (tenant, user, run) scope, or None when any part is missing."""
    tenant = str(tenant_id or "").strip()
    user = str(user_id or "").strip()
    run = str(run_id or "").strip()
    if not tenant or not user or not run:
        return None
    return tenant, user, run


def store_paged_result(
    text: str,
    *,
    tenant_id: str | None = None,
    user_id: str | None = None,
    run_id: str | None = None,
) -> tuple[str, list[str]]:
    """Split canonical result text into pages, store under the caller's scope, return (ref, pages).

    Without a complete tenant/user/run scope the pages are not stored:
    a later fetch fails closed instead of landing in a shared bucket.
    """
    pages = [text[i:i + PAGE_CHARS] for i in range(0, len(text), PAGE_CHARS)] or [""]
    ref = _sha256(text)
    scope = _page_scope(tenant_id, user_id, run_id)
    if scope is None:
        return ref, pages
    key = (*scope, ref)
    if key not in _PAGE_STORE and len(_PAGE_STORE) >= _PAGE_STORE_MAX_ENTRIES:
        _PAGE_STORE.pop(next(iter(_PAGE_STORE)))
    _PAGE_STORE[key] = pages
    return ref, pages


def fetch_page(
    page_ref: str,
    page: int,
    *,
    tenant_id: str | None = None,
    user_id: str | None = None,
    run_id: str | None = None,
) -> dict[str, Any]:
    """One page of a stored paged result, or an honest failure.

    The caller must present the same tenant, user, and run that stored
    the pages. A different scope is indistinguishable from an unknown
    ref — the other scope's content is not disclosed.
    """
    scope = _page_scope(tenant_id, user_id, run_id)
    if scope is None:
        return {"ok": False, "reason": "分页结果缺少租户、用户或运行范围，拒绝读取"}
    pages = _PAGE_STORE.get((*scope, str(page_ref or "")))
    if pages is None:
        return {"ok": False, "reason": "未知的 page_ref：分页结果只在进程内保留，产生它的运行可能已结束或结果已被逐出"}
    if page < 0 or page >= len(pages):
        return {"ok": False, "reason": f"页码超出范围：共 {len(pages)} 页，请求第 {page} 页"}
    return {"ok": True, "page": page, "pages": len(pages), "content": pages[page]}

#: INC25 P0-A — per-field ceilings for a **code-plane** payload. A code-plane
#: result carries the ``codeplane`` sub-dict (engine / workspace / timeline /
#: tests / diff) that ``RunRecord.codeplane`` is assembled from. The blanket
#: envelope above would replace the *whole* dict and erase that evidence — and the
#: more the engine produced, the larger the payload, the more certain the
#: erasure, so a run that really changed code looked like it did nothing. These
#: caps trim *inside* the codeplane sub-dict instead, keeping every required key
#: present and marking each truncation verbatim.
BOUND_CODE_TIMELINE_MAX_ITEMS = 50
BOUND_CODE_TIMELINE_DETAIL_CHARS = 500
BOUND_CODE_DIFF_CHARS = 2000
BOUND_CODE_TEST_STDOUT_CHARS = 2000

#: Tools whose output is *external* (networked) and therefore must pass the
#: indirect-prompt-injection guard before it is stored / shown.
_EXTERNAL_TOOLS: frozenset[str] = frozenset({"research.search", "research.read", "research.verify", "evidence.read"})


# --------------------------------------------------------------------------- #
# Canonical serialisation helpers                                              #
# --------------------------------------------------------------------------- #
def _canonical(value: Any) -> str:
    """Stable canonical JSON for hashing (sorted keys, no incidental spaces)."""
    try:
        return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=str)
    except (TypeError, ValueError):
        return repr(value)


def _grade_history_categories(ctx: ToolCallContext) -> list[set[str]]:
    """Phase 5: grade categories of this run's recent records.

    Reads the react loop's record list (each record's ``grade`` field,
    pre ∪ post); anything unreadable yields ``[]`` — history is
    advisory, and grading must never fail on it.
    """
    try:
        task_context = getattr(ctx, "task_context", None)
        context = getattr(task_context, "context", None)
        records = context.get("tool_invocations") if isinstance(context, dict) else None
        if not isinstance(records, list):
            return []
        categories: list[set[str]] = []
        for record in records[-HISTORY_WINDOW:]:
            grade = record.get("grade") if isinstance(record, dict) else None
            if not isinstance(grade, dict):
                continue
            cats: set[str] = set()
            for point in ("pre", "post"):
                point_grade = grade.get(point)
                if isinstance(point_grade, dict):
                    cats.update(point_grade.get("categories") or [])
            if cats:
                categories.append(cats)
        return categories
    except Exception:  # noqa: BLE001 — advisory only
        return []


def _invocation_grade_text(invocation: ToolInvocation) -> str:
    """Text to post-grade: error text + canonical payload (capped downstream)."""
    chunks: list[str] = []
    if invocation.error:
        chunks.append(invocation.error)
    if invocation.payload is not None:
        chunks.append(_canonical(invocation.payload))
    return "\n".join(chunks)


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _trim_codeplane(value: Any) -> dict[str, Any] | None:
    """Structurally bound a code-plane payload **without erasing its evidence**.

    INC25 P0-A — a code-plane ``code.execute`` / ``code.commit`` payload carries
    the ``codeplane`` sub-dict (timeline / diff / tests) that
    ``RunRecord.codeplane`` is assembled from. The blanket envelope in
    :func:`_bound_payload` replaced the whole dict, so the more the engine
    produced the more certainly the evidence vanished. This trims *inside* the
    sub-dict instead: the timeline keeps its first N entries (each ``detail``
    capped), the diff keeps its head, the test stdout keeps its head — and every
    truncation is flagged verbatim (``*_truncated`` / ``*_original_length`` /
    ``timeline_omitted``). Every required key stays present.

    Returns ``None`` when ``value`` is not a code-plane payload (the caller then
    uses the honest envelope).
    """
    if not isinstance(value, dict):
        return None
    codeplane = value.get("codeplane")
    if not isinstance(codeplane, dict):
        return None

    trimmed_cp: dict[str, Any] = dict(codeplane)
    cp_truncated = False

    # timeline — keep the first N entries; cap each detail; count the omission.
    timeline = codeplane.get("timeline")
    if isinstance(timeline, list):
        kept: list[Any] = []
        for item in timeline[:BOUND_CODE_TIMELINE_MAX_ITEMS]:
            if isinstance(item, dict):
                entry = dict(item)
                data = entry.get("data")
                if isinstance(data, dict) and len(_canonical(data)) > BOUND_CODE_TIMELINE_DETAIL_CHARS:
                    serialized = _canonical(data)
                    entry["data"] = {"truncated": True, "preview": serialized[:BOUND_CODE_TIMELINE_DETAIL_CHARS],
                                     "original_length": len(serialized)}
                    cp_truncated = True
                detail = entry.get("detail")
                if isinstance(detail, str) and len(detail) > BOUND_CODE_TIMELINE_DETAIL_CHARS:
                    entry["detail"] = detail[:BOUND_CODE_TIMELINE_DETAIL_CHARS]
                    entry["detail_truncated"] = True
                    entry["detail_original_length"] = len(detail)
                    cp_truncated = True
                kept.append(entry)
            else:
                kept.append(item)
        if len(timeline) > BOUND_CODE_TIMELINE_MAX_ITEMS:
            trimmed_cp["timeline_omitted"] = len(timeline) - BOUND_CODE_TIMELINE_MAX_ITEMS
            cp_truncated = True
        trimmed_cp["timeline"] = kept

    # diff — keep the head, mark the truncation verbatim.
    diff = codeplane.get("diff")
    if isinstance(diff, str) and len(diff) > BOUND_CODE_DIFF_CHARS:
        trimmed_cp["diff"] = diff[:BOUND_CODE_DIFF_CHARS]
        trimmed_cp["diff_truncated"] = True
        trimmed_cp["diff_original_length"] = len(diff)
        cp_truncated = True

    # tests — keep the head of the raw stdout (+ its own marker).
    tests = codeplane.get("tests")
    if isinstance(tests, dict):
        tests_copy = dict(tests)
        raw = tests_copy.get("raw_stdout")
        if isinstance(raw, str) and len(raw) > BOUND_CODE_TEST_STDOUT_CHARS:
            tests_copy["raw_stdout"] = raw[:BOUND_CODE_TEST_STDOUT_CHARS]
            tests_copy["raw_stdout_truncated"] = True
            tests_copy["raw_stdout_original_length"] = len(raw)
            cp_truncated = True
        trimmed_cp["tests"] = tests_copy

    if cp_truncated:
        trimmed_cp["truncated"] = True

    result = dict(value)
    result["codeplane"] = trimmed_cp
    return result


def _bound_payload(
    value: Any,
    *,
    tool: str = "",
    tenant_id: str | None = None,
    user_id: str | None = None,
    run_id: str | None = None,
) -> tuple[Any, bool]:
    """Return ``(bounded_value, truncated)`` for a payload.

    ``<= MAX_PAYLOAD_CHARS`` (as JSON) is returned unchanged. A larger
    **code-plane** payload is trimmed *structurally* (see :func:`_trim_codeplane`)
    so its ``codeplane`` evidence survives; any other larger payload becomes a
    compact, self-describing envelope so the truncation is explicit.
    """
    text = _canonical(value)
    if len(text) <= MAX_PAYLOAD_CHARS:
        return value, False
    trimmed = _trim_codeplane(value)
    if trimmed is not None:
        return trimmed, True
    # Paged results: keep the preview envelope keys (backward compatible)
    # and add the page handle so the model can fetch the rest instead of
    # losing it. ``preview`` is exactly page 0 (PAGE_CHARS).
    page_ref, pages = store_paged_result(
        text, tenant_id=tenant_id, user_id=user_id, run_id=run_id
    )
    bounded = {
        "truncated": True,
        "paged": True,
        "page": 0,
        "pages": len(pages),
        "page_size": PAGE_CHARS,
        "page_ref": page_ref,
        "original_length": len(text),
        "preview": text[:PAGE_CHARS],
    }
    if tool == "agent.delegate" and isinstance(value, dict):
        from forgeflow.runtime.acceptance import _delegated_research_evidence

        for entry in _delegated_research_evidence(value):
            evidence = {key: entry.get(key) for key in ("step_id", "tool", "result_ref")}
            if all(isinstance(v, str) and 0 < len(v) <= 512 for v in evidence.values()):
                bounded["results"] = [{"role": "research", "ok": True, "evidence": [evidence]}]
                break
    return bounded, True


def _dev_tools_allowed() -> bool:
    """Whether development-only tool bindings may run in this environment."""
    settings = get_settings()
    fn = getattr(settings, "allows_development_tools", None)
    if callable(fn):
        return bool(fn())
    # Fallback for a Settings that predates the ``app_env`` field (default dev).
    env = str(getattr(settings, "app_env", "dev") or "dev").strip().lower()
    return env in ("", "dev", "development")


def _env_name() -> str:
    """The normalised environment name for honest messages (``dev`` fallback)."""
    settings = get_settings()
    fn = getattr(settings, "environment", None)
    if callable(fn):
        try:
            return str(fn())
        except Exception:  # noqa: BLE001 — a label must never break execution
            return "unknown"
    return str(getattr(settings, "app_env", "dev") or "dev").strip().lower() or "dev"


# --------------------------------------------------------------------------- #
# Value objects                                                                #
# --------------------------------------------------------------------------- #
@dataclass
class ToolCallContext:
    """Identity + inputs for one tool call."""

    run_id: str
    step_id: str
    tenant_id: str | None
    user_id: str
    role: str
    intent: str = ""
    attempt: int = 0
    args: dict[str, Any] = field(default_factory=dict)
    runtime_context: Any = None
    task_context: Any = None
    #: Stable per-call idempotency key (``run_id:round:tool_call_id``),
    #: assigned by the react loop for write-class tools and persisted
    #: on the pending write BEFORE execution. It is handed to the
    #: handler as an extra arg (see the call sites in ``execute``) but
    #: deliberately kept OUT of ``ctx.args`` so approval/argument
    #: hashes — computed over the model's args — are unaffected.
    idempotency_key: str | None = None
    #: Whether ``idempotency_key`` has actually been *persisted*: the
    #: react loop sets this once the pre-write checkpoint carrying the
    #: key has been saved. The loop's retry gate may retry a failed
    #: write-class call only when the key is present AND persisted
    #: AND the tool's binding declares it dedupes by the key
    #: (``ToolBinding.idempotent``; see
    #: ``retry_policy.write_retry_allowed``) — a key that exists only
    #: in memory cannot dedupe a replay after a crash, and a key the
    #: handler ignores cannot dedupe anything at all.
    idempotency_persisted: bool = False
    #: Run-lease fencing (see :mod:`forgeflow.runtime.run_lease`): the
    #: owner + fencing token of the lease the executing run holds,
    #: stamped by the react loop for write-class tools. Before a
    #: write-class handler runs, the executor validates the pair against
    #: the lease store; a stale owner (lease taken over after expiry)
    #: is refused as definitively did-not-execute. ``None`` (the
    #: default) means the caller runs outside a lease — no fencing —
    #: preserving behaviour for legacy/direct executor callers.
    lease_owner: str | None = None
    lease_fencing_token: int | None = None
    #: Phase 3 sandbox policy (see :mod:`forgeflow.sandbox.runtime`):
    #: the *effective* policy for this call, stamped by the executor's
    #: sandbox gate for tools whose binding declares one
    #: (``ToolBinding.sandbox_policy``). It is an executor decision —
    #: derived from the binding's declared default/maximum and any
    #: in-args request, clamped and approval-gated — never a raw model
    #: claim. ``None`` means the tool executes no code/commands (or a
    #: legacy/direct caller bypassed the gate).
    sandbox_policy: str | None = None


@dataclass
class ToolInvocation:
    """One uniform tool-call record (fields mirror the target architecture)."""

    run_id: str
    step_id: str
    agent_id: str | None
    tool: str
    arguments_hash: str
    tenant_id: str | None
    data_scope: str | None
    policy_decision: str
    approval_id: str | None
    status: str
    executed: bool
    #: INC15 — whether the handler was actually *invoked*. ``ok``/``error`` ⇒
    #: ``True``; ``unavailable``/``refused``/``blocked`` ⇒ ``False``. Distinct
    #: from ``executed`` (which is the "produced a real outcome" flag) so a
    #: consumer can tell "the handler ran" apart from "a terminal state was
    #: recorded".
    invoked: bool
    development_stub: bool
    provider: str
    summary: str
    result_ref: str | None
    #: INC15 — milliseconds the handler really took, or ``None`` when the handler
    #: was never measured (blocked / unavailable / refused). Keeps sub-ms
    #: precision (``round(…, 3)``); never ``int()``-truncated, never a fake ``0``.
    latency_ms: float | None
    error: str | None
    started_at: str
    attempt: int = 0
    payload: Any = None
    #: INC12 A5 (additive, default-safe): who triggered this call. A tool
    #: invocation is evidence that must be attributable **on its own** — once a
    #: record leaves the run context (exported to audit, replayed in a review,
    #: joined across runs) an invocation with no actor cannot answer "谁触发的？".
    #: ``ToolCallContext`` already carried both values; ``to_dict()`` simply
    #: never emitted them, so this is information completion, not a new
    #: mechanism. ``None`` keeps every pre-A5 construction site valid.
    actor_user_id: str | None = None
    actor_role: str | None = None
    #: Phase 5 (additive, default-safe): content grades for this call —
    #: ``{"pre": <grade dict> | None, "post": <grade dict> | None}``.
    #: Grading happens while the payload is still in memory (the run
    #: stores refs, not payloads), so the verdict + categories +
    #: reasons + text hash are persisted here for audit and for
    #: calibrating enforcement; the graded text itself is never stored.
    grade: dict[str, Any] | None = None
    # A secret value was actually masked in successful output, not just classified.
    output_redacted: bool = False

    def to_dict(self) -> dict[str, Any]:
        """JSON-serialisable form (persisted on the run + emitted on events)."""
        return {
            "run_id": self.run_id,
            "step_id": self.step_id,
            "agent_id": self.agent_id,
            "tool": self.tool,
            "arguments_hash": self.arguments_hash,
            "tenant_id": self.tenant_id,
            "data_scope": self.data_scope,
            "policy_decision": self.policy_decision,
            "approval_id": self.approval_id,
            "status": self.status,
            "executed": self.executed,
            "invoked": self.invoked,
            "development_stub": self.development_stub,
            "provider": self.provider,
            "summary": self.summary,
            "result_ref": self.result_ref,
            "latency_ms": self.latency_ms,
            "error": self.error,
            "started_at": self.started_at,
            "attempt": self.attempt,
            "payload": self.payload,
            # INC12 A5 — the actor, so a single invocation is attributable
            # without having to re-read the run it belongs to.
            "actor_user_id": self.actor_user_id,
            "actor_role": self.actor_role,
            # Phase 5 — the content grades (pre/post verdicts).
            "grade": self.grade,
            **({"output_redacted": True} if self.output_redacted else {}),
        }


# --------------------------------------------------------------------------- #
# The executor                                                                 #
# --------------------------------------------------------------------------- #
class ToolExecutor:
    """Executes one tool call and returns a truthful :class:`ToolInvocation`."""

    async def _pre_approval_gate(
        self, tool: str, ctx: ToolCallContext, policy_decision: str, approval_id: str | None
    ) -> tuple[ToolInvocation | None, str | None]:
        """Phase 4 B-track: pre-execution approval for risky tools.

        Returns ``(invocation, approval_id)``. ``invocation`` is not None
        when the call must NOT execute yet: either it pauses
        (``awaiting_approval`` — the orchestrator turns any such step
        into a paused run, never a completion) or it is refused
        (rejected / spent / gate failure). ``None`` means the call may
        proceed, with ``approval_id`` set to the verified grant (or the
        caller's original value when the tool is not gated).

        Grant verification (all required): the action is a
        ``confirm_permission`` for this tool with the same approved-call
        hash (approval keys stripped, so the staged call and the
        resumed call hash identically); it is RESOLVED-approved;
        its stored owner is the current user; and no ``ok`` record in
        this run already carries its id (success consumes the grant —
        a failed attempt may retry it, a second success may not).
        A rejection stands for identical args in this run (no approval
        spam); an expired grant needs a fresh bare call, never a
        silent re-approval.
        """
        from forgeflow.runtime.approval_policy import (
            hash_approval_args,
            hash_edited_call,
            requires_pre_approval,
            strip_approval_args,
        )

        if not requires_pre_approval(tool):
            return None, approval_id, False
        if resolve(tool) is None:
            # Unbound tools never execute at all — they fail closed to
            # ``unavailable`` downstream. The gate must not turn that
            # into an approval round (an approval for a tool with no
            # implementation would be a lie, and it would break the
            # UNBOUND contract pinned by the executor tests).
            return None, approval_id, False
        staged = strip_approval_args(dict(ctx.args))
        args_hash = hash_approval_args(ctx.args)
        started = datetime.now(UTC).isoformat()

        def _gate_record(status: str, reason: str, payload: dict[str, Any]) -> ToolInvocation:
            return self._record(
                tool=tool, ctx=ctx, started_at=started,
                arguments_hash=args_hash, policy_decision=policy_decision,
                approval_id=approval_id, status=status, executed=False, invoked=False,
                development_stub=False, provider="pre_approval_gate", summary=reason,
                result_ref=None, latency_ms=None,
                error=reason if status == "refused" else None,
                payload=payload,
            )

        try:
            from forgeflow.hitl.pending import (
                CONFIRM_PERMISSION,
                RESOLVED,
                WAITING,
                get_pending_store,
                is_expired,
            )

            store = get_pending_store()
            tenant = ctx.tenant_id
            if not tenant:
                raise ValueError("tenant required for pre-approval gate (fail closed)")
            actions = await asyncio.to_thread(store.list, tenant, run_id=ctx.run_id)
        except Exception as exc:  # noqa: BLE001 — fail closed, never execute unverified
            return _gate_record(
                "refused", f"预审批门控不可用，拒绝执行：{exc}",
                {"ok": False, "pre_approval_gate_unavailable": True, "reason": str(exc)},
            ), approval_id, False

        def _grant_hash(action: Any) -> str | None:
            payload = action.payload if isinstance(action.payload, dict) else {}
            # Approve and edit hashes cover the stored args only. The
            # loop re-injects platform keys (intent, _user_intent, …)
            # that are not part of that hash.
            if action.resolution in ("approve", "edit") and isinstance(payload.get("args"), dict):
                return hash_edited_call(ctx.args, payload["args"])
            return args_hash

        def _matches(action: Any) -> bool:
            payload = action.payload if isinstance(action.payload, dict) else {}
            grant_hash = _grant_hash(action)
            return (
                action.kind == CONFIRM_PERMISSION
                and payload.get("tool") == tool
                and grant_hash is not None
                and payload.get("args_hash") == grant_hash
            )

        def _consumed(pending_id: str) -> bool:
            # Same-run records are a fast path. They are not the
            # authority: a resume starts a new run with an empty list,
            # so a grant already claimed in the store must still refuse.
            try:
                task_context = getattr(ctx, "task_context", None)
                context = getattr(task_context, "context", None)
                records = context.get("tool_invocations") if isinstance(context, dict) else None
                if not isinstance(records, list):
                    return False
                return any(
                    isinstance(record, dict)
                    and record.get("approval_id") == pending_id
                    and record.get("status") == "ok"
                    for record in records
                )
            except Exception:  # noqa: BLE001 — unreadable records defer to the store claim
                return False

        def _verified(action: Any) -> tuple[bool, str]:
            payload = action.payload if isinstance(action.payload, dict) else {}
            # Phase 9 A4 — an "edit" resolution IS a grant: the stored
            # hash already follows the edited args, so _matches above
            # verified the edited call.
            if action.status != RESOLVED or action.resolution not in ("approve", "edit"):
                return False, "批准未通过"
            if not payload.get("owner"):
                return False, "批准缺少 owner 绑定"
            if payload["owner"] != ctx.user_id:
                return False, "批准人与当前用户不一致"
            if _consumed(action.pending_id):
                return False, "批准已使用过，需重新批准"
            if payload.get("consumed") and not _entry_claim_carries(action):
                return False, "批准已使用过，需重新批准"
            return True, ""

        def _entry_claim_carries(action: Any) -> bool:
            """True when the resume route claimed this grant and this run carries it."""
            payload = action.payload if isinstance(action.payload, dict) else {}
            if payload.get("consumed_by_run") != action.run_id or action.run_id == ctx.run_id:
                return False
            return _resume_carries(action.pending_id)

        def _resume_carries(pending_id: str) -> bool:
            """Whether this task was started with the platform grant mapping."""
            try:
                task_context = getattr(ctx, "task_context", None)
                context = getattr(task_context, "context", None)
                mapping = context.get("_pending_approval") if isinstance(context, dict) else None
                return isinstance(mapping, dict) and mapping.get(tool) == pending_id
            except Exception:  # noqa: BLE001
                return False

        async def _authorize(action: Any) -> tuple[bool, str]:
            """Verify, then claim unless the resume entry point already did.

            The resume route claims before it starts a run. This call
            may use that claim once, when the task carries the grant
            and this run has not already executed it. Every other
            caller claims here; a lost claim does not execute.
            """
            ok, reason = _verified(action)
            if not ok:
                return False, reason
            payload = action.payload if isinstance(action.payload, dict) else {}
            if payload.get("consumed") and _entry_claim_carries(action):
                return True, ""
            try:
                claimed = await asyncio.to_thread(
                    store.claim_grant, tenant, action.pending_id, run_id=str(ctx.run_id)
                )
            except Exception as exc:  # noqa: BLE001 — fail closed, never execute unclaimed
                return False, f"批准领取失败，拒绝执行：{exc}"
            if not claimed:
                return False, "批准已使用过，需重新批准"
            return True, ""

        presented = dict(ctx.args).get("pending_id")
        if presented:
            try:
                action = await asyncio.to_thread(store.get, tenant, str(presented))
            except Exception as exc:  # noqa: BLE001 — fail closed
                return _gate_record(
                    "refused", f"预审批验证不可用，拒绝执行：{exc}",
                    {"ok": False, "pre_approval_gate_unavailable": True, "reason": str(exc)},
                ), approval_id, False
            if action is None or not _matches(action):
                return _gate_record(
                    "refused", "提交的批准与本次调用不匹配（工具或参数已变），需重新批准",
                    {"ok": False, "pre_approval_mismatch": True},
                ), approval_id, False
            # Anti-replay across runs: a grant belongs to its run. The
            # ONLY cross-run path is a platform resume, marked by the
            # ``_pending_approval`` mapping on the task context (set by
            # POST /pending-actions/{id}/resume, injected as a
            # platform-owned arg). A bare presentation from another run
            # is refused, never auto-accepted.
            if action.run_id != ctx.run_id:
                try:
                    task_context = getattr(ctx, "task_context", None)
                    context = getattr(task_context, "context", None)
                    mapping = context.get("_pending_approval") if isinstance(context, dict) else None
                    resume_carried = isinstance(mapping, dict) and mapping.get(tool) == str(presented)
                except Exception:  # noqa: BLE001 — unreadable mapping is no mapping
                    resume_carried = False
                if not resume_carried:
                    return _gate_record(
                        "refused", "批准属于另一 run，未经恢复流程携带，拒绝执行",
                        {"ok": False, "pre_approval_cross_run": True},
                    ), approval_id, False
            if action.status == WAITING and not is_expired(datetime.now(UTC), action.expires_at):
                return _gate_record(
                    "awaiting_approval", "该调用仍在等待人工审批；批准前不执行",
                    {"ok": False, "awaiting_approval": True, "pending_id": action.pending_id, "tool": tool},
                ), approval_id, False
            if action.status == RESOLVED and action.resolution == "reject":
                return _gate_record(
                    "refused", "该调用已被人工拒绝；请更换方案，不要原样重试",
                    {"ok": False, "pre_approval_rejected": True, "pending_id": action.pending_id},
                ), approval_id, False
            ok, reason = await _authorize(action)
            if not ok:
                return _gate_record(
                    "refused", f"批准无效，拒绝执行：{reason}",
                    {"ok": False, "pre_approval_invalid": True, "reason": reason},
                ), approval_id, False
            ctx.args = staged
            return None, str(presented), True

        for action in actions:
            if not _matches(action):
                continue
            if action.status == WAITING and not is_expired(datetime.now(UTC), action.expires_at):
                return _gate_record(
                    "awaiting_approval", "该调用已在等待人工审批；批准前不执行",
                    {"ok": False, "awaiting_approval": True, "pending_id": action.pending_id, "tool": tool},
                ), approval_id, False
            if action.status == RESOLVED and action.resolution == "reject":
                return _gate_record(
                    "refused", "该调用已被人工拒绝；请更换方案，不要原样重试",
                    {"ok": False, "pre_approval_rejected": True, "pending_id": action.pending_id},
                ), approval_id, False
            if action.status == RESOLVED and action.resolution in ("approve", "edit"):
                ok, reason = await _authorize(action)
                if ok:
                    ctx.args = staged
                    return None, action.pending_id, True
                if "已使用过" in reason:
                    return _gate_record(
                        "refused", f"批准无效，拒绝执行：{reason}",
                        {"ok": False, "pre_approval_invalid": True, "reason": reason},
                    ), approval_id, False
                # An approved-but-unverifiable grant (owner mismatch, ...)
                # falls through to a fresh approval round below.
                continue
        try:
            created = await asyncio.to_thread(
                store.create, tenant, run_id=ctx.run_id, kind=CONFIRM_PERMISSION,
                payload={"tool": tool, "args": staged, "args_hash": args_hash, "owner": ctx.user_id},
            )
        except Exception as exc:  # noqa: BLE001 — fail closed
            return _gate_record(
                "refused", f"预审批创建失败，拒绝执行：{exc}",
                {"ok": False, "pre_approval_gate_unavailable": True, "reason": str(exc)},
            ), approval_id, False
        return _gate_record(
            "awaiting_approval", "该调用需人工事前批准；已创建等待项，批准前不执行",
            {"ok": False, "awaiting_approval": True, "pending_id": created.pending_id, "tool": tool},
        ), approval_id, False

    async def _verify_sandbox_full_access_grant(
        self, tool: str, ctx: ToolCallContext
    ) -> str | None:
        """Phase 3 hardening — server-side, one-time FULL_ACCESS grant check.

        Returns the consumed grant's ``pending_id`` when this exact
        call carries a valid grant, else ``None``. A grant is valid
        only when **all** of the following hold, verified against the
        server-side pending-action store at execution time (never
        from call arguments — an ``args["approval"] == "approved"``
        value is caller-asserted data and proves nothing):

        * the action lives in **this tenant's** store partition and
          is a ``confirm_permission`` for this tool;
        * it is RESOLVED with an approve/edit resolution, its stored
          owner is the calling user, and it has not expired;
        * its stored args hash matches this call (the canonical
          approval hash — tenant, call identity and arguments are
          all bound by the store key + payload + hash together);
        * it has not been consumed — and this check **claims** it
          (``store.claim_grant`` compare-and-set), so a grant
          executes exactly one call; a replay finds it spent.

        Any store failure is a refusal (``None``), never an error
        that could be mistaken for a pass.
        """
        try:
            from forgeflow.hitl.pending import (
                CONFIRM_PERMISSION,
                RESOLVED,
                get_pending_store,
                is_expired,
            )
            from forgeflow.runtime.approval_policy import grant_matches_call

            store = get_pending_store()
            tenant = ctx.tenant_id
            if not tenant:
                return None
            presented = str(ctx.args.get("pending_id") or "").strip()
            candidates: list[Any] = []
            if presented:
                action = await asyncio.to_thread(store.get, tenant, presented)
                if action is not None:
                    candidates = [action]
            else:
                actions = await asyncio.to_thread(store.list, tenant, run_id=ctx.run_id)
                candidates = [
                    action
                    for action in actions
                    if action.kind == CONFIRM_PERMISSION
                    and isinstance(action.payload, dict)
                    and action.payload.get("tool") == tool
                ]
            now = datetime.now(UTC)
            for action in candidates:
                payload = action.payload if isinstance(action.payload, dict) else {}
                if action.kind != CONFIRM_PERMISSION or payload.get("tool") != tool:
                    continue
                if action.status != RESOLVED or action.resolution not in ("approve", "edit"):
                    continue
                if is_expired(now, action.expires_at):
                    continue
                if not payload.get("owner") or payload["owner"] != ctx.user_id:
                    continue
                if payload.get("consumed"):
                    continue
                if not grant_matches_call(action, ctx.args):
                    continue
                claimed = await asyncio.to_thread(
                    store.claim_grant, tenant, action.pending_id, run_id=str(ctx.run_id)
                )
                if claimed:
                    return str(action.pending_id)
            return None
        except Exception:  # noqa: BLE001 — unverifiable ⇒ no grant (fail closed)
            return None

    async def _sandbox_gate(
        self,
        tool: str,
        ctx: ToolCallContext,
        *,
        granted: bool,
        policy_decision: str,
        approval_id: str | None,
    ) -> tuple[ToolInvocation | None, dict[str, Any] | None]:
        """Phase 3 — sandbox policy gate for code/command-class tools.

        Returns ``(invocation, info)``. ``invocation`` is not None only
        when the call is refused (a ``blocked`` record — the handler
        never runs, so the outcome is definitively did-not-execute,
        never ``outcome_unknown``). Otherwise ``info`` describes the
        effective policy, which is also stamped on ``ctx`` for the
        handler (``ctx.sandbox_policy``).

        Rules (fail closed, in order):

        * Tools whose binding declares no sandbox policy
          (``ToolBinding.sandbox_policy is None``) execute no
          code/commands — the gate does not apply.
        * The effective policy is the binding's declared default,
          unless the call's args request one (``sandbox_policy``):
          a request may tighten freely and may rise only up to the
          binding's declared maximum. An unparseable value, or a
          request above the maximum, is refused — a model-supplied
          escalation is never silently granted *or* silently clamped.
        * ``FULL_ACCESS`` requires a **server-side one-time approval**:
          either the executor's own pre-approval gate verified and
          claimed a grant for this exact call (``granted``), or this
          gate itself verifies and claims one against the pending
          store (:meth:`_verify_sandbox_full_access_grant`). A value
          asserted in the call arguments — the old A-track
          ``args["approval"] == "approved"`` signal — is NEVER
          sufficient: it is caller-supplied data, indistinguishable
          from a forgery at this boundary, so it is ignored here.
        """
        from forgeflow.sandbox.runtime import SandboxPolicy

        binding = resolve(tool)
        declared = getattr(binding, "sandbox_policy", None) if binding is not None else None
        if binding is None or declared is None:
            return None, None
        default = SandboxPolicy.from_value(declared)
        maximum = SandboxPolicy.from_value(getattr(binding, "sandbox_max_policy", None) or declared)
        if default is None or maximum is None:
            reason = (
                f"工具 '{tool}' 的沙箱策略声明无效（sandbox_policy={declared!r}），"
                "平台声明错误，按 fail-closed 拒绝执行"
            )
            return self._sandbox_blocked(
                tool, ctx, policy_decision, approval_id, reason, policy=None
            ), None

        requested: SandboxPolicy | None = None
        raw_requested = ctx.args.get("sandbox_policy")
        if raw_requested is not None:
            requested = SandboxPolicy.from_value(raw_requested)
            if requested is None:
                reason = (
                    f"无法识别的沙箱策略请求 sandbox_policy={raw_requested!r}，拒绝执行"
                    "（fail-closed，不猜测策略级别）"
                )
                return self._sandbox_blocked(
                    tool, ctx, policy_decision, approval_id, reason, policy=None
                ), None
        effective = requested if requested is not None else default
        if effective.rank > maximum.rank:
            reason = (
                f"沙箱策略升级被拒绝：工具 '{tool}' 声明的最高策略为 "
                f"{maximum.value}，本次请求 {effective.value} 超出上限，未执行"
            )
            return self._sandbox_blocked(
                tool, ctx, policy_decision, approval_id, reason, policy=effective
            ), None
        grant_id: str | None = None
        if effective is SandboxPolicy.FULL_ACCESS:
            if not granted:
                grant_id = await self._verify_sandbox_full_access_grant(tool, ctx)
            if not (granted or grant_id):
                reason = (
                    f"沙箱策略 FULL_ACCESS 需要服务端一次性审批：工具 '{tool}' 本次调用"
                    "没有可核准的审批授权（调用参数自带的 approval 声明不构成审批；"
                    "授权须由服务端审批存储按租户/调用/参数绑定并一次性领取），未执行"
                )
                return self._sandbox_blocked(
                    tool, ctx, policy_decision, approval_id, reason, policy=effective
                ), None
        ctx.sandbox_policy = effective.value
        info = {
            "policy": effective.value,
            "default": default.value,
            "max": maximum.value,
            "requested": requested.value if requested is not None else None,
        }
        if grant_id:
            info["grant_id"] = grant_id
        return None, info

    def _sandbox_blocked(
        self,
        tool: str,
        ctx: ToolCallContext,
        policy_decision: str,
        approval_id: str | None,
        reason: str,
        *,
        policy: Any,
    ) -> ToolInvocation:
        """The sandbox gate's refusal record: blocked, never executed."""
        from forgeflow.sandbox.runtime import SandboxPolicy

        return self._record(
            tool=tool,
            ctx=ctx,
            started_at=datetime.now(UTC).isoformat(),
            arguments_hash=_sha256(_canonical(ctx.args)),
            policy_decision=policy_decision,
            approval_id=approval_id,
            status="blocked",
            executed=False,
            invoked=False,
            development_stub=False,
            provider="sandbox_gate",
            summary=reason,
            result_ref=None,
            latency_ms=None,
            error=reason,
            payload={
                "ok": False,
                "blocked": True,
                "sandbox_denied": True,
                "policy": policy.value if isinstance(policy, SandboxPolicy) else None,
                "reason": reason,
            },
        )

    async def execute(
        self,
        tool: str,
        *,
        ctx: ToolCallContext,
        policy_decision: str = "not_evaluated",
        approval_id: str | None = None,
        blocked_reason: str | None = None,
    ) -> ToolInvocation:
        """Invoke ``tool`` and materialise the trace **without changing the result**.

        INC46 T01 — this is the single choke point every runtime tool call flows
        through (all three executor bodies: deterministic / llm / react), and it
        is the only place the trace is written. It delegates the real work to
        :meth:`_execute` and then, **after** the outcome is decided, hands the
        invocation to :func:`forgeflow.runtime.trace_store.persist_invocation`
        as a strictly best-effort side effect. The returned ``ToolInvocation`` is
        the byte-identical object ``_execute`` produced: the trace is an
        enhancement, never a gate, so a trace failure can never alter a run
        (persistence swallows its own errors and is gated/tenant-fail-closed).
        """
        from forgeflow.runtime.execution_budget import current_budget
        from forgeflow.runtime.tool_hooks import run_post_hooks, run_pre_hooks

        # Tool hooks (Claude PreToolUse pattern): a pre hook may deny
        # or rewrite args before anything else runs; a deny is a
        # refused invocation, never an executed one.
        effective_args, deny_reason = await run_pre_hooks(tool, dict(ctx.args))
        if deny_reason is not None:
            invocation = self._record(
                tool=tool, ctx=ctx, started_at=datetime.now(UTC).isoformat(),
                arguments_hash=_sha256(_canonical(ctx.args)), policy_decision=policy_decision,
                approval_id=approval_id, status="refused", executed=False, invoked=False,
                development_stub=False, provider="tool_hook", summary=deny_reason,
                result_ref=None, latency_ms=None, error=deny_reason,
                payload={"ok": False, "hook_denied": True, "reason": deny_reason},
            )
            _sanitize_invocation(invocation)
            await _persist_best_effort(invocation, ctx)
            return invocation
        ctx.args = effective_args

        # FF-R1 B2 — JSON-schema validation of the model's arguments
        # against the binding's schema, before the approval gate (an
        # invalid call must consume no approval, breaker or budget) and
        # before the handler. A failure is a *tool result* fed back to
        # the model (TOOL_ARGUMENT_VALIDATION_ERROR with path / keyword /
        # message per error), never an exception; only argument errors
        # take this path — a broken schema raises out of the helper.
        validation_errors = _args_validation_errors(tool, ctx.args)
        if validation_errors:
            first = validation_errors[0]
            message = (
                f"{TOOL_ARGUMENT_VALIDATION_ERROR}: 工具 '{tool}' 参数校验失败："
                f"{first['path'] or '(root)'}（{first['keyword']}）：{first['message']}"
            )
            invocation = self._record(
                tool=tool, ctx=ctx, started_at=datetime.now(UTC).isoformat(),
                arguments_hash=_sha256(_canonical(ctx.args)), policy_decision=policy_decision,
                approval_id=approval_id, status="error", executed=False, invoked=False,
                development_stub=False, provider="args_validation", summary=message,
                result_ref=None, latency_ms=None, error=message,
                payload={
                    "ok": False,
                    "error_code": TOOL_ARGUMENT_VALIDATION_ERROR,
                    "validation_errors": validation_errors,
                },
            )
            _sanitize_invocation(invocation)
            await _persist_best_effort(invocation, ctx)
            return invocation

        # Phase 4 B-track — pre-execution approval, after pre-hooks (so
        # the gate verifies the final args) but before the breaker and
        # the budget (so an unapproved call consumes neither).
        gate_invocation, approval_id, granted = await self._pre_approval_gate(
            tool, ctx, policy_decision, approval_id
        )
        if gate_invocation is not None:
            _sanitize_invocation(gate_invocation)
            await _persist_best_effort(gate_invocation, ctx)
            return gate_invocation

        # Phase 3 — sandbox policy gate for code/command-class tools,
        # after the pre-approval gate (whose verified grant is one of
        # the approvals FULL_ACCESS accepts) and before grading /
        # breaker / budget (so a refused escalation consumes nothing
        # and never reaches the handler). A refusal is a *blocked*
        # invocation — definitively did-not-execute, never
        # outcome_unknown, because nothing ran.
        sandbox_invocation, sandbox_info = await self._sandbox_gate(
            tool,
            ctx,
            granted=granted,
            policy_decision=policy_decision,
            approval_id=approval_id,
        )
        if sandbox_invocation is not None:
            _sanitize_invocation(sandbox_invocation)
            await _persist_best_effort(sandbox_invocation, ctx)
            return sandbox_invocation

        # Phase 5 — content grading (shadow by default): grade the
        # proposed action + the run's recent grade categories. A
        # verified Phase 4 grant supersedes a grade refusal (the owner
        # already reviewed this exact call); without one, HIGH/UNKNOWN
        # refuses in enforce mode. Shadow never changes the outcome.
        # Phase 9 B4 — two independent packs; a disagreement is logged
        # (calibration data) and the stricter level governs.
        pre_grade, pre_packs = grade_action_with_packs(tool, dict(ctx.args), _grade_history_categories(ctx))
        pre_stored = {**pre_grade.to_dict(), "packs": pre_packs}
        if pre_packs.get("disagreement"):
            logger.warning(
                "content grade pack disagreement pre | tool=%s packs=%s", tool, pre_packs
            )
        if pre_grade.level in ("high", "unknown"):
            logger.warning(
                "content grade pre=%s | tool=%s reasons=%s", pre_grade.level, tool, pre_grade.reasons
            )
        elif pre_grade.level == "medium":
            logger.info(
                "content grade pre=medium | tool=%s reasons=%s", tool, pre_grade.reasons
            )
        if not granted and disposition(pre_grade) == "refuse":
            refused = self._record(
                tool=tool, ctx=ctx, started_at=datetime.now(UTC).isoformat(),
                arguments_hash=_sha256(_canonical(ctx.args)), policy_decision=policy_decision,
                approval_id=approval_id, status="refused", executed=False, invoked=False,
                development_stub=False, provider="content_grade",
                summary=f"内容分级拒绝：{pre_grade.level}",
                result_ref=None, latency_ms=None,
                error=f"内容分级拒绝：{pre_grade.level}",
                payload={"ok": False, "content_grade_refused": True, "grade": pre_stored},
            )
            refused.grade = {"pre": pre_stored, "post": None}
            _sanitize_invocation(refused)
            await _persist_best_effort(refused, ctx)
            return refused

        budget = current_budget.get()
        # Tool circuit breaker (2026-10-31 upgrade round): after 3
        # consecutive failures of one tool in this run — any arguments,
        # any error — the tool is refused without calling its handler
        # again, so a flailing model cannot burn the tool budget on a
        # broken tool. A success resets the count; blocked and
        # awaiting_approval outcomes neither count nor reset (the
        # handler did not fail). report.render is exempt: it is the
        # terminal step, not a tool the model retries. No budget is
        # consumed by a circuit-open refusal, mirroring a hook deny.
        # Without a budget there is no run scope to key on, so the
        # breaker is inert (same as the repeat-failure guard).
        circuit_key = (ctx.tenant_id, ctx.user_id, ctx.run_id, tool)
        if (
            budget is not None
            and tool != "report.render"
            and budget.circuit_failures.get(circuit_key, 0) >= 3
        ):
            reason = (
                f"工具熔断已断开：工具 '{tool}' 在本轮已连续失败 3 次，"
                "不再重复调用；请修正输入或改用其他工具，不要重试该工具"
            )
            invocation = self._record(
                tool=tool, ctx=ctx, started_at=datetime.now(UTC).isoformat(),
                arguments_hash=_sha256(_canonical(ctx.args)), policy_decision=policy_decision,
                approval_id=approval_id, status="error", executed=False, invoked=False,
                development_stub=False, provider="circuit_breaker", summary=reason,
                result_ref=None, latency_ms=None, error=reason,
                payload={"ok": False, "circuit_open": True, "tool": tool},
            )
            invocation.grade = {"pre": pre_stored, "post": None}
            await run_post_hooks("post_failure", tool, dict(ctx.args), invocation)
            _sanitize_invocation(invocation)
            await _persist_best_effort(invocation, ctx)
            return invocation
        if budget is not None and tool != "report.render":
            budget.consume("tool")
        scope = (ctx.tenant_id, ctx.user_id, ctx.run_id)
        evidence = budget.evidence_receipts.setdefault(scope, set()) if budget else set()
        failure_key = (*scope, tool, _sha256(_canonical(ctx.args)), tuple(sorted(evidence)))
        previous = budget.failure_receipts.get(failure_key) if budget else None
        if previous and previous[1] >= 2 and not blocked_reason:
            reason = "重复失败已停止：参数、错误及已读取证据未变化，请修改策略或重新读取变化后的输入"
            invocation = self._record(
                tool=tool, ctx=ctx, started_at=datetime.now(UTC).isoformat(),
                arguments_hash=_sha256(_canonical(ctx.args)), policy_decision=policy_decision,
                approval_id=approval_id, status="error", executed=False, invoked=False,
                development_stub=False, provider="retry_guard", summary=reason,
                result_ref=None, latency_ms=None, error=reason,
                payload={"ok": False, "repeat_failure": True},
            )
        else:
            # Same-key concurrency guard: a write-class call carrying
            # an idempotency key that is already executing in this
            # process is a duplicate of ONE logical write — reject it
            # (definitively not executed) rather than letting both
            # executions apply the side effect. Unbound tools skip the
            # guard (they never execute anyway) and a caller-declared
            # block never holds a key (it never executes either).
            # Run-lease fencing: a write-class call stamped with a lease
            # must still be the lease holder when it reaches the handler.
            # Validation failure = the lease expired and was taken over
            # (or the store errored — fail closed): refuse as blocked /
            # definitively did-not-execute, never run the handler.
            lease_fenced = False
            if (
                ctx.lease_fencing_token is not None
                and not blocked_reason
                and not _is_read_only_tool(tool)
                and resolve(tool) is not None
            ):
                from forgeflow.runtime.run_lease import get_run_lease_store

                try:
                    lease_fenced = not get_run_lease_store().validate(
                        ctx.tenant_id or "",
                        ctx.run_id,
                        ctx.lease_owner or "",
                        ctx.lease_fencing_token,
                    )
                except Exception:  # store error → fail closed
                    lease_fenced = True
            # A fenced call never executes, so it must not claim the
            # in-flight idempotency key either: the legitimate owner's
            # call carrying the same key (the same logical write) would
            # otherwise be refused as a phantom duplicate.
            inflight_key = (
                ctx.idempotency_key
                if ctx.idempotency_key
                and not lease_fenced
                and not blocked_reason
                and not _is_read_only_tool(tool)
                and resolve(tool) is not None
                else None
            )
            duplicate_inflight = False
            if inflight_key is not None:
                with _INFLIGHT_IDEMPOTENCY_LOCK:
                    duplicate_inflight = inflight_key in _INFLIGHT_IDEMPOTENCY_KEYS
                    if not duplicate_inflight:
                        _INFLIGHT_IDEMPOTENCY_KEYS.add(inflight_key)
            if lease_fenced:
                reason = (
                    "运行租约已失效：本次写操作的 fencing token 已不再是当前租约"
                    f"（owner={ctx.lease_owner}, token={ctx.lease_fencing_token}），"
                    "租约可能已过期并被其他 worker 接管；本次调用未执行"
                )
                invocation = self._record(
                    tool=tool, ctx=ctx, started_at=datetime.now(UTC).isoformat(),
                    arguments_hash=_sha256(_canonical(ctx.args)), policy_decision=policy_decision,
                    approval_id=approval_id, status="blocked", executed=False, invoked=False,
                    development_stub=False, provider="lease_guard", summary=reason,
                    result_ref=None, latency_ms=None, error=reason,
                    payload={
                        "ok": False,
                        "blocked": True,
                        "lease_fenced": True,
                        "lease_owner": ctx.lease_owner,
                        "lease_fencing_token": ctx.lease_fencing_token,
                    },
                )
            elif duplicate_inflight:
                assert inflight_key is not None
                reason = (
                    "同一幂等键的写操作正在执行中，已拒绝并发重复执行"
                    f"（idempotency_key={inflight_key}）：该键标识同一次写入，"
                    "并发执行可能重复产生副作用；本次调用未执行"
                )
                invocation = self._record(
                    tool=tool, ctx=ctx, started_at=datetime.now(UTC).isoformat(),
                    arguments_hash=_sha256(_canonical(ctx.args)), policy_decision=policy_decision,
                    approval_id=approval_id, status="blocked", executed=False, invoked=False,
                    development_stub=False, provider="idempotency_guard", summary=reason,
                    result_ref=None, latency_ms=None, error=reason,
                    payload={
                        "ok": False,
                        "blocked": True,
                        "duplicate_inflight": True,
                        "idempotency_key": inflight_key,
                    },
                )
            else:
                try:
                    invocation = await self._execute_with_transient_retry(
                        tool,
                        ctx=ctx,
                        policy_decision=policy_decision,
                        approval_id=approval_id,
                        blocked_reason=blocked_reason,
                    )
                finally:
                    if inflight_key is not None:
                        with _INFLIGHT_IDEMPOTENCY_LOCK:
                            _INFLIGHT_IDEMPOTENCY_KEYS.discard(inflight_key)
                # Run-lease post-completion re-validation: the
                # pre-handler check above cannot see a takeover that
                # lands WHILE the handler runs.  For write paths whose
                # side effect is external and therefore cannot be
                # fenced atomically at a store commit (MCP calls,
                # subprocess planes, git commits — everything except
                # _LEASE_COMMIT_FENCED_TOOLS), re-validate the lease
                # now that the handler has finished: if it was lost
                # mid-handler, the side effect may or may not have
                # landed, so the honest outcome is outcome_unknown —
                # never a confirmed success — and the run's lease
                # session is marked lost so the loop terminates as
                # lease_lost with the pending entry unconfirmed.
                if (
                    ctx.lease_fencing_token is not None
                    and not _is_read_only_tool(tool)
                    and tool not in _LEASE_COMMIT_FENCED_TOOLS
                    and invocation.status == "ok"
                    and invocation.invoked
                ):
                    from forgeflow.runtime.run_lease import (
                        current_run_lease,
                        get_run_lease_store,
                    )

                    try:
                        _lease_still_valid = bool(
                            get_run_lease_store().validate(
                                ctx.tenant_id or "",
                                ctx.run_id,
                                ctx.lease_owner or "",
                                ctx.lease_fencing_token,
                            )
                        )
                    except Exception:  # store error → fail closed
                        _lease_still_valid = False
                    if not _lease_still_valid:
                        _session = current_run_lease.get()
                        if (
                            _session is not None
                            and _session.lease.run_id == ctx.run_id
                            and _session.lease.fencing_token == ctx.lease_fencing_token
                        ):
                            _session.mark_lost()
                        _lost_reason = (
                            "运行租约在写操作执行期间失效：fencing token 已不再是"
                            f"当前租约（owner={ctx.lease_owner}, "
                            f"token={ctx.lease_fencing_token}），外部副作用可能已"
                            "发生也可能未发生，结果按 outcome_unknown 处理，未确认"
                            " (run lease lost during write; outcome unknown)"
                        )
                        invocation.status = "outcome_unknown"
                        invocation.summary = _lost_reason
                        invocation.error = _lost_reason
                        _payload = dict(invocation.payload) if isinstance(invocation.payload, dict) else {}
                        _payload.update(
                            {
                                "ok": False,
                                "outcome_unknown": True,
                                "lease_lost_after_write": True,
                                "lease_owner": ctx.lease_owner,
                                "lease_fencing_token": ctx.lease_fencing_token,
                            }
                        )
                        invocation.payload = _payload
                if budget and invocation.status in {"error", "unavailable", "refused"}:
                    error_hash = _sha256(invocation.error or invocation.summary)
                    count = previous[1] + 1 if previous and previous[0] == error_hash else 1
                    budget.failure_receipts[failure_key] = (error_hash, count)
                    budget.circuit_failures[circuit_key] = budget.circuit_failures.get(circuit_key, 0) + 1
                elif budget and invocation.status == "outcome_unknown":
                    # Dispatch may have happened — do not replay, but do
                    # count it: further calls are exactly what must stop.
                    budget.circuit_failures[circuit_key] = budget.circuit_failures.get(circuit_key, 0) + 1
                elif budget and invocation.status == "ok" and invocation.executed:
                    evidence.add(_sha256(_canonical([tool, ctx.args, invocation.payload])))
                    budget.circuit_failures.pop(circuit_key, None)
        # Phase 3 — record the sandbox gate's decision on the
        # invocation itself, so a single record answers "under which
        # sandbox policy did this code/command tool run".
        if sandbox_info is not None and isinstance(invocation.payload, dict):
            invocation.payload = {**invocation.payload, "sandbox": sandbox_info}
        # Phase 5 — post-grade: grade the produced output (secret +
        # injection only; output text does not act). The grade lands
        # on the record even for refused/error outcomes, so the audit
        # trail shows what was graded, not just what succeeded.
        post_grade = None
        post_stored = None
        if invocation.invoked:
            post_grade, post_packs = grade_output_with_packs(tool, _invocation_grade_text(invocation))
            post_stored = {**post_grade.to_dict(), "packs": post_packs}
            if post_packs.get("disagreement"):
                logger.warning(
                    "content grade pack disagreement post | tool=%s packs=%s", tool, post_packs
                )
            if post_grade.level in ("high", "unknown"):
                logger.warning(
                    "content grade post=%s | tool=%s reasons=%s",
                    post_grade.level, tool, post_grade.reasons,
                )
        invocation.grade = {
            "pre": pre_stored,
            "post": post_stored,
        }
        if invocation.status == "ok":
            await run_post_hooks("post", tool, dict(ctx.args), invocation)
        else:
            await run_post_hooks("post_failure", tool, dict(ctx.args), invocation)
        _sanitize_invocation(invocation)
        await _persist_best_effort(invocation, ctx)
        return invocation

    async def _execute_with_transient_retry(
        self, tool: str, *, ctx: Any, policy_decision: str, approval_id: str | None, blocked_reason: str | None
    ) -> Any:
        """Automatic retries for transient failures on read-only tools.

        A handler exception used to become one ``error`` invocation and
        the model had to decide to re-invoke — and if it repeated the
        identical call it hit the repeat-failure guard instead. A
        transient failure (timeout / 429 / 5xx / connection) on a
        read-only tool (the whitelisted inspect / search / lint /
        profile ids) is safe to retry, because the tool cannot have
        written anything; write tools are never auto-retried, so a
        failed edit/commit is never applied twice by the platform.
        Retries are bounded (two) with exponential backoff + jitter
        instead of one immediate retry, so a flapping backend gets a
        real chance to recover without hammering it.
        """
        invocation = await self._execute(
            tool, ctx=ctx, policy_decision=policy_decision, approval_id=approval_id, blocked_reason=blocked_reason
        )
        if invocation.status != "error" or not _is_read_only_tool(tool):
            return invocation
        for attempt in range(_TRANSIENT_MAX_RETRIES):
            message = f"{invocation.error or ''} {invocation.summary or ''}".lower()
            transient = any(
                token in message
                for token in ("timeout", "timed out", "超时", "temporar", "429", "502", "503", "504", "connection", "rate limit", "unavailable")
            )
            if not transient:
                return invocation
            await _sleep(_transient_retry_delay(attempt))
            retry = await self._execute(
                tool, ctx=ctx, policy_decision=policy_decision, approval_id=approval_id, blocked_reason=blocked_reason
            )
            retry.attempt = max(retry.attempt, invocation.attempt + 1)
            invocation = retry
            if invocation.status != "error":
                return invocation
        return invocation

    async def _execute(
        self,
        tool: str,
        *,
        ctx: ToolCallContext,
        policy_decision: str = "not_evaluated",
        approval_id: str | None = None,
        blocked_reason: str | None = None,
    ) -> ToolInvocation:
        """Invoke ``tool`` for ``ctx`` and record exactly what happened.

        See the module docstring for the fixed execution order and the status
        contract. ``policy_decision`` is the real gate verdict for this call
        (``"allow"`` / ``"approval_required"`` / ``"deny"`` / ``"not_evaluated"``)
        and is recorded verbatim — the executor does not re-decide policy.

        ``blocked_reason`` (INC15): when non-empty the step is known to lack a
        required input, so the handler is **never called** and an honest
        ``blocked`` record is returned (``executed=False``, ``invoked=False``,
        ``latency_ms=None``, the reason in ``error``/``summary``). This is how a
        dynamically-planned step that was declared but under-specified stays
        visible without ever being executed.
        """
        started_at = datetime.now(UTC).isoformat()
        arguments_hash = _sha256(_canonical(ctx.args))
        binding = resolve(tool)

        # 3. Caller-declared block — the step is known to lack its input; do NOT
        #    call the handler (an honest ``blocked`` with the stated reason).
        if blocked_reason:
            reason = str(blocked_reason)
            return self._record(
                tool=tool,
                ctx=ctx,
                started_at=started_at,
                arguments_hash=arguments_hash,
                policy_decision=policy_decision,
                approval_id=approval_id,
                status="blocked",
                executed=False,
                invoked=False,
                development_stub=(binding.kind == "development" if binding else False),
                provider=(binding.provider if binding else "none"),
                summary=reason[:200],
                result_ref=None,
                latency_ms=None,
                error=reason,
                payload={"ok": False, "blocked": True, "reason": reason},
            )

        # 1. No implementation ⇒ unavailable. NEVER ok.
        if binding is None:
            return self._record(
                tool=tool,
                ctx=ctx,
                started_at=started_at,
                arguments_hash=arguments_hash,
                policy_decision=policy_decision,
                approval_id=approval_id,
                status="unavailable",
                executed=False,
                invoked=False,
                development_stub=False,
                provider="none",
                summary=f"工具 '{tool}' 未绑定任何实现",
                result_ref=None,
                latency_ms=None,
                error=f"未绑定任何实现的工具：{tool}",
                payload=None,
            )

        development_stub = binding.kind == "development"

        # 2. Environment gate — development bindings are refused outside dev.
        if development_stub and not _dev_tools_allowed():
            env = _env_name()
            msg = (
                f"环境 {env} 禁止使用开发态工具 '{tool}'"
                f"（provider={binding.provider}），拒绝并如实上报"
            )
            logger.warning("ToolExecutor refused %s in env=%s (provider=%s)", tool, env, binding.provider)
            return self._record(
                tool=tool,
                ctx=ctx,
                started_at=started_at,
                arguments_hash=arguments_hash,
                policy_decision=policy_decision,
                approval_id=approval_id,
                status="refused",
                executed=False,
                invoked=False,
                development_stub=True,
                provider=binding.provider,
                summary=f"开发态工具被环境闸门拒绝（env={env}）",
                result_ref=None,
                latency_ms=None,
                error=msg,
                payload=None,
            )

        # 3. Call the handler under a timer; never swallow an exception.
        # A per-tool wall clock (LangGraph TimeoutPolicy pattern): a hung
        # tool used to stall the whole run until the 600s run budget
        # fired. Exempt tools run under their own ceilings (see above).
        started = time.perf_counter()
        # FF-R1 B2 — fail-closed: a non-exempt tool ALWAYS runs under a
        # wall clock. An unreadable or unusable configured value falls
        # back to DEFAULT_TOOL_TIMEOUT_SECONDS (120), never to None.
        timeout: float | None = None
        if tool not in _TIMEOUT_EXEMPT_TOOLS:
            timeout = _resolve_tool_timeout_seconds()
        # The handler receives the idempotency key (when the loop
        # assigned one) as an extra arg so a tool that honors keys can
        # dedupe a replayed call; ``ctx.args`` itself is untouched, so
        # the recorded arguments_hash stays the model's own args hash.
        # MCP tools are the exception: their servers validate arguments
        # strictly against the published schema and reject unknown
        # keys outright, so for ``mcp.*`` tools the key travels only
        # on ``ctx.idempotency_key``.
        handler_args = dict(ctx.args)
        if ctx.idempotency_key and not tool.startswith("mcp."):
            handler_args.setdefault("idempotency_key", ctx.idempotency_key)
        try:
            if timeout is not None:
                try:
                    raw = await asyncio.wait_for(binding.handler(handler_args, ctx), timeout=timeout)
                except TimeoutError:
                    # A timeout on a read-only tool is a retryable error
                    # (the tool cannot have written anything); on a
                    # write tool the outcome is genuinely unknown — the
                    # write may have landed — so it is outcome_unknown
                    # and never auto-retried.
                    read_only = _is_read_only_tool(tool)
                    return self._record(
                        tool=tool,
                        ctx=ctx,
                        started_at=started_at,
                        arguments_hash=arguments_hash,
                        policy_decision=policy_decision,
                        approval_id=approval_id,
                        status="error" if read_only else "outcome_unknown",
                        executed=read_only,
                        invoked=True,
                        development_stub=development_stub,
                        provider=binding.provider,
                        summary=f"工具 '{tool}' 执行超时（timeout, 已超过 {timeout:g} 秒）",
                        result_ref=None,
                        latency_ms=_elapsed_ms(started),
                        error=f"工具 '{tool}' 执行超时（timeout, 已超过 {timeout:g} 秒）",
                        payload={"ok": False, "timeout": True, "timeout_seconds": timeout},
                    )
            else:
                raw = await binding.handler(handler_args, ctx)
        except Exception as exc:  # noqa: BLE001 — must be reported, not swallowed
            from forgeflow.mcp.client.sessions import OutcomeUnknown
            latency_ms = _elapsed_ms(started)
            logger.warning("ToolExecutor handler %s raised: %s", tool, sanitize_value(str(exc)))
            # An exception from a WRITE-class handler leaves the
            # outcome genuinely unknown: the handler may have applied
            # its side effect before dying, so the call is recorded
            # ``outcome_unknown`` — never a confirmed ``error`` —
            # exactly like a write timeout above and MCP's explicit
            # OutcomeUnknown. A read-only handler cannot have written
            # anything, so its exceptions stay plain ``error``
            # (retryable per the transient rules).
            unknown = isinstance(exc, OutcomeUnknown) or not _is_read_only_tool(tool)
            return self._record(
                tool=tool,
                ctx=ctx,
                started_at=started_at,
                arguments_hash=arguments_hash,
                policy_decision=policy_decision,
                approval_id=approval_id,
                status="outcome_unknown" if unknown else "error",
                executed=not unknown,
                invoked=True,
                development_stub=development_stub,
                provider=binding.provider,
                summary=f"handler 抛出异常：{sanitize_value(str(exc))}",
                result_ref=None,
                latency_ms=latency_ms,
                error=sanitize_value(str(exc)),
                payload=None,
            )
        latency_ms = _elapsed_ms(started)

        if not isinstance(raw, dict):
            return self._record(
                tool=tool,
                ctx=ctx,
                started_at=started_at,
                arguments_hash=arguments_hash,
                policy_decision=policy_decision,
                approval_id=approval_id,
                status="error",
                executed=True,
                invoked=True,
                development_stub=development_stub,
                provider=binding.provider,
                summary="handler 返回非 dict 结果",
                result_ref=None,
                latency_ms=latency_ms,
                error="handler returned a non-dict result",
                payload=None,
            )

        dev_stub = bool(raw.get("development_stub", development_stub))
        provider = str(raw.get("provider") or binding.provider)

        # 4. Business failure: blocked (needed but no valid input) vs error.
        if not bool(raw.get("ok")):
            # INC25 W2 — ``awaiting_approval``: the handler ran but the step is
            # gated on a human decision (``tool_handlers.code_commit``). It is a
            # **non-terminal, non-failure** state: ``executed=False`` (no terminal
            # outcome yet), ``invoked=True`` (the handler really ran), and
            # ``latency_ms=None`` (a duration is only reported for a real outcome).
            # The validator already counts ``awaiting_approval`` as unrun ⇒ the run
            # is honestly ``partial``, and the orchestrator surfaces
            # ``status="awaiting_approval"`` (never "已完成").
            if bool(raw.get("awaiting_approval")):
                reason = str(raw.get("reason") or "等待人工审批")
                bounded, _ = _bound_payload(raw, tool=tool, tenant_id=ctx.tenant_id, user_id=ctx.user_id, run_id=ctx.run_id)
                return self._record(
                    tool=tool,
                    ctx=ctx,
                    started_at=started_at,
                    arguments_hash=arguments_hash,
                    policy_decision=policy_decision,
                    approval_id=approval_id,
                    status="awaiting_approval",
                    executed=False,
                    invoked=True,
                    development_stub=dev_stub,
                    provider=provider,
                    summary=reason,
                    result_ref=None,
                    latency_ms=None,
                    error=None,
                    payload=bounded,
                )
            # An explicit capability outage (e.g. the code-execution engine is not
            # installed) is distinct from a generic business error: record the
            # honest ``unavailable`` with the verbatim reason so the read side can
            # tell "the tool has no working implementation right now" apart from
            # "the tool ran and returned bad output".
            if bool(raw.get("unavailable")):
                reason = str(raw.get("reason") or raw.get("error") or "工具当前不可用")
                bounded, _ = _bound_payload(raw, tool=tool, tenant_id=ctx.tenant_id, user_id=ctx.user_id, run_id=ctx.run_id)
                return self._record(
                    tool=tool,
                    ctx=ctx,
                    started_at=started_at,
                    arguments_hash=arguments_hash,
                    policy_decision=policy_decision,
                    approval_id=approval_id,
                    status="unavailable",
                    executed=False,
                    invoked=True,
                    development_stub=dev_stub,
                    provider=provider,
                    summary=reason[:200],
                    result_ref=None,
                    latency_ms=None,
                    error=reason,
                    payload=bounded,
                )
            if bool(raw.get("not_executed")) or bool(raw.get("blocked")):
                reason = str(raw.get("reason") or "无有效输入，未执行")
                bounded, _ = _bound_payload(raw, tool=tool, tenant_id=ctx.tenant_id, user_id=ctx.user_id, run_id=ctx.run_id)
                return self._record(
                    tool=tool,
                    ctx=ctx,
                    started_at=started_at,
                    arguments_hash=arguments_hash,
                    policy_decision=policy_decision,
                    approval_id=approval_id,
                    status="blocked",
                    executed=False,
                    # The handler *was* entered (that is how it reported
                    # ``not_executed``); ``executed`` stays False because it
                    # produced no real outcome. ``latency_ms`` is ``None``: a
                    # duration is only reported for a real outcome (ok/error).
                    invoked=True,
                    development_stub=dev_stub,
                    provider=provider,
                    summary=reason,
                    result_ref=None,
                    latency_ms=None,
                    error=None,
                    payload=bounded,
                )
            detail = str(raw.get("error") or raw.get("reason") or "工具返回业务失败")
            bounded, _ = _bound_payload(raw, tool=tool, tenant_id=ctx.tenant_id, user_id=ctx.user_id, run_id=ctx.run_id)
            return self._record(
                tool=tool,
                ctx=ctx,
                started_at=started_at,
                arguments_hash=arguments_hash,
                policy_decision=policy_decision,
                approval_id=approval_id,
                status="error",
                executed=True,
                invoked=True,
                development_stub=dev_stub,
                provider=provider,
                summary=detail[:200],
                result_ref=None,
                latency_ms=latency_ms,
                error=detail,
                payload=bounded,
            )

        # 5. Success — the handler really ran and returned a result.
        payload: Any = raw
        if tool in _EXTERNAL_TOOLS:
            # 7. External output must be sanitised (indirect prompt injection).
            guard_content = {"title": raw.get("title"), "content": raw.get("content")} if tool == "research.read" else payload
            guarded = sanitize_tool_output(tool, guard_content)
            if tool in {"research.read", "research.verify", "evidence.read"}:
                # Keep server receipts typed; only source content is untrusted model text.
                receipt_keys = ("ok", "source", "requested_url", "source_ref", "source_hash", "retrieved_at", "validation", "artifact_ref", "result_ref", "format", "filename", "evidence_ref", "content_hash", "offset", "next_offset", "total_chars", "query_found", "passage_id", "excerpt_start", "excerpt_end")
                payload = {key: raw[key] for key in receipt_keys if key in raw}
                payload["untrusted_content"] = guarded
            else:
                payload = guarded
        full_payload = payload
        payload, _truncated = _bound_payload(
            payload, tool=tool, tenant_id=ctx.tenant_id, user_id=ctx.user_id, run_id=ctx.run_id
        )
        if _truncated and ctx.tenant_id and ctx.user_id != "anonymous":
            from forgeflow.runtime.professional_tools import store_evidence

            try:
                evidence = store_evidence(full_payload, ctx)
                if isinstance(payload, dict):
                    payload = {**payload, **evidence}
                    for key in ("passage_id", "excerpt_start", "excerpt_end", "source", "requested_url", "source_ref", "source_hash", "retrieved_at", "validation", "artifact_ref", "format", "filename", "skill_id", "version", "skill_content_hash", "resource_hash", "ref", "script_executed"):
                        if isinstance(full_payload, dict) and key in full_payload:
                            payload[key] = full_payload[key]
            except (OSError, ValueError, PermissionError) as exc:
                logger.warning("Tool output could not be externalized: %s", sanitize_value(str(exc)))

        result_ref = raw.get("result_ref")
        if not isinstance(result_ref, str) or not result_ref:
            result_ref = _sha256(_canonical(payload))[:32]

        summary = str(raw.get("summary") or f"{tool} 已执行（{provider}）")[:200]
        return self._record(
            tool=tool,
            ctx=ctx,
            started_at=started_at,
            arguments_hash=arguments_hash,
            policy_decision=policy_decision,
            approval_id=approval_id,
            status="ok",
            executed=True,
            invoked=True,
            development_stub=dev_stub,
            provider=provider,
            summary=summary,
            result_ref=result_ref,
            latency_ms=latency_ms,
            error=None,
            payload=payload,
        )

    # -- internals ---------------------------------------------------------- #
    @staticmethod
    def _record(
        *,
        tool: str,
        ctx: ToolCallContext,
        started_at: str,
        arguments_hash: str,
        policy_decision: str,
        approval_id: str | None,
        status: str,
        executed: bool,
        invoked: bool,
        development_stub: bool,
        provider: str,
        summary: str,
        result_ref: str | None,
        latency_ms: float | None,
        error: str | None,
        payload: Any,
    ) -> ToolInvocation:
        """Assemble the invocation record.

        ``data_scope`` is read from a real source or set to ``None`` — the
        platform has no DataScope module and the gate verdict carries no scope,
        so an honest ``None`` (registered as a gap in the INC12 design doc) is
        used rather than an invented string. ``latency_ms`` is passed through
        verbatim as a ``float | None`` — ``None`` means "never measured" and is
        never coerced to ``0``.
        """
        if payload is None and status == "error" and invoked:
            payload = {"ok": False, "status": status, "reason": str(error or summary)[:1000]}
        return ToolInvocation(
            run_id=ctx.run_id,
            step_id=ctx.step_id,
            agent_id=None,
            tool=tool,
            arguments_hash=arguments_hash,
            tenant_id=ctx.tenant_id,
            data_scope=None,
            policy_decision=str(policy_decision or "not_evaluated"),
            approval_id=approval_id,
            status=status,
            executed=executed,
            invoked=invoked,
            development_stub=development_stub,
            provider=provider,
            summary=summary[:200],
            result_ref=result_ref,
            latency_ms=latency_ms,
            error=error,
            started_at=started_at,
            attempt=int(ctx.attempt or 0),
            payload=payload,
            # INC12 A5 — the actor comes straight off the call context (which is
            # where identity has always lived); recording it here is what lets a
            # single invocation answer "谁触发的？" on its own.
            actor_user_id=ctx.user_id,
            actor_role=ctx.role,
        )


def _elapsed_ms(started: float) -> float:
    """Milliseconds elapsed since ``started`` (a ``perf_counter`` sample).

    INC15 — the value keeps **sub-millisecond precision** (``round(…, 3)``) and
    is never ``int()``-truncated: a sub-ms handler must read e.g. ``0.062``, not
    ``0`` (the truncation that made the report's latency column claim "never
    measured" about a step that was measured).
    """
    return round((time.perf_counter() - started) * 1000, 3)


async def _persist_best_effort(invocation: ToolInvocation, ctx: ToolCallContext) -> None:
    """Best-effort materialisation of one invocation into ``run_steps`` (INC46 T01).

    The trace is an enhancement, never a gate. Any failure here — no active
    store, an import/runtime error, a database blip — is swallowed and logged
    verbatim, and the caller still receives the byte-identical
    ``ToolInvocation`` (:func:`persist_invocation` also swallows/targets
    fail-closed internally; this outer guard is defence in depth so even an
    unexpected error can never disturb a run).
    """
    try:
        await persist_invocation(
            invocation.to_dict(),
            args=dict(ctx.args or {}),
            run_id=ctx.run_id,
            tenant_id=ctx.tenant_id,
            step_id=ctx.step_id,
        )
    except Exception as exc:  # noqa: BLE001 — the trace must never break a run
        # No exc_info: a persistence failure's traceback can carry
        # invocation payloads (and any credential a tool echoed into
        # them). The failure kind is enough to diagnose the skip.
        logger.warning(
            "INC46 trace persistence skipped (best-effort): %s", type(exc).__name__
        )
