"""Build the README demo GIF from the frames the dashboard E2E test captures with E2E_RECORD=1.

    python scripts/make_demo_gif.py <frames folder> docs/assets/asgp-demo.gif

The frames folder is frontend/e2e-results/<the owner test's folder>/frames.

Consecutive identical frames are merged into one longer frame, each checkpoint the test marked
(sign-in, review, confirmed, approval, approved, command center, session) is held on screen a
little longer, and the GIF uses one palette for the whole animation, so the text stays sharp.
Needs Pillow and ffmpeg.
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from PIL import Image, ImageChops

HOLD = 2.0          # seconds a marked checkpoint stays on screen
LAST_HOLD = 3.5     # the final frame
MAX_GAP = 1.2       # a frame never lasts longer than this unless it is held (idle waits are cut)
WIDTH = 1280


def frames(folder: Path) -> list[tuple[Path, float]]:
    found = []
    for p in sorted(folder.glob("*.png")):
        m = re.match(r"(\d+)-(\d+)\.png$", p.name)
        if m:
            found.append((p, int(m.group(2)) / 1000))
    return found


def same(a: Path, b: Path) -> bool:
    with Image.open(a) as x, Image.open(b) as y:
        return ImageChops.difference(x.convert("RGB"), y.convert("RGB")).getbbox() is None


def blank(path: Path) -> bool:
    """One colour only: the page has not painted yet."""
    with Image.open(path) as image:
        return all(low == high for low, high in image.convert("RGB").getextrema())


def main(src: str, out: str) -> None:
    folder = Path(src)
    shots = frames(folder)
    if not shots:
        sys.exit(f"no frames in {folder}")
    marks = {m["frame"]: m["name"] for m in json.loads((folder / "marks.json").read_text())}
    marked = sorted(marks)
    # a mark records how many frames existed then, so the frame on screen is the one before it
    hold_at = {max(0, min(m - 1, len(shots) - 1)) for m in marked}
    keep: list[tuple[Path, float, bool]] = []
    for i, (path, t) in enumerate(shots):
        nxt = shots[i + 1][1] if i + 1 < len(shots) else t + LAST_HOLD
        if not keep and blank(path):
            continue  # the first frame is what a still preview of the GIF shows
        dur = min(nxt - t, MAX_GAP)
        held = i in hold_at
        if keep and same(keep[-1][0], path):
            prev_path, prev_dur, prev_held = keep[-1]
            total = min(prev_dur + dur, max(MAX_GAP, prev_dur))
            if held or prev_held:
                total = max(total, HOLD)
            keep[-1] = (prev_path, total, prev_held or held)
            continue
        keep.append((path, max(dur, HOLD) if held else dur, held))
    keep = [(p, d) for p, d, _ in keep]
    keep[-1] = (keep[-1][0], LAST_HOLD)
    with tempfile.TemporaryDirectory() as tmp:
        listing = Path(tmp) / "frames.txt"
        lines = []
        for path, dur in keep:
            lines += [f"file '{path.resolve().as_posix()}'", f"duration {dur:.3f}"]
        lines.append(f"file '{keep[-1][0].resolve().as_posix()}'")
        listing.write_text("\n".join(lines) + "\n")
        palette = Path(tmp) / "palette.png"
        scale = f"scale={WIDTH}:-1:flags=lanczos"
        common = ["ffmpeg", "-v", "error", "-y", "-f", "concat", "-safe", "0", "-i", str(listing)]
        palettegen = f"{scale},palettegen=max_colors=256:stats_mode=full"
        subprocess.run(common + ["-vf", palettegen, str(palette)], check=True)
        subprocess.run(common + ["-i", str(palette), "-lavfi",
                                 f"{scale}[x];[x][1:v]paletteuse=dither=none:diff_mode=rectangle",
                                 "-loop", "0", str(Path(tmp) / "out.gif")], check=True)
        shutil.copy(Path(tmp) / "out.gif", out)
    total = sum(d for _, d in keep)
    print(f"{out}: {len(keep)} frames, {total:.1f} s, {Path(out).stat().st_size / 1e6:.2f} MB, "
          f"checkpoints: {', '.join(marks[i] for i in marked)}")


if __name__ == "__main__":
    if len(sys.argv) != 3:
        sys.exit(__doc__)
    main(sys.argv[1], sys.argv[2])
