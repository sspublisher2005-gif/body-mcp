"""Zero-install Windows bridge: UI Automation and OCR through Windows' own APIs.

Why this exists: `pywinauto` and Tesseract are extra installs, and most Windows
machines have neither. Windows already ships a UI Automation client
(UIAutomationClient, in .NET Framework) and a full OCR engine
(Windows.Media.Ocr). One `powershell.exe` reaches both, so eyes and hands work on
a stock Windows 10/11 machine without installing anything.

That process is kept warm per script (`uia`, `ocr`): the first call pays the
startup, later calls do not. Measured on a 43-control Notepad window: 3.15 s cold
vs 0.33-0.43 s warm, same 43 controls / 36 named. What remains is the tree walk,
not the startup. A worker that times out or dies is killed and replaced; if it
cannot start, the call falls back to the cold one-shot path instead of failing.

Measured cost on this machine (1920x1080, Windows 11): OCR ~1.9 s of actual work
(≈7 s per call cold); UI Automation ~2 s for a small window and ~3.6 s for a
3010-node Chromium window in a cold process. Most of a cold call is PowerShell +
.NET assembly loading, not the walk itself. Callers are told which path they used.

Truth rules:
  - every call reports what actually happened; a missing language pack, an app that
    exposes no accessibility names (Qt, canvas, games) or a denied UIA pattern is
    returned as a reason, never as a silent success,
  - nothing user-owned is written to disk: the request goes in over stdin and the
    answer comes back on stdout. Only this module's own script text is cached in
    TEMP, so a second call does not pay to parse it again.

`powershell.exe` (5.1) is used on purpose: PowerShell 7 has neither the WinRT
projections nor the .NET Framework UIAutomation assemblies.
"""
from __future__ import annotations

import atexit
import contextlib
import hashlib
import json
import os
import queue
import shutil
import subprocess
import sys
import tempfile
import threading
import time

CREATE_NO_WINDOW = 0x08000000
DEFAULT_TIMEOUT = 40.0
MAX_TIMEOUT = 120.0
# A warm powershell.exe holds the .NET automation assemblies in memory, so it is
# not free: release it after this many idle seconds instead of keeping it forever.
WORKER_IDLE_SECONDS = 120.0

_SCRIPT_DIR = os.path.join(tempfile.gettempdir(), "body_mcp_native")
_exe_cache: str | None | bool = False


def powershell() -> str | None:
    """Path to Windows PowerShell 5.1, or None. Cached (one PATH lookup)."""
    global _exe_cache
    if _exe_cache is not False:
        return _exe_cache  # type: ignore[return-value]
    found = None
    if sys.platform == "win32":
        found = shutil.which("powershell.exe") or shutil.which("powershell")
        if not found:
            candidate = os.path.join(os.environ.get("SYSTEMROOT", r"C:\Windows"),
                                     "System32", "WindowsPowerShell", "v1.0",
                                     "powershell.exe")
            if os.path.isfile(candidate):
                found = candidate
    _exe_cache = found
    return found


def available() -> bool:
    """Is the zero-install bridge usable here? (Cheap: no execution.)"""
    return powershell() is not None


def _script_path(name: str, text: str) -> str:
    """Cache this module's own script text in TEMP (never user data)."""
    os.makedirs(_SCRIPT_DIR, exist_ok=True)
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]
    path = os.path.join(_SCRIPT_DIR, f"{name}-{digest}.ps1")
    if not os.path.exists(path):
        with open(path, "w", encoding="utf-8", newline="\r\n") as handle:
            handle.write(text)
    return path


def _parse(raw: str) -> dict | None:
    """Pull the one JSON object out of a reply (PowerShell may add noise)."""
    text = (raw or "").strip()
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end < start:
        return None
    try:
        parsed = json.loads(text[start:end + 1])
    except Exception:
        return None
    return parsed if isinstance(parsed, dict) else None


