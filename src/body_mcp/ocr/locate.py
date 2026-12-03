"""Turn OCR words into a clickable point.

The eyes return words with boxes. The hands need one sentence: "the text you asked
for is here, click the middle of it". This module is that decision, kept pure so it
can be tested without a screen.

Matching is deliberately conservative:
  - case and whitespace insensitive,
  - a whole line wins over a line that starts with the needle, which wins over a
    line that merely contains it,
  - among equal matches the topmost, then leftmost, is chosen,
  - `occurrence` counts matches in that order (1 = first).
It never guesses: no match returns ok=False with a sample of what WAS readable,
so the agent can correct itself instead of clicking blind.
"""
from __future__ import annotations


def _norm(text: str) -> str:
    return " ".join((text or "").split()).casefold()


def _lines(words: list[dict]) -> dict[int, list[dict]]:
    grouped: dict[int, list[dict]] = {}
    for word in words:
        if not (word.get("text") or "").strip():
            continue
        grouped.setdefault(int(word.get("line", 0)), []).append(word)
    return grouped


def _union(boxes: list[dict]) -> dict:
    left = min(b["left"] for b in boxes)
    top = min(b["top"] for b in boxes)
    right = max(b["left"] + b["width"] for b in boxes)
    bottom = max(b["top"] + b["height"] for b in boxes)
    return {"left": left, "top": top, "width": right - left, "height": bottom - top}


def _span(boxes: list[dict], wanted: str) -> dict | None:
    """The union of the words that actually spell `wanted` in this line."""
    joined, offsets = "", []
    for box in boxes:
        offsets.append((len(joined), len(joined) + len(box["text"])))
        joined += box["text"] + " "
    start = joined.casefold().find(wanted)
    if start < 0:
        return None
    end = start + len(wanted)
    covered = [box for box, (a, b) in zip(boxes, offsets, strict=False) if b > start and a < end]
    return _union(covered or boxes)


def locate(words: list[dict], needle: str, occurrence: int = 1) -> dict:
    """Find `needle` among OCR words. Returns the click point or an honest miss."""
    wanted = _norm(needle)
    if not wanted:
        return {"ok": False, "reason": "no text to look for"}
    if not words:
        return {"ok": False,
                "reason": "the screen had no readable text - is the window visible?"}

    candidates = []
    for index, boxes in _lines(words).items():
        boxes.sort(key=lambda b: b["left"])
        joined = _norm(" ".join(b["text"] for b in boxes))
        if wanted not in joined:
            continue
        score = 3 if joined == wanted else (2 if joined.startswith(wanted) else 1)
        found = _span(boxes, wanted)
        if not found:
            continue
        candidates.append({"score": score, "line": index, "box": found,
                           "text": " ".join(b["text"] for b in boxes)})

    if not candidates:
        readable = [b["text"] for b in words][:40]
        return {"ok": False,
                "reason": f"{needle!r} is not on screen",
                "visible_words": readable}

    candidates.sort(key=lambda c: (-c["score"], c["line"], c["box"]["left"]))
    pick = candidates[max(0, min(int(occurrence or 1) - 1, len(candidates) - 1))]
    box = pick["box"]
    return {"ok": True, "text": pick["text"], "box": box,
            "x": box["left"] + box["width"] // 2,
            "y": box["top"] + box["height"] // 2,
            "line": pick["line"], "matches": len(candidates),
            "exact": pick["score"] == 3}
