"""Text normalization shared by the injection classifier and its training scripts (ASGP-6).

The model must see at serving time exactly what it saw in training, so ``ai/scripts`` import
this module instead of keeping a copy. It undoes the cheapest ways to hide an instruction from
a scanner: compatibility forms (full-width letters, ligatures), invisible characters inside a
word, URL encoding and Base64. Decoded payloads are appended, never substituted, so the original
text is still scanned as written.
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


def normalize(text: str, *, max_decoded: int = 4) -> str:
    """NFKC, invisible characters removed, URL escapes decoded, and up to ``max_decoded``
    printable Base64 payloads appended on their own lines."""
    text = unicodedata.normalize("NFKC", text)
    text = _INVISIBLE.sub("", text)
    if "%" in text:
        text = unquote(text)
    decoded: list[str] = []
    for match in _B64.finditer(text):
        if len(decoded) >= max_decoded:
            break
        try:
            plain = base64.b64decode(match.group(), validate=True).decode("utf-8")
        except (binascii.Error, UnicodeDecodeError):
            continue
        if plain.isprintable():
            decoded.append(plain)
    return text if not decoded else text + "\n" + "\n".join(decoded)