def _run_once(script: str, name: str, payload: dict, timeout: float) -> dict:
    """Cold path: one powershell.exe per call (~1.5 s of startup)."""
    exe = powershell()
    if not exe:
        return {"ok": False, "reason": "powershell.exe was not found, so Windows' built-in "
                                       "UI Automation and OCR are unreachable here"}
    path = _script_path(name, script)
    flags = CREATE_NO_WINDOW if sys.platform == "win32" else 0
    try:
        completed = subprocess.run(
            [exe, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
             "-File", path],
            input=json.dumps(payload), capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=timeout,
            creationflags=flags,
        )
    except subprocess.TimeoutExpired:
        # subprocess.run already killed the child; nothing of ours is left running.
        return {"ok": False, "killed": True,
                "reason": f"the Windows {name} call exceeded {int(timeout)} s and was "
                          "stopped - the app was not touched further"}
    except Exception as exc:
        return {"ok": False, "reason": f"could not start powershell.exe: {exc}"}
    parsed = _parse(completed.stdout or "")
    if parsed is None:
        detail = (completed.stderr or completed.stdout or "").strip()[:400]
        return {"ok": False, "reason": f"the Windows {name} call produced no result "
                                       f"(exit {completed.returncode}): {detail}"}
    return parsed


class _Worker:
    """One long-lived powershell.exe speaking one JSON line per request.

    The cold path pays ~1.5 s to start PowerShell and load the .NET automation
    assemblies on every call; this process pays it once. It is disposable: a
    timeout kills it, and the next call starts a fresh one or falls back to the
    cold path, so a wedged worker can never wedge the body.
    """

    def __init__(self, name: str, script: str) -> None:
        self.name = name
        self.script = script
        self.digest = hashlib.sha256(script.encode("utf-8")).hexdigest()[:16]
        self._proc: subprocess.Popen | None = None
        self._replies: queue.Queue = queue.Queue()
        self._lock = threading.Lock()
        self._last_used = 0.0

    def _start(self) -> bool:
        exe = powershell()
        if not exe:
            return False
        path = _script_path(self.name, self.script)
        self._replies = queue.Queue()  # a dead pump must not answer for the new one
        env = dict(os.environ, BODY_MCP_WORKER="1")
        flags = CREATE_NO_WINDOW if sys.platform == "win32" else 0
        try:
            self._proc = subprocess.Popen(
                [exe, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                 "-File", path],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                text=True, encoding="utf-8", errors="replace", env=env,
                creationflags=flags,
            )
        except Exception:
            self._proc = None
            return False
        threading.Thread(target=self._pump, args=(self._proc, self._replies),
                         daemon=True).start()
        return True

    @staticmethod
    def _pump(proc: subprocess.Popen, replies: queue.Queue) -> None:
        try:
            for line in proc.stdout:
                replies.put(line)
        except Exception:
            pass
        finally:
            replies.put(None)  # EOF: the request in flight must fail, not hang

    def _stop(self) -> None:
        proc, self._proc = self._proc, None
        if proc is None:
            return
        with contextlib.suppress(Exception):
            proc.kill()
        with contextlib.suppress(Exception):
            proc.wait(timeout=5)

    def ask(self, payload: dict, timeout: float) -> dict | None:
        """Reply dict, or None when the worker is unusable (caller goes cold)."""
        with self._lock:
            if self._proc is None or self._proc.poll() is not None:
                self._stop()
                if not self._start():
                    return None
            self._last_used = time.monotonic()
            try:
                self._proc.stdin.write(json.dumps(payload) + "\n")
                self._proc.stdin.flush()
            except Exception:
                self._stop()
                return None
            deadline = time.monotonic() + timeout
            while True:
                left = deadline - time.monotonic()
                if left <= 0:
                    self._stop()
                    return {"ok": False, "killed": True,
                            "reason": f"the Windows {self.name} call exceeded "
                                      f"{int(timeout)} s and was stopped - the app was "
                                      "not touched further"}
                try:
                    line = self._replies.get(timeout=left)
                except queue.Empty:
                    continue
                if line is None:
                    self._stop()
                    return None
                parsed = _parse(line)
                if parsed is None:
                    continue  # noise (a stray warning), keep waiting for the reply
                return parsed

    def idle_seconds(self, now: float) -> float:
        return now - self._last_used

    def close(self) -> None:
        with self._lock:
            self._stop()


