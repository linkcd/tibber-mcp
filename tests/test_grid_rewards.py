import asyncio
import base64
import json
import os
import time
import unittest
from unittest.mock import AsyncMock, patch

import httpx
from graphql import parse

import grid_rewards
import server


class FakeSocket:
    def __init__(self, messages):
        self.messages = iter(messages)
        self.sent = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return None

    async def send(self, message):
        self.sent.append(json.loads(message))

    async def recv(self):
        return json.dumps(next(self.messages))


class GridRewardsTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        grid_rewards._token = None
        grid_rewards._token_expires_at = 0
        grid_rewards._token_lock = asyncio.Lock()
        self.env = patch.dict(os.environ, {
            "TIBBER_APP_EMAIL": "test@example.com",
            "TIBBER_APP_PASSWORD": "test-password",
        })
        self.env.start()

    def tearDown(self):
        grid_rewards._token = None
        grid_rewards._token_expires_at = 0
        self.env.stop()

    async def test_login_and_cached_token_used_for_concurrent_queries(self):
        payload = base64.urlsafe_b64encode(
            json.dumps({"exp": time.time() + 3600}).encode()
        ).decode().rstrip("=")
        token = f"header.{payload}.signature"
        requests = []

        def handler(request):
            requests.append(request)
            if request.url == grid_rewards.AUTH_URL:
                self.assertEqual(json.loads(request.content), {
                    "email": "test@example.com",
                    "password": "test-password",
                })
                return httpx.Response(200, json={"token": token})
            self.assertEqual(request.headers["Authorization"], f"Bearer {token}")
            return httpx.Response(200, json={"data": {"me": {"homes": []}}})

        client = httpx.AsyncClient
        with patch.object(grid_rewards.httpx, "AsyncClient",
                          side_effect=lambda **kw: client(transport=httpx.MockTransport(handler), **kw)):
            self.assertEqual(await asyncio.gather(grid_rewards.list_homes(), grid_rewards.list_homes()),
                             [{"me": {"homes": []}}, {"me": {"homes": []}}])
        self.assertEqual(sum(r.url == grid_rewards.AUTH_URL for r in requests), 1)

    async def test_subscription_handles_ping_and_returns_snapshot(self):
        socket = FakeSocket([
            {"type": "ping", "payload": {"test": 1}},
            {"type": "connection_ack"},
            {"id": "1", "type": "next", "payload": {"data": {"gridRewardStatus": {"homeId": "home"}}}},
        ])
        with patch.object(grid_rewards, "_app_token", AsyncMock(return_value="token")):
            with patch.object(grid_rewards.websockets, "connect", return_value=socket) as connect:
                result = await grid_rewards.grid_reward_status("home")
        self.assertEqual(result["gridRewardStatus"]["homeId"], "home")
        self.assertEqual(socket.sent[1], {"type": "pong", "payload": {"test": 1}})
        self.assertEqual(socket.sent[2]["payload"]["variables"], {"homeId": "home"})
        self.assertEqual(socket.sent[3], {"id": "1", "type": "complete"})
        self.assertEqual(connect.call_args.kwargs["additional_headers"]["Authorization"], "Bearer token")

    async def test_subscription_graphql_errors_are_not_hidden(self):
        socket = FakeSocket([
            {"type": "connection_ack"},
            {"id": "1", "type": "next", "payload": {"errors": [{"message": "denied"}], "data": {}}},
        ])
        with patch.object(grid_rewards, "_app_token", AsyncMock(return_value="token")):
            with patch.object(grid_rewards.websockets, "connect", return_value=socket):
                with self.assertRaisesRegex(RuntimeError, "denied"):
                    await grid_rewards.vehicle_state("vehicle")

    async def test_mutations_choose_vehicle_key_and_do_not_retry_errors(self):
        mutation = AsyncMock(return_value={"me": {"setVehicleSettings": {"__typename": "Success"}}})
        with patch.object(grid_rewards, "vehicle_state", AsyncMock(return_value={"vehicleState": {"isAlive": False}})):
            with patch.object(grid_rewards, "_query", mutation):
                await grid_rewards.set_departure_time("home", "car", "Monday", "07:30")
                self.assertEqual(mutation.call_args.args[1]["settings"], [
                    {"key": "offline.vehicle.departureTimes.monday", "value": "07:30"}
                ])
                await grid_rewards.set_smart_charging("home", "car", True)
                self.assertEqual(mutation.call_args.args[1]["settings"], [
                    {"key": "offline.vehicle.smartCharging.isEnabled", "value": True}
                ])
                await grid_rewards.set_offline_battery_level("home", "car", 25)
                self.assertEqual(mutation.call_args.args[1]["settings"], [
                    {"key": "offline.vehicle.batteryLevel", "value": "25"}
                ])
        mutation = AsyncMock(side_effect=RuntimeError("mutation failed"))
        with patch.object(grid_rewards, "vehicle_state", AsyncMock(return_value={"vehicleState": {"isAlive": True}})):
            with patch.object(grid_rewards, "_query", mutation):
                with self.assertRaisesRegex(RuntimeError, "mutation failed"):
                    await grid_rewards.set_smart_charging("home", "car", False)
                self.assertEqual(mutation.call_count, 1)
                self.assertEqual(mutation.call_args.args[1]["settings"][0]["key"],
                                 "online.vehicle.smartCharging.isEnabled")

    async def test_online_or_unknown_vehicle_cannot_set_manual_battery_level(self):
        for state in ({"isAlive": True}, {"isAlive": None}, {}):
            with self.subTest(state=state):
                with patch.object(grid_rewards, "vehicle_state", AsyncMock(return_value={"vehicleState": state})):
                    with patch.object(grid_rewards, "_query", AsyncMock()) as mutation:
                        with self.assertRaises((ValueError, RuntimeError)):
                            await grid_rewards.set_offline_battery_level("home", "car", 50)
                        mutation.assert_not_awaited()

    async def test_invalid_time_or_level_does_not_call_api(self):
        with patch.object(grid_rewards, "vehicle_state", AsyncMock()) as vehicle:
            for day, departure in [("monday", "24:00"), ("notaday", "07:00")]:
                with self.assertRaises(ValueError):
                    await grid_rewards.set_departure_time("home", "car", day, departure)
            with self.assertRaises(ValueError):
                await grid_rewards.set_offline_battery_level("home", "car", 101)
            vehicle.assert_not_awaited()

    async def test_graphql_errors_and_missing_mutation_confirmation_are_errors(self):
        with self.assertRaisesRegex(RuntimeError, "denied"):
            grid_rewards._graphql_data({"data": {"me": {}}, "errors": [{"message": "denied"}]})
        with patch.object(grid_rewards, "_query", AsyncMock(return_value={"me": {}})):
            with self.assertRaisesRegex(RuntimeError, "did not confirm"):
                await grid_rewards._set_vehicle_setting("home", "car", "key", True)

    async def test_battery_query_returns_all_fields_and_uses_utc_ranges(self):
        result = {"me": {"home": {"battery": {}, "batteryTimeline": {}}}}
        with patch.object(grid_rewards, "_query", AsyncMock(return_value=result)) as query:
            self.assertEqual(await grid_rewards.battery_details("home", "battery"), result)
        variables = query.call_args.args[1]
        self.assertEqual(variables["homeId"], "home")
        self.assertEqual(variables["deviceId"], "battery")
        self.assertEqual(variables["resolution"], "QUARTER_HOURLY")
        self.assertTrue(variables["timelineFrom"].endswith("Z"))

    async def test_graphql_documents_parse_and_tools_are_registered(self):
        for document in (
            grid_rewards.GRID_REWARDS_SUBSCRIPTION,
            grid_rewards.VEHICLE_SUBSCRIPTION,
            grid_rewards.BATTERY_QUERY,
            grid_rewards.SET_VEHICLE_SETTING,
        ):
            parse(document)
        tools = {tool.name for tool in await server.mcp.list_tools()}
        self.assertTrue({
            "list_app_homes", "get_grid_reward_status",
            "get_grid_reward_vehicle_state", "get_grid_reward_battery_details",
            "set_grid_reward_smart_charging", "set_grid_reward_departure_time",
            "set_grid_reward_offline_battery_level",
        } <= tools)


if __name__ == "__main__":
    unittest.main()
