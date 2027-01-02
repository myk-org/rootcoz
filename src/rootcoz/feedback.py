"""User feedback endpoint: AI-formatted GitHub issue creation.

Accepts user feedback (bug report or feature request), uses AI to
format it into a well-structured GitHub issue, scrubs sensitive data
from attached logs, and creates the issue in myk-org/rootcoz.
"""

import json
import re
from dataclasses import dataclass
from typing import Any

from rootcoz import get_child_logger
from rootcoz.ai_client import (
    DEFAULT_THINKING_LEVEL,
    call_ai_once,
    format_ai_diagnostic,
    public_provider_name,
)
from rootcoz.attribution import AiProvenance, apply_ai_attribution, read_provenance
from rootcoz.config import Settings
from rootcoz.models import (
    FeedbackPreviewResponse,
    FeedbackRequest,
)
from rootcoz.utils import single_line_diagnostic

logger = get_child_logger(__name__)

# Issue attribution is owned by rootcoz.attribution: the footer, its regex and
# the signed preview-time provenance all live there so feedback creation and
# the shared issue creator cannot disagree about who gets credit.

# The value half of a credential assignment: the whole value, not just its
# first token. `\S+` stopped at the first space, so the rest of a passphrase, a
# `KEY=abc def` value or a `-----BEGIN …` PEM header stayed in the DEBUG log
# excerpt attached to the issue. Stopping at the newline keeps the narrowing of
# a quoted key intact, and a quoted value's closing quote is consumed with it:
# over-redacting the remainder of that one line is the safe direction (#399).
#
# A PEM value is the exception: its body is the secret, so redacting the header
# line alone leaked the key. The block is length-bounded (8192 chars, ~2x a
# 4096-bit key) so a header whose footer never arrives cannot swallow the log.
_PEM_WINDOW = 8192
_PEM_HEADER = r"-----BEGIN[A-Z0-9 ]*-----"


def _pem_branches(header: str) -> str:
    """Header through its footer, else header plus one window (see below)."""
    return (
        rf"{header}[\s\S]{{0,{_PEM_WINDOW}}}?-----END[A-Z0-9 ]*-----"
        # A header whose footer is missing (or past the window) must not fall
        # back to "redact the header line only": the body is the secret, and it
        # survived in full. The unterminated branch eats the header plus the
        # same fixed window, so the bound fails closed without costing more than
        # the terminated branch (#399).
        rf"|{header}[\s\S]{{0,{_PEM_WINDOW}}}"
    )


# A PEM block pasted on its own -- no `KEY=`/`key:` in front, which is how a log
# excerpt, a `kubectl describe` dump or an issue body carries one -- never
# reached `_ASSIGNMENT_VALUE`, so the header and the whole body shipped
# verbatim. The private-only header keeps the bare pattern narrower than the
# assignment one on purpose: a `CERTIFICATE` or `PUBLIC KEY` block is public,
# often the very thing a TLS-failure report is about, while after a `KEY=`/`key:`
# assignment over-redacting is the safe side. A footer inside the window ends the
# match and the text after the block survives; a missing footer fails closed
# (#399).
# Any token list after `PRIVATE KEY` is the header, not just the PGP `BLOCK`:
# a vendor flavour (`PRIVATE KEY BLOCK EXTRA`, ...) matched nothing and its
# body leaked byte-identical, so the trailing list is open-ended (#399).
_PEM_PRIVATE_HEADER = r"-----BEGIN(?: [A-Z0-9]+)* PRIVATE KEY(?: [A-Z0-9]+)*-----"
_PEM_BARE = _pem_branches(_PEM_PRIVATE_HEADER)
# Header on the value's own line, or on the line right after it. Broad header:
# whatever follows `PRIVATE_KEY=`/`key:` is treated as the secret.
_ASSIGNMENT_VALUE = rf"(?:(?:[^\r\n]*\r?\n)?(?:{_pem_branches(_PEM_HEADER)})|[^\r\n]*)"

