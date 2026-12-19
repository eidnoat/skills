# Web search reference

Run the script from the skill directory:

```bash
python3 scripts/web_search.py search --query "your search query"
```

It needs Python 3.11 or newer and uses only the standard library.

## Configuration

The script reads its configuration from:

```
~/.config/skills/web-search/config.json
```

The file is plain JSON and is read at the start of every run. API keys may be written as `${ENV_VAR}`; the variable is expanded on startup, and a missing or empty variable is reported with the service id and field name.

Every validation problem is reported at once and the script exits before making any request.

### Top level

| Field | Required | Meaning |
|---|---|---|
| `services` | yes | List of search service instances. |
| `defaults` | no | Overrides for the built-in defaults below. |

There is no enable/disable flag: every service listed under `services` is active.

### `defaults`

| Field | Default | Meaning |
|---|---|---|
| `timeout_seconds` | `15` | Per-request timeout for a provider call. |
| `max_attempts` | `3` | Maximum number of services tried for one query. |
| `breaker.failure_threshold` | `3` | Consecutive failures that open the circuit. |
| `breaker.cooldown_seconds` | `60` | Initial cooldown after the circuit opens. |
| `breaker.quota_cooldown_seconds` | `21600` | Cooldown used for quota-exhausted or rejected-key accounts. |
| `breaker.backoff_max_seconds` | `3600` | Upper bound for exponential cooldown growth. |
| `breaker.half_open_probe_lease_seconds` | `30` | How long one process may hold a recovery probe. |

Any omitted field uses the default. Unknown fields are rejected.

### `services[]`

| Field | Required | Meaning |
|---|---|---|
| `id` | yes | Unique name of this service instance. Used in output and circuit state. |
| `provider` | yes | `exa` or `tavily`. Selects the adapter. |
| `weight` | no | Relative selection weight, default `1`. All services are equal when unset. Must be positive. |
| `max_concurrency` | no | Maximum number of requests this service may run at the same time, default `1`. Must be a positive integer. |
| `credentials.api_key` | yes | API key, either literal or `${ENV_VAR}`. |
| `options` | no | Provider-specific request parameters merged into the provider payload. |

Register one service per account. The same provider may appear several times with different `id`s, API keys, weights, and options; each instance has its own circuit state and its own concurrency slots, so one failing account does not affect another.

### `options`

Contents are passed through to the provider unchanged:

- Exa: for example `"type": "auto"` (search mode).
- Tavily: for example `"search_depth": "basic"`.

Options are not interpreted by the script and cannot express fields the unified interface manages (`query`, `num_results`, `category`, date filters, domain filters, content inclusion).

## Request-to-service matching

For each query the script considers services that are not circuit-broken, have a free concurrency slot, and can satisfy every requested constraint. A service without a free slot, or without support for a constraint, is skipped. If no configured service supports a requested constraint, the query fails as an invalid request without calling any provider.

When several queries run at once, the number of concurrently running queries is limited by the total free slots across eligible services.

| Unified feature | Exa | Tavily |
|---|---|---|
| `num_results` | supported | supported |
| `include_content` | `contents.text` | `include_raw_content` |
| `recency` | `startPublishedDate` | `time_range` |
| `include_domains` / `exclude_domains` | supported | supported |
| `general` | no category sent | `topic: general` |
| `news` | `category: news` | `topic: news` |
| `finance` | not supported | `topic: finance` |
| `research_paper` | `category: publication` | not supported |
| `company` | `category: company` | not supported |
| `people` | `category: people` | not supported |
| `personal_site` | `category: personal site` | not supported |
| `financial_report` | `category: financial report` | not supported |

Provider-specific restrictions:

- Exa `company` and `people` do not support `recency`; Exa `people` does not support `exclude_domains`. Requests combining these skip the Exa service.
- The unified `num_results` range is 1 to 20 with default 10; values above 20 are clamped to 20.

## State and operations

The script keeps no state of its own. Circuit-breaker data and per-service locks are stored in:

```
~/.cache/skills/web-search/
```

| Path | Purpose |
|---|---|
| `breaker.json` | Circuit state per service id. Contains no API keys. |
| `breaker.lock` | Short lock for updating `breaker.json`. |
| `locks/<service id>.<slot>.lock` | Up to `max_concurrency` slots per service, allowing no more than that many in-flight requests per service across processes. |

Breaker states: closed (normal), open (skipped until cooldown ends), half-open (one probe allowed; success closes the circuit, failure reopens with a longer cooldown). A service that returns an authentication error or runs out of quota opens immediately with a long cooldown.

### Maintenance commands

```bash
python3 scripts/web_search.py status
python3 scripts/web_search.py reset-breaker
python3 scripts/web_search.py reset-breaker --service exa-main
```

`status` prints each service's circuit state, consecutive failure count, remaining cooldown, and last error type. `reset-breaker` clears breaker records for all services, or only the named one.