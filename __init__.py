"""Advisor plugin — persistent second-model review for each agent turn.

Registers:
  - ``post_llm_call`` hook — fires at end of each turn, triggers review
  - ``on_session_finalize`` hook — bounded background-review shutdown grace
  - ``/advisor`` slash command — on/off/status
"""

import logging

from .runtime import AdvisorRuntime

logger = logging.getLogger(__name__)

_runtime: AdvisorRuntime | None = None


def register(ctx):
    global _runtime

    _runtime = AdvisorRuntime(ctx)

    # Register the post_llm_call hook — fires once per turn at completion.
    # Kwargs include: turn_id, user_message, assistant_response,
    # conversation_history, model, session_id, task_id, platform.
    ctx.register_hook("pre_llm_call", _on_pre_llm_call)
    ctx.register_hook("post_llm_call", _on_post_llm_call)
    ctx.register_hook("on_session_finalize", _on_session_finalize)
    ctx.register_hook("on_session_reset", _on_session_reset)

    # Register the /advisor slash command
    ctx.register_command(
        name="advisor",
        handler=_handle_advisor,
        description="Toggle/inspect advisor. Usage: /advisor [on|off|status]",
    )

    # Contribute the advisor badge to the CLI status bar, so "is it on, and
    # which provider/model is reviewing" is visible without running
    # /advisor status. Renders after the YOLO badge; ``field="advisor"`` lets
    # a user keep it while hiding other fields via display.status_bar.fields.
    #
    # Optional seam: ``register_status_segment`` is newer than the hooks this
    # plugin needs, so a build without it must still load — the badge is a
    # convenience, not a capability. (Without the guard, register() would raise
    # AttributeError and disable the whole plugin on that build.)
    register_segment = getattr(ctx, "register_status_segment", None)
    if callable(register_segment):
        register_segment("model", _status_segment, priority=100, field="advisor")

    logger.info("Advisor plugin registered (state=%s)",
                "enabled" if _runtime.state.enabled else "disabled")


def _on_pre_llm_call(**kwargs):
    """Hook: attach pending asides to the session's next turn."""
    runtime = _get_runtime()
    if runtime is None:
        return None
    return runtime.on_pre_llm_call(**kwargs)


def _on_post_llm_call(**kwargs):
    """Hook: fires after each completed agent turn."""
    runtime = _get_runtime()
    if runtime is None:
        return
    runtime.on_post_llm_call(**kwargs)


def _on_session_finalize(**kwargs):
    """Bound shutdown latency while allowing a fast review to finish."""
    runtime = _get_runtime()
    if runtime is not None:
        runtime.on_session_finalize(**kwargs)


def _on_session_reset(**kwargs):
    """Drop late advice for the conversation /new just ended."""
    runtime = _get_runtime()
    if runtime is not None:
        runtime.on_session_reset(**kwargs)


def _handle_advisor(args: str, session_key: str = "") -> str | None:
    """Slash command handler for /advisor [on|off|status].

    ``session_key`` is passed by Hermes (keyword handlers get the calling
    session) so ``/advisor test`` injects into the session that typed it.
    """
    runtime = _get_runtime()
    if runtime is None:
        return "Advisor plugin not initialized."
    return runtime.handle_command(args, session_key)


def _get_runtime() -> AdvisorRuntime | None:
    return _runtime


def _status_segment():
    """Status-bar badge: ``⚖ provider/model`` when on, ``⚖ off`` when not.

    Answers the three questions a glance at the footer should answer — is the
    advisor configured (the badge exists at all), is it on, and which
    provider/model is doing the review. Reads only in-memory state, so it is
    safe on a bar that repaints per keystroke.

    Returns a plain string, which ``ctx.register_status_segment`` accepts and
    renders in the host's default segment style. That keeps the plugin on
    documented plugin APIs only (catalog rule 9): importing ``StatusSegment`` /
    ``STYLE_DIM`` from ``hermes_cli.status_segments`` would bind the plugin to a
    core module that carries no compatibility promise.
    """
    runtime = _get_runtime()
    if runtime is None:
        return None
    state = runtime.state
    if not state.enabled:
        return "⚖ off"

    model = (state.model or "").strip()
    provider = (state.provider or "").strip()
    if model and provider:
        return f"⚖ {provider}/{model}"
    if model:
        return f"⚖ {model}"
    return "⚖ on"