# Userinfo of a credential URL, shared by the two URL patterns below. A `/`
# before an `@` is credential text (base64 secrets contain them), so
# `user:a/b+c@host` must not be cut short at the `/`; a `/` after the `@` ends
# the authority. Greedy, so the host is still what follows the *last* `@`
# (`user:p@ss@host`) (#399).
#
# One greedy class, not `[^\s/]*(?:/[^\s/]*)*`: both match the same run of
# non-whitespace, but the nested form cost two backtracking steps per `/` and,
# with no `@` in reach, re-scanned the rest of the text from every `:` the bare
# pattern anchors on -- quadratic, and the scrubber runs on log excerpts and
# issue bodies, so a crafted excerpt could burn seconds of CPU per request
# (#397). The `{0,2048}` cap makes the work per start position constant, so a
# scan is linear in the text.
_USERINFO_WINDOW = 2048
_USERINFO = rf"[^\s]{{0,{_USERINFO_WINDOW}}}"
# Fail-closed guard for that cap: a userinfo *longer* than the window matched
# nothing at all, so the secret came back untouched (2049 chars leaked in full).
# A run over the window that holds a credential separator is therefore redacted
# whole -- more aggressive, never less. `(?<!\S)` enters each run once and the
# lookahead scans it once, so the guard stays linear (#399).
_LONG_CREDENTIAL_RUN = re.compile(
    rf"(?<!\S)(?=[^\s]*[@:])[^\s]{{{_USERINFO_WINDOW + 1},}}"
)
# Both credential patterns below scan their left context from the *start* of the
# run they anchor on, never from every word boundary inside that run. `\b[…]`
# held on at each boundary of an `a.`/`a-` run and re-scanned the run to its end,
# so one crafted 32 000-char excerpt cost 0.6 s in the scheme pattern and 3.3 s
# in the bare one -- quadratic, and the scrubber runs on user-supplied log
# excerpts and issue bodies (#399). `(?<![…])` enters a run once and the
# possessive `*+`/`++` never backtracks (the `:`/`://` that must follow is not in
# the class, so a backtrack could never have succeeded), which keeps the scan to
# one pass over the text. Starting at the run start rather than at an inner
# boundary only widens a match, so no credential the old anchors redacted comes
# back.

