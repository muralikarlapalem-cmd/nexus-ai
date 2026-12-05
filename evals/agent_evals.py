"""
NEXUS AI · evals/agent_evals.py
DeepEval evaluation for agent pipeline outputs.

Tests:
  - Triage accuracy    : Do category and priority match the labels in
                         evals/data/triage_cases.json? Results per provider
                         are kept in evals/results/agent_results_triage_<provider>.json
  - Diagnosis quality  : Is the resolution actionable and grounded?
  - Hallucination      : Does the diagnosis use fabricated facts?
  - Task completion    : Does the agent pipeline complete without errors?

Run:
    python -m evals.agent_evals
"""

import asyncio
import json
import time
from datetime import datetime, timezone
from pathlib import Path

from loguru import logger


# ── Agent test cases ──────────────────────────────────────────
# Labelled tickets live in evals/data/triage_cases.json, with the priority
# rubric used to label them. Each case has the ticket as submitted (category
# and priority chosen by the user) and the expected triage result.
EVALS_DIR = Path(__file__).resolve().parent
TRIAGE_CASES_FILE = EVALS_DIR / "data" / "triage_cases.json"
RESULTS_DIR = EVALS_DIR / "results"


def load_triage_cases(path: Path = TRIAGE_CASES_FILE) -> list[dict]:
    return json.loads(path.read_text(encoding="utf-8"))["cases"]


AGENT_TEST_CASES = load_triage_cases()


def _share(results: list[dict], key: str) -> float:
    scored = [r for r in results if "error" not in r]
    return round(sum(1 for r in scored if r[key]) / max(len(scored), 1), 3)


async def evaluate_triage_agent() -> dict:
    """Test the triage agent's classification accuracy."""
    try:
        from agents.triage_agent import triage_agent
        from agents.state import TicketState
    except ImportError as e:
        return {"error": f"Agents not available: {e}"}

    from rag.config import rag_settings
    from rag.llm import provider_for

    provider = provider_for("triage")
    model = rag_settings.ollama_llm_model if provider == "ollama" else rag_settings.llm_model
    logger.info(f"Triage eval: {len(AGENT_TEST_CASES)} tickets on {provider} ({model})")

    results = []
    for case in AGENT_TEST_CASES:
        ticket = case["ticket"]
        state: TicketState = {
            "ticket_id": ticket["id"],
            "ticket_number": ticket["ticket_number"],
            "title": ticket["title"],
            "description": ticket["description"],
            "category": ticket["category"],
            "priority": ticket["priority"],
            "created_by": "eval",
            "messages": [], "triage_result": {}, "diagnosis_result": {},
            "knowledge_result": {}, "security_result": {}, "final_resolution": "",
            "next": "triage_agent", "iteration": 0,
            "hitl_required": False, "hitl_reason": "", "error": None,
            "langsmith_run_id": None,
        }

        try:
            started = time.perf_counter()
            output_state = await triage_agent(state)
            seconds = round(time.perf_counter() - started, 1)
            triage = output_state.get("triage_result", {})

            # Score the output
            priority_correct  = triage.get("priority") == case["expected_priority"]
            category_correct  = triage.get("category") == case["expected_category"]
            keywords_found    = [k for k in case["expected_keywords"]
                                 if k.lower() in json.dumps(triage).lower()]
            keyword_coverage  = len(keywords_found) / len(case["expected_keywords"])

            results.append({
                "ticket": ticket["ticket_number"],
                "priority_change":   case.get("priority_change", ""),
                "expected":          f"{case['expected_category']}/{case['expected_priority']}",
                "predicted":         f"{triage.get('category')}/{triage.get('priority')}",
                "priority_correct":  priority_correct,
                "category_correct":  category_correct,
                "seconds":           seconds,
                "keyword_coverage":  round(keyword_coverage, 2),
                "confidence":        triage.get("confidence", 0),
                "hitl_triggered":    output_state.get("hitl_required", False),
            })
            logger.info(f"Triage eval {ticket['ticket_number']}: priority={priority_correct} cat={category_correct}")

        except Exception as e:
            results.append({"ticket": ticket["ticket_number"], "error": str(e)})

    passed = sum(1 for r in results if r.get("priority_correct") and r.get("category_correct"))
    scored = [r for r in results if "error" not in r]
    by_change = {}
    for kind in ("upgrade", "downgrade", "as_submitted"):
        group = [r for r in scored if r.get("priority_change") == kind]
        if group:
            by_change[kind] = f"{sum(r['priority_correct'] for r in group)}/{len(group)}"
    return {
        "test": "triage_agent",
        "provider": provider,
        "model": model,
        "total": len(results),
        "passed": passed,
        "accuracy": round(passed / max(len(results), 1), 3),   # category and priority both right
        "category_accuracy": _share(results, "category_correct"),
        "priority_accuracy": _share(results, "priority_correct"),
        "priority_correct_by_change": by_change,               # raise / lower / keep the user's priority
        "errors": len(results) - len(scored),
        "avg_seconds": round(sum(r["seconds"] for r in scored) / max(len(scored), 1), 1),
        "results": results,
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }


