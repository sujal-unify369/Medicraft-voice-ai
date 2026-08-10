from apps.config import TTT_MODEL
from apps.prompts import SYSTEM_PROMPT
from groq import AsyncGroq 
from apps.config import GROQ_API_KEY


class LLM:
    # initialise groq
    def __init__(self):
        self.groq_client = AsyncGroq(api_key=GROQ_API_KEY) 

    async def llm_stream(self,history: list):
        """Stream LLM responses for the given conversation history."""
        llm = await self.groq_client.chat.completions.create(
            model=TTT_MODEL,
            messages=[{"role": "system", "content": SYSTEM_PROMPT}, *history],
            stream=True,
        )
        async for chunk in llm:
            yield chunk
