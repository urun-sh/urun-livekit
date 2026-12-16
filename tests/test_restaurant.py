# SPDX-License-Identifier: BSD-2-Clause
import json

import pytest
from examples.restaurant.agent import restaurant_agent


@pytest.mark.asyncio
async def test_pickup_order():
    update, read = restaurant_agent().tools
    first = await update(name="Sam", pickup="7:30", veggie_burgers=2, large_fries=1, lemonades=2)
    assert json.loads(first)["total_usd"] == 26
    swap = dict(veggie_burgers=1, chicken_sandwiches=1, special_requests="No onions")
    assert json.loads(await update(**swap))["total_usd"] == 28
    assert json.loads(await update(**swap))["total_usd"] == 28
    await update(pickup="8:00", lemonades=1)
    assert json.loads(await read()) == {
        "items": {"veggie_burgers": 1, "chicken_sandwiches": 1, "large_fries": 1, "lemonades": 1},
        "name": "Sam",
        "pickup": "8:00",
        "special_requests": "No onions",
        "total_usd": 25,
    }
    assert json.loads(await restaurant_agent().tools[1]())["items"] == {}


@pytest.mark.asyncio
async def test_reject_whole_invalid_edit_and_allow_removal():
    update, read = restaurant_agent().tools
    saved = await update(lemonades=3, special_requests="No ice")
    assert "error" in json.loads(await update(lemonades=0, large_fries=-1, name="Other"))
    assert await read() == saved
    empty = json.loads(await update(lemonades=0))
    assert empty["items"] == {} and empty["total_usd"] == 0 and not empty["special_requests"]
