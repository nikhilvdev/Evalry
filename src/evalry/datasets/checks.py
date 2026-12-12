"""Dataset quality checks (plan §5 B), run on every new version before anyone can approve it.

Checks run on the FULL version (held-out items included) while it is being created, because the API role can never read
held-out items back. A finding therefore never quotes content: it names the item id, the kind of problem and where (field and
line), so a report can be shown to anyone who may read the dataset without leaking a held-out item or the value of a secret.
A secret's fingerprint is not printed either: a short hash of a low-entropy value such as a social security number is guessable.

A check that cannot run says so (``not_run`` with the reason) instead of passing. Approval is refused while any check failed or a
required check did not run; see ``CheckReport.blockers``.
"""

import json
import re
from collections import Counter, defaultdict
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from evalry.datasets import CodeTaskContent, DatasetItem, DatasetVersion, TextLabelContent

CheckId = Literal[
    "schema", "duplicates", "secrets_pii", "label_consistency", "reference_validation", "contamination",
    "drift_saturation",
]  # fmt: skip
Status = Literal["passed", "failed", "not_run", "not_applicable"]
Severity = Literal["error", "warning"]

# Must have run (and not failed) before approval. Contamination and drift are reported but cannot block yet: contamination needs
# a corpus the operator chooses (open decision), drift needs scores from real runs.
REQUIRED: frozenset[CheckId] = frozenset({"schema", "duplicates", "secrets_pii", "label_consistency"})
REQUIRED_WHEN_APPLICABLE: frozenset[CheckId] = frozenset({"reference_validation"})

CodeRunner = Callable[[str, str], bool]
"""(code, tests) -> True when the tests pass. Production wiring runs it in the sandbox; tests inject a fake."""


class SandboxUnavailable(Exception):
    """The sandbox itself could not run (Docker is down, a container would not start), so there is no verdict about the item.

    A runner raises this instead of returning False. It is never turned into a finding: dataset versions are immutable, so
    recording "the reference fails" because Docker hiccuped would leave the version unapprovable for good. The check stops and
    the caller leaves the work pending to be retried."""


