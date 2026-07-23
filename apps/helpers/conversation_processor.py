import asyncio
from datetime import date

from apps.prompts import SUMMARY_PROMPT,EXTRACTION_PROMPT 
from apps.config import SUMMARY_MODEL,EXTRACTION_MODEL 
from apps.services import client,groq_client


# ── Summary generation ──────────────────────────────────────────
async def generate_summary(old_messages: list):
    """Generate a concise summary of older conversation history."""
    formatted_prompt = SUMMARY_PROMPT.format(history=old_messages)
    summary = await asyncio.to_thread(
        client.chat.completions.create,
        model=SUMMARY_MODEL,
        temperature=0.6,
        max_tokens=300,
        messages=[{"role": "system", "content": formatted_prompt}],
    )
    return summary.choices[0].message.content


# ── Structured data extraction ──────────────────────────────────
date_today = date.today()
async def extract_text(messages: list):
    """Extract structured payment commitment data from conversation."""
    formatted_prompt = EXTRACTION_PROMPT.format(
        current_date=date_today,
        history=messages,
    )
    res = await asyncio.to_thread(
        groq_client.chat.completions.create,
        model=EXTRACTION_MODEL,
        temperature=0.5,
        response_format={"type": "json_object"},
        messages=[{"role": "system", "content": formatted_prompt}],
    )
    return res.choices[0].message.content