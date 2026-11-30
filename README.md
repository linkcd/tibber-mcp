# Tibber MCP Server
This is a [Model Context Protocol (MCP)](https://modelcontextprotocol.io/introduction) Server for [Tibber](https://tibber.com/), a Norwegian power supplier.

You can run the MCP server locally and access it via different hosts such as Claude Desktop or [Roo Code](https://marketplace.visualstudio.com/items?itemName=RooVeterinaryInc.roo-cline).

For more details, check out my blog post:  
[Building a Tibber MCP Server: Connect Your AI Agent to Energy Consumption Data](https://feng.lu/2025/03/28/Building-a-Tibber-MCP-Server-Connect-Your-AI-Agent-to-Energy-Consumption-Data/)

## Overview
The Tibber MCP server provides an AI agent with a convenient way to interact with the [Tibber API](https://developer.tibber.com/docs) and query information such as current energy prices and your energy consumption data.

## Example Queries
Once connected to the MCP server, you can ask questions like:
- "Analyze my power consumption data and present the usual peak hours and any other interesting patterns in an easy-to-read format."
- "When did I use the most power yesterday?"
- "How much power did I consume yesterday at 7 AM?"
- "What is the current energy price?"
- "List the 3 cheapest hours of tomorrow."
- "Is the energy price higher or lower tomorrow?"


## Demo video
[![Tibber MCP Demo](https://img.youtube.com/vi/FiqKPa9i6V4/0.jpg)](https://www.youtube.com/watch?v=FiqKPa9i6V4)

## Architecture
![Architecture](./doc/tibber-mcp-architecture.png)

## Requirements
- Python 3.12
- Tibber API token for the legacy GraphQL tools (available from the [Tibber developer portal](https://developer.tibber.com/settings/access-token))
- Optional: a Tibber Data API OAuth2 refresh token for automatic authentication of the newer device, price, and live-measurement tools. Create an OAuth2 client and authorize the scopes you need in the [Data API client manager](https://data-api.tibber.com/clients/manage/). The Data API does not accept legacy personal access tokens.
- Optional: Tibber app email and password for the unofficial Grid Rewards and battery tools described below.

## Installation
1. Install `uv`:
   ```bash
   # On macOS and Linux
   curl -LsSf https://astral.sh/uv/install.sh | sh
   ```
   
   ```powershell
   # On Windows
   powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"
   ```

2. Clone this repository:
   ```
   git clone https://github.com/linkcd/tibber-mcp.git
   cd tibber-mcp
   ```

3. Set up the Python virtual environment and install dependencies:
   ```
   uv venv --python 3.12 && source .venv/bin/activate && uv pip install --requirement pyproject.toml
   ```

## Host Configuration
In Claude Desktop or Roo Code in VS
```json
{
   "mcpServers":{
      "tibber":{
         "command":"uv",
         "args":[
            "--directory",
            "[PATH-TO-ROOT-OF-THE-CLONED-TIBBER-MCP-FOLDER]",
            "run",
            "server.py"
         ],
         "env":{
            "TIBBER_API_TOKEN":"[YOUR-LEGACY-TIBBER-TOKEN]",
            "TIBBER_DATA_API_CLIENT_ID":"[YOUR-DATA-API-CLIENT-ID]",
            "TIBBER_DATA_API_CLIENT_SECRET":"[YOUR-DATA-API-CLIENT-SECRET]",
            "TIBBER_DATA_API_REFRESH_TOKEN":"[YOUR-DATA-API-OAUTH2-REFRESH-TOKEN]",
            "TIBBER_APP_EMAIL":"[YOUR-TIBBER-ACCOUNT-EMAIL]",
            "TIBBER_APP_PASSWORD":"[YOUR-TIBBER-ACCOUNT-PASSWORD]"
         }
      }
   }
}
```
> **IMPORTANT**: Set credentials only for the APIs you use. Request the `offline_access` scope to get a refresh token; the client secret is optional for clients using PKCE. The MCP refreshes short-lived access tokens automatically and stores the current access token and latest rotated refresh token in `~/.config/tibber-mcp/data-api-tokens.json` (mode `0600` on POSIX). Set `TIBBER_DATA_API_TOKEN_FILE` to change this path. The file is not encrypted, so protect the account and backups where it resides; never commit credentials or the token file to version control.

For manual authentication without automatic renewal, `TIBBER_DATA_API_ACCESS_TOKEN` can still be set by itself; it must be replaced when it expires. For automatic renewal, provide the refresh token and client ID (plus the client secret for confidential clients). Use one MCP process per refresh token so parallel processes do not race Tibber's refresh-token rotation.

If you reauthorize the OAuth2 client or replace its refresh token, remove the cached token file (or point `TIBBER_DATA_API_TOKEN_FILE` to a new path) before restarting; the cache contains the previously rotated token and takes precedence over the environment variable.

The Grid Rewards tools use Tibber's **unofficial app API**, separately from both supported APIs. Set `TIBBER_APP_EMAIL` and `TIBBER_APP_PASSWORD` using your Tibber account credentials. The app token is held in memory only. Store the host configuration securely, as it contains your account password. This API is undocumented, may change without warning, and is not supported or endorsed by Tibber. The vehicle-setting tools change real account settings; only invoke them when a user explicitly wants the change.

The Data API tools need the matching OAuth2 scopes: `data-api-user-read` and `data-api-homes-read` as baseline scopes; relevant category scopes (such as `data-api-vehicles-read`, `data-api-chargers-read`, `data-api-thermostats-read`, or `data-api-energy-systems-read`) to see devices; `data-api-prices-read` for prices; and `data-api-meters-read` for live meter streams. See the [scope reference](https://data-api.tibber.com/docs/scopes/) and [authentication guide](https://data-api.tibber.com/docs/auth/).

### Debug and test the MCP server locally
Run the server locally and run [MCP inspector](https://github.com/modelcontextprotocol/inspector) against it
```bash
npx @modelcontextprotocol/inspector \
  -e TIBBER_API_TOKEN=[YOUR-LEGACY-TIBBER-TOKEN] \
  -e TIBBER_DATA_API_CLIENT_ID=[YOUR-DATA-API-CLIENT-ID] \
  -e TIBBER_DATA_API_CLIENT_SECRET=[YOUR-DATA-API-CLIENT-SECRET] \
  -e TIBBER_DATA_API_REFRESH_TOKEN=[YOUR-DATA-API-OAUTH2-REFRESH-TOKEN] \
  python server.py
```

### Available Tools
The server exposes these tools:
- **`get_consumption_data()`**: Get hourly consumption data for the last 30 days.
- **`get_price_and_home_info()`**: Get current, today, and tomorrow's prices plus home information through the legacy GraphQL API.
- **`list_data_api_homes()`**: List homes available to the Data API token.
- **`list_data_api_devices(home_id)`** and **`get_data_api_device(home_id, device_id)`**: List devices or read a device's status, attributes, and capabilities.
- **`get_data_api_device_history(home_id, device_id, resolution, since?, until?, cursor?)`**: Read a page of supported device history. Follow the returned `next`/`prev` cursor to continue.
- **`get_data_api_energy_prices(home_id, since?, until?, cursor?)`**: Read a page of 15-minute prices and follow its returned cursor links.
- **`list_data_api_live_event_devices(home_id)`**: Find meters that can be streamed.
- **`get_data_api_live_measurements(home_id, device_ids, duration_seconds=30)`**: Capture live measurements for 1-300 seconds. Only one live stream per home can be active at a time.
- **`list_app_homes()`**: List homes and IDs from the Tibber app API.
- **`get_grid_reward_status(home_id)`**: Get a live Grid Rewards snapshot, accumulated month/all-time rewards, and flex-device IDs.
- **`get_grid_reward_vehicle_state(vehicle_id)`**: Get a live vehicle state and settings snapshot.
- **`get_grid_reward_battery_details(home_id, battery_id)`**: Get battery savings, recent activity and planned quarter-hourly timeline.
- **`set_grid_reward_smart_charging(home_id, vehicle_id, enabled)`**: Change vehicle smart charging.
- **`set_grid_reward_departure_time(home_id, vehicle_id, day, departure_time)`**: Set an English weekday's departure time as `HH:MM`, or pass `null` to clear it.
- **`set_grid_reward_offline_battery_level(home_id, vehicle_id, level)`**: Set the assumed battery percentage for a confirmed offline vehicle.

For details on endpoints, pagination, and data availability, see the [Tibber Data API documentation](https://data-api.tibber.com/docs/).

The app's home and flex-device IDs must come from `list_app_homes` and `get_grid_reward_status`; Data API device IDs are not interchangeable. Daily and session rewards in the referenced Home Assistant integration are locally tracked estimates rather than app API fields and are not provided here. App API queries are adapted from [JohNan/homeassistant-tibber_grid_rewards](https://github.com/JohNan/homeassistant-tibber_grid_rewards); see [third-party notices](THIRD_PARTY_NOTICES).


## License
[MIT License](LICENSE)

## Acknowledgments
- This tool uses Anthropic's MCP framework
- Built with [FastMCP](https://github.com/jlowin/fastmcp) for server implementation
- The tibber ingeratoin is based on [pyTibber](https://github.com/Danielhiversen/pyTibber) library
