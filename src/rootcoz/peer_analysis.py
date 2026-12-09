"""Peer analysis debate loop for multi-AI consensus.

Main AI analyzes first (same prompt as single-AI path). Peers review in parallel.
Loop until all agree or max rounds hit. No one has veto power — it's a conversation.
"""

import functools
import json
import re
from collections import Counter
from collections.abc import Coroutine
from pathlib import Path
from typing import Any, TypedDict, get_args

from pi_sidecar_client import (
    get_sidecar_client,
    run_parallel_with_limit,
)

from rootcoz import get_child_logger
from rootcoz.ai_client import (
    ANALYSIS_BUILTIN_TOOLS,
    DEFAULT_THINKING_LEVEL,
    AIResult,
    _sanitize_diagnostic,
    _scrub_answer,
    call_ai,
    call_ai_once,
    format_ai_diagnostic,
    normalize_thinking_level,
)
from rootcoz.engine.chat import analysis_http_tools
from rootcoz.engine.core import (
    TIMELINE_RULE,
    AnalysisIncompleteError,
    _expand_group_to_analyses,
    build_failure_details_instruction,
    build_json_response_schema,
    build_other_groups_instruction,
    build_prompt_sections,
    build_rubric_fallback_section,
    build_signature_section,
    execute_ai_call_with_retry,
    parse_json_response,
    prepare_console_file_section,
    require_workspace,
    resolve_agent_prompt,
    run_single_ai_analysis,
    safe_update_progress,
    write_failure_details_file,
    write_other_groups_file,
)
from rootcoz.models import (
    AiConfigEntry,
    AnalysisDetail,
    FailedTest,
    FailureAnalysis,
    OverrideClassificationLiteral,
    PeerDebate,
    PeerRound,
    TokenUsageEntry,
)
from rootcoz.utils import single_line_diagnostic

logger = get_child_logger(__name__)


def _round_usage(
    result: AIResult, provider: str, model: str, call_type: str
) -> TokenUsageEntry:
    """Keep a call's reported usage on its own debate entry, not on its model peers."""
    usage = result.usage
    assert usage is not None
    return TokenUsageEntry(
        provider=usage.provider or provider,
        model=usage.model or model,
        call_type=call_type,
        # Matches what record_usage stores for the same call, so the report
        # badge agrees with the call instead of showing Unknown.
        credential_source=getattr(result, "credential_source", "unknown"),
        input_tokens=usage.input_tokens,
        output_tokens=usage.output_tokens,
        cache_read_tokens=usage.cache_read_tokens,
        cache_write_tokens=usage.cache_write_tokens,
        total_tokens=usage.input_tokens + usage.output_tokens,
        cost_usd=usage.cost_usd,
        cost_partial=bool(getattr(usage, "cost_partial", False)),
        duration_ms=usage.duration_ms,
    )


class PeerResponseSummary(TypedDict):
    ai_provider: str
    ai_model: str
    classification: str
    reasoning: str


def _quote_lines(text: str) -> str:
    """Indent a peer's own lines so they cannot pose as prompt structure.

    A peer answer keeps its line breaks (the report renders it as written), and
    it is re-embedded into line-structured prompts — ``Agrees:``, ``Classification:``,
    ``Reasoning:``. Without the indent an answer can write its own ``Peer (...)``
    block and forge another peer's verdict.
    """
    first, *rest = text.split("\n")
    return "\n".join([first, *(f"    {line}" for line in rest)])


# Derive valid classifications from the canonical type so peer analysis
# stays in sync with the model definition (includes INFRASTRUCTURE).
_VALID_CLASSIFICATIONS: frozenset[str] = frozenset(
    get_args(OverrideClassificationLiteral)
)

_PEER_CLASSIFICATION_OPTIONS = " or ".join(
    f'"{c}"' for c in get_args(OverrideClassificationLiteral)
)

_PEER_BLIND_RESPONSE_SCHEMA = (
    "CRITICAL: Override any primary analyzer JSON schema from your system prompt — "
    "use ONLY this peer JSON format. Your response must be ONLY a valid JSON object."
    " No text before or after. No markdown code blocks."
    " No explanation.\n"
    "{\n"
    f'  "classification": {_PEER_CLASSIFICATION_OPTIONS},\n'
    '  "reasoning": "your detailed independent root-cause reasoning with evidence"\n'
    "}"
)
_PEER_BLIND_RESPONSE_KEYS = frozenset({"classification", "reasoning"})

_PEER_RESPONSE_SCHEMA = (
    "CRITICAL: Override any primary analyzer JSON schema from your system prompt — "
    "use ONLY this peer JSON format. Your response must be ONLY a valid JSON object."
    " No text before or after. No markdown code blocks."
    " No explanation.\n"
    "{\n"
    '  "agrees": true or false,\n'
    f'  "classification": {_PEER_CLASSIFICATION_OPTIONS},\n'
    '  "reasoning": "your detailed reasoning for agreeing'
    ' or disagreeing",\n'
    '  "suggested_changes": "specific changes you\'d suggest'
    ' to the analysis (empty string if you agree)"\n'
    "}"
)
_PEER_RESPONSE_KEYS = frozenset({"agrees", "classification", "reasoning"})

# A rejected classification is stored and shown in the report's classification
# column, so it is bounded like a field rather than a diagnostic. The rejected
# value is kept whole in the round's error and in the log.
MAX_PEER_CLASSIFICATION_LENGTH = 120


def _is_peer_response_dict(data: object, *, require_agrees: bool = True) -> bool:
    """Check whether *data* contains ALL core peer-response keys with correct types."""
    if not isinstance(data, dict):
        return False
    required_keys = _PEER_RESPONSE_KEYS if require_agrees else _PEER_BLIND_RESPONSE_KEYS
    if not (
        required_keys.issubset(data)
        and isinstance(data.get("classification"), str)
        and isinstance(data.get("reasoning"), str)
    ):
        return False
    if require_agrees:
        return isinstance(data.get("agrees"), bool)
    if "agrees" in data:
        return isinstance(data["agrees"], bool)
    return True


def _normalize_classification(cls: str) -> str:
    """Normalize a classification string for comparison.

    Strips whitespace and converts to uppercase so that case/whitespace
    differences do not break consensus checks.

    Args:
        cls: Raw classification string from an AI response.

    Returns:
        Uppercased, stripped classification string.
    """
    if not isinstance(cls, str):
        return ""
    return re.sub(r"\s+", " ", cls).strip().upper()


