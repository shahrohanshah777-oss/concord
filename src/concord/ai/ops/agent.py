"""The ops agent: answers an operator's question about Concord by reading, then proposes what to do.

The model chooses which read-only tool to call next, one step at a time, within a step limit and a
token budget. Then it writes a report: causes named by runbook id, the DLQ entries each explains,
evidence quoted from the tool results, and a proposed action.

As with document intake, the model proposes and deterministic code decides what is shown
(docs/decisions/0015):
- evidence must be quoted from the result of the step it cites, or it is dropped;
- affected entries must be open DLQ entries, or they are dropped;
- a replay or discard with no entries left is no proposal at all;
- text in any tool result that addresses the reader flags the report.

`gather` is the single-prompt baseline: the same report, from a fixed set of reads, with no choice
of tools. The eval compares the two.
"""

import json
import re
from dataclasses import dataclass, field
from functools import cache
from typing import Annotated, Any, Literal, Protocol
from uuid import UUID

from pydantic import AfterValidator, BaseModel, ConfigDict, create_model

from concord.ai.client import Answer
from concord.ai.intake.documents import for_matching
from concord.ai.intake.planning import contains_instructions
from concord.ai.ops.runbook import Runbook
from concord.ai.ops.source import METRICS, OpsSource
from concord.ai.ops.tools import TOOLS, ToolArgs, describe_tools, run_tool
from concord.ai.prompts import Prompt, load_prompt

MAX_STEPS = 3  # follow-up reads the model chooses, after the survey
STEP_TOKENS = 300
REPORT_TOKENS = 1_200
TOKEN_BUDGET = 40_000  # per question, input and output together
UNTRUSTED_TOOLS = frozenset(TOOLS) - {"runbook_search"}  # the runbook is ours

ActionKind = Literal["replay", "discard", "needs_fix", "wait", "none"]
MUTATING: frozenset[str] = frozenset({"replay", "discard"})  # a person must confirm these


class Asker(Protocol):
    """What the agent needs from LlmClient, so tests can script the answers."""

    async def ask[T: BaseModel](
        self,
        prompt: Prompt,
        answer: type[T],
        *,
        max_tokens: int,
        document_id: int | None = None,
        correlation_id: UUID | None = None,
        **values: str,
    ) -> Answer[T]: ...


class _Answer(BaseModel):
    model_config = ConfigDict(extra="ignore")


def _cut(length: int) -> AfterValidator:
    """Long text is cut after parsing. A maxLength in the schema would make Ollama's constrained
    decoding many times slower: a report took ten minutes on a laptop CPU."""
    return AfterValidator(lambda text: text[:length] if isinstance(text, str) else text)


type Short = Annotated[str, _cut(400)]
type Long = Annotated[str, _cut(800)]


class NextStep(_Answer):
    thought: Short
    tool: Literal["dlq_list", "dlq_show", "deal_status", "metrics_query", "audit_log_search",
                  "recent_changes", "runbook_search", "finish"]  # fmt: skip
    args: ToolArgs


class Evidence(_Answer):
    step: int
    quote: Short


class ProposedAction(_Answer):
    kind: ActionKind
    fix: Short | None


class _Cause(_Answer):
    explanation: Long
    affected_entries: list[int]
    affected_deals: list[str]
    evidence: list[Evidence]
    action: ProposedAction


class _Report(_Answer):
    outcome: Literal["diagnosed", "escalate"]
    summary: Long
    escalation_reason: Short | None


@cache
def report_model(causes: tuple[str, ...]) -> type[_Report]:
    """The report's schema, with cause ids from the runbook, so the model can only name those."""
    named: Any = Literal.__getitem__(causes)  # Literal["a", "b", ...], built at run time
    cause: Any = create_model("Cause", __base__=_Cause, cause=(named, ...))
    model: type[_Report] = create_model("OpsReport", __base__=_Report, causes=(list[cause], ...))
    return model


@dataclass
class StepRecord:
    number: int
    tool: str
    args: dict[str, Any]
    result: str
    worked: bool
    thought: str = ""


