# Uptime Kuma monitor export

## Export monitor endpoints

[`export_monitors.py`](export_monitors.py) connects over Socket.IO and prints one line per monitor. The output includes endpoint details such as URLs, hostnames, and ports when available. Dependencies are declared in [`pyproject.toml`](pyproject.toml). Run from inside `uptime_kuma_export/` (`uv run python export_monitors.py`) or from the repository root with `--package uptime-kuma-export`.

```sh
export KUMA_URL="https://uptime.example.invalid"
export KUMA_USERNAME="your-username"
export KUMA_PASSWORD="your-password"
uv run --package uptime-kuma-export python uptime_kuma_export/export_monitors.py
```

| Environment variable | Required | Behavior |
| --- | --- | --- |
| `KUMA_URL` | Yes | Base URL of the Uptime Kuma server. |
| `KUMA_USERNAME` | With password login | Username for Uptime Kuma. |
| `KUMA_PASSWORD` | With password login | Password for Uptime Kuma. |
| `KUMA_JWT` | With token login | JWT from a prior **Remember me** login. The script uses it when set. |
| `KUMA_SSL_VERIFY` | No | Certificate verification defaults to enabled. Set `0`, `false`, or `no` to disable it. |

The script accepts `-h` or `--help` for command help.

[Uptime Kuma API notes](https://github.com/louislam/uptime-kuma/wiki/API-Documentation/692198f84f3675a53a8ece7eb91a6a84566ee98e) · [Python client documentation](https://uptime-kuma-api.readthedocs.io/en/latest/api.html)
