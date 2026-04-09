"""
텔레그램 뉴스 브리핑 봇 (python-telegram-bot).
즉시 브리핑(/get) 및 서울 시간 기준 일일 스케줄(/schedule)을 지원합니다.
"""

from __future__ import annotations

import asyncio
import logging
import re
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from telegram import Update
from telegram.ext import Application, CommandHandler, ContextTypes, Defaults

from env import TELEGRAM_BOT_TOKEN
from news_crew import NewsCrew

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger(__name__)

SEOUL_TZ = ZoneInfo("Asia/Seoul")
MESSAGE_CHUNK_SIZE = 3000


def job_name_for_chat(chat_id: int) -> str:
    return f"news_briefing_{chat_id}"


def kickoff_crew() -> str:
    """뉴스 크루를 실행하고 브리핑 텍스트를 반환합니다."""
    result = NewsCrew().crew().kickoff()
    if hasattr(result, "raw") and result.raw is not None:
        return str(result.raw)
    return str(result)


def parse_seoul_time_hh_mm(text: str) -> datetime.time | None:
    """'HH:MM' 또는 'H:MM' 형식을 파싱합니다. 실패 시 None."""
    m = re.fullmatch(r"(\d{1,2}):(\d{2})", text.strip())
    if not m:
        return None
    hour, minute = int(m.group(1)), int(m.group(2))
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        return None
    return datetime(2000, 1, 1, hour, minute, tzinfo=SEOUL_TZ).timetz()


def format_datetime_seoul(dt: datetime) -> str:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=SEOUL_TZ)
    else:
        dt = dt.astimezone(SEOUL_TZ)
    return dt.strftime("%Y년 %m월 %d일 %H:%M (KST)")


def format_timedelta_ko(delta: timedelta) -> str:
    total_seconds = max(0, int(delta.total_seconds()))
    hours, rem = divmod(total_seconds, 3600)
    minutes, seconds = divmod(rem, 60)
    parts: list[str] = []
    if hours:
        parts.append(f"{hours}시간")
    if minutes:
        parts.append(f"{minutes}분")
    if not parts:
        parts.append(f"{seconds}초")
    return " ".join(parts)


async def send_long_message(bot, chat_id: int, text: str) -> None:
    """긴 텍스트를 3000자 단위로 나누어 전송합니다. 2번째부터 (n/N) 접두사를 붙입니다."""
    if not text:
        await bot.send_message(chat_id=chat_id, text="(빈 브리핑입니다.)")
        return

    chunks: list[str] = []
    for i in range(0, len(text), MESSAGE_CHUNK_SIZE):
        chunks.append(text[i : i + MESSAGE_CHUNK_SIZE])

    n = len(chunks)
    for idx, chunk in enumerate(chunks):
        if idx == 0:
            body = chunk
        else:
            body = f"({idx + 1}/{n})\n{chunk}"
        await bot.send_message(chat_id=chat_id, text=body)


def remove_user_news_jobs(job_queue, chat_id: int) -> int:
    """해당 채팅의 뉴스 스케줄 job을 모두 제거하고, 제거한 개수를 반환합니다."""
    name = job_name_for_chat(chat_id)
    jobs = job_queue.get_jobs_by_name(name)
    count = 0
    for job in jobs:
        job.schedule_removal()
        count += 1
    return count


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.message is None:
        return
    text = (
        "안녕하세요! 뉴스 브리핑 봇입니다.\n\n"
        "사용 가능한 명령어:\n"
        "• /get — 지금 바로 뉴스 브리핑 받기\n"
        "• /schedule HH:MM — 매일 해당 시각(서울)에 자동 전송 (예: /schedule 09:00)\n"
        "• /check — 예약된 스케줄 확인\n"
        "• /cancel — 예약된 스케줄 모두 취소\n\n"
        "시간은 모두 대한민국 서울(Asia/Seoul) 기준입니다."
    )
    await update.message.reply_text(text)


