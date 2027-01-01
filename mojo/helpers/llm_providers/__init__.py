from .anthropic import AnthropicProvider
from .bedrock import BedrockProvider


PROVIDERS = {"anthropic": AnthropicProvider, "bedrock": BedrockProvider}


def get_provider(name, **kwargs):
    provider = PROVIDERS.get(name)
    if provider is None:
        return None
    return provider(**kwargs)


def max_tools(name):
    """The most tools one request to this provider may declare, or None."""
    return getattr(PROVIDERS.get(name), "max_tools", None)
