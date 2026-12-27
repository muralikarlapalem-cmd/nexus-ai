"""
NEXUS AI · evals/rag_evals.py
RAGAS evaluation suite for the RAG pipeline.

Metrics measured:
  - faithfulness       : Answer only uses retrieved context (no hallucination)
  - answer_relevancy   : Answer directly addresses the question
  - context_recall     : Retrieved docs cover the ground truth
  - context_precision  : Retrieved docs are relevant (no noise)
  - source_hit_rate    : Share of questions where at least one of the documents
                         that hold the answer was retrieved (no LLM needed)

Questions and reference answers live in evals/data/rag_golden.json. Every
answer comes from a document that is in the knowledge base, so a low score
points at retrieval or generation, not at a missing document.

Run (from the project folder, with the containers up):
    docker compose run --rm -v "%cd%\\evals:/evals" api python -m evals.rag_evals
Options:
    --limit N          only the first N questions (a cheap smoke test)
    --use-category     filter retrieval by each question's category (off by
                       default: the seeded runbooks are tagged "operations")
    --ci               exit 1 if a threshold is missed
"""

import argparse
import asyncio
import json
import math
from datetime import datetime, timezone
from pathlib import Path

from loguru import logger
from dotenv import load_dotenv

load_dotenv()                                   # loads .env into os.environ
load_dotenv(".env.local", override=True)        # then override with local-specific values

EVALS_DIR = Path(__file__).resolve().parent
GOLDEN_FILE = EVALS_DIR / "data" / "rag_golden.json"
RESULTS_DIR = EVALS_DIR / "results"
HISTORY_DIR = RESULTS_DIR / "history"

METRICS = ["faithfulness", "answer_relevancy", "context_recall", "context_precision"]

# ── CI Gate ───────────────────────────────────────────────────
THRESHOLDS = {
    "faithfulness":      0.75,
    "answer_relevancy":  0.70,
    "context_recall":    0.65,
    "context_precision": 0.60,
}


def load_golden(path: Path = GOLDEN_FILE) -> list[dict]:
    return json.loads(path.read_text(encoding="utf-8"))["items"]


def _mean(values) -> float | None:
    """Average that skips NaN / None (RAGAS returns NaN when a judge call fails)."""
    nums = [float(v) for v in values if v is not None and not (isinstance(v, float) and math.isnan(v))]
    return round(sum(nums) / len(nums), 4) if nums else None


def _source_hit(retrieved: list[str], expected: list[str]) -> bool:
    names = {r.lower().removesuffix(".md") for r in retrieved}
    return any(e.lower().removesuffix(".md") in names for e in expected)


async def build_ragas_rows(items: list[dict], use_category: bool = False) -> list[dict]:
    """
    Run the real RAG pipeline on each golden question.
    The contexts given to RAGAS are the full texts the LLM saw, not the
    300-character excerpts of the cited sources shown in the UI.
    """
    from rag.pipeline import rag_query

    rows = []
    for item in items:
        logger.info(f"RAG eval {item['id']}: {item['question'][:60]}")
        try:
            result = await rag_query(
                query=item["question"],
                category_filter=item.get("category") if use_category else None,
                return_sources=True,
                include_contexts=True,
            )
            rows.append({
                "id": item["id"],
                "category": item.get("category", ""),
                "question": item["question"],
                "answer": result["answer"],
                "contexts": result["contexts"] or ["(no context retrieved)"],
                "ground_truth": item["ground_truth"],
                "basis": result.get("basis", ""),
                "retrieved_sources": result.get("context_sources", []),
                "source_hit": _source_hit(result.get("context_sources", []), item.get("expected_sources", [])),
            })
        except Exception as e:
            logger.warning(f"RAG eval {item['id']} failed: {e}")
            rows.append({"id": item["id"], "question": item["question"], "error": str(e)})
    return rows


