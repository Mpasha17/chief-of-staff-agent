"""Telegram bot: proactive push of prioritized items with inline Approve / Edit / Reject.

Security: the bot only talks to TELEGRAM_CHAT_ID (the owner). Everyone else is ignored.
Run: ``cos bot`` (needs TELEGRAM_BOT_TOKEN from @BotFather, TELEGRAM_CHAT_ID from /start).
"""

from __future__ import annotations

import asyncio
import html
import logging
from datetime import UTC
from typing import Any

from cos_agent.schemas import TaskState
from cos_agent.service import ChiefOfStaff

log = logging.getLogger(__name__)
ICON = {"P0": "🔴", "P1": "🟠", "P2": "🟡", "P3": "⚪"}
ACTIONS = ("approve", "edit", "reject")


def format_card(t: dict[str, Any]) -> str:
    """Pure function so it can be unit-tested without Telegram."""
    d, e = t["decision"], t["event"]
    flags = [f for f in d.get("safety_flags", []) if not f.startswith("rule:")]
    lines = [
        f"{ICON.get(t['priority'], '')} <b>{t['priority']}</b> · {html.escape(e['source'])} · "
        f"<b>{html.escape(e['actor']['name'])}</b> ({html.escape(e['actor']['relationship'])})",
        f"<i>{html.escape(e.get('subject') or e['body'][:80])}</i>",
        f"Why: {html.escape(d['action'].get('rationale', '')[:300])}",
    ]
    if flags:
        lines.append(f"🛡️ Safety: {html.escape(', '.join(flags[:5]))}")
    lines.append(f"Proposed: <b>{html.escape(t['action_type'])}</b>")
    if t.get("draft"):
        lines.append(f"<pre>{html.escape(t['draft'][:1500])}</pre>")
    lines.append(f"<code>task {t['id']}</code>")
    return "\n".join(lines)


def keyboard_spec(task_id: str) -> list[list[tuple[str, str]]]:
    return [[("✅ Approve", f"approve:{task_id}"), ("✏️ Edit", f"edit:{task_id}"), ("❌ Reject", f"reject:{task_id}")]]


def parse_callback(data: str) -> tuple[str, str]:
    action, _, tid = data.partition(":")
    if action not in ACTIONS or not tid or len(tid) > 64:
        raise ValueError(f"bad callback {data!r}")
    return action, tid


def run_bot(cos: ChiefOfStaff | None = None) -> None:  # pragma: no cover - network
    from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
    from telegram.constants import ParseMode
    from telegram.ext import Application, CallbackQueryHandler, CommandHandler, ContextTypes, MessageHandler, filters

    cos = cos or ChiefOfStaff()
    s = cos.settings
    if not s.telegram_token:
        raise SystemExit("TELEGRAM_BOT_TOKEN is not set (create a bot with @BotFather)")
    owner = s.telegram_chat_id or cos.store.kv_get("telegram_chat_id")

    def kb(tid: str) -> InlineKeyboardMarkup:
        return InlineKeyboardMarkup(
            [[InlineKeyboardButton(a, callback_data=c) for a, c in row] for row in keyboard_spec(tid)]
        )

    def is_owner(update: Update) -> bool:
        return owner is not None and str(update.effective_chat.id) == str(owner)

    async def start(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        nonlocal owner
        if owner is None:  # first /start claims the bot (single-user, documented in README)
            owner = str(update.effective_chat.id)
            cos.store.kv_set("telegram_chat_id", owner)
        if not is_owner(update):
            return
        await update.message.reply_text(
            f"Chief of Staff online. Chat id {owner}. Commands: /run /queue /briefing /stats"
        )

    async def push(app: Application, t: dict[str, Any]) -> None:
        msg = await app.bot.send_message(
            chat_id=owner, text=format_card(t), parse_mode=ParseMode.HTML, reply_markup=kb(t["id"])
        )
        cos.store.mark_notified(t["id"], str(msg.message_id))

    async def run_cycle(app: Application) -> dict[str, Any]:
        res = await asyncio.to_thread(cos.run_once)
        from datetime import datetime

        for t in cos.store.due_notifications(datetime.now(UTC).isoformat()):
            if t["decision"].get("should_notify"):
                await push(app, t)
        return res

    async def cmd_run(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        if is_owner(update):
            res = await run_cycle(ctx.application)
            await update.message.reply_text(f"Processed {res['events']} new items, {res['tasks']} tasks.")

    async def cmd_queue(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        if not is_owner(update):
            return
        items = cos.store.list(TaskState.awaiting_approval.value, limit=10)
        if not items:
            await update.message.reply_text("Queue is empty 🎉")
        for t in items:
            await update.message.reply_text(format_card(t), parse_mode=ParseMode.HTML, reply_markup=kb(t["id"]))

    async def cmd_brief(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        if is_owner(update):
            await update.message.reply_text(cos.briefing(), parse_mode=ParseMode.MARKDOWN)

    async def cmd_stats(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        if is_owner(update):
            m = cos.metrics()
            await update.message.reply_text(
                f"Queue: {m['queue']}\nLLM: {m['llm']}\nCalls: {m['telemetry']['llm_calls']}, "
                f"tokens in/out {m['telemetry']['total_input_tokens']}/{m['telemetry']['total_output_tokens']}, "
                f"p95 {m['telemetry']['p95_llm_latency_ms']:.0f} ms"
            )

    async def on_button(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        q = update.callback_query
        if not is_owner(update):
            await q.answer("not authorized")
            return
        try:
            action, tid = parse_callback(q.data or "")
        except ValueError:
            await q.answer("invalid")
            return
        try:
            if action == "approve":
                res = await asyncio.to_thread(cos.approve, tid, None, "telegram")
                await q.edit_message_reply_markup(None)
                await q.message.reply_text(f"✅ {res['status']} (task {tid})")
            elif action == "reject":
                cos.reject(tid, actor="telegram")
                await q.edit_message_reply_markup(None)
                await q.message.reply_text(f"❌ Rejected (task {tid})")
            else:
                ctx.chat_data["editing"] = tid
                await q.message.reply_text("✏️ Send the new draft text as your next message.")
            await q.answer()
        except Exception as e:  # noqa: BLE001
            await q.answer(f"error: {e}"[:190], show_alert=True)

    async def on_text(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        if not is_owner(update) or "editing" not in ctx.chat_data:
            return
        tid = ctx.chat_data.pop("editing")
        t = cos.edit(tid, update.message.text, actor="telegram")
        await update.message.reply_text(format_card(t), parse_mode=ParseMode.HTML, reply_markup=kb(tid))

    async def tick(ctx: ContextTypes.DEFAULT_TYPE) -> None:
        if owner:
            try:
                await run_cycle(ctx.application)
            except Exception:  # noqa: BLE001
                log.exception("poll cycle failed")

    app = Application.builder().token(s.telegram_token).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("run", cmd_run))
    app.add_handler(CommandHandler("queue", cmd_queue))
    app.add_handler(CommandHandler("briefing", cmd_brief))
    app.add_handler(CommandHandler("stats", cmd_stats))
    app.add_handler(CallbackQueryHandler(on_button))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text))
    if app.job_queue:
        app.job_queue.run_repeating(tick, interval=s.poll_interval_s, first=5)
    log.info("telegram bot polling")
    app.run_polling()
