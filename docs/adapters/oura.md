# Oura Adapter (`type: oura`)

The Oura adapter connects legacy2mcp to the official Oura Cloud API v2 and
exposes selected Oura data through read-only MCP tools.

## Features

The adapter provides these tools:

| Tool | Description |
|---|---|
| `oura_daily_sleep` | Retrieves daily sleep summaries. |
| `oura_daily_readiness` | Retrieves daily readiness summaries. |
| `oura_daily_activity` | Retrieves daily activity summaries. |
| `oura_heart_rate` | Retrieves heart-rate measurements for a datetime range. |
| `oura_workouts` | Retrieves workout records. |
| `oura_personal_info` | Retrieves personal information. |

Date-based tools accept optional `start_date` and `end_date` arguments in
`YYYY-MM-DD` format. The heart-rate tool accepts `start_datetime` and
`end_datetime` in ISO 8601 format, including a timezone.

The adapter supports API pagination and applies configurable page and record
limits.

## Authentication

Oura API v2 uses OAuth2 Bearer access tokens. Oura deprecated personal access
tokens in December 2025.

1. Register an OAuth application through the Oura developer platform.
2. Obtain an OAuth access token using an OAuth flow supported by Oura.
3. Request only the scopes required by the tools you intend to use:
   - `daily` for daily sleep, readiness, and activity data.
   - `heartrate` for heart-rate data.
   - `workout` for workout data.
   - `personal` for personal information.
4. Set the access token in an environment variable.

OAuth authorization and token refresh are deliberately handled outside
legacy2mcp. The adapter reads the configured environment variable and sends
the token as a Bearer token.

Every API request includes a non-empty `User-Agent` header, as required by
Oura.

Official references:

- [Oura API v2 documentation](https://cloud.ouraring.com/v2/docs)
- [Oura authentication documentation](https://cloud.ouraring.com/docs/authentication)

## Configuration

Add an Oura adapter entry to your `config.yaml`:

```yaml
server:
  name: oura-mcp

adapters:
  - id: oura
    type: oura
    config:
      token_env: OURA_TOKEN
      timeout_seconds: 30
      max_pages: 10
      max_records: 1000