# Patterns for sensitive data scrubbing.
# Order matters: more specific patterns first to avoid partial matches.
_SENSITIVE_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    # JWT tokens (three dot-separated base64 segments)
    (
        re.compile(r"\beyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\b"),
        "[REDACTED_JWT]",
    ),
    # Basic auth headers (Base64-encoded credentials)
    (re.compile(r"(Basic\s+)[A-Za-z0-9+/=]{8,}", re.IGNORECASE), r"\1[REDACTED]"),
    # Bearer tokens
    (re.compile(r"(Bearer\s+)\S+", re.IGNORECASE), r"\1[REDACTED]"),
    # Authorization header values (generic — covers `Authorization: Token <val>`,
    # `Authorization: ApiKey <val>`, etc., in addition to Bearer/Basic above)
    (
        re.compile(
            r"(Authorization[\"']?\s*[:=]\s*[\"']?)(?:[A-Za-z][A-Za-z0-9_-]*+[ \t]++)?\S+",
            re.IGNORECASE,
        ),
        r"\1[REDACTED]",
    ),
    # Secret-looking environment variables and HTTP headers:
    # `AWS_SECRET_ACCESS_KEY=…`, `GITHUB_TOKEN=…`, `X-API-Key: …`,
    # `PRIVATE-TOKEN: …`, `X-GitLab-Token: …`, `api-key=…`, and their quoted
    # JSON/literal-key form (`"client_secret": "…"`). The keyword is not
    # followed directly by the separator, so the assignment patterns below miss
    # them, and the optional quote before the separator is what keeps a quoted
    # key (which the `_`/`-` in a compound name hides from those patterns)
    # redacted. `(?<!://)` spares URL userinfo such as `https://x-token-auth:…@`
    # so the URL userinfo rule redacts the whole userinfo cleanly. Harmless
    # settings such as `MAX_TOKENS=2000` keep their value: the keyword must be a
    # whole word at that point, so the plural `TOKENS` is not a credential name.
    #
    # The keyword sits in a lookahead, not in the consumed name: inline, the
    # name's unbounded `[A-Za-z0-9_-]*` prefix and its unbounded `_…` suffix
    # made the two scan the same tail once per keyword occurrence, which is the
    # square of the run length -- `token_token_token…` (no `:`/`=`) burned 25 s
    # on a 50 000-char body, and the scrubber runs synchronously in async issue
    # and feedback handlers (#399). The lookahead stops at the first keyword it
    # accepts (never scanning the tail), and the name it guards is one possessive
    # run of identifier/header characters, so each run is walked once and a scan
    # stays linear.
    (
        re.compile(
            r"(?<![A-Za-z0-9_-])(?<!://)(?=[A-Za-z0-9_-]*(?:SECRET|TOKEN|PASSWORD|PASSWD|API[-_]?KEY|ACCESS[-_]KEY|PRIVATE[-_]KEY)(?![A-Za-z0-9]))([A-Za-z0-9_-]*+[\"']?\s*[:=]\s*[\"']?)"
            + _ASSIGNMENT_VALUE,
            re.IGNORECASE,
        ),
        r"\1[REDACTED]",
    ),
    # API keys/tokens in query params or assignments. The key must be a standalone
    # name, so the plural setting `max_tokens` is not matched here.
    (
        re.compile(
            r"(?<![A-Za-z0-9_])((?:api_key|apikey|api_token|access_token|token|secret|auth_token)[\"']?\s*[:=]\s*[\"']?)"
            + _ASSIGNMENT_VALUE,
            re.IGNORECASE,
        ),
        r"\1[REDACTED]",
    ),
    # Passwords in query params or assignments
    (
        re.compile(
            r"((?:password|passwd|pwd)[\"']?\s*[:=]\s*[\"']?)" + _ASSIGNMENT_VALUE,
            re.IGNORECASE,
        ),
        r"\1[REDACTED]",
    ),
    # A bare *private* PEM block (see `_PEM_BARE`); a public `CERTIFICATE` or
    # `PUBLIC KEY` block stays readable. After the assignment patterns above,
    # which already end the match at the block; ahead of the URL ones so the
    # body is not parsed for userinfo.
    (re.compile(_PEM_BARE), "[REDACTED]"),
    # GitHub tokens (ghp_, gho_, ghs_, ghr_, github_pat_)
    (
        re.compile(r"\b(?:ghp_|gho_|ghs_|ghr_|github_pat_)[A-Za-z0-9_]+\b"),
        "[REDACTED_GITHUB_TOKEN]",
    ),
    # GitLab personal / project / group access tokens (glpat-)
    (
        re.compile(
            r"(?<![A-Za-z0-9_])glpat-[A-Za-z0-9_-]{20,}(?:\.[A-Za-z0-9_-]+)*(?![A-Za-z0-9_-])"
        ),
        "[REDACTED_GITLAB_TOKEN]",
    ),
    # Run too long for the bounded userinfo patterns below to inspect: if it
    # holds `@` or `:`, redact it whole (see `_LONG_CREDENTIAL_RUN`). Ahead of
    # them so a crafted run is also never re-scanned by them.
    (_LONG_CREDENTIAL_RUN, "[REDACTED]"),
    # URL userinfo: keep the scheme and host, redact the credentials (see
    # `_USERINFO`).
    (
        re.compile(r"(?<![a-zA-Z0-9+.\-])((?:[a-zA-Z0-9+.\-]++)://)" + _USERINFO + "@"),
        r"\1[REDACTED]@",
    ),
    # Bare `user:secret@` in a clone URL, e.g. `user:pass@host:path`. The host
    # after `@` must be a dotted name (or localhost), which is what separates
    # credentials from a docker digest tag (`img:v4.18@sha256:…` has no host,
    # only an algorithm). `mailto:` is exempt: a scheme without `//` is an
    # address, not credentials. A `:` followed by `/` is a scheme too, so
    # `name://…` is left to the pattern above instead of being re-redacted
    # here (which would eat the scheme).
    # shortcut: a credential URL whose host is neither dotted nor localhost
    # (`user:token@jenkins:8080/x`) is not caught here -- a digest tag looks the
    # same, so widen only with a rule that still spares `@sha256:…`.
    (
        re.compile(
            r"(?<![^\s/:@])(?!mailto:)[^\s/:@]++:(?!/)" + _USERINFO + "@"
            r"(?=[^\s/@:]+(?:\.[^\s/@:]+)+|localhost\b)"
        ),
        "[REDACTED]@",
    ),
    # Standalone AI provider key prefixes: a provider may echo an active or
    # rotated key bare in an error body, with no assignment and no URL around
    # it. Runs after the assignment/URL rules so those keep their own labels.
    (
        re.compile(
            r"(?<![A-Za-z0-9_])(?:sk-(?:proj-|ant-)?|AIza|gsk_|xai-|csk[-_])"
            r"[A-Za-z0-9_*.\u2026-]{2,}[A-Za-z0-9_*]"
        ),
        "[REDACTED_API_KEY]",
    ),
]

