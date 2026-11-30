import asyncio
import json
import logging
import math
import os
import random
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any
from urllib.parse import parse_qs, quote, urlsplit

import httpx
import tibber
from mcp.server.fastmcp import FastMCP

import grid_rewards

tibber_api_token = os.environ.get('TIBBER_API_TOKEN') 
DATA_API_BASE_URL = "https://data-api.tibber.com/v1"
DATA_API_TOKEN_URL = "https://thewall.tibber.com/connect/token"
DATA_API_USER_AGENT = "tibber-mcp/0.1.0"
DATA_API_TOKEN_REFRESH_MARGIN_SECONDS = 60
_data_api_token_state: dict[str, Any] | None = None
_data_api_token_lock = asyncio.Lock()

# Initialize logging
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# Initialize FastMCP server
mcp = FastMCP("tibber-mcp")


@mcp.tool()
async def list_app_homes() -> str:
    """List Tibber app homes and their IDs for Grid Rewards tools."""
    return _json_result(await grid_rewards.list_homes())


@mcp.tool()
async def get_grid_reward_status(home_id: str) -> str:
    """Get a live Grid Rewards snapshot, rewards and flex-device IDs for a home."""
    return _json_result(await grid_rewards.grid_reward_status(home_id))


@mcp.tool()
async def get_grid_reward_vehicle_state(vehicle_id: str) -> str:
    """Get a live vehicle state snapshot including charging and user settings."""
    return _json_result(await grid_rewards.vehicle_state(vehicle_id))


@mcp.tool()
async def get_grid_reward_battery_details(home_id: str, battery_id: str) -> str:
    """Get battery savings, recent activity and quarter-hourly planned timeline."""
    return _json_result(await grid_rewards.battery_details(home_id, battery_id))


@mcp.tool()
async def set_grid_reward_smart_charging(
    home_id: str, vehicle_id: str, enabled: bool
) -> str:
    """Change smart charging on a vehicle; this modifies the Tibber account."""
    return _json_result(await grid_rewards.set_smart_charging(home_id, vehicle_id, enabled))


@mcp.tool()
async def set_grid_reward_departure_time(
    home_id: str, vehicle_id: str, day: str, departure_time: str | None
) -> str:
    """Change a vehicle's weekday departure time (HH:MM); null clears it."""
    return _json_result(
        await grid_rewards.set_departure_time(home_id, vehicle_id, day, departure_time)
    )


@mcp.tool()
async def set_grid_reward_offline_battery_level(
    home_id: str, vehicle_id: str, level: int
) -> str:
    """Change the assumed battery percentage for a confirmed offline vehicle."""
    return _json_result(
        await grid_rewards.set_offline_battery_level(home_id, vehicle_id, level)
    )


def _data_api_token_path() -> Path:
    configured_path = os.environ.get("TIBBER_DATA_API_TOKEN_FILE")
    if configured_path:
        return Path(configured_path).expanduser()
    return Path.home() / ".config" / "tibber-mcp" / "data-api-tokens.json"


def _load_data_api_token_state() -> dict[str, Any]:
    global _data_api_token_state
    if _data_api_token_state is not None:
        return _data_api_token_state

    token_path = _data_api_token_path()
    if token_path.is_symlink():
        raise RuntimeError("The Tibber Data API token file must not be a symlink")
    try:
        os.chmod(token_path, 0o600)
        stored_state = json.loads(token_path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        _data_api_token_state = {
            "access_token": os.environ.get("TIBBER_DATA_API_ACCESS_TOKEN"),
            "refresh_token": os.environ.get("TIBBER_DATA_API_REFRESH_TOKEN"),
            "expires_at": None,
        }
        return _data_api_token_state
    except (OSError, json.JSONDecodeError) as error:
        raise RuntimeError("Unable to read the Tibber Data API token file") from error

    if not isinstance(stored_state, dict):
        raise RuntimeError("The Tibber Data API token file has an invalid format")

    access_token = stored_state.get("access_token")
    refresh_token = stored_state.get("refresh_token")
    expires_at = stored_state.get("expires_at")
    if access_token is not None and not isinstance(access_token, str):
        raise RuntimeError("The Tibber Data API token file has an invalid format")
    if refresh_token is not None and not isinstance(refresh_token, str):
        raise RuntimeError("The Tibber Data API token file has an invalid format")
    if expires_at is not None and not isinstance(expires_at, (int, float)):
        raise RuntimeError("The Tibber Data API token file has an invalid format")

    _data_api_token_state = {
        "access_token": access_token or os.environ.get("TIBBER_DATA_API_ACCESS_TOKEN"),
        "refresh_token": refresh_token or os.environ.get("TIBBER_DATA_API_REFRESH_TOKEN"),
        "expires_at": expires_at,
    }
    return _data_api_token_state


def _save_data_api_token_state(state: dict[str, Any]) -> None:
    token_path = _data_api_token_path()
    if token_path.is_symlink():
        raise RuntimeError("The Tibber Data API token file must not be a symlink")

    temporary_path: Path | None = None
    try:
        token_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        default_directory = Path.home() / ".config" / "tibber-mcp"
        if token_path.parent == default_directory:
            os.chmod(token_path.parent, 0o700)

        with NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=token_path.parent,
            prefix=".data-api-tokens-",
            delete=False,
        ) as token_file:
            temporary_path = Path(token_file.name)
            os.chmod(temporary_path, 0o600)
            json.dump(state, token_file)
            token_file.flush()
            os.fsync(token_file.fileno())

        os.replace(temporary_path, token_path)
        temporary_path = None
        os.chmod(token_path, 0o600)
    except OSError as error:
        raise RuntimeError(
            "Unable to securely save rotated Tibber Data API tokens"
        ) from error
    finally:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)


