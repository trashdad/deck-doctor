"""Print one new random bearer token for DECKDOCTOR_API_TOKENS, and nothing else.

    python -m app.v1_simmander.gen_token

Put it in the API's root-only secrets env file (comma-separate several tokens to
rotate without downtime); hand it to the consumer out of band. Never commit it.
"""

from __future__ import annotations

import secrets


def new_token() -> str:
    return secrets.token_urlsafe(32)


if __name__ == "__main__":
    print(new_token())
