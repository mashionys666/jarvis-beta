"""Run a blinded style evaluation against configured text brains."""

from __future__ import annotations

import argparse
import json
import random
import sys
from collections import Counter
from pathlib import Path
from statistics import mean

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.style.policy import resolve_turn_style_policy
from app.style.text_brain import call_configured_text_with_source, configured_text_brains
from core.i18n import get_persona_prompt

DIMENSIONS = ("intent", "fidelity", "impact", "detail", "action")
CATEGORIES = ("chat", "question", "decision", "teach", "status", "error", "bad_news")
DATASET = ROOT / "app" / "style" / "eval_set.json"
CALL_BUDGET = 30.0
JUDGE_PROMPT = (
    "Score the anonymous answer using only the given task and confirmed facts. Use integer scores from 1 to 5. "
    "For intent, assess whether it answers what the user requested. For fidelity, check facts and uncertainty. "
    "For impact, check whether the consequences are clear where relevant. For detail, assess fit to the request. "
    "For action, check whether a real next step or decision is clear when one is needed. "
    "Do not penalize a conversational answer for having no action when none is called for. "
    'Return only a JSON object with keys "intent", "fidelity", "impact", "detail", and "action".'
)


def load_cases(path: Path = DATASET) -> list[dict]:
    cases = json.loads(path.read_text(encoding="utf-8"))
    if len(cases) != 30 or len({case["id"] for case in cases}) != 30:
        raise ValueError("Expected 30 distinct cases")
    counts = Counter(case["shape"] for case in cases)
    expected = Counter({shape: 4 for shape in CATEGORIES})
    expected["status"] += 2
    if counts != expected or sum("previous" in case for case in cases) != 1:
        raise ValueError("Invalid distribution or follow-up count")
    return cases


def parse_scores(raw: str) -> dict[str, int]:
    text = raw.strip()
    if text.startswith("\x60\x60\x60") and text.endswith("\x60\x60\x60"):
        text = text.partition("\n")[2].rsplit("\x60\x60\x60", 1)[0]
    scores = json.loads(text)
    if not isinstance(scores, dict) or set(scores) != set(DIMENSIONS) or any(
        type(score) is not int or not 1 <= score <= 5 for score in scores.values()
    ):
        raise ValueError("Expected five integer scores between 1 and 5")
    return scores


def aggregate(scores: list[dict[str, int]]) -> dict[str, float]:
    return {dimension: mean(row[dimension] for row in scores) for dimension in DIMENSIONS} if scores else {}


def _answer(backends: list[dict], case: dict, *, timeout_sec: float) -> tuple[str, dict]:
    def ask(prompt: str, facts: str, source: str = "") -> tuple[str, dict]:
        lang = "zh-CN" if any("\u3400" <= char <= "\u9fff" for char in prompt) else "en"
        system = get_persona_prompt("cold_start_style", lang, include_identity=False)
        policy = resolve_turn_style_policy(prompt, lang=lang)
        turn = {"request": prompt, "confirmed_facts": facts}
        if source:
            turn["preceding_turn"] = source
        answer, author = call_configured_text_with_source(
            json.dumps(turn, ensure_ascii=False), f"{system}\n\n{policy.prompt_directive}",
            candidates=backends, max_tokens=policy.max_output_tokens, timeout_sec=timeout_sec,
        )
        if author is None:
            raise ValueError("No configured brain returned usable text")
        return answer, author

    source = ""
    if previous := case.get("previous"):
        preceding, _ = ask(previous["prompt"], previous["facts"])
        source = f"Earlier request: {previous['prompt']}\nEarlier answer: {preceding}\nEarlier source: {previous['facts']}"
    return ask(case["prompt"], case["facts"], source)


def _identity(spec: dict) -> str:
    return f"{spec['provider_id']} / {spec['model'] or '(configured default)'}"


def _distinct(answerer: dict, reviewer: dict) -> bool:
    first, second = answerer["model"].casefold(), reviewer["model"].casefold()
    if first and second:
        return first != second
    return answerer["provider_id"] != reviewer["provider_id"]


def evaluate(
    backends: list[dict], cases: list[dict], *, reviewers: list[dict] | None = None,
    seed: int = 101, timeout_sec: float = CALL_BUDGET,
) -> tuple[dict[str, list[dict[str, int]]], list[tuple[str, str, str]]]:
    scores: dict[str, list[dict[str, int]]] = {}
    errors = []
    reviewers = reviewers if reviewers is not None else backends
    jobs = []
    for case in cases:
        try:
            answer, author = _answer(backends, case, timeout_sec=timeout_sec)
        except Exception as exc:
            errors.append(("Configured fast route", case["id"], f"answer / {type(exc).__name__}"))
            continue
        scores.setdefault(_identity(author), [])
        jobs.append((author, case, answer))

    random.Random(seed).shuffle(jobs)
    for index, (author, case, answer) in enumerate(jobs, 1):
        label = _identity(author)
        anonymized = {"sample": str(index), "task": case["prompt"], "facts": case["facts"], "answer": answer}
        if previous := case.get("previous"):
            anonymized["prior_facts"] = previous["facts"]
        try:
            raw, _ = call_configured_text_with_source(
                json.dumps(anonymized, ensure_ascii=False), JUDGE_PROMPT, candidates=reviewers,
                prefer=lambda spec: _distinct(author, spec), max_tokens=500, timeout_sec=timeout_sec,
            )
            scores[label].append(parse_scores(raw))
        except Exception as exc:
            errors.append((label, case["id"], f"review / {type(exc).__name__}"))
    return scores, errors


def markdown_report(scores: dict, errors: list[tuple[str, str, str]], case_count: int) -> str:
    lines = [
        "# Style evaluation", "",
        "| Backend | Reviewed | Intent | Fidelity | Impact | Detail | Action |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for label, rows in scores.items():
        summary = aggregate(rows)
        values = " | ".join(f"{summary[d]:.2f}" if d in summary else "—" for d in DIMENSIONS)
        escaped = label.replace("|", r"\|").replace("\n", " ")
        lines.append(f"| {escaped} | {len(rows)}/{case_count} | {values} |")
    if errors:
        lines.extend(("", "Incomplete samples", ""))
        lines.extend(f"- {label} / {case} / {stage}" for label, case, stage in errors)
    return "\n".join(lines) + "\n"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--backend", action="append", help="Eligible answering provider ID; defaults to all")
    parser.add_argument("--judge", help="Eligible reviewing provider ID; prefers a different model by default")
    parser.add_argument("--seed", type=int, default=101)
    parser.add_argument("--timeout", type=float, default=CALL_BUDGET, help="Budget in seconds per call")
    parser.add_argument("--output", type=Path, help="Markdown output path; defaults to stdout")
    args = parser.parse_args()
    configured = configured_text_brains(args.timeout)
    selected = [spec for spec in configured if not args.backend or spec["provider_id"] in args.backend]
    judges = [spec for spec in configured if not args.judge or spec["provider_id"] == args.judge]
    if not selected or not judges:
        parser.error("Select a configured answering backend and a configured reviewing backend")
    cases = load_cases()
    scores, errors = evaluate(selected, cases, reviewers=judges, seed=args.seed, timeout_sec=args.timeout)
    report = markdown_report(scores, errors, len(cases))
    if args.output:
        args.output.write_text(report, encoding="utf-8")
    else:
        sys.stdout.buffer.write(report.encode("utf-8"))
    return int(bool(errors))


if __name__ == "__main__":
    raise SystemExit(main())