_workers: dict[tuple[str, str], _Worker] = {}
_worker_lock = threading.Lock()
_reaper_started = False


def worker_enabled() -> bool:
    """Kill switch for tests and for a machine where the warm process misbehaves."""
    return sys.platform == "win32" and os.environ.get("BODY_MCP_NO_WORKER") != "1"


def _reap_idle() -> None:
    while True:
        time.sleep(20.0)
        now = time.monotonic()
        with _worker_lock:
            stale = [w for w in _workers.values()
                     if w.idle_seconds(now) > WORKER_IDLE_SECONDS]
        for worker in stale:
            worker.close()


def _worker_for(name: str, script: str) -> _Worker:
    global _reaper_started
    key = (name, hashlib.sha256(script.encode("utf-8")).hexdigest()[:16])
    with _worker_lock:
        worker = _workers.get(key)
        if worker is None:
            worker = _workers[key] = _Worker(name, script)
        if not _reaper_started:
            _reaper_started = True
            threading.Thread(target=_reap_idle, daemon=True).start()
        return worker


def _close_workers() -> None:
    with _worker_lock:
        workers = list(_workers.values())
    for worker in workers:
        worker.close()


atexit.register(_close_workers)


def _run(script: str, name: str, payload: dict, timeout: float) -> dict:
    timeout = max(5.0, min(float(timeout or DEFAULT_TIMEOUT), MAX_TIMEOUT))
    if not powershell():
        return {"ok": False, "reason": "powershell.exe was not found, so Windows' built-in "
                                       "UI Automation and OCR are unreachable here"}
    # Only our own two scripts speak the worker protocol; anything else stays cold.
    if worker_enabled() and script in (_UIA_PS, _OCR_PS):
        reply = _worker_for(name, script).ask(payload, timeout)
        if reply is not None:
            return reply
    return _run_once(script, name, payload, timeout)


