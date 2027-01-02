# Connect Google Analytics 4

Connect legacy2mcp to the [GA4 Data API](https://developers.google.com/analytics/devguides/reporting/data/v1) with the existing `rest` adapter.

## What works

| Call | Works? | What you get |
|---|---|---|
| `getMetadata` | Yes | The dimensions and metrics of your property |
| `runReport` | No | Report data (see [Limitations](#limitations)) |

This means an agent can list what can be queried, but it can't yet answer questions such as "how did newsletter traffic do last week?".

## Tested system

| Item | Value |
|---|---|
| Date | 2 January 2027 |
| API | GA4 Data API `v1beta` |
| Property | A real GA4 property owned by the tester |
| legacy2mcp | 0.18.0 |
| Client | Cursor (now Grok Build) on Windows |

## Before you start

- A GA4 property where you are an Administrator
- A Google Cloud project with the `gcloud` CLI (Cloud Shell works)
- legacy2mcp installed in a virtual environment (`pip install legacy2mcp`)

## 1. Enable the APIs and create a service account

```bash
gcloud config set project YOUR_PROJECT_ID
gcloud services enable analyticsdata.googleapis.com iamcredentials.googleapis.com
gcloud iam service-accounts create ga4-reader
```

Skip the last command if you already have a service account, and use its email below.

Use the project ID, not the project number.

## 2. Give the service account access to the property

In Google Analytics, open **Admin > Property access management** and add the service account email with the **Viewer** role.

If you see "This email doesn't match a Google Account", add it with the Admin API instead. Open [properties.accessBindings.create](https://developers.google.com/analytics/devguides/config/admin/v1/rest/v1alpha/properties.accessBindings/create) and run it as a property Administrator:

- `parent`: `properties/YOUR_PROPERTY_ID`
- Request body:

```json
{
  "user": "ga4-reader@YOUR_PROJECT_ID.iam.gserviceaccount.com",
  "roles": ["predefinedRoles/viewer"]
}
```

## 3. Get an access token

This uses service account impersonation, so no key file is needed. It also works where an organisation policy blocks key creation.

```bash
SA=ga4-reader@YOUR_PROJECT_ID.iam.gserviceaccount.com

gcloud iam service-accounts add-iam-policy-binding $SA \
  --member="user:YOUR_EMAIL" --role="roles/iam.serviceAccountTokenCreator"

gcloud auth application-default login \
  --impersonate-service-account=$SA \
  --scopes=https://www.googleapis.com/auth/analytics.readonly,https://www.googleapis.com/auth/cloud-platform

gcloud auth application-default print-access-token
```

The new role can take a few minutes to apply. The token lasts about an hour. Treat it as a password.

## 4. Write the config (no `init` command)

There is no generated config: this one is written by hand, and `legacy2mcp init` was not used. `init` looks for an OpenAPI or Swagger document, while Google describes this API with its own Discovery format.

`YOUR_PROPERTY_ID` is the number under **Admin > Property details**. It is not the `G-XXXX` measurement ID.

```yaml
adapters:
  - id: ga4
    type: rest
    config:
      base_url: "https://analyticsdata.googleapis.com"
      auth:
        type: bearer
        token_env: "GA4_TOKEN"
      allow_write_operations: false
      endpoints:
        - name: get_metadata
          method: GET
          path: "/v1beta/properties/{property_id}/metadata"
          description: "List the dimensions and metrics of the GA4 property"
          params:
            - { name: property_id, location: path, type: string, required: true, enum: ["YOUR_PROPERTY_ID"] }
```

The `enum` stops the model from querying any other property.

## 5. Connect your MCP client

For Cursor, add this to `~/.cursor/mcp.json`:

```json
{
  "mcpServers": {
    "ga4": {
      "command": "/absolute/path/to/legacy2mcp",
      "args": ["run", "--config", "/absolute/path/to/config.yaml"],
      "env": { "GA4_TOKEN": "YOUR_ACCESS_TOKEN" }
    }
  }
}
```

On Windows, the command is the `.venv/Scripts/legacy2mcp.exe` file. Use forward slashes in both paths.

## Exposed tools

- `ga4_get_metadata`: lists dimensions, metrics and comparisons.

The client may also show `describe_capabilities`, which is not defined in this config.

`get_metadata` is a `GET`, so it is read-only. With `allow_write_operations: false`, any `POST` endpoint is hidden, including read-only ones such as `runReport`.

Try: "Use ga4_get_metadata for property YOUR_PROPERTY_ID and list 10 metrics and 10 dimensions."

The metadata response can be large: the test property returned 375 dimensions and 86 metrics. The REST adapter has no response size cap, so ask the agent for a few names or one category.

## Quotas

`getMetadata` uses Core quota. For a standard property the limits are 200,000 tokens per property per day, 40,000 per property per hour, 14,000 per project per property per hour, and 10 concurrent requests. Check the [current quotas](https://developers.google.com/analytics/devguides/reporting/data/v1/quotas).

## Errors and gotchas

API errors come back as a tool error with the HTTP status and the start of Google's JSON body, which the adapter cuts to 200 characters. For example, from the `runReport` test:

```text
HTTP error calling 'ga4_run_report' (POST .../properties/YOUR_PROPERTY_ID:runReport):
400 Client Error: Bad Request ...
Invalid value at 'date_ranges' (type.googleapis.com/google.analytics.data.v1beta.DateRange), "7daysAgo to today"
```

| Problem | Cause and fix |
|---|---|
| `401 Unauthorized` | The token expired or was pasted wrongly. Get a new one, update the client config and restart the server. |
| `403 PERMISSION_DENIED` | The service account has no access to the property. See step 2. |
| `Service account key creation is disabled` | An organisation policy. Use impersonation (step 3). |
| `This email doesn't match a Google Account` | GA4 rejected the new service account. See step 2. |
| `Bad control character in string literal` | The token was split across lines in `mcp.json`. |
| `Server exited during startup` or path not found | Use full paths. Run `legacy2mcp run --config config.yaml` in a terminal to check the config. |

## Limitations

- **No reports.** `runReport` needs arrays of objects in its body, and REST body params only support `string`, `integer`, `number` and `boolean`. Sending strings returns `400 Invalid value at 'date_ranges'`. Tracked in #732.
- **Read-only POST counts as a write.** A `runReport` endpoint is only exposed with `allow_write_operations: true`. Keep it `false` for the config above.
- **No automatic token refresh.** The adapter sends `GA4_TOKEN` as a fixed bearer token.
- **No restriction on dimensions, metrics or date ranges yet**, because no report can be run. Only the property ID is restricted.