async def cmd_get(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.message is None or update.effective_chat is None:
        return
    chat_id = update.effective_chat.id
    await update.message.reply_text("뉴스 브리핑을 준비하고 있습니다. 잠시만 기다려 주세요...")
    try:
        briefing = await asyncio.to_thread(kickoff_crew)
    except Exception:
        logger.exception("kickoff_crew failed for chat_id=%s", chat_id)
        await context.bot.send_message(
            chat_id=chat_id,
            text="뉴스 브리핑을 생성하는 중 오류가 발생했습니다. 잠시 후 /get 으로 다시 시도해 주세요.",
        )
        return
    await send_long_message(context.bot, chat_id, briefing)


async def cmd_schedule(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.message is None or update.effective_chat is None:
        return
    chat_id = update.effective_chat.id
    jq = context.application.job_queue
    if jq is None:
        await update.message.reply_text("내부 오류: 작업 예약 큐를 사용할 수 없습니다.")
        return

    if not context.args or len(context.args) != 1:
        await update.message.reply_text(
            "시간을 HH:MM 형식으로 입력해 주세요.\n"
            "예시: /schedule 09:00\n"
            "(24시간제, 서울 기준)"
        )
        return

    when = parse_seoul_time_hh_mm(context.args[0])
    if when is None:
        await update.message.reply_text(
            "시간 형식이 올바르지 않습니다.\n"
            "사용법: /schedule 09:00\n"
            "시간은 00:00 ~ 23:59 사이여야 합니다."
        )
        return

    remove_user_news_jobs(jq, chat_id)

    jq.run_daily(
        scheduled_daily_briefing,
        time=when,
        chat_id=chat_id,
        name=job_name_for_chat(chat_id),
    )

    jobs_after = jq.get_jobs_by_name(job_name_for_chat(chat_id))
    next_run: datetime | None = jobs_after[0].next_t if jobs_after else None

    if next_run is None:
        await update.message.reply_text(
            f"스케줄이 등록되었습니다. 매일 서울 시각 {context.args[0]}에 뉴스 브리핑을 보내 드립니다.\n"
            "(다음 실행 시각을 아직 계산하지 못했습니다. /check 로 확인해 주세요.)"
        )
        return

    now_seoul = datetime.now(SEOUL_TZ)
    next_seoul = next_run.astimezone(SEOUL_TZ)
    until = next_seoul - now_seoul
    await update.message.reply_text(
        "스케줄이 설정되었습니다.\n\n"
        f"• 매일 실행 시각(서울): {context.args[0]}\n"
        f"• 다음 실행 예정: {format_datetime_seoul(next_run)}\n"
        f"• 남은 시간: 약 {format_timedelta_ko(until)}\n\n"
        "다른 시간으로 바꾸려면 다시 /schedule HH:MM 을 보내시면 됩니다."
    )


async def cmd_check(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.message is None or update.effective_chat is None:
        return
    chat_id = update.effective_chat.id
    jq = context.application.job_queue
    if jq is None:
        await update.message.reply_text("내부 오류: 작업 예약 큐를 사용할 수 없습니다.")
        return

    jobs = jq.get_jobs_by_name(job_name_for_chat(chat_id))
    if not jobs:
        await update.message.reply_text("예약된 스케줄이 없습니다.\n설정: /schedule 09:00")
        return

    job = jobs[0]
    next_t = job.next_t
    if next_t is None:
        await update.message.reply_text(
            "스케줄은 등록되어 있으나 다음 실행 시각을 확인할 수 없습니다. 잠시 후 다시 /check 해 주세요."
        )
        return

    now_seoul = datetime.now(SEOUL_TZ)
    next_seoul = next_t.astimezone(SEOUL_TZ)
    until = next_seoul - now_seoul
    await update.message.reply_text(
        "예약된 스케줄이 있습니다.\n\n"
        f"• 다음 뉴스 브리핑: {format_datetime_seoul(next_t)}\n"
        f"• 남은 시간: 약 {format_timedelta_ko(until)}"
    )


async def cmd_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.message is None or update.effective_chat is None:
        return
    chat_id = update.effective_chat.id
    jq = context.application.job_queue
    if jq is None:
        await update.message.reply_text("내부 오류: 작업 예약 큐를 사용할 수 없습니다.")
        return

    removed = remove_user_news_jobs(jq, chat_id)
    if removed == 0:
        await update.message.reply_text("취소할 예약 스케줄이 없습니다.")
    else:
        await update.message.reply_text("예약된 뉴스 스케줄을 취소했습니다. 다시 받으시려면 /schedule HH:MM 을 이용해 주세요.")


async def scheduled_daily_briefing(context: ContextTypes.DEFAULT_TYPE) -> None:
    job = context.job
    if job is None or job.chat_id is None:
        return
    chat_id = job.chat_id
    try:
        briefing = await asyncio.to_thread(kickoff_crew)
        await send_long_message(context.bot, chat_id, briefing)
    except Exception:
        logger.exception("scheduled briefing failed for chat_id=%s", chat_id)
        try:
            await context.bot.send_message(
                chat_id=chat_id,
                text="[예약 브리핑] 뉴스를 생성하는 중 오류가 발생했습니다. /get 으로 다시 시도해 주세요.",
            )
        except Exception:
            logger.exception("failed to notify user about scheduled error chat_id=%s", chat_id)


def main() -> None:
    application = (
        Application.builder()
        .token(TELEGRAM_BOT_TOKEN)
        .defaults(Defaults(tzinfo=SEOUL_TZ))
        .build()
    )
    application.add_handler(CommandHandler("start", cmd_start))
    application.add_handler(CommandHandler("get", cmd_get))
    application.add_handler(CommandHandler("schedule", cmd_schedule))
    application.add_handler(CommandHandler("check", cmd_check))
    application.add_handler(CommandHandler("cancel", cmd_cancel))

    application.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
