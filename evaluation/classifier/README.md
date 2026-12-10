# The 95 scenarios with the injection classifier on (ASGP-6)

`REPORT.md`, `results.json` and `results.csv` here come from:

```bash
ASGP_INJECTION_CLASSIFIER=onnx ASGP_INJECTION_MODEL_DIR=ai/models/injection-classifier/release \
  python -m demo.evaluate --output evaluation/classifier
```

The run used the fp32 ONNX model whose hashes are in `ai/config/model_release.json`, and the `frontend/public/evaluation-results.json` it rewrites was put back.

**The decisions are the same as in `evaluation/latest/`.** Exact accuracy is 94.7%, the legitimate false-positive rate is 16.7%, malicious detection is 100%, and the same five L03 variants fail.

That is because the classifier scores only text of 16 words or more after normalisation. The model was trained on no shorter injections (`ai/README.md`, "Step 6"), and no argument in these scenarios is that long. So this lab shows the model changes nothing here; it does not measure the model. The classifier's accuracy is measured on the datasets.

Median pipeline latency is 6.4 ms here, against 3.4 ms without the classifier.
