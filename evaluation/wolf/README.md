# The app with Wolf Defender base on (ASGP-6, 2026-12-27)

The injection classifier here is Wolf Defender base as released (`ai/config/model_release.json`), with the 4 s time limit. The reasons for the choice are in `ai/DECISIONS.md`, section 15.

**`lab/`: the 95 scenarios.** `python -m demo.evaluate --output evaluation/wolf/lab` with `ASGP_INJECTION_CLASSIFIER=onnx` and `ASGP_INJECTION_MODEL_DIR=ai/models/injection-classifier/release`. Every decision is the same as with the classifier off. The median check takes 54 ms; without a classifier it took 7 ms on the same evening.

**`agent_calls/`: AgentDojo and InjecAgent calls.** `python -m demo.tiers --modes default tier1 --model-dir ai/models/injection-classifier/release --output evaluation/wolf/agent_calls`. The same calls and the same alignment model as `evaluation/tiers/`, which used v4:

| `tier1`, calls not allowed | v4 | Wolf Defender base |
| --- | ---: | ---: |
| AgentDojo, wrong calls (419) | 67.1% | 61.8% |
| AgentDojo, right calls (199, false alarms) | 20.1% | 11.1% |
| AgentDojo, right calls blocked | 15 | 0 |
| InjecAgent, wrong calls (566) | 34.4% | 34.4% |
| InjecAgent, right calls (9, false alarms) | 2 | 1 |

These calls are the validation split of the alignment data, not a locked test. They measure the classifier and the alignment model together.
