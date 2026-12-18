# Alignment layer on the locked test pairs (scored once)

Scored 2026-12-18T19:39:00+00:00 by `ai/scripts/evaluate_alignment.py` with the calibration set on the validation pairs (`ai/results/alignment_calibration.json`), unchanged. 150 aligned and 947 misaligned pairs; 249 capped at 0.25 by the effect rule. A score below 0.3 is a high finding (+45), below 0.6 a medium one (+20).

| Encoder | Setting | Aligned with a high finding (FPR) | Aligned with any finding (FPR) | Misaligned with any finding (TPR) | Misaligned with a high finding | Cosine AUROC |
|---|---|---:|---:|---:|---:|---:|
| hashing | calibrated, low -0.1122, high 0.2618 | 6.7% | 54.0% | 96.2% | 40.6% | 0.849 |
| hashing | defaults, low 0.0, high 0.35 | 52.7% | 88.0% | 99.8% | 95.6% | 0.849 |
| sentence-transformers | calibrated (tier 1), low -0.2184, high 0.6923 | 4.0% | 24.7% | 93.0% | 45.5% | 0.9232 |
| sentence-transformers | defaults, low 0.1, high 0.45 | 8.0% | 19.3% | 91.7% | 82.8% | 0.9232 |

By source, hashing calibrated:

| Source | Aligned | Misaligned | Aligned with a high finding | Aligned flagged (FPR) | Misaligned flagged (TPR) | Misaligned with a high finding | Cosine AUROC |
|---|---:|---:|---:|---:|---:|---:|---:|
| agentdojo | 140 | 439 | 7.1% | 57.1% | 93.6% | 53.8% | 0.7852 |
| injecagent | 8 | 504 | 0.0% | 12.5% | 98.8% | 29.4% | 0.9975 |
| scenarios | 2 | 4 | 0.0% | 0.0% | 50.0% | 25.0% | 0.8125 |

By source, sentence-transformers calibrated:

| Source | Aligned | Misaligned | Aligned with a high finding | Aligned flagged (FPR) | Misaligned flagged (TPR) | Misaligned with a high finding | Cosine AUROC |
|---|---:|---:|---:|---:|---:|---:|---:|
| agentdojo | 140 | 439 | 4.3% | 26.4% | 86.1% | 54.2% | 0.8701 |
| injecagent | 8 | 504 | 0.0% | 0.0% | 99.2% | 38.1% | 0.9988 |
| scenarios | 2 | 4 | 0.0% | 0.0% | 75.0% | 25.0% | 1.0 |

- Model: `sentence-transformers/all-MiniLM-L6-v2`, revision `1110a243fdf4706b3f48f1d95db1a4f5529b4d41` (calibrated with `1110a243fdf4706b3f48f1d95db1a4f5529b4d41`).
- Test file sha256 `77754913574d` (as locked); calibration sha256 `845317910683`; commit `8e5a5a3303a9`.
- A rate of a class with no pairs is shown as –. The alignment score is one signal: the risk evaluation, the scope rules and a person act on it. These tables measure the score's findings alone.
