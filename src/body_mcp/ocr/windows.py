"""OCR through Windows itself: `Windows.Media.Ocr`, no engine to install.

Tesseract is a separate download and RapidOCR needs a pip package plus model
weights. Windows 10/11 already ship an OCR engine and the language packs that go
with it, and its results include a **bounding box per word** - which is what lets
the hands click text the eyes just read on an app that exposes no UI tree (Qt,
Electron without a11y, canvas, games).

It runs through one short-lived `powershell.exe` because the WinRT projection is
only reachable from .NET. A full 1920x1080 screen takes ~2 s here; a window region
is faster.

Truth rules: a missing language pack returns the exact Settings path, an
unavailable engine says why, and confidence is None because this engine does not
report one - it is never invented.
"""
from __future__ import annotations

import base64
import sys

from .. import native
from .base import OcrProvider, OcrResult

_probe: dict | None = None


class WindowsOcrProvider(OcrProvider):
    name = "windows"
    label = "Windows built-in OCR (Windows.Media.Ocr, no install)"

    def available(self) -> dict:
        global _probe
        base = {"provider": self.name, "label": self.label, "path": "Windows.Media.Ocr",
                "languages": []}
        if sys.platform != "win32":
            return {**base, "available": False,
                    "reason": "Windows.Media.Ocr exists only on Windows"}
        if not native.available():
            return {**base, "available": False,
                    "reason": "powershell.exe was not found, so Windows' OCR is unreachable"}
        if _probe is None or not _probe.get("available"):
            # Only a success is worth caching. A probe that timed out once (a cold
            # worker on a loaded machine) used to be frozen into "Windows OCR is not
            # installed" for the rest of the process, so every later read failed
            # with a remedy that was wrong.
            info = native.ocr_languages(timeout=6.0)
            probe = {"available": bool(info.get("ok")) and bool(info.get("languages")),
                     "reason": info.get("reason", ""),
                     "languages": info.get("languages") or [],
                     "max_dimension": info.get("max_dimension"),
                     "install": info.get("install")}
            _probe = probe if probe["available"] else None
            return {**base, **probe}
        return {**base, **_probe}

    def recognize(self, png_bytes: bytes, language: str = "eng") -> OcrResult:
        if not png_bytes:
            return OcrResult(text="", provider=self.name, language=language,
                             warnings=["no image bytes"])
        info = native.ocr(base64.b64encode(png_bytes).decode(), language=language)
        if not info.get("ok"):
            return OcrResult(text="", provider=self.name, language=language,
                             warnings=[info.get("reason") or "the Windows OCR call failed"])
        lines = [str(line) for line in (info.get("lines") or [])]
        warnings = []
        wanted = native.language_tag(language)
        used = str(info.get("language") or "")
        if wanted and used and not used.lower().startswith(wanted):
            warnings.append(f"the OCR language pack {wanted!r} is not installed - "
                            f"used {used!r} instead")
        return OcrResult(
            text=str(info.get("text") or "\n".join(lines)),
            provider=self.name,
            language=used or language,
            confidence=None,
            duration_ms=int(info.get("duration_ms") or 0),
            lines=lines,
            words=list(info.get("words") or []),
            warnings=warnings,
        )


def reset_probe() -> None:
    """Forget the cached language probe (tests, and after a language pack change)."""
    global _probe
    _probe = None
