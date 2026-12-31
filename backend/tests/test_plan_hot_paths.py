import asyncio
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock, patch

import pytest

from agent.memory.conversation import ConversationMemory
from agent.subagents.intent_router import IntentDecision
from backend.app.cache.place_queries import PlaceQueryCache
from backend.app.cache.singleflight import SingleFlight
from backend.app.config.llm_gate import LLMGate
from backend.app.config.settings import Settings
from backend.app.models.assistant import ChatRequest
from backend.app.models.pet import Place, RestaurantDetails
from backend.app.models.plan import PlanRequest
from backend.app.routers import assistant
from backend.app.services.coverage import ParkingCoverage
from backend.app.services.outing_plan import plan_area, prepared_areas
from test_pet_data import place, service


def nearby_question():
    return ChatRequest(message='restaurants near me', language='en',
                       origin={'latitude': 22.3, 'longitude': 114.17}, session_id='nearby_test')


def test_nearby_cold_and_hot_skip_saturated_llm_lanes_and_record_turns(tmp_path):
    async def run():
        pets, cache, client = service(tmp_path)
        featured = NS(version=pets.data_revision(), nearest=Mock(return_value=[]))
        gate = LLMGate(1, 1, .01)
        container = NS(cache=cache, pets=pets, llm_gate=gate, featured=featured, nearby_flights=SingleFlight())
        question = nearby_question()
        request = NS(state=NS(rate_limited=False))
        try:
            async with gate.slot(), gate.slot(degraded=True):
                with patch.object(assistant, '_model_turn', new_callable=AsyncMock) as model:
                    first = await assistant._handle(question, request, container)
                    second = await assistant._handle(question, request, container)
                    model.assert_not_awaited()
            assert first == second and first.model == 'featured-cache'
            featured.nearest.assert_called_once()
            turns = await ConversationMemory(cache).load(question.session_id)
            assert [t['content'] for t in turns] == [question.message, first.answer] * 2
        finally:
            await container.nearby_flights.aclose()
            await pets.place_query_cache.aclose()
            await client.aclose()
            await cache.aclose()
    asyncio.run(run())


def test_nearby_failure_falls_back_once_with_history_and_constrained_queries_skip_it(tmp_path):
    async def run():
        pets, cache, client = service(tmp_path)
        settings = Settings(api_key='test', model='stub', base_url='https://example.invalid', cors_origins=[])
        container = NS(cache=cache, pets=pets, settings=settings)
        question = nearby_question()
        await ConversationMemory(cache).append(question.session_id, 'previous', 'reply')
        request = NS(state=NS(rate_limited=False))
        # Enter _chat without needing any API or network. A second nearby
        # attempt there would double the failing lookup before classification.
        async def fallback(payload, req, c, history, on_delta):
            return await assistant._chat(payload, c, history, on_delta)
        decision = IntentDecision(intent='out_of_scope', map_mode='none', confidence=.99)
        try:
            with patch.object(assistant, '_nearby_featured', side_effect=OSError()) as nearby, \
                 patch.object(assistant, '_model_turn', side_effect=fallback) as model, \
                 patch.object(assistant, 'classify_intent', return_value=decision) as classify:
                await assistant._handle(question, request, container)
                nearby.assert_awaited_once()
                assert classify.await_args.kwargs['history'][-1]['content'] == 'reply'
                question.message = 'Japanese restaurants near me'
                await assistant._handle(question, request, container)
                nearby.assert_awaited_once()
                assert model.await_count == classify.await_count == 2
        finally:
            await pets.place_query_cache.aclose()
            await client.aclose()
            await cache.aclose()
    asyncio.run(run())


def test_plan_area_pins_revision_and_only_loads_winning_area_details(tmp_path):
    async def run():
        pets, cache, client = service(tmp_path)
        coords = dict(latitude=22.3, longitude=114.17, district='中西區')
        for p in pets.snapshot.places:
            for key, value in coords.items():
                setattr(p, key, value)
        park, meal = pets.snapshot.places
        park.pet_policy = 'dogs_permitted'
        meal.restaurant_details = RestaurantDetails(google_place_id='test', rating=4.7,
                                                    reviews=[{'text': 'original'}])
        pets.snapshot.activities[0].place_id = park.id
        pets.snapshot.places.append(place('far', latitude=22.5, longitude=114.3,
                                          district='大埔區', pet_policy='dogs_permitted'))
        request = PlanRequest(date='2026-11-01', interests=['park', 'activity'])
        parking = [{'id': 'close', 'vacancy': 2, **coords},
                   {'id': 'far', 'vacancy': 6, 'latitude': 22.5, 'longitude': 114.3}]
        current = {'items': parking}
        container = NS(pets=pets, parking=NS(list=AsyncMock(return_value=current)),
                       coverage=ParkingCoverage(), plan_candidates=PlaceQueryCache(cache))
        try:
            all_areas = await prepared_areas(NS(), request, pets.places()['items'],
                                             pets.activities()['items'], parking)
            expected = max(all_areas, key=lambda area: area[0])
            assert len(all_areas) >= 2
            assert {item['purpose'] for item in expected[2]} == {'park', 'activity', 'meal'}
            projection = pets.plan_places()[1]
            with pytest.raises(TypeError):
                projection[1]['restaurant_details']['match_status'] = 'needs_review'
            touched = []
            original = Place.model_dump
            def dump(row, *args, **kwargs):
                touched.append(row.id)
                return original(row, *args, **kwargs)
            with patch.object(Place, 'model_dump', dump):
                first, _ = await plan_area(container, request)
                assert first == expected and sorted(touched) == sorted([park.id, meal.id])
                first[2][-1]['place']['restaurant_details']['reviews'][0]['text'] = 'changed'
                current['items'] = [{**p, 'vacancy': 0} for p in parking]
                touched.clear()
                second, _ = await plan_area(container, request)
                assert pets.plan_places()[1] is projection
                assert sorted(touched) == sorted([park.id, meal.id])
                assert second[2] == expected[2] and second[3][0]['vacancy'] == 0
                assert first[3][0]['vacancy'] == 2

            async def swap(**kwargs):
                pets.snapshot = pets.snapshot.model_copy(deep=True)
                pets.snapshot.places[1].name = 'Updated'
                return current

            container.parking.list = swap
            pinned, _ = await plan_area(container, request)
            assert pinned[2] == expected[2]
            container.parking.list = AsyncMock(return_value=current)
            updated, _ = await plan_area(container, request)
            assert updated[2][-1]['place']['name'] == 'Updated'
            assert pets.plan_places()[1] is not projection
        finally:
            await container.plan_candidates.aclose()
            await pets.place_query_cache.aclose()
            await client.aclose()
            await cache.aclose()
    asyncio.run(run())
