# LLM Client (Groq through its OpenAI-compatible API; used by the chat loop and the alert explanations)
#
# Provider, endpoint, key variable and model all come from config/settings.yaml (section llm), so another
# OpenAI-compatible provider is a config change, not a code change. The key itself is read from the environment.

import os
import re

import openai

NO_KEY_MESSAGE = 'no LLM key configured ({key_env}); the tools and alerts still work'


def llm_settings(cfg):
    """Purpose: the llm section of settings.yaml."""
    return cfg.settings['llm']


def has_key(cfg):
    """Purpose: True when the LLM key is set (without it the system runs with template explanations)."""
    return bool(os.environ.get(llm_settings(cfg)['key_env']))


def get_client(cfg, max_retries=None):
    """Purpose: build the client and pick the model.
    Arguments: cfg - the loaded Config; max_retries - overrides llm.max_retries (the chat uses chat_max_retries).
    Returns: (client, model) - an openai.OpenAI client pointed at Groq, and the model id.
    Raises: RuntimeError when the key is missing.
    Assumption: the SDK retries 429 (rate limit) and 5xx answers itself, with back-off, max_retries times."""
    settings = llm_settings(cfg)
    api_key = os.environ.get(settings['key_env'])
    if not api_key:
        raise RuntimeError(NO_KEY_MESSAGE.format(key_env=settings['key_env']))
    model = os.environ.get(settings['model_env'], settings['default_model'])
    client = openai.OpenAI(api_key=api_key, base_url=settings['base_url'],
                           max_retries=settings['max_retries'] if max_retries is None else max_retries,
                           timeout=settings['timeout_s'])
    return client, model


def seconds_in(duration):
    """Purpose: Groq's reset and retry times in seconds ('7.66s' -> 7.66, '1m2.5s' -> 62.5, '120ms' -> 0.12).
    Returns: None when the text is missing or has no known unit."""
    if not duration:
        return None
    total = 0.0
    found = False
    for number, unit in re.findall(r'([0-9.]+)(ms|h|m|s)', str(duration)):
        total = total + float(number) * {'ms': 0.001, 's': 1.0, 'm': 60.0, 'h': 3600.0}[unit]
        found = True
    if not found:
        try:
            return float(duration)                 # Retry-After may be plain seconds
        except ValueError:
            return None
    return total


def background_pause_s(cfg, headers):
    """Purpose: how long background LLM work must wait so the chat keeps its share of the per-minute quota.
    Arguments: headers - the provider's reply headers (x-ratelimit-remaining-tokens, x-ratelimit-reset-tokens).
    Returns: 0 when enough tokens remain; otherwise the seconds until the token window resets (60 if unknown).
    Assumption: the chat is the priority; background work only uses tokens above llm.chat_reserve_tokens."""
    remaining = headers.get('x-ratelimit-remaining-tokens')
    if remaining is None:
        return 0
    try:
        if int(float(remaining)) >= llm_settings(cfg)['chat_reserve_tokens']:
            return 0
    except ValueError:
        return 0
    wait = seconds_in(headers.get('x-ratelimit-reset-tokens'))
    return wait if wait is not None else 60.0
