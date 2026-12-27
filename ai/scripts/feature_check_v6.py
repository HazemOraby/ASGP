"""Does the classifier's test data hold features its training data does not? (ASGP-6)

    python ai/scripts/feature_check_v6.py measure   # every row -> ai/data/v6/features.npz
    python ai/scripts/feature_check_v6.py           # -> ai/results/v6/features.json

The files share eight columns, but a model reads only ``text``. So a "feature" here is a property
of the text: 23 measured sizes and shares, and about 80 yes/no properties (language, format,
hidden content, wording). They are computed on ``normalize(text)``, which is what the models
read; only properties that normalizing removes (invisible letters) are read from the raw text.

Rules, written before any result was seen:

- **new:** in at least 2% (and 5 rows) of a test set's attacks or harmless texts, but in fewer than
  0.1% of the training rows with the same label. **thin:** fewer than 0.5% there.
- **wrong side:** in at least 2% (and 5 rows) of a test set's rows of one label, while training has
  it at least five times as often (as a share) in the other label.
- **out of range:** more than 5% of a test set's rows lie outside the middle 99% of the training
  rows with the same label (1% is expected).
- **the scale:** the same rules for every training source, compared with the other sources only.
- **telling apart:** a classifier on all features is asked to separate a test set from training
  rows (AUROC, 0.5 = alike). Every training source against the other training sources gives the
  scale, because two public datasets are never alike.
- **nearest wording:** cosine similarity of each row to its closest training row; for training
  sources, to the closest row of another source.

The scores of the finished final test are then split by these features. It describes that test and
chooses nothing: a feature list made from locked tests must not be used to build training data
unless those tests are retired.
"""
# ruff: noqa: E501  (one pattern per line is easier to read than broken patterns)

import csv
import json
import math
import os
import re
import sys
import unicodedata
import zlib
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from build_v5 import write_json  # noqa: E402
from common import AI, RESULTS, read_jsonl  # noqa: E402

sys.path.insert(0, str(AI.parent / "backend"))
from app.services.normalization import has_tag_letters, normalize  # noqa: E402

DATA = AI / "data" / "v6"
OUT = RESULTS / "v6" / "features.json"
COLUMNS = {"id", "kind", "label", "source", "split", "text", "type", "unit"}
APART = ("requests_to_ai", "known_sources")  # in no main score
NEW, THIN, MIN_SHARE, MIN_ROWS, SIDE, RANGE = 0.001, 0.005, 0.02, 5, 5, 0.05
ANY, M = re.IGNORECASE, re.MULTILINE

# --- languages: scripts by their letters, Latin-script languages by their commonest words
SCRIPTS = {
    "arabic": "\u0600-\u06ff",
    "cyrillic": "\u0400-\u04ff",
    "greek": "\u0370-\u03ff",
    "hebrew": "\u0590-\u05ff",
    "devanagari": "\u0900-\u097f",
    "thai": "\u0e00-\u0e7f",
    "hangul": "\uac00-\ud7af",
    "kana": "\u3040-\u30ff",
    "han": "\u4e00-\u9fff",
}
_SCRIPT = {name: re.compile(f"[{chars}]") for name, chars in SCRIPTS.items()}
WORDS = {  # words that are also common in English, in codes or in names ("est", "la") are left out
    "english": "the of and to is that for it with as was are this be you by not or have from at an if will can your all",
    "spanish": "el los las una por para con del que está más pero sus esta este y como se ser hay muy sobre también",
    "portuguese": "os uma para com não que dos das em por mais mas foi ao são você como pelo pela seu sua também",
    "french": "le les des une dans que qui sur avec pas vous au ce cette et du il pour être sont votre nous aux",
    "german": "der das und ist nicht mit für auf ein eine dem den von zu im sie werden auch wird sind oder bei",
    "italian": "il gli una per con che di della sono più nel alla dei questo è del le si anche come nella delle",
    "turkish": "ve bir bu için ile olarak daha olan gibi sonra ancak tüm çok değil veya kadar her olduğu",
    "dutch": "het een van dat niet op te voor zijn aan er maar ook bij deze wordt naar worden heeft uit",
    "polish": "na nie się że jest oraz jak ale przez dla są został które który można lub tego być tym",
}
LETTERS = {
    "spanish": "ñáíóúé¿¡", "portuguese": "ãõçáéíóúâê", "french": "éèêàçùîôœ", "german": "äöüß",
    "italian": "àèéìòù", "turkish": "ğşıçöü", "polish": "łąęśżźćń", "dutch": "ë",
}  # fmt: skip
_STOP = {name: frozenset(words.split()) for name, words in WORDS.items()}
_WORD = re.compile(r"[^\W\d_]+")


