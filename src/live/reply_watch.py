"""Login-time reply-channel diagnostics (issue #219).

Logging and one Discord alert. This does not connect, reconnect, gate
orders, or start a thread. The caller supplies the scheduler: GUI and
headless both pass Tk ``root.after``, which the headless main loop
already pumps.

``mark_reply_arrived`` is the only function a COM callback may call.
It does a queue put, the same primitive the other COM handlers use.
"""

from __future__ import annotations

import queue
from collections.abc import Callable

from src.live.reply_link_poller import SILENT_ALERT

REPLY_SILENT_MS = 60_000
REPLY_PROBE_MS = 30_000

# COM thread → main thread. Separate from the UI queue so the watchdog
# can see an arrival without dispatching other events.
_arrived: queue.Queue[str] = queue.Queue()


def mark_reply_arrived(kind: str) -> None:
    """Record OnConnect / OnComplete. Safe from a COM callback.

    Failures are swallowed. A diagnostic must not raise into the
    callback that delivers the reply event.
    """
    try:
        _arrived.put_nowait(str(kind))
    except Exception:
        pass


def _take_arrived() -> list[str]:
    found: list[str] = []
    while True:
        try:
            found.append(_arrived.get_nowait())
        except queue.Empty:
            return found


def clear_reply_arrived() -> None:
    """Drop queued arrivals. Tests use this so cases stay independent."""
    _take_arrived()


# Names already used by the link machine, plus the success code.
# ConnectByID logging must not call SKCOM to translate a return value.
# 2003 is SK_WARNING_LOGIN_ALREADY. 9996 is SK_ERROR_UPDATE_API_REQUIRED.
# 507 is the live SKOrderLib auth-timeout the gateway returns as
# ``[507] 驗證逾時，請重新登入。`` (issue #483). 101 is a login-token
# fault and 1109 is SK_ERROR_THERE_IS_NO_TOKEN; both also need a re-login.
# 1038 is SK_ERROR_CERT_NOT_VERIFIED (issue #486). It stays out of
# AUTH_EXPIRED_CODES so the first hit can re-read the certificate
# in-process before the #484 restart path.
SK_RETURN_CODE_NAMES = {
    0: "SK_SUCCESS",
    101: "SK_ERROR_LOGIN_TOKEN",
    507: "SK_ERROR_AUTH_TIMEOUT",
    1038: "SK_ERROR_CERT_NOT_VERIFIED",
    1109: "SK_ERROR_THERE_IS_NO_TOKEN",
    2003: "SK_WARNING_LOGIN_ALREADY",
    2005: "SK_WARNING_CERT_VERIFIED_ALREADY",
    9996: "SK_ERROR_UPDATE_API_REQUIRED",
}

AUTH_EXPIRED_CODES = frozenset({507, 101, 1109})
CERT_NOT_VERIFIED_CODE = 1038
CERT_VERIFY_OK_CODES = frozenset({0, 2005})


def cert_verify_succeeded(code) -> bool:
    """True when ``ReadCertByID`` returned success or already-verified."""
    if isinstance(code, bool) or code is None:
        return False
    try:
        return int(code) in CERT_VERIFY_OK_CODES
    except (TypeError, ValueError):
        return False


def _extract_code_in(value, codes) -> int | None:
    """Parse a SKOrderLib code that belongs to ``codes``.

    Sync returns are ints. Async errors arrive as ``\"507, …\"`` or
    ``\"[507] …\"``. ``bool`` is rejected because ``True`` is an ``int``
    subclass. Success, ``2003``, the OI markers ``001`` / ``##``, and a
    parseable position or rights row are not a match.
    """
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value if value in codes else None
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    try:
        from src.live.account_monitor import parse_future_rights, parse_open_interest
        if parse_open_interest(text) is not None or parse_future_rights(text) is not None:
            return None
    except Exception:
        pass
    token = ""
    if text.startswith("["):
        end = text.find("]")
        if end > 1:
            token = text[1:end].strip()
    if not token:
        token = text.split(",", 1)[0].strip()
        if token.startswith("[") and token.endswith("]"):
            token = token[1:-1].strip()
    if not token:
        return None
    try:
        number = int(token)
    except (TypeError, ValueError):
        return None
    if number in codes:
        return number
    return None


def extract_auth_expired_code(value) -> int | None:
    """Return an auth-expiry code, or None when ``value`` is not one."""
    return _extract_code_in(value, AUTH_EXPIRED_CODES)


def extract_cert_not_verified_code(value) -> int | None:
    """Return 1038 when ``value`` is cert-not-verified, else None."""
    return _extract_code_in(value, frozenset({CERT_NOT_VERIFIED_CODE}))


def format_return_code(code, lookup=None) -> str:
    """Static name first. Unknown codes use ``lookup`` or the raw number.

    A code in ``SK_RETURN_CODE_NAMES`` never calls ``lookup``. Pass
    ``lookup=None`` to forbid a SKCOM call, which is what ConnectByID
    logging does.
    """
    try:
        number = int(code)
    except (TypeError, ValueError):
        return str(code)
    name = SK_RETURN_CODE_NAMES.get(number)
    if name is not None:
        return f"{number} {name}"
    if lookup is None:
        return str(number)
    return describe_return_code(number, lookup)