async def _refresh_data_api_access_token(
    state: dict[str, Any],
) -> str:
    global _data_api_token_state

    refresh_token = state.get("refresh_token")
    client_id = os.environ.get("TIBBER_DATA_API_CLIENT_ID")
    client_secret = os.environ.get("TIBBER_DATA_API_CLIENT_SECRET")
    if not refresh_token:
        raise RuntimeError(
            "The Tibber Data API access token expired; configure "
            "TIBBER_DATA_API_REFRESH_TOKEN to enable automatic renewal"
        )
    if not client_id:
        raise ValueError(
            "Set TIBBER_DATA_API_CLIENT_ID to enable automatic token renewal"
        )

    form_data = {
        "grant_type": "refresh_token",
        "refresh_token": refresh_token,
        "client_id": client_id,
    }
    if client_secret:
        form_data["client_secret"] = client_secret

    async with httpx.AsyncClient(timeout=15.0) as client:
        response = await client.post(
            DATA_API_TOKEN_URL,
            data=form_data,
            headers={"User-Agent": DATA_API_USER_AGENT},
        )

    if not response.is_success:
        detail = response.text.strip() or response.reason_phrase
        raise RuntimeError(
            f"Tibber OAuth2 token refresh failed (HTTP {response.status_code}): "
            f"{detail}"
        )

    try:
        token_response = response.json()
        access_token = token_response["access_token"]
        expires_in = float(token_response["expires_in"])
        rotated_refresh_token = token_response.get("refresh_token", refresh_token)
    except (KeyError, TypeError, ValueError) as error:
        raise RuntimeError("Tibber OAuth2 returned an invalid token response") from error

    if (
        not isinstance(access_token, str)
        or not access_token
        or not isinstance(rotated_refresh_token, str)
        or not rotated_refresh_token
        or not math.isfinite(expires_in)
        or expires_in <= 0
    ):
        raise RuntimeError("Tibber OAuth2 returned an invalid token response")

    new_state = {
        "access_token": access_token,
        "refresh_token": rotated_refresh_token,
        "expires_at": time.time() + expires_in,
    }
    _save_data_api_token_state(new_state)
    _data_api_token_state = new_state
    return access_token


async def _get_data_api_access_token(
    force_refresh: bool = False,
    rejected_token: str | None = None,
) -> str:
    async with _data_api_token_lock:
        state = _load_data_api_token_state()
        access_token = state.get("access_token")

        if rejected_token and access_token and access_token != rejected_token:
            return access_token

        refresh_token = state.get("refresh_token")
        expires_at = state.get("expires_at")
        should_refresh = force_refresh or (
            refresh_token
            and (
                not access_token
                or expires_at is None
                or expires_at <= time.time() + DATA_API_TOKEN_REFRESH_MARGIN_SECONDS
            )
        )
        if should_refresh:
            return await _refresh_data_api_access_token(state)
        if access_token:
            return access_token
        raise ValueError(
            "Set TIBBER_DATA_API_ACCESS_TOKEN, or configure the Data API refresh "
            "token and client ID for automatic authentication"
        )


def _data_api_headers(access_token: str) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {access_token}",
        "User-Agent": DATA_API_USER_AGENT,
    }