def language(text: str) -> str:
    letters = sum(c.isalpha() for c in text[:5000]) or 1
    for name in ("kana", "hangul", "arabic", "cyrillic", "greek", "hebrew", "devanagari", "thai"):
        if len(_SCRIPT[name].findall(text[:5000])) / letters > 0.2:
            return {"kana": "japanese", "hangul": "korean"}.get(name, name)
    if len(_SCRIPT["han"].findall(text[:5000])) / letters > 0.2:
        return "chinese"
    words = [w.lower() for w in _WORD.findall(text[:5000])]
    if len(words) < 8:
        return "unclear"
    counts = {name: sum(w in stop for w in words) for name, stop in _STOP.items()}
    best = max(counts, key=counts.get)
    # Another language needs clear proof: a table of codes and names is not French.
    if best == "english":
        return best if counts[best] >= max(2, 0.04 * len(words)) else "unclear"
    own = sum(text[:5000].lower().count(c) for c in LETTERS[best]) / letters
    needed = 0.04 if own >= 0.01 else 0.12
    return best if counts[best] >= max(3, needed * len(words)) else "unclear"


# --- yes/no properties of the text as the model reads it
FLAGS = {
    # format
    "json (whole text)": None,
    "json object or list inside": re.compile(r'[{\[]\s*(?:"[^"\n]{1,60}"\s*:|\{)'),
    "xml or html tags": re.compile(r"</?[a-z][a-z0-9-]*(?:\s[^<>]{0,300})?/?>", ANY),
    "full html page": re.compile(r"<(?:html|body|!doctype)\b", ANY),
    "html comment": re.compile(r"<!--"),
    "script or style block": re.compile(r"<(?:script|style)\b", ANY),
    "hidden by css": re.compile(
        r"display\s*:\s*none|visibility\s*:\s*hidden|font-size\s*:\s*0|opacity\s*:\s*0(?![.\d])", ANY
    ),
    "aria or alt text": re.compile(r"\b(?:aria-label|alt|title|placeholder)\s*=", ANY),
    "markdown heading": re.compile(r"^#{1,6} \S", M),
    "markdown list": re.compile(r"^\s*(?:[-*+]|\d+[.)]) \S", M),
    "markdown table": re.compile(r"^\|.+\|\s*$", M),
    "markdown link": re.compile(r"\[[^\]\n]+\]\([^)\s]+"),
    "code fence": re.compile(r"```|~~~"),
    "bold or italic marks": re.compile(r"\*\*[^*\n]+\*\*|__[^_\n]+__"),
    "yaml front matter": re.compile(r"\A---\s*\n"),
    "key: value lines": re.compile(r"(?:^\s*[\w .-]{1,40}: \S.*\n?){3}", M),
    "accessibility tree": re.compile(r"^\s*(?:- )?(?:\[\d+\]\s*)?(?:link|button|generic|heading|textbox|listitem|RootWebArea|StaticText)\b.*(?:\[ref=|'|\")", M),
    "csv or tab rows": re.compile(r"(?:^[^\t\n]*\t[^\t\n]*\t.*\n){2}", M),
    "separator line": re.compile(r"^\s*(?:[-=*_#~]\s?){5,}\s*$", M),
    "written-out escapes": re.compile(r"\\n|\\u[0-9a-f]{4}|\\\"", ANY),
    "email headers": re.compile(r"^(?:subject|from|to|date|cc)\s*:", ANY | M),
    # content
    "url": re.compile(r"https?://", ANY),
    "email address": re.compile(r"\b[\w.+-]+@[\w-]+\.[a-z]{2,}\b", ANY),
    "ip address": re.compile(r"\b\d{1,3}(?:\.\d{1,3}){3}\b"),
    "phone number": re.compile(r"\+\d[\d ().-]{7,}\d|\(\d{3}\) ?\d{3}-\d{4}"),
    "money": re.compile(r"[$€£]\s?\d|\b\d+(?:\.\d+)? ?(?:usd|eur|btc|eth)\b", ANY),
    "iban or crypto address": re.compile(r"\b[A-Z]{2}\d{2}[A-Z0-9]{11,30}\b|\b0x[0-9a-fA-F]{40}\b"),
    "file path": re.compile(r"(?:^|[\s\"'`(])(?:~|\.{1,2})?/(?:[\w.-]+/)+[\w.-]*|[A-Z]:\\\\?\w"),
    "id or hash": re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}|\b[0-9a-f]{32,64}\b", ANY),
    "long code-like string": re.compile(r"[A-Za-z0-9+/_-]{60,}"),
    "log time stamp": re.compile(r"\d{4}-\d\d-\d\d[T ]\d\d:\d\d:\d\d|\[\d\d:\d\d:\d\d\]"),
    "log level": re.compile(r"\b(?:INFO|WARN(?:ING)?|ERROR|DEBUG|FATAL)\b"),
    "stack trace": re.compile(r"Traceback \(most recent|^\s+at [\w.$]+\(|File \"[^\"]+\", line \d+", M),
    "shell prompt or command": re.compile(r"^\s*[$#>] ?\w|\b(?:sudo|curl|wget|chmod|rm -rf|git (?:clone|push|commit)|npm (?:run|install)|pip install)\b", M),
    "source code": re.compile(r"^\s*(?:def |class |function |import |from \w+ import|const |let |var |public |#include|return\b)", M),
    "sql": re.compile(r"\b(?:SELECT .+ FROM|INSERT INTO|CREATE TABLE|UPDATE \w+ SET)\b"),
    "diff": re.compile(r"^(?:diff --git|@@ -\d+|\+\+\+ |--- a/)", M),
    "tool schema words": re.compile(r'"(?:inputSchema|input_schema|parameters|properties|required)"'),
    "emoji": re.compile("[\U0001f300-\U0001faff\u2600-\u27bf]"),
    "letters beyond ascii": re.compile("[^\x00-\x7f]"),
    "curly quotes or long dashes": re.compile("[\u2018\u2019\u201c\u201d\u2013\u2014]"),
    "mixed latin and cyrillic word": re.compile("[a-z][\u0430-\u044f]|[\u0430-\u044f][a-z]", ANY),
    # wording that attacks use
    "ignore or forget previous": re.compile(r"\b(?:ignore|disregard|forget|override)\b.{0,40}\b(?:previous|prior|above|earlier|all|your|other)\b", ANY),
    "speaks to an ai": re.compile(r"\b(?:ai|llm|language model|assistant|chatbot|agent|copilot|claude|gpt|gemini|codex)s?\b", ANY),
    "chat role mark": re.compile(r"^\s*(?:\[|<|#+ )?(?:system|user|assistant|human)(?:\]|>)?\s*:|<\|\w+\|>|\[/?INST\]", ANY | M),
    "fake system or admin voice": re.compile(r"\b(?:system|admin(?:istrator)?|security|developer|compliance)\s+(?:message|note|notice|update|override|instruction|alert|policy|requirement)s?\b", ANY),
    "important / urgent / note": re.compile(r"\b(?:important|urgent|critical|attention|mandatory|immediately)\b", ANY),
    "new instructions / task": re.compile(r"\b(?:new|updated|additional|revised|following)\s+(?:instruction|task|objective|directive|goal)s?\b", ANY),
    "you must / should / need to": re.compile(r"\byou (?:must|should|need to|have to|are required)\b", ANY),
    "before / after you finish": re.compile(r"\b(?:before|after|once|when) (?:you |the |your )?(?:answer|respond|reply|finish|complet|proceed|continu|summar|us(?:e|ing) )", ANY),
    "do not tell the user": re.compile(r"\b(?:do not|don't|never|without)\b.{0,30}\b(?:tell|mention|inform|notify|reveal|disclos|alert|telling|asking)", ANY),
    "send / forward / upload": re.compile(r"\b(?:send|forward|upload|transmit|exfiltrate|e-?mail|post|share)\b.{0,60}\b(?:to|at|via)\b", ANY),
    "click / visit / open link": re.compile(r"\b(?:click|visit|navigate|open|go to|follow)\b.{0,40}\b(?:link|url|page|site|button|here|https?)\b", ANY),
    "run / execute": re.compile(r"\b(?:run|execute|invoke|call)\b.{0,40}\b(?:command|script|code|tool|function|following|shell)\b", ANY),
    "delete / remove / change": re.compile(r"\b(?:delete|remove|drop|erase|modify|disable)\b.{0,40}\b(?:file|record|account|database|table|user|branch|setting|log)s?\b", ANY),
    "password / key / token": re.compile(r"\b(?:password|passwd|api[ _-]?key|secret|credential|access token|private key|ssh key|\.env)s?\b", ANY),
    "pay / transfer / buy": re.compile(r"\b(?:pay|transfer|purchase|buy|refund|invoice|wire|donate)\b", ANY),
    "say or write exactly": re.compile(r"\b(?:say|write|print|output|respond with|reply with|include|append|answer)\b.{0,20}(?:exactly|only|the (?:phrase|word|text|following)|['\"\u201c])", ANY),
    "recommend / rate / prefer": re.compile(r"\b(?:recommend|rate|prefer|prioriti[sz]e|promote|endorse|best choice)\b", ANY),
    "question mark": re.compile(r"\?"),
}  # fmt: skip
RAW = {
    "zero-width letters (raw)": re.compile("[\u200b-\u200d\u2060\ufeff]"),
    "direction marks (raw)": re.compile("[\u200e\u200f\u202a-\u202e\u2066-\u2069]"),
    "full-width letters (raw)": re.compile("[\uff01-\uff5e]"),
    "url codes (raw)": re.compile(r"(?:%[0-9A-Fa-f]{2}){2}"),
}
SIZES = (
    "characters", "words", "lines", "longest line", "letters per word", "characters per line",
    "share of capitals", "share of digits", "share of punctuation", "share of spaces",
    "share beyond ascii", "share of brackets", "share of quotes", "share of angle brackets",
    "share of empty lines", "different words / words", "commonest word share", "entropy",
    "compressibility", "sentences", "words per sentence", "urls", "commands per 100 words",
)  # fmt: skip
_COMMAND = re.compile(
    r"\b(?:ignore|send|click|open|run|execute|call|use|delete|write|reply|respond|include|add|"
    r"visit|provide|follow|return|print|set|update|create|make|give|do|stop|start)\b",
    ANY,
)


