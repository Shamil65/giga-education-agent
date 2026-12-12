"""Deployment policy, independent of prices and user input. No network access."""
from urllib.parse import urlsplit

from .llm_control import BudgetStop

CHAT_MODELS = frozenset({"GigaChat/GigaChat-3-Pro", "ai-sage/GigaChat3.5-432B-A28B-Reasoning"})
EMBED_MODELS = frozenset({"ai-sage/Giga-Embeddings-instruct-3B"})


class ModelPolicyError(BudgetStop):
    """The gateway configuration or model id is invalid."""


def check_gateway(url: str) -> str:
    """Validate the deployment's HTTPS base URL before sending credentials."""
    try:
        if any(char.isspace() or ord(char) < 32 for char in url) or any(char in url for char in "\\?#"):
            raise ValueError
        parsed = urlsplit(url)
        if parsed.scheme != "https" or not parsed.hostname or "@" in parsed.netloc:
            raise ValueError
        if parsed.port is not None and not 1 <= parsed.port <= 65535:
            raise ValueError
    except ValueError:
        raise ModelPolicyError("OPENAI_BASE_URL должен быть HTTPS-адресом без учётных данных, запроса и фрагмента") from None
    return url.rstrip("/")


def check_model(model: str, kind: str = "chat") -> str:
    allowed = EMBED_MODELS if kind == "embed" else CHAT_MODELS
    if model not in allowed:
        raise ModelPolicyError("Модель не входит в разрешённый каталог для операции " + kind)
    return model