def _peer_classification(data: dict[str, Any]) -> str:
    """Read a peer response's classification as a string, never raising."""
    raw = data.get("classification", "")
    return raw if isinstance(raw, str) else ""


def _peer_turn_usable(raw: str, *, require_agrees: bool = True) -> bool:
    """Whether a peer answer carries a usable review.

    Composed ONLY from the helpers the response ladder below uses, so the
    validator and the ladder cannot drift into two rules.
    """
    data = _parse_peer_response(raw, require_agrees=require_agrees)
    return not data.get("_failed") and bool(
        _coerce_supported_classification(_peer_classification(data))
    )


def _is_usable_revision_turn(text: str) -> bool:
    """Whether an orchestrator revision turn carries a usable classification."""
    parsed = parse_json_response(text)
    return parsed is not None and bool(
        _coerce_supported_classification(parsed.classification)
    )


def _coerce_supported_classification(value: str) -> str:
    """Normalize a classification and return it only if valid.

    Returns the normalized value when it belongs to ``_VALID_CLASSIFICATIONS``,
    or an empty string otherwise.  This prevents malformed orchestrator outputs
    (e.g. ``"CODEISSUE"`` or ``"maybe product bug"``) from leaking into
    consensus or the final ``FailureAnalysis``.
    """
    normalized = _normalize_classification(value)
    return normalized if normalized in _VALID_CLASSIFICATIONS else ""


def _peer_consensus_fallback(
    all_rounds: list[PeerRound],
) -> tuple[str, str] | None:
    """Attempt fallback classification from peer votes when orchestrator is empty.

    Examines peer entries and selects the round with the most valid
    peer votes.  Returns the majority classification if one exists,
    otherwise the most common (plurality).  ``PeerRound`` carries no
    confidence score, so frequency is the best available signal.

    Args:
        all_rounds: All peer round entries from the debate.

    Returns:
        ``(classification, fallback_note)`` when valid peer classifications
        exist, or ``None`` when no usable peer data is available.
    """
    if not all_rounds:
        return None

    last_round_num = max(r.round for r in all_rounds)

    # Pick the round with the most valid peers so a partial late round
    # (e.g. 1 survivor) doesn't shadow a fully-populated earlier round.
    valid_peers: list[PeerRound] = []
    for round_num in range(1, last_round_num + 1):
        candidates = [
            r
            for r in all_rounds
            if r.round == round_num
            and r.role == "peer"
            and r.agrees_with_orchestrator is not None
            and _coerce_supported_classification(r.classification)
        ]
        if len(candidates) >= len(valid_peers):
            valid_peers = candidates

    if not valid_peers:
        return None

    counts: Counter[str] = Counter(
        _coerce_supported_classification(r.classification) for r in valid_peers
    )
    most_common_cls, top_count = counts.most_common(1)[0]
    total = len(valid_peers)

    # Deterministic tie-break: when multiple classifications share the
    # top count, pick alphabetically so results are reproducible.
    tied = sorted(cls for cls, cnt in counts.items() if cnt == top_count)
    if len(tied) > 1:
        most_common_cls = tied[0]

    peers_desc = ", ".join(
        f"{r.ai_provider}/{r.ai_model}"
        for r in valid_peers
        if _coerce_supported_classification(r.classification) == most_common_cls
    )

    if top_count > total / 2:
        return (
            most_common_cls,
            (
                f"Orchestrator returned empty classification. "
                f"Adopted peer consensus ({top_count}/{total} peers): {peers_desc}."
            ),
        )

    # No majority — adopt the most frequent classification
    return (
        most_common_cls,
        (
            f"Orchestrator returned empty classification. No peer majority — "
            f"adopted most frequent classification from: {peers_desc} "
            f"({top_count}/{total} peers)."
        ),
    )


def _check_consensus(
    orchestrator_classification: str,
    peer_rounds: list[PeerRound],
) -> bool:
    """Check whether all valid peers agree with the orchestrator's analysis.

    Only counts peers with ``agrees_with_orchestrator is not None``.
    Requires a non-empty orchestrator classification, explicit peer agreement
    (``agrees_with_orchestrator is True``), and matching normalized
    classifications for every valid peer.

    Args:
        orchestrator_classification: The main AI's current classification.
        peer_rounds: Peer round entries to evaluate.

    Returns:
        True if all valid peers explicitly agree and match classification,
        False otherwise.
    """
    orch_norm = _normalize_classification(orchestrator_classification)
    if not orch_norm:
        return False
    valid_peers = [r for r in peer_rounds if r.agrees_with_orchestrator is not None]
    if not valid_peers:
        return False
    return all(
        r.agrees_with_orchestrator is True
        and _normalize_classification(r.classification) == orch_norm
        for r in valid_peers
    )


def _parse_peer_response(raw: str, *, require_agrees: bool = True) -> dict[str, Any]:
    """Parse a peer's JSON response with fallback extraction.

    Three strategies are tried in order (direct parse, fenced code blocks,
    brace-delimited substrings). Each strategy only accepts a dict that
    contains ALL core peer response keys (``classification`` and ``reasoning``,
    plus ``agrees`` when *require_agrees* is True) with correct types;
    dicts missing any of these keys or with wrong types are skipped so
    later strategies can try.

    On parse failure returns ``{"_failed": True, "raw": raw}`` so the peer
    is excluded from consensus.

    Args:
        raw: Raw text from the peer AI call.
        require_agrees: When True (Round 2+), require boolean ``agrees``.
            When False (Round 1 blind), ``agrees`` is optional (validated as
            bool if present).

    Returns:
        Parsed dict with peer review fields, or a ``_failed`` marker dict.
    """
    _failed = {"_failed": True, "raw": raw}

    # Strategy 1: direct JSON parse
    try:
        data = json.loads(raw)
        if _is_peer_response_dict(data, require_agrees=require_agrees):
            return data
    except (json.JSONDecodeError, TypeError) as e:
        logger.debug("Peer response parse strategy 1 (direct parse) failed: %s", e)

    # Strategy 2: extract from markdown code blocks (try all blocks)
    for block in re.findall(r"```(?:json)?\s*\n?(.*?)\n?```", raw, re.DOTALL):
        try:
            data = json.loads(block.strip())
            if _is_peer_response_dict(data, require_agrees=require_agrees):
                return data
        except (json.JSONDecodeError, TypeError) as e:
            logger.debug("Peer response parse strategy 2 (code block) failed: %s", e)
            continue

    # Strategy 3: try brace-delimited substrings, starting from the last '{'.
    # AI responses typically put the JSON object at the end, after prefatory text.
    # Starting from the end avoids false starts from shell variables like ${VAR}.
    # Use raw_decode() to tolerate trailing text after the JSON object.
    # Require ALL core keys with correct types to skip inner nested objects.
    decoder = json.JSONDecoder()
    for match in reversed(list(re.finditer(r"\{", raw))):
        try:
            data, _ = decoder.raw_decode(raw, match.start())
            if _is_peer_response_dict(data, require_agrees=require_agrees):
                return data
        except (json.JSONDecodeError, TypeError, ValueError) as e:
            logger.debug(
                "Peer response parse strategy 3 (brace-delimited) failed: %s", e
            )
            continue

    return _failed