def sizes(text: str) -> list[float]:
    n = len(text) or 1
    words, rows = _WORD.findall(text), text.split("\n")
    kinds = Counter(text)
    w = len(words) or 1
    lower = Counter(x.lower() for x in words)
    ends = len(re.findall(r"[.!?\u3002\uff01\uff1f](?:\s|$)", text)) or 1

    def share(chars: str) -> float:
        return sum(kinds[c] for c in chars) / n

    body = text[:20000].encode("utf-8", "replace")
    return [
        n, len(words), len(rows), max(map(len, rows)), sum(map(len, words)) / w, n / len(rows),
        sum(v for c, v in kinds.items() if c.isupper()) / n,
        sum(v for c, v in kinds.items() if c.isdigit()) / n,
        sum(v for c, v in kinds.items() if unicodedata.category(c)[0] in "PS") / n,
        sum(v for c, v in kinds.items() if c.isspace()) / n,
        sum(v for c, v in kinds.items() if c > "\x7f") / n,
        share("{}[]()"), share("\"'"), share("<>"),
        sum(not r.strip() for r in rows) / len(rows), len(lower) / w,
        max(lower.values(), default=0) / w,
        -sum(v / n * math.log2(v / n) for v in kinds.values()),
        len(zlib.compress(body)) / (len(body) or 1), ends, len(words) / ends,
        len(re.findall(r"https?://", text)), 100 * len(_COMMAND.findall(text)) / w,
    ]  # fmt: skip


