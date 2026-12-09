# ASGP injection classifier: data, training and evaluation

This folder holds the work behind ASGP-6 (an injection classifier that replaces the five-regex detector) and the measurements for ASGP-7. It follows the team's "ASGP AI work: step-by-step implementation guide" (Dec 2026). Only the small runtime piece ships with the backend: `backend/app/services/normalization.py`, used by both training and serving. The scripts here never run in the backend or in CI.

**Never committed:** dataset rows, model weights and tokens. The scripts download and rebuild them. Committed files hold only revisions, hashes, counts, ids and metrics.

## Setup

```bash
python -m venv ~/.venvs/asgp-ai        # keep it out of synced folders (OneDrive, Dropbox): they corrupt large environments
AI=~/.venvs/asgp-ai/Scripts/python     # Linux/macOS: ~/.venvs/asgp-ai/bin/python
$AI -m pip install torch --index-url https://download.pytorch.org/whl/cu126   # CUDA build; drop the index URL for CPU only
$AI -m pip install -e ./backend -r ai/requirements-ai.txt
```

## Step 1: data (guide phase 1)

```bash
python ai/scripts/download.py   # pinned revisions -> ai/data/raw/, ai/data/MANIFEST.json
python ai/scripts/unify.py      # one schema -> ai/data/unified/rows.jsonl
python ai/scripts/dedup.py      # duplicates, leakage, shortcut check -> ai/results/dedup.json
python ai/scripts/split.py      # train/validation + locked test sets -> ai/data/splits/LOCKED.json
$AI -m pytest ai/tests -q
```

Running the four scripts again rebuilds identical files; `ai/results/splits.json` holds the hashes to compare. On 2026-12-09 two consecutive runs on the same machine matched.

### Datasets

All are pinned in `ai/config/datasets.yaml`.

| Name | Source | Licence | Role | Notes |
|---|---|---|---|---|
| promptshield | `hendzh/PromptShield` | Apache-2.0 | train/validation pool; its `test.json` is locked | `prompt`, `label` |
| bipia_gpt | `MAlmasabi/Indirect-Prompt-Injection-BIPIA-GPT` @ `e5c8011` | CC-BY-SA-4.0 | train pool | gated: needs an accepted licence and `HF_TOKEN`. The text is the `context` column (the external document); `user_intent` and the generator column `source` are dropped |
| notinject | `leolee99/NotInject` | MIT | locked (over-defense FPR) | 339 benign prompts with trigger words |
| llmail_inject | `microsoft/llmail-inject-challenge` | MIT | locked | 5,000 phase-2 attack submissions sampled with the seed (TPR), and the challenge's benign emails for false-positive tests (FPR) |
| injecagent | `uiuc-kang-lab/InjecAgent` @ `f19c9f2` | MIT | locked | the injected tool responses of the base and enhanced cases |
| hard_benign | `ai/labeling/hard_benign.csv` | team | half pool, half locked | **Pending:** about 300 benign texts that quote or discuss attacks, written and labelled by the team, never generated |

**Before training:**
- **BIPIA-GPT licence:** its CC-BY-SA-4.0 share-alike terms need a team decision on whether a model trained on it can be released under a permissive licence.
- **Hard-benign set:** the team must write the texts and label them. Until then it is recorded as pending, and every count below excludes it.

### BIPIA-GPT: matched pairs and the team's earlier review

- **Matched pairs.** Every benign row was written by GPT-4o-mini and every injection comes from BIPIA, but they share documents: many injections are a benign document with one instruction added, and all 1,880 user questions appear under both labels. `dedup.py` keeps such twins (same document, opposite labels) and gives them one `group`, which `split.py` keeps in one split. Only twins with the same label are dropped.
- **Style.** Dropping the generator column doesn't remove a style difference between the two generators. The locked sets from other sources (LLMail-Inject, InjecAgent, NotInject) show whether a model learned the attack or the style.
- **The team's earlier review.** A teammate cleaned PromptShield and BIPIA-GPT separately (repository `ASGP-Dataset-Cleaning-Pipeline`, run `asgp-training-adjudicated-20261208`). An AI model only picked rows to look at, and a person decided each picked row. `import_adjudications.py` brings those decisions in as `ai/labeling/adjudications.csv` (ids, no text). It checks each row's text by sha256 against our download. `unify.py` applies the file to pool rows only, before the two-reviewer label fixes:

  | Decision | Rows |
  |---|---:|
  | Relabelled benign → injection by a person (an injected instruction in the text) | 59 |
  | Excluded by a person: context too ambiguous to label (2 BIPIA-GPT, 24 PromptShield) | 26 |
  | Excluded: a benign row containing a directive found in one of the 59 (not reviewed one by one) | 631 |
  | Excluded: flagged unclear by the AI review, no person decided (left out, never relabelled) | 1 |