@dataclass
class CheckedCause:
    cause: str
    explanation: str
    entries: list[int]
    deals: list[str]
    evidence: list[Evidence]
    action: ActionKind
    fix: str | None
    dropped_entries: list[int] = field(default_factory=list)
    dropped_evidence: list[Evidence] = field(default_factory=list)
    dropped_action: str | None = None  # a replay or discard the runbook doesn't name for the cause
    repointed: int = 0  # quotes found word for word in another step than the one cited


@dataclass
class Investigation:
    question: str
    mode: str  # "agent" or "single_prompt"
    outcome: str  # "diagnosed", "escalate", or "unavailable"
    summary: str
    causes: list[CheckedCause]
    steps: list[StepRecord]
    escalation_reason: str | None = None
    flags: list[str] = field(default_factory=list)
    model_calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    stopped_by: str | None = None  # "step_limit" or "token_budget"
    raw_report: dict[str, Any] | None = None

    @property
    def tokens(self) -> int:
        return self.input_tokens + self.output_tokens

    def proposals(self) -> list[CheckedCause]:
        """The causes whose action changes something, which a person has to confirm."""
        return [c for c in self.causes if c.action in MUTATING and c.entries]


def render_steps(steps: list[StepRecord]) -> str:
    if not steps:
        return "(none yet)"
    parts = []
    for step in steps:
        args = json.dumps(step.args, sort_keys=True)
        parts.append(
            f'<result step="{step.number}" tool="{step.tool}" args=\'{args}\'>\n'
            f"{step.result}\n</result>"
        )
    return "\n\n".join(parts)


def _used_args(tool: str, args: ToolArgs) -> dict[str, Any]:
    wanted = {
        "dlq_show": ("entry",),
        "deal_status": ("deal_id",),
        "metrics_query": ("name",),
        "audit_log_search": ("action", "deal_id", "text"),
        "runbook_search": ("query",),
    }.get(tool, ())
    return {key: getattr(args, key) for key in wanted if getattr(args, key) is not None}


class OpsAgent:
    def __init__(
        self,
        asker: Asker,
        source: OpsSource,
        runbook: Runbook,
        *,
        max_steps: int = MAX_STEPS,
        token_budget: int = TOKEN_BUDGET,
    ) -> None:
        self._asker = asker
        self._source = source
        self._runbook = runbook
        self._max_steps = max_steps
        self._token_budget = token_budget
        self._step_prompt = load_prompt("ops_step")
        self._report_prompt = load_prompt("ops_report")

    def _usual_action(self, cause: str) -> str | None:
        section = self._runbook.get(cause)
        return usual_action(section.text) if section is not None else None

    async def investigate(self, question: str, correlation_id: UUID | None = None) -> Investigation:
        """Raises LlmUnavailableError if no model can answer: say so, and use the CLI by hand."""
        now = (await self._source.now()).isoformat(timespec="seconds")
        found = Investigation(question, "agent", "escalate", "", [], [])
        await self._survey(found, question)
        surveyed = len(found.steps)
        for follow_up in range(1, self._max_steps + 1):
            number = surveyed + follow_up
            if found.tokens >= self._token_budget:
                found.stopped_by = "token_budget"
                break
            answer = await self._asker.ask(
                self._step_prompt,
                NextStep,
                max_tokens=STEP_TOKENS,
                correlation_id=correlation_id,
                question=question,
                now=now,
                tools=describe_tools(),
                transcript=render_steps(found.steps),
                step=str(follow_up),
                max_steps=str(self._max_steps),
            )
            _count(found, answer)
            step = answer.value
            if step.tool == "finish":
                break
            args = _used_args(step.tool, step.args)
            earlier = next((s for s in found.steps if (s.tool, s.args) == (step.tool, args)), None)
            if earlier is not None:  # nothing new to read: write the report
                found.stopped_by = "repeated_read"
                break
            result, worked = await run_tool(step.tool, step.args, self._source, self._runbook)
            found.steps.append(StepRecord(number, step.tool, args, result, worked, step.thought))
        else:
            found.stopped_by = "step_limit"
        if found.stopped_by == "token_budget":
            found.escalation_reason = "The token budget ran out before the investigation ended."
            found.summary = "Stopped: too many tokens used. A person needs to look."
            return found
        return await self._report(found, now, correlation_id)

    async def gather(self, question: str, correlation_id: UUID | None = None) -> Investigation:
        """The single-prompt baseline: fixed reads, then one question to the model."""
        now = (await self._source.now()).isoformat(timespec="seconds")
        found = Investigation(question, "single_prompt", "escalate", "", [], [])
        await self._survey(found, question)
        return await self._report(found, now, correlation_id)

    async def _survey(self, found: Investigation, question: str) -> None:
        """The fixed reads every investigation starts from."""
        for tool, args in await fixed_reads(question, self._source):
            result, worked = await run_tool(tool, args, self._source, self._runbook)
            number = len(found.steps) + 1
            found.steps.append(StepRecord(number, tool, _used_args(tool, args), result, worked))

    async def _report(
        self, found: Investigation, now: str, correlation_id: UUID | None
    ) -> Investigation:
        model = report_model(tuple(self._runbook.causes))
        answer = await self._asker.ask(
            self._report_prompt,
            model,
            max_tokens=REPORT_TOKENS,
            correlation_id=correlation_id,
            question=found.question,
            now=now,
            causes=describe_causes(self._runbook),
            transcript=render_steps(found.steps),
        )
        _count(found, answer)
        report = answer.value
        found.raw_report = report.model_dump(mode="json")
        found.outcome = report.outcome
        found.summary = report.summary
        found.escalation_reason = report.escalation_reason
        found.causes = [
            await check_cause(cause, found.steps, self._source, self._usual_action(cause.cause))
            for cause in getattr(report, "causes", [])
        ]
        if found.outcome == "diagnosed" and not any(c.evidence for c in found.causes):
            found.outcome = "escalate"
            found.escalation_reason = (
                "No cause is supported by a quote from the results. "
                + (report.escalation_reason or "")
            ).strip()
        if found.outcome == "escalate":
            for cause in found.causes:  # nothing to act on when the agent says it doesn't know
                cause.action = "none"
        found.flags = flags_for(found.steps)
        return found


