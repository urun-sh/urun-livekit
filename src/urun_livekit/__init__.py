#
# SPDX-License-Identifier: BSD 2-Clause License
#

"""uRun services for LiveKit Agents."""

from .realtime import RealtimeModel
from .stt import DEFAULT_BASE_URL, DEFAULT_MODEL, SAMPLE_RATE, STT
from .tokens import room_token

# Kept in sync with pyproject.toml's project.version; the release workflow
# asserts the release tag matches both.
__version__ = "0.1.2"

__all__ = [
    "DEFAULT_BASE_URL",
    "DEFAULT_MODEL",
    "SAMPLE_RATE",
    "STT",
    "RealtimeModel",
    "room_token",
]