def _build_peer_review_prompt(
    failure_summary: str,
    orchestrator_analysis: str | None,
    custom_prompt: str,
    resources_section: str,
    other_peer_responses: list[PeerResponseSummary] | None = None,
    other_groups_file: Path | None = None,
    *,
    agent_gate_section: str = "",
    artifacts_section: str = "",
    console_file_section: str = "",
    query_section: str = "",
    system_prompt: str | None = None,
    own_previous_response: PeerResponseSummary | None = None,
) -> str:
    """Build the prompt for a peer analysis turn (blind Round 1 or Round 2+ debate).

    When *orchestrator_analysis* is ``None`` (Round 1 blind), omits the
    orchestrator's verdict and other peers' responses so the peer forms an
    independent assessment without anchoring bias. When provided (Round 2+),
    includes AI-to-AI anti-sycophancy debate instructions and prior responses.

    Args:
        failure_summary: Summary of the failure (error and affected tests).
        orchestrator_analysis: The main AI's analysis text to review, or ``None``
            for independent blind Round 1 analysis.
        custom_prompt: Additional user instructions, if any.
        resources_section: Available resources (repo, tools) for the peer.
        other_peer_responses: Previous round responses from other peers
            (excluding the current peer), typed as ``PeerResponseSummary``.
            Ignored in blind mode.
        other_groups_file: Path to file containing other failure groups
            cross-reference data. AI is instructed to read it.
        agent_gate_section: Project agent and ``.rootcoz`` prompt hard-gate section.
        artifacts_section: Build artifacts directory pointer section.
        console_file_section: Console output workspace file pointer section.
        query_section: History analysis instruction section (read-only for peers).
        system_prompt: System prompt sent on this turn, or ``None`` when resuming
            an existing session (skips rubric fallback injection).

    Returns:
        Formatted peer prompt string.
    """
    custom_section = (
        f"\n\nADDITIONAL INSTRUCTIONS:\n{custom_prompt}\n" if custom_prompt else ""
    )

    other_groups_instruction = (
        build_other_groups_instruction(other_groups_file) if other_groups_file else ""
    )
    rubric_fallback = (
        "" if system_prompt is None else build_rubric_fallback_section(system_prompt)
    )

    if orchestrator_analysis is None:
        return f"""{agent_gate_section}{query_section}
IMPORTANT: Form your own independent assessment of this test failure directly \
from the primary evidence (failure details, console output, build artifacts, \
source code, and failure history). Do not speculate about any other analyzer's verdict.
{other_groups_instruction}
FAILURE SUMMARY:
{failure_summary}
{console_file_section}{artifacts_section}

Your task: Independently investigate this test failure and provide your root-cause \
classification and detailed evidence-backed reasoning.
{TIMELINE_RULE}
{custom_section}{resources_section}
{rubric_fallback}{_PEER_BLIND_RESPONSE_SCHEMA}
"""

    own_previous_section = ""
    if own_previous_response:
        own_previous_section = (
            "\n\nYOUR PREVIOUS ROUND ASSESSMENT:\n"
            f"  Classification: {own_previous_response['classification']}\n"
            f"  Response: {_quote_lines(own_previous_response['reasoning'])}\n"
        )

    other_peers_section = ""
    if other_peer_responses:
        lines = []
        for resp in other_peer_responses:
            lines.append(
                f"PEER ({resp['ai_provider']}/{resp['ai_model']}):\n"
                f"  Classification: {resp['classification']}\n"
                f"  Response: {_quote_lines(resp['reasoning'])}"
            )
        other_peers_section = (
            "\n\nOTHER PEER RESPONSES FROM PREVIOUS ROUND:\n"
            + "\n\n".join(lines)
            + "\n\nConsider their perspectives but form your own independent opinion.\n"
        )

    return f"""{agent_gate_section}{query_section}
IMPORTANT: This is an AI-only conversation. Do NOT be agreeable or sycophantic. \
Critically evaluate the analysis below and provide your honest, independent assessment. \
Challenge any conclusions, timelines, or claims you disagree with.
{other_groups_instruction}
FAILURE SUMMARY:
{failure_summary}
{console_file_section}{artifacts_section}

ORCHESTRATOR'S ANALYSIS:
{orchestrator_analysis}
{own_previous_section}{other_peers_section}
Your task: Review the orchestrator's analysis above. Set "agrees": false if you \
disagree with the classification OR if the reasoning, timeline, or evidence has \
factual errors even when the classification label matches — explain why and suggest \
specific corrections.
{TIMELINE_RULE}
{custom_section}{resources_section}
{rubric_fallback}{_PEER_RESPONSE_SCHEMA}
"""