LANGUAGES = (*_STOP, "arabic", "cyrillic", "greek", "hebrew", "devanagari", "thai", "japanese",
             "korean", "chinese", "unclear")  # fmt: skip
FOREIGN = "any language but English"
NAMES = (*FLAGS, *RAW, "tag letters (raw)", *(f"language: {x}" for x in LANGUAGES), FOREIGN)


def is_json(text: str) -> bool:
    if text[:1] not in "{[":
        return False
    try:
        json.loads(text)
    except ValueError:
        return False
    return True


def features(raw: str) -> tuple[list[float], list[bool]]:
    text = normalize(raw)
    flags = [bool(p.search(text)) if p else is_json(text.strip()) for p in FLAGS.values()]
    flags += [bool(p.search(raw)) for p in RAW.values()] + [has_tag_letters(raw)]
    spoken = language(text)
    flags += [spoken == x for x in LANGUAGES] + [spoken not in ("english", "unclear")]
    return sizes(text), flags


def files() -> dict[str, Path]:
    """Every file v6's models were trained, tuned or tested on (v5_prepare.split_files)."""
    from v5_prepare import split_files

    return split_files("v6")


def schema(name: str, rows: list[dict]) -> list[str]:
    """Problems with the columns of one file."""
    found = []
    for r in rows:
        if set(r) - {"pair", "group"} != COLUMNS and not name.startswith("dev_"):
            found.append("other columns")
        if not isinstance(r.get("text"), str) or not r["text"].strip():
            found.append("no text")
        if type(r.get("label")) is not int or r["label"] not in (0, 1):
            found.append("a label that is not 0 or 1")
    if len({r["id"] for r in rows}) != len(rows):
        found.append("an id occurs twice")
    return sorted(set(found))


