from typing import Optional

import openai

from .config import OPENAI_API_KEY

_openai_client: Optional[openai.OpenAI] = None


def openai_client() -> openai.OpenAI:
    """The process-wide OpenAI client, constructed on first use."""
    global _openai_client
    if _openai_client is None:
        _openai_client = openai.OpenAI(api_key=OPENAI_API_KEY)
    return _openai_client
