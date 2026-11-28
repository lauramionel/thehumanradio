"""Human Radio — the writer's line out (one place where the station talks to Claude).

The station used to write through ONE door: an Anthropic API key with a prepaid
credit balance. When the balance hit zero (Aug 2026) every script failed and
the station quietly reran old talk for months. So the writer now has a ladder,
like the voice ladder in tts.py:

  api  Anthropic API key        (ANTHROPIC_API_KEY — needs prepaid credits)
  cli  Claude Code, headless    (CLAUDE_CODE_OAUTH_TOKEN in CI, or the CLI you
                                 are already logged in to on your own machine —
                                 runs on the Claude subscription, no credits)

A provider that fails for a reason that will not fix itself during this run
(no credits, bad or missing auth) is switched off for the rest of the run and
the next one takes over. Order comes from HR_WRITER (default "api,cli").
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile

from tts import ENV

API_MODEL = ENV.get("HR_API_MODEL") or "claude-opus-4-8"
CLI_MODEL = ENV.get("HR_CLI_MODEL") or ""          # "" = the CLI's own default
ORDER = [p.strip() for p in (ENV.get("HR_WRITER") or "api,cli").split(",") if p.strip()]

_disabled: dict[str, str] = {}      # provider -> why it was switched off this run
used: dict[str, int] = {}           # provider -> successful calls this run

# Errors that will not fix themselves within one run.
_PERMANENT = ("credit balance", "authentication", "invalid x-api-key", "invalid api key",
              "unauthorized", "permission", "not logged in", "oauth", "/login",
              "401", "403", "not found: claude", "no such file")


def _cli_path() -> str | None:
    return shutil.which("claude")


def _has(provider: str) -> bool:
    if provider == "api":
        return bool(ENV.get("ANTHROPIC_API_KEY"))
    if provider == "cli":
        if not _cli_path():
            return False
        # In CI the CLI needs a subscription token; on your own machine it uses
        # the login it already has.
        return bool(ENV.get("CLAUDE_CODE_OAUTH_TOKEN")) or not os.environ.get("CI")
    return False


def providers() -> list[str]:
    """Writers that are configured and not switched off, in ladder order."""
    return [p for p in ORDER if _has(p) and p not in _disabled]


def available() -> bool:
    return bool(providers())


def status() -> str:
    parts = [f"{p}: {used.get(p, 0)} ok" for p in ORDER if _has(p)]
    parts += [f"{p} OFF ({why})" for p, why in _disabled.items()]
    return "; ".join(parts) or "no writer configured"


def _api(prompt: str, system: str, max_tokens: int, web_search: bool) -> str:
    import anthropic
    client = anthropic.Anthropic(api_key=ENV["ANTHROPIC_API_KEY"])
    kw: dict = {"model": API_MODEL, "max_tokens": max_tokens,
                "messages": [{"role": "user", "content": prompt}]}
    if system:
        kw["system"] = system
    if web_search:
        kw["tools"] = [{"type": "web_search_20260209", "name": "web_search"}]
    with client.messages.stream(**kw) as stream:
        msg = stream.get_final_message()
    return "\n".join(b.text for b in msg.content if b.type == "text").strip()


def _cli_result(out: str) -> dict | None:
    """The CLI's JSON result. Tolerates notice lines the CLI may print around it
    (e.g. "[claude-code:unrecognized_model] {...}") and versions that emit a
    list of events instead of one object."""
    for c in [out] + [ln.strip() for ln in reversed(out.splitlines())]:
        if not c.startswith(("{", "[")):
            continue
        try:
            data = json.loads(c)
        except json.JSONDecodeError:
            continue
        if isinstance(data, list):
            data = next((d for d in reversed(data) if isinstance(d, dict)
                         and d.get("type") == "result"), None)
        if isinstance(data, dict) and ("result" in data or data.get("type") == "result"):
            return data
    return None


def _cli(prompt: str, system: str, max_tokens: int, web_search: bool) -> str:
    """One headless Claude Code call: no project context, no tools unless the
    job is the news fetch (web search only), nothing written anywhere."""
    env = dict(os.environ)
    # An API key in the environment would win over the subscription login and
    # send this call straight back to the empty credit balance.
    env.pop("ANTHROPIC_API_KEY", None)
    env.pop("ANTHROPIC_AUTH_TOKEN", None)
    if ENV.get("CLAUDE_CODE_OAUTH_TOKEN"):
        env["CLAUDE_CODE_OAUTH_TOKEN"] = ENV["CLAUDE_CODE_OAUTH_TOKEN"]
    role = ("You are a writer for a radio station. Do exactly what the message "
            "asks and reply with only what it asks for. You are not coding: do "
            "not read or write files or run commands.")
    cmd = [_cli_path() or "claude", "-p",
           "--output-format", "json",
           "--system-prompt", role,
           "--no-session-persistence",
           "--strict-mcp-config",
           "--setting-sources", ""]
    if web_search:
        cmd += ["--tools", "WebSearch", "--allowedTools", "WebSearch"]
    else:
        cmd += ["--tools", ""]
    if CLI_MODEL:
        cmd += ["--model", CLI_MODEL]
    body = (f"{system}\n\n----- YOUR TASK -----\n\n{prompt}" if system else prompt)
    with tempfile.TemporaryDirectory() as empty:      # no repo, no CLAUDE.md
        r = subprocess.run(cmd, input=body, capture_output=True, text=True,
                           timeout=900, cwd=empty, env=env)
    out = (r.stdout or "").strip()
    data = _cli_result(out)
    if data is None:
        raise RuntimeError(f"claude cli exit {r.returncode}: {(out or r.stderr or '')[:300]}")
    if r.returncode != 0 or data.get("is_error") or not data.get("result"):
        raise RuntimeError(f"claude cli error: {str(data.get('result') or r.stderr or out)[:300]}")
    return str(data["result"]).strip()


_CALL = {"api": _api, "cli": _cli}


def ask(prompt: str, system: str = "", max_tokens: int = 16000,
        web_search: bool = False) -> str:
    """Ask the first writer that works. Raises only when every writer failed."""
    last: Exception | None = None
    for p in providers():
        try:
            text = _CALL[p](prompt, system, max_tokens, web_search)
            if not text:
                raise RuntimeError("empty reply")
            used[p] = used.get(p, 0) + 1
            return text
        except Exception as e:                          # noqa: BLE001 — ladder
            last = e
            msg = str(e).lower()
            if any(k in msg for k in _PERMANENT):
                _disabled[p] = str(e).splitlines()[0][:140]
                print(f"  writer '{p}' switched off for this run — {_disabled[p]}")
            else:
                print(f"  writer '{p}' failed this call — {str(e)[:140]}")
    raise RuntimeError(f"no writer could answer ({status()})") from last


def extract_json(text: str) -> dict:
    """Pull the JSON object out of a model reply (tolerates fences and chatter)."""
    a, b = text.find("{"), text.rfind("}")
    if a < 0 or b <= a:
        raise ValueError(f"no JSON object in reply: {text[:120]!r}")
    return json.loads(text[a:b + 1])


if __name__ == "__main__":
    print("writers configured:", providers() or "none")
    print(ask("Reply with exactly: ON AIR", max_tokens=20))
    print(status())
