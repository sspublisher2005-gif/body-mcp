"""Reflexes: verify an action's outcome, and ask the human yes/no questions.

reflex_ask prefers the MCP elicitation channel (OpenCode shows it as a form).
If the client does not support elicitation, it falls back to a native Windows
message box. Any failure to ask yields approved=False (fail closed).
"""
import asyncio
import ctypes
import json
import sys

from . import browser


def _messagebox_yesno(question: str) -> bool:
    MB_YESNO, MB_ICONQUESTION, MB_SYSTEMMODAL = 0x04, 0x20, 0x1000
    return ctypes.windll.user32.MessageBoxW(  # type: ignore[attr-defined]
        0, question, "Body-MCP — approve this action?",
        MB_YESNO | MB_ICONQUESTION | MB_SYSTEMMODAL,
    ) == 6  # IDYES


async def verify(expected: str = "", selector: str = "", visible: bool = True,
                 url_contains: str = "", url_changed_from: str = "",
                 title_contains: str = "", expect_status: int = 0,
                 no_console_errors: bool = False,
                 no_failed_requests: bool = False) -> dict:
    """Assert facts about the current page (or desktop text as a fallback).

    Back-compatible: reflex_verify("text") checks that the text is visible (page
    first, then desktop OCR). Each additional argument is its own assertion, so a
    call like reflex_verify(url_contains="/done", no_console_errors=True) proves
    both. Every assertion carries evidence; data.status is CONFIRMED only when
    every assertion passed (FAILED otherwise) and data.assertions lists each one.
    """
    expected = (expected or "").strip()
    page_checks = [selector, url_contains, url_changed_from, title_contains,
                   expect_status, no_console_errors, no_failed_requests]
    if not expected and not any(page_checks) and not selector:
        return {"success": False, "message": "expected must be non-empty",
                "data": {"expected": expected}}

    assertions: list[dict] = []

    def add(check: str, passed: bool, evidence, expected_value=None) -> None:
        entry: dict = {"check": check, "passed": bool(passed), "evidence": evidence}
        if expected_value is not None:
            entry["expected"] = expected_value
        assertions.append(entry)

    evidence = None
    found = False
    source = None

    page = None
    page_error = None
    try:
        page = await browser.ensure_page()
    except Exception as exc:
        page_error = f"{type(exc).__name__}: {exc}"

    if expected:
        if page is not None and page.url and page.url != "about:blank":
            try:
                text = await page.locator("body").inner_text(timeout=4000)
                index = text.lower().find(expected.lower())
                if index >= 0:
                    found = True
                    source = page.url
                    start = max(0, index - 60)
                    evidence = text[start:index + len(expected) + 60].replace("\n", " ")
            except Exception:
                pass
        if not found and not any(page_checks):
            try:
                from . import eyes
                result = await asyncio.to_thread(eyes.see_desktop)
                if result.get("success"):
                    text = result["data"].get("text", "")
                    index = text.lower().find(expected.lower())
                    if index >= 0:
                        found = True
                        source = "desktop-ocr"
                        start = max(0, index - 60)
                        evidence = text[start:index + len(expected) + 60].replace("\n", " ")
            except Exception:
                pass
        add("text_contains", found, evidence or "text not found", expected)

    browser_wanted = bool(selector or url_contains or url_changed_from or title_contains
                          or expect_status or no_console_errors or no_failed_requests)
    if browser_wanted:
        if page is None:
            add("browser_page", False, page_error or "no browser page available")
        else:
            current_url = page.url or ""
            if url_contains:
                add("url_contains", url_contains.lower() in current_url.lower(),
                    current_url, url_contains)
            if url_changed_from:
                add("url_changed_from", current_url != url_changed_from,
                    current_url, url_changed_from)
            if title_contains:
                try:
                    title = await page.title()
                except Exception as exc:
                    add("title_contains", False, f"{type(exc).__name__}: {exc}", title_contains)
                else:
                    add("title_contains", title_contains.lower() in (title or "").lower(),
                        title, title_contains)
            if selector:
                try:
                    is_vis = await page.locator(selector).first.is_visible()
                    add("element_visible" if visible else "element_hidden",
                        is_vis if visible else not is_vis, selector, bool(visible))
                except Exception as exc:
                    add("element_visible" if visible else "element_hidden", False,
                        f"{type(exc).__name__}: {exc}", selector)
            diag = None
            if expect_status or no_console_errors or no_failed_requests:
                try:
                    diag = await browser.current_diagnostics(page)
                except Exception:
                    diag = None
            if expect_status:
                got = (diag or {}).get("last_http_status")
                add("http_status", got == int(expect_status),
                    f"last HTTP status = {got}", int(expect_status))
            if no_console_errors:
                errs = (diag or {}).get("console_errors") or []
                detail = f"{len(errs)} console error(s)"
                if errs:
                    detail += f", first: {errs[0].get('text')!r}"
                add("no_console_errors", len(errs) == 0, detail)
            if no_failed_requests:
                fails = (diag or {}).get("failed_requests") or []
                detail = f"{len(fails)} failed request(s)"
                if fails:
                    detail += f", first: {fails[0].get('url')!r}"
                add("no_failed_requests", len(fails) == 0, detail)

    all_passed = all(item["passed"] for item in assertions)
    failed_names = [item["check"] for item in assertions if not item["passed"]]
    if all_passed:
        message = (f"all {len(assertions)} assertion(s) passed" if len(assertions) > 1
                   else ("expected text is present" if expected else "assertion passed"))
    else:
        message = f"assertion(s) failed: {', '.join(failed_names)}"
    return {
        "success": True,
        "found": all_passed,
        "message": message,
        "data": {"expected": expected, "evidence": evidence, "source": source,
                 "status": "CONFIRMED" if all_passed else "FAILED",
                 "assertions": assertions},
    }


