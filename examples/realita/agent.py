#
# SPDX-License-Identifier: BSD 2-Clause License
#

"""Put a Realita performance into a LiveKit room and speak fixed lines.

Environment: URUN_API_KEY, LIVEKIT_URL, LIVEKIT_TOKEN (a short-lived token for
one room that may publish; this program never needs the LiveKit API secret).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import signal
import sys
from pathlib import Path

from livekit import rtc

from urun_livekit import DEFAULT_BASE_URL
from urun_livekit.realita import DEFAULT_MODEL, RealitaError, RealitaPerformer


async def run(args: argparse.Namespace) -> None:
    url, token = os.environ.get("LIVEKIT_URL"), os.environ.get("LIVEKIT_TOKEN")
    if not (url and token and os.environ.get("URUN_API_KEY")):
        raise RealitaError("set URUN_API_KEY, LIVEKIT_URL and LIVEKIT_TOKEN")
    performer = RealitaPerformer(
        reference_image=args.reference_image,
        prompt=args.prompt,
        params=json.loads(args.params),
        model=args.model,
        base_url=args.base_url,
        queue_timeout=args.queue_timeout,
        playout_delay=args.playout_delay,
        node=args.node,
    )
    room = rtc.Room()
    await room.connect(url, token)
    try:
        await performer.start(room)
        for line in args.line:
            await performer.say(line)
        # Stay a moment after the last line, unless the performance ends first.
        try:
            await asyncio.wait_for(performer.wait_closed(), args.hold)
        except TimeoutError:
            pass
    finally:
        await performer.aclose()
        if args.trace:
            args.trace.write_text(json.dumps(performer.report(), indent=2) + "\n")
        await room.disconnect()


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--reference-image", required=True, help="file, https URL or data URL")
    p.add_argument("--prompt", required=True, help="who performs, and how")
    p.add_argument("--line", action="append", required=True, help="spoken line; repeatable")
    p.add_argument("--params", default="{}", help="extra session params as a JSON object")
    p.add_argument("--base-url", default=DEFAULT_BASE_URL, help="HTTP API root ending in /v1")
    p.add_argument("--model", default=DEFAULT_MODEL)
    p.add_argument("--queue-timeout", type=float, default=60.0)
    p.add_argument("--hold", type=float, default=2.0, help="seconds to stay after the last line")
    p.add_argument(
        "--playout-delay",
        type=float,
        default=0.5,
        help="seconds of media held back to keep both tracks in sync and to wait for "
        "retransmitted video",
    )
    p.add_argument("--node", default="node", help="Node.js 22+ executable for the media tap")
    p.add_argument("--trace", type=Path, help="write timings and counters to this JSON file")
    return p


async def _main(args: argparse.Namespace) -> int:
    task = asyncio.create_task(run(args))
    loop = asyncio.get_running_loop()
    for number in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(number, task.cancel)
    try:
        await task
    except asyncio.CancelledError:
        return 130
    except (RealitaError, rtc.ConnectError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    return 0


def main() -> None:
    args = parser().parse_args()
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    sys.exit(asyncio.run(_main(args)))


if __name__ == "__main__":
    main()
