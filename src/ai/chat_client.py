"""Multi-provider AI chat client using httpx (no SDK dependencies)."""

from __future__ import annotations

import csv
import logging
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import httpx


# Provider constants
PROVIDER_ANTHROPIC = "anthropic"
PROVIDER_GOOGLE = "google"

ANTHROPIC_API_URL = "https://api.anthropic.com/v1/messages"
ANTHROPIC_API_VERSION = "2023-06-01"

GOOGLE_API_URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"

# Default models per provider.
# gemini-2.5-pro redirects to gemini-3.8-flash on 2026-12-01.
DEFAULT_MODELS = {
    PROVIDER_ANTHROPIC: "claude-sonnet-4-20250514",
    PROVIDER_GOOGLE: "gemini-3.8-flash",
}

# Tiered Gemini models — used by callers that want to pick light vs heavy reasoning.
# ``ultra`` is reserved for the most capable model; only used when ``ultra_mode``
# is enabled (via settings.yaml ``ai.ultra_mode`` or env ``ULTRA_MODE=1``).
# The constant name is historical: the standard/heavy id is gemini-3.8-flash.
GOOGLE_MODEL_PRO = "gemini-3.8-flash"
GOOGLE_MODEL_FLASH = "gemini-2.5-flash"
# NOTE: verified against ListModels 2026-06-11 — the GA name
# "gemini-3.1-pro" does NOT exist on v1beta; only the -preview id does.
# Preview models get renamed/retired, which is why _post_gemini falls
# back to the configured default on 404 instead of failing the call.
GOOGLE_MODEL_ULTRA = "gemini-3.1-pro-preview"

# Auto-truncate conversation when its total char size exceeds this threshold
# in send_message().  The first message is always kept; the most recent N
# messages that fit are kept, older ones in the middle are dropped.
_CONVERSATION_CHAR_LIMIT = 200_000

# ── Transient-failure retry (issue #108) ──
# A model outage ("503 This model is currently experiencing high demand")
# killed a whole weekly evolution run because every non-200 raised
# immediately.  These statuses are the ones worth waiting out; everything
# else (400 bad request, 401 bad key, 404 unknown model) is permanent and
# must still fail fast on the FIRST response.
_TRANSIENT_STATUS = frozenset({429, 500, 502, 503, 504})
# Same idiom as DiscordNotifier._send: bounded attempts, 1s/2s backoff.
_RETRY_ATTEMPTS = 3
_RETRY_BASE_DELAY = 1.0

# ── Caller-only response annotations ──
# Both are appended to the string the send/one_shot methods RETURN, never
# to the raw text stored in ``self.conversation``.  Consumers that parse a
# response (the evolution plan gate, issue #108) must strip them by these
# constants instead of copying the literals, so a format change here can
# never silently break a parser.
TRUNCATION_WARNING = "[WARNING: Response truncated due to token limit]"
USAGE_LINE_PREFIX = "\n\n📊 tokens: "

# CSV columns for the per-call usage log.  ``reasoning_tokens`` captures
# Gemini 2.5's thoughtsTokenCount — these are billed at the output rate but
# don't show up in candidatesTokenCount, so without this column the log
# under-reports cost for any thinking-enabled model.
_USAGE_LOG_HEADERS = [
    "timestamp", "call_site", "provider", "model",
    "input_tokens", "output_tokens", "reasoning_tokens", "total_tokens",
]

# Print one notice on the first write attempt so the user can confirm where
# logging lives (or see the failure reason).  Toggled to True after first call.
_usage_log_notified = False

_log = logging.getLogger(__name__)


def _resolve_usage_log_path() -> str:
    """Where to append the per-call usage row.

    Resolved at write time (not import time) so the path is robust against
    cwd changes.  Override with TAI_AI_USAGE_LOG for tests/CI.
    """
    override = os.environ.get("TAI_AI_USAGE_LOG")
    if override:
        return override
    # chat_client.py lives at <repo>/src/ai/chat_client.py
    return str(Path(__file__).resolve().parents[2] / "data" / "ai_usage.csv")


