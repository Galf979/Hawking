"""The review lane must reach the stronger model through the real transport guard."""

import asyncio

import pytest

from galfdesk import ark_transport, decision_flow, model_route


@pytest.fixture
def sent(monkeypatch):
    bodies = []

    class Pool:  # a ready connection pool on the running loop, no network
        users = 1
        retired = False

        def __init__(self):
            self.ready = asyncio.get_running_loop().create_future()
            self.ready.set_result(object())

    async def exchange(client, key, body, seconds):
        bodies.append(body["model"])
        return {"choices": [{"message": {"content": "{}"}}]}

    monkeypatch.setattr(ark_transport, "_acquire", Pool)
    monkeypatch.setattr(ark_transport, "_exchange", exchange)
    return bodies


def post(model):
    return ark_transport.post_json(ark_transport.URL, "key", {"model": model, "messages": []}, 5)


@pytest.mark.asyncio
async def test_a_review_under_the_realtime_profile_reaches_the_stronger_model(sent):
    # Every review failed before sending since the stronger model was chosen for it: the
    # transport only allowed the task's own model.
    with model_route.use_profile("realtime"):
        mark = decision_flow.lane.set("review")
        try:
            await post(decision_flow.model())
        finally:
            decision_flow.lane.reset(mark)
    assert sent == [decision_flow.REVIEW]


@pytest.mark.asyncio
async def test_other_calls_still_may_not_switch_models(sent):
    with model_route.use_profile("realtime"):
        with pytest.raises(ValueError, match="不一致"):
            await post(decision_flow.REVIEW)  # outside the review lane
        await post(model_route.selected())
        assert sent == [model_route.selected()]


@pytest.mark.asyncio
async def test_a_comparison_profile_keeps_its_single_model_even_for_reviews(sent):
    with model_route.use_profile("turbo"):
        mark = decision_flow.lane.set("review")
        try:
            assert decision_flow.model() == model_route.selected()
            with pytest.raises(ValueError, match="不一致"):
                await post(decision_flow.REVIEW)
        finally:
            decision_flow.lane.reset(mark)
    assert sent == []
