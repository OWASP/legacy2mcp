# Oura Adapter

The Oura adapter provides read-only access to the Oura Cloud API v2 through
legacy2mcp.

## Available tools

- `oura_daily_sleep` — retrieve daily sleep summaries.
- `oura_daily_readiness` — retrieve daily readiness summaries.
- `oura_daily_activity` — retrieve daily activity summaries.
- `oura_heart_rate` — retrieve heart-rate measurements for a datetime range.
- `oura_workouts` — retrieve workout records.
- `oura_personal_info` — retrieve personal information.

The adapter exposes read-only operations. It does not create, update, or delete
Oura data.

## Authentication

Oura API v2 uses OAuth2 Bearer access tokens. Personal access tokens were
deprecated in December 2025.

Obtain an OAuth access token outside legacy2mcp and provide it through an
environment variable. The adapter does not implement an OAuth login or token
refresh flow.

See [the Oura adapter documentation](../../../../docs/adapters/oura.md)
for configuration and setup instructions.