def resolve_ultra_mode(settings_value: bool = False) -> bool:
    """Resolve the effective ultra_mode flag.

    Env var ``ULTRA_MODE`` overrides the settings value when set
    (``1``/``true``/``yes``/``on`` → True, anything else → False).
    Otherwise falls back to ``settings_value``.
    """
    env = os.environ.get("ULTRA_MODE", "").strip()
    if env:
        return env.lower() in ("1", "true", "yes", "on")
    return bool(settings_value)


def model_for_tier(provider: str, tier: str, ultra_mode: bool = False) -> str | None:
    """Return a tier-appropriate model override, or None to use the user default.

    ``tier`` is one of:
      * ``"light"`` — cheap/fast (chat, recap) → always flash
      * ``"heavy"`` — quality matters (codegen, trade review) → gemini-3.8-flash
        by default, or the ultra model when ``ultra_mode`` is True
      * ``"ultra"`` — always the ultra model (explicit opt-in regardless of flag)

    For non-Google providers we return None so the user-configured model is
    preserved (Anthropic users pick their own model in settings).
    """
    if provider == PROVIDER_GOOGLE:
        if tier == "light":
            return GOOGLE_MODEL_FLASH
        if tier == "ultra":
            return GOOGLE_MODEL_ULTRA
        # tier == "heavy" (or anything else): respect ultra_mode flag
        if ultra_mode:
            return GOOGLE_MODEL_ULTRA
        return GOOGLE_MODEL_PRO
    return None


def resolve_dual_models(
    provider: str,
    *,
    ultra_mode: bool = False,
) -> tuple[str | None, str | None]:
    """Return ``(quick_think_model, deep_think_model)`` for TradingAgents-style dual-LLM split.

    - ``quick_think``: cheap/fast model for critic/summarization/triage passes.
    - ``deep_think``: strong reasoning model for strategy architect / patch design.
    """
    return (
        model_for_tier(provider, "light", ultra_mode=ultra_mode),
        model_for_tier(provider, "heavy", ultra_mode=ultra_mode),
    )


def _classify_model(model: str) -> tuple[str, str]:
    """Return ``(short_name, mode)`` for the usage-line footer.

    ``short_name`` is a compact tag (flash/pro/sonnet/...).
    ``mode`` is ``"ultra"`` when the model matches the configured ultra model
    string, else ``"standard"``.  Derived from the model name so the footer
    stays in sync with what was actually called, regardless of how the caller
    resolved tiers.
    """
    m = (model or "").lower()
    if m == GOOGLE_MODEL_ULTRA.lower():
        return ("pro", "ultra")
    if "flash" in m:
        return ("flash", "standard")
    if "pro" in m:
        return ("pro", "standard")
    if "sonnet" in m:
        return ("sonnet", "standard")
    if "opus" in m:
        return ("opus", "standard")
    if "haiku" in m:
        return ("haiku", "standard")
    return (model or "unknown", "standard")