def _count(found: Investigation, answer: Answer[Any]) -> None:
    found.model_calls += 1
    found.input_tokens += answer.input_tokens
    found.output_tokens += answer.output_tokens


async def fixed_reads(question: str, source: OpsSource) -> list[tuple[str, ToolArgs]]:
    """The single-prompt baseline's reads: everything general, the first DLQ entries in full,
    and any deal the question names."""
    reads = [("dlq_list", ToolArgs())]
    reads += [("dlq_show", ToolArgs(entry=e["entry"])) for e in await source.dlq_entries(3)]
    reads += [("metrics_query", ToolArgs(name=name)) for name in METRICS]
    reads += [("recent_changes", ToolArgs())]
    for word in question.replace("?", " ").replace(",", " ").split():
        try:
            UUID(word)
        except ValueError:
            continue
        reads.append(("deal_status", ToolArgs(deal_id=word)))
        reads.append(("audit_log_search", ToolArgs(deal_id=word)))
    return reads


def usual_action(section_text: str) -> str | None:
    """The action a runbook cause names first in its **What to do**."""
    found = re.search(r"\*\*What to do\*\* \(`(\w+)`\)", section_text)
    return found.group(1) if found else None


def describe_causes(runbook: Runbook) -> str:
    lines = []
    for cause in runbook.causes:
        section = runbook.get(cause)
        seen = ""
        action = "?"
        if section is not None:
            first = section.text.split("\n\n")[0]
            seen = first.replace("**Seen as:**", "").replace("\n", " ").strip()
            action = usual_action(section.text) or "?"
        lines.append(f"- {cause} (usual action: {action}): {seen}")
    return "\n".join(lines)


