import asyncio
import json
import os
import stat
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs

import httpx

import server


class DataApiTokenRefreshTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.token_file = Path(self.temp_dir.name) / "tokens.json"
        self.env_patch = patch.dict(
            os.environ,
            {
                "TIBBER_DATA_API_TOKEN_FILE": str(self.token_file),
                "TIBBER_DATA_API_CLIENT_ID": "client-id",
                "TIBBER_DATA_API_CLIENT_SECRET": "client-secret",
                "TIBBER_DATA_API_REFRESH_TOKEN": "refresh-seed",
                "TIBBER_DATA_API_ACCESS_TOKEN": "",
            },
        )
        self.env_patch.start()
        self.real_async_client = httpx.AsyncClient
        server._data_api_token_state = None
        server._data_api_token_lock = asyncio.Lock()

    def tearDown(self) -> None:
        server.httpx.AsyncClient = self.real_async_client
        server._data_api_token_state = None
        self.env_patch.stop()
        self.temp_dir.cleanup()

    def mock_http(self, handler) -> None:
        transport = httpx.MockTransport(handler)
        server.httpx.AsyncClient = lambda **kwargs: self.real_async_client(
            transport=transport, **kwargs
        )

    def token_response(self, request: httpx.Request) -> httpx.Response:
        form = parse_qs(request.content.decode())
        self.assertEqual(form["grant_type"], ["refresh_token"])
        self.assertEqual(form["client_id"], ["client-id"])
        self.assertEqual(form["client_secret"], ["client-secret"])
        return httpx.Response(
            200,
            json={
                "access_token": "access-new",
                "refresh_token": "refresh-rotated",
                "expires_in": 3600,
            },
        )

    async def test_initial_refresh_persists_rotated_token_restrictively(self) -> None:
        requests: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            if request.url.host == "thewall.tibber.com":
                self.assertEqual(
                    parse_qs(request.content.decode())["refresh_token"],
                    ["refresh-seed"],
                )
                return self.token_response(request)
            self.assertEqual(
                request.headers["Authorization"], "Bearer access-new"
            )
            return httpx.Response(200, json={"homes": []})

        self.mock_http(handler)
        result = await server._data_api_get("/homes")

        self.assertEqual(result, {"homes": []})
        self.assertEqual(
            [request.url.host for request in requests],
            ["thewall.tibber.com", "data-api.tibber.com"],
        )
        state = json.loads(self.token_file.read_text(encoding="utf-8"))
        self.assertEqual(state["refresh_token"], "refresh-rotated")
        self.assertEqual(state["access_token"], "access-new")
        if os.name == "posix":
            self.assertEqual(stat.S_IMODE(self.token_file.stat().st_mode), 0o600)

    async def test_expired_access_token_refreshes_after_unauthorized_response(self) -> None:
        self.token_file.write_text(
            json.dumps(
                {
                    "access_token": "access-old",
                    "refresh_token": "refresh-old",
                    "expires_at": time.time() + 1800,
                }
            ),
            encoding="utf-8",
        )
        requests: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            if request.url.host == "thewall.tibber.com":
                self.assertEqual(
                    parse_qs(request.content.decode())["refresh_token"],
                    ["refresh-old"],
                )
                return self.token_response(request)
            if request.headers["Authorization"] == "Bearer access-old":
                return httpx.Response(401, text="expired")
            return httpx.Response(200, json={"homes": []})

        self.mock_http(handler)
        result = await server._data_api_get("/homes")

        self.assertEqual(result, {"homes": []})
        self.assertEqual(
            [
                request.headers.get("Authorization")
                for request in requests
                if request.url.host == "data-api.tibber.com"
            ],
            ["Bearer access-old", "Bearer access-new"],
        )

    async def test_live_stream_refreshes_after_unauthorized_response(self) -> None:
        self.token_file.write_text(
            json.dumps(
                {
                    "access_token": "access-old",
                    "refresh_token": "refresh-old",
                    "expires_at": time.time() + 1800,
                }
            ),
            encoding="utf-8",
        )
        requests: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            if request.url.host == "thewall.tibber.com":
                return self.token_response(request)
            if request.headers["Authorization"] == "Bearer access-old":
                return httpx.Response(401, text="expired")
            return httpx.Response(
                200,
                headers={"Content-Type": "text/event-stream"},
                content=b'event: measurement\ndata: {"deviceId":"meter","power":10}\n\n',
            )

        self.mock_http(handler)
        result = json.loads(
            await server.get_data_api_live_measurements("home", ["meter"], 1)
        )

        self.assertEqual(result["events"][0]["data"]["power"], 10)
        self.assertEqual(
            [request.url.host for request in requests],
            [
                "data-api.tibber.com",
                "thewall.tibber.com",
                "data-api.tibber.com",
            ],
        )


if __name__ == "__main__":
    unittest.main()
