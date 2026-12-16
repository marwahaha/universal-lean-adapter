#!/usr/bin/env python3
"""Edit-based LLM repair: show the model only what it needs, take back search/replace edits.

Asking for the whole repaired file fails on large files (Formalpedia has files of 100k+ tokens): the
prompt is huge and the reply is cut off at max_tokens. Instead:

  * the prompt holds the compiler errors and the file: whole (numbered) if it is small, otherwise
    its import/open/namespace lines plus numbered windows around each error, capped in size;
  * the model replies with JSON {"edits": [{"search": "...", "replace": "..."}]}: exact snippets of
    the current file and their replacements;
  * apply_edits() applies them in order; each `search` must occur exactly once.

The result then goes through the loop's usual checks (forbidden constructs, unchanged statements,
full compile). A reply that is a ```lean block with a whole file is still accepted for small files.
"""
import json
import re

FULL_FILE_CHARS = 30_000     # files up to this size are shown whole
CONTEXT_CHARS = 40_000       # cap for the excerpt of a larger file
WINDOW = 15                  # lines of context on each side of an error line
MAX_ERRORS_SHOWN = 20

_ERR_LINE_RE = re.compile(r"^(\d+):\d+:")
_NUM_PREFIX_RE = re.compile(r"^\s*\d+\s?\| ?")
_OUTLINE_RE = re.compile(r"^\s*(import|open|namespace|section|end|variable|universe|noncomputable section|set_option)\b")

SYSTEM = (
    "You are an expert Lean 4 / Mathlib migration engineer upgrading code from {from_v} to {to_v}. "
    "Fix the compiler errors with small, local edits. Never change a theorem/lemma/def statement, and "
    "never add `sorry`, `admit`, `axiom` or `native_decide`.\n\n"
    "Reply with ONLY a JSON object:\n"
    '{{"edits": [{{"search": "<exact text copied from the current file>", "replace": "<new text>"}}]}}\n'
    "Rules for each edit:\n"
    "- `search` is copied verbatim from the file (WITHOUT the line-number prefix like `123| `), "
    "whitespace included, and occurs exactly once in the file: include a neighbouring line if needed.\n"
    "- Keep `search` short: the lines you change plus at most a line of context.\n"
    "- Edits are applied in order to the current file; do not overlap them.\n"
    "Think briefly; the answer is the JSON object, nothing else."
)


def error_lines(errors: list[str]) -> list[int]:
    out = []
    for e in errors:
        m = _ERR_LINE_RE.match(str(e))
        if m:
            out.append(int(m.group(1)))
    return out


def _numbered(lines: list[str], start: int, end: int) -> str:
    width = len(str(len(lines)))
    return "\n".join(f"{i + 1:>{width}}| {lines[i]}" for i in range(start, end))


def render_source(text: str, errors: list[str]) -> tuple[str, bool]:
    """(numbered source or excerpt, is_whole_file)."""
    lines = text.split("\n")
    if len(text) <= FULL_FILE_CHARS:
        return _numbered(lines, 0, len(lines)), True
    # Outline: imports/opens/namespaces anywhere in the file (they set the context of every line).
    outline = [i for i, l in enumerate(lines) if _OUTLINE_RE.match(l)]
    errs = sorted({min(max(n - 1, 0), len(lines) - 1) for n in error_lines(errors)}) or [0]
    windows = []
    for n in errs:
        a, b = max(0, n - WINDOW), min(len(lines), n + WINDOW + 1)
        if windows and a <= windows[-1][1]:
            windows[-1][1] = max(windows[-1][1], b)
        else:
            windows.append([a, b])
    parts, used, shown = [], 0, 0
    if outline:
        width = len(str(len(lines)))
        head = "\n".join(f"{i + 1:>{width}}| {lines[i]}" for i in outline[:200])
        parts.append("-- outline (import/open/namespace/... lines of the whole file)\n" + head)
        used += len(head)
    for a, b in windows:
        chunk = _numbered(lines, a, b)
        if used + len(chunk) > CONTEXT_CHARS and shown:
            break
        parts.append(f"-- lines {a + 1}-{b}\n" + chunk)
        used += len(chunk)
        shown += 1
    if shown < len(windows):
        parts.append(f"-- ({len(windows) - shown} more error region(s) not shown; fix these first)")
    return "\n\n".join(parts), False


