"""Client for Tibber's unofficial app API."""

import asyncio
import base64
import binascii
import json
import os
import re
import time
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx
import websockets

AUTH_URL = "https://app.tibber.com/v1/login.credentials"
GRAPHQL_URL = "https://app.tibber.com/v4/gql"
WEBSOCKET_URL = "wss://app.tibber.com/v4/gql/ws"

_token: str | None = None
_token_expires_at = 0.0
_token_lock = asyncio.Lock()

GRID_REWARDS_SUBSCRIPTION = """
subscription gridRewardsSubscription($homeId: String!) {
  gridRewardStatus(homeId: $homeId) {
    homeId
    state {
      __typename
      ... on GridRewardAvailable { kind }
      ... on GridRewardUnavailable { reasons }
      ... on GridRewardDelivering { reason }
    }
    rewardCurrency rewardCurrentMonth rewardAllTime
    flexDevices {
      __typename
      ... on GridRewardVehicle {
        kind vehicleId shortName make imgUrl isPluggedIn isSmartChargingEnabled
        state {
          __typename
          ... on GridRewardAvailable { kind }
          ... on GridRewardUnavailable { reasons }
          ... on GridRewardDelivering { reason }
        }
      }
      ... on GridRewardBattery {
        kind batteryId shortName make imgUrl isSmartModeEnabled
        state {
          __typename
          ... on GridRewardAvailable { kind }
          ... on GridRewardUnavailable { reasons }
          ... on GridRewardDelivering { reason }
        }
      }
    }
  }
}
"""

VEHICLE_SUBSCRIPTION = """
subscription vehicleStateSubscription($vehicleId: String!) {
  vehicleState(vehicleId: $vehicleId) {
    id name isAlive chargingStatus smartChargingStatus hasConsumption
    battery { __typename level }
    userSettings { __typename key value isReadOnly }
  }
}
"""

BATTERY_QUERY = """
query GetBatteryDetails(
  $homeId: String!, $deviceId: String!, $activityFrom: DateTime!,
  $activityTo: DateTime!, $timelineFrom: DateTime!, $timelineTo: DateTime!,
  $resolution: BatteryTimelineResolution!
) {
  me {
    home(id: $homeId) {
      battery(id: $deviceId) {
        aggregatedHistory { periods { key batteryValueItems { value unit kind } } }
      }
      batteryActivityHistory(id: $deviceId, from: $activityFrom, to: $activityTo) {
        items { from to reason { __typename } secondaryReason { __typename } }
      }
      batteryTimeline(id: $deviceId, from: $timelineFrom, to: $timelineTo, resolution: $resolution) {
        energyFlow { items { kind time charged discharged } }
        stateOfCharge { items { kind time stateOfCharge } }
      }
    }
  }
}
"""

SET_VEHICLE_SETTING = """
mutation SetVehicleSettings($vehicleId: String!, $homeId: String!, $settings: [SettingsItemInput!]) {
  me {
    setVehicleSettings(id: $vehicleId, homeId: $homeId, settings: $settings) {
      __typename
    }
  }
}
"""


def _expiry(token: str) -> float:
    try:
        payload = token.split(".")[1]
        decoded = base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4))
        value = json.loads(decoded)["exp"]
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return 0
        return float(value)
    except (IndexError, KeyError, ValueError, TypeError, binascii.Error):
        return 0


async def _app_token() -> str:
    global _token, _token_expires_at
    async with _token_lock:
        if _token and _token_expires_at > time.time() + 30:
            return _token

        email = os.environ.get("TIBBER_APP_EMAIL")
        password = os.environ.get("TIBBER_APP_PASSWORD")
        if not email or not password:
            raise ValueError("Set TIBBER_APP_EMAIL and TIBBER_APP_PASSWORD")
        async with httpx.AsyncClient(timeout=15.0) as client:
            response = await client.post(AUTH_URL, json={"email": email, "password": password})
        if not response.is_success:
            raise RuntimeError(f"Tibber app login failed (HTTP {response.status_code})")
        data = response.json()
        token = data.get("token") if isinstance(data, dict) else None
        if not isinstance(token, str) or not token:
            raise RuntimeError("Tibber app login returned no token")
        _token = token
        _token_expires_at = _expiry(token)
        return token


def _graphql_data(payload: Any) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise RuntimeError("Tibber app API returned an invalid GraphQL response")
    if payload.get("errors"):
        raise RuntimeError(f"Tibber app GraphQL error: {payload['errors']}")
    data = payload.get("data")
    if not isinstance(data, dict):
        raise RuntimeError("Tibber app API returned no GraphQL data")
    return data


async def _query(query: str, variables: dict[str, Any] | None = None) -> dict[str, Any]:
    token = await _app_token()
    async with httpx.AsyncClient(timeout=30.0) as client:
        response = await client.post(
            GRAPHQL_URL,
            headers={"Authorization": f"Bearer {token}"},
            json={"query": query, "variables": variables or {}},
        )
    if not response.is_success:
        raise RuntimeError(f"Tibber app API returned HTTP {response.status_code}")
    return _graphql_data(response.json())