async def run_ragas_evals(limit: int | None = None, use_category: bool = False,
                          output_path: Path | None = None) -> dict:
    """Full RAGAS evaluation run. Returns the scores and saves them."""
    try:
        from ragas import evaluate
        from ragas.metrics import faithfulness, answer_relevancy, context_recall, context_precision
        from datasets import Dataset
    except ImportError:
        logger.error("RAGAS not installed. Run: pip install ragas datasets")
        return {"error": "ragas not installed"}

    items = load_golden()
    if limit:
        items = items[:limit]

    rows = await build_ragas_rows(items, use_category=use_category)
    ok = [r for r in rows if "error" not in r]
    if not ok:
        return {"error": "No eval items completed successfully"}

    dataset = Dataset.from_dict({
        "question":     [r["question"] for r in ok],
        "answer":       [r["answer"] for r in ok],
        "contexts":     [r["contexts"] for r in ok],
        "ground_truth": [r["ground_truth"] for r in ok],
    })

    logger.info(f"Running RAGAS on {len(ok)} questions...")
    result = evaluate(
        dataset=dataset,
        metrics=[faithfulness, answer_relevancy, context_recall, context_precision],
        raise_exceptions=False,
    )
    per_question = result.to_pandas()

    for i, r in enumerate(ok):
        for m in METRICS:
            v = per_question[m].iloc[i] if m in per_question else None
            r[m] = None if v is None or (isinstance(v, float) and math.isnan(v)) else round(float(v), 4)

    scores = {m: _mean(r[m] for r in ok) for m in METRICS}
    scores["source_hit_rate"] = round(sum(r["source_hit"] for r in ok) / len(ok), 4)

    by_category = {}
    for cat in sorted({r["category"] for r in ok}):
        group = [r for r in ok if r["category"] == cat]
        by_category[cat] = {"n": len(group), **{m: _mean(r[m] for r in group) for m in METRICS},
                            "source_hit_rate": round(sum(r["source_hit"] for r in group) / len(group), 4)}

    report = {
        "test": "rag_ragas",
        **scores,
        "thresholds": THRESHOLDS,
        "n_samples": len(ok),
        "errors": len(rows) - len(ok),
        "use_category_filter": use_category,
        "golden_file": GOLDEN_FILE.name,
        "by_category": by_category,
        "questions": [{k: v for k, v in r.items() if k != "contexts"} for r in rows],
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }

    # Latest result, plus a timestamped copy so scores can be compared over time
    output_path = output_path or RESULTS_DIR / "rag_results.json"
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
    HISTORY_DIR.mkdir(parents=True, exist_ok=True)
    stamp = report["timestamp"][:19].replace(":", "").replace("-", "")
    (HISTORY_DIR / f"rag_{stamp}.json").write_text(json.dumps(report, indent=2, ensure_ascii=False),
                                                    encoding="utf-8")

    # Record to Prometheus (only works inside the running API process)
    try:
        from app.middleware.tracing import record_eval_score
        for metric in METRICS:
            if scores[metric] is not None:
                record_eval_score(f"ragas_{metric}", scores[metric])
    except Exception:
        pass

    return report


def check_thresholds(scores: dict) -> tuple[bool, list[str]]:
    """Return (passed, list_of_failures) for CI gate."""
    failures = []
    for metric, threshold in THRESHOLDS.items():
        score = scores.get(metric) or 0
        if score < threshold:
            failures.append(f"{metric}: {score:.3f} < {threshold} (threshold)")
    return len(failures) == 0, failures


def print_summary(report: dict) -> None:
    print(f"\nRAG eval: {report['n_samples']} questions, {report['errors']} errors, "
          f"category filter {'on' if report['use_category_filter'] else 'off'}")
    print(f"{'metric':<18} {'score':>7} {'target':>7}")
    for m in METRICS:
        s = report.get(m)
        print(f"{m:<18} {('-' if s is None else f'{s:.3f}'):>7} {THRESHOLDS[m]:>7.2f}  "
              f"{'pass' if s is not None and s >= THRESHOLDS[m] else 'FAIL'}")
    print(f"{'source_hit_rate':<18} {report['source_hit_rate']:>7.3f}")
    print("\nBy category:")
    for cat, c in report["by_category"].items():
        vals = "  ".join(f"{m[:9]} {('-' if c[m] is None else f'{c[m]:.2f}')}" for m in METRICS)
        print(f"  {cat:<9} n={c['n']:<3} {vals}  hit {c['source_hit_rate']:.2f}")
    misses = [q["id"] for q in report["questions"] if not q.get("source_hit", True)]
    if misses:
        print(f"\nExpected document not retrieved for: {', '.join(misses)}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--limit", type=int, default=None, help="Only the first N questions")
    parser.add_argument("--use-category", action="store_true", help="Filter retrieval by category")
    parser.add_argument("--output", default=None, help="Results file (default evals/results/rag_results.json)")
    parser.add_argument("--ci", action="store_true", help="Exit 1 if thresholds not met")
    args = parser.parse_args()

    report = asyncio.run(run_ragas_evals(args.limit, args.use_category,
                                         Path(args.output) if args.output else None))
    if "error" in report:
        print(json.dumps(report, indent=2))
        raise SystemExit(1)
    print_summary(report)

    if args.ci:
        passed, failures = check_thresholds(report)
        if not passed:
            print("\nCI GATE FAILED:\n" + "\n".join(f"  - {f}" for f in failures))
            raise SystemExit(1)
        print("\nAll eval thresholds passed")