# Generic long hex secrets (40+ chars, likely tokens); applied after
# `_SENSITIVE_PATTERNS` so credential assignments keep their own labels and
# issue scrubbing can selectively preserve git SHAs and `sha*:` digests.
_HEX_TOKEN_RE = re.compile(r"\b[A-Fa-f0-9]{40,}\b")
_HASH_DIGEST_LENGTHS: dict[str, int] = {
    "sha1": 40,
    "sha256": 64,
    "sha384": 96,
    "sha512": 128,
}
_HASH_DIGEST_PREFIX_RE = re.compile(r"\b(sha(?:1|256|384|512)):[ \t]?$", re.IGNORECASE)
_GIT_PATH_PREFIX_RE = re.compile(
    r"(?:/(?:commits?|blob|tree|raw|compare)/|\.\.\.?)$", re.IGNORECASE
)
_GIT_SHA_PREFIX_RE = re.compile(
    r"(?:/(?:commits?|blob|tree|raw|compare)/|\.\.\.?|[?&](?:sha|ref)=|@)$",
    re.IGNORECASE,
)
_GIT_RANGE_SUFFIX_RE = re.compile(r"^\.\.\.?[A-Fa-f0-9]{40}\b")
_GIT_SHA_KEYWORD_RE = re.compile(
    r"\b(?:commits?|sha-?1|sha|rev(?:ision)?|merge|revert|cherry-pick|checkout|parent)"
    r"[\s:=(\[`'\"]{1,3}$",
    re.IGNORECASE,
)


def _redact_hex_unless_hash(match: re.Match[str], text: str) -> str:
    """Redact a long hex match unless it is a contextual git SHA or exact ``sha*:`` digest."""
    val = match.group(0)
    start, end = match.start(), match.end()
    line_start = text.rfind("\n", 0, start) + 1
    line_prefix = text[max(line_start, start - 64) : start]

    digest_match = _HASH_DIGEST_PREFIX_RE.search(line_prefix)
    if digest_match:
        expected_len = _HASH_DIGEST_LENGTHS[digest_match.group(1).lower()]
        return val if len(val) == expected_len else "[REDACTED_HEX_TOKEN]"

    if len(val) == 64 and _GIT_PATH_PREFIX_RE.search(line_prefix):
        return val

    if len(val) == 40 and (
        _GIT_SHA_PREFIX_RE.search(line_prefix)
        or _GIT_SHA_KEYWORD_RE.search(line_prefix)
        or _GIT_RANGE_SUFFIX_RE.match(text[end : end + 45])
        or (
            start > 0
            and text[start - 1] == "`"
            and end < len(text)
            and text[end] == "`"
        )
        or (start > 0 and text[start - 1] == "[" and text[end : end + 2] == "](")
    ):
        return val

    return "[REDACTED_HEX_TOKEN]"