async def _snapshot(query: str, variable_name: str, target_id: str) -> dict[str, Any]:
    token = await _app_token()
    async with asyncio.timeout(20):
        async with websockets.connect(
            WEBSOCKET_URL,
            additional_headers={"Authorization": f"Bearer {token}"},
            subprotocols=["graphql-transport-ws"],
            open_timeout=10,
        ) as websocket:
            await websocket.send(json.dumps({"type": "connection_init"}))
            subscribed = False
            while True:
                message = json.loads(await websocket.recv())
                message_type = message.get("type")
                if message_type == "ping":
                    reply: dict[str, Any] = {"type": "pong"}
                    if "payload" in message:
                        reply["payload"] = message["payload"]
                    await websocket.send(json.dumps(reply))
                elif message_type == "connection_ack" and not subscribed:
                    await websocket.send(json.dumps({
                        "id": "1",
                        "type": "subscribe",
                        "payload": {
                            "query": query,
                            "variables": {variable_name: target_id},
                        },
                    }))
                    subscribed = True
                elif message_type == "next" and message.get("id") == "1":
                    result = _graphql_data(message.get("payload"))
                    await websocket.send(json.dumps({"id": "1", "type": "complete"}))
                    return result
                elif message_type == "error":
                    raise RuntimeError(f"Tibber app subscription error: {message.get('payload')}")
                elif message_type == "complete" and message.get("id") == "1":
                    raise RuntimeError("Tibber app subscription ended without data")


async def list_homes() -> dict[str, Any]:
    return await _query("query { me { homes { id title } } }")


async def grid_reward_status(home_id: str) -> dict[str, Any]:
    return await _snapshot(GRID_REWARDS_SUBSCRIPTION, "homeId", home_id)


async def vehicle_state(vehicle_id: str) -> dict[str, Any]:
    return await _snapshot(VEHICLE_SUBSCRIPTION, "vehicleId", vehicle_id)


async def battery_details(home_id: str, battery_id: str) -> dict[str, Any]:
    now = datetime.now(timezone.utc)
    def timestamp(value: datetime) -> str:
        return value.strftime("%Y-%m-%dT%H:%M:%SZ")

    end = (now + timedelta(days=1)).replace(hour=23, minute=59, second=59)
    return await _query(BATTERY_QUERY, {
        "homeId": home_id,
        "deviceId": battery_id,
        "activityFrom": timestamp(now - timedelta(hours=6)),
        "activityTo": timestamp(now + timedelta(hours=1)),
        "timelineFrom": timestamp(now),
        "timelineTo": timestamp(end),
        "resolution": "QUARTER_HOURLY",
    })


async def _vehicle_is_online(vehicle_id: str) -> bool:
    result = await vehicle_state(vehicle_id)
    vehicle = result.get("vehicleState")
    if not isinstance(vehicle, dict) or not isinstance(vehicle.get("isAlive"), bool):
        raise RuntimeError("Vehicle online/offline state is unavailable; setting was not changed")
    return vehicle["isAlive"]


async def _set_vehicle_setting(
    home_id: str, vehicle_id: str, key: str, value: str | bool | None
) -> dict[str, Any]:
    result = await _query(SET_VEHICLE_SETTING, {
        "homeId": home_id,
        "vehicleId": vehicle_id,
        "settings": [{"key": key, "value": value}],
    })
    me = result.get("me")
    if not isinstance(me, dict) or not isinstance(me.get("setVehicleSettings"), dict):
        raise RuntimeError("Tibber did not confirm the vehicle setting change")
    return result


async def set_smart_charging(home_id: str, vehicle_id: str, enabled: bool) -> dict[str, Any]:
    online = await _vehicle_is_online(vehicle_id)
    prefix = "online" if online else "offline"
    return await _set_vehicle_setting(
        home_id, vehicle_id, f"{prefix}.vehicle.smartCharging.isEnabled", enabled
    )


async def set_departure_time(
    home_id: str, vehicle_id: str, day: str, departure_time: str | None
) -> dict[str, Any]:
    day = day.lower()
    if day not in {"monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"}:
        raise ValueError("day must be an English weekday")
    if departure_time is not None and not re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", departure_time):
        raise ValueError("departure_time must be HH:MM or null to clear it")
    online = await _vehicle_is_online(vehicle_id)
    prefix = "online.vehicle.smartCharging" if online else "offline.vehicle"
    return await _set_vehicle_setting(
        home_id, vehicle_id, f"{prefix}.departureTimes.{day}", departure_time
    )


async def set_offline_battery_level(
    home_id: str, vehicle_id: str, level: int
) -> dict[str, Any]:
    if isinstance(level, bool) or not isinstance(level, int) or not 0 <= level <= 100:
        raise ValueError("level must be an integer between 0 and 100")
    if await _vehicle_is_online(vehicle_id):
        raise ValueError("Manual battery level can only be set for an offline vehicle")
    return await _set_vehicle_setting(
        home_id, vehicle_id, "offline.vehicle.batteryLevel", str(level)
    )