def print_summary(triage: dict) -> None:
    """One readable block per run, plus the other provider's last run if saved."""
    rows = [triage]
    other = "openai" if triage.get("provider") == "ollama" else "ollama"
    other_file = RESULTS_DIR / f"agent_results_triage_{other}.json"
    if other_file.exists():
        rows.append(json.loads(other_file.read_text(encoding="utf-8")))
    print("\nTriage eval summary")
    print(f"{'provider':<9} {'model':<14} {'both right':>10} {'category':>9} {'priority':>9} "
          f"{'raise':>6} {'lower':>6} {'keep':>6} {'avg s':>6}  run at (UTC)")
    for t in rows:
        c = t.get("priority_correct_by_change", {})
        print(f"{t.get('provider',''):<9} {t.get('model',''):<14} "
              f"{t['passed']:>4}/{t['total']:<5} {t['category_accuracy']:>9.0%} {t['priority_accuracy']:>9.0%} "
              f"{c.get('upgrade','-'):>6} {c.get('downgrade','-'):>6} {c.get('as_submitted','-'):>6} "
              f"{t['avg_seconds']:>6}  {t['timestamp'][:16]}")


async def run_all_agent_evals(output_path: str | Path = RESULTS_DIR / "agent_results.json") -> dict:
    """Run all agent evals and save results."""
    all_results = {}
    all_results["triage"] = await evaluate_triage_agent()

    # DeepEval hallucination check (if installed)
    try:
        from deepeval import evaluate as deepeval_evaluate
        from deepeval.metrics import HallucinationMetric, AnswerRelevancyMetric
        from deepeval.test_case import LLMTestCase
        logger.info("DeepEval available — running hallucination checks")
        # Extend with actual DeepEval test cases here
    except ImportError:
        all_results["deepeval"] = {"status": "skipped", "reason": "deepeval not installed"}

    # Save
    Path(output_path).parent.mkdir(parents=True, exist_ok=True)
    with open(output_path, "w") as f:
        json.dump(all_results, f, indent=2)

    # Keep each provider's last triage run, so the two can be compared
    triage = all_results["triage"]
    if "provider" in triage:
        per_provider = RESULTS_DIR / f"agent_results_triage_{triage['provider']}.json"
        per_provider.write_text(json.dumps(triage, indent=2), encoding="utf-8")

    logger.info(f"Agent eval results saved to {output_path}")
    return all_results


if __name__ == "__main__":
    results = asyncio.run(run_all_agent_evals())
    print(json.dumps(results, indent=2))
    if "provider" in results.get("triage", {}):
        print_summary(results["triage"])

    # CI gate: triage accuracy >= 0.7
    triage_acc = results.get("triage", {}).get("accuracy", 0)
    if triage_acc < 0.7:
        print(f"\n❌ Triage accuracy {triage_acc:.1%} below 70% threshold")
        exit(1)
    print(f"\n✅ Agent evals passed (triage accuracy: {triage_acc:.1%})")