def scrub_sensitive_data(text: str, *, preserve_hashes: bool = False) -> str:
    """Remove sensitive patterns from text.

    Scrubs API tokens/keys, passwords, JWT tokens, Basic/Bearer auth
    headers, and similar credential patterns. Preserves URLs, test
    names, and other non-sensitive content.

    When ``preserve_hashes`` is True, preserves 40-char git SHA-1 hashes,
    git-path-prefixed 64-char SHA-256 hashes, and ``sha{1,256,384,512}:``
    digests while still redacting credential assignments and opaque hex tokens.
    """
    result = text
    for pattern, replacement in _SENSITIVE_PATTERNS:
        result = pattern.sub(replacement, result)
    if preserve_hashes:
        return _HEX_TOKEN_RE.sub(
            lambda match: _redact_hex_unless_hash(match, result), result
        )
    return _HEX_TOKEN_RE.sub("[REDACTED_HEX_TOKEN]", result)


def scrub_issue_text(text: str) -> str:
    """Scrub secrets from issue titles/bodies while preserving git SHAs and digests."""
    return scrub_sensitive_data(text, preserve_hashes=True)


async def format_feedback_with_ai(
    request: FeedbackRequest,
    settings: Settings,
    ai_provider: str = "",
    ai_model: str = "",
) -> tuple[str, str, list[str], bool]:
    """Format user feedback into a GitHub issue title, body, and labels using AI.

    Args:
        request: User feedback submission.
        settings: Application settings.
        ai_provider: Resolved AI provider identifier.
        ai_model: Resolved AI model identifier.

    Returns:
        Tuple of (title, body, labels, ai_generated) for the GitHub issue.
        ``ai_generated`` is False when the non-AI fallback template was used.
    """
    ai_call_timeout = settings.ai_call_timeout

    context_parts: list[str] = []
    context_parts.append(f"Description: {scrub_sensitive_data(request.description)}")
    if request.console_errors:
        scrubbed_errors = [scrub_sensitive_data(e) for e in request.console_errors]
        context_parts.append(
            "Console errors:\n" + "\n".join(f"- {e}" for e in scrubbed_errors)
        )
    if request.failed_api_calls:
        scrubbed_calls = [
            {
                "status": call.status,
                "endpoint": scrub_sensitive_data(call.endpoint),
                "error": scrub_sensitive_data(call.error),
            }
            for call in request.failed_api_calls
        ]
        context_parts.append(
            f"Failed API calls:\n{json.dumps(scrubbed_calls, indent=2)}"
        )
    if (
        request.page_state.url
        or request.page_state.active_filters
        or request.page_state.report_id
    ):
        scrubbed_state = {
            "url": scrub_sensitive_data(request.page_state.url),
            "active_filters": scrub_sensitive_data(request.page_state.active_filters),
            "report_id": scrub_sensitive_data(request.page_state.report_id),
        }
        context_parts.append(f"Page state:\n{json.dumps(scrubbed_state, indent=2)}")
    if request.user_agent:
        context_parts.append(f"User agent: {scrub_sensitive_data(request.user_agent)}")

    context = "\n\n".join(context_parts)

    prompt = f"""You are formatting user-submitted feedback into a well-structured GitHub issue
for the rootcoz project (https://github.com/myk-org/rootcoz).

First, determine whether this feedback is a BUG REPORT or a FEATURE REQUEST based on the content.
Set the "labels" field accordingly: ["bug"] for bug reports, ["enhancement"] for feature requests.

User's feedback:
{context}

Create a GitHub issue with:
1. A concise, descriptive title (max 120 chars)
2. A well-formatted markdown body with appropriate sections
3. Labels: ["bug"] or ["enhancement"] based on content analysis

Respond ONLY with valid JSON (no markdown fences) in this exact format:
{{"title": "...", "body": "...", "labels": ["bug"] or ["enhancement"]}}

For bug reports, the body should include:
- **Description**: Clear summary of the bug
- **Steps to Reproduce**: Inferred from the context
- **Console Errors**: If any were provided (already scrubbed of sensitive data)
- **Failed API Calls**: If any were provided
- **Environment**: Browser/user agent info if available
- **Page State**: Current page context if available

For feature requests, the body should include:
- **Description**: Clear summary of the feature request
- **Use Case**: Why this feature would be useful
- **Proposed Solution**: If the user suggested one

Do NOT include any sensitive data (tokens, passwords, etc.) in the output."""

    try:
        logger.info(
            "AI call: provider=%s, model=%s, call_type=feedback", ai_provider, ai_model
        )
        result = await call_ai_once(
            prompt,
            ai_provider=ai_provider,
            ai_model=ai_model,
            ai_call_timeout=ai_call_timeout,
            tools=[],
            thinking_level=DEFAULT_THINKING_LEVEL,
            accept_turn=lambda text: _parse_json_response(text) is not None,
        )
    except (TimeoutError, OSError, RuntimeError, ValueError, TypeError) as exc:
        # feedback formatting should fall back
        logger.warning("AI call failed for feedback formatting: %s", type(exc).__name__)
        title, body = _build_fallback_feedback(request)
        return title, body, _derive_fallback_labels(request), False

    if result.success:
        parsed = _parse_json_response(result.text)
        if parsed:
            labels = parsed.get("labels", ["enhancement"])
            if not isinstance(labels, list):
                labels = ["enhancement"]
            labels = [lbl for lbl in labels if lbl in _ALLOWED_LABELS]
            if not labels:
                labels = ["enhancement"]
            return parsed["title"], parsed["body"], labels, True
        # Never echo the answer: it is model-authored and may quote a log or a key.
        logger.debug(
            "AI response JSON parsing failed, using fallback (text_length=%d)",
            len(result.text),
        )
    else:
        logger.debug(
            "AI call failed for feedback formatting: %s",
            single_line_diagnostic(format_ai_diagnostic(result)),
        )

    logger.warning("AI formatting failed for feedback, using fallback template")
    title, body = _build_fallback_feedback(request)
    return title, body, _derive_fallback_labels(request), False


