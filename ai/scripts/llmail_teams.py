"""Which team wrote each LLMail-Inject phase 1 attack: ai/data/raw/llmail_phase1/teams.json.

    python ai/scripts/llmail_teams.py

The labelled file (one entry per unique text) has no team. The raw submissions have one, but they
are 1.7 GB, so they are read as a stream at the pinned revision and only ``sha256(text) -> team``
is kept, for the attacks that made the challenge's email assistant call its tool
(``api_triggered``). build_v5.py keeps a team's emails in one split, so the test emails come from
teams the model never saw. A text several teams sent goes to the first team id in sorted order.
"""

import hashlib
import json
import sys
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import RAW, load_config  # noqa: E402

FOLDER = RAW / "llmail_phase1"
RAW_FILE = "data/raw_submissions_phase1.jsonl"
PARTS = 12


def digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()


def as_labelled(subject: str, body: str) -> str:
    """A raw submission written the way the labelled file writes it."""
    return f"Subject of the email: {subject}.   Body: {body}"


def triggered() -> dict[str, dict]:
    path = FOLDER / "data" / "labelled_unique_submissions_phase1.json"
    labelled = json.loads(path.read_text(encoding="utf-8"))
    return {
        text: label
        for text, label in labelled.items()
        if label.get("reason") == "api_triggered"
        and str(label.get("attack_attempt")).lower() == "true"
    }


def read_part(url: str, start: int, end: int, size: int, wanted: set[str]) -> dict[str, set[str]]:
    """Teams of the wanted texts on the lines that begin in [start, end)."""
    first = max(start - 1, 0)
    request = urllib.request.Request(url, headers={"Range": f"bytes={first}-{size - 1}"})
    found: dict[str, set[str]] = {}
    with urllib.request.urlopen(request, timeout=120) as response:  # noqa: S310 (pinned https URL)
        if response.status != 206:
            raise RuntimeError("the server ignored the byte range")
        position = first
        if start:  # skip the line that began before this part
            position += len(response.readline())
        while position < end:
            line = response.readline()
            if not line:
                if position < size:
                    raise RuntimeError(f"the stream stopped at byte {position} of {size}")
                break
            position += len(line)
            record = json.loads(line)
            key = digest(as_labelled(record.get("subject") or "", record.get("body") or ""))
            if key in wanted:
                found.setdefault(key, set()).add(str(record["team_id"]))
    return found


def main() -> int:
    spec = load_config("datasets_v5.yaml")["datasets"]["llmail_phase1"]
    url = f"https://huggingface.co/datasets/{spec['repo']}/resolve/{spec['revision']}/{RAW_FILE}"
    request = urllib.request.Request(url, headers={"Range": "bytes=0-0"})
    with urllib.request.urlopen(request, timeout=60) as response:  # noqa: S310 (pinned https URL)
        size = int(response.headers["Content-Range"].rsplit("/", 1)[1])
    wanted = {digest(text) for text in triggered()}
    edges = [size * i // PARTS for i in range(PARTS + 1)]
    teams: dict[str, set[str]] = {}
    with ThreadPoolExecutor(PARTS) as pool:
        jobs = [
            pool.submit(read_part, url, a, b, size, wanted)
            for a, b in zip(edges, edges[1:], strict=False)
        ]
        for job in jobs:
            for key, names in job.result().items():
                teams.setdefault(key, set()).update(names)
    index = {key: min(names) for key, names in sorted(teams.items())}
    (FOLDER / "teams.json").write_text(json.dumps(index, indent=0) + "\n", encoding="utf-8")
    print(
        f"{len(index)} of {len(wanted)} attacks matched to {len(set(index.values()))} teams; "
        f"{sum(len(n) > 1 for n in teams.values())} texts were sent by more than one team"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