ELICITATION_TIMEOUT_S = 60.0


def _supports_elicitation(ctx) -> bool:
    """True only when the client actually declared elicitation support."""
    if ctx is None:
        return False
    caps = getattr(ctx, "client_capabilities", None)
    elicitation = getattr(caps, "elicitation", None)
    # Some SDK versions expose a dict; some expose a pydantic model.
    if isinstance(elicitation, dict):
        return bool(elicitation)
    return elicitation is not None


async def ask(question: str, ctx=None, action: str | dict | None = None) -> dict:
    """Ask the human a yes/no question.

    Without `action`: answers your question; issues NO scoped approval.
    With `action` (a JSON string OR the already-parsed dict that MCP SDK 2.3+
    passes when the caller writes a JSON string in a tool call): a yes issues ONE
    scoped approval bound to exactly that action. A webpage, model output, or any
    other tool output can never mint an approval — only this function, only on yes.

    Fails closed: if the client cannot do elicitation and there is no interactive
    desktop, it returns approved=False instead of hanging or guessing.
    """
    question = (question or "").strip()
    if not question:
        return {"success": False, "approved": False,
                "message": "question must be non-empty", "data": {}}

    # Validate the action spec BEFORE asking — the user approves the same object
    # the executor will run. MCP SDK 2.3+ parses a JSON-string tool argument into
    # a dict before the tool sees it, so accept both forms.
    action_spec = None
    if action:
        import json
        try:
            parsed = action if isinstance(action, dict) else json.loads(action)
            if not isinstance(parsed, dict) or not parsed.get("tool") or not parsed.get("capability"):
                return {"success": False, "approved": False,
                        "message": "action must be a JSON object with at least tool and capability",
                        "data": {"action": str(action)[:500]}}
            action_spec = parsed
        except Exception as exc:
            return {"success": False, "approved": False,
                    "message": f"action is not valid JSON: {exc}",
                    "data": {"action": str(action)[:500]}}

    approved = None
    if _supports_elicitation(ctx):
        try:
            import asyncio

            approved = await asyncio.wait_for(
                _ask_via_elicitation(question, ctx, action_spec),
                timeout=ELICITATION_TIMEOUT_S)
        except Exception:
            approved = None
    fallback_used = False
    if approved is None:
        approved = _ask_via_messagebox(question)
        fallback_used = True

    issued_token = None
    if approved and action_spec is not None:
        from .approvals import approvals
        issued_token = await approvals.issue(action_spec)
        from . import events
        events.emit(events.APPROVAL_GRANTED, tool="reflex_ask", status="APPROVED",
                    summary=f"approval granted for {action_spec.get('tool')} "
                            f"{action_spec.get('target')}",
                    evidence={"capability": action_spec.get("capability")})
    elif not approved:
        from . import events
        events.emit(events.APPROVAL_DENIED, tool="reflex_ask", status="DENIED",
                    summary="the human said no",
                    user_action_required=True)

    message = ("approved — execution of EXACTLY the approved action may proceed once, now"
               if approved else
               "NOT approved — do not proceed; ask the user what they want instead")
    return {"success": True,
            "approved": bool(approved),
            "message": message,
            "data": {"question": question,
                     "method": "elicitation" if not fallback_used else "messagebox",
                     "scoped_approval": bool(issued_token),
                     "action": action_spec}}


async def _ask_via_elicitation(question: str, ctx, action_spec: dict | None = None) -> bool | None:
    """Returns True/False if the client answered, None if elicitation is unavailable."""
    try:
        from pydantic import BaseModel

        class YesNo(BaseModel):
            answer: bool

        # Show the EXACT action, not just the question: a "yes" to "open docs?"
        # must never silently authorize "delete records".
        shown = (f"{question}\n\nACTION YOU ARE APPROVING:\n"
                 f"{json.dumps(action_spec, ensure_ascii=False)}\n\nAnswer yes or no"
                 if action_spec else f"{question} (answer yes or no)")
        result = await ctx.elicit(message=shown, schema=YesNo)
        action = str(getattr(result, "action", "")).lower()
        if action != "accept":
            return False
        data = getattr(result, "data", None)
        return bool(getattr(data, "answer", False)) if data is not None else False
    except Exception:
        return None


def _ask_via_messagebox(question: str) -> bool:
    if sys.platform != "win32":
        return False
    try:
        return _messagebox_yesno(question)
    except Exception:
        return False