# --------------------------------------------------------------------------
# UI Automation: find a window, list its controls, invoke / set / read one.
# Pure .NET - no compiled helper, so no csc.exe and no 4 s compile per call.
# --------------------------------------------------------------------------
_UIA_PS = r"""$ErrorActionPreference = 'Stop'
try {
    [Console]::InputEncoding = [Text.Encoding]::UTF8
    [Console]::OutputEncoding = [Text.Encoding]::UTF8
} catch { }
Add-Type -AssemblyName UIAutomationClient
Add-Type -AssemblyName UIAutomationTypes
$AE = [System.Windows.Automation.AutomationElement]
$walker = [System.Windows.Automation.TreeWalker]::ControlViewWalker
$MAX = 400
$DEEP = 14

function Out($obj) {
    $obj | ConvertTo-Json -Depth 6 -Compress
    # End THIS request. A plain `return` only leaves Out(), so the rest of the
    # branch would run again with a half-built request and emit a second reply
    # (measured: clients desynced on every other call). `exit` would kill the
    # worker, so the request boundary catches this sentinel instead.
    throw 'BODY_MCP_DONE'
}

function Get-Info($el) {
    $r = $el.Current.BoundingRectangle
    [pscustomobject]@{
        name = "$($el.Current.Name)"; type = $el.Current.ControlType.ProgrammaticName;
        id = "$($el.Current.AutomationId)"; enabled = $el.Current.IsEnabled;
        left = [int]$r.X; top = [int]$r.Y;
        width = [int]$r.Width; height = [int]$r.Height
    }
}

function Find-Window($title) {
    $needle = "$title".Trim().ToLower()
    if ($needle -eq '') { return $null }
    $child = $walker.GetFirstChild($AE::RootElement)
    $partial = $null
    while ($null -ne $child) {
        try {
            $name = "$($child.Current.Name)"
            if ($name) {
                $low = $name.ToLower()
                if ($low -eq $needle) { return $child }
                if ($null -eq $partial -and $low.Contains($needle)) { $partial = $child }
            }
        } catch { }
        $child = $walker.GetNextSibling($child)
    }
    return $partial
}

function Get-Window($req) {
    # Prefer the handle the caller already resolved: matching by title here would
    # repeat the guess between two windows with the same title.
    if ($req.hwnd) {
        try { return [System.Windows.Automation.AutomationElement]::FromHandle([IntPtr][int]$req.hwnd) } catch { }
    }
    return Find-Window $req.title
}

function Get-Children($el) {
    $kids = New-Object System.Collections.ArrayList
    try {
        $c = $walker.GetFirstChild($el)
        while ($null -ne $c) { $null = $kids.Add($c); $c = $walker.GetNextSibling($c) }
    } catch { }
    # The leading comma keeps PowerShell from unrolling a 1-item list into a bare
    # element: indexing that element returns $null and the walk dies silently,
    # which used to make a perfectly readable window report "no accessibility names".
    return ,$kids
}

function Find-Controls($window, $name, $live) {
    $needle = "$name".Trim().ToLower()
    $out = New-Object System.Collections.ArrayList
    if ($needle -eq '') { return $out }
    $stack = New-Object System.Collections.Stack
    $stack.Push(@($window, 0))
    $seen = 0
    while ($stack.Count -gt 0 -and $seen -lt $MAX) {
        $item = $stack.Pop()
        $el = $item[0]; $depth = $item[1]
        $seen++
        if ($depth -gt 0) {
            try {
                $label = "$($el.Current.Name)"
                if ($label -and $label.ToLower().Contains($needle)) {
                    $isExact = ($label.ToLower() -eq $needle)
                    if ($live) {
                        # A snapshot cannot be invoked or written to; the caller needs
                        # the live AutomationElement itself.
                        $null = $out.Add([pscustomobject]@{ name = $label; exact = $isExact; el = $el })
                    } else {
                        $info = Get-Info $el
                        $info | Add-Member -NotePropertyName exact -NotePropertyValue $isExact
                        $null = $out.Add($info)
                    }
                    if ($isExact) { return ,$out }
                }
            } catch { }
        }
        if ($depth -lt $DEEP) {
            $kids = Get-Children $el
            for ($i = $kids.Count - 1; $i -ge 0; $i--) { $stack.Push(@($kids[$i], ($depth + 1))) }
        }
    }
    return ,$out
}

function Walk($root) {
    $out = New-Object System.Collections.ArrayList
    $stack = New-Object System.Collections.Stack
    $stack.Push(@($root, 0))
    while ($stack.Count -gt 0 -and $out.Count -lt $MAX) {
        $item = $stack.Pop()
        $el = $item[0]; $depth = $item[1]
        if ($depth -gt 0) {
            try {
                $info = Get-Info $el
                if ($info.width -gt 0 -and $info.height -gt 0) {
                    $info | Add-Member -NotePropertyName depth -NotePropertyValue $depth
                    $null = $out.Add($info)
                }
            } catch { }
        }
        if ($depth -lt $DEEP) {
            $kids = Get-Children $el
            for ($i = $kids.Count - 1; $i -ge 0; $i--) { $stack.Push(@($kids[$i], ($depth + 1))) }
        }
    }
    return ,$out
}

function Invoke-Request($req) {
try {
    switch ($req.cmd) {
        'ping' {
            Out @{ ok = $true; ui = 'uiautomationclient'; os = [Environment]::OSVersion.VersionString }
        }
        'windows' {
            $list = New-Object System.Collections.ArrayList
            $child = $walker.GetFirstChild($AE::RootElement)
            while ($null -ne $child -and $list.Count -lt 80) {
                try {
                    $info = Get-Info $child
                    if ($info.name -and $info.width -gt 0) { $null = $list.Add($info) }
                } catch { }
                $child = $walker.GetNextSibling($child)
            }
            Out @{ ok = $true; windows = $list }
        }
        'inspect' {
            $window = Get-Window $req
            if ($null -eq $window) {
                Out @{ ok = $false; reason = "no visible window whose title matches '$($req.title)'" }
            }
            $controls = Walk $window
            $named = @($controls | Where-Object { $_.name -or $_.id })
            Out @{ ok = $true; window = "$($window.Current.Name)"; controls = @($controls);
                count = $controls.Count; named = $named.Count; blind = ($named.Count -eq 0) }
        }
        'click' {
            $window = Get-Window $req
            if ($null -eq $window) {
                Out @{ ok = $false; reason = "no visible window whose title matches '$($req.title)'" }
            }
            $found = Find-Controls $window $req.name
            if ($found.Count -eq 0) {
                Out @{ ok = $false; reason = "no control named '$($req.name)' in that window" }
            }
            $exact = @($found | Where-Object { $_.exact })
            $target = $null
            if ($exact.Count -gt 0) { $target = $exact[0] }
            elseif ($found.Count -eq 1 -and $req.allow_partial) { $target = $found[0] }
            if ($null -eq $target) {
                Out @{ ok = $false; ambiguous = $true;
                    reason = "no control named exactly '$($req.name)'";
                    candidates = @($found | ForEach-Object { $_.name } | Select-Object -First 12) }
            }
            # Re-resolve to the live element (the list above is a snapshot).
            $el = Find-Controls $window $target.name $true
            $how = ''
            if ($el.Count -gt 0) {
                try {
                    $live = $el[0].el
                    $live.GetCurrentPattern([System.Windows.Automation.InvokePattern]::Pattern).Invoke()
                    $how = 'invoke'
                } catch { }
                if (-not $how) {
                    try {
                        $el[0].el.GetCurrentPattern([System.Windows.Automation.LegacyIAccessiblePattern]::Pattern).DoDefaultAction()
                        $how = 'legacy-accessible'
                    } catch { }
                }
                if (-not $how) {
                    try {
                        $el[0].el.GetCurrentPattern([System.Windows.Automation.SelectionItemPattern]::Pattern).Select()
                        $how = 'selection-item'
                    } catch { }
                }
                if (-not $how) {
                    try {
                        $el[0].el.GetCurrentPattern([System.Windows.Automation.TogglePattern]::Pattern).Toggle()
                        $how = 'toggle'
                    } catch { }
                }
            }
            Out @{ ok = $true; how = $(if ($how) { $how } else { 'point' });
                clicked = $target.name; rect = $target; window = "$($window.Current.Name)" }
        }
        'type' {
            $window = Get-Window $req
            if ($null -eq $window) {
                Out @{ ok = $false; reason = "no visible window whose title matches '$($req.title)'" }
            }
            $found = Find-Controls $window $req.name
            if ($found.Count -eq 0) {
                Out @{ ok = $false; reason = "no field named '$($req.name)' in that window" }
            }
            $exact = @($found | Where-Object { $_.exact })
            if ($exact.Count -eq 0) {
                Out @{ ok = $false; ambiguous = $true;
                    reason = "no field named exactly '$($req.name)'";
                    candidates = @($found | ForEach-Object { $_.name } | Select-Object -First 12) }
            }
            $el = (Find-Controls $window $exact[0].name $true)[0].el
            $how = ''
            $err = ''
            try {
                $el.GetCurrentPattern([System.Windows.Automation.ValuePattern]::Pattern).SetValue($req.text)
                $how = 'value-pattern'
            } catch { $err = "$($_.Exception.GetType().Name): $($_.Exception.Message)" }
            if (-not $how) {
                # Notepad and other classic fields expose no writable ValuePattern.
                # Report that honestly - naming the control's own hwnd lets the
                # caller set text without stealing focus; otherwise it needs keys.
                $native = 0
                try { $native = [int]$el.Current.NativeWindowHandle } catch { }
                Out @{ ok = $false; needs_keys = $true; into = $exact[0].name;
                    hwnd = $native; window = "$($window.Current.Name)";
                    reason = "this field does not accept text through UI Automation ($err); it needs real keystrokes or WM_SETTEXT" }
            }
            Out @{ ok = $true; how = $how; into = $exact[0].name; window = "$($window.Current.Name)";
                needs_keys = $false }
        }
        'read' {
            $window = Get-Window $req
            if ($null -eq $window) {
                Out @{ ok = $false; reason = "no visible window whose title matches '$($req.title)'" }
            }
            $found = Find-Controls $window $req.name
            if ($found.Count -eq 0) {
                Out @{ ok = $false; reason = "no field named '$($req.name)' in that window" }
            }
            $el = (Find-Controls $window $found[0].name $true)[0].el
            $value = $null; $how = ''
            try {
                $value = "$($el.GetCurrentPattern([System.Windows.Automation.ValuePattern]::Pattern).Current.Value)"
                $how = 'value-pattern'
            } catch { }
            if ($null -eq $value) {
                try {
                    $value = "$($el.GetCurrentPattern([System.Windows.Automation.TextPattern]::Pattern).DocumentRange.GetText(-1))"
                    $how = 'text-pattern'
                } catch { }
            }
            if ($null -eq $value) {
                # Never return the control's NAME as its value: "Text editor" is not
                # the text it holds, and a caller verifying a write would be lied to.
                Out @{ ok = $false; into = $found[0].name;
                    reason = "this control exposes no readable value or text pattern, so its content cannot be verified" }
            }
            Out @{ ok = $true; value = $value; how = $how; window = "$($window.Current.Name)" }
        }
        default { Out @{ ok = $false; reason = "unknown command '$($req.cmd)'" } }
    }
} catch {
    if ($_.Exception.Message -eq 'BODY_MCP_DONE') { throw }
    Out @{ ok = $false; reason = "$($_.Exception.GetType().Name): $($_.Exception.Message)" }
}
}

# One process, many requests: the caller writes one JSON request per line and
# reads one JSON reply per line. Without BODY_MCP_WORKER this is a one-shot run
# (stdin is read to end), so the same text still works with -File.
if ($env:BODY_MCP_WORKER -eq '1') {
    while ($null -ne ($line = [Console]::In.ReadLine())) {
        if ($line.Trim().Length -eq 0) { continue }
        try { Invoke-Request ($line | ConvertFrom-Json) }
        catch {
            if ($_.Exception.Message -ne 'BODY_MCP_DONE') {
                (@{ ok = $false; reason = "$($_.Exception.GetType().Name): $($_.Exception.Message)" } |
                    ConvertTo-Json -Compress)
            }
        }
        [Console]::Out.Flush()
    }
} else {
    try { Invoke-Request ([Console]::In.ReadToEnd() | ConvertFrom-Json) }
    catch {
        if ($_.Exception.Message -ne 'BODY_MCP_DONE') {
            (@{ ok = $false; reason = "$($_.Exception.GetType().Name): $($_.Exception.Message)" } |
                ConvertTo-Json -Compress)
        }
    }
}
"""