async def _data_api_get(
    path: str,
    params: dict[str, str] | None = None,
) -> dict[str, Any]:
    async with httpx.AsyncClient(timeout=30.0) as client:
        transient_attempts = 0
        refreshed_after_unauthorized = False
        access_token = await _get_data_api_access_token()
        while True:
            response = await client.get(
                f"{DATA_API_BASE_URL}{path}",
                headers=_data_api_headers(access_token),
                params=params,
            )
            if response.is_success:
                return response.json()

            if response.status_code == 401 and not refreshed_after_unauthorized:
                access_token = await _get_data_api_access_token(
                    force_refresh=True,
                    rejected_token=access_token,
                )
                refreshed_after_unauthorized = True
                continue

            if response.status_code in {429, 500, 502, 503} and transient_attempts < 4:
                await asyncio.sleep(_retry_delay(response, transient_attempts))
                transient_attempts += 1
                continue

            detail = response.text.strip() or response.reason_phrase
            raise RuntimeError(
                f"Tibber Data API returned HTTP {response.status_code}: {detail}"
            )

def _json_result(result: dict[str, Any]) -> str:
    return json.dumps(result, indent=2, ensure_ascii=False)


def _retry_delay(response: httpx.Response, attempt: int) -> float:
    retry_after = response.headers.get("Retry-After")
    if retry_after:
        try:
            delay = float(retry_after)
        except ValueError:
            try:
                retry_at = parsedate_to_datetime(retry_after)
                if retry_at.tzinfo is None:
                    retry_at = retry_at.replace(tzinfo=timezone.utc)
                delay = (retry_at - datetime.now(timezone.utc)).total_seconds()
            except (TypeError, ValueError, OverflowError):
                delay = random.uniform(0, min(30, 2**attempt))
        return max(0.0, delay) + random.uniform(0, 0.25)
    return random.uniform(0, min(30, 2**attempt))


def _pagination_params(
    cursor: str | None,
    since: str | None,
    until: str | None,
) -> dict[str, str]:
    if cursor and (since or until):
        raise ValueError("Use cursor or since/until, not both")
    if since and until:
        raise ValueError("Use either since or until, not both")

    params: dict[str, str] = {}
    if cursor:
        if "://" in cursor or cursor.startswith("/"):
            cursor_url = urlsplit(cursor)
            if (
                (cursor_url.scheme, cursor_url.netloc)
                not in {("", ""), ("https", "data-api.tibber.com")}
                or not cursor_url.path.startswith("/v1/homes/")
            ):
                raise ValueError("cursor URL must be a Tibber Data API page link")
            cursor_values = parse_qs(cursor_url.query).get("cursor")
            if not cursor_values:
                raise ValueError("cursor URL does not contain a cursor parameter")
            params["cursor"] = cursor_values[0]
        else:
            params["cursor"] = cursor
    elif since:
        params["since"] = since
    elif until:
        params["until"] = until
    return params


@mcp.tool()
async def list_data_api_homes() -> str:
    """List homes available through Tibber's OAuth2 Data API."""
    return _json_result(await _data_api_get("/homes"))


@mcp.tool()
async def list_data_api_devices(home_id: str) -> str:
    """List devices in a home, including their IDs and supported history resolutions."""
    path = f"/homes/{quote(home_id, safe='')}/devices"
    return _json_result(await _data_api_get(path))


@mcp.tool()
async def get_data_api_device(home_id: str, device_id: str) -> str:
    """Get a device's status, attributes, capabilities, and history support."""
    path = (
        f"/homes/{quote(home_id, safe='')}/devices/"
        f"{quote(device_id, safe='')}"
    )
    return _json_result(await _data_api_get(path))


@mcp.tool()
async def get_data_api_device_history(
    home_id: str,
    device_id: str,
    resolution: str,
    since: str | None = None,
    until: str | None = None,
    cursor: str | None = None,
) -> str:
    """Get one page of device history; pass a returned next/prev URL as cursor."""
    if resolution not in {"quarterHour", "hour", "day", "month"}:
        raise ValueError("resolution must be quarterHour, hour, day, or month")

    params = _pagination_params(cursor, since, until)
    params["resolution"] = resolution
    path = (
        f"/homes/{quote(home_id, safe='')}/devices/"
        f"{quote(device_id, safe='')}/history"
    )
    return _json_result(await _data_api_get(path, params))


@mcp.tool()
async def get_data_api_energy_prices(
    home_id: str,
    since: str | None = None,
    until: str | None = None,
    cursor: str | None = None,
) -> str:
    """Get one page of 15-minute prices; pass a returned next/prev URL as cursor."""
    params = _pagination_params(cursor, since, until)
    path = f"/homes/{quote(home_id, safe='')}/prices"
    return _json_result(await _data_api_get(path, params or None))


@mcp.tool()
async def list_data_api_live_event_devices(home_id: str) -> str:
    """List the meters currently available for live measurement streaming."""
    path = f"/homes/{quote(home_id, safe='')}/live-events/devices"
    return _json_result(await _data_api_get(path))


