import asyncio
from datetime import date
import logging

from apps.prompts import SUMMARY_PROMPT, EXTRACTION_PROMPT
from apps.config import SUMMARY_MODEL, EXTRACTION_MODEL
from openai import AsyncOpenAI 
from apps.config import OPENROUTER_API_KEY

logger = logging.getLogger("voice_pipeline-workflow.py")


class HistoryManager:
    """Manages conversation history, caching, and background processing.""" 
    def __init__(self):
        self.client = AsyncOpenAI(api_key=OPENROUTER_API_KEY) 


    async def _generate_summary(self, old_messages: list):
        """Generate a concise summary of older conversation history."""
        formatted_prompt = SUMMARY_PROMPT.format(history=old_messages)
        summary = await self.client.chat.completions.create(
            model=SUMMARY_MODEL,
            temperature=0.6,
            max_tokens=300,
            messages=[{"role": "system", "content": formatted_prompt}],
        )
        return summary.choices[0].message.content

    async def _extract_text(self, messages: list):
        """Extract structured payment commitment data from conversation."""
        date_today = date.today()
        formatted_prompt = EXTRACTION_PROMPT.format(
            current_date=date_today,
            history=messages,
        )
        res = await self.client.chat.completions.create(
            model=EXTRACTION_MODEL,
            temperature=0.5,
            response_format={"type": "json_object"},
            messages=[{"role": "system", "content": formatted_prompt}],
        )
        return res.choices[0].message.content

    def process_cache(self, cache: dict, history: list):
        """Process conversation cache and history management.

        Handles:
        - Consuming completed background summary tasks
        - Triggering new summary generation when history grows
        - Triggering data extraction tasks
        """
        # if a background summary finished since last turn, consume it now
        if cache.get("summary_task") is not None and cache["summary_task"].done():
            try:
                summary_text = cache["summary_task"].result()
                cache["summary"] = summary_text
                del history[:cache["summary_span"]]
                history.insert(0, {"role": "system", "content": summary_text})
                user_turn_index = len(history) - 1  # index shifted after the splice
            except Exception:
                logger.exception("Background summary generation failed; discarding")
            finally:
                cache["summary_task"] = None

        # if history is long and no summary is currently in flight, kick one off
        from apps.config import CHAT_THRESHOLD
        if len(history) >= (2 * CHAT_THRESHOLD) and cache.get("summary_task") is None:
            cache["summary_span"] = 2 * CHAT_THRESHOLD
            cache["summary_task"] = asyncio.create_task(
                self._generate_summary(history[:2 * CHAT_THRESHOLD])
            )
            # keep a reference so it isn't garbage-collected mid-flight
            cache["extract_task"] = asyncio.create_task(self._extract_text(history))
