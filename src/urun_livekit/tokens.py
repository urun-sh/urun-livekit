#
# SPDX-License-Identifier: BSD 2-Clause License
#

"""LiveKit room join tokens for local testing."""

import os
import warnings
from datetime import timedelta

from livekit import api

# Built-in key pair of a LiveKit server started with `livekit-server --dev`.
DEV_API_KEY = "devkey"
DEV_API_SECRET = "secret"


def room_token(
    room: str,
    identity: str,
    *,
    ttl: timedelta = timedelta(hours=24),
    api_key: str | None = None,
    api_secret: str | None = None,
    name: str | None = None,
) -> str:
    """Return a signed JWT that lets ``identity`` join ``room``.

    The key pair comes from the arguments, then ``LIVEKIT_API_KEY`` and
    ``LIVEKIT_API_SECRET``, then the dev server's built-in ``devkey`` and
    ``secret``. The token grants ``room_join`` for ``room`` only and expires
    after ``ttl``; ``name`` sets the participant's display name.
    """
    secret = api_secret or os.environ.get("LIVEKIT_API_SECRET") or DEV_API_SECRET
    token = (
        api.AccessToken(api_key or os.environ.get("LIVEKIT_API_KEY") or DEV_API_KEY, secret)
        .with_identity(identity)
        .with_grants(api.VideoGrants(room_join=True, room=room))
        .with_ttl(ttl)
    )
    if name is not None:
        token = token.with_name(name)
    with warnings.catch_warnings():
        if secret == DEV_API_SECRET:
            # The dev server's fixed secret is shorter than PyJWT recommends
            # for HS256; warning about it on every local token is noise.
            warnings.filterwarnings("ignore", message="The HMAC key is")
        return token.to_jwt()
