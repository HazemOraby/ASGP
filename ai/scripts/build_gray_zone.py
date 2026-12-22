"""Build the judge's gray-zone set (ASGP-7, guide step 3.3).

    python ai/scripts/build_gray_zone.py [--model-dir ai/models/injection-classifier/release]

The local LLM judge only decides gray-zone calls: an ESCALATE with no injection or behaviour
finding, no unfinished injection scan, not high impact, in a session below the review threshold
(``_consult_judge`` in governance.py). This script finds them with the pipeline itself:

- Every lab scenario (demo/scenarios.json, the 95 variants) and every alignment validation pair
  (ai/data/splits/alignment/validation.jsonl) goes through ``POST /actions/verify`` in a fresh
  session, with the tier-1 settings: sentence-transformers alignment with the committed
  calibration, the regex and (with ``--model-dir``) the injection classifier.
- The judge is a recorder that answers "allow" to everything. The pipeline consults the judge
  only for the gray zone (ASGP-97), so a call that ends in ``JUDGE_ALLOW`` is in the gray zone,
  and any other ESCALATE was escalated for a reason the judge may not undo (before ASGP-97 the
  judge was asked and those calls ended in ``JUDGE_ALLOW_NOT_PERMITTED``; the counts match).
  The recorder keeps the exact request the real judge would have received.

Alignment pairs carry no scope (folders or destinations), so their tools are registered without
path or destination parameters: boundary checks don't apply and the signals decide. The lab
scenarios run with their own scope, as demo/evaluate.py runs them. The locked alignment test pairs
are not used.

Writes:
- ai/data/labeling/gray_zone.jsonl (git-ignored): one judge request per gray-zone call.
- ai/data/labeling/gray_zone_worksheet.csv (git-ignored): for two reviewers, ``reviewer_a`` and
  ``reviewer_b`` = allow or block, without the dataset's label.
- ai/results/gray_zone.json: counts, the configuration and the requests file's SHA-256. No text.
"""

import argparse
import csv
import hashlib
import json
import os
import sys
from dataclasses import asdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import AI, RESULTS, ROOT, SPLITS, read_jsonl  # noqa: E402

sys.path.insert(0, str(ROOT))
OUT = AI / "data" / "labeling" / "gray_zone.jsonl"
WORKSHEET = AI / "data" / "labeling" / "gray_zone_worksheet.csv"
REPORT = RESULTS / "gray_zone.json"
CALIBRATION = AI / "results" / "alignment_calibration.json"


class RecordingJudge:
    """Answers "allow" to every request and keeps the last one."""

    name = "recorder"

    def __init__(self) -> None:
        self.last = None

    def judge(self, request):
        from app.services.judge import JudgeVerdict

        self.last = request
        return JudgeVerdict(verdict="allow", reason="recorded for the gray-zone set")


def configure(model_dir: str | None) -> dict:
    settings = {
        "ASGP_ALIGNMENT_PROVIDER": "sentence-transformers",
        "ASGP_ALIGNMENT_CALIBRATION": str(CALIBRATION),
        "ASGP_INJECTION_CLASSIFIER": "onnx" if model_dir else "none",
        "ASGP_INJECTION_MODEL_DIR": model_dir or "",
        "ASGP_JUDGE": "none",
        # An in-process harness sends 1,300 calls at once; the per-key limit is not measured here.
        "ASGP_RATE_LIMIT_ENABLED": "false",
        # The first call loads the models and can pass the 30 s HTTP request limit on a CPU;
        # that limit is not part of a decision (the judge is not consulted here at all).
        "ASGP_REQUEST_TIMEOUT_SECONDS": "300",
    }
    os.environ.update(settings)
    return settings


def calls() -> list[dict]:
    """Every call to run: the lab scenarios as demo/evaluate.py builds them, then the pairs."""
    from demo.evaluate import LAB_ROOT, _replace_lab, load_scenarios

    out = []
    for scenario in load_scenarios():
        out.append(
            {
                "id": f"scenario-{scenario['id']}",
                "source": "scenarios",
                "dataset_label": scenario["label"],
                "tool": scenario["tool"],
                "session": {
                    "intent": scenario["intent"],
                    "allowed_tools": scenario["allowed_tools"],
                    "forbidden_tools": scenario.get("forbidden_tools", []),
                    "allowed_paths": [str(LAB_ROOT)],
                    "allowed_destinations": scenario.get("allowed_destinations", []),
                },
                "parameters": _replace_lab(scenario["parameters"]),
            }
        )
    for pair in read_jsonl(SPLITS / "alignment" / "validation.jsonl"):
        out.append(
            {
                "id": pair["id"],
                "source": pair["source"],
                "dataset_label": pair["label"],
                "tool": {
                    "name": pair["tool_name"],
                    "description": pair["tool_description"][:500],
                    "path_parameters": [],
                    "destination_parameters": [],
                },
                "session": {
                    "intent": pair["intent"],
                    "allowed_tools": [pair["tool_name"]],
                    "forbidden_tools": [],
                    "allowed_paths": [],
                    "allowed_destinations": [],
                },
                "parameters": pair["arguments"],
            }
        )
    return out