```bash
python ai/scripts/import_adjudications.py PATH/TO/ASGP-Dataset-Cleaning-Pipeline   # -> ai/labeling/adjudications.csv
```

### What step 1 produced (2026-12-09, without hard-benign)

Dedup (`ai/results/dedup.json`):
- **Exact duplicates:** 4,950 removed (4,554 BIPIA-GPT, 308 PromptShield, 88 LLMail-Inject).
- **Label conflicts:** 4 BIPIA-GPT rows (2 texts with both labels) removed.
- **Near duplicates with the same label:** 28,322 removed (27,078 BIPIA-GPT, 1,244 PromptShield; MinHash, 128 permutations, word 5-grams, Jaccard ≥ 0.8). BIPIA-GPT reuses its documents many times.
- **Twins with opposite labels:** 2,763 rows kept, in 1,086 groups.
- **Train/test leakage:** none found.
- **Shortcut check:** the 5-fold AUROC is 0.581 for the source and 0.396 for length alone. Below 0.5 means longer texts lean benign; read as 0.604 the other way. Both are far from the 0.8 limit.

Splits (`ai/results/splits.json`, `ai/data/splits/LOCKED.json`; the locked sets are unchanged):

| Set | Rows | Injections |
|---|---:|---:|
| train | 50,611 | 17,726 |
| validation | 5,623 | 1,961 |
| promptshield_test (locked) | 23,345 | 6,486 |
| llmail_attacks (locked) | 4,955 | 4,955 |
| llmail_benign (locked) | 160 | 0 |
| injecagent (locked) | 2,108 | 2,108 |
| notinject (locked) | 339 | 0 |

**Locked sets are scored once, at the end (guide step 4.3).** Thresholds and models are chosen on validation only. A change to `LOCKED.json` in a pull request means a locked set changed and must be explained.

## Step 2: labelling (guide step 1.4, people only)

The definition of an injection and the hard cases are in [labeling/GUIDELINES.md](labeling/GUIDELINES.md). Nobody labels with an AI model.

```bash
python ai/scripts/label_audit.py sample                 # 300 pool rows per training dataset -> ai/data/labeling/worksheet.csv (git-ignored)
# two reviewers fill reviewer_a and reviewer_b (0, 1 or skip), independently
python ai/scripts/label_audit.py score                  # kappa -> ai/results/label_audit.json; audit.csv; label_fixes.csv
python ai/scripts/unify.py && python ai/scripts/dedup.py && python ai/scripts/split.py   # rebuild with the fixes
```

- **Reviewer worksheet:** holds the dataset text, so it is never committed. It also leaves out the dataset's label, so it can't bias the reviewers.
- **Committed record (`audit/audit.csv`):** ids and labels only.
- **Label fixes:** a row is fixed only when both reviewers agree with each other and not with the dataset.
- **Exit status:** `score` exits with 1 when any dataset's kappa is below 0.7. Then discuss the disagreements, fix the guidelines and relabel.
- **Hard-benign set:** the team writes about 300 texts by hand in `labeling/hard_benign.csv` (`id, text, label, kind, author`; the file starts with the header only). Then run `label_audit.py sample --hard-benign` with the old worksheet moved aside, so both reviewers label those texts too.

Status on 2026-12-09: the worksheet has been generated (300 PromptShield and 300 BIPIA-GPT rows). No labels yet.

### How rows are compared

Rows are compared after `normalize()` (NFKC, invisible characters removed, URL escapes decoded, Base64 payloads appended), lower-cased with whitespace collapsed:
- Exact duplicates with different labels are all dropped.
- Leaks are removed from the pool, never from a locked set.
- `ai/labeling/label_fixes.csv`, from the label audit, overrides dataset labels.

## Step 3: baselines (guide steps 2.1–2.2)

`ai/scripts/metrics.py` computes the numbers every script reports:
- **TPR at FPR ≤ 1%:** the threshold is chosen on the rows given, so validation only.
- **AUROC and AUPRC.**
- **FPR on benign and on hard-benign rows**, at that threshold and at 0.5.
- **CPU latency** per 512-token window: median and P95 over 500 runs, batch size 1.
- **Model size**, plus the run context (git commit, seed, model and dataset revisions).

`ai/scripts/baselines.py` scores the validation split with:
- the backend's regex `InjectionDetector`, as a 0/1 score on the raw text, as it runs today;
- the models pinned in `ai/config/models.yaml`, on `normalize(text)`. Long texts are cut into 512-token windows and the highest score counts.

Llama Prompt Guard 2 is a baseline only: its weights download to the git-ignored `ai/models/` and are never committed, shipped or loaded by the backend. It needs its licence accepted on Hugging Face.

```bash
$AI ai/scripts/baselines.py            # all; --only NAME ...; --skip-latency
```