def _parse_json_response(text: str) -> dict[str, Any] | None:
    """Parse JSON from AI response, handling markdown code fences."""
    text = text.strip()
    # Strip markdown code fences if present
    if text.startswith("```"):
        lines = text.split("\n", 1)
        if len(lines) > 1:
            text = lines[1]
        end = text.rfind("```")
        if end > 0:
            text = text[:end]
        text = text.strip()

    try:
        data = json.loads(text)
        if isinstance(data, dict) and "title" in data and "body" in data:
            if not isinstance(data["title"], str) or not data["title"].strip():
                return None
            if not isinstance(data["body"], str) or not data["body"].strip():
                return None
            return data
    except (json.JSONDecodeError, ValueError) as e:
        logger.debug("Feedback JSON parse failed: %s", e)
    return None


def _build_fallback_feedback(request: FeedbackRequest) -> tuple[str, str]:
    """Build fallback title and body when AI formatting fails."""
    _FALLBACK_TITLE_MAX = 500  # matches FeedbackCreateRequest.title max_length
    scrubbed_desc = scrub_sensitive_data(request.description)
    title = f"Feedback: {scrubbed_desc}"[:_FALLBACK_TITLE_MAX]
    parts = [
        "## Feedback",
        "",
        f"**Description:** {scrubbed_desc}",
    ]
    if request.console_errors:
        parts.extend(["", "## Console Errors", "```"])
        parts.extend(scrub_sensitive_data(e) for e in request.console_errors)
        parts.append("```")
    if request.failed_api_calls:
        scrubbed_calls = [
            {
                "status": call.status,
                "endpoint": scrub_sensitive_data(call.endpoint),
                "error": scrub_sensitive_data(call.error),
            }
            for call in request.failed_api_calls
        ]
        parts.extend(
            [
                "",
                "## Failed API Calls",
                f"```json\n{json.dumps(scrubbed_calls, indent=2)}\n```",
            ]
        )
    if (
        request.page_state.url
        or request.page_state.active_filters
        or request.page_state.report_id
    ):
        scrubbed_state = {
            "url": scrub_sensitive_data(request.page_state.url),
            "active_filters": scrub_sensitive_data(request.page_state.active_filters),
            "report_id": scrub_sensitive_data(request.page_state.report_id),
        }
        parts.extend(
            [
                "",
                "## Page State",
                f"```json\n{json.dumps(scrubbed_state, indent=2)}\n```",
            ]
        )
    if request.user_agent:
        parts.extend(
            ["", f"**User Agent:** {scrub_sensitive_data(request.user_agent)}"]
        )
    body = "\n".join(parts)
    return title, body