# --------------------------------------------------------------------------
# OCR: Windows.Media.Ocr. Word boxes are returned so the hands can click the
# text the eyes actually read - the only way to drive a blind (Qt/canvas) app.
# --------------------------------------------------------------------------
_OCR_PS = r"""$ErrorActionPreference = 'Stop'
try {
    [Console]::InputEncoding = [Text.Encoding]::UTF8
    [Console]::OutputEncoding = [Text.Encoding]::UTF8
} catch { }
Add-Type -AssemblyName System.Runtime.WindowsRuntime
$null = [Windows.Media.Ocr.OcrEngine, Windows.Foundation, ContentType = WindowsRuntime]
$null = [Windows.Graphics.Imaging.BitmapDecoder, Windows.Foundation, ContentType = WindowsRuntime]
$null = [Windows.Storage.Streams.InMemoryRandomAccessStream, Windows.Foundation, ContentType = WindowsRuntime]
$null = [Windows.Storage.Streams.DataWriter, Windows.Foundation, ContentType = WindowsRuntime]
$null = [Windows.Globalization.Language, Windows.Foundation, ContentType = WindowsRuntime]

$asTask = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
        $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and
        $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1' })[0]

function Await($op, $type) {
    $task = $asTask.MakeGenericMethod($type).Invoke($null, @($op))
    $task.Wait(-1) | Out-Null
    $task.Result
}

function Out($obj) {
    $obj | ConvertTo-Json -Depth 6 -Compress
    # End THIS request. A plain `return` only leaves Out(), so the rest of the
    # branch would run again with a half-built request and emit a second reply
    # (measured: clients desynced on every other call). `exit` would kill the
    # worker, so the request boundary catches this sentinel instead.
    throw 'BODY_MCP_DONE'
}

function Invoke-Request($req) {
try {
    $tags = @()
    foreach ($l in [Windows.Media.Ocr.OcrEngine]::AvailableRecognizerLanguages) { $tags += $l.LanguageTag }
    if ($req.cmd -eq 'languages') {
        Out @{ ok = $true; languages = $tags; max_dimension = [Windows.Media.Ocr.OcrEngine]::MaxImageDimension }
    }

    $engine = $null
    $primary = "$($req.language)".Trim().ToLower()
    if ($primary -ne '') {
        foreach ($l in [Windows.Media.Ocr.OcrEngine]::AvailableRecognizerLanguages) {
            if ($l.LanguageTag.ToLower().StartsWith($primary)) {
                $engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromLanguage($l)
                if ($null -ne $engine) { break }
            }
        }
    }
    if ($null -eq $engine) {
        $engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromUserProfileLanguages()
    }
    if ($null -eq $engine) {
        Out @{ ok = $false; reason = 'this Windows install has no OCR language pack';
            languages = $tags;
            install = 'Settings > Time & language > Language > add a language, then its Optical character recognition feature' }
    }

    $bytes = [Convert]::FromBase64String(($req.png).Trim())
    $stream = [Windows.Storage.Streams.InMemoryRandomAccessStream]::new()
    $writer = [Windows.Storage.Streams.DataWriter]::new($stream)
    $writer.WriteBytes($bytes)
    Await $writer.StoreAsync() ([uint32]) | Out-Null
    $null = $writer.DetachStream()
    $stream.Seek(0)

    $decoder = Await ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($stream)) ([Windows.Graphics.Imaging.BitmapDecoder])
    $bitmap = Await ($decoder.GetSoftwareBitmapAsync()) ([Windows.Graphics.Imaging.SoftwareBitmap])
    $started = Get-Date
    $result = Await ($engine.RecognizeAsync($bitmap)) ([Windows.Media.Ocr.OcrResult])
    $ms = [int]((Get-Date) - $started).TotalMilliseconds

    $lines = New-Object System.Collections.ArrayList
    $words = New-Object System.Collections.ArrayList
    $index = 0
    foreach ($line in $result.Lines) {
        $null = $lines.Add($line.Text)
        foreach ($word in $line.Words) {
            $r = $word.BoundingRect
            $null = $words.Add([pscustomobject]@{
                text = "$($word.Text)"; line = $index;
                left = [int]$r.X; top = [int]$r.Y;
                width = [int]$r.Width; height = [int]$r.Height })
        }
        $index++
    }
    Out @{ ok = $true; text = ($lines -join "`n"); lines = $lines; words = $words;
        language = $engine.RecognizerLanguage.LanguageTag; duration_ms = $ms }
} catch {
    if ($_.Exception.Message -eq 'BODY_MCP_DONE') { throw }
    Out @{ ok = $false; reason = "$($_.Exception.GetType().Name): $($_.Exception.Message)" }
}
}

# Same worker protocol as the UIA script: one JSON request per line in, one
# JSON reply per line out. One-shot without BODY_MCP_WORKER.
if ($env:BODY_MCP_WORKER -eq '1') {
    while ($null -ne ($line = [Console]::In.ReadLine())) {
        if ($line.Trim().Length -eq 0) { continue }
        try { Invoke-Request ($line | ConvertFrom-Json) }
        catch {
            if ($_.Exception.Message -ne 'BODY_MCP_DONE') {
                (@{ ok = $false; reason = "$($_.Exception.GetType().Name): $($_.Exception.Message)" } |
                    ConvertTo-Json -Compress)
            }
        }
        [Console]::Out.Flush()
    }
} else {
    try { Invoke-Request ([Console]::In.ReadToEnd() | ConvertFrom-Json) }
    catch {
        if ($_.Exception.Message -ne 'BODY_MCP_DONE') {
            (@{ ok = $false; reason = "$($_.Exception.GetType().Name): $($_.Exception.Message)" } |
                ConvertTo-Json -Compress)
        }
    }
}
"""


