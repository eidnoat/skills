#!/usr/bin/env python3
"""Unified web search CLI for agents.

Single-file, standard-library-only implementation (Python 3.11+):

- Exa and Tavily adapters behind one search interface
- services/accounts declared in ~/.config/skills/web-search/config.json
- weighted selection, failover, per-service concurrency slots
- persistent circuit breaking in ~/.cache/skills/web-search/
"""

from __future__ import annotations

import argparse
import concurrent.futures
import contextlib
import fcntl
import json
import math
import os
import random
import re
import socket
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

CATEGORIES = (
    "general",
    "news",
    "finance",
    "research_paper",
    "company",
    "people",
    "personal_site",
    "financial_report",
)

RECENCY_DAYS = {"day": 1, "week": 7, "month": 30, "year": 365}

DEFAULT_TIMEOUT_SECONDS = 15.0
DEFAULT_MAX_ATTEMPTS = 3
DEFAULT_NUM_RESULTS = 10
MAX_NUM_RESULTS = 20

# Error types (strings appear in output JSON).
INVALID_REQUEST = "InvalidRequest"
AUTH_ERROR = "AuthError"
QUOTA_EXCEEDED = "QuotaExceeded"
RATE_LIMITED = "RateLimited"
TIMEOUT = "Timeout"
NETWORK = "Network"
SERVER_ERROR = "ServerError"
NO_HEALTHY_SERVICE = "NoHealthyService"


def default_config_path() -> Path:
    return Path.home() / ".config" / "skills" / "web-search" / "config.json"


def default_state_dir() -> Path:
    return Path.home() / ".cache" / "skills" / "web-search"


# ---------------------------------------------------------------------------
# Errors and data models
# ---------------------------------------------------------------------------


class SearchError(Exception):
    def __init__(self, error_type: str, message: str, retry_after: float | None = None):
        super().__init__(message)
        self.type = error_type
        self.message = message
        self.retry_after = retry_after


class ConfigError(Exception):
    def __init__(self, errors: list[str]):
        super().__init__("; ".join(errors))
        self.errors = list(errors)


@dataclass(frozen=True)
class SearchRequest:
    query: str
    num_results: int = DEFAULT_NUM_RESULTS
    include_content: bool = False
    recency: str | None = None
    include_domains: tuple[str, ...] = ()
    exclude_domains: tuple[str, ...] = ()
    category: str = "general"


@dataclass(frozen=True)
class BreakerSettings:
    failure_threshold: int = 3
    cooldown_seconds: float = 60.0
    quota_cooldown_seconds: float = 21600.0
    backoff_max_seconds: float = 3600.0
    half_open_probe_lease_seconds: float = 30.0


@dataclass(frozen=True)
class ServiceConfig:
    id: str
    provider: str
    weight: float
    max_concurrency: int
    api_key: str
    options: dict[str, Any]


@dataclass(frozen=True)
class Config:
    services: tuple[ServiceConfig, ...]
    timeout_seconds: float
    max_attempts: int
    breaker: BreakerSettings


# ---------------------------------------------------------------------------
# HTTP transport
# ---------------------------------------------------------------------------