class _Frozen(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class CheckFinding(_Frozen):
    check: CheckId
    severity: Severity
    item_id: str | None = None
    message: str = Field(max_length=500, description="Never contains item content or a matched value.")


class CheckResult(_Frozen):
    check: CheckId
    status: Status
    reason: str = ""
    findings: list[CheckFinding] = Field(default_factory=list)


class CheckReport(_Frozen):
    dataset_id: str
    version: str
    content_hash: str
    ran_at: datetime
    ran_by: str = Field(
        default="api",
        description="Who produced this report: 'api' when the version was created, or a worker's name when it ran the sandbox checks.",
    )
    results: list[CheckResult]

    def errors(self) -> list[CheckFinding]:
        return [f for r in self.results for f in r.findings if f.severity == "error"]

    def blockers(self) -> list[str]:
        """Why this version cannot be approved yet; empty when it can."""
        out: list[str] = []
        for r in self.results:
            if r.status == "failed":
                n = sum(1 for f in r.findings if f.severity == "error")
                out.append(f"{r.check} failed with {n} error{'s' if n != 1 else ''}")
            elif r.status == "not_run" and (r.check in REQUIRED or r.check in REQUIRED_WHEN_APPLICABLE):
                out.append(f"{r.check} did not run: {r.reason}")
        return out


@dataclass(frozen=True)
class CheckConfig:
    runner: CodeRunner | None = None
    contamination_corpus: tuple[tuple[str, str], ...] = ()  # (source, text) of known public benchmark items
    near_duplicate_threshold: float = 0.9  # Jaccard overlap of 3-word shingles
    contamination_threshold: float = 0.8  # share of an item's shingles found in one known source
    max_item_bytes: int = 256_000


# -- text helpers ---------------------------------------------------------------------------------------------------------


def _leaves(obj: Any, path: str) -> Iterator[tuple[str, str]]:
    """Every string in a JSON value with its path, in a stable order."""
    if isinstance(obj, str):
        yield path, obj
    elif isinstance(obj, dict):
        for k in sorted(obj):
            yield from _leaves(obj[k], f"{path}.{k}")
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            yield from _leaves(v, f"{path}[{i}]")


def _fields(item: DatasetItem) -> dict[str, Any]:
    """The item's content as plain JSON without its ``kind`` tag, which is not text a reader or a scanner cares about."""
    return {k: v for k, v in item.content.model_dump(mode="json").items() if k != "kind"}


def item_text(item: DatasetItem) -> str:
    return "\n".join(t for _, t in _leaves(_fields(item), "content"))


def _words(text: str) -> list[str]:
    return text.lower().split()


def _shingles(text: str, k: int = 3) -> frozenset[int]:
    w = _words(text)
    if not w:
        return frozenset()
    if len(w) < k:
        return frozenset({hash(tuple(w))})
    return frozenset(hash(tuple(w[i : i + k])) for i in range(len(w) - k + 1))


def _near_pairs(texts: dict[str, str], threshold: float) -> list[tuple[str, str, float]]:
    """Pairs of ids whose shingle sets overlap at least ``threshold`` (Jaccard), found through an inverted index so unrelated
    items are never compared. shortcut: exact shingles, fine to a few thousand items; MinHash/LSH beyond that."""
    sets = {i: _shingles(t) for i, t in texts.items()}
    index: dict[int, list[str]] = defaultdict(list)
    for i, s in sets.items():
        for h in s:
            index[h].append(i)
    out: list[tuple[str, str, float]] = []
    for a in sorted(sets):
        shared: Counter[str] = Counter()
        for h in sets[a]:
            for b in index[h]:
                if b > a:
                    shared[b] += 1
        for b, n in shared.items():
            j = n / (len(sets[a]) + len(sets[b]) - n)
            if j >= threshold:
                out.append((a, b, j))
    return sorted(out)


def _result(check: CheckId, findings: list[CheckFinding]) -> CheckResult:
    failed = any(f.severity == "error" for f in findings)
    return CheckResult(check=check, status="failed" if failed else "passed", findings=findings)


# -- the checks -----------------------------------------------------------------------------------------------------------


def check_schema(v: DatasetVersion, cfg: CheckConfig) -> CheckResult:
    """Malformed or unreadable items: ids, tags and provenance are validated on creation, this checks the content."""
    out: list[CheckFinding] = []

    def bad(item: DatasetItem, msg: str, severity: Severity = "error") -> None:
        out.append(CheckFinding(check="schema", severity=severity, item_id=item.id, message=msg))

    for it in (
        v.items
    ):  # shapes and types are enforced by the content models on creation; these are what they cannot say
        c = _fields(it)
        if isinstance(it.content, CodeTaskContent | TextLabelContent) and not it.content.prompt.strip():
            bad(it, "content.prompt is blank")
        if len(json.dumps(c)) > cfg.max_item_bytes:
            bad(it, f"content is larger than {cfg.max_item_bytes} bytes")
        if any("\x00" in t for _, t in _leaves(c, "content")):
            bad(it, "content contains a NUL character")
        if it.provenance.licence.lower() == "unknown" and not it.provenance.synthetic:
            bad(it, "licence is unknown for a non-synthetic item: confirm the licence before use", "warning")
    return _result("schema", out)


def check_duplicates(v: DatasetVersion, cfg: CheckConfig) -> CheckResult:
    """Repeated items inflate scores; a held-out item that repeats a visible one defeats the held-out set."""
    out: list[CheckFinding] = []
    texts = {i.id: " ".join(_words(item_text(i))) for i in v.items}
    by_id = {i.id: i for i in v.items}
    seen: dict[str, str] = {}
    exact: set[tuple[str, str]] = set()
    for i in v.items:
        first = seen.setdefault(texts[i.id], i.id)
        if first != i.id and texts[i.id]:
            exact.add((first, i.id))
            out.append(
                CheckFinding(
                    check="duplicates", severity="error", item_id=i.id, message=f"identical to item {first}"
                )
            )
    for a, b, j in _near_pairs({k: t for k, t in texts.items() if t}, cfg.near_duplicate_threshold):
        if (a, b) in exact or (b, a) in exact:
            continue
        leak = (by_id[a].split == "held_out") != (by_id[b].split == "held_out")
        out.append(
            CheckFinding(
                check="duplicates", severity="error" if leak else "warning", item_id=b,
                message=f"{round(j * 100)}% overlap with item {a}"
                + ("; one is held out, so the held-out set is no longer independent" if leak else ""),
            )
        )  # fmt: skip
    return _result("duplicates", out)


def _luhn(digits: str) -> bool:
    total = 0
    for i, ch in enumerate(reversed(digits)):
        d = int(ch)
        if i % 2:
            d = d * 2 - 9 if d > 4 else d * 2
        total += d
    return total % 10 == 0


_EXAMPLE_DOMAINS = ("example.com", "example.org", "example.net", "localhost")
_EXAMPLE_TLDS = (".invalid", ".test", ".example", ".localhost")
_SECRETS: list[tuple[str, re.Pattern[str], Severity]] = [
    ("AWS access key", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"), "error"),
    ("private key block", re.compile(r"-----BEGIN (?:[A-Z]+ )?PRIVATE KEY-----"), "error"),
    ("GitHub token", re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{36,}|github_pat_[A-Za-z0-9_]{22,})\b"), "error"),
    ("Slack token", re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}\b"), "error"),
    ("API key (sk-)", re.compile(r"\bsk-[A-Za-z0-9_-]{20,}\b"), "error"),
    ("JWT", re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b"), "error"),
    (
        "possible hard-coded secret",
        re.compile(r"(?i)\b(?:api[_-]?key|secret|passwd|password|token)\b\s*[:=]\s*['\"]?[A-Za-z0-9/+_\-]{16,}"),
        "warning",
    ),
]  # fmt: skip
_SSN = re.compile(r"(?<![\d-])(?!000|666|9\d\d)\d{3}-(?!00)\d{2}-(?!0000)\d{4}(?![\d-])")
_CARD = re.compile(r"(?<![\d-])(?:\d[ -]?){12,18}\d(?![\d-])")
_EMAIL = re.compile(r"\b[A-Za-z0-9._%+-]+@([A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,})\b")
_PHONE = re.compile(r"(?<![\d-])(?:\+\d{1,3}[ .-]?)?\(?\d{3}\)?[ .-]\d{3}[ .-]\d{4}(?![\d-])")


def check_secrets_pii(v: DatasetVersion, cfg: CheckConfig) -> CheckResult:
    """Keys, credentials and personal data inside tasks. Production data never belongs in a dataset (plan §5)."""
    out: list[CheckFinding] = []
    for it in v.items:
        for path, text in _leaves(_fields(it), "content"):
            hits: list[tuple[str, re.Match[str], Severity]] = []
            for name, pat, sev in _SECRETS:
                hits += [(name, m, sev) for m in pat.finditer(text)]
            hits += [("social security number", m, "error") for m in _SSN.finditer(text)]
            hits += [
                ("payment card number", m, "error")
                for m in _CARD.finditer(text)
                if 13 <= len(re.sub(r"\D", "", m.group())) <= 19 and _luhn(re.sub(r"\D", "", m.group()))
            ]
            for m in _EMAIL.finditer(text):
                domain = m.group(1).lower()
                if domain not in _EXAMPLE_DOMAINS and not domain.endswith(_EXAMPLE_TLDS):
                    hits.append(("email address", m, "warning" if it.provenance.synthetic else "error"))
            hits += [("phone number", m, "warning") for m in _PHONE.finditer(text)]
            for kind, m, severity in hits:
                line = text.count("\n", 0, m.start()) + 1  # where, never what
                out.append(
                    CheckFinding(
                        check="secrets_pii",
                        severity=severity,
                        item_id=it.id,
                        message=f"{kind} in {path}, line {line}",
                    )
                )
    return _result("secrets_pii", out)


def check_label_consistency(v: DatasetVersion, cfg: CheckConfig) -> CheckResult:
    """Near-identical items must carry the same label; conflicting labels make both unusable as ground truth."""
    items = {i.id: i for i in v.items if isinstance(i.content, TextLabelContent)}
    labelled = {k: i.content.label for k, i in items.items() if isinstance(i.content, TextLabelContent)}
    if not labelled:
        return CheckResult(check="label_consistency", status="not_applicable", reason="no item has a label")
    texts = {k: " ".join(_words(item_text(i))) for k, i in items.items()}
    out = [
        CheckFinding(
            check="label_consistency", severity="error", item_id=b,
            message=f"near-identical to item {a} ({round(j * 100)}% overlap) but labelled differently",
        )
        for a, b, j in _near_pairs({k: t for k, t in texts.items() if t}, cfg.near_duplicate_threshold)
        if labelled[a] != labelled[b]
    ]  # fmt: skip
    return _result("label_consistency", out)


def check_reference_validation(v: DatasetVersion, cfg: CheckConfig) -> CheckResult:
    """A task is only usable if its reference solution passes its tests and its stub fails them."""
    todo = [(i, i.content) for i in v.items if isinstance(i.content, CodeTaskContent) and i.content.tests]
    if not todo:
        return CheckResult(check="reference_validation", status="not_applicable", reason="no item has tests")
    if cfg.runner is None:
        return CheckResult(
            check="reference_validation", status="not_run",
            reason="a worker with the sandbox runs it (evalry dataset-validate); the version cannot be approved until it has",
        )  # fmt: skip
    out: list[CheckFinding] = []

    def finding(item: DatasetItem, msg: str, severity: Severity = "error") -> None:
        out.append(
            CheckFinding(check="reference_validation", severity=severity, item_id=item.id, message=msg)
        )

    def passes(item: DatasetItem, tests: str, code: str, label: str) -> bool | None:
        assert cfg.runner is not None
        try:
            return cfg.runner(code, tests)
        except SandboxUnavailable:
            raise  # no verdict about the item: the caller retries later (see SandboxUnavailable)
        except Exception as e:  # noqa: BLE001 (a broken runner must become a finding, not a pass or a crash)
            finding(item, f"the sandbox could not run the {label}: {type(e).__name__}")
            return None

    for it, c in todo:
        assert c.tests  # todo only holds tasks that have tests
        if not c.reference or not c.reference.strip():
            finding(it, "has tests but no reference solution, so it cannot be validated", "warning")
            continue
        if passes(it, c.tests, c.reference, "reference solution") is False:
            finding(it, "the reference solution fails its own tests")
        if c.stub and passes(it, c.tests, c.stub, "stub") is True:
            finding(it, "the stub passes the tests, so the tests do not check anything")
    return _result("reference_validation", out)


def check_contamination(v: DatasetVersion, cfg: CheckConfig) -> CheckResult:
    """Items that match public benchmark text measure memorisation, not ability."""
    if not cfg.contamination_corpus:
        return CheckResult(
            check="contamination", status="not_run",
            reason="no contamination corpus is configured (set EVALRY_CONTAMINATION_CORPUS to a JSONL file of known items)",
        )  # fmt: skip
    index: dict[int, list[int]] = defaultdict(list)
    for n, (_, text) in enumerate(cfg.contamination_corpus):
        for h in _shingles(text):
            index[h].append(n)
    out: list[CheckFinding] = []
    for it in v.items:
        mine = _shingles(item_text(it))
        if len(mine) < 5:
            continue  # too short to say anything
        shared: Counter[int] = Counter(n for h in mine for n in index.get(h, ()))
        if shared:
            n, count = shared.most_common(1)[0]
            if count / len(mine) >= cfg.contamination_threshold:
                src = cfg.contamination_corpus[n][0]
                out.append(
                    CheckFinding(
                        check="contamination", severity="error", item_id=it.id,
                        message=f"{round(count / len(mine) * 100)}% of its text appears in known source {src!r}",
                    )
                )  # fmt: skip
    return _result("contamination", out)


def load_corpus(path: Path) -> tuple[tuple[str, str], ...]:
    """Read a JSONL file of {"source": ..., "text": ...} lines: known public benchmark items to screen against."""
    out: list[tuple[str, str]] = []
    for n, line in enumerate(path.read_text().splitlines(), 1):
        if not line.strip():
            continue
        try:
            row = json.loads(line)
            source, text = row["source"], row["text"]
        except (ValueError, KeyError, TypeError) as e:
            raise ValueError(
                f"{path} line {n} is not a JSON object with 'source' and 'text'. Fix or remove that line."
            ) from e
        if not isinstance(source, str) or not isinstance(text, str):
            raise ValueError(f"{path} line {n}: 'source' and 'text' must be strings.")  # noqa: TRY004 (bad data, like the other cases)
        out.append((source, text))
    return tuple(out)


def check_drift_saturation(v: DatasetVersion, cfg: CheckConfig) -> CheckResult:
    return CheckResult(
        check="drift_saturation", status="not_run",
        reason="needs scores from real runs; it is evaluated on run history, not when a version is created",
    )  # fmt: skip


def run_checks(v: DatasetVersion, cfg: CheckConfig | None = None, now: datetime | None = None) -> CheckReport:
    """Run every check on a full version. Never raises for bad data: problems become findings."""
    cfg = cfg or CheckConfig()
    return CheckReport(
        dataset_id=v.dataset_id, version=v.version, content_hash=v.content_hash, ran_at=now or datetime.now(UTC),
        results=[
            check_schema(v, cfg), check_duplicates(v, cfg), check_secrets_pii(v, cfg), check_label_consistency(v, cfg),
            check_reference_validation(v, cfg), check_contamination(v, cfg), check_drift_saturation(v, cfg),
        ],
    )  # fmt: skip
