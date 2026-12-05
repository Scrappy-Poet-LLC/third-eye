"""Image + descriptors -> one SA3 prompt per mode, via isolated `claude -p` calls (one per mode).

Isolation: no tools, no user/project settings, no MCP, no saved session. The image is sent
inline as base64, so Claude never needs filesystem access. Image text is untrusted input.
"""
from __future__ import annotations

import base64
import json
import re
import subprocess
import tempfile
import time
from pathlib import Path

PROMPTS_DIR = Path(__file__).parent / "prompts"  # base.md + <mode>.md
PREFIX = {
    "capture": "TrackType: SFX",
    "score": "TrackType: Music, VocalType: Instrumental",
    "express": "TrackType: Music, VocalType: Instrumental",
}
FORBIDDEN = [
    (re.compile(r"\bloop(s|ing|ed)?\b", re.I), "uses the word loop"),
    (re.compile(r"https?://|www\.", re.I), "contains a URL"),
    (re.compile(r"(^|\s)(~/[\w.-]|/[\w.-]+/)"), "contains a file path"),
    (re.compile(r"-----BEGIN|\bgh[pousr]_\w{10,}|\bAKIA[0-9A-Z]{12,}|\bsk-[\w-]{10,}"), "contains a secret-like token"),
]
MIN_WORDS, MAX_WORDS = 30, 140  # spec: aim 40-70, accept 30-140


class ClaudeStepError(RuntimeError):
    pass


def _argv(system_prompt: str, model: str) -> list[str]:
    return [
        "claude", "-p",
        "--input-format", "stream-json", "--output-format", "stream-json", "--verbose",
        "--tools", "", "--setting-sources", "",
        "--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}',
        "--no-session-persistence", "--disable-slash-commands",
        "--model", model,
        "--system-prompt", system_prompt,
    ]


def call_claude(content: list[dict], system_prompt: str, model: str, timeout: float) -> tuple[str, dict]:
    """Run one isolated call. Returns (result_text, meta). Raises ClaudeStepError."""
    msg = {"type": "user", "message": {"role": "user", "content": content}}
    with tempfile.TemporaryDirectory(prefix="third-eye-claude-") as cwd:  # empty cwd: no project CLAUDE.md
        try:
            p = subprocess.run(
                _argv(system_prompt, model), input=json.dumps(msg) + "\n",
                capture_output=True, text=True, timeout=timeout, cwd=cwd,
            )
        except subprocess.TimeoutExpired:
            raise ClaudeStepError(f"Claude timed out after {timeout:.0f}s")
    result = None
    for line in p.stdout.splitlines():
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            continue
        if ev.get("type") == "result":
            result = ev
    if result is None or result.get("is_error") or p.returncode != 0:
        detail = (result or {}).get("result") or p.stderr.strip()[-300:] or f"exit {p.returncode}"
        raise ClaudeStepError(f"Claude call failed: {detail}")
    meta = {"duration_ms": result.get("duration_ms"), "cost_usd": result.get("total_cost_usd")}
    return result.get("result") or "", meta


def parse(text: str) -> dict:
    text = re.sub(r"```(?:json)?", "", text)
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        raise ValueError("no JSON object in reply")
    return json.loads(text[start:end + 1])


def _coordinate_patterns(location: str | None) -> list[re.Pattern]:
    """The 1 dp location label ("51.5, -0.1") and each of its numbers on its own (sign optional)."""
    if not location:
        return []
    pats = [re.compile(re.escape(location))]
    for part in location.split(","):
        num = part.strip().lstrip("+-")
        if re.fullmatch(r"\d+\.\d+", num):
            pats.append(re.compile(rf"(?<![\d.]){re.escape(num)}(?![\d])"))
    return pats


def validate_prompt(mode: str, prompt, bpm: int, location: str | None) -> list[str]:
    """Problems with one mode's prompt (empty list = OK)."""
    if not isinstance(prompt, str) or not prompt.strip():
        return [f"{mode}: missing"]
    problems = []
    p = prompt.strip()
    prefix = PREFIX[mode]
    if not p.startswith(prefix):
        problems.append(f'{mode}: must begin with "{prefix}"')
    words = len(p.split())
    if not MIN_WORDS <= words <= MAX_WORDS:
        problems.append(f"{mode}: {words} words (aim for 40-70; must be {MIN_WORDS}-{MAX_WORDS})")
    if mode != "capture" and not re.search(rf"\b{bpm} BPM\b", p):
        problems.append(f'{mode}: must contain "{bpm} BPM"')
    if any(rx.search(p) for rx in _coordinate_patterns(location)):
        problems.append(f"{mode}: quotes the coordinates")
    for rx, why in FORBIDDEN:
        if rx.search(p):
            problems.append(f"{mode}: {why}")
    return problems


def validate(data, mode: str, bpm: int, location: str | None) -> list[str]:
    """Validate one call's reply object: {"prompt": "..."}."""
    if not isinstance(data, dict):
        return ["reply is not a JSON object"]
    return validate_prompt(mode, data.get("prompt"), bpm, location)


def encode_image(image_jpg: Path) -> str:
    """Base64 of the JPEG, computed once per run and shared by the three calls."""
    return base64.b64encode(Path(image_jpg).read_bytes()).decode()


def system_prompt(mode: str, seconds: float, bpm: int) -> str:
    rules = (PROMPTS_DIR / f"{mode}.md").read_text().strip()
    base = (PROMPTS_DIR / "base.md").read_text()
    return (base.replace("{mode_rules}", rules).replace("{mode}", mode)
            .replace("{seconds}", f"{seconds:g}").replace("{bpm}", str(bpm)))


def write_prompt(mode: str, image_jpg: Path | str, descriptors: dict, seconds: float, model: str,
                 deadline: float) -> dict:
    """One isolated call for one mode. Returns {"prompt", "attempts", "calls": [...]}.

    image_jpg is a JPEG path or its base64 (from encode_image). One retry on a parse or
    validation failure, if the deadline (time.monotonic()) allows.
    """
    if mode not in PREFIX:
        raise ValueError(f"unknown mode {mode!r}")
    bpm = descriptors["bpm"]
    context = descriptors.get("context", {})
    location = context.get("approx_location")
    secs = f"{seconds:g}"
    payload = {"descriptors": descriptors[mode], "context": context}
    if mode != "capture":
        payload = {"bpm": f"{bpm} BPM", **payload}
    b64 = image_jpg if isinstance(image_jpg, str) else encode_image(image_jpg)
    content = [
        {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": b64}},
        {"type": "text", "text": f"Mode: {mode}. Clip length: {secs} seconds.\n"
                                 f"Camera descriptors:\n{json.dumps(payload, indent=1)}"},
    ]
    sys_prompt = system_prompt(mode, seconds, bpm)
    calls, last_problem = [], None
    for attempt in (1, 2):
        remaining = deadline - time.monotonic()
        if remaining < 10:
            break
        if last_problem:
            content = content + [{"type": "text", "text": f"Your previous reply was rejected: {last_problem}. Reply again with corrected JSON only."}]
        text, meta = call_claude(content, sys_prompt, model, timeout=min(45, remaining))
        calls.append(meta)
        try:
            data = parse(text)
        except (ValueError, json.JSONDecodeError) as e:
            last_problem = f"could not parse JSON ({e})"
            continue
        problems = validate(data, mode, bpm, location)
        if not problems:
            return {"prompt": data["prompt"].strip(), "attempts": attempt, "calls": calls}
        last_problem = "; ".join(problems)
    raise ClaudeStepError(f"Claude's {mode} prompt failed validation: {last_problem or 'out of time'}")