def build_messages(module: str, text: str, errors: list[str], from_v: str, to_v: str,
                   attempt: int, note: str = "") -> list[dict]:
    src, whole = render_source(text, errors)
    err_txt = "\n".join(str(e)[:600] for e in errors[:MAX_ERRORS_SHOWN])
    if len(errors) > MAX_ERRORS_SHOWN:
        err_txt += f"\n... and {len(errors) - MAX_ERRORS_SHOWN} more"
    what = "Current file (line-numbered)" if whole else (
        f"Excerpt of the current file ({len(text.splitlines())} lines; numbered; only the regions around "
        "the errors are shown, `search` must still be unique in the WHOLE file)")
    user = (f"Module: `{module}` (attempt {attempt})\n\n"
            + (f"Your previous reply could not be used: {note}\n\n" if note else "")
            + f"Lean {to_v} compiler errors:\n```\n{err_txt}\n```\n\n{what}:\n```\n{src}\n```")
    return [{"role": "system", "content": SYSTEM.format(from_v=from_v, to_v=to_v)},
            {"role": "user", "content": user}]


def _strip_numbers(s: str) -> str:
    lines = s.split("\n")
    if lines and all(_NUM_PREFIX_RE.match(l) for l in lines if l.strip()):
        return "\n".join(_NUM_PREFIX_RE.sub("", l, count=1) for l in lines)
    return s


def apply_edits(text: str, edits: list) -> tuple[str, list[str]]:
    """Apply search/replace edits in order. Returns (new text, problems); on any problem the text is
    returned unchanged (a partial patch would be misleading to compile)."""
    out, problems = text, []
    for i, e in enumerate(edits, 1):
        if not isinstance(e, dict) or not isinstance(e.get("search"), str) or not isinstance(e.get("replace"), str):
            problems.append(f"edit {i}: needs string fields `search` and `replace`")
            continue
        search, replace = e["search"], e["replace"]
        if not search:
            problems.append(f"edit {i}: empty `search`")
            continue
        n = out.count(search)
        if n == 0:                     # tolerate copied line-number prefixes
            alt = _strip_numbers(search)
            if alt != search and out.count(alt) == 1:
                search, replace, n = alt, _strip_numbers(replace), 1
        if n != 1:
            problems.append(f"edit {i}: `search` occurs {n} times in the file (must be exactly once): "
                            f"{search[:120]!r}")
            continue
        out = out.replace(search, replace, 1)
    return (text, problems) if problems else (out, [])


def candidate_from_reply(text: str, reply: str, finish_reason: str | None = None,
                         strip_thinking=lambda s: s) -> tuple[str | None, str, str]:
    """(candidate text or None, outcome, problem note for the next attempt)."""
    body = strip_thinking(reply or "").strip()
    if not body:
        if finish_reason == "length":
            return None, "truncated", ("the reply was cut off at the token limit before any answer "
                                       "(think less; reply with the JSON edits only)")
        return None, "empty_reply", "the reply was empty"
    payload = None
    for cand in [*re.findall(r"```(?:json)?\s*\n(.*?)```", body, re.S), body]:
        cand = cand.strip()
        s, e = cand.find("{"), cand.rfind("}")
        if s >= 0 and e > s:
            try:
                payload = json.loads(cand[s:e + 1])
                break
            except json.JSONDecodeError:
                continue
    if isinstance(payload, dict) and isinstance(payload.get("edits"), list):
        if not payload["edits"]:
            return None, "no_edits", "the reply contained no edits"
        new, problems = apply_edits(text, payload["edits"])
        if problems:
            return None, "bad_edits", "; ".join(problems)[:1500]
        return new, "edits", ""
    blocks = re.findall(r"```(?:lean4?|lean)\s*\n(.*?)```", body, re.S)
    if blocks and len(text) <= FULL_FILE_CHARS:      # whole-file reply for a small file: accept
        return max(blocks, key=len).rstrip() + "\n", "full_file", ""
    if finish_reason == "length":
        return None, "truncated", "the reply was cut off at the token limit (reply with short JSON edits only)"
    return None, "unparseable", 'the reply was not a JSON object {"edits": [...]}'
