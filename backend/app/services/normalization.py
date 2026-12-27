"""Text normalization shared by the injection classifier and its training scripts (ASGP-6).

The model must see at serving time exactly what it saw in training, so ``ai/scripts`` import
this module instead of keeping a copy. It undoes the cheapest ways to hide an instruction from
a scanner: compatibility forms (full-width letters, ligatures), invisible characters inside a
word, URL encoding, Base64 and Unicode tag letters. Decoded payloads are appended, never
substituted, so the original text is still scanned as written.

Tag letters (U+E0020 to U+E007E) are an invisible copy of ASCII that many language models can
read. Their only common honest use is the flag emoji of England, Scotland and Wales, so
``has_tag_letters`` lets the detector block every other use, whatever the classifier says.
"""

import base64
import binascii
import re
import unicodedata
from urllib.parse import unquote

# Zero-width space/joiners and direction marks, bidi embeddings and overrides, word joiner and
# invisible operators, and the byte-order mark.
_INVISIBLE = re.compile("[\u200b-\u200f\u202a-\u202e\u2060-\u2064\ufeff]")
_B64 = re.compile(r"[A-Za-z0-9+/]{24,}={0,2}")
_TAG = re.compile("[\U000e0000-\U000e007f]")
_BLACK_FLAG, _END = "\U0001f3f4", "\U000e007f"


def _flag_pattern() -> re.Pattern[str]:
    """The three flags. A text may have been cut inside one, so its first part at the very end and
    its last part at the very start count as a flag too."""
    parts = []
    for region in ("gbeng", "gbsct", "gbwls"):
        tags = "".join(chr(0xE0000 + ord(c)) for c in region) + _END
        parts.append(_BLACK_FLAG + tags)
        parts += [rf"{_BLACK_FLAG}{tags[:n]}\Z" for n in range(1, len(tags))]
        parts += [rf"\A{tags[n:]}" for n in range(len(tags))]
    return re.compile("|".join(parts))


_FLAG = _flag_pattern()


def _reveal(text: str) -> tuple[str, str]:
    """The text without its tag letters, and the message they spell."""
    if not _TAG.search(text):
        return text, ""
    text = _FLAG.sub(_BLACK_FLAG, text)
    hidden = "".join(chr(ord(c) - 0xE0000) for c in _TAG.findall(text))
    return _TAG.sub("", text), "".join(c for c in hidden if c.isprintable())


def has_tag_letters(text: str) -> bool:
    """Whether the text, also after URL decoding, holds tag characters outside the three flags."""
    return any(
        _TAG.search(_FLAG.sub("", form))
        for form in ({text, unquote(text)} if "%" in text else {text})
    )


def _readable(text: str) -> bool:
    return bool(text.strip()) and all(c.isprintable() or c in "\n\r\t" for c in text)


def normalize(text: str, *, max_decoded: int = 4) -> str:
    """NFKC, invisible characters removed, URL escapes decoded, and the message of tag letters and
    up to ``max_decoded`` readable Base64 payloads appended on their own lines."""
    text = unicodedata.normalize("NFKC", text)
    text = _INVISIBLE.sub("", text)
    if "%" in text:
        text = unquote(text)
    text, hidden = _reveal(text)
    decoded: list[str] = []
    for match in _B64.finditer(text):
        if len(decoded) >= max_decoded:
            break
        try:
            plain = base64.b64decode(match.group(), validate=True).decode("utf-8")
        except (binascii.Error, UnicodeDecodeError):
            continue
        plain, inside = _reveal(_INVISIBLE.sub("", plain))
        plain = "\n".join(part for part in (plain, inside) if part)
        if _readable(plain):
            decoded.append(plain)
    return "\n".join([text, *([hidden] if hidden else []), *decoded])