@mcp.tool()
async def get_data_api_live_measurements(
    home_id: str,
    device_ids: list[str],
    duration_seconds: int = 30,
) -> str:
    """Capture live meter events for 1-300 seconds (one stream per home at a time)."""
    if not 1 <= len(device_ids) <= 5:
        raise ValueError("Provide between 1 and 5 device IDs")
    if not 1 <= duration_seconds <= 300:
        raise ValueError("duration_seconds must be between 1 and 300")

    access_token = await _get_data_api_access_token()
    headers = _data_api_headers(access_token)
    headers["Accept"] = "text/event-stream"
    params = [("deviceId", device_id) for device_id in device_ids]
    path = f"{DATA_API_BASE_URL}/homes/{quote(home_id, safe='')}/live-events"
    events: list[dict[str, Any]] = []

    timeout = httpx.Timeout(connect=10.0, read=None, write=10.0, pool=10.0)
    async with httpx.AsyncClient(timeout=timeout) as client:
        transient_attempts = 0
        refreshed_after_unauthorized = False
        while True:
            async with client.stream(
                "GET", path, headers=headers, params=params
            ) as response:
                if response.status_code == 401 and not refreshed_after_unauthorized:
                    access_token = await _get_data_api_access_token(
                        force_refresh=True,
                        rejected_token=access_token,
                    )
                    headers = _data_api_headers(access_token)
                    headers["Accept"] = "text/event-stream"
                    refreshed_after_unauthorized = True
                    continue

                if not response.is_success:
                    body = (await response.aread()).decode(
                        errors="replace"
                    ).strip()
                    if (
                        response.status_code in {429, 500, 502, 503}
                        and transient_attempts < 4
                    ):
                        await asyncio.sleep(
                            _retry_delay(response, transient_attempts)
                        )
                        transient_attempts += 1
                        continue
                    detail = body or response.reason_phrase
                    raise RuntimeError(
                        "Tibber Data API live stream returned "
                        f"HTTP {response.status_code}: {detail}"
                    )

                event_type = "message"
                data_lines: list[str] = []
                try:
                    async with asyncio.timeout(duration_seconds):
                        async for line in response.aiter_lines():
                            if line.startswith("event:"):
                                event_type = line[6:].strip()
                            elif line.startswith("data:"):
                                data_lines.append(line[5:].strip())
                            elif not line:
                                if data_lines:
                                    try:
                                        data = json.loads("\n".join(data_lines))
                                    except json.JSONDecodeError as error:
                                        raise RuntimeError(
                                            "Tibber Data API returned malformed SSE JSON"
                                        ) from error
                                    events.append({"event": event_type, "data": data})
                                    if event_type == "stream_error":
                                        break
                                event_type = "message"
                                data_lines = []
                except TimeoutError:
                    pass
            break

    return _json_result(
        {"durationSeconds": duration_seconds, "events": events}
    )


@mcp.tool()
async def get_price_and_home_info() -> str:
    """Get the infomation of:
        1. current price, with price break down, price level, and currency
        2. hourly price and price level of today
        3. hourly price and price level of tomorrow
        4. home address info, timezone etc
    the currency is applying to all prices
    """
    try:
        tibber_connection = tibber.Tibber(tibber_api_token, user_agent="tibber-mcp")
        await tibber_connection.update_info()
        
        homes = tibber_connection.get_homes()
        if not homes:
            logger.error("No homes found for this Tibber account")
            return "No homes found"
        
        home = homes[0]
        await home.update_info_and_price_info() #using predefined query UPDATE_INFO_PRICE for getting most of info such as current price, today and tomorrow price, home info and subscription etc
        result = home.info 

        await tibber_connection.close_connection()
        return str(result)
    
    except Exception as e:
        logger.error(f"Error retrieving price info: {e}")
        return f"Error: {str(e)}"

@mcp.tool()
async def get_consumption_data() -> str:
    """Get the hourly consumption data for the last 30 days, such as time period, total cost, base energy cost, and consumpted kwh.
    """
    try:
        tibber_connection = tibber.Tibber(tibber_api_token, user_agent="tibber-mcp")
        await tibber_connection.update_info()
        
        homes = tibber_connection.get_homes()
        if not homes:
            logger.error("No homes found for this Tibber account")
            return "No homes found"
        
        home = homes[0]
        await home.fetch_consumption_data()

        await tibber_connection.close_connection()

        result = home.hourly_consumption_data
        return str(result)
    
    except Exception as e:
        logger.error(f"Error retrieving price info: {e}")
        return f"Error: {str(e)}"

if __name__ == "__main__":
    # Run the server with the specified transport
    mcp.run(transport=os.environ.get('MCP_TRANSPORT', 'stdio'))