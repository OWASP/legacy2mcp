# Roku TV (ECP) (`type: roku`)

The Roku adapter reads device information and current app/media state from one
Roku device using its local External Control Protocol (ECP) HTTP service.

## Setup

Add a Roku adapter to your config:

```yaml
adapters:
  - id: living_room
    type: roku
    config:
      host: 192.168.1.50
      port: 8060
      timeout_seconds: 5.0
      max_response_bytes: 65536
```

The four tools are `living_room_tv_device_info`, `living_room_tv_active_app`,
`living_room_tv_apps`, and `living_room_tv_media_player`.

## Config keys

| Key | Required | Default | Meaning |
| --- | --- | --- | --- |
| `host` | yes | — | IPv4, IPv6, or DNS hostname. Do not include a URL, path, credentials, query, or fragment. |
| `port` | no | `8060` | ECP TCP port, from 1 to 65535. |
| `timeout_seconds` | no | `5.0` | Positive finite request timeout. |
| `max_response_bytes` | no | `65536` | Maximum response body size, from 1 byte to 1 MiB. |

## Supported functionality

| Tool | HTTP endpoint | Result |
| --- | --- | --- |
| `*_tv_device_info` | `GET /query/device-info` | Device model, software, identity and other returned fields. |
| `*_tv_active_app` | `GET /query/active-app` | Active app details. |
| `*_tv_apps` | `GET /query/apps` | Installed app list. |
| `*_tv_media_player` | `GET /query/media-player` | Player state, plugin, format, position and duration when returned. |

For example, an active-app result is returned as a JSON object such as:

```json
{"active-app":{"app":{"id":"12","type":"appl","version":"7.1.2","text":"Netflix"}}}
```

Optional Roku fields are preserved when present; absent fields are not invented.
XML is parsed with `defusedxml`. Responses are read in bounded chunks, the
declared content length is checked when present, and redirects and non-200
responses are rejected. Client errors are reported without network stack details.

## Network requirements

The legacy2mcp host must reach the Roku's ECP port on the local network. ECP
does not provide authentication. Only connect to Roku devices you trust on
local networks you trust, and keep the device inaccessible from untrusted
networks.

## Security

This adapter is strictly read-only. It sends only `GET` requests to these four
approved query paths: `/query/device-info`, `/query/active-app`, `/query/apps`,
and `/query/media-player`. It does not accept caller-supplied methods, URLs, or
paths. Redirects are disabled and rejected.

No device-control functionality is implemented. `/keypress`, `/launch`,
`/install`, and all other state-changing operations are unsupported. Device
control is deferred until issue #589's shared physical-world safety layer is
available. There is no `allow_write_operations` setting.