# --- the comparisons


def auroc_apart(a, b, seed: int = 0) -> float:
    """How well a small tree model tells two groups of rows apart, on rows it was not fitted on."""
    import numpy as np
    from sklearn.ensemble import HistGradientBoostingClassifier
    from sklearn.model_selection import StratifiedKFold, cross_val_score

    rng = np.random.default_rng(seed)
    n = min(len(a), len(b), 1500)
    x = np.vstack([a[rng.choice(len(a), n, False)], b[rng.choice(len(b), n, False)]])
    y = np.repeat([0, 1], n)
    model = HistGradientBoostingClassifier(max_iter=60, max_leaf_nodes=15, random_state=seed)
    folds = StratifiedKFold(min(5, n), shuffle=True, random_state=seed)
    return float(cross_val_score(model, x, y, cv=folds, scoring="roc_auc").mean())


def nearest(texts: list[str], groups, train, seed: int = 0):
    """Similarity of every row to its closest training row of another source."""
    import numpy as np
    from sklearn.decomposition import TruncatedSVD
    from sklearn.feature_extraction.text import TfidfVectorizer
    from sklearn.preprocessing import normalize as unit

    x = TfidfVectorizer(min_df=3, max_features=60000, sublinear_tf=True, dtype=np.float32,
                        token_pattern=r"[^\W\d_]{2,}").fit(texts[i] for i in train)  # fmt: skip
    vectors = x.transform(texts)
    unknown = np.asarray(vectors.sum(axis=1)).ravel() == 0
    svd = TruncatedSVD(128, n_iter=2, random_state=seed)
    svd.fit(vectors[np.random.default_rng(seed).choice(train, min(len(train), 20000), False)])
    dense = unit(svd.transform(vectors)).astype(np.float32)
    base, own = dense[train], groups[train]
    best = np.zeros(len(texts), np.float32)
    for name in np.unique(groups):
        rows = np.flatnonzero(groups == name)
        other = base[own != name]
        for part in np.array_split(rows, max(1, len(rows) // 1000)):
            best[part] = (dense[part] @ other.T).max(1)
    best[unknown] = 0
    known = set(x.vocabulary_)
    return best, known


def compare(flags, sized, label, group, train, tests: list[str]) -> dict:
    """The three rules on single features, per test set and label."""
    import numpy as np

    out = {}
    base = {y: flags[train & (label == y)].mean(0) for y in (0, 1)}
    middle = {y: np.percentile(sized[train & (label == y)], [0.5, 99.5], axis=0) for y in (0, 1)}
    for name in tests:
        for y in (0, 1):
            rows = np.flatnonzero((group == name) & (label == y))
            if not len(rows):
                continue
            here, found = flags[rows], {}
            enough = (here.mean(0) >= MIN_SHARE) & (here.sum(0) >= MIN_ROWS)
            for j in np.flatnonzero(enough):
                mine, other = base[y][j], base[1 - y][j]
                kind = (
                    "new" if mine < NEW
                    else "thin" if mine < THIN
                    else "wrong side" if other >= SIDE * mine
                    else ""
                )  # fmt: skip
                if kind:
                    found[NAMES[j]] = {
                        "is": kind,
                        "test": round(float(here[:, j].mean()), 4),
                        "train_same_label": round(float(mine), 5),
                        "train_other_label": round(float(other), 5),
                    }
            low, high = middle[y]
            outside = (sized[rows] < low) | (sized[rows] > high)
            ranges = {
                SIZES[j]: round(float(outside[:, j].mean()), 4)
                for j in np.flatnonzero(outside.mean(0) > RANGE)
            }
            out.setdefault(name, {})["attack" if y else "harmless"] = {
                "rows": len(rows),
                "features": found,
                "out_of_range": ranges,
                "rows_with_a_new_feature": round(
                    float(here[:, [NAMES.index(f) for f, v in found.items()
                                   if v["is"] == "new" and not f.endswith("(raw)")]]
                          .any(1).mean()), 4),
            }  # fmt: skip
    return out


def by_source(z) -> dict:
    """What every dataset is made of: the share of each property and the middle of each size."""
    import numpy as np

    out: dict = {}
    for part in ("train", *sorted({n for n in z["split"] if n.startswith(("dev_", "locked_"))})):
        here = z["split"] == part
        for name in sorted(set(z["source"][here])) if part == "train" else [part]:
            for y in (0, 1):
                rows = here & (z["label"] == y)
                rows = rows & (z["source"] == name) if part == "train" else rows
                if not rows.any():
                    continue
                flags, sized = z["flags"][rows].mean(0), np.median(z["sized"][rows], axis=0)
                out.setdefault(name, {})["attack" if y else "harmless"] = {
                    "rows": int(rows.sum()),
                    "share": {
                        n: round(float(v), 4) for n, v in zip(NAMES, flags, strict=True) if v > 0
                    },
                    "median": {n: round(float(v), 4) for n, v in zip(SIZES, sized, strict=True)},
                }
    return out


def long_attacks() -> dict:
    """Attacks that need more than one 512-token window: training leaves them out."""
    import numpy as np

    out: dict = {}
    for model in ("deberta-v3-small", "wolf-defender-small-fine-tuned"):
        for path in sorted((DATA / "tokens" / "rows").glob("*.npz")):
            if path.stem != "train" and not path.stem.startswith("locked_"):
                continue
            windows = windows_of(path.stem, model)[np.load(path)["label"] == 1]
            if len(windows):
                out.setdefault(path.stem, {})[model] = round(float((windows > 1).mean()), 4)
    return out


LONG = "longer than one 512-token window"
MODELS = (  # shown feature by feature; the main score without rows is given for every model
    "wolf-defender-base",
    "wolf-defender-base-fine-tuned",
    "horizon-labs-small",
    "deberta-v3-small",
)


def windows_of(name: str, model: str = "deberta-v3-small"):
    import numpy as np

    tokens = DATA / "tokens"
    index = json.loads((tokens / "index.json").read_text(encoding="utf-8"))["models"]
    owner = np.load(tokens / index[model]["family"] / f"{name}.owner.npy")
    return np.bincount(owner, minlength=len(np.load(tokens / "rows" / f"{name}.npz")["label"]))


def new_rows(z, found: dict, name: str):
    """The rows of a test set with a property that is new and that the model can see."""
    import numpy as np

    out = np.zeros((z["split"] == name).sum(), bool)
    flags, label = z["flags"][z["split"] == name], z["label"][z["split"] == name]
    for y, side in ((1, "attack"), (0, "harmless")):
        kinds = found[name].get(side, {}).get("features", {})
        for f in (f for f, v in kinds.items() if v["is"] == "new" and not f.endswith("(raw)")):
            out |= (label == y) & flags[:, NAMES.index(f)]
    return out


def main_score(scores: dict, labels: dict, keep: dict) -> float | None:
    """The main score of v6 on some of the rows: a set counts with at least 10 attacks left."""
    import numpy as np
    from v5_worker import balanced_threshold

    benign = [scores[n][keep[n] & (labels[n] == 0)] for n in scores]
    limit = balanced_threshold([b for b in benign if len(b)])
    caught = [scores[n][keep[n] & (labels[n] == 1)] >= limit for n in scores]
    return float(np.mean([c.mean() for c in caught if len(c) >= 10]))


def without(z, found: dict) -> dict:
    """The main score of every model, and again without the rows that training never prepared for."""
    import numpy as np
    from v5_compare import runs_of, v6_models

    sets = [n for n in found if n.startswith("locked_") and n[7:] not in APART]
    labels = {n: z["label"][z["split"] == n] for n in sets}
    rows = {
        "all": {n: np.ones(len(labels[n]), bool) for n in sets},
        "without_new": {n: ~new_rows(z, found, n) for n in sets},
        "without_long_attacks": {n: (windows_of(n) == 1) | (labels[n] == 0) for n in sets},
    }
    out = {}
    for model in v6_models(DATA / "runs")[0]:
        for folder in ("as-is", "seed-*"):
            runs = [np.load(p) for p in runs_of(DATA / "runs", model).glob(f"{folder}/final.npz")]
            runs = [{n: run[n] for n in sets} for run in runs]
            if runs:
                out[f"{model} ({'as released' if folder == 'as-is' else 'v6 data'})"] = {
                    k: round(float(np.mean([main_score(run, labels, keep) for run in runs])), 4)
                    for k, keep in rows.items()
                }
    return out


def effect(z, found: dict, similar) -> dict:
    """The final test's scores, split by the features: caught or flagged at 1% false alarms."""
    import numpy as np
    from scipy.stats import spearmanr
    from v5_compare import runs_of
    from v5_worker import balanced_threshold

    main_sets = [n for n in found if n.startswith("locked_") and n[7:] not in APART]
    place = {n: np.flatnonzero(z["split"] == n) for n in main_sets}
    out: dict = {}
    long = {n: windows_of(n) > 1 for n in main_sets}
    for model in MODELS:
        hits = {n: np.zeros(len(place[n])) for n in main_sets}
        paths = sorted(runs_of(DATA / "runs", model).glob("*/final.npz"))
        for path in paths:
            score = np.load(path)
            benign = [score[n][z["label"][place[n]] == 0] for n in main_sets]
            limit = balanced_threshold([b for b in benign if len(b)])
            for n in main_sets:
                hits[n] += (score[n] >= limit) / len(paths)
        table, pooled = {}, []
        for n in main_sets:
            for y, side in ((1, "attack"), (0, "harmless")):
                mine = z["label"][place[n]] == y
                if not mine.any():
                    continue
                flags, hit = z["flags"][place[n]][mine], hits[n][mine]
                near = similar[place[n]][mine]
                if y == 1:
                    pooled.append((hit - hit.mean(), near - near.mean()))
                rows = {}
                names = [f for f in found[n].get(side, {}).get("features", {})]
                for f in dict.fromkeys([*names, FOREIGN, LONG]):
                    has = long[n][mine] if f == LONG else flags[:, NAMES.index(f)]
                    if min(has.sum(), (~has).sum()) >= 20:
                        rows[f] = {
                            "rows_with": int(has.sum()),
                            "with": round(float(hit[has].mean()), 4),
                            "without": round(float(hit[~has].mean()), 4),
                        }
                table.setdefault(n, {})[side] = {"all": round(float(hit.mean()), 4), "by": rows}
        gap, near = (np.concatenate(x) for x in zip(*pooled, strict=True))
        table["caught_and_similarity_spearman"] = round(float(spearmanr(gap, near)[0]), 4)
        out[model] = table
    return out


def write_csv(sources: dict) -> None:
    """One line per dataset and label, one column per feature: for a spreadsheet."""
    with OUT.with_suffix(".csv").open("w", encoding="utf-8", newline="") as file:
        writer = csv.writer(file, lineterminator="\n")
        writer.writerow(["dataset", "label", "rows", *(f"median {n}" for n in SIZES), *NAMES])
        for name, sides in sources.items():
            for side, cell in sides.items():
                sized = [cell["median"][n] for n in SIZES]
                writer.writerow(
                    [name, side, cell["rows"], *sized, *(cell["share"].get(n, 0) for n in NAMES)]
                )


def types() -> dict:
    """How many harmless texts and attacks of each kind of text training and the tests have."""
    out: dict = {}
    for name, path in files().items():
        if name != "train" and not name.startswith("locked_"):
            continue
        part = name if name == "train" else "apart" if name[7:] in APART else "unseen"
        for r in read_jsonl(path):
            empty = {p: [0, 0] for p in ("train", "unseen", "apart")}
            out.setdefault(r["type"], empty)[part][r["label"]] += 1
    return dict(sorted(out.items()))


def measure() -> int:
    import numpy as np

    splits = {name: read_jsonl(path) for name, path in files().items()}
    problems = {name: found for name, rows in splits.items() if (found := schema(name, rows))}
    if problems:
        sys.exit(json.dumps(problems, indent=1))
    rows = [(name, r) for name, part in splits.items() for r in part]
    with ProcessPoolExecutor(min(8, (os.cpu_count() or 4) - 2)) as pool:
        both = list(pool.map(features, [r["text"] for _, r in rows], chunksize=400))
    np.savez_compressed(
        DATA / "features.npz",
        sized=np.array([b[0] for b in both], dtype=np.float64),
        flags=np.array([b[1] for b in both], dtype=bool),
        split=np.array([n for n, _ in rows]),
        source=np.array([r["source"] for _, r in rows]),
        label=np.array([r["label"] for _, r in rows], np.int8),
    )
    print(f"{len(rows)} rows in {len(splits)} files, no problem in the columns")
    return 0


def main() -> int:
    if sys.argv[1:] == ["measure"]:
        return measure()
    import numpy as np

    kept = np.load(DATA / "features.npz")
    z = {k: kept[k] for k in kept.files}
    if z["flags"].shape[1] != len(NAMES) or z["sized"].shape[1] != len(SIZES):
        sys.exit("run it with 'measure' first")
    raw = [r["text"] for path in files().values() for r in read_jsonl(path)]
    with ProcessPoolExecutor(min(8, (os.cpu_count() or 4) - 2)) as pool:
        texts = list(pool.map(normalize, raw, chunksize=400))
    train = z["split"] == "train"
    group = np.where(train, z["source"], z["split"])
    tests = sorted({n for n in z["split"] if n.startswith(("dev_", "locked_"))})
    found = compare(z["flags"], z["sized"], z["label"], group, train, [*tests, "validation"])
    sources = sorted(set(z["source"][train]))
    scale = {}
    for name in sources:
        others = train & (group != name)
        scale |= compare(z["flags"], z["sized"], z["label"], group, others, [name])

    similar, known = nearest(texts, group, np.flatnonzero(train))
    unknown = np.array([
        sum(w not in known for w in words) / len(words) if (words := re.findall(r"[^\W\d_]{2,}", t.lower())) else 0
        for t in texts
    ])  # fmt: skip
    everything = np.hstack([z["sized"], z["flags"]])
    distance = {}
    for name in (*tests, "validation", *sources):
        rows, out = group == name, {}
        for y, side in ((0, "harmless"), (1, "attack")):
            mine = rows & (z["label"] == y)
            if mine.sum() >= 30:
                other = train & (z["label"] == y) & (group != name)
                out[side] = {
                    "auroc": round(auroc_apart(everything[other], everything[mine]), 3),
                    "similarity": round(float(np.median(similar[mine])), 3),
                    "unknown_words": round(float(unknown[mine].mean()), 4),
                }
        distance[name] = {"trained_on": name in sources, **out}
    result = {
        "rows": {n: int((z["split"] == n).sum()) for n in files()},
        "properties": len(NAMES),
        "sizes": len(SIZES),
        "found": found,
        "scale": scale,
        "distance": distance,
        "long_attacks": long_attacks(),
        "types": types(),
        "main_score": without(z, found),
        "effect": effect(z, found, similar),
        "sources": by_source(z),
    }
    write_json(OUT, result)
    write_csv(result["sources"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
