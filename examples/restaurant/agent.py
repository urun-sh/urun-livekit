# SPDX-License-Identifier: BSD-2-Clause
"""Run with python -m urun_livekit.examples.restaurant console."""

import json
import os

from livekit.agents import Agent, AgentServer, AgentSession, JobContext, cli, function_tool

from urun_livekit import DEFAULT_BASE_URL, RealtimeModel

if __package__:
    from .cart import INSTRUCTIONS, Cart
else:
    from cart import INSTRUCTIONS, Cart

server = AgentServer()


def restaurant_agent() -> Agent:
    cart = Cart()

    @function_tool
    async def update_cart(
        veggie_burgers: int | None = None,
        chicken_sandwiches: int | None = None,
        large_fries: int | None = None,
        lemonades: int | None = None,
        name: str | None = None,
        pickup: str | None = None,
        special_requests: str | None = None,
    ) -> str:
        """Set absolute quantities, not increments. Omit unchanged fields. Zero removes an item.

        Args:
            name: Customer's pickup name.
            pickup: Pickup time as spoken.
            special_requests: All current requests, or an empty string to clear them.
        """
        result = cart.update(
            veggie_burgers=veggie_burgers,
            chicken_sandwiches=chicken_sandwiches,
            large_fries=large_fries,
            lemonades=lemonades,
            name=name,
            pickup=pickup,
            special_requests=special_requests,
        )
        return json.dumps(result)

    @function_tool
    async def get_cart() -> str:
        """Read the current pickup order and total in dollars without changing anything."""
        return json.dumps(cart.summary())

    return Agent(instructions=INSTRUCTIONS, tools=[update_cart, get_cart])


@server.rtc_session()
async def entrypoint(ctx: JobContext) -> None:
    await ctx.connect()
    model = RealtimeModel(base_url=os.environ.get("URUN_BASE_URL") or DEFAULT_BASE_URL)
    # the endpoint tells the agent's own echo from the caller's speech;
    # LiveKit's AEC warm-up would send it silence for the first 3 s of the
    # agent's first reply
    session = AgentSession(llm=model, aec_warmup_duration=None)
    await session.start(room=ctx.room, agent=restaurant_agent())


def main() -> None:
    cli.run_app(server)


if __name__ == "__main__":
    main()