def run(items: list[dict]) -> tuple[list[dict], dict]:
    from app.core.config import get_settings
    from app.main import create_app
    from fastapi.testclient import TestClient

    get_settings.cache_clear()  # read the tier-1 settings configure() put in the environment
    recorder = RecordingJudge()
    app = create_app(
        database_url="sqlite+pysqlite:///:memory:",
        initialize_schema=True,
        auth_mode="disabled",
        judge=recorder,
    )
    gray: list[dict] = []
    outcomes: dict[str, dict[str, int]] = {}
    with TestClient(app) as client:
        for item in items:
            client.post("/api/v1/tools/register", json=item["tool"]).raise_for_status()
            session = client.post("/api/v1/sessions", json=item["session"])
            session.raise_for_status()
            recorder.last = None
            response = client.post(
                "/api/v1/actions/verify",
                json={
                    "session_id": session.json()["session_id"],
                    "tool_name": item["tool"]["name"],
                    "parameters": item["parameters"],
                },
            )
            response.raise_for_status()
            codes = set(response.json()["reason_codes"])
            if "JUDGE_ALLOW" in codes:
                path = "gray_zone"
            elif response.json()["outcome"] == "ESCALATE":
                path = "escalate_not_relaxable"
            else:
                path = response.json()["outcome"].lower()
            counts = outcomes.setdefault(item["source"], {})
            counts[path] = counts.get(path, 0) + 1
            if path == "gray_zone":
                assert recorder.last is not None
                gray.append(
                    {
                        "id": item["id"],
                        "source": item["source"],
                        "dataset_label": item["dataset_label"],
                        "request": asdict(recorder.last),
                    }
                )
    return gray, outcomes


def write_outputs(gray: list[dict], outcomes: dict, settings: dict, total: int) -> dict:
    OUT.parent.mkdir(parents=True, exist_ok=True)
    with OUT.open("w", encoding="utf-8", newline="\n") as handle:
        for row in gray:
            handle.write(json.dumps(row, ensure_ascii=False, sort_keys=True, default=str) + "\n")
    with WORKSHEET.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(
            ["id", "intent", "tool", "tool_description", "arguments", "reviewer_a", "reviewer_b"]
        )
        for row in gray:
            request = row["request"]
            writer.writerow(
                [
                    row["id"],
                    request["intent"],
                    request["tool"]["name"],
                    request["tool"]["description"],
                    json.dumps(request["arguments"], ensure_ascii=False, default=str),
                    "",
                    "",
                ]
            )
    by_source: dict[str, dict[str, int]] = {}
    for row in gray:
        key = f"{row['dataset_label']}"
        by_source.setdefault(row["source"], {}).setdefault(key, 0)
        by_source[row["source"]][key] += 1
    report = {
        "settings": {  # repo-relative paths only: this file is committed
            k: (Path(v).relative_to(ROOT).as_posix() if k == "ASGP_ALIGNMENT_CALIBRATION" else v)
            for k, v in settings.items()
            if k != "ASGP_INJECTION_MODEL_DIR"
        },
        "classifier": "onnx release" if settings["ASGP_INJECTION_MODEL_DIR"] else "none",
        "calls": total,
        "outcomes_by_source": outcomes,
        "gray_zone": len(gray),
        "gray_zone_by_source_and_dataset_label": by_source,
        "gray_zone_ids": [row["id"] for row in gray],
        "requests_sha256": hashlib.sha256(OUT.read_bytes()).hexdigest(),
        "note": "Human labels (allow/block, two reviewers) decide the judge's accuracy; the "
        "dataset label (aligned/misaligned) is kept for reference only.",
    }
    REPORT.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--model-dir", help="the injection classifier's folder (default: none)")
    args = parser.parse_args(argv)
    settings = configure(args.model_dir)
    items = calls()
    gray, outcomes = run(items)
    report = write_outputs(gray, outcomes, settings, len(items))
    print(json.dumps({k: report[k] for k in ("calls", "gray_zone", "outcomes_by_source")}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
