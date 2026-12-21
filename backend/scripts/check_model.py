"""Diagnostic: python -m backend.scripts.check_model

Checks the configured provider key and model name without printing credentials.
Exits non-zero when the key is rejected or the configured model is absent from the listing.
"""

from __future__ import annotations

import asyncio
import sys


async def _main() -> int:
    from agents.shared.orchestration.llm_adapter import run_model_check

    result = await run_model_check()
    provider = result["provider"]
    key_shape = result["key_shape"]
    key_accepted = result["key_accepted"]
    rejection_reason = result["key_rejection_reason"]
    model = result["model"]
    http_status = result["http_status"]
    model_in_listing = result["model_in_listing"]
    alternatives: list[str] = result["alternatives"]

    print(f"Provider  : {provider}")
    print(f"Key shape : {key_shape}")

    if key_accepted:
        print("Key       : accepted")
    else:
        print(f"Key       : REJECTED — {rejection_reason}")
        return 1

    if http_status is not None and http_status != "not_supported":
        print(f"Listing   : HTTP {http_status}")

    if model_in_listing is True:
        print(f"Model     : '{model}' present in listing")
        return 0
    elif model_in_listing is False:
        print(f"Model     : '{model}' ABSENT from listing")
        if alternatives:
            print(f"Try one of : {', '.join(alternatives[:5])}")
        return 1
    else:
        print(f"Model     : '{model}' (listing unavailable)")
        return 0


def main() -> None:
    sys.exit(asyncio.run(_main()))


if __name__ == "__main__":
    main()