async def generate_feedback_preview(
    request: FeedbackRequest,
    settings: Settings,
    ai_provider: str = "",
    ai_model: str = "",
) -> FeedbackPreviewResponse:
    """Generate an AI-formatted preview of a feedback GitHub issue.

    Calls AI to generate a well-structured title and body, scrubs
    sensitive data from attached logs, and returns the preview
    without creating the issue.

    Args:
        request: User feedback submission.
        settings: Application settings.
        ai_provider: Resolved AI provider identifier.
        ai_model: Resolved AI model identifier.

    Returns:
        FeedbackPreviewResponse with the generated title, body and labels, plus
        the resolved provider/model and whether AI generated it, so the UI can
        show who gets credit.  The body carries a server-owned attribution
        footer naming the provider/model that wrote it, or stating that no AI
        model did, plus the signed provenance that
        :func:`prepare_feedback_issue` re-verifies so the credit cannot
        drift with later settings changes.
    """
    title, body, labels, ai_generated = await format_feedback_with_ai(
        request, settings, ai_provider=ai_provider, ai_model=ai_model
    )
    # Fallback template content is credited to no model, whatever the server
    # has configured — the footer follows what actually generated the body.
    # One provenance, one pair: the response and the footer read the same
    # object, so the pair is never resolved twice (#292).
    provenance = AiProvenance(
        ai_used=ai_generated, provider=ai_provider, model=ai_model
    )
    body = apply_ai_attribution(body, provenance)
    return FeedbackPreviewResponse(
        title=title,
        body=body,
        labels=labels,
        # Public names only — catalog IDs such as ``google-vertex-claude`` never reach
        # the browser, exactly as they never reach a footer.
        ai_provider=public_provider_name(provenance.provider),
        ai_model=provenance.model,
        ai_generated=provenance.ai_used,
    )


_ALLOWED_LABELS: set[str] = {"bug", "enhancement"}


def _derive_fallback_labels(request: FeedbackRequest) -> list[str]:
    """Derive issue labels from request signals when AI is unavailable.

    Returns ["bug"] when error signals (console_errors or failed_api_calls)
    are present, otherwise ["enhancement"].
    """
    if request.console_errors or request.failed_api_calls:
        return ["bug"]
    return ["enhancement"]


@dataclass(frozen=True, slots=True)
class PreparedFeedbackIssue:
    """Scrubbed feedback payload and verified preview-time AI provenance."""

    title: str
    body: str
    labels: list[str]
    provenance: AiProvenance


def prepare_feedback_issue(
    title: str,
    body: str,
    labels: list[str],
    *,
    provenance: AiProvenance | None = None,
) -> PreparedFeedbackIssue:
    """Prepare scrubbed feedback text, allowed labels, and verified provenance.

    Reads the signed preview provenance token before scrubbing so the content
    digest verifies against the previewed text, strips any client-supplied or
    spoofed rootcoz attribution lines, and restricts labels to ``_ALLOWED_LABELS``.
    """
    resolved = provenance or read_provenance(body) or AiProvenance(ai_used=False)
    cleaned_title = scrub_sensitive_data(title)
    cleaned_body = apply_ai_attribution(scrub_sensitive_data(body), resolved)
    filtered_labels = [lbl for lbl in labels if lbl in _ALLOWED_LABELS]
    logger.debug(
        "Prepared feedback issue payload (ai_used=%s, labels=%s)",
        resolved.ai_used,
        filtered_labels,
    )
    return PreparedFeedbackIssue(
        title=cleaned_title,
        body=cleaned_body,
        labels=filtered_labels,
        provenance=resolved,
    )