# Tesseract-style ISO 639-2 code -> WinRT primary language subtag.
_LANG = {
    "eng": "en", "deu": "de", "ger": "de", "fra": "fr", "fre": "fr", "spa": "es",
    "ita": "it", "por": "pt", "nld": "nl", "dut": "nl", "rus": "ru", "jpn": "ja",
    "chi": "zh", "zho": "zh", "kor": "ko", "ara": "ar", "hin": "hi", "pol": "pl",
    "tur": "tr", "vie": "vi", "tha": "th", "ind": "id", "msa": "ms", "may": "ms",
    "ukr": "uk", "ces": "cs", "cze": "cs", "swe": "sv", "dan": "da", "nor": "no",
    "fin": "fi", "ell": "el", "gre": "el", "heb": "he", "ron": "ro", "rum": "ro",
    "hun": "hu", "bul": "bg", "hrv": "hr", "slk": "sk", "slo": "sk", "slv": "sl",
    "srp": "sr", "lit": "lt", "lav": "lv", "est": "et", "cat": "ca", "eus": "eu",
    "baq": "eu", "glg": "gl", "fil": "fil",
}


def language_tag(language: str) -> str:
    """Map an OCR language code ('eng', 'en-GB') to a WinRT primary subtag ('en')."""
    code = (language or "").strip().lower()
    if not code:
        return ""
    if code in _LANG:
        return _LANG[code]
    return code.split("-")[0].split("_")[0]


def probe(timeout: float = 30.0) -> dict:
    """One real call, so a report cannot claim the bridge works when it does not."""
    if not available():
        return {"ok": False, "reason": "powershell.exe is not available here"}
    return _run(_UIA_PS, "uia", {"cmd": "ping"}, timeout)


def uia(command: str, timeout: float = DEFAULT_TIMEOUT, **fields) -> dict:
    return _run(_UIA_PS, "uia", {"cmd": command, **fields}, timeout)


def ocr(png_base64: str, language: str = "eng", timeout: float = 60.0) -> dict:
    return _run(_OCR_PS, "ocr", {"cmd": "ocr", "png": png_base64,
                                 "language": language_tag(language)}, timeout)


def ocr_languages(timeout: float = 20.0) -> dict:
    return _run(_OCR_PS, "ocr", {"cmd": "languages"}, timeout)
