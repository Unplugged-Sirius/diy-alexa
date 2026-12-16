"""Creates the Claude client.

Provider "foundry" (Claude on Microsoft Foundry / Azure), authenticated with the first of:
  1. ANTHROPIC_FOUNDRY_API_KEY                      - simplest, best for an always-on Raspberry Pi
  2. AZURE_TENANT_ID + AZURE_CLIENT_ID + AZURE_CLIENT_SECRET (service principal) - also fine for the Pi
  3. your Azure CLI login (`az login`)              - what Claude Code uses on the laptop

Provider "anthropic" uses the first-party Claude API with ANTHROPIC_API_KEY.
"""
from __future__ import annotations

import logging
import os

import anthropic

log = logging.getLogger("llm")
FOUNDRY_SCOPE = "https://ai.azure.com/.default"


class AuthExpired(Exception):
    """The Azure sign-in needs renewing (e.g. `az login`)."""


def _azure_token_provider():
    try:
        from azure.core.exceptions import ClientAuthenticationError
        from azure.identity import (AzureCliCredential, ChainedTokenCredential, EnvironmentCredential,
                                    get_bearer_token_provider)
    except ImportError as e:
        raise RuntimeError("azure-identity isn't installed (pip install azure-identity), "
                           "or set ANTHROPIC_FOUNDRY_API_KEY in .env") from e
    creds = []
    if os.environ.get("AZURE_CLIENT_ID") and os.environ.get("AZURE_TENANT_ID"):
        creds.append(EnvironmentCredential())
    creds.append(AzureCliCredential(process_timeout=30))
    provider = get_bearer_token_provider(ChainedTokenCredential(*creds), FOUNDRY_SCOPE)

    def token() -> str:
        try:
            return provider()
        except ClientAuthenticationError as e:
            raise AuthExpired(
                "Azure sign-in failed or expired. On this machine run `az login` "
                "(or put ANTHROPIC_FOUNDRY_API_KEY / a service principal in .env). Details: "
                + str(e).splitlines()[0][:300]) from e

    return token


def auth_mode() -> str:
    if os.environ.get("ANTHROPIC_FOUNDRY_API_KEY"):
        return "api-key"
    if os.environ.get("AZURE_CLIENT_ID") and os.environ.get("AZURE_CLIENT_SECRET"):
        return "service-principal"
    return "azure-cli"


def make_client(cfg) -> anthropic.Anthropic:
    llm = cfg.llm
    provider = (getattr(llm, "provider", "") or "auto").lower()
    resource = getattr(llm, "foundry_resource", "") or os.environ.get("ANTHROPIC_FOUNDRY_RESOURCE", "")
    base_url = os.environ.get("ANTHROPIC_FOUNDRY_BASE_URL", "")
    if provider == "auto":
        provider = "foundry" if (resource or base_url) else "anthropic"
    timeout = anthropic.Timeout(float(getattr(llm, "timeout_s", 45)), connect=8.0)
    retries = int(getattr(llm, "max_retries", 1))

    if provider == "anthropic":
        log.info("Claude via the first-party API")
        return anthropic.Anthropic(timeout=timeout, max_retries=retries)

    if provider != "foundry":
        raise ValueError(f"[llm] provider must be 'foundry', 'anthropic' or 'auto', not {provider!r}")
    if not (resource or base_url):
        raise RuntimeError("Set ANTHROPIC_FOUNDRY_RESOURCE in .env (or [llm] foundry_resource in config.toml)")
    where = dict(base_url=base_url) if base_url else dict(resource=resource)
    mode = auth_mode()
    log.info("Claude via Microsoft Foundry (%s, auth: %s)", resource or base_url, mode)
    if mode == "api-key":
        return anthropic.AnthropicFoundry(api_key=os.environ["ANTHROPIC_FOUNDRY_API_KEY"], timeout=timeout,
                                          max_retries=retries, **where)
    return anthropic.AnthropicFoundry(azure_ad_token_provider=_azure_token_provider(), timeout=timeout,
                                      max_retries=retries, **where)
