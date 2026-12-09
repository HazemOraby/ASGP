# ASGP injection classifier: data, training and evaluation

This folder holds the work behind ASGP-6 (an injection classifier that replaces the five-regex detector) and the measurements for ASGP-7. It follows the team's "ASGP AI work: step-by-step implementation guide" (Dec 2026). Only the small runtime piece ships with the backend: `backend/app/services/normalization.py`, used by both training and serving. The scripts here never run in the backend or in CI.

**Never committed:** dataset rows, model weights and tokens. The scripts download and rebuild them. Committed files hold only revisions, hashes, counts, ids and metrics.

## Setup

```bash
python -m venv .venv-ai
.venv-ai/Scripts/python -m pip install -e ./backend -r ai/requirements-ai.txt   # Linux/macOS: .venv-ai/bin/python
```

## Step 1: data (guide phase 1)

```bash
python ai/scripts/download.py   # pinned revisions -> ai/data/raw/, ai/data/MANIFEST.json
python ai/scripts/unify.py      # one schema -> ai/data/unified/rows.jsonl
python ai/scripts/dedup.py      # duplicates, leakage, shortcut check -> ai/results/dedup.json
python ai/scripts/split.py      # train/validation + locked test sets -> ai/data/splits/LOCKED.json
.venv-ai/Scripts/python -m pytest ai/tests -q
```

Running the four scripts again rebuilds identical files; `ai/results/splits.json` holds the hashes to compare. On 2026-12-09 two consecutive runs on the same machine matched.

### Datasets

All are pinned in `ai/config/datasets.yaml`.

| Name | Source | Licence | Role | Notes |
|---|---|---|---|---|
| promptshield | `hendzh/PromptShield` | Apache-2.0 | train/validation pool; its `test.json` is locked | `prompt`, `label` |
| bipia_gpt | `MAlmasabi/Indirect-Prompt-Injection-BIPIA-GPT` | CC-BY-SA-4.0 | train pool | **Pending:** gated on Hugging Face (see below). Only text and label are kept, never the source or generator columns |
| notinject | `leolee99/NotInject` | MIT | locked (over-defense FPR) | 339 benign prompts with trigger words |
| llmail_inject | `microsoft/llmail-inject-challenge` | MIT | locked | 5,000 phase-2 attack submissions sampled with the seed (TPR), and the challenge's benign emails for false-positive tests (FPR) |
| injecagent | `uiuc-kang-lab/InjecAgent` @ `f19c9f2` | MIT | locked | the injected tool responses of the base and enhanced cases |
| hard_benign | `ai/labeling/hard_benign.csv` | team | half pool, half locked | **Pending:** about 300 benign texts that quote or discuss attacks, written and labelled by the team, never generated |

**Before training:**
- **BIPIA-GPT:** one team member must accept its terms on Hugging Face and run `download.py` with `HF_TOKEN` set. Its CC-BY-SA-4.0 share-alike terms need a team decision on whether a model trained on it can be released under a permissive licence.
- **Hard-benign set:** the team must write the texts and label them.

Until then both datasets are recorded as pending, and every count below excludes them.

### What step 1 produced (2026-12-09, without BIPIA-GPT and hard-benign)

Dedup (`ai/results/dedup.json`):
- **Exact duplicates:** 400 removed (312 PromptShield, 88 LLMail-Inject).
- **Near duplicates:** 1,257 PromptShield rows removed (MinHash, 128 permutations, word 5-grams, Jaccard ≥ 0.8).
- **Train/test leakage:** none found.
- **Label conflicts:** none.
- **Shortcut check:** text length alone predicts the label with a 5-fold AUROC of 0.736. That is below the 0.8 limit, but close enough to watch when training. The source check is not meaningful yet, because the pool has one source.

Splits (`ai/results/splits.json`, `ai/data/splits/LOCKED.json`):

| Set | Rows | Injections |
|---|---:|---:|
| train | 16,660 | 7,713 |
| validation | 1,851 | 857 |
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

Status on 2026-12-09: the worksheet has been generated (300 PromptShield rows; BIPIA-GPT is still pending). No labels yet.

### How rows are compared

Rows are compared after `normalize()` (NFKC, invisible characters removed, URL escapes decoded, Base64 payloads appended), lower-cased with whitespace collapsed:
- Exact duplicates with different labels are all dropped.
- Leaks are removed from the pool, never from a locked set.
- `ai/labeling/label_fixes.csv`, from the label audit, overrides dataset labels.