def _build_revision_prompt(
    failure_summary: str,
    current_analysis: str,
    peer_feedback: str,
    custom_prompt: str,
    resources_section: str,
    other_groups_file: Path | None = None,
    *,
    agent_gate_section: str = "",
    artifacts_section: str = "",
    console_file_section: str = "",
    query_section: str = "",
    system_prompt: str = "",
) -> str:
    """Build a prompt for the main AI to revise its analysis based on peer feedback.

    Args:
        failure_summary: Summary of the failure.
        current_analysis: The main AI's current analysis.
        peer_feedback: Collected feedback from all peers.
        custom_prompt: Additional user instructions.
        resources_section: Available resources for the AI.
        other_groups_file: Path to file containing other failure groups
            cross-reference data. AI is instructed to read it.
        agent_gate_section: Project agent and ``.rootcoz`` prompt hard-gate section.
        artifacts_section: Build artifacts directory pointer section.
        console_file_section: Console output workspace file pointer section.
        query_section: History analysis instruction section.
        system_prompt: System prompt sent on the revision turn.

    Returns:
        Formatted revision prompt string.
    """
    custom_section = (
        f"\n\nADDITIONAL INSTRUCTIONS:\n{custom_prompt}\n" if custom_prompt else ""
    )

    other_groups_instruction = (
        build_other_groups_instruction(other_groups_file) if other_groups_file else ""
    )

    return f"""{agent_gate_section}{query_section}
IMPORTANT: This is an AI-only conversation. Do NOT be agreeable or sycophantic. \
You are revising your analysis based on peer feedback. Consider the feedback carefully, \
but only change your assessment if the arguments are convincing.
{other_groups_instruction}
FAILURE SUMMARY:
{failure_summary}
{console_file_section}{artifacts_section}

YOUR CURRENT ANALYSIS:
{current_analysis}

PEER FEEDBACK:
{peer_feedback}

Revise your analysis considering the peer feedback above. You may keep your original \
classification if you believe the peers are wrong — justify your reasoning.
{TIMELINE_RULE}
{custom_section}{resources_section}
{build_json_response_schema(system_prompt)}
"""


def _build_failure_summary(
    failures: list[FailedTest],
    error_signature: str,
    workspace_dir: Path,
) -> str:
    """Build a failure summary for peer prompts (file pointer, no embedded data).

    Writes error/stack/test names to a workspace file and returns a MANDATORY
    read instruction. Peers must read the file — not receive data in the prompt.

    ``error_signature`` is the v2 group hash, so peers get the whole group's
    hash set instead: searching by the group hash alone misses every failure row
    stored before the v2 rules, which carry only their own anchor.
    """
    try:
        filepath = write_failure_details_file(failures, error_signature, workspace_dir)
    except OSError as exc:
        raise RuntimeError(
            f"Failed to write failure details to {workspace_dir}: {exc}. "
            "Check filesystem permissions and available disk space."
        ) from exc
    return (
        f"{build_signature_section(failures, error_signature)}"
        f"{build_failure_details_instruction(filepath)}"
    )