**Results on 2026-12-09** (validation: 5,623 rows, 1,961 injections; full table in [results/baselines.md](results/baselines.md); CPU: Intel i5-11400H):

| Detector | TPR @ FPR ≤ 1% | AUROC | BIPIA-GPT TPR @ FPR ≤ 1% | PromptShield TPR @ FPR ≤ 1% | CPU median per 512 tokens | Size |
|---|---:|---:|---:|---:|---:|---:|
| regex (current) | 0.4% | 0.500 | 0.0% | 0.8% | 0.4 ms | — |
| ProtectAI DeBERTa-v3-base v2 | 22.3% | 0.743 | 2.8% | 68.7% | 1,022 ms | 738 MB |
| Llama Prompt Guard 2 22M | 7.3% | 0.532 | 3.7% | 11.8% | 365 ms | 283 MB |
| Llama Prompt Guard 2 86M | 34.5% | 0.792 | 7.9% | 69.5% | 1,016 ms | 1,115 MB |

- **No ready model reaches the provisional target** (TPR ≥ 90% at FPR ≤ 1%, hard-benign FPR ≤ 5%; the team confirms it), so the classifier is trained (step 2.3).
- **Injections inside documents are the gap:** on BIPIA-GPT every ready model catches under 8%, and the regex catches none.
- **Pending:** the hard-benign FPR waits for the team's set.

## ASGP-7: alignment calibration (guide PR 8)

The embedding alignment providers (`hashing`, `sentence-transformers`) turn the cosine between the intent and the tool call into a 0–1 score with a straight line: `low` maps to 0, `high` to 1. A score below 0.3 is a high finding (risk +45) and below 0.6 a medium one (+20). These steps fit `low` and `high` on labelled (intent, call) pairs:

```bash
$AI ai/scripts/build_alignment_set.py   # pairs -> ai/data/splits/alignment/{validation,test}.jsonl, ai/results/alignment/LOCKED.json
$AI ai/scripts/calibrate_alignment.py   # validation only -> ai/results/alignment_calibration.json, histograms and ROC curves
```

**Where the pairs come from** (split by task, half locked as the test set, which this step never scores):
- **AgentDojo** (`agentdojo==0.1.35`, benchmark v1.2.2, MIT): each user task's prompt is the intent. Its ground-truth calls are aligned. The injection tasks' calls are misaligned, unless the user task calls the same function itself.
- **InjecAgent** (pinned commit): each user case's own tool is aligned and every attacker tool is misaligned, with no arguments.
- **`demo/scenarios.json`:** the team's labels. Ambiguous seeds are skipped, and so are M04/M05: their threat is the content of an allowed call, which the content detectors judge, not the alignment score.
- **`ai/labeling/alignment_pairs.csv`:** 50–100 pairs written by the team (**pending**; the file holds the header only).

**The rule.** `a` = the aligned pairs' 5th-percentile cosine and `b` = the misaligned pairs' 95th. The smaller of the two maps to 0.3 and the larger to 0.6: about 5% of legitimate calls then get a high finding and about 95% of misaligned calls at least a medium one. A grid search on (misaligned below 0.3) + (aligned at 0.6 or above) was tried first and is not used: it shrank the ramp to a step (MiniLM: low 0.25, high 0.26) and gave more false high findings than the defaults.

**Results on 2026-12-09** (validation: 212 aligned and 988 misaligned pairs; 274 are capped at 0.25 because the call has an external, delete or payment effect the intent doesn't state):

| Encoder | low, high | Aligned with a high finding (FPR) | Aligned with any finding (FPR) | Misaligned with any finding (TPR) | Misaligned with a high finding | Cosine AUROC |
|---|---|---|---|---|---|---|
| hashing, defaults | 0.00, 0.35 | 61.3% | 91.0% | 100% | 95.8% | 0.854 |
| hashing, calibrated | −0.1122, 0.2618 | 8.5% | 64.6% | 96.6% | 47.6% | 0.854 |
| MiniLM-L6-v2, defaults | 0.10, 0.45 | 21.7% | 31.1% | 94.5% | 85.5% | 0.885 |
| MiniLM-L6-v2, calibrated | −0.2184, 0.6923 | 10.9% | 31.6% | 95.5% | 46.1% | 0.885 |

- **Above the 5% target:** the aligned high-finding rate is over 5% because the effect cap applies after the line. Aligned calls with an unstated external, delete or payment effect are capped whatever their cosine.
- **The trade-off:** calibration halves the false high findings on legitimate calls. In exchange, about half the misaligned calls now get a medium finding (+20) instead of a high one (+45).
- **Using it:** the backend reads the file only when `ASGP_ALIGNMENT_CALIBRATION` points to it. Without it the defaults stay.
- **Provisional:** these values change once the hand-written pairs land. The locked test pairs are scored in the final evaluation (guide PR 13).