def describe_return_code(code, lookup) -> str:
    """SKCOM message when ``lookup`` works, otherwise the raw code.

    ``lookup`` is ``SKCenterLib_GetReturnCodeMessage`` or None. A missing
    lookup, an empty message, or a raised error all fall back to ``code``.
    Known codes should go through :func:`format_return_code` first so
    this lookup is not used for them.
    """
    if not callable(lookup):
        return str(code)
    try:
        msg = lookup(code)
    except Exception:
        return str(code)
    if msg is None:
        return str(code)
    text = str(msg).strip()
    if not text:
        return str(code)
    return f"{code} {text}"


class ReplyChannelWatch:
    """One silent-reply watchdog and one IsConnectedByID read per login.

    ``schedule(ms, fn) -> token`` and ``cancel(token)`` are Tk after /
    after_cancel on both the GUI and the headless root. ``probe(user_id)``
    performs the COM read. Its result is only logged.
    """

    def __init__(
        self,
        *,
        schedule: Callable,
        cancel: Callable,
        log_error: Callable[[str], None],
        log_info: Callable[[str], None],
        notify: Callable[[str], None],
        probe: Callable,
        on_silent: Callable[[], None] | None = None,
    ) -> None:
        self._schedule = schedule
        self._cancel = cancel
        self._log_error = log_error
        self._log_info = log_info
        self._notify = notify
        self._probe = probe
        self._on_silent_hook = on_silent
        self._generation = 0
        self._seen = False
        self._silent_fired = False
        self._probed = False
        self._silent_token = None
        self._probe_token = None

    def arm(self, user_id: str) -> None:
        """Arm the 60s watchdog and the 30s read for this login.

        An OnConnect / OnComplete already queued (ConnectByID can deliver
        one before this returns to the Tk loop) suppresses the watchdog.
        Scheduler failures are logged and swallowed so login continues.
        """
        try:
            self._cancel_silent()
            self._cancel_probe()
            self._generation += 1
            generation = self._generation
            self._silent_fired = False
            self._probed = False
            self._seen = bool(_take_arrived())
            if self._seen:
                self._silent_token = None
            else:
                self._silent_token = self._schedule(
                    REPLY_SILENT_MS,
                    lambda g=generation: self._on_silent(g),
                )
            self._probe_token = self._schedule(
                REPLY_PROBE_MS,
                lambda g=generation, u=user_id: self._on_probe(g, u),
            )
        except Exception as exc:
            self._safe_error(
                "[CONN] reply-channel watch arm failed: "
                f"[{type(exc).__name__}] {exc}")

    def rearm_silent(self) -> None:
        """New 60s silent episode. The 30s IsConnectedByID read stays put."""
        try:
            self._cancel_silent()
            self._generation += 1
            generation = self._generation
            self._silent_fired = False
            self._seen = bool(_take_arrived())
            if self._seen:
                self._silent_token = None
                return
            self._silent_token = self._schedule(
                REPLY_SILENT_MS,
                lambda g=generation: self._on_silent(g),
            )
        except Exception as exc:
            self._safe_error(
                "[CONN] reply silent rearm failed: "
                f"[{type(exc).__name__}] {exc}")

    def note_reply(self, kind: str) -> None:
        """Cancel the silent watchdog. The 30s read stays armed.

        Main thread only (Tk after_cancel). COM callbacks use
        ``mark_reply_arrived`` and the UI queue, which lands here.
        ``kind`` is OnConnect or OnComplete; it is named in the failure
        line and does not change what is cancelled.
        """
        try:
            _take_arrived()
            self._seen = True
            self._cancel_silent()
        except Exception as exc:
            self._seen = True
            self._safe_error(
                f"[CONN] reply watch cancel failed on {kind}: "
                f"[{type(exc).__name__}] {exc}")

    def _cancel_silent(self) -> None:
        token = self._silent_token
        self._silent_token = None
        self._cancel_token(token)

    def _cancel_probe(self) -> None:
        token = self._probe_token
        self._probe_token = None
        self._cancel_token(token)

    def _cancel_token(self, token) -> None:
        if token is None:
            return
        try:
            self._cancel(token)
        except Exception:
            pass

    def _on_silent(self, generation: int) -> None:
        self._silent_token = None
        try:
            if _take_arrived():
                self._seen = True
            if (generation != self._generation
                    or self._seen
                    or self._silent_fired):
                return
            self._silent_fired = True
            if self._on_silent_hook is not None:
                try:
                    self._on_silent_hook()
                except Exception as exc:
                    self._safe_error(
                        "[CONN] reply silent watch failed: "
                        f"[{type(exc).__name__}] {exc}")
                return
            try:
                self._log_error(SILENT_ALERT)
            except Exception:
                pass
            try:
                self._notify(SILENT_ALERT)
            except Exception as exc:
                self._safe_error(
                    "[CONN] reply silent discord failed: "
                    f"[{type(exc).__name__}] {exc}")
        except Exception as exc:
            self._safe_error(
                "[CONN] reply silent watch failed: "
                f"[{type(exc).__name__}] {exc}")

    def _on_probe(self, generation: int, user_id: str) -> None:
        self._probe_token = None
        try:
            if generation != self._generation or self._probed:
                return
            self._probed = True
            try:
                value = self._probe(user_id)
            except Exception as exc:
                self._safe_error(
                    "[CONN] IsConnectedByID raised: "
                    f"[{type(exc).__name__}] {exc}")
                return
            try:
                self._log_info(
                    f"[CONN] IsConnectedByID={value} at 30s after login")
            except Exception:
                pass
        except Exception as exc:
            self._safe_error(
                "[CONN] IsConnectedByID probe failed: "
                f"[{type(exc).__name__}] {exc}")

    def _safe_error(self, msg: str) -> None:
        try:
            self._log_error(msg)
        except Exception:
            pass
