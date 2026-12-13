# HYDRA v2 - Data Contracts

## Storage & Invariants

### 1. Persistent Cache (Redis -> Hot/Warm)
- **Hot Cache TTL**: 5 minutes (`ex=300`)
- **Warm Cache TTL**: 1 hour (`ex=3600`)
- **Stale Cache TTL**: 24 hours (`ex=86400`)
- **Invariant**: The `CacheResult` must always return `age_seconds` and `freshness` (`hot`, `warm`, `stale`). If `allow_stale=False`, Stale cache must never be returned.

### 2. Discovered API Endpoints (MongoDB)
- **Key**: Domain (`zomato.com`)
- **Schema**:
```json
{
  "domain": "string",
  "endpoints": [
    {
      "url_pattern": "/api/v1/search?query={query}",
      "method": "GET",
      "headers_required": {"authorization": true, "x-client-id": false},
      "score": 0.85,
      "discovered_at": "ISO8601",
      "last_success": "ISO8601"
    }
  ]
}
```
- **Invariant**: Tier 0 fetch engine must ONLY use endpoints with a `score > 0.6` and a `last_success` within the last 72 hours.

### 3. Proxy Reputation Pool (MongoDB)
- **Key**: Proxy IP
- **Schema**:
```json
{
  "proxy_url": "http://user:pass@proxy:8000",
  "geo": "IN",
  "blocked_on": {
    "doordash.com": "2026-03-25T10:00:00Z"
  },
  "success_rate": 0.92
}
```
- **Invariant**: A proxy marked blocked on `domain X` must NOT be rotated back into the pool for `domain X` for at least 5 minutes.

### 4. Fetch Response (Core Pipeline)
- **Type**: `FetchResult`
- **Schema**:
```python
@dataclass
class FetchResult:
    url: str
    status: int
    tier: int # 0-4
    latency_ms: float
    html: str | None = None
    json_data: dict | list | None = None
    cookies: dict = field(default_factory=dict)
    network_log: list[NetworkEntry] = field(default_factory=list)
    discovered_apis: list[APIEndpoint] = field(default_factory=list)
```
- **Invariant**: If `tier == 0`, `json_data` MUST NOT be None. If `tier > 0`, `html` MUST NOT be None.