def http_post(
    url: str, headers: dict[str, str], payload: dict[str, Any], timeout: float
) -> tuple[int, dict[str, str], bytes]:
    """POST JSON and return (status, lower-cased headers, body bytes).

    HTTP error statuses are returned normally; transport failures raise
    SearchError(TIMEOUT | NETWORK).
    """
    data = json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(url, data=data, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            response_headers = {k.lower(): v for k, v in response.headers.items()}
            return response.status, response_headers, response.read()
    except urllib.error.HTTPError as exc:
        headers_map: dict[str, str] = {}
        if exc.headers is not None:
            headers_map = {k.lower(): v for k, v in exc.headers.items()}
        try:
            body = exc.read()
        except Exception:  # pragma: no cover - defensive
            body = b""
        return exc.code, headers_map, body
    except (socket.timeout, TimeoutError) as exc:
        raise SearchError(TIMEOUT, "request timed out") from exc
    except urllib.error.URLError as exc:
        if isinstance(exc.reason, (socket.timeout, TimeoutError)):
            raise SearchError(TIMEOUT, "request timed out") from exc
        raise SearchError(NETWORK, f"network error: {exc.reason}") from exc
    except OSError as exc:
        raise SearchError(NETWORK, f"network error: {exc}") from exc


def _retry_after_seconds(headers: dict[str, str]) -> float | None:
    value = headers.get("retry-after")
    if value is None:
        return None
    try:
        seconds = float(value.strip())
    except (TypeError, ValueError):
        return None
    return max(0.0, seconds)


def _extract_error_message(body: bytes) -> str:
    text = body.decode("utf-8", "replace").strip()
    if not text:
        return "provider returned an error"
    try:
        data = json.loads(text)
    except ValueError:
        return text[:500]
    if isinstance(data, dict):
        for key in ("error", "message", "detail", "error_message"):
            if key not in data:
                continue
            value = data[key]
            if isinstance(value, dict):
                for nested_key in ("message", "detail", "type", "error"):
                    if value.get(nested_key):
                        return str(value[nested_key])[:500]
            if value:
                return str(value)[:500]
    return text[:500]


def _error_from_status(
    status: int,
    headers: dict[str, str],
    body: bytes,
    quota_statuses: tuple[int, ...] = (),
    server_statuses: tuple[int, ...] = (),
) -> SearchError:
    message = _extract_error_message(body)
    retry_after = _retry_after_seconds(headers)

    if status == 408:
        return SearchError(TIMEOUT, message, retry_after)
    if status in (400, 422):
        return SearchError(INVALID_REQUEST, message, retry_after)
    if status in (401, 403):
        return SearchError(AUTH_ERROR, message, retry_after)
    if status == 402 or status in quota_statuses:
        return SearchError(QUOTA_EXCEEDED, message, retry_after)
    if status == 429:
        return SearchError(RATE_LIMITED, message, retry_after)
    if 500 <= status <= 599 or status in server_statuses:
        return SearchError(SERVER_ERROR, f"HTTP {status}: {message}", retry_after)
    if 400 <= status < 500:
        return SearchError(INVALID_REQUEST, f"HTTP {status}: {message}", retry_after)
    return SearchError(SERVER_ERROR, f"unexpected HTTP {status}: {message}", retry_after)


def _decode_json_body(body: bytes) -> dict[str, Any]:
    if not body:
        return {}
    try:
        data = json.loads(body.decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as exc:
        raise SearchError(SERVER_ERROR, "invalid JSON response from provider") from exc
    if not isinstance(data, dict):
        raise SearchError(SERVER_ERROR, "unexpected response shape from provider")
    return data


def _str_or_none(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


def _number_or_none(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)) and math.isfinite(value):
        return float(value)
    return None


# ---------------------------------------------------------------------------
# Provider adapters
# ---------------------------------------------------------------------------


class BaseAdapter:
    provider = ""
    url = ""
    managed_keys: frozenset[str] = frozenset()
    quota_statuses: tuple[int, ...] = ()
    server_statuses: tuple[int, ...] = ()

    def __init__(
        self,
        service: ServiceConfig,
        transport: Callable[..., tuple[int, dict[str, str], bytes]],
        timeout: float,
    ):
        self.service = service
        self.transport = transport
        self.timeout = timeout

    def supports(self, request: SearchRequest) -> bool:
        raise NotImplementedError

    def search(self, request: SearchRequest, now: float) -> list[dict[str, Any]]:
        raise NotImplementedError

    def _post(self, payload: dict[str, Any], headers: dict[str, str]) -> dict[str, Any]:
        status, response_headers, body = self.transport(
            self.url, headers, payload, self.timeout
        )
        if status != 200:
            raise _error_from_status(
                status,
                response_headers,
                body,
                quota_statuses=self.quota_statuses,
                server_statuses=self.server_statuses,
            )
        return _decode_json_body(body)


class ExaAdapter(BaseAdapter):
    provider = "exa"
    url = "https://api.exa.ai/search"
    managed_keys = frozenset(
        {
            "query",
            "numResults",
            "includeDomains",
            "excludeDomains",
            "startPublishedDate",
            "endPublishedDate",
            "category",
            "contents",
        }
    )
    _category_map = {
        "general": None,
        "news": "news",
        "research_paper": "publication",
        "company": "company",
        "people": "people",
        "personal_site": "personal site",
        "financial_report": "financial report",
    }

    def supports(self, request: SearchRequest) -> bool:
        if request.category not in self._category_map:
            return False
        if request.recency and request.category in ("company", "people"):
            return False
        if request.exclude_domains and request.category == "people":
            return False
        return True

    def _build_payload(self, request: SearchRequest, now: float) -> dict[str, Any]:
        payload: dict[str, Any] = dict(self.service.options)
        payload["query"] = request.query
        payload["numResults"] = request.num_results

        category = self._category_map.get(request.category)
        if category is not None:
            payload["category"] = category
        if request.include_domains:
            payload["includeDomains"] = list(request.include_domains)
        if request.exclude_domains:
            payload["excludeDomains"] = list(request.exclude_domains)
        if request.recency:
            days = RECENCY_DAYS[request.recency]
            start = datetime.fromtimestamp(now, tz=timezone.utc) - timedelta(days=days)
            payload["startPublishedDate"] = start.strftime("%Y-%m-%dT%H:%M:%S.000Z")
        if request.include_content:
            payload["contents"] = {"text": True}
        return payload

    def search(self, request: SearchRequest, now: float) -> list[dict[str, Any]]:
        payload = self._build_payload(request, now)
        headers = {
            "x-api-key": self.service.api_key,
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        data = self._post(payload, headers)
        raw_results = data.get("results")
        if not isinstance(raw_results, list):
            raw_results = []

        results: list[dict[str, Any]] = []
        for item in raw_results:
            if not isinstance(item, dict):
                continue
            text = item.get("text") if isinstance(item.get("text"), str) else None
            snippet = ""
            if isinstance(item.get("summary"), str):
                snippet = item["summary"]
            elif isinstance(item.get("highlights"), list) and item["highlights"]:
                snippet = " ".join(str(x) for x in item["highlights"])
            elif text:
                snippet = text[:300]
            results.append(
                {
                    "title": str(item.get("title") or ""),
                    "url": str(item.get("url") or ""),
                    "snippet": snippet,
                    "content": text if request.include_content else None,
                    "published_date": _str_or_none(
                        item.get("publishedDate") or item.get("published_date")
                    ),
                    "score": _number_or_none(item.get("score")),
                }
            )
            if len(results) >= request.num_results:
                break
        return results


class TavilyAdapter(BaseAdapter):
    provider = "tavily"
    url = "https://api.tavily.com/search"
    managed_keys = frozenset(
        {
            "query",
            "max_results",
            "topic",
            "time_range",
            "include_domains",
            "exclude_domains",
            "include_raw_content",
        }
    )
    quota_statuses = (432, 433)
    server_statuses = (434,)
    _topic_map = {"general": "general", "news": "news", "finance": "finance"}

    def supports(self, request: SearchRequest) -> bool:
        return request.category in self._topic_map

    def _build_payload(self, request: SearchRequest, now: float) -> dict[str, Any]:
        payload: dict[str, Any] = dict(self.service.options)
        payload["query"] = request.query
        payload["max_results"] = request.num_results
        payload["topic"] = self._topic_map[request.category]
        if request.recency:
            payload["time_range"] = request.recency
        if request.include_domains:
            payload["include_domains"] = list(request.include_domains)
        if request.exclude_domains:
            payload["exclude_domains"] = list(request.exclude_domains)
        if request.include_content:
            payload["include_raw_content"] = True
        return payload

    def search(self, request: SearchRequest, now: float) -> list[dict[str, Any]]:
        payload = self._build_payload(request, now)
        headers = {
            "Authorization": f"Bearer {self.service.api_key}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        data = self._post(payload, headers)
        raw_results = data.get("results")
        if not isinstance(raw_results, list):
            raw_results = []

        results: list[dict[str, Any]] = []
        for item in raw_results:
            if not isinstance(item, dict):
                continue
            raw_content = item.get("raw_content")
            content = raw_content if isinstance(raw_content, str) else None
            results.append(
                {
                    "title": str(item.get("title") or ""),
                    "url": str(item.get("url") or ""),
                    "snippet": str(item.get("content") or ""),
                    "content": content if request.include_content else None,
                    "published_date": _str_or_none(item.get("published_date")),
                    "score": _number_or_none(item.get("score")),
                }
            )
            if len(results) >= request.num_results:
                break
        return results


ADAPTER_CLASSES: dict[str, type[BaseAdapter]] = {
    "exa": ExaAdapter,
    "tavily": TavilyAdapter,
}


# ---------------------------------------------------------------------------
# Configuration loading and validation
# ---------------------------------------------------------------------------

_ENV_PATTERN = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")


def _is_number(value: Any) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
    )


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _expand_env(value: str, label: str, field_name: str, errors: list[str]) -> str:
    def replace(match: re.Match[str]) -> str:
        name = match.group(1)
        env_value = os.environ.get(name)
        if env_value is None or env_value == "":
            errors.append(
                f"{label}: {field_name} references undefined or empty environment variable {name}"
            )
            return ""
        return env_value

    return _ENV_PATTERN.sub(replace, value)


def load_config(path: Path | None = None) -> Config:
    config_path = path or default_config_path()
    try:
        raw_text = config_path.read_text(encoding="utf-8")
    except FileNotFoundError as exc:
        raise ConfigError([f"configuration file not found: {config_path}"]) from exc
    except OSError as exc:
        raise ConfigError(
            [f"cannot read configuration file {config_path}: {exc}"]
        ) from exc

    try:
        data = json.loads(raw_text)
    except ValueError as exc:
        raise ConfigError([f"invalid JSON in {config_path}: {exc}"]) from exc

    if not isinstance(data, dict):
        raise ConfigError(["top level must be a JSON object"])

    errors: list[str] = []
    allowed_top = {"defaults", "services"}
    for key in sorted(set(data) - allowed_top):
        errors.append(f"unknown top-level field: {key}")

    timeout_seconds = DEFAULT_TIMEOUT_SECONDS
    max_attempts = DEFAULT_MAX_ATTEMPTS
    breaker_values = {
        "failure_threshold": 3,
        "cooldown_seconds": 60.0,
        "quota_cooldown_seconds": 21600.0,
        "backoff_max_seconds": 3600.0,
        "half_open_probe_lease_seconds": 30.0,
    }

    defaults = data.get("defaults", {})
    if defaults is not None:
        if not isinstance(defaults, dict):
            errors.append("defaults must be an object")
        else:
            allowed_defaults = {"timeout_seconds", "max_attempts", "breaker"}
            for key in sorted(set(defaults) - allowed_defaults):
                errors.append(f"defaults: unknown field: {key}")

            if "timeout_seconds" in defaults:
                value = defaults["timeout_seconds"]
                if _is_number(value) and value > 0:
                    timeout_seconds = float(value)
                else:
                    errors.append(
                        "defaults.timeout_seconds must be a positive number"
                    )

            if "max_attempts" in defaults:
                value = defaults["max_attempts"]
                if _is_int(value) and value >= 1:
                    max_attempts = value
                else:
                    errors.append(
                        "defaults.max_attempts must be a positive integer"
                    )

            if "breaker" in defaults:
                breaker_raw = defaults["breaker"]
                if not isinstance(breaker_raw, dict):
                    errors.append("defaults.breaker must be an object")
                else:
                    allowed_breaker = set(breaker_values)
                    for key in sorted(set(breaker_raw) - allowed_breaker):
                        errors.append(f"defaults.breaker: unknown field: {key}")
                    for key in breaker_values:
                        if key not in breaker_raw:
                            continue
                        value = breaker_raw[key]
                        if key == "failure_threshold":
                            if _is_int(value) and value >= 1:
                                breaker_values[key] = value
                            else:
                                errors.append(
                                    "defaults.breaker.failure_threshold must be a positive integer"
                                )
                        else:
                            if _is_number(value) and value > 0:
                                breaker_values[key] = float(value)
                            else:
                                errors.append(
                                    f"defaults.breaker.{key} must be a positive number"
                                )

    services_raw = data.get("services")
    services: list[ServiceConfig] = []
    seen_ids: set[str] = set()

    if not isinstance(services_raw, list) or not services_raw:
        errors.append("services must be a non-empty list")
        services_raw = []

    allowed_service = {
        "id",
        "provider",
        "weight",
        "max_concurrency",
        "credentials",
        "options",
    }

    for index, item in enumerate(services_raw):
        prefix = f"services[{index}]"
        if not isinstance(item, dict):
            errors.append(f"{prefix}: must be an object")
            continue

        service_id = item.get("id")
        label = prefix
        if isinstance(service_id, str) and service_id.strip():
            label = f"service {service_id!r}"
        else:
            errors.append(f"{prefix}: id must be a non-empty string")
            service_id = None

        if service_id is not None:
            if service_id in seen_ids:
                errors.append(f"{label}: duplicate id")
            else:
                seen_ids.add(service_id)

        for key in sorted(set(item) - allowed_service):
            errors.append(f"{label}: unknown field: {key}")

        provider = item.get("provider")
        if not isinstance(provider, str) or provider not in ADAPTER_CLASSES:
            errors.append(
                f"{label}: provider must be one of: {', '.join(sorted(ADAPTER_CLASSES))}"
            )
            provider = None

        weight = 1.0
        if "weight" in item:
            value = item["weight"]
            if _is_number(value) and value > 0:
                weight = float(value)
            else:
                errors.append(f"{label}: weight must be a positive number")

        max_concurrency = 1
        if "max_concurrency" in item:
            value = item["max_concurrency"]
            if _is_int(value) and value >= 1:
                max_concurrency = value
            else:
                errors.append(
                    f"{label}: max_concurrency must be a positive integer"
                )

        api_key: str | None = None
        credentials = item.get("credentials")
        if not isinstance(credentials, dict):
            errors.append(f"{label}: credentials must be an object")
        else:
            for key in sorted(set(credentials) - {"api_key"}):
                errors.append(f"{label}: credentials: unknown field: {key}")
            raw_key = credentials.get("api_key")
            if not isinstance(raw_key, str) or not raw_key.strip():
                errors.append(f"{label}: credentials.api_key must be a non-empty string")
            else:
                expanded = _expand_env(
                    raw_key, label, "credentials.api_key", errors
                )
                if expanded.strip():
                    api_key = expanded

        options: dict[str, Any] = {}
        if "options" in item:
            raw_options = item["options"]
            if not isinstance(raw_options, dict):
                errors.append(f"{label}: options must be an object")
            else:
                options = dict(raw_options)
                if provider is not None:
                    managed = ADAPTER_CLASSES[provider].managed_keys
                    bad = sorted(set(options) & managed)
                    if bad:
                        errors.append(
                            f"{label}: options may not set managed field(s): {', '.join(bad)}"
                        )

        if (
            service_id is not None
            and provider is not None
            and api_key is not None
        ):
            services.append(
                ServiceConfig(
                    id=service_id,
                    provider=provider,
                    weight=weight,
                    max_concurrency=max_concurrency,
                    api_key=api_key,
                    options=options,
                )
            )

    if errors:
        raise ConfigError(errors)

    return Config(
        services=tuple(services),
        timeout_seconds=timeout_seconds,
        max_attempts=max_attempts,
        breaker=BreakerSettings(**breaker_values),
    )


# ---------------------------------------------------------------------------
# Persistent circuit breaker
# ---------------------------------------------------------------------------


def _new_breaker_record() -> dict[str, Any]:
    return {
        "state": "closed",
        "consecutive_failures": 0,
        "open_until": 0.0,
        "backoff_level": 0,
        "probe_lease_until": 0.0,
        "last_error_type": None,
        "last_success_at": None,
        "last_failure_at": None,
    }


def _iso_time(value: Any) -> str | None:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return None
    try:
        return datetime.fromtimestamp(value, tz=timezone.utc).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        )
    except (OverflowError, OSError, ValueError):
        return None


class BreakerStore:
    """Circuit breaker state persisted in a shared JSON file."""

    def __init__(self, directory: Path, settings: BreakerSettings):
        self.directory = directory
        self.directory.mkdir(parents=True, exist_ok=True)
        self.path = self.directory / "breaker.json"
        self.lock_path = self.directory / "breaker.lock"
        self.settings = settings

    @contextlib.contextmanager
    def _locked(self):
        self.directory.mkdir(parents=True, exist_ok=True)
        with open(self.lock_path, "a+") as lock_file:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)

    def _read_unlocked(self) -> dict[str, Any]:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {"services": {}}
        if not isinstance(data, dict) or not isinstance(data.get("services"), dict):
            return {"services": {}}
        return data

    def _write_unlocked(self, state: dict[str, Any]) -> None:
        fd, tmp_name = tempfile.mkstemp(
            dir=self.directory, prefix=".breaker-", suffix=".tmp"
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(state, handle, indent=2, sort_keys=True)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_name, self.path)
        finally:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(tmp_name)

    @staticmethod
    def _record(services: dict[str, Any], service_id: str) -> dict[str, Any] | None:
        record = services.get(service_id)
        return record if isinstance(record, dict) else None

    def is_open_blocked(self, service_id: str, now: float) -> bool:
        """True while the service is in an open cooldown (no attempt allowed)."""
        with self._locked():
            services = self._read_unlocked()["services"]
            record = self._record(services, service_id)
            if record is None:
                return False
            if record.get("state") != "open":
                return False
            return now < float(record.get("open_until") or 0.0)

    def try_enter(self, service_id: str, now: float) -> tuple[bool, bool]:
        """Ask whether the service may be called now.

        Returns (allowed, is_probe). For an open service whose cooldown has
        elapsed, or a half-open service whose probe lease has expired, this
        atomically acquires the probe lease.
        """
        with self._locked():
            state = self._read_unlocked()
            services = state["services"]
            record = self._record(services, service_id)
            if record is None:
                return True, False

            current = record.get("state") or "closed"
            if current == "closed":
                return True, False
            if current == "open":
                if now >= float(record.get("open_until") or 0.0):
                    record["state"] = "half_open"
                    record["probe_lease_until"] = (
                        now + self.settings.half_open_probe_lease_seconds
                    )
                    services[service_id] = record
                    self._write_unlocked(state)
                    return True, True
                return False, False
            if current == "half_open":
                if now >= float(record.get("probe_lease_until") or 0.0):
                    record["probe_lease_until"] = (
                        now + self.settings.half_open_probe_lease_seconds
                    )
                    services[service_id] = record
                    self._write_unlocked(state)
                    return True, True
                return False, False
            return True, False

    def record_success(self, service_id: str, now: float) -> None:
        with self._locked():
            state = self._read_unlocked()
            services = state["services"]
            record = self._record(services, service_id)
            if record is None:
                record = _new_breaker_record()
            record["state"] = "closed"
            record["consecutive_failures"] = 0
            record["open_until"] = 0.0
            record["backoff_level"] = 0
            record["probe_lease_until"] = 0.0
            record["last_success_at"] = now
            services[service_id] = record
            self._write_unlocked(state)

    def record_failure(
        self,
        service_id: str,
        now: float,
        error_type: str,
        retry_after: float | None = None,
    ) -> None:
        with self._locked():
            state = self._read_unlocked()
            services = state["services"]
            record = self._record(services, service_id)
            if record is None:
                record = _new_breaker_record()

            was_half_open = record.get("state") == "half_open"
            consecutive = int(record.get("consecutive_failures") or 0) + 1
            record["consecutive_failures"] = consecutive
            record["last_error_type"] = error_type
            record["last_failure_at"] = now
            record["probe_lease_until"] = 0.0

            level = int(record.get("backoff_level") or 0)

            if error_type in (AUTH_ERROR, QUOTA_EXCEEDED):
                duration = self.settings.quota_cooldown_seconds
                if retry_after is not None:
                    duration = max(duration, retry_after)
                record["state"] = "open"
                record["open_until"] = now + duration
                record["backoff_level"] = level + 1
            elif was_half_open or consecutive >= self.settings.failure_threshold:
                duration = min(
                    self.settings.cooldown_seconds * (2**level),
                    self.settings.backoff_max_seconds,
                )
                if retry_after is not None and error_type == RATE_LIMITED:
                    duration = max(duration, retry_after)
                record["state"] = "open"
                record["open_until"] = now + duration
                record["backoff_level"] = level + 1

            services[service_id] = record
            self._write_unlocked(state)

    def release_probe(self, service_id: str, now: float) -> None:
        """Drop a half-open probe lease without counting a failure."""
        with self._locked():
            state = self._read_unlocked()
            services = state["services"]
            record = self._record(services, service_id)
            if record is None or record.get("state") != "half_open":
                return
            record["state"] = "open"
            record["probe_lease_until"] = 0.0
            record["open_until"] = now
            services[service_id] = record
            self._write_unlocked(state)

    def snapshot(
        self, service_ids: list[str], now: float | None = None
    ) -> list[dict[str, Any]]:
        if now is None:
            now = time.time()
        with self._locked():
            services = self._read_unlocked()["services"]
            entries: list[dict[str, Any]] = []
            for service_id in service_ids:
                record = self._record(services, service_id) or {}
                raw_state = record.get("state") or "closed"
                open_until = float(record.get("open_until") or 0.0)
                if raw_state == "open" and now >= open_until:
                    display_state = "half_open"
                    remaining = 0.0
                elif raw_state == "open":
                    display_state = "open"
                    remaining = max(0.0, open_until - now)
                else:
                    display_state = raw_state
                    remaining = 0.0
                entries.append(
                    {
                        "id": service_id,
                        "state": display_state,
                        "consecutive_failures": int(
                            record.get("consecutive_failures") or 0
                        ),
                        "cooldown_remaining_seconds": round(remaining, 3),
                        "last_error_type": record.get("last_error_type"),
                        "last_success_at": _iso_time(record.get("last_success_at")),
                        "last_failure_at": _iso_time(record.get("last_failure_at")),
                    }
                )
            return entries

    def reset(self, service_id: str | None = None) -> None:
        with self._locked():
            state = self._read_unlocked()
            services = state["services"]
            if service_id is None:
                services.clear()
            else:
                services.pop(service_id, None)
            state["services"] = services
            self._write_unlocked(state)


# ---------------------------------------------------------------------------
# Per-service concurrency slots (in-process + cross-process via flock)
# ---------------------------------------------------------------------------


class SlotHandle:
    def __init__(self, file_handle):
        self._file_handle = file_handle
        self._released = False

    def release(self) -> None:
        if self._released:
            return
        self._released = True
        try:
            fcntl.flock(self._file_handle.fileno(), fcntl.LOCK_UN)
        finally:
            self._file_handle.close()


class SlotManager:
    def __init__(self, directory: Path):
        self.directory = directory / "locks"
        self.directory.mkdir(parents=True, exist_ok=True)

    def try_acquire(self, service_id: str, max_concurrency: int) -> SlotHandle | None:
        name = urllib.parse.quote(service_id, safe="")
        for slot in range(max_concurrency):
            lock_path = self.directory / f"{name}.{slot}.lock"
            handle = open(lock_path, "a+")
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                handle.close()
                continue
            return SlotHandle(handle)
        return None


# ---------------------------------------------------------------------------
# Router: weighted selection, failover, concurrency, breakers
# ---------------------------------------------------------------------------


def _debug(message: str) -> None:
    if os.environ.get("WEB_SEARCH_DEBUG"):
        sys.stderr.write(f"[web-search] {message}\n")


class Router:
    def __init__(
        self,
        services: tuple[ServiceConfig, ...],
        adapters: dict[str, BaseAdapter],
        max_attempts: int,
        breaker: BreakerStore,
        slots: SlotManager,
        rng: random.Random | None = None,
    ):
        self.services = services
        self.adapters = adapters
        self.max_attempts = max_attempts
        self.breaker = breaker
        self.slots = slots
        self._rng = rng or random.Random()
        self._rng_lock = threading.Lock()

    def _pick_weighted(self, candidates: list[ServiceConfig]) -> ServiceConfig:
        with self._rng_lock:
            total = sum(service.weight for service in candidates)
            target = self._rng.random() * total
        upto = 0.0
        for service in candidates:
            upto += service.weight
            if upto >= target:
                return service
        return candidates[-1]

    def search_query(self, request: SearchRequest) -> dict[str, Any]:
        result: dict[str, Any] = {
            "query": request.query,
            "ok": False,
            "error": None,
            "service_id": None,
            "provider": None,
            "results": [],
        }

        capable = [
            service
            for service in self.services
            if self.adapters[service.id].supports(request)
        ]
        if not capable:
            result["error"] = {
                "type": INVALID_REQUEST,
                "message": "no configured service supports the requested constraints",
            }
            return result

        attempted: set[str] = set()
        remaining_attempts = self.max_attempts
        last_error: SearchError | None = None

        while remaining_attempts > 0:
            now = time.time()
            candidates = [
                service
                for service in capable
                if service.id not in attempted
                and not self.breaker.is_open_blocked(service.id, now)
            ]
            if not candidates:
                break

            chosen: ServiceConfig | None = None
            handle: SlotHandle | None = None
            contention = False
            pool = list(candidates)

            while pool:
                service = self._pick_weighted(pool)
                slot_handle = self.slots.try_acquire(
                    service.id, service.max_concurrency
                )
                if slot_handle is None:
                    contention = True
                    pool.remove(service)
                    continue
                allowed, is_probe = self.breaker.try_enter(service.id, time.time())
                if not allowed:
                    slot_handle.release()
                    contention = True
                    pool.remove(service)
                    continue
                chosen = service
                handle = slot_handle
                break

            if chosen is None or handle is None:
                if contention:
                    time.sleep(0.02)
                    continue
                break

            started = time.monotonic()
            try:
                results = self.adapters[chosen.id].search(request, time.time())
                self.breaker.record_success(chosen.id, time.time())
                result.update(
                    ok=True,
                    service_id=chosen.id,
                    provider=chosen.provider,
                    results=results,
                )
                _debug(
                    f"query={request.query!r} service={chosen.id} provider={chosen.provider} "
                    f"outcome=success duration_ms={int((time.monotonic() - started) * 1000)}"
                )
                return result
            except SearchError as exc:
                duration_ms = int((time.monotonic() - started) * 1000)
                if exc.type == INVALID_REQUEST:
                    self.breaker.release_probe(chosen.id, time.time())
                    result["error"] = {"type": exc.type, "message": exc.message}
                    _debug(
                        f"query={request.query!r} service={chosen.id} provider={chosen.provider} "
                        f"outcome=error error={exc.type} duration_ms={duration_ms}"
                    )
                    return result
                self.breaker.record_failure(
                    chosen.id, time.time(), exc.type, exc.retry_after
                )
                attempted.add(chosen.id)
                remaining_attempts -= 1
                last_error = exc
                _debug(
                    f"query={request.query!r} service={chosen.id} provider={chosen.provider} "
                    f"outcome=error error={exc.type} duration_ms={duration_ms}"
                )
            finally:
                handle.release()

        if last_error is not None:
            message = (
                "no eligible service succeeded or is currently available "
                f"(last error: {last_error.type}: {last_error.message})"
            )
        else:
            message = "no eligible service is currently available"
        result["error"] = {"type": NO_HEALTHY_SERVICE, "message": message}
        return result

    def search_many(self, requests: list[SearchRequest]) -> list[dict[str, Any]]:
        if not requests:
            return []
        total_slots = sum(service.max_concurrency for service in self.services)
        workers = max(1, min(len(requests), total_slots))
        if len(requests) == 1:
            return [self.search_query(requests[0])]
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
            futures = [pool.submit(self.search_query, request) for request in requests]
            return [future.result() for future in futures]


def create_router(
    config: Config,
    transport: Callable[..., tuple[int, dict[str, str], bytes]] | None = None,
    rng: random.Random | None = None,
    state_directory: Path | None = None,
) -> Router:
    transport = transport or http_post
    directory = state_directory or default_state_dir()
    breaker = BreakerStore(directory, config.breaker)
    slots = SlotManager(directory)
    adapters = {
        service.id: ADAPTER_CLASSES[service.provider](
            service, transport=transport, timeout=config.timeout_seconds
        )
        for service in config.services
    }
    return Router(
        services=config.services,
        adapters=adapters,
        max_attempts=config.max_attempts,
        breaker=breaker,
        slots=slots,
        rng=rng,
    )


# ---------------------------------------------------------------------------
# Output helpers
# ---------------------------------------------------------------------------


def _build_output(query_results: list[dict[str, Any]]) -> dict[str, Any]:
    any_ok = any(entry["ok"] for entry in query_results)
    all_ok = all(entry["ok"] for entry in query_results)
    output: dict[str, Any] = {
        "ok": any_ok,
        "partial": any_ok and not all_ok,
        "queries": query_results,
    }
    if not any_ok and query_results:
        errors = [entry["error"] for entry in query_results if entry.get("error")]
        types = {error["type"] for error in errors}
        if len(types) == 1 and errors:
            output["error"] = {
                "type": errors[0]["type"],
                "message": "; ".join(error["message"] for error in errors)[:1000],
            }
        elif errors:
            output["error"] = {
                "type": "AllQueriesFailed",
                "message": "; ".join(
                    f"{error['type']}: {error['message']}" for error in errors
                )[:1000],
            }
    return output


def _print_json(value: Any) -> None:
    sys.stdout.write(json.dumps(value, ensure_ascii=False, indent=2) + "\n")


# ---------------------------------------------------------------------------
# CLI commands
# ---------------------------------------------------------------------------


def _cmd_search(args: argparse.Namespace, parser: argparse.ArgumentParser) -> int:
    if args.num_results < 1:
        parser.error("--num-results must be between 1 and 20")
    num_results = min(args.num_results, MAX_NUM_RESULTS)

    if args.query is not None:
        queries = [args.query]
    else:
        queries = list(args.queries or [])
    if not queries:
        parser.error("at least one query is required")
    for query in queries:
        if not query.strip():
            parser.error("query must not be empty")

    try:
        config = load_config()
    except ConfigError as exc:
        for message in exc.errors:
            sys.stderr.write(f"web-search: {message}\n")
        return 2

    router = create_router(config)
    requests = [
        SearchRequest(
            query=query,
            num_results=num_results,
            include_content=args.include_content,
            recency=args.recency,
            include_domains=tuple(args.include_domain or ()),
            exclude_domains=tuple(args.exclude_domain or ()),
            category=args.category,
        )
        for query in queries
    ]
    results = router.search_many(requests)
    output = _build_output(results)
    _print_json(output)
    return 0 if output["ok"] else 1


def _cmd_status(args: argparse.Namespace) -> int:
    try:
        config = load_config()
    except ConfigError as exc:
        for message in exc.errors:
            sys.stderr.write(f"web-search: {message}\n")
        return 2

    store = BreakerStore(default_state_dir(), config.breaker)
    snapshot = store.snapshot([service.id for service in config.services])
    _print_json({"services": snapshot})
    return 0


def _cmd_reset_breaker(args: argparse.Namespace) -> int:
    store = BreakerStore(default_state_dir(), BreakerSettings())
    store.reset(args.service)
    _print_json({"ok": True, "reset": args.service or "all"})
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="web_search.py",
        description=(
            "Search the web through the configured search service accounts. "
            "Output is a single JSON document on stdout."
        ),
        epilog=(
            "Exit codes: 0 when at least one query succeeded; "
            "1 when every query failed; "
            "2 for invalid arguments or configuration."
        ),
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    search_parser = subparsers.add_parser(
        "search",
        help="Run one or more web search queries.",
        description=(
            "Run one or more web search queries. Multiple queries run "
            "concurrently and are returned in the order given."
        ),
        epilog=(
            "Exit codes: 0 when at least one query succeeded; "
            "1 when every query failed; "
            "2 for invalid arguments or configuration."
        ),
    )
    query_group = search_parser.add_mutually_exclusive_group(required=True)
    query_group.add_argument("--query", metavar="TEXT", help="A single search query.")
    query_group.add_argument(
        "--queries",
        nargs="+",
        metavar="TEXT",
        help="Several queries, run concurrently; results are returned in order.",
    )
    search_parser.add_argument(
        "--num-results",
        type=int,
        default=DEFAULT_NUM_RESULTS,
        metavar="N",
        help=(
            "Number of results per query, 1 to 20; default 10. "
            "Values above 20 are clamped to 20."
        ),
    )
    search_parser.add_argument(
        "--include-content",
        action="store_true",
        help="Include page text when the provider returns it.",
    )
    search_parser.add_argument(
        "--recency",
        choices=list(RECENCY_DAYS),
        help="Only include recent results.",
    )
    search_parser.add_argument(
        "--include-domain",
        action="append",
        default=[],
        metavar="DOMAIN",
        help="Restrict results to this domain; repeatable.",
    )
    search_parser.add_argument(
        "--exclude-domain",
        action="append",
        default=[],
        metavar="DOMAIN",
        help="Exclude this domain from results; repeatable.",
    )
    search_parser.add_argument(
        "--category",
        choices=list(CATEGORIES),
        default="general",
        help="Result category; default general.",
    )

    subparsers.add_parser(
        "status",
        help="Show each configured service and its circuit state.",
        description="Show each configured service and its circuit state.",
    )
    reset_parser = subparsers.add_parser(
        "reset-breaker",
        help="Clear circuit-breaker records.",
        description="Clear circuit-breaker records for all services or one service.",
    )
    reset_parser.add_argument(
        "--service",
        metavar="ID",
        help="Only reset the circuit record for this service id.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command == "search":
        return _cmd_search(args, parser)
    if args.command == "status":
        return _cmd_status(args)
    if args.command == "reset-breaker":
        return _cmd_reset_breaker(args)
    parser.error("unknown command")
    return 2


if __name__ == "__main__":
    sys.exit(main())