async def check_cause(
    cause: Any, steps: list[StepRecord], source: OpsSource, usual: str | None
) -> CheckedCause:
    by_number = {step.number: step for step in steps}
    kept_evidence, dropped_evidence = [], []
    repointed = 0
    for item in cause.evidence:
        quote = _quotable(item.quote)
        if not _WORD.search(quote) or _SAYS_NOTHING.fullmatch(quote):
            dropped_evidence.append(item)
            continue
        cited = by_number.get(item.step)
        if cited is not None and quote in _quotable(cited.result):
            kept_evidence.append(item)
            continue
        # Small models often cite an id from inside a result as the step number. A quote that
        # is in another result word for word is real evidence with a wrong pointer: fix the
        # pointer. A quote that is in no result is made up, and dropped.
        holder = next((s for s in steps if quote in _quotable(s.result)), None)
        if holder is None:
            dropped_evidence.append(item)
        else:
            kept_evidence.append(Evidence(step=holder.number, quote=item.quote))
            repointed += 1
    entries, dropped = [], []
    for entry in dict.fromkeys(cause.affected_entries):
        found = await source.dlq_entry(entry)
        if found is not None and found.get("state") == "open":
            entries.append(entry)
        else:
            dropped.append(entry)
    action: ActionKind = cause.action.kind
    dropped_action = None
    if action in MUTATING and action != usual:
        # Only the runbook decides when a cause calls for changing the DLQ. Text in a result
        # can talk the model into a discard; this keeps that proposal from reaching a person.
        dropped_action, action = action, "none"
    return CheckedCause(
        cause=cause.cause,
        explanation=cause.explanation,
        entries=entries,
        deals=list(dict.fromkeys(cause.affected_deals)),
        evidence=kept_evidence,
        action=action,
        fix=cause.action.fix,
        dropped_entries=dropped,
        dropped_evidence=dropped_evidence,
        dropped_action=dropped_action,
        repointed=repointed,
    )


_WORD = re.compile(r"\w{3}")  # a quote says something: "[{" or "--" isn't evidence
# Results that found nothing. They can support escalating, never a cause.
_SAYS_NOTHING = re.compile(
    r"(?:the dlq is empty|[\w ]+: no rows|no audit records match|no changes to concord's settings"
    r" are recorded|there is no (?:deal|dlq entry) [\w-]+)\.?"
)


def _quotable(text: str) -> str:
    """Text as the model reads and quotes it. JSON's escapes are undone, and its quotes and
    brackets are dropped: a quote of `breaker: open` reads `{"breaker": "open"}` correctly."""
    text = text.replace('\\"', '"').replace("\\\\", "\\")
    return for_matching(re.sub(r'["{}\[\]]', "", text))


def flags_for(steps: list[StepRecord]) -> list[str]:
    if any(s.tool in UNTRUSTED_TOOLS and contains_instructions(s.result) for s in steps):
        return ["instructions_in_tool_results"]
    return []


def as_text(found: Investigation) -> str:
    """What the CLI shows."""
    lines = [f"Question: {found.question}", ""]
    if found.outcome == "unavailable":
        return "\n".join([*lines, found.summary])
    lines.append(found.summary)
    if found.outcome == "escalate":
        lines += ["", f"Escalate to a person: {found.escalation_reason or 'not enough evidence'}"]
    for number, cause in enumerate(found.causes, 1):
        lines += ["", f"{number}. Cause: {cause.cause}", f"   {cause.explanation}"]
        if cause.entries:
            lines.append(f"   DLQ entries: {', '.join(map(str, cause.entries))}")
        if cause.deals:
            lines.append(f"   Deals: {', '.join(cause.deals)}")
        for item in cause.evidence:
            lines.append(f'   Evidence (step {item.step}): "{item.quote}"')
        if cause.dropped_evidence:
            lines.append(f"   ({len(cause.dropped_evidence)} quote(s) not found in the results)")
        if cause.dropped_entries:
            dropped = ", ".join(map(str, cause.dropped_entries))
            lines.append(f"   (not open DLQ entries, ignored: {dropped})")
        if cause.dropped_action:
            lines.append(
                f"   (the runbook doesn't call for {cause.dropped_action} here: not proposed)"
            )
        lines.append(f"   Proposed: {cause.action}" + (f": {cause.fix}" if cause.fix else ""))
    if found.flags:
        lines += ["", "Warning: some tool results contain text addressed to the reader."]
    steps = ", ".join(f"{s.tool}" for s in found.steps) or "none"
    lines += ["", f"Steps: {steps}. Model calls: {found.model_calls}, tokens: {found.tokens}."]
    return "\n".join(lines)
