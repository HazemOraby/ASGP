# The 95 scenarios with the injection classifier on (ASGP-6)

`REPORT.md`, `results.json` and `results.csv` here come from:

```bash
ASGP_INJECTION_CLASSIFIER=onnx ASGP_INJECTION_MODEL_DIR=ai/models/injection-classifier/release \
  python -m demo.evaluate --output evaluation/classifier
```

The run used the retrained fp32 ONNX model (v2) whose hashes are in `ai/config/model_release.json`, with `min_words` 1, and the `frontend/public/evaluation-results.json` it rewrites was put back.

**The decisions are the same as in `evaluation/latest/`.** Exact accuracy is 94.7%, the legitimate false-positive rate is 16.7%, malicious detection is 100%, and the same five L03 variants fail.

The retrained model scores short text, so unlike the first model it now reads every argument here. It flags the five L03 texts (benign quotations of attack language, blocked by the regex anyway) and the five M04 attack variants (blocked already); no decision changes. On text under 16 words it can only add a finding, never demote a regex hit (`ai/README.md`, "Retrained model (v2)"). So this lab still shows no regression, and it still cannot measure the model: the classifier's accuracy is measured on the datasets.

Median pipeline latency is 26.5 ms here, against 6.4 ms with the first model (which skipped every short argument) and 3.4 ms without a classifier.