async def analyze_failure_group_with_peers(
    failures: list[FailedTest],
    console_context: str,
    repo_path: Path,
    main_ai_provider: str,
    main_ai_model: str,
    peer_ai_configs: list[AiConfigEntry],
    max_rounds: int = 3,
    ai_call_timeout: int | None = None,
    custom_prompt: str = "",
    artifacts_context: str = "",
    server_url: str = "",
    job_id: str = "",
    group_label: str = "",
    additional_repos: dict[str, Path] | None = None,
    max_concurrent_ai_calls: int = 3,
    auth_header: str = "",
    all_groups: dict[str, list[FailedTest]] | None = None,
    system_prompt: str | None = None,
    ai_thinking_level: str = DEFAULT_THINKING_LEVEL,
) -> list[FailureAnalysis]:
    """Analyze a failure group using multi-AI peer consensus.

    The main AI analyzes first (identical prompt to the single-AI path),
    then peers evaluate independently in Round 1 (blind, without seeing the
    orchestrator's output). If verdicts diverge or disagree, Round 2+ shares
    the orchestrator's revised analysis and prior peer responses until
    consensus is reached or max_rounds is exhausted.

    Args:
        failures: List of test failures with the same error signature.
        console_context: Relevant console lines for context.
        repo_path: Path to the analysis workspace (all repos are subdirectories).
        main_ai_provider: AI provider for the main/orchestrator analysis.
        main_ai_model: AI model for the main/orchestrator analysis.
        peer_ai_configs: List of peer AI configurations.
        max_rounds: Maximum debate rounds before accepting main AI result.
        ai_call_timeout: Timeout in minutes for AI calls.
        custom_prompt: Additional user instructions.
        artifacts_context: Jenkins artifacts context.
        server_url: Base URL of this server for AI history API access.
        job_id: Current job ID to exclude from history queries.
        group_label: Human-readable label identifying which failure group is
            being analyzed (e.g. ``"2/3"`` for group 2 of 3). Used in progress
            phase names to disambiguate concurrent groups.
        additional_repos: Extra cloned repositories for AI context.
        max_concurrent_ai_calls: Maximum concurrent AI calls for
            peer analysis parallelism (default: 3).
        all_groups: All failure groups keyed by error signature. When provided,
            cross-reference data is written to a workspace file for the AI to read.
        system_prompt: Optional system prompt (e.g. test-analyzer agent body).
            When ``None``, resolved from ``repo_path`` via
            ``resolve_agent_prompt(repo_path)``.

    Returns:
        List of FailureAnalysis objects, one per failure in the group.
    """
    repo_path = require_workspace(repo_path)
    resolved_system_prompt = (
        resolve_agent_prompt(repo_path) if system_prompt is None else system_prompt
    )

    # Step 1: Main AI analyzes (shared helper — same prompt as single-AI path)
    logger.info(
        f"Peer analysis: calling main AI ({main_ai_provider}/{main_ai_model}) "
        f"for failure group ({len(failures)} tests)"
    )
    # Why the primary answer carried no analysis, when it didn't. Kept off the
    # analysis/details fields and onto the rows that end up unclassified.
    incomplete_reason = ""
    try:
        parsed_analysis, error_signature = await run_single_ai_analysis(
            failures=failures,
            console_context=console_context,
            repo_path=repo_path,
            ai_provider=main_ai_provider,
            ai_model=main_ai_model,
            ai_call_timeout=ai_call_timeout,
            custom_prompt=custom_prompt,
            artifacts_context=artifacts_context,
            server_url=server_url,
            job_id=job_id,
            additional_repos=additional_repos,
            auth_header=auth_header,
            all_groups=all_groups,
            system_prompt=resolved_system_prompt,
            ai_thinking_level=ai_thinking_level,
        )
    except AnalysisIncompleteError as exc:
        # The main model narrated instead of answering. That is not a reason to
        # abort the debate: the peers can still classify the group, and
        # _peer_consensus_fallback needs their votes. Run with no primary
        # analysis. The narration itself is never forwarded: peers already get
        # the console output, failure details and artifacts from files, and the
        # narration can quote CI credentials that a peer provider must not see.
        logger.warning(
            "Peer analysis: main AI produced no usable analysis (%s); "
            "letting the peers analyze the failure",
            exc,
        )
        # The answer itself is not re-logged here: _call_ai_with_retry already
        # wrote the whole scrubbed text before raising, and one record per answer
        # is enough. Peer run continues without a primary analysis.
        incomplete_reason = str(exc)
        parsed_analysis = AnalysisDetail()
        error_signature = exc.error_signature

    # Compute other_groups_file path for peer/revision prompts
    # (the file was already written by run_single_ai_analysis above)
    other_groups_file: Path | None = None
    if all_groups and len(all_groups) > 1:
        other_groups_file = write_other_groups_file(
            all_groups, error_signature, repo_path
        )

    # Validate orchestrator classification before feeding into consensus
    normalized_main = _coerce_supported_classification(parsed_analysis.classification)
    if normalized_main:
        parsed_analysis = parsed_analysis.model_copy(
            update={"classification": normalized_main}
        )
    elif parsed_analysis.classification:
        logger.warning(
            f"Main AI returned invalid classification: {parsed_analysis.classification!r}"
        )
        parsed_analysis = parsed_analysis.model_copy(update={"classification": ""})

    # Build failure summary, console file pointer, and full prompt sections for peers
    failure_summary = _build_failure_summary(failures, error_signature, repo_path)
    console_file_section = prepare_console_file_section(
        console_context, error_signature, repo_path
    )
    # Peer sessions read the same clones, so they get the same read-only code
    # graph as the primary session, through the one builder every session kind
    # uses (#384), while keeping history access strictly read-only.
    from rootcoz.engine.session_tools import build_session_tools, graph_prompt_hint

    peer_tools = await build_session_tools(
        builtin=list(ANALYSIS_BUILTIN_TOOLS),
        custom_base=analysis_http_tools(
            server_url=server_url,
            job_id=job_id,
            auth_header=auth_header,
            include_classify=False,
        ),
        workspace=repo_path,
        job_id=job_id,
        repos=additional_repos,
    )
    peer_custom_tools = peer_tools.custom
    peer_prompt_hint = graph_prompt_hint(peer_tools) if peer_custom_tools else ""
    (
        agent_gate_section,
        _,
        artifacts_section,
        resources_section,
        readonly_query_section,
    ) = build_prompt_sections(
        custom_prompt,
        artifacts_context,
        repo_path,
        server_url,
        job_id,
        additional_repos=additional_repos,
        auth_header=auth_header,
        include_classify=False,
    )
    all_rounds: list[PeerRound] = []
    consensus_reached = False
    revision_usage: TokenUsageEntry | None = None
    rounds_used = 0
    group_suffix = f" (group {group_label})" if group_label else ""

    # Track AI sessions per peer for conversation continuity, plus every created
    # session ID across attempts/rounds so retries and cancellations never leak.
    peer_sessions: dict[int, str] = {}  # peer_idx -> session_id
    peer_sessions_to_cleanup: set[str] = set()

    # Step 2: Debate loop
    logger.info(
        "Peer analysis: %d peers configured, max %d rounds, sessions enabled",
        len(peer_ai_configs),
        max_rounds,
    )
    try:
        for round_num in range(1, max_rounds + 1):
            rounds_used = round_num
            is_blind_round = round_num == 1
            require_agrees = not is_blind_round
            logger.info(
                "Peer analysis: starting debate round %d/%d (%s)",
                round_num,
                max_rounds,
                "blind" if is_blind_round else "debate",
            )

            await safe_update_progress(
                job_id, f"peer_review_round_{round_num}{group_suffix}"
            )

            # Build orchestrator analysis text for Round 2+ peers and revision prompts
            orchestrator_analysis_text = (
                f"Classification: {parsed_analysis.classification}\n"
                f"Details: {parsed_analysis.details}"
            )

            # Record orchestrator entry for this round
            all_rounds.append(
                PeerRound(
                    round=round_num,
                    ai_provider=main_ai_provider,
                    ai_model=main_ai_model,
                    role="orchestrator",
                    classification=parsed_analysis.classification,
                    details=parsed_analysis.details,
                    agrees_with_orchestrator=True,
                    # Round 1 reuses the primary answer; it is billed on the failure card.
                    token_usage=revision_usage,
                )
            )

            # Collect previous round peer data for cross-peer visibility.
            # Build a mapping from peer_ai_configs index to PeerResponseSummary
            # (None for peers that failed).  Peer entries in all_rounds appear in
            # the same order as peer_ai_configs because run_parallel_with_limit
            # preserves input order, so we can zip them by position.
            prev_round_by_idx: dict[int, PeerResponseSummary] = {}
            if round_num > 1:
                prev_round_entries = [
                    r
                    for r in all_rounds
                    if r.round == round_num - 1 and r.role == "peer"
                ]
                for peer_idx, entry in enumerate(prev_round_entries):
                    if entry.agrees_with_orchestrator is not None:
                        prev_round_by_idx[peer_idx] = PeerResponseSummary(
                            ai_provider=entry.ai_provider,
                            ai_model=entry.ai_model,
                            classification=entry.classification,
                            reasoning=entry.details,
                        )

            # Build per-peer prompts (Round 1 blind; Round 2+ sees orchestrator + other peers).
            # A helper builds the prompt for a given `use_session` so a resumed Round 2+
            # peer whose retry falls back to a fresh session (`use_session=None`) still
            # receives any custom-agent rubric fallback.
            def _make_peer_prompt(
                idx: int,
                *,
                resuming_session: bool,
                include_own_previous: bool = False,
                _is_blind: bool = is_blind_round,
                _orch_text: str = orchestrator_analysis_text,
                _prev_by_idx: dict[int, PeerResponseSummary] = prev_round_by_idx,
            ) -> str:
                other_responses: list[PeerResponseSummary] = [
                    resp for peer_idx, resp in _prev_by_idx.items() if peer_idx != idx
                ]
                return (
                    _build_peer_review_prompt(
                        failure_summary=failure_summary,
                        orchestrator_analysis=(None if _is_blind else _orch_text),
                        custom_prompt=custom_prompt,
                        resources_section=resources_section,
                        other_peer_responses=(
                            None
                            if _is_blind
                            else (other_responses if other_responses else None)
                        ),
                        other_groups_file=other_groups_file,
                        agent_gate_section=agent_gate_section,
                        artifacts_section=artifacts_section,
                        console_file_section=console_file_section,
                        query_section=readonly_query_section,
                        system_prompt=(
                            None if resuming_session else resolved_system_prompt
                        ),
                        own_previous_response=(
                            _prev_by_idx.get(idx)
                            if include_own_previous and not _is_blind
                            else None
                        ),
                    )
                    + peer_prompt_hint
                )

            async def _call_peer(
                idx: int,
                config: AiConfigEntry,
                _build_prompt: Any = _make_peer_prompt,
                _require_agrees: bool = require_agrees,
            ) -> tuple[AiConfigEntry, AIResult]:
                session = peer_sessions.get(idx)
                initial_prompt = _build_prompt(idx, resuming_session=bool(session))
                last_prompt_chars = len(initial_prompt)
                if session:
                    logger.debug(
                        "Peer %d (%s/%s): resuming session %s",
                        idx,
                        config.ai_provider,
                        config.ai_model,
                        session,
                    )
                else:
                    logger.debug(
                        "Peer %d (%s/%s): starting new session",
                        idx,
                        config.ai_provider,
                        config.ai_model,
                    )
                logger.info(
                    "AI call: provider=%s, model=%s, call_type=peer, peer_idx=%d, job_id=%s",
                    config.ai_provider,
                    config.ai_model,
                    idx,
                    job_id,
                )
                peer_accept_turn = functools.partial(
                    _peer_turn_usable, require_agrees=_require_agrees
                )

                async def _invoke(
                    attempt: int, attempt_timeout: float | None
                ) -> AIResult:
                    nonlocal last_prompt_chars
                    # Attempt 1 resumes the peer's existing session (if any);
                    # attempt 2 starts a fresh session with full tools so a
                    # wedged or evicted session cannot poison the retry.
                    use_session = session if attempt == 1 else None
                    attempt_prompt = (
                        initial_prompt
                        if attempt == 1 or not session
                        else _build_prompt(
                            idx,
                            resuming_session=False,
                            include_own_previous=True,
                        )
                    )
                    last_prompt_chars = len(attempt_prompt)
                    peer_thinking = normalize_thinking_level(
                        config.thinking_level
                        if config.thinking_level is not None
                        else ai_thinking_level
                    )
                    peer_kwargs: dict[str, Any] = {
                        "ai_provider": config.ai_provider,
                        "ai_model": config.ai_model,
                        "cwd": str(repo_path),
                        "ai_call_timeout": attempt_timeout,
                        "session_id": use_session,
                    }
                    if not use_session:
                        peer_kwargs["tools"] = list(ANALYSIS_BUILTIN_TOOLS)
                        peer_kwargs["system_prompt"] = resolved_system_prompt
                        peer_kwargs["thinking_level"] = peer_thinking
                        if additional_repos:
                            peer_kwargs["extra_allowed_dirs"] = tuple(
                                additional_repos.values()
                            )
                        if peer_custom_tools:
                            peer_kwargs["custom_tools"] = peer_custom_tools
                    res = await call_ai(
                        attempt_prompt,
                        accept_turn=peer_accept_turn,
                        **peer_kwargs,
                    )
                    # Register immediately before record_usage/is_usable/backoff
                    # so even cancellation mid-retry cleans up the session.
                    if res.session_id:
                        peer_sessions_to_cleanup.add(res.session_id)
                    return res

                ai_result = await execute_ai_call_with_retry(
                    _invoke,
                    ai_provider=config.ai_provider,
                    ai_model=config.ai_model,
                    job_id=job_id,
                    call_type="peer",
                    prompt_chars=lambda _attempt: last_prompt_chars,
                    ai_call_timeout=ai_call_timeout,
                    is_usable=peer_accept_turn,
                    allow_lost_session_retry=bool(session),
                )
                logger.debug(
                    "Peer %d (%s/%s) AI result: success=%s, text_length=%d",
                    idx,
                    config.ai_provider,
                    config.ai_model,
                    ai_result.success,
                    len(ai_result.text),
                )
                return config, ai_result

            peer_tasks: list[Coroutine[Any, Any, Any]] = [
                _call_peer(idx, cfg) for idx, cfg in enumerate(peer_ai_configs)
            ]
            peer_results = await run_parallel_with_limit(
                peer_tasks, max_concurrency=max_concurrent_ai_calls
            )

            # Capture session IDs from usable peer responses; clear stale
            # entries after exhaustion so the next round rebuilds fresh.
            for i, result in enumerate(peer_results):
                if isinstance(result, BaseException) and not isinstance(
                    result, Exception
                ):
                    raise result
                if isinstance(result, Exception):
                    peer_sessions.pop(i, None)
                    continue
                _cfg_r, ai_result_r = result
                if (
                    ai_result_r.success
                    and ai_result_r.session_id
                    and _peer_turn_usable(
                        ai_result_r.text, require_agrees=require_agrees
                    )
                ):
                    peer_sessions[i] = ai_result_r.session_id
                    peer_sessions_to_cleanup.add(ai_result_r.session_id)
                    logger.debug(
                        "Peer %d (%s/%s): captured session_id=%s",
                        i,
                        _cfg_r.ai_provider,
                        _cfg_r.ai_model,
                        ai_result_r.session_id,
                    )
                else:
                    peer_sessions.pop(i, None)

            # Process peer responses
            round_peer_entries: list[PeerRound] = []
            for i, result in enumerate(peer_results):
                if isinstance(result, Exception):
                    exc_config = peer_ai_configs[i]
                    logger.error(
                        "Peer %d (%s/%s) round %d raised %s",
                        i,
                        exc_config.ai_provider,
                        exc_config.ai_model,
                        round_num,
                        type(result).__name__,
                    )
                    entry = PeerRound(
                        round=round_num,
                        ai_provider=exc_config.ai_provider,
                        ai_model=exc_config.ai_model,
                        role="peer",
                        classification="",
                        details="",
                        error=f"AI call raised {type(result).__name__}",
                        agrees_with_orchestrator=None,
                    )
                    round_peer_entries.append(entry)
                    all_rounds.append(entry)
                    continue
                config, ai_result = result
                if not ai_result.success:
                    entry = PeerRound(
                        round=round_num,
                        ai_provider=config.ai_provider,
                        ai_model=config.ai_model,
                        role="peer",
                        classification="",
                        details="",
                        error=format_ai_diagnostic(ai_result),
                        agrees_with_orchestrator=None,
                    )
                else:
                    peer_data = _parse_peer_response(
                        ai_result.text, require_agrees=require_agrees
                    )
                    raw_peer_classification = _peer_classification(peer_data)
                    if peer_data.get("_failed"):
                        logger.warning(
                            "Peer %d (%s/%s) round %d returned unparseable response",
                            i,
                            config.ai_provider,
                            config.ai_model,
                            round_num,
                        )
                        entry = PeerRound(
                            round=round_num,
                            ai_provider=config.ai_provider,
                            ai_model=config.ai_model,
                            role="peer",
                            classification="",
                            details=_scrub_answer(ai_result.text),
                            error=(
                                "Returned unparseable response "
                                "(not valid peer review JSON)"
                            ),
                            warning=_sanitize_diagnostic(ai_result.error, ()),
                            agrees_with_orchestrator=None,
                        )
                    else:
                        peer_reasoning = str(peer_data.get("reasoning", "") or "")
                        peer_suggested_changes = str(
                            peer_data.get("suggested_changes", "") or ""
                        )
                        peer_details = peer_reasoning
                        if peer_suggested_changes:
                            peer_details = (
                                f"{peer_reasoning}\n\nSuggested changes:\n{peer_suggested_changes}"
                                if peer_reasoning
                                else f"Suggested changes:\n{peer_suggested_changes}"
                            )
                        normalized = _normalize_classification(raw_peer_classification)
                        if normalized not in _VALID_CLASSIFICATIONS:
                            # Invalid classification -- exclude from consensus
                            rejected_cls = (
                                _sanitize_diagnostic(raw_peer_classification) or ""
                            )
                            safe_cls = rejected_cls[:MAX_PEER_CLASSIFICATION_LENGTH]
                            logger.warning(
                                "Peer %d (%s/%s) round %d returned invalid "
                                "classification: %r",
                                i,
                                config.ai_provider,
                                config.ai_model,
                                round_num,
                                rejected_cls,
                            )
                            entry = PeerRound(
                                round=round_num,
                                ai_provider=config.ai_provider,
                                ai_model=config.ai_model,
                                role="peer",
                                classification=safe_cls,
                                details=_scrub_answer(peer_details),
                                error=(
                                    "Returned unsupported classification: "
                                    f"{rejected_cls!r}"
                                ),
                                warning=_sanitize_diagnostic(ai_result.error, ()),
                                agrees_with_orchestrator=None,
                            )
                        else:
                            # Round 1 is blind (derive agreement from independent label match);
                            # Round 2+ requires both explicit peer agreement and matching label.
                            orch_norm = _normalize_classification(
                                parsed_analysis.classification
                            )
                            if is_blind_round:
                                agrees = bool(orch_norm) and normalized == orch_norm
                            else:
                                agrees = (
                                    bool(peer_data.get("agrees"))
                                    and bool(orch_norm)
                                    and normalized == orch_norm
                                )
                            entry = PeerRound(
                                round=round_num,
                                ai_provider=config.ai_provider,
                                ai_model=config.ai_model,
                                role="peer",
                                classification=normalized,
                                details=peer_details,
                                warning=_sanitize_diagnostic(ai_result.error, ()),
                                agrees_with_orchestrator=agrees,
                            )
                if ai_result.usage is not None:
                    entry.token_usage = _round_usage(
                        ai_result, config.ai_provider, config.ai_model, "peer"
                    )
                round_peer_entries.append(entry)
                all_rounds.append(entry)

            # Check if all peers failed this round
            if all(r.agrees_with_orchestrator is None for r in round_peer_entries):
                logger.warning(
                    f"All peers failed in round {round_num}; using main AI result"
                )
                break

            # Check consensus
            orchestrator_classification = parsed_analysis.classification
            if _check_consensus(orchestrator_classification, round_peer_entries):
                logger.info(f"Peer analysis: consensus reached in round {round_num}")
                consensus_reached = True
                break

            # No consensus and more rounds available -> main AI revises
            if round_num < max_rounds:
                logger.info(
                    f"No consensus in round {round_num}; main AI revising analysis"
                )

                await safe_update_progress(
                    job_id, f"orchestrator_revising_round_{round_num}{group_suffix}"
                )
                # Collect peer feedback
                feedback_parts = []
                for entry in round_peer_entries:
                    if entry.agrees_with_orchestrator is not None:
                        feedback_parts.append(
                            f"Peer ({entry.ai_provider}/{entry.ai_model}):\n"
                            f"  Agrees: {entry.agrees_with_orchestrator}\n"
                            f"  Classification: {entry.classification}\n"
                            f"  Reasoning: {_quote_lines(entry.details)}"
                        )
                peer_feedback = "\n\n".join(feedback_parts)

                # Reuse read-only history tools: primary analysis already recorded patterns, and set_test_classification inserts a new row per call.
                revision_prompt = (
                    _build_revision_prompt(
                        failure_summary=failure_summary,
                        current_analysis=orchestrator_analysis_text,
                        peer_feedback=peer_feedback,
                        custom_prompt=custom_prompt,
                        resources_section=resources_section,
                        other_groups_file=other_groups_file,
                        agent_gate_section=agent_gate_section,
                        artifacts_section=artifacts_section,
                        console_file_section=console_file_section,
                        query_section=readonly_query_section,
                        system_prompt=resolved_system_prompt,
                    )
                    + peer_prompt_hint
                )

                previous_analysis = parsed_analysis
                revision_usage = None
                logger.info(
                    "AI call: provider=%s, model=%s, call_type=revision, round=%d, job_id=%s",
                    main_ai_provider,
                    main_ai_model,
                    round_num,
                    job_id,
                )
                rev_kwargs: dict[str, Any] = {
                    "ai_provider": main_ai_provider,
                    "ai_model": main_ai_model,
                    "cwd": str(repo_path),
                    "ai_call_timeout": ai_call_timeout,
                    "tools": list(ANALYSIS_BUILTIN_TOOLS),
                    "system_prompt": resolved_system_prompt,
                    "thinking_level": normalize_thinking_level(ai_thinking_level),
                }
                if additional_repos:
                    rev_kwargs["extra_allowed_dirs"] = tuple(additional_repos.values())
                if peer_custom_tools:
                    rev_kwargs["custom_tools"] = peer_custom_tools

                async def _invoke_revision(
                    _attempt: int,
                    attempt_timeout: float | None,
                    _rev_prompt: str = revision_prompt,
                    _rev_kwargs: dict[str, Any] = rev_kwargs,
                ) -> AIResult:
                    attempt_kwargs = (
                        {**_rev_kwargs, "ai_call_timeout": attempt_timeout}
                        if attempt_timeout != ai_call_timeout
                        else _rev_kwargs
                    )
                    return await call_ai_once(
                        _rev_prompt,
                        accept_turn=_is_usable_revision_turn,
                        **attempt_kwargs,
                    )

                rev_result = await execute_ai_call_with_retry(
                    _invoke_revision,
                    ai_provider=main_ai_provider,
                    ai_model=main_ai_model,
                    job_id=job_id,
                    call_type="revision",
                    prompt_chars=len(revision_prompt),
                    ai_call_timeout=ai_call_timeout,
                    is_usable=_is_usable_revision_turn,
                )
                logger.debug(
                    "Revision round %d AI result: success=%s, text_length=%d, provider=%s, model=%s",
                    round_num,
                    rev_result.success,
                    len(rev_result.text),
                    main_ai_provider,
                    main_ai_model,
                )
                revision_usage = (
                    _round_usage(
                        rev_result, main_ai_provider, main_ai_model, "revision"
                    )
                    if rev_result.usage is not None
                    else None
                )

                if rev_result.success:
                    revised = parse_json_response(rev_result.text)
                    if revised is None:
                        logger.warning(
                            f"Revision round {round_num} returned no usable "
                            "classification; keeping prior analysis"
                        )
                        parsed_analysis = previous_analysis
                        continue
                    normalized_revised = _coerce_supported_classification(
                        revised.classification
                    )
                    if normalized_revised:
                        revised = revised.model_copy(
                            update={"classification": normalized_revised}
                        )
                        # Merge forward: when revision keeps the same classification
                        # but drops structured fields, preserve non-empty fields from
                        # the prior analysis so a partial revision doesn't erase a
                        # richer earlier result.
                        if _normalize_classification(
                            revised.classification
                        ) == _normalize_classification(
                            previous_analysis.classification
                        ):
                            _merge_fields = (
                                "details",
                                "artifacts_evidence",
                                "code_fix",
                                "product_bug_report",
                            )
                            updates: dict[str, Any] = {}
                            for field in _merge_fields:
                                revised_val = getattr(revised, field)
                                prev_val = getattr(previous_analysis, field)
                                # Keep previous value when revised dropped it
                                if not revised_val and prev_val:
                                    updates[field] = prev_val
                            if updates:
                                revised = revised.model_copy(update=updates)
                        parsed_analysis = revised
                    elif revised.classification:
                        logger.warning(
                            f"Revision round {round_num} returned invalid classification: "
                            f"{revised.classification!r}; keeping prior analysis"
                        )
                        parsed_analysis = previous_analysis
                    else:
                        logger.warning(
                            f"Revision round {round_num} returned no classification; keeping prior analysis"
                        )
                        parsed_analysis = previous_analysis
                else:
                    logger.warning(
                        "Revision round %d failed (status=%s): %s; keeping prior analysis",
                        round_num,
                        rev_result.status_code,
                        single_line_diagnostic(format_ai_diagnostic(rev_result)),
                    )
                    parsed_analysis = previous_analysis

        # Fallback: when orchestrator classification is empty, try peer consensus
        if not parsed_analysis.classification:
            fallback = _peer_consensus_fallback(all_rounds)
            if fallback:
                fallback_cls, fallback_note = fallback
                logger.warning(
                    "Orchestrator classification empty; falling back to peer consensus: %s",
                    fallback_cls,
                )
                existing_details = parsed_analysis.details or ""
                separator = "\n\n" if existing_details else ""
                update: dict[str, Any] = {
                    "classification": fallback_cls,
                    "details": f"{existing_details}{separator}\u26a0\ufe0f FALLBACK: {fallback_note}",
                }
                # Clear subtype fields incompatible with the fallback classification
                if fallback_cls != "CODE ISSUE":
                    update["code_fix"] = None
                if fallback_cls != "PRODUCT BUG":
                    update["product_bug_report"] = None
                parsed_analysis = parsed_analysis.model_copy(update=update)
            else:
                logger.error(
                    "Orchestrator classification empty and no valid peer classifications available"
                )
                existing_details = parsed_analysis.details or ""
                separator = "\n\n" if existing_details else ""
                parsed_analysis = parsed_analysis.model_copy(
                    update={
                        "details": (
                            f"{existing_details}{separator}"
                            "\u26a0\ufe0f ERROR: Orchestrator returned empty classification "
                            "and no valid peer classifications were available for fallback."
                        ),
                    }
                )

        # Build PeerDebate trail
        peer_debate = PeerDebate(
            consensus_reached=consensus_reached,
            rounds_used=rounds_used,
            max_rounds=max_rounds,
            ai_configs=[
                AiConfigEntry(
                    ai_provider=main_ai_provider,
                    ai_model=main_ai_model,
                ),
                *peer_ai_configs,
            ],
            rounds=all_rounds,
        )
    finally:
        # Clean up every peer session created across all rounds and retries
        client = get_sidecar_client()
        from rootcoz.ai_client import delete_ai_session

        for peer_sid in peer_sessions_to_cleanup:
            try:
                await delete_ai_session(client, peer_sid)
            except Exception:
                logger.debug(
                    "Failed to delete peer session %s", peer_sid, exc_info=True
                )

    # Apply analysis to all failures in the group.
    # Shared with the non-peer path: all failures share the same v2 signature
    # (that's how they were grouped), and the anchor is per failure.
    # A peer classification means the group has a diagnosis; without one the
    # row keeps the reason it has none.
    return _expand_group_to_analyses(
        error_signature,
        failures,
        parsed_analysis,
        peer_debate,
        analysis_error="" if parsed_analysis.classification else incomplete_reason,
    )