def _log_token_usage(
    *, call_site: str, provider: str, model: str,
    input_tokens: int, output_tokens: int,
    reasoning_tokens: int = 0, total_tokens: int = 0,
) -> None:
    """Append one row to ``data/ai_usage.csv``.  Best-effort — never raises.

    ``total_tokens`` should be the provider's authoritative total when
    available (Gemini's ``totalTokenCount`` already includes thinking).
    Falls back to ``input + output + reasoning`` when zero.
    """
    global _usage_log_notified
    path = _resolve_usage_log_path()
    try:
        parent = os.path.dirname(path)
        if parent:
            os.makedirs(parent, exist_ok=True)

        # If a pre-existing file uses an older/different header, archive it
        # so we don't append rows with mismatched columns.
        if os.path.exists(path):
            try:
                with open(path, "r", encoding="utf-8") as f:
                    first_line = f.readline().strip()
                expected = ",".join(_USAGE_LOG_HEADERS)
                if first_line and first_line != expected:
                    os.rename(path, path + ".bak")
            except OSError:
                pass

        new_file = not os.path.exists(path)
        in_t = int(input_tokens or 0)
        out_t = int(output_tokens or 0)
        think_t = int(reasoning_tokens or 0)
        tot_t = int(total_tokens or 0) or (in_t + out_t + think_t)

        with open(path, "a", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            if new_file:
                w.writerow(_USAGE_LOG_HEADERS)
            w.writerow([
                datetime.now(timezone.utc).isoformat(timespec="seconds"),
                call_site, provider, model,
                in_t, out_t, think_t, tot_t,
            ])

        if not _usage_log_notified:
            print(f"[ai_usage] logging to {path}", file=sys.stderr)
            _usage_log_notified = True
    except Exception as e:
        if not _usage_log_notified:
            print(f"[ai_usage] WARNING: failed to write {path}: {e}",
                  file=sys.stderr)
            _usage_log_notified = True
        _log.debug("Failed to write AI usage log: %s", e)


def _format_usage_line(input_tokens: int, output_tokens: int,
                       reasoning_tokens: int, total_tokens: int,
                       model: str = "") -> str:
    """One-line token-usage summary appended to the assistant response so the
    user can see per-call spend in the chat UI without leaving the window.

    Returns ``""`` when total is 0 (e.g. test mocks without usage data).
    """
    if total_tokens <= 0:
        return ""
    line = (f"{USAGE_LINE_PREFIX}{input_tokens:,} in / {output_tokens:,} out / "
            f"{reasoning_tokens:,} reasoning (total: {total_tokens:,})")
    if model:
        short, mode = _classify_model(model)
        line += f" | model: {short} | mode: {mode}"
    return line


def _extract_anthropic_usage(data: dict) -> tuple[int, int, int, int]:
    """Return (input, output, reasoning, total) for an Anthropic response.

    Anthropic bills extended-thinking output as regular ``output_tokens``,
    so reasoning is reported as 0 and total = input + output.
    """
    usage = data.get("usage") or {}
    in_t = int(usage.get("input_tokens", 0))
    out_t = int(usage.get("output_tokens", 0))
    return in_t, out_t, 0, in_t + out_t


def _extract_google_usage(data: dict) -> tuple[int, int, int, int]:
    """Return (input, output, reasoning, total) for a Gemini response.

    Gemini 2.5 reports thinking under ``thoughtsTokenCount`` separately from
    ``candidatesTokenCount`` (visible output).  Both are billed at the output
    rate.  ``totalTokenCount`` is the API's authoritative billed total.
    """
    meta = data.get("usageMetadata") or {}
    in_t = int(meta.get("promptTokenCount", 0))
    out_t = int(meta.get("candidatesTokenCount", 0))
    think_t = int(meta.get("thoughtsTokenCount", 0))
    tot_t = int(meta.get("totalTokenCount", 0)) or (in_t + out_t + think_t)
    return in_t, out_t, think_t, tot_t


class ChatClient:
    """Stateful AI chat client supporting Anthropic and Google Gemini.

    Uses httpx directly instead of SDKs to keep PyInstaller builds small.
    """

    def __init__(
        self,
        api_key: str,
        provider: str = PROVIDER_ANTHROPIC,
        model: str = "",
        max_tokens: int = 16384,
    ):
        self.api_key = api_key
        self.provider = provider
        self.model = model or DEFAULT_MODELS.get(provider, "")
        self.max_tokens = max_tokens
        self.system_prompt: str = ""
        self.conversation: list[dict] = []
        self._client = httpx.Client(timeout=httpx.Timeout(
            connect=30.0, read=300.0, write=30.0, pool=30.0,
        ))

    def set_system_prompt(self, prompt: str) -> None:
        self.system_prompt = prompt

    def _enforce_conversation_size(self) -> None:
        """If conversation chars exceed _CONVERSATION_CHAR_LIMIT, drop oldest
        middle messages, keeping conversation[0] and the most recent tail.
        """
        conv = self.conversation
        total = sum(len(m.get("content", "")) for m in conv)
        if total <= _CONVERSATION_CHAR_LIMIT or len(conv) <= 2:
            return

        first = conv[0]
        first_size = len(first.get("content", ""))
        budget = _CONVERSATION_CHAR_LIMIT - first_size

        kept_tail: list[dict] = []
        running = 0
        # Walk from the end, keep as many recent messages as fit.
        for msg in reversed(conv[1:]):
            size = len(msg.get("content", ""))
            if running + size > budget and kept_tail:
                break
            kept_tail.append(msg)
            running += size
        kept_tail.reverse()

        dropped = len(conv) - 1 - len(kept_tail)
        if dropped <= 0:
            return

        new_conv = [first] + kept_tail
        self.conversation = new_conv
        _log.warning(
            "ChatClient: conversation auto-truncated (%d chars > %d); "
            "kept first message + last %d of %d, dropped %d middle messages.",
            total, _CONVERSATION_CHAR_LIMIT, len(kept_tail), len(conv) - 1, dropped,
        )

    def send_message(
        self,
        user_message: str,
        *,
        call_site: str = "unknown",
        model: str | None = None,
        max_tokens: int | None = None,
        temperature: float | None = None,
        thinking_budget: int | None = None,
    ) -> str:
        """Send a message and return the assistant's response text.

        Blocking call — run from a background thread when used with Tkinter.

        ``max_tokens`` overrides ``self.max_tokens`` for this call only
        (None = the client default, unchanged for every existing caller).
        ``temperature`` and ``thinking_budget`` are opt-in and only attached
        to the provider request when explicitly passed (default None preserves
        strict ``{"maxOutputTokens"}`` payloads for Gemini compatibility).
        """
        self.conversation.append({"role": "user", "content": user_message})
        self._enforce_conversation_size()

        try:
            if self.provider == PROVIDER_GOOGLE:
                return self._send_google(
                    user_message,
                    call_site=call_site,
                    model=model,
                    max_tokens=max_tokens,
                    temperature=temperature,
                    thinking_budget=thinking_budget,
                )
            else:
                return self._send_anthropic(
                    user_message,
                    call_site=call_site,
                    model=model,
                    max_tokens=max_tokens,
                    temperature=temperature,
                )
        except Exception:
            # Remove the user message on failure
            self.conversation.pop()
            raise

    def _send_anthropic(
        self,
        user_message: str,
        *,
        call_site: str,
        model: str | None,
        max_tokens: int | None = None,
        temperature: float | None = None,
    ) -> str:
        """Send via Anthropic API."""
        used_model = model or self.model
        payload: dict = {
            "model": used_model,
            "max_tokens": max_tokens or self.max_tokens,
            "messages": self.conversation,
        }
        if temperature is not None:
            payload["temperature"] = float(temperature)
        if self.system_prompt:
            payload["system"] = self.system_prompt

        headers = {
            "x-api-key": self.api_key,
            "anthropic-version": ANTHROPIC_API_VERSION,
            "content-type": "application/json",
        }

        response = self._post_with_retry(
            lambda: self._client.post(ANTHROPIC_API_URL, json=payload,
                                      headers=headers),
            provider_label="Anthropic",
        )

        if response.status_code != 200:
            error_body = response.text
            try:
                err_json = response.json()
                error_body = err_json.get("error", {}).get("message", response.text)
            except Exception:
                pass
            raise RuntimeError(f"Anthropic API error {response.status_code}: {error_body}")

        data = response.json()
        assistant_text = ""
        for block in data.get("content", []):
            if block.get("type") == "text":
                assistant_text += block["text"]

        in_tok, out_tok, think_tok, tot_tok = _extract_anthropic_usage(data)
        _log_token_usage(
            call_site=call_site, provider=self.provider, model=used_model,
            input_tokens=in_tok, output_tokens=out_tok,
            reasoning_tokens=think_tok, total_tokens=tot_tok,
        )

        # Conversation history holds the raw response — the usage line is
        # caller-only so it doesn't bloat future API requests.
        self.conversation.append({"role": "assistant", "content": assistant_text})
        assistant_text += _format_usage_line(in_tok, out_tok, think_tok, tot_tok, used_model)
        return assistant_text

    def _post_gemini(self, payload: dict, used_model: str):
        """POST to Gemini; on 404 for a tier-override model, retry once
        with the configured default.

        The ultra tier points at a PREVIEW model id — Google renames and
        retires those, so a stale name must degrade to the standard
        model instead of killing the caller's whole run (e.g. the
        evolution pipeline). Returns ``(response, actual_model_used)``
        so usage logging and the chat footer reflect reality.
        """
        headers = {"content-type": "application/json"}
        url = GOOGLE_API_URL.format(model=used_model) + f"?key={self.api_key}"
        response = self._client.post(url, json=payload, headers=headers)
        if response.status_code == 404 and used_model != self.model:
            fallback = self.model or GOOGLE_MODEL_PRO
            url = GOOGLE_API_URL.format(model=fallback) + f"?key={self.api_key}"
            response = self._client.post(url, json=payload, headers=headers)
            used_model = fallback
        return response, used_model

    def _send_google(
        self,
        user_message: str,
        *,
        call_site: str,
        model: str | None,
        max_tokens: int | None = None,
        temperature: float | None = None,
        thinking_budget: int | None = None,
    ) -> str:
        """Send via Google Gemini API."""
        used_model = model or self.model

        # Build Gemini conversation format
        contents = []

        # System instruction is separate in Gemini
        if self.system_prompt:
            system_instruction = {"parts": [{"text": self.system_prompt}]}
        else:
            system_instruction = None

        # Replay stored text only. This path does not use function calling,
        # so Gemini 3 thought-signature checks do not apply.
        for msg in self.conversation:
            role = "user" if msg["role"] == "user" else "model"
            contents.append({
                "role": role,
                "parts": [{"text": msg["content"]}],
            })

        gen_cfg: dict = {
            "maxOutputTokens": max_tokens or self.max_tokens,
        }
        if temperature is not None:
            gen_cfg["temperature"] = float(temperature)
        if thinking_budget is not None:
            gen_cfg["thinkingConfig"] = {"thinkingBudget": int(thinking_budget)}

        payload: dict = {
            "contents": contents,
            "generationConfig": gen_cfg,
        }
        if system_instruction:
            payload["system_instruction"] = system_instruction

        # The 404 stale-preview-model fallback lives inside _post_gemini and
        # is unchanged; the box carries the model it settled on so a retry
        # after the fallback keeps using the fallback model (issue #108).
        box = {"model": used_model}

        def _post():
            resp, box["model"] = self._post_gemini(payload, box["model"])
            return resp

        response = self._post_with_retry(_post, provider_label="Gemini")
        used_model = box["model"]

        if response.status_code != 200:
            error_body = response.text
            try:
                err_json = response.json()
                error_body = err_json.get("error", {}).get("message", response.text)
            except Exception:
                pass
            raise RuntimeError(f"Gemini API error {response.status_code}: {error_body}")

        data = response.json()
        assistant_text = ""
        candidates = data.get("candidates", [])
        if candidates:
            parts = candidates[0].get("content", {}).get("parts", [])
            for part in parts:
                if "text" in part:
                    assistant_text += part["text"]

        in_tok, out_tok, think_tok, tot_tok = _extract_google_usage(data)
        _log_token_usage(
            call_site=call_site, provider=self.provider, model=used_model,
            input_tokens=in_tok, output_tokens=out_tok,
            reasoning_tokens=think_tok, total_tokens=tot_tok,
        )

        # Conversation history holds the raw response — annotations
        # (truncation warning, usage line) are caller-only.
        self.conversation.append({"role": "assistant", "content": assistant_text})

        if candidates and candidates[0].get("finishReason") == "MAX_TOKENS":
            assistant_text += f"\n\n{TRUNCATION_WARNING}"
        assistant_text += _format_usage_line(in_tok, out_tok, think_tok, tot_tok, used_model)

        return assistant_text

    def one_shot(
        self,
        user_message: str,
        system_prompt: str | None = None,
        max_tokens: int | None = None,
        *,
        call_site: str = "unknown",
        model: str | None = None,
        temperature: float | None = None,
        thinking_budget: int | None = None,
    ) -> str:
        """Single API call without modifying conversation history.

        Uses the given system_prompt (or self.system_prompt if None).
        Does NOT append to self.conversation.
        Useful for code generation where we don't want to bloat chat history.
        """
        prompt = system_prompt if system_prompt is not None else self.system_prompt
        tokens = max_tokens or self.max_tokens
        if self.provider == PROVIDER_GOOGLE:
            return self._one_shot_google(
                user_message,
                prompt,
                tokens,
                call_site=call_site,
                model=model,
                temperature=temperature,
                thinking_budget=thinking_budget,
            )
        return self._one_shot_anthropic(
            user_message,
            prompt,
            tokens,
            call_site=call_site,
            model=model,
            temperature=temperature,
        )

    def _post_with_retry(self, do_post, *, provider_label: str):
        """Run ``do_post()`` (returns an httpx response), retrying transient
        HTTP failures with exponential backoff.

        Retries only on :data:`_TRANSIENT_STATUS` (429 / 5xx) — a model
        outage or rate limit is worth waiting out, a 400/401/404 is not
        and is returned on the first response exactly as before
        (issue #108).  The last response is returned when the attempts
        are exhausted, so the caller raises its usual error.

        ``do_post`` carries all the per-call context, which keeps
        :meth:`one_shot` stateless.
        """
        delay = _RETRY_BASE_DELAY
        response = None
        for attempt in range(1, _RETRY_ATTEMPTS + 1):
            response = do_post()
            if response.status_code not in _TRANSIENT_STATUS:
                return response
            if attempt == _RETRY_ATTEMPTS:
                break
            _log.warning(
                "%s API transient error %d (attempt %d/%d) — retrying in %.0fs",
                provider_label, response.status_code, attempt,
                _RETRY_ATTEMPTS, delay,
            )
            time.sleep(delay)
            delay *= 2
        if response is not None:
            _log.error(
                "%s API still failing with %d after %d attempts — giving up",
                provider_label, response.status_code, _RETRY_ATTEMPTS,
            )
        return response

    def _one_shot_anthropic(
        self,
        user_message: str,
        system_prompt: str = "",
        max_tokens: int = 0,
        *,
        call_site: str = "unknown",
        model: str | None = None,
        temperature: float | None = None,
    ) -> str:
        used_model = model or self.model
        payload: dict = {
            "model": used_model,
            "max_tokens": max_tokens or self.max_tokens,
            "messages": [{"role": "user", "content": user_message}],
        }
        if temperature is not None:
            payload["temperature"] = float(temperature)
        if system_prompt:
            payload["system"] = system_prompt

        headers = {
            "x-api-key": self.api_key,
            "anthropic-version": ANTHROPIC_API_VERSION,
            "content-type": "application/json",
        }

        response = self._post_with_retry(
            lambda: self._client.post(ANTHROPIC_API_URL, json=payload,
                                      headers=headers),
            provider_label="Anthropic",
        )

        if response.status_code != 200:
            error_body = response.text
            try:
                err_json = response.json()
                error_body = err_json.get("error", {}).get("message", response.text)
            except Exception:
                pass
            raise RuntimeError(f"Anthropic API error {response.status_code}: {error_body}")

        data = response.json()
        assistant_text = ""
        for block in data.get("content", []):
            if block.get("type") == "text":
                assistant_text += block["text"]

        in_tok, out_tok, think_tok, tot_tok = _extract_anthropic_usage(data)
        _log_token_usage(
            call_site=call_site, provider=self.provider, model=used_model,
            input_tokens=in_tok, output_tokens=out_tok,
            reasoning_tokens=think_tok, total_tokens=tot_tok,
        )
        assistant_text += _format_usage_line(in_tok, out_tok, think_tok, tot_tok, used_model)
        return assistant_text

    def _one_shot_google(
        self,
        user_message: str,
        system_prompt: str = "",
        max_tokens: int = 0,
        *,
        call_site: str = "unknown",
        model: str | None = None,
        temperature: float | None = None,
        thinking_budget: int | None = None,
    ) -> str:
        used_model = model or self.model
        contents = [{"role": "user", "parts": [{"text": user_message}]}]

        gen_cfg: dict = {"maxOutputTokens": max_tokens or self.max_tokens}
        if temperature is not None:
            gen_cfg["temperature"] = float(temperature)
        if thinking_budget is not None:
            gen_cfg["thinkingConfig"] = {"thinkingBudget": int(thinking_budget)}

        payload: dict = {
            "contents": contents,
            "generationConfig": gen_cfg,
        }
        if system_prompt:
            payload["system_instruction"] = {"parts": [{"text": system_prompt}]}

        # The 404 stale-preview-model fallback lives inside _post_gemini and
        # is unchanged; the box carries the model it settled on so a retry
        # after the fallback keeps using the fallback model (issue #108).
        box = {"model": used_model}

        def _post():
            resp, box["model"] = self._post_gemini(payload, box["model"])
            return resp

        response = self._post_with_retry(_post, provider_label="Gemini")
        used_model = box["model"]

        if response.status_code != 200:
            error_body = response.text
            try:
                err_json = response.json()
                error_body = err_json.get("error", {}).get("message", response.text)
            except Exception:
                pass
            raise RuntimeError(f"Gemini API error {response.status_code}: {error_body}")

        data = response.json()
        assistant_text = ""
        candidates = data.get("candidates", [])
        if candidates:
            parts = candidates[0].get("content", {}).get("parts", [])
            for part in parts:
                if "text" in part:
                    assistant_text += part["text"]

        in_tok, out_tok, think_tok, tot_tok = _extract_google_usage(data)
        _log_token_usage(
            call_site=call_site, provider=self.provider, model=used_model,
            input_tokens=in_tok, output_tokens=out_tok,
            reasoning_tokens=think_tok, total_tokens=tot_tok,
        )

        if candidates and candidates[0].get("finishReason") == "MAX_TOKENS":
            assistant_text += f"\n\n{TRUNCATION_WARNING}"
        assistant_text += _format_usage_line(in_tok, out_tok, think_tok, tot_tok, used_model)

        return assistant_text

    @staticmethod
    def build_summary(conversation: list[dict], total_budget: int = 8000,
                      tier_a_limit: int = 3000) -> str:
        """Build a condensed conversation summary within a character budget.

        Prioritizes the first message (original context/code) and the last 4
        messages (final spec + recent exchanges).  Middle messages split the
        remaining budget equally and are dropped if budget is exhausted.
        """
        n = len(conversation)
        if n == 0:
            return ""

        tier_a_indices = {0} | {i for i in range(max(1, n - 4), n)}
        tier_b_count = n - len(tier_a_indices)

        tier_a_used = min(total_budget, len(tier_a_indices) * tier_a_limit)
        tier_b_budget = max(0, total_budget - tier_a_used)
        tier_b_per_msg = (tier_b_budget // tier_b_count) if tier_b_count > 0 else 0

        parts = []
        for i, msg in enumerate(conversation):
            role = "User" if msg["role"] == "user" else "Assistant"
            content = msg.get("content", "")
            max_len = tier_a_limit if i in tier_a_indices else tier_b_per_msg
            if max_len <= 0:
                continue
            if len(content) > max_len:
                content = content[:max_len] + "\n...(truncated)"
            parts.append(f"{role}: {content}")
        return "\n\n".join(parts)

    def reset(self) -> None:
        """Clear conversation history for a fresh start."""
        self.conversation.clear()

    def close(self) -> None:
        self._client.close()
