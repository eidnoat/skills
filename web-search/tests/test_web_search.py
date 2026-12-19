#!/usr/bin/env python3
"""Tests for web-search/scripts/web_search.py (stdlib unittest only).

Online tests run only when EXA_API_KEY / TAVILY_API_KEY are available from
web-search/.env (or the process environment). Without keys, those tests are
skipped and the reason is printed in the test output.
"""

from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
import random
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

PROJECT_DIR = Path(__file__).resolve().parent.parent
SCRIPT_PATH = PROJECT_DIR / "scripts" / "web_search.py"
EXAMPLE_CONFIG = PROJECT_DIR / "references" / "config.json.example"
ENV_FILE = PROJECT_DIR / ".env"

_SPEC = importlib.util.spec_from_file_location("web_search", SCRIPT_PATH)
ws = importlib.util.module_from_spec(_SPEC)
sys.modules["web_search"] = ws
_SPEC.loader.exec_module(ws)


# ---------------------------------------------------------------------------
# Online test configuration (.env loading, never echoes values)
# ---------------------------------------------------------------------------


def _load_dotenv(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return values
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export ") :].strip()
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        if key:
            values[key] = value
    return values


def _online_key(name: str) -> str | None:
    value = DOTENV.get(name) or os.environ.get(name)
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


DOTENV = _load_dotenv(ENV_FILE)
ONLINE_KEYS = {
    "exa": _online_key("EXA_API_KEY"),
    "tavily": _online_key("TAVILY_API_KEY"),
}
ONLINE_AVAILABLE = [name for name, value in ONLINE_KEYS.items() if value]
ONLINE_SOURCE = (
    "web-search/.env"
    if any((DOTENV.get("EXA_API_KEY"), DOTENV.get("TAVILY_API_KEY")))
    else "environment"
)


def setUpModule() -> None:
    if ONLINE_AVAILABLE:
        print(
            "\n[web-search tests] online tests ENABLED for: "
            f"{', '.join(ONLINE_AVAILABLE)} (keys loaded from {ONLINE_SOURCE})"
        )
    else:
        print(
            "\n[web-search tests] online tests SKIPPED: no EXA_API_KEY or "
            f"TAVILY_API_KEY found in {ENV_FILE} or the environment"
        )


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def json_response(status: int, obj=None, headers=None):
    return (
        status,
        headers if headers is not None else {"content-type": "application/json"},
        json.dumps(obj if obj is not None else {}).encode("utf-8"),
    )


def exa_ok(results=None):
    if results is None:
        results = [
            {
                "title": "T",
                "url": "https://e.com",
                "text": "body text",
                "summary": "sum",
                "publishedDate": "2024-01-01",
                "score": 0.9,
            }
        ]
    return json_response(200, {"results": results})


def tavily_ok(results=None):
    if results is None:
        results = [
            {
                "title": "TT",
                "url": "https://t.com",
                "content": "snippet",
                "raw_content": "raw",
                "score": 0.5,
            }
        ]
    return json_response(200, {"results": results})


def make_service(
    sid: str,
    provider: str,
    weight: float = 1.0,
    max_concurrency: int = 1,
    key: str = "k",
    options: dict | None = None,
) -> "ws.ServiceConfig":
    return ws.ServiceConfig(
        id=sid,
        provider=provider,
        weight=weight,
        max_concurrency=max_concurrency,
        api_key=key,
        options=dict(options) if options else {},
    )


def make_config(services, max_attempts: int = 3, breaker=None, timeout: float = 5.0):
    return ws.Config(
        services=tuple(services),
        timeout_seconds=timeout,
        max_attempts=max_attempts,
        breaker=breaker if breaker is not None else ws.BreakerSettings(),
    )


class FakeTransport:
    def __init__(self, handler):
        self.handler = handler
        self.calls: list[dict] = []
        self.lock = threading.Lock()

    def __call__(self, url, headers, payload, timeout):
        with self.lock:
            self.calls.append(
                {
                    "url": url,
                    "headers": dict(headers),
                    "payload": json.loads(json.dumps(payload)),
                    "timeout": timeout,
                }
            )
        return self.handler(url, headers, payload)


@contextlib.contextmanager
def patched_env(**updates):
    saved = {key: os.environ.get(key) for key in updates}
    try:
        for key, value in updates.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        yield
    finally:
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def temp_dir(testcase: unittest.TestCase) -> Path:
    tmp = Path(tempfile.mkdtemp(prefix="web-search-test-"))
    testcase.addCleanup(shutil.rmtree, tmp, True)
    return tmp


# ---------------------------------------------------------------------------
# Config validation
# ---------------------------------------------------------------------------


class ConfigTests(unittest.TestCase):
    def setUp(self):
        self.tmp = temp_dir(self)

    def write_config(self, data) -> Path:
        path = self.tmp / "config.json"
        path.write_text(json.dumps(data), encoding="utf-8")
        return path

    def test_example_config_loads_with_env_expansion(self):
        with patched_env(
            EXA_API_KEY_MAIN="k1",
            EXA_API_KEY_BACKUP="k2",
            TAVILY_API_KEY="k3",
        ):
            cfg = ws.load_config(EXAMPLE_CONFIG)
        self.assertEqual(
            [service.id for service in cfg.services],
            ["exa-main", "exa-backup", "tavily-main"],
        )
        self.assertEqual(cfg.services[0].api_key, "k1")
        self.assertEqual(cfg.services[0].weight, 50.0)
        self.assertEqual(cfg.services[0].max_concurrency, 2)
        self.assertEqual(cfg.services[0].options, {"type": "auto"})
        self.assertEqual(cfg.services[1].api_key, "k2")
        self.assertEqual(cfg.services[1].max_concurrency, 1)
        self.assertEqual(cfg.services[2].api_key, "k3")
        self.assertEqual(cfg.services[2].options, {"search_depth": "basic"})
        self.assertEqual(cfg.timeout_seconds, 15.0)
        self.assertEqual(cfg.max_attempts, 3)
        self.assertEqual(cfg.breaker.failure_threshold, 3)
        self.assertEqual(cfg.breaker.cooldown_seconds, 60.0)
        self.assertEqual(cfg.breaker.quota_cooldown_seconds, 21600.0)
        self.assertEqual(cfg.breaker.backoff_max_seconds, 3600.0)
        self.assertEqual(cfg.breaker.half_open_probe_lease_seconds, 30.0)

    def test_defaults_when_omitted_and_literal_key(self):
        path = self.write_config(
            {
                "services": [
                    {"id": "a", "provider": "exa", "credentials": {"api_key": "x"}}
                ]
            }
        )
        cfg = ws.load_config(path)
        self.assertEqual(cfg.timeout_seconds, 15.0)
        self.assertEqual(cfg.max_attempts, 3)
        self.assertEqual(cfg.services[0].weight, 1.0)
        self.assertEqual(cfg.services[0].max_concurrency, 1)
        self.assertEqual(cfg.services[0].api_key, "x")
        self.assertEqual(cfg.services[0].options, {})

    def test_env_expansion_multiple_placeholders_and_undefined(self):
        path = self.write_config(
            {
                "services": [
                    {
                        "id": "a",
                        "provider": "exa",
                        "credentials": {"api_key": "${A_PART}-${B_PART}-${MISSING_PART}"},
                    }
                ]
            }
        )
        with patched_env(A_PART="one", B_PART="two", MISSING_PART=None):
            with self.assertRaises(ws.ConfigError) as ctx:
                ws.load_config(path)
        joined = " ".join(ctx.exception.errors)
        self.assertIn("service 'a'", joined)
        self.assertIn("credentials.api_key", joined)
        self.assertIn("MISSING_PART", joined)

    def test_env_expansion_combined_values(self):
        path = self.write_config(
            {
                "services": [
                    {
                        "id": "a",
                        "provider": "exa",
                        "credentials": {"api_key": "prefix-${A_PART}-${B_PART}"},
                    }
                ]
            }
        )
        with patched_env(A_PART="one", B_PART="two"):
            cfg = ws.load_config(path)
        self.assertEqual(cfg.services[0].api_key, "prefix-one-two")

    def test_empty_env_value_is_reported(self):
        path = self.write_config(
            {
                "services": [
                    {
                        "id": "a",
                        "provider": "exa",
                        "credentials": {"api_key": "${EMPTY_PART}"},
                    }
                ]
            }
        )
        with patched_env(EMPTY_PART=""):
            with self.assertRaises(ws.ConfigError) as ctx:
                ws.load_config(path)
        self.assertIn("EMPTY_PART", " ".join(ctx.exception.errors))

    def test_literal_key_without_placeholder_passes_through(self):
        path = self.write_config(
            {
                "services": [
                    {
                        "id": "a",
                        "provider": "exa",
                        "credentials": {"api_key": "literal$not-a-placeholder"},
                    }
                ]
            }
        )
        cfg = ws.load_config(path)
        self.assertEqual(cfg.services[0].api_key, "literal$not-a-placeholder")

    def test_all_validation_errors_reported_together(self):
        path = self.write_config(
            {
                "extra": 1,
                "defaults": {
                    "timeout_seconds": -1,
                    "max_attempts": 0,
                    "wat": 1,
                    "breaker": {"failure_threshold": 0, "nope": 2},
                },
                "services": [
                    {
                        "id": "a",
                        "provider": "exa",
                        "weight": 0,
                        "max_concurrency": 0,
                        "credentials": {"api_key": "k"},
                        "enabled": True,
                    },
                    {"id": "a", "provider": "nope", "credentials": {}},
                    {
                        "id": "b",
                        "provider": "tavily",
                        "credentials": {"api_key": "k"},
                        "options": {"query": "x", "max_results": 3},
                    },
                ],
            }
        )
        with self.assertRaises(ws.ConfigError) as ctx:
            ws.load_config(path)
        joined = " | ".join(ctx.exception.errors)
        for needle in (
            "unknown top-level field: extra",
            "defaults: unknown field: wat",
            "defaults.timeout_seconds must be a positive number",
            "defaults.max_attempts must be a positive integer",
            "defaults.breaker: unknown field: nope",
            "defaults.breaker.failure_threshold must be a positive integer",
            "service 'a': unknown field: enabled",
            "duplicate id",
            "weight must be a positive number",
            "max_concurrency must be a positive integer",
            "provider must be one of",
            "credentials.api_key must be a non-empty string",
            "options may not set managed field(s): max_results, query",
        ):
            self.assertIn(needle, joined)

    def test_bad_field_types_in_defaults(self):
        path = self.write_config(
            {
                "defaults": {
                    "timeout_seconds": True,
                    "max_attempts": 1.5,
                    "breaker": [],
                },
                "services": [
                    {"id": "a", "provider": "exa", "credentials": {"api_key": "k"}}
                ],
            }
        )
        with self.assertRaises(ws.ConfigError) as ctx:
            ws.load_config(path)
        joined = " | ".join(ctx.exception.errors)
        self.assertIn("defaults.timeout_seconds", joined)
        self.assertIn("defaults.max_attempts", joined)
        self.assertIn("defaults.breaker must be an object", joined)

    def test_non_finite_numbers_rejected(self):
        path = self.tmp / "config.json"
        path.write_text(
            '{"defaults": {"timeout_seconds": NaN}, "services": [{"id": "a", '
            '"provider": "exa", "weight": Infinity, "credentials": {"api_key": "k"}}]}',
            encoding="utf-8",
        )
        with self.assertRaises(ws.ConfigError) as ctx:
            ws.load_config(path)
        joined = " | ".join(ctx.exception.errors)
        self.assertIn("defaults.timeout_seconds", joined)
        self.assertIn("weight must be a positive number", joined)

    def test_top_level_not_object(self):
        path = self.write_config([1, 2])
        with self.assertRaises(ws.ConfigError) as ctx:
            ws.load_config(path)
        self.assertEqual(ctx.exception.errors, ["top level must be a JSON object"])

    def test_defaults_null_is_allowed(self):
        path = self.write_config(
            {
                "defaults": None,
                "services": [
                    {"id": "a", "provider": "exa", "credentials": {"api_key": "k"}}
                ],
            }
        )
        cfg = ws.load_config(path)
        self.assertEqual(cfg.timeout_seconds, 15.0)

    def test_services_missing_or_empty_or_wrong_type(self):
        for payload in (
            {},
            {"services": []},
            {"services": "nope"},
            {"services": [123]},
        ):
            path = self.write_config(payload)
            with self.assertRaises(ws.ConfigError) as ctx:
                ws.load_config(path)
            if isinstance(payload.get("services"), list) and payload["services"]:
                self.assertIn("must be an object", " ".join(ctx.exception.errors))
            else:
                self.assertIn(
                    "services must be a non-empty list", " ".join(ctx.exception.errors)
                )

    def test_service_id_and_credentials_shape_errors(self):
        path = self.write_config(
            {
                "services": [
                    {"id": "", "provider": "exa", "credentials": {"api_key": "k"}},
                    {
                        "id": "a",
                        "provider": "exa",
                        "credentials": {"api_key": "  ", "other": 1},
                    },
                    {
                        "id": "b",
                        "provider": "exa",
                        "credentials": "not-an-object",
                    },
                    {
                        "id": "c",
                        "provider": "exa",
                        "credentials": {"api_key": "k"},
                        "options": [],
                    },
                ]
            }
        )
        with self.assertRaises(ws.ConfigError) as ctx:
            ws.load_config(path)
        joined = " | ".join(ctx.exception.errors)
        self.assertIn("services[0]: id must be a non-empty string", joined)
        self.assertIn("credentials: unknown field: other", joined)
        self.assertIn("credentials.api_key must be a non-empty string", joined)
        self.assertIn("service 'b': credentials must be an object", joined)
        self.assertIn("service 'c': options must be an object", joined)

    def test_weight_and_concurrency_type_errors(self):
        path = self.write_config(
            {
                "services": [
                    {
                        "id": "a",
                        "provider": "exa",
                        "weight": "heavy",
                        "max_concurrency": True,
                        "credentials": {"api_key": "k"},
                    },
                    {
                        "id": "b",
                        "provider": "exa",
                        "weight": 2.5,
                        "max_concurrency": 3,
                        "credentials": {"api_key": "k"},
                    },
                ]
            }
        )
        with self.assertRaises(ws.ConfigError) as ctx:
            ws.load_config(path)
        joined = " ".join(ctx.exception.errors)
        self.assertIn("service 'a': weight must be a positive number", joined)
        self.assertIn("service 'a': max_concurrency must be a positive integer", joined)

    def test_weight_and_concurrency_accept_valid_values(self):
        path = self.write_config(
            {
                "services": [
                    {
                        "id": "a",
                        "provider": "exa",
                        "weight": 2.5,
                        "max_concurrency": 3,
                        "credentials": {"api_key": "k"},
                    }
                ]
            }
        )
        cfg = ws.load_config(path)
        self.assertEqual(cfg.services[0].weight, 2.5)
        self.assertEqual(cfg.services[0].max_concurrency, 3)

    def test_invalid_provider_with_valid_options_skips_managed_check(self):
        path = self.write_config(
            {
                "services": [
                    {
                        "id": "a",
                        "provider": "bogus",
                        "credentials": {"api_key": "k"},
                        "options": {"query": "x"},
                    }
                ]
            }
        )
        with self.assertRaises(ws.ConfigError) as ctx:
            ws.load_config(path)
        joined = " ".join(ctx.exception.errors)
        self.assertIn("provider must be one of", joined)
        self.assertNotIn("managed field", joined)

    def test_missing_config_file(self):
        with self.assertRaises(ws.ConfigError) as ctx:
            ws.load_config(self.tmp / "missing.json")
        self.assertIn("configuration file not found", ctx.exception.errors[0])

    def test_config_path_is_directory(self):
        with self.assertRaises(ws.ConfigError) as ctx:
            ws.load_config(self.tmp)
        self.assertIn("cannot read configuration file", ctx.exception.errors[0])

    def test_invalid_json(self):
        path = self.tmp / "config.json"
        path.write_text("{bad", encoding="utf-8")
        with self.assertRaises(ws.ConfigError) as ctx:
            ws.load_config(path)
        self.assertIn("invalid JSON", ctx.exception.errors[0])

    def test_default_paths_use_home(self):
        with patched_env(HOME=str(self.tmp)):
            self.assertEqual(
                ws.default_config_path(),
                self.tmp / ".config" / "skills" / "web-search" / "config.json",
            )
            self.assertEqual(
                ws.default_state_dir(),
                self.tmp / ".cache" / "skills" / "web-search",
            )


# ---------------------------------------------------------------------------
# Persistent breaker
# ---------------------------------------------------------------------------


class BreakerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = temp_dir(self)
        self.settings = ws.BreakerSettings(
            failure_threshold=3,
            cooldown_seconds=60.0,
            quota_cooldown_seconds=21600.0,
            backoff_max_seconds=3600.0,
            half_open_probe_lease_seconds=30.0,
        )
        self.store = ws.BreakerStore(self.tmp, self.settings)

    def read_record(self, service_id: str) -> dict:
        with self.store._locked():
            return self.store._read_unlocked()["services"][service_id]

    def test_full_state_machine_and_doubling_cooldown(self):
        t = 1000.0
        self.store.record_failure("s", t, ws.RATE_LIMITED)
        self.store.record_failure("s", t + 1, ws.RATE_LIMITED)
        self.assertEqual(self.store.snapshot(["s"], now=t + 2)[0]["state"], "closed")
        self.store.record_failure("s", t + 2, ws.RATE_LIMITED)
        snap = self.store.snapshot(["s"], now=t + 2)[0]
        self.assertEqual(snap["state"], "open")
        self.assertEqual(snap["consecutive_failures"], 3)
        self.assertAlmostEqual(snap["cooldown_remaining_seconds"], 60.0)
        self.assertTrue(self.store.is_open_blocked("s", t + 30))
        self.assertFalse(self.store.try_enter("s", t + 30)[0])

        allowed, probe = self.store.try_enter("s", t + 62.0)
        self.assertTrue(allowed)
        self.assertTrue(probe)
        # lease held -> another probe denied
        self.assertFalse(self.store.try_enter("s", t + 63.0)[0])
        # half-open snapshot shown as half_open
        self.assertEqual(self.store.snapshot(["s"], now=t + 63.0)[0]["state"], "half_open")
        # probe failure -> reopen with doubled cooldown
        self.store.record_failure("s", t + 64.0, ws.NETWORK)
        snap = self.store.snapshot(["s"], now=t + 64.0)[0]
        self.assertEqual(snap["state"], "open")
        self.assertTrue(self.store.is_open_blocked("s", t + 64.0 + 100.0))
        self.assertFalse(self.store.is_open_blocked("s", t + 64.0 + 130.0))
        # second probe success closes and resets everything
        allowed, probe = self.store.try_enter("s", t + 64.0 + 130.0)
        self.assertTrue(allowed and probe)
        self.store.record_success("s", t + 200.0)
        snap = self.store.snapshot(["s"], now=t + 200.0)[0]
        self.assertEqual(snap["state"], "closed")
        self.assertEqual(snap["consecutive_failures"], 0)
        self.assertEqual(snap["cooldown_remaining_seconds"], 0.0)
        self.assertIsNotNone(snap["last_success_at"])
        self.assertEqual(snap["last_error_type"], ws.NETWORK)
        # persisted for a new store instance
        self.assertEqual(
            ws.BreakerStore(self.tmp, self.settings).snapshot(["s"], now=t + 200.0)[0]["state"],
            "closed",
        )

    def test_cooldown_caps_at_backoff_max(self):
        settings = ws.BreakerSettings(
            failure_threshold=1,
            cooldown_seconds=10.0,
            quota_cooldown_seconds=1000.0,
            backoff_max_seconds=100.0,
            half_open_probe_lease_seconds=30.0,
        )
        store = ws.BreakerStore(self.tmp, settings)
        t = 0.0
        store.record_failure("s", t, ws.SERVER_ERROR)
        durations = []
        for _ in range(6):
            rec = store._read_unlocked()["services"]["s"]
            durations.append(round(rec["open_until"] - t, 3))
            t = rec["open_until"] + 1.0
            self.assertTrue(store.try_enter("s", t)[0])
            store.record_failure("s", t, ws.SERVER_ERROR)
        self.assertEqual(durations[:5], [10.0, 20.0, 40.0, 80.0, 100.0])

    def test_quota_and_auth_open_immediately_with_long_cooldown(self):
        self.store.record_failure("q", 100.0, ws.QUOTA_EXCEEDED)
        rec = self.read_record("q")
        self.assertEqual(rec["state"], "open")
        self.assertAlmostEqual(rec["open_until"], 100.0 + 21600.0)
        self.store.record_failure("a", 100.0, ws.AUTH_ERROR, retry_after=50000.0)
        rec = self.read_record("a")
        self.assertEqual(rec["state"], "open")
        self.assertAlmostEqual(rec["open_until"], 100.0 + 50000.0)

    def test_rate_limit_respects_retry_after(self):
        settings = ws.BreakerSettings(
            failure_threshold=1, cooldown_seconds=60.0, backoff_max_seconds=100.0
        )
        store = ws.BreakerStore(self.tmp, settings)
        store.record_failure("s", 100.0, ws.RATE_LIMITED, retry_after=5000.0)
        rec = store._read_unlocked()["services"]["s"]
        self.assertAlmostEqual(rec["open_until"], 100.0 + 5000.0)

    def test_retry_after_ignored_for_non_rate_limit_errors(self):
        settings = ws.BreakerSettings(
            failure_threshold=1, cooldown_seconds=60.0, backoff_max_seconds=5000.0
        )
        store = ws.BreakerStore(self.tmp, settings)
        store.record_failure("s", 100.0, ws.NETWORK, retry_after=5000.0)
        rec = store._read_unlocked()["services"]["s"]
        self.assertAlmostEqual(rec["open_until"], 100.0 + 60.0)

    def test_below_threshold_failure_updates_counters(self):
        self.store.record_failure("s", 10.0, ws.TIMEOUT)
        rec = self.read_record("s")
        self.assertEqual(rec["state"], "closed")
        self.assertEqual(rec["consecutive_failures"], 1)
        self.assertEqual(rec["last_error_type"], ws.TIMEOUT)
        self.assertIsNotNone(rec["last_failure_at"])

    def test_try_enter_unknown_state_and_missing_record(self):
        self.assertEqual(self.store.try_enter("unknown", 1.0), (True, False))
        with self.store._locked():
            state = self.store._read_unlocked()
            rec = ws._new_breaker_record()
            rec["state"] = "something-weird"
            state["services"]["weird"] = rec
            self.store._write_unlocked(state)
        self.assertEqual(self.store.try_enter("weird", 1.0), (True, False))

    def test_half_open_lease_expiry_allows_new_probe(self):
        self.store.record_failure("s", 100.0, ws.QUOTA_EXCEEDED)
        with self.store._locked():
            state = self.store._read_unlocked()
            rec = state["services"]["s"]
            rec["open_until"] = 100.0
            rec["state"] = "half_open"
            rec["probe_lease_until"] = 200.0
            self.store._write_unlocked(state)
        self.assertFalse(self.store.try_enter("s", 150.0)[0])
        allowed, probe = self.store.try_enter("s", 250.0)
        self.assertTrue(allowed and probe)

    def test_release_probe_paths(self):
        self.store.release_probe("missing", 1.0)
        self.store.record_failure("s", 10.0, ws.QUOTA_EXCEEDED)
        self.store.release_probe("s", 11.0)  # open, not half_open -> noop
        self.assertEqual(self.read_record("s")["state"], "open")
        allowed, probe = self.store.try_enter("s", 11.0)
        self.assertFalse(allowed)  # quota cooldown still active
        with self.store._locked():
            state = self.store._read_unlocked()
            rec = state["services"]["s"]
            rec["open_until"] = 11.0
            rec["state"] = "open"
            self.store._write_unlocked(state)
        allowed, probe = self.store.try_enter("s", 12.0)
        self.assertTrue(allowed and probe)
        self.assertEqual(self.read_record("s")["state"], "half_open")
        self.store.release_probe("s", 13.0)
        rec = self.read_record("s")
        self.assertEqual(rec["state"], "open")
        self.assertEqual(rec["probe_lease_until"], 0.0)
        allowed, probe = self.store.try_enter("s", 13.0)
        self.assertTrue(allowed and probe)

    def test_is_open_blocked_variants(self):
        self.assertFalse(self.store.is_open_blocked("missing", 1.0))
        self.store.record_failure("c", 1.0, ws.NETWORK)
        self.assertFalse(self.store.is_open_blocked("c", 1.0))
        self.store.record_failure("s", 10.0, ws.QUOTA_EXCEEDED)
        self.assertTrue(self.store.is_open_blocked("s", 100.0))
        self.assertFalse(self.store.is_open_blocked("s", 10.0 + 21600.0))
        with self.store._locked():
            state = self.store._read_unlocked()
            state["services"]["h"] = {**_new_record(), "state": "half_open"}
            self.store._write_unlocked(state)
        self.assertFalse(self.store.is_open_blocked("h", 1.0))

    def test_non_dict_record_is_treated_as_missing(self):
        self.store.path.write_text(
            json.dumps({"services": {"x": "not-a-dict"}}), encoding="utf-8"
        )
        self.assertFalse(self.store.is_open_blocked("x", 1.0))
        self.assertEqual(self.store.try_enter("x", 1.0), (True, False))

    def test_snapshot_default_now_and_missing_record(self):
        self.store.record_failure("s", time.time(), ws.QUOTA_EXCEEDED)
        snap = self.store.snapshot(["s", "missing"])
        self.assertEqual(snap[0]["state"], "open")
        self.assertGreater(snap[0]["cooldown_remaining_seconds"], 0.0)
        self.assertEqual(snap[1]["state"], "closed")
        self.assertEqual(snap[1]["consecutive_failures"], 0)
        self.assertIsNone(snap[1]["last_success_at"])

    def test_corrupt_and_wrong_shape_state_files(self):
        self.store.path.write_text("not json", encoding="utf-8")
        self.assertEqual(self.store.snapshot(["s"])[0]["state"], "closed")
        self.assertTrue(self.store.try_enter("s", 1.0)[0])
        self.store.path.write_text('{"services": []}', encoding="utf-8")
        self.assertEqual(self.store.snapshot(["s"])[0]["state"], "closed")
        self.store.path.write_text("[]", encoding="utf-8")
        self.assertEqual(self.store.snapshot(["s"])[0]["state"], "closed")

    def test_reset_specific_and_all(self):
        self.store.record_failure("a", 1.0, ws.QUOTA_EXCEEDED)
        self.store.record_failure("b", 1.0, ws.QUOTA_EXCEEDED)
        self.store.reset("a")
        self.assertEqual(self.store.snapshot(["a"], now=1.0)[0]["state"], "closed")
        self.assertEqual(self.store.snapshot(["b"], now=1.0)[0]["state"], "open")
        self.store.reset("does-not-exist")
        self.assertEqual(self.store.snapshot(["b"], now=1.0)[0]["state"], "open")
        self.store.reset()
        self.assertEqual(self.store.snapshot(["b"], now=1.0)[0]["state"], "closed")

    def test_iso_time_helper(self):
        self.assertIsNone(ws._iso_time(None))
        self.assertIsNone(ws._iso_time("123"))
        self.assertIsNone(ws._iso_time(True))
        self.assertEqual(ws._iso_time(0), "1970-01-01T00:00:00Z")
        self.assertIsNone(ws._iso_time(10**20))


def _new_record():
    return ws._new_breaker_record()


# ---------------------------------------------------------------------------
# Transport, status mapping, helpers
# ---------------------------------------------------------------------------


class TransportAndHelperTests(unittest.TestCase):
    def test_extract_error_message_variants(self):
        self.assertEqual(ws._extract_error_message(b""), "provider returned an error")
        self.assertEqual(ws._extract_error_message(b"plain error"), "plain error")
        self.assertEqual(
            ws._extract_error_message(json.dumps({"error": "bad"}).encode()), "bad"
        )
        self.assertEqual(
            ws._extract_error_message(
                json.dumps({"error": {"message": "nested"}}).encode()
            ),
            "nested"
        )
        self.assertEqual(
            ws._extract_error_message(
                json.dumps({"error": {"detail": "detail val"}}).encode()
            ),
            "detail val"
        )
        self.assertEqual(
            ws._extract_error_message(
                json.dumps({"error": {"type": "type val"}}).encode()
            ),
            "type val"
        )
        self.assertEqual(
            ws._extract_error_message(json.dumps({"message": "msg"}).encode()), "msg"
        )
        self.assertEqual(
            ws._extract_error_message(json.dumps({"detail": "det"}).encode()), "det"
        )
        self.assertEqual(
            ws._extract_error_message(json.dumps({"error_message": "em"}).encode()),
            "em",
        )
        self.assertEqual(
            ws._extract_error_message(json.dumps([1, 2]).encode()), "[1, 2]"
        )
        self.assertEqual(
            ws._extract_error_message(json.dumps({"error": ""}).encode()),
            '{"error": ""}',
        )

    def test_retry_after_parsing(self):
        self.assertIsNone(ws._retry_after_seconds({}))
        self.assertEqual(ws._retry_after_seconds({"retry-after": "3"}), 3.0)
        self.assertEqual(ws._retry_after_seconds({"retry-after": " 1.5 "}), 1.5)
        self.assertEqual(ws._retry_after_seconds({"retry-after": "-5"}), 0.0)
        self.assertIsNone(ws._retry_after_seconds({"retry-after": "nope"}))
        self.assertIsNone(ws._retry_after_seconds({"retry-after": None}))

    def test_error_from_status_mapping(self):
        body = b'{"error": "boom"}'
        cases = [
            (408, (), (), ws.TIMEOUT),
            (400, (), (), ws.INVALID_REQUEST),
            (422, (), (), ws.INVALID_REQUEST),
            (401, (), (), ws.AUTH_ERROR),
            (403, (), (), ws.AUTH_ERROR),
            (402, (), (), ws.QUOTA_EXCEEDED),
            (432, (432,), (), ws.QUOTA_EXCEEDED),
            (429, (), (), ws.RATE_LIMITED),
            (500, (), (), ws.SERVER_ERROR),
            (599, (), (), ws.SERVER_ERROR),
            (434, (), (434,), ws.SERVER_ERROR),
            (404, (), (), ws.INVALID_REQUEST),
            (302, (), (), ws.SERVER_ERROR),
        ]
        for status, quota_statuses, server_statuses, expected in cases:
            err = ws._error_from_status(
                status,
                {"retry-after": "7"},
                body,
                quota_statuses=quota_statuses,
                server_statuses=server_statuses,
            )
            self.assertEqual(err.type, expected, status)
            self.assertEqual(err.retry_after, 7.0)
        err = ws._error_from_status(500, {}, b"")
        self.assertEqual(err.message, "HTTP 500: provider returned an error")
        err = ws._error_from_status(302, {}, b"")
        self.assertIn("unexpected HTTP 302", err.message)

    def test_decode_json_body_variants(self):
        self.assertEqual(ws._decode_json_body(b""), {})
        self.assertEqual(ws._decode_json_body(b'{"a": 1}'), {"a": 1})
        with self.assertRaises(ws.SearchError) as ctx:
            ws._decode_json_body(b"not json")
        self.assertEqual(ctx.exception.type, ws.SERVER_ERROR)
        with self.assertRaises(ws.SearchError) as ctx:
            ws._decode_json_body(b"[1,2]")
        self.assertEqual(ctx.exception.type, ws.SERVER_ERROR)

    def test_small_value_helpers(self):
        self.assertEqual(ws._str_or_none("x"), "x")
        self.assertIsNone(ws._str_or_none(""))
        self.assertIsNone(ws._str_or_none(None))
        self.assertIsNone(ws._str_or_none(3))
        self.assertEqual(ws._number_or_none(2), 2.0)
        self.assertEqual(ws._number_or_none(2.5), 2.5)
        self.assertIsNone(ws._number_or_none(True))
        self.assertIsNone(ws._number_or_none(float("nan")))
        self.assertIsNone(ws._number_or_none(float("inf")))
        self.assertIsNone(ws._number_or_none("3"))

    def test_http_post_real_local_server(self):
        import http.server

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("content-length", "0"))
                self.rfile.read(length)
                if self.path == "/ok":
                    self.send_response(200)
                    self.send_header("content-type", "application/json")
                    self.end_headers()
                    self.wfile.write(b'{"results":[]}')
                elif self.path == "/err":
                    self.send_response(429)
                    self.send_header("retry-after", "3")
                    self.end_headers()
                    self.wfile.write(b'{"error":"slow down"}')
                elif self.path == "/slow":
                    time.sleep(0.5)
                    with contextlib.suppress(OSError):
                        self.send_response(200)
                        self.end_headers()
                        self.wfile.write(b"{}")

            def log_message(self, *args):
                pass

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        base = f"http://127.0.0.1:{server.server_address[1]}"
        status, headers, body = ws.http_post(base + "/ok", {}, {"a": 1}, 2.0)
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("content-type"), "application/json")
        self.assertEqual(body, b'{"results":[]}')
        status, headers, body = ws.http_post(base + "/err", {}, {"a": 1}, 2.0)
        self.assertEqual(status, 429)
        self.assertEqual(ws._retry_after_seconds(headers), 3.0)
        with self.assertRaises(ws.SearchError) as ctx:
            ws.http_post(base + "/slow", {}, {"a": 1}, 0.1)
        self.assertEqual(ctx.exception.type, ws.TIMEOUT)
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            closed_port = sock.getsockname()[1]
        with self.assertRaises(ws.SearchError) as ctx:
            ws.http_post(f"http://127.0.0.1:{closed_port}/x", {}, {"a": 1}, 0.5)
        self.assertEqual(ctx.exception.type, ws.NETWORK)

    def test_http_post_exception_branches(self):
        with mock.patch.object(ws.urllib.request, "urlopen", side_effect=socket.timeout("t")):
            with self.assertRaises(ws.SearchError) as ctx:
                ws.http_post("http://example.invalid", {}, {}, 1.0)
            self.assertEqual(ctx.exception.type, ws.TIMEOUT)

        with mock.patch.object(ws.urllib.request, "urlopen", side_effect=TimeoutError("t")):
            with self.assertRaises(ws.SearchError) as ctx:
                ws.http_post("http://example.invalid", {}, {}, 1.0)
            self.assertEqual(ctx.exception.type, ws.TIMEOUT)

        reason_timeout = urllib_error(TimeoutError("t"))
        with mock.patch.object(ws.urllib.request, "urlopen", side_effect=reason_timeout):
            with self.assertRaises(ws.SearchError) as ctx:
                ws.http_post("http://example.invalid", {}, {}, 1.0)
            self.assertEqual(ctx.exception.type, ws.TIMEOUT)

        reason_other = urllib_error(OSError("refused"))
        with mock.patch.object(ws.urllib.request, "urlopen", side_effect=reason_other):
            with self.assertRaises(ws.SearchError) as ctx:
                ws.http_post("http://example.invalid", {}, {}, 1.0)
            self.assertEqual(ctx.exception.type, ws.NETWORK)

        with mock.patch.object(ws.urllib.request, "urlopen", side_effect=OSError("os")):
            with self.assertRaises(ws.SearchError) as ctx:
                ws.http_post("http://example.invalid", {}, {}, 1.0)
            self.assertEqual(ctx.exception.type, ws.NETWORK)

        import urllib.error

        http_err = urllib.error.HTTPError(
            "http://example.invalid", 500, "boom", None, io.BytesIO(b'{"error":"x"}')
        )
        with mock.patch.object(ws.urllib.request, "urlopen", side_effect=http_err):
            status, headers, body = ws.http_post("http://example.invalid", {}, {}, 1.0)
        self.assertEqual(status, 500)
        self.assertEqual(headers, {})
        self.assertEqual(body, b'{"error":"x"}')


def urllib_error(reason):
    import urllib.error

    return urllib.error.URLError(reason)


# ---------------------------------------------------------------------------
# Adapters
# ---------------------------------------------------------------------------


class AdapterTests(unittest.TestCase):
    def test_exa_payload_full_mapping(self):
        ft = FakeTransport(lambda *a: exa_ok())
        adapter = ws.ExaAdapter(
            make_service("e", "exa", options={"type": "auto"}), ft, 5.0
        )
        req = ws.SearchRequest(
            query="q",
            num_results=5,
            include_content=True,
            recency="week",
            include_domains=("a.com",),
            exclude_domains=("b.com",),
            category="research_paper",
        )
        results = adapter.search(req, now=1700000000.0)
        call = ft.calls[0]
        self.assertEqual(call["url"], "https://api.exa.ai/search")
        self.assertEqual(call["headers"]["x-api-key"], "k")
        self.assertEqual(call["headers"]["Content-Type"], "application/json")
        self.assertEqual(call["timeout"], 5.0)
        payload = call["payload"]
        self.assertEqual(payload["query"], "q")
        self.assertEqual(payload["numResults"], 5)
        self.assertEqual(payload["category"], "publication")
        self.assertEqual(payload["includeDomains"], ["a.com"])
        self.assertEqual(payload["excludeDomains"], ["b.com"])
        self.assertEqual(payload["contents"], {"text": True})
        self.assertEqual(payload["type"], "auto")
        self.assertEqual(payload["startPublishedDate"], "2023-11-07T22:13:20.000Z")
        self.assertEqual(
            results[0],
            {
                "title": "T",
                "url": "https://e.com",
                "snippet": "sum",
                "content": "body text",
                "published_date": "2024-01-01",
                "score": 0.9,
            },
        )

    def test_exa_category_mapping_all_values(self):
        expected = {
            "general": None,
            "news": "news",
            "research_paper": "publication",
            "company": "company",
            "people": "people",
            "personal_site": "personal site",
            "financial_report": "financial report",
        }
        for category, exa_category in expected.items():
            ft = FakeTransport(lambda *a: exa_ok())
            adapter = ws.ExaAdapter(make_service("e", "exa"), ft, 5.0)
            adapter.search(ws.SearchRequest(query="q", category=category), 1.0)
            payload = ft.calls[0]["payload"]
            if exa_category is None:
                self.assertNotIn("category", payload)
            else:
                self.assertEqual(payload["category"], exa_category)

    def test_exa_recency_periods(self):
        now = 1700000000.0
        for recency, days in ws.RECENCY_DAYS.items():
            ft = FakeTransport(lambda *a: exa_ok())
            adapter = ws.ExaAdapter(make_service("e", "exa"), ft, 5.0)
            adapter.search(ws.SearchRequest(query="q", recency=recency), now)
            expected = (
                __import__("datetime").datetime.fromtimestamp(
                    now, tz=__import__("datetime").timezone.utc
                )
                - __import__("datetime").timedelta(days=days)
            ).strftime("%Y-%m-%dT%H:%M:%S.000Z")
            self.assertEqual(ft.calls[0]["payload"]["startPublishedDate"], expected)

    def test_exa_supports_capabilities(self):
        adapter = ws.ExaAdapter(make_service("e", "exa"), FakeTransport(lambda *a: exa_ok()), 5.0)
        self.assertTrue(adapter.supports(ws.SearchRequest(query="q")))
        self.assertFalse(adapter.supports(ws.SearchRequest(query="q", category="finance")))
        self.assertFalse(
            adapter.supports(ws.SearchRequest(query="q", category="company", recency="day"))
        )
        self.assertFalse(
            adapter.supports(ws.SearchRequest(query="q", category="people", recency="week"))
        )
        self.assertFalse(
            adapter.supports(
                ws.SearchRequest(query="q", category="people", exclude_domains=("x",))
            )
        )
        self.assertTrue(
            adapter.supports(
                ws.SearchRequest(query="q", category="people", include_domains=("x",))
            )
        )
        self.assertTrue(
            adapter.supports(ws.SearchRequest(query="q", category="research_paper", recency="year"))
        )
        self.assertTrue(
            adapter.supports(ws.SearchRequest(query="q", category="company"))
        )

    def test_exa_result_normalization_variants(self):
        results = [
            "skip-me",
            {"title": "no-title-url"},
            {"title": "sum", "url": "u1", "summary": "summary text", "score": "bad"},
            {"title": "hl", "url": "u2", "highlights": ["h1", "h2"]},
            {"title": "text", "url": "u3", "text": "x" * 400},
            {"title": "datekey", "url": "u4", "published_date": "2023-02-02"},
            {"title": "both", "url": "u5", "summary": "s", "highlights": ["h"], "text": "t", "publishedDate": "2024-01-01"},
        ]
        ft = FakeTransport(lambda *a: exa_ok(results))
        adapter = ws.ExaAdapter(make_service("e", "exa"), ft, 5.0)
        out = adapter.search(ws.SearchRequest(query="q", num_results=10), 1.0)
        self.assertEqual(len(out), 6)
        self.assertEqual(out[0]["title"], "no-title-url")
        self.assertEqual(out[0]["snippet"], "")
        self.assertEqual(out[1]["snippet"], "summary text")
        self.assertIsNone(out[1]["score"])
        self.assertEqual(out[2]["snippet"], "h1 h2")
        self.assertEqual(out[3]["snippet"], "x" * 300)
        self.assertIsNone(out[3]["content"])
        self.assertEqual(out[4]["published_date"], "2023-02-02")
        self.assertEqual(out[5]["snippet"], "s")
        self.assertEqual(out[5]["published_date"], "2024-01-01")
        self.assertIsNone(out[5]["content"])

        # content included and truncated to num_results
        ft = FakeTransport(lambda *a: exa_ok([{"title": "t", "url": "u", "text": "body"}] * 5))
        adapter = ws.ExaAdapter(make_service("e", "exa"), ft, 5.0)
        out = adapter.search(ws.SearchRequest(query="q", include_content=True, num_results=2), 1.0)
        self.assertEqual(len(out), 2)
        self.assertEqual(out[0]["content"], "body")

    def test_exa_missing_or_invalid_results_list(self):
        for payload in ({}, {"results": "nope"}, {"results": None}):
            ft = FakeTransport(lambda u, h, p, data=payload: json_response(200, data))
            adapter = ws.ExaAdapter(make_service("e", "exa"), ft, 5.0)
            self.assertEqual(adapter.search(ws.SearchRequest(query="q"), 1.0), [])

    def test_tavily_payload_full_mapping(self):
        ft = FakeTransport(lambda *a: tavily_ok())
        adapter = ws.TavilyAdapter(
            make_service("t", "tavily", options={"search_depth": "advanced"}),
            ft,
            5.0,
        )
        req = ws.SearchRequest(
            query="q",
            num_results=4,
            include_content=True,
            recency="month",
            include_domains=("a.com",),
            exclude_domains=("b.com",),
            category="news",
        )
        results = adapter.search(req, now=1.0)
        call = ft.calls[0]
        self.assertEqual(call["url"], "https://api.tavily.com/search")
        self.assertEqual(call["headers"]["Authorization"], "Bearer k")
        self.assertEqual(
            call["payload"],
            {
                "search_depth": "advanced",
                "query": "q",
                "max_results": 4,
                "topic": "news",
                "time_range": "month",
                "include_domains": ["a.com"],
                "exclude_domains": ["b.com"],
                "include_raw_content": True,
            },
        )
        self.assertEqual(
            results[0],
            {
                "title": "TT",
                "url": "https://t.com",
                "snippet": "snippet",
                "content": "raw",
                "published_date": None,
                "score": 0.5,
            },
        )

    def test_tavily_categories_and_minimal_payload(self):
        for category, topic in (("general", "general"), ("news", "news"), ("finance", "finance")):
            ft = FakeTransport(lambda *a: tavily_ok())
            adapter = ws.TavilyAdapter(make_service("t", "tavily"), ft, 5.0)
            adapter.search(ws.SearchRequest(query="q", category=category), 1.0)
            payload = ft.calls[0]["payload"]
            self.assertEqual(payload["topic"], topic)
            self.assertNotIn("time_range", payload)
            self.assertNotIn("include_domains", payload)
            self.assertNotIn("exclude_domains", payload)
            self.assertNotIn("include_raw_content", payload)

    def test_tavily_supports_only_its_categories(self):
        adapter = ws.TavilyAdapter(make_service("t", "tavily"), FakeTransport(lambda *a: tavily_ok()), 5.0)
        for category in ("general", "news", "finance"):
            self.assertTrue(adapter.supports(ws.SearchRequest(query="q", category=category)))
        for category in ("research_paper", "company", "people", "personal_site", "financial_report"):
            self.assertFalse(adapter.supports(ws.SearchRequest(query="q", category=category)))

    def test_tavily_result_normalization_variants(self):
        results = [
            "skip",
            {"title": "n", "url": "u0"},
            {"title": "r", "url": "u1", "content": "snip", "raw_content": "raw", "published_date": "2024-02-02", "score": 1},
            {"title": "badraw", "url": "u2", "content": None, "raw_content": {"x": 1}, "score": "bad"},
        ]
        ft = FakeTransport(lambda *a: tavily_ok(results))
        adapter = ws.TavilyAdapter(make_service("t", "tavily"), ft, 5.0)
        out = adapter.search(ws.SearchRequest(query="q", include_content=True, num_results=10), 1.0)
        self.assertEqual(len(out), 3)
        self.assertEqual(out[0]["snippet"], "")
        self.assertIsNone(out[0]["content"])
        self.assertEqual(out[1]["content"], "raw")
        self.assertEqual(out[1]["published_date"], "2024-02-02")
        self.assertEqual(out[1]["score"], 1.0)
        self.assertIsNone(out[2]["content"])
        self.assertIsNone(out[2]["score"])

        ft = FakeTransport(lambda *a: tavily_ok([{"title": "t", "url": "u", "raw_content": "raw"}] * 4))
        adapter = ws.TavilyAdapter(make_service("t", "tavily"), ft, 5.0)
        out = adapter.search(ws.SearchRequest(query="q", num_results=2), 1.0)
        self.assertEqual(len(out), 2)
        self.assertIsNone(out[0]["content"])

    def test_tavily_missing_or_invalid_results_list(self):
        for payload in ({}, {"results": "nope"}):
            ft = FakeTransport(lambda u, h, p, data=payload: json_response(200, data))
            adapter = ws.TavilyAdapter(make_service("t", "tavily"), ft, 5.0)
            self.assertEqual(adapter.search(ws.SearchRequest(query="q"), 1.0), [])

    def test_adapter_http_error_mapping(self):
        exa_cases = [
            (402, ws.QUOTA_EXCEEDED),
            (429, ws.RATE_LIMITED),
            (401, ws.AUTH_ERROR),
            (403, ws.AUTH_ERROR),
            (400, ws.INVALID_REQUEST),
            (500, ws.SERVER_ERROR),
        ]
        for status, expected in exa_cases:
            ft = FakeTransport(
                lambda u, h, p, s=status: json_response(
                    s, {"error": "boom"}, {"retry-after": "7"}
                )
            )
            adapter = ws.ExaAdapter(make_service("e", "exa"), ft, 5.0)
            with self.assertRaises(ws.SearchError) as ctx:
                adapter.search(ws.SearchRequest(query="q"), 1.0)
            self.assertEqual(ctx.exception.type, expected, status)
            self.assertEqual(ctx.exception.retry_after, 7.0)

        tavily_cases = [
            (432, ws.QUOTA_EXCEEDED),
            (433, ws.QUOTA_EXCEEDED),
            (434, ws.SERVER_ERROR),
            (401, ws.AUTH_ERROR),
            (429, ws.RATE_LIMITED),
        ]
        for status, expected in tavily_cases:
            ft = FakeTransport(
                lambda u, h, p, s=status: json_response(s, {"detail": {"error": "bad"}})
            )
            adapter = ws.TavilyAdapter(make_service("t", "tavily"), ft, 5.0)
            with self.assertRaises(ws.SearchError) as ctx:
                adapter.search(ws.SearchRequest(query="q"), 1.0)
            self.assertEqual(ctx.exception.type, expected, status)
            self.assertIn("bad", ctx.exception.message)

    def test_adapter_invalid_json_response(self):
        ft = FakeTransport(lambda *a: (200, {}, b"<html>oops</html>"))
        with self.assertRaises(ws.SearchError) as ctx:
            ws.ExaAdapter(make_service("e", "exa"), ft, 5.0).search(ws.SearchRequest(query="q"), 1.0)
        self.assertEqual(ctx.exception.type, ws.SERVER_ERROR)


# ---------------------------------------------------------------------------
# Slots and concurrency
# ---------------------------------------------------------------------------


class SlotTests(unittest.TestCase):
    def setUp(self):
        self.tmp = temp_dir(self)

    def test_acquire_release_and_slot_count(self):
        slots = ws.SlotManager(self.tmp)
        first = slots.try_acquire("s", 2)
        second = slots.try_acquire("s", 2)
        self.assertIsNotNone(first)
        self.assertIsNotNone(second)
        self.assertIsNone(slots.try_acquire("s", 2))
        first.release()
        first.release()  # idempotent
        third = slots.try_acquire("s", 2)
        self.assertIsNotNone(third)
        second.release()
        third.release()

    def test_services_are_independent_and_ids_are_quoted(self):
        slots = ws.SlotManager(self.tmp)
        handle = slots.try_acquire("svc/a b", 1)
        self.assertIsNotNone(handle)
        self.assertIsNotNone(slots.try_acquire("other", 1))
        self.assertIsNone(slots.try_acquire("svc/a b", 1))
        handle.release()
        files = sorted(path.name for path in (self.tmp / "locks").iterdir())
        self.assertTrue(any(name.startswith("svc%2Fa%20b.") for name in files))

    def test_same_process_other_thread_cannot_take_held_slot(self):
        slots = ws.SlotManager(self.tmp)
        held = slots.try_acquire("x", 1)
        got: list[bool] = []

        def worker():
            handle = slots.try_acquire("x", 1)
            got.append(handle is not None)
            if handle is not None:
                handle.release()

        thread = threading.Thread(target=worker)
        thread.start()
        thread.join()
        self.assertEqual(got, [False])
        held.release()

    def test_cross_process_lock_exclusion(self):
        slots_dir = self.tmp
        ws.SlotManager(slots_dir)
        held = ws.SlotManager(slots_dir).try_acquire("shared", 1)
        self.assertIsNotNone(held)
        code = (
            "import importlib.util, sys\n"
            f"spec = importlib.util.spec_from_file_location('ws', r'{SCRIPT_PATH}')\n"
            "m = importlib.util.module_from_spec(spec); sys.modules['ws'] = m; spec.loader.exec_module(m)\n"
            "from pathlib import Path\n"
            f"sm = m.SlotManager(Path(r'{slots_dir}'))\n"
            "h = sm.try_acquire('shared', 1)\n"
            "print('acquired' if h else 'blocked')\n"
        )
        proc = subprocess.run(
            [sys.executable, "-c", code], capture_output=True, text=True, timeout=30
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.strip(), "blocked")
        held.release()
        proc = subprocess.run(
            [sys.executable, "-c", code], capture_output=True, text=True, timeout=30
        )
        self.assertEqual(proc.stdout.strip(), "acquired")


# ---------------------------------------------------------------------------
# Router behavior
# ---------------------------------------------------------------------------


class RouterTests(unittest.TestCase):
    def setUp(self):
        self.tmp = temp_dir(self)

    def make_router(
        self,
        services,
        transport,
        rng=None,
        max_attempts: int = 3,
        timeout: float = 5.0,
        breaker=None,
    ):
        return ws.create_router(
            make_config(services, max_attempts=max_attempts, timeout=timeout, breaker=breaker),
            transport=transport,
            rng=rng,
            state_directory=self.tmp,
        )

    def test_success_shape_and_transport_call(self):
        ft = FakeTransport(lambda *a: exa_ok())
        router = self.make_router([make_service("a", "exa")], ft)
        out = router.search_query(ws.SearchRequest(query="hello"))
        self.assertEqual(
            set(out), {"query", "ok", "error", "service_id", "provider", "results"}
        )
        self.assertEqual(out["query"], "hello")
        self.assertTrue(out["ok"])
        self.assertIsNone(out["error"])
        self.assertEqual(out["service_id"], "a")
        self.assertEqual(out["provider"], "exa")
        self.assertEqual(len(out["results"]), 1)
        self.assertEqual(len(ft.calls), 1)
        self.assertEqual(ft.calls[0]["payload"]["numResults"], 10)

    def test_no_capable_service_returns_invalid_request(self):
        ft = FakeTransport(lambda *a: exa_ok())
        router = self.make_router([make_service("e", "exa")], ft)
        out = router.search_query(
            ws.SearchRequest(query="q", category="company", recency="day")
        )
        self.assertFalse(out["ok"])
        self.assertEqual(out["error"]["type"], ws.INVALID_REQUEST)
        self.assertIn("no configured service supports", out["error"]["message"])
        self.assertEqual(ft.calls, [])

    def test_capability_filtering_picks_supporting_provider(self):
        ft = FakeTransport(
            lambda url, h, p: tavily_ok() if "tavily" in url else exa_ok()
        )
        router = self.make_router(
            [make_service("e", "exa"), make_service("t", "tavily")], ft
        )
        out = router.search_query(ws.SearchRequest(query="q", category="finance"))
        self.assertTrue(out["ok"])
        self.assertEqual(out["service_id"], "t")
        out = router.search_query(ws.SearchRequest(query="q", category="research_paper"))
        self.assertTrue(out["ok"])
        self.assertEqual(out["service_id"], "e")
        out = router.search_query(ws.SearchRequest(query="q", category="people"))
        self.assertTrue(out["ok"])
        self.assertEqual(out["service_id"], "e")
        self.assertEqual(len(ft.calls), 3)

    def test_failover_after_retryable_error_and_breaker_credit(self):
        order: list[str] = []

        def handler(url, headers, payload):
            order.append(headers["x-api-key"])
            if len(order) == 1:
                return json_response(500, {"error": "ups"})
            return exa_ok()

        ft = FakeTransport(handler)
        router = self.make_router(
            [make_service("a", "exa", key="k1"), make_service("b", "exa", key="k2")],
            ft,
            rng=random.Random(1),
        )
        out = router.search_query(ws.SearchRequest(query="q"))
        self.assertTrue(out["ok"])
        self.assertEqual(len(ft.calls), 2)
        first = "a" if order[0] == "k1" else "b"
        second = "b" if first == "a" else "a"
        self.assertEqual(out["service_id"], second)
        snap = {entry["id"]: entry for entry in router.breaker.snapshot(["a", "b"])}
        self.assertEqual(snap[first]["state"], "closed")
        self.assertEqual(snap[first]["consecutive_failures"], 1)
        self.assertEqual(snap[second]["consecutive_failures"], 0)

    def test_invalid_request_does_not_failover_or_count(self):
        ft = FakeTransport(lambda *a: json_response(400, {"error": "bad query"}))
        router = self.make_router(
            [make_service("a", "exa"), make_service("b", "exa")], ft
        )
        out = router.search_query(ws.SearchRequest(query="q"))
        self.assertFalse(out["ok"])
        self.assertEqual(out["error"]["type"], ws.INVALID_REQUEST)
        self.assertEqual(out["error"]["message"], "bad query")
        self.assertEqual(len(ft.calls), 1)
        snap = router.breaker.snapshot(["a", "b"])
        self.assertTrue(all(entry["consecutive_failures"] == 0 for entry in snap))

    def test_max_attempts_limits_calls_and_returns_no_healthy(self):
        ft = FakeTransport(lambda *a: json_response(500, {"error": "down"}))
        router = self.make_router(
            [make_service("a", "exa"), make_service("b", "exa"), make_service("c", "exa")],
            ft,
            max_attempts=2,
        )
        out = router.search_query(ws.SearchRequest(query="q"))
        self.assertFalse(out["ok"])
        self.assertEqual(out["error"]["type"], ws.NO_HEALTHY_SERVICE)
        self.assertIn("last error: ServerError", out["error"]["message"])
        self.assertEqual(len(ft.calls), 2)
        snap = router.breaker.snapshot(["a", "b", "c"])
        failed = [entry for entry in snap if entry["consecutive_failures"] == 1]
        untouched = [entry for entry in snap if entry["consecutive_failures"] == 0]
        self.assertEqual(len(failed), 2)
        self.assertEqual(len(untouched), 1)

    def test_all_open_services_cause_immediate_no_healthy(self):
        ft = FakeTransport(lambda *a: json_response(401, {"error": "bad key"}))
        router = self.make_router([make_service("a", "exa")], ft)
        out = router.search_query(ws.SearchRequest(query="q"))
        self.assertFalse(out["ok"])
        self.assertEqual(out["error"]["type"], ws.NO_HEALTHY_SERVICE)
        self.assertEqual(len(ft.calls), 1)
        snap = router.breaker.snapshot(["a"])[0]
        self.assertEqual(snap["state"], "open")
        self.assertGreater(snap["cooldown_remaining_seconds"], 20000)
        out2 = router.search_query(ws.SearchRequest(query="q2"))
        self.assertFalse(out2["ok"])
        self.assertEqual(out2["error"]["type"], ws.NO_HEALTHY_SERVICE)
        self.assertEqual(len(ft.calls), 1)

    def test_no_candidates_message_without_last_error(self):
        ft = FakeTransport(lambda *a: exa_ok())
        router = self.make_router([make_service("a", "exa")], ft)
        router.breaker.record_failure("a", time.time(), ws.QUOTA_EXCEEDED)
        out = router.search_query(ws.SearchRequest(query="q"))
        self.assertFalse(out["ok"])
        self.assertEqual(
            out["error"]["message"], "no eligible service is currently available"
        )
        self.assertEqual(ft.calls, [])

    def test_quota_failover_opens_first_service(self):
        calls: list[str] = []

        def handler(url, headers, payload):
            calls.append(headers["x-api-key"])
            if len(calls) == 1:
                return json_response(402, {"error": "credits"})
            return exa_ok()

        ft = FakeTransport(handler)
        router = self.make_router(
            [make_service("a", "exa", key="k1"), make_service("b", "exa", key="k2")],
            ft,
            rng=random.Random(3),
        )
        out = router.search_query(ws.SearchRequest(query="q"))
        self.assertTrue(out["ok"])
        self.assertEqual(len(ft.calls), 2)
        snap = {entry["id"]: entry for entry in router.breaker.snapshot(["a", "b"])}
        open_ids = [key for key, value in snap.items() if value["state"] == "open"]
        self.assertEqual(len(open_ids), 1)
        self.assertEqual(snap[open_ids[0]]["last_error_type"], ws.QUOTA_EXCEEDED)

    def test_half_open_probe_success_closes_circuit(self):
        breaker = ws.BreakerSettings(
            failure_threshold=1,
            cooldown_seconds=0.1,
            quota_cooldown_seconds=100.0,
            backoff_max_seconds=10.0,
            half_open_probe_lease_seconds=5.0,
        )
        mode = {"fail": True}

        def handler(url, headers, payload):
            if mode["fail"]:
                return json_response(500, {"error": "down"})
            return exa_ok()

        ft = FakeTransport(handler)
        router = self.make_router(
            [make_service("a", "exa")], ft, rng=random.Random(0), breaker=breaker
        )
        self.assertFalse(router.search_query(ws.SearchRequest(query="q1"))["ok"])
        self.assertEqual(router.breaker.snapshot(["a"])[0]["state"], "open")
        time.sleep(0.12)
        self.assertEqual(router.breaker.snapshot(["a"])[0]["state"], "half_open")
        mode["fail"] = False
        self.assertTrue(router.search_query(ws.SearchRequest(query="q2"))["ok"])
        self.assertEqual(router.breaker.snapshot(["a"])[0]["state"], "closed")

    def test_half_open_probe_invalid_request_releases_probe(self):
        breaker = ws.BreakerSettings(
            failure_threshold=1,
            cooldown_seconds=0.05,
            quota_cooldown_seconds=100.0,
            backoff_max_seconds=10.0,
            half_open_probe_lease_seconds=5.0,
        )
        responses = [
            json_response(500, {"error": "down"}),
            json_response(400, {"error": "bad request"}),
            exa_ok(),
        ]

        def handler(url, headers, payload):
            return responses.pop(0)

        ft = FakeTransport(handler)
        router = self.make_router(
            [make_service("a", "exa")], ft, breaker=breaker
        )
        self.assertFalse(router.search_query(ws.SearchRequest(query="q1"))["ok"])
        time.sleep(0.06)
        out = router.search_query(ws.SearchRequest(query="q2"))
        self.assertFalse(out["ok"])
        self.assertEqual(out["error"]["type"], ws.INVALID_REQUEST)
        # probe lease was released -> next query may immediately probe again
        out = router.search_query(ws.SearchRequest(query="q3"))
        self.assertTrue(out["ok"])
        self.assertEqual(len(ft.calls), 3)
        self.assertEqual(router.breaker.snapshot(["a"])[0]["state"], "closed")

    def test_waiting_for_busy_slot_then_success(self):
        ft = FakeTransport(lambda *a: exa_ok())
        router = self.make_router(
            [make_service("a", "exa", max_concurrency=1)], ft
        )
        held = ws.SlotManager(self.tmp).try_acquire("a", 1)
        self.assertIsNotNone(held)

        def releaser():
            time.sleep(0.1)
            held.release()

        thread = threading.Thread(target=releaser)
        thread.start()
        out = router.search_query(ws.SearchRequest(query="q"))
        thread.join()
        self.assertTrue(out["ok"])
        self.assertEqual(len(ft.calls), 1)

    def test_waiting_for_half_open_probe_lease_then_success(self):
        breaker = ws.BreakerSettings(
            failure_threshold=1,
            cooldown_seconds=1.0,
            quota_cooldown_seconds=10.0,
            backoff_max_seconds=10.0,
            half_open_probe_lease_seconds=0.1,
        )
        store = ws.BreakerStore(self.tmp, breaker)
        with store._locked():
            state = store._read_unlocked()
            record = ws._new_breaker_record()
            record["state"] = "half_open"
            record["probe_lease_until"] = time.time() + 0.1
            state["services"]["a"] = record
            store._write_unlocked(state)
        ft = FakeTransport(lambda *a: exa_ok())
        router = ws.create_router(
            make_config([make_service("a", "exa")], breaker=breaker),
            transport=ft,
            rng=random.Random(0),
            state_directory=self.tmp,
        )
        out = router.search_query(ws.SearchRequest(query="q"))
        self.assertTrue(out["ok"])
        self.assertEqual(len(ft.calls), 1)

    def test_weighted_selection_statistics_and_boundaries(self):
        ft = FakeTransport(lambda *a: exa_ok())
        services = [make_service("a", "exa", weight=9), make_service("b", "exa", weight=1)]
        router = self.make_router(services, ft, rng=random.Random(42))
        counts = {"a": 0, "b": 0}
        for index in range(400):
            out = router.search_query(ws.SearchRequest(query=f"q{index}"))
            counts[out["service_id"]] += 1
        self.assertGreater(counts["a"], 320)
        self.assertGreater(counts["b"], 10)

        class FixedRandom:
            def __init__(self, value):
                self.value = value

            def random(self):
                return self.value

        candidates = [make_service("a", "exa", weight=1.0), make_service("b", "exa", weight=1.0)]
        router._rng = FixedRandom(0.0)
        self.assertEqual(router._pick_weighted(candidates).id, "a")
        router._rng = FixedRandom(0.5)
        self.assertEqual(router._pick_weighted(candidates).id, "a")
        router._rng = FixedRandom(0.5001)
        self.assertEqual(router._pick_weighted(candidates).id, "b")
        router._rng = FixedRandom(0.999999)
        self.assertEqual(router._pick_weighted(candidates).id, "b")

    def test_equal_weights_uniform(self):
        services = [make_service("a", "exa"), make_service("b", "exa"), make_service("c", "exa")]
        router = self.make_router(services, FakeTransport(lambda *a: exa_ok()), rng=random.Random(1))
        self.assertEqual([service.weight for service in services], [1.0, 1.0, 1.0])
        counts = {name: 0 for name in ("a", "b", "c")}
        for _ in range(300):
            counts[router._pick_weighted(list(services)).id] += 1
        for name in counts:
            self.assertGreater(counts[name], 70)
            self.assertLess(counts[name], 130)

    def test_search_many_empty_single_and_concurrent_order(self):
        ft = FakeTransport(
            lambda url, h, p: exa_ok([{"title": p["query"], "url": "u"}])
        )
        router = self.make_router(
            [make_service("a", "exa", max_concurrency=2)], ft
        )
        self.assertEqual(router.search_many([]), [])
        single = router.search_many([ws.SearchRequest(query="solo")])
        self.assertEqual(len(single), 1)
        self.assertTrue(single[0]["ok"])
        requests = [ws.SearchRequest(query=f"q{index}") for index in range(6)]
        results = router.search_many(requests)
        self.assertEqual([entry["query"] for entry in results], [f"q{i}" for i in range(6)])
        self.assertTrue(all(entry["ok"] for entry in results))
        self.assertEqual(len(ft.calls), 7)

    def test_service_max_concurrency_limits_inflight_requests(self):
        active = {"n": 0, "max": 0}
        lock = threading.Lock()

        def handler(url, headers, payload):
            with lock:
                active["n"] += 1
                active["max"] = max(active["max"], active["n"])
            time.sleep(0.12)
            with lock:
                active["n"] -= 1
            return exa_ok([{"title": payload["query"], "url": "u"}])

        ft = FakeTransport(handler)
        router = self.make_router([make_service("a", "exa", max_concurrency=2)], ft)
        results = router.search_many([ws.SearchRequest(query=f"q{i}") for i in range(5)])
        self.assertTrue(all(entry["ok"] for entry in results))
        self.assertEqual(active["max"], 2)
        self.assertEqual(len(ft.calls), 5)

    def test_two_services_run_in_parallel(self):
        active = {"n": 0, "max": 0}
        lock = threading.Lock()

        def handler(url, headers, payload):
            with lock:
                active["n"] += 1
                active["max"] = max(active["max"], active["n"])
            time.sleep(0.1)
            with lock:
                active["n"] -= 1
            return exa_ok()

        ft = FakeTransport(handler)
        router = self.make_router(
            [make_service("a", "exa"), make_service("b", "exa")],
            ft,
            rng=random.Random(5),
        )
        results = router.search_many([ws.SearchRequest(query=f"q{i}") for i in range(4)])
        self.assertTrue(all(entry["ok"] for entry in results))
        self.assertEqual(active["max"], 2)

    def test_debug_output_on_stderr_and_no_key_leak(self):
        ft = FakeTransport(lambda *a: json_response(402, {"error": "credits"}))
        router = self.make_router([make_service("a", "exa", key="supersecret")], ft)
        with patched_env(WEB_SEARCH_DEBUG="1"):
            captured = io.StringIO()
            with contextlib.redirect_stderr(captured):
                router.search_query(ws.SearchRequest(query="q"))
        text = captured.getvalue()
        self.assertIn("[web-search]", text)
        self.assertIn("outcome=error", text)
        self.assertIn("QuotaExceeded", text)
        self.assertNotIn("supersecret", text)

        captured = io.StringIO()
        with patched_env(WEB_SEARCH_DEBUG=None), contextlib.redirect_stderr(captured):
            router.search_query(ws.SearchRequest(query="q"))
        self.assertEqual(captured.getvalue(), "")

    def test_debug_success_line(self):
        ft = FakeTransport(lambda *a: exa_ok())
        router = self.make_router([make_service("a", "exa")], ft)
        with patched_env(WEB_SEARCH_DEBUG="1"):
            captured = io.StringIO()
            with contextlib.redirect_stderr(captured):
                router.search_query(ws.SearchRequest(query="q"))
        self.assertIn("outcome=success", captured.getvalue())


# ---------------------------------------------------------------------------
# Output assembly
# ---------------------------------------------------------------------------


class OutputTests(unittest.TestCase):
    def test_build_output_success_partial_failure(self):
        ok_entry = {"query": "a", "ok": True, "error": None, "results": []}
        error_entry = {
            "query": "b",
            "ok": False,
            "error": {"type": ws.NO_HEALTHY_SERVICE, "message": "down"},
            "results": [],
        }
        success = ws._build_output([ok_entry])
        self.assertEqual(success, {"ok": True, "partial": False, "queries": [ok_entry]})
        partial = ws._build_output([ok_entry, error_entry])
        self.assertTrue(partial["ok"])
        self.assertTrue(partial["partial"])
        self.assertNotIn("error", partial)

    def test_build_output_all_failed_same_type_and_mixed(self):
        e1 = {"query": "a", "ok": False, "error": {"type": ws.INVALID_REQUEST, "message": "m1"}, "results": []}
        e2 = {"query": "b", "ok": False, "error": {"type": ws.INVALID_REQUEST, "message": "m2"}, "results": []}
        failed = ws._build_output([e1, e2])
        self.assertFalse(failed["ok"])
        self.assertFalse(failed["partial"])
        self.assertEqual(failed["error"]["type"], ws.INVALID_REQUEST)
        self.assertEqual(failed["error"]["message"], "m1; m2")

        e3 = {"query": "c", "ok": False, "error": {"type": ws.NO_HEALTHY_SERVICE, "message": "down"}, "results": []}
        mixed = ws._build_output([e1, e3])
        self.assertEqual(mixed["error"]["type"], "AllQueriesFailed")
        self.assertIn("InvalidRequest: m1", mixed["error"]["message"])

        empty = ws._build_output([])
        self.assertEqual(empty, {"ok": False, "partial": False, "queries": []})

    def test_print_json_unicode(self):
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            ws._print_json({"title": "中文", "ok": True})
        self.assertEqual(json.loads(buffer.getvalue()), {"title": "中文", "ok": True})
        self.assertTrue(buffer.getvalue().endswith("\n"))


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


class CliTests(unittest.TestCase):
    def setUp(self):
        self.tmp = temp_dir(self)
        self.saved_env = dict(os.environ)
        os.environ["HOME"] = str(self.tmp)
        self.cfgdir = self.tmp / ".config" / "skills" / "web-search"
        self.cfgdir.mkdir(parents=True)
        self.write_config(
            {
                "defaults": {
                    "timeout_seconds": 2,
                    "max_attempts": 2,
                    "breaker": {"cooldown_seconds": 1},
                },
                "services": [
                    {"id": "e1", "provider": "exa", "credentials": {"api_key": "ek"}},
                    {
                        "id": "t1",
                        "provider": "tavily",
                        "weight": 1,
                        "credentials": {"api_key": "tk"},
                        "options": {"search_depth": "basic"},
                    },
                ],
            }
        )
        self.original_transport = ws.http_post

    def tearDown(self):
        ws.http_post = self.original_transport
        os.environ.clear()
        os.environ.update(self.saved_env)

    def write_config(self, data):
        (self.cfgdir / "config.json").write_text(json.dumps(data), encoding="utf-8")

    def run_cli(self, argv, handler=None):
        if handler is not None:
            ws.http_post = handler
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                code = ws.main(argv)
            except SystemExit as exc:
                code = exc.code if isinstance(exc.code, int) else 1
        return code, out.getvalue(), err.getvalue()

    @staticmethod
    def success_handler(url, headers, payload, timeout):
        if "exa" in url:
            return exa_ok(
                [{"title": "exa-" + payload["query"], "url": "https://x", "text": "t"}]
            )
        return tavily_ok([{"title": "tavily-" + payload["query"], "url": "https://t"}])

    def test_search_success_and_clamp_num_results(self):
        seen: list[dict] = []

        def handler(url, headers, payload, timeout):
            seen.append(payload)
            return self.success_handler(url, headers, payload, timeout)

        code, out, err = self.run_cli(
            ["search", "--query", "hello", "--num-results", "99"], handler
        )
        self.assertEqual(code, 0, err)
        data = json.loads(out)
        self.assertTrue(data["ok"])
        self.assertFalse(data["partial"])
        self.assertEqual(data["queries"][0]["query"], "hello")
        self.assertTrue(data["queries"][0]["ok"])
        self.assertNotIn("attempts", data)
        self.assertNotIn("attempts", data["queries"][0])
        self.assertEqual(
            seen[0].get("numResults", seen[0].get("max_results")), 20
        )

    def test_search_passes_all_options_to_payload(self):
        payloads: list[dict] = []
        config_path = self.cfgdir / "config.json"
        config = json.loads(config_path.read_text(encoding="utf-8"))
        config["services"] = [config["services"][0]]
        config_path.write_text(json.dumps(config), encoding="utf-8")

        def handler(url, headers, payload, timeout):
            payloads.append(payload)
            return exa_ok()

        code, out, err = self.run_cli(
            [
                "search",
                "--query",
                "q",
                "--num-results",
                "3",
                "--include-content",
                "--recency",
                "week",
                "--include-domain",
                "a.com",
                "--include-domain",
                "b.com",
                "--exclude-domain",
                "c.com",
                "--category",
                "research_paper",
            ],
            handler,
        )
        self.assertEqual(code, 0, err)
        payload = payloads[0]
        self.assertEqual(payload["numResults"], 3)
        self.assertEqual(payload["includeDomains"], ["a.com", "b.com"])
        self.assertEqual(payload["excludeDomains"], ["c.com"])
        self.assertEqual(payload["category"], "publication")
        self.assertEqual(payload["contents"], {"text": True})
        self.assertIn("startPublishedDate", payload)

    def test_search_tavily_payload_through_cli(self):
        config_path = self.cfgdir / "config.json"
        config = json.loads(config_path.read_text(encoding="utf-8"))
        config["services"] = [config["services"][1]]
        config_path.write_text(json.dumps(config), encoding="utf-8")
        payloads: list[dict] = []

        def handler(url, headers, payload, timeout):
            payloads.append(payload)
            return tavily_ok()

        code, out, err = self.run_cli(
            [
                "search",
                "--query",
                "q",
                "--num-results",
                "4",
                "--include-content",
                "--recency",
                "month",
                "--include-domain",
                "a.com",
                "--exclude-domain",
                "b.com",
                "--category",
                "news",
            ],
            handler,
        )
        self.assertEqual(code, 0, err)
        self.assertEqual(payloads[0]["topic"], "news")
        self.assertEqual(payloads[0]["max_results"], 4)
        self.assertEqual(payloads[0]["time_range"], "month")
        self.assertEqual(payloads[0]["include_raw_content"], True)
        self.assertEqual(payloads[0]["include_domains"], ["a.com"])
        self.assertEqual(payloads[0]["exclude_domains"], ["b.com"])
        self.assertEqual(payloads[0]["search_depth"], "basic")

    def test_search_queries_order_and_partial(self):
        def handler(url, headers, payload, timeout):
            if payload["query"] == "bad":
                return json_response(500, {"error": "down"})
            return exa_ok([{"title": "ok-" + payload["query"], "url": "u"}])

        code, out, err = self.run_cli(
            ["search", "--queries", "good1", "bad", "good2"], handler
        )
        self.assertEqual(code, 0, err)
        data = json.loads(out)
        self.assertTrue(data["ok"])
        self.assertTrue(data["partial"])
        self.assertEqual(
            [entry["query"] for entry in data["queries"]], ["good1", "bad", "good2"]
        )
        self.assertEqual([entry["ok"] for entry in data["queries"]], [True, False, True])
        self.assertIsNone(data["queries"][0]["error"])
        self.assertNotIn("attempts", data["queries"][0])

    def test_search_all_failed_top_level_error(self):
        def handler(url, headers, payload, timeout):
            return json_response(400, {"error": "bad"})

        code, out, err = self.run_cli(["search", "--queries", "a", "b"], handler)
        self.assertEqual(code, 1)
        data = json.loads(out)
        self.assertFalse(data["ok"])
        self.assertFalse(data["partial"])
        self.assertEqual(data["error"]["type"], ws.INVALID_REQUEST)
        self.assertTrue(all(entry["ok"] is False for entry in data["queries"]))

    def test_search_partial_failure_with_no_service_supporting_category(self):
        config_path = self.cfgdir / "config.json"
        config = json.loads(config_path.read_text(encoding="utf-8"))
        config["services"] = [config["services"][0]]
        config_path.write_text(json.dumps(config), encoding="utf-8")

        code, out, err = self.run_cli(
            ["search", "--queries", "ok", "nope", "--category", "finance"],
            self.success_handler,
        )
        # all queries use finance category -> exa-only config supports none
        self.assertEqual(code, 1)
        data = json.loads(out)
        self.assertEqual(data["error"]["type"], ws.INVALID_REQUEST)

    def test_invalid_arguments(self):
        cases = [
            ["search"],
            ["search", "--query", "x", "--queries", "y"],
            ["search", "--query", "x", "--num-results", "0"],
            ["search", "--query", "x", "--num-results", "abc"],
            ["search", "--query", "x", "--category", "bogus"],
            ["search", "--query", "x", "--recency", "decade"],
            ["search", "--query", "   "],
            ["search", "--query", "x", "--provider", "exa"],
            ["search", "--query", "x", "--config", "/tmp/x.json"],
            [],
            ["bogus"],
        ]
        for argv in cases:
            code, out, err = self.run_cli(argv)
            self.assertEqual(code, 2, argv)
            self.assertNotEqual(err, "", argv)

    def test_missing_config_exit_2_and_no_stdout(self):
        (self.cfgdir / "config.json").unlink()
        code, out, err = self.run_cli(
            ["search", "--query", "x"], self.success_handler
        )
        self.assertEqual(code, 2)
        self.assertEqual(out, "")
        self.assertIn("configuration file not found", err)

    def test_search_config_validation_error_exit_2(self):
        self.write_config({"services": [{"id": "a", "provider": "nope"}]})
        code, out, err = self.run_cli(
            ["search", "--query", "x"], self.success_handler
        )
        self.assertEqual(code, 2)
        self.assertEqual(out, "")
        self.assertIn("provider must be one of", err)

    def test_status_config_error_exit_2(self):
        self.write_config(
            {
                "services": [
                    {
                        "id": "a",
                        "provider": "exa",
                        "credentials": {"api_key": "${MISSING_KEY_X}"},
                    }
                ]
            }
        )
        with patched_env(MISSING_KEY_X=None):
            code, out, err = self.run_cli(["status"])
        self.assertEqual(code, 2)
        self.assertEqual(out, "")
        self.assertIn("MISSING_KEY_X", err)

    def test_status_and_reset_breaker_flow(self):
        code, out, err = self.run_cli(["status"])
        self.assertEqual(code, 0, err)
        data = json.loads(out)
        self.assertEqual([entry["id"] for entry in data["services"]], ["e1", "t1"])
        self.assertTrue(all(entry["state"] == "closed" for entry in data["services"]))

        store = ws.BreakerStore(ws.default_state_dir(), ws.BreakerSettings())
        store.record_failure("e1", time.time(), ws.QUOTA_EXCEEDED)
        code, out, err = self.run_cli(["status"])
        data = json.loads(out)
        self.assertEqual({entry["id"]: entry["state"] for entry in data["services"]}["e1"], "open")

        code, out, err = self.run_cli(["reset-breaker", "--service", "e1"])
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out), {"ok": True, "reset": "e1"})
        code, out, err = self.run_cli(["status"])
        self.assertTrue(all(entry["state"] == "closed" for entry in json.loads(out)["services"]))

        store.record_failure("e1", time.time(), ws.QUOTA_EXCEEDED)
        code, out, err = self.run_cli(["reset-breaker"])
        self.assertEqual(json.loads(out), {"ok": True, "reset": "all"})
        code, out, err = self.run_cli(["status"])
        self.assertEqual({entry["id"]: entry["state"] for entry in json.loads(out)["services"]}["e1"], "closed")

        # reset-breaker works even if config is missing
        (self.cfgdir / "config.json").unlink()
        code, out, err = self.run_cli(["reset-breaker"])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out), {"ok": True, "reset": "all"})

    def test_debug_during_cli_search(self):
        def handler(url, headers, payload, timeout):
            return json_response(402, {"error": "credits"})

        with patched_env(WEB_SEARCH_DEBUG="1"):
            code, out, err = self.run_cli(
                ["search", "--query", "x", "--num-results", "1"], handler
            )
        self.assertEqual(code, 1)
        self.assertIn("outcome=error", err)
        self.assertEqual(json.loads(out)["error"]["type"], ws.NO_HEALTHY_SERVICE)

    def test_help_outputs(self):
        code, out, err = self.run_cli(["--help"])
        self.assertEqual(code, 0)
        self.assertIn("Exit codes", out)
        code, out, err = self.run_cli(["search", "--help"])
        self.assertEqual(code, 0)
        for flag in (
            "--query",
            "--queries",
            "--num-results",
            "--include-content",
            "--recency",
            "--include-domain",
            "--exclude-domain",
            "--category",
        ):
            self.assertIn(flag, out)
        self.assertNotIn("--provider", out)
        self.assertNotIn("--config", out)
        code, out, err = self.run_cli(["status", "--help"])
        self.assertEqual(code, 0)
        code, out, err = self.run_cli(["reset-breaker", "--help"])
        self.assertEqual(code, 0)
        self.assertIn("--service", out)


# ---------------------------------------------------------------------------
# Optional online tests (only with keys from web-search/.env or environment)
# ---------------------------------------------------------------------------


class OnlineTests(unittest.TestCase):
    def make_home(self, provider: str) -> tuple[Path, dict]:
        tmp = temp_dir(self)
        cfgdir = tmp / ".config" / "skills" / "web-search"
        cfgdir.mkdir(parents=True)
        key_name = "EXA_API_KEY" if provider == "exa" else "TAVILY_API_KEY"
        config = {
            "defaults": {"timeout_seconds": 30, "max_attempts": 2},
            "services": [
                {
                    "id": f"{provider}-online",
                    "provider": provider,
                    "weight": 1,
                    "credentials": {"api_key": "${" + key_name + "}"},
                }
            ],
        }
        (cfgdir / "config.json").write_text(json.dumps(config), encoding="utf-8")
        env = dict(os.environ)
        env["HOME"] = str(tmp)
        env.update({k: v for k, v in DOTENV.items() if v})
        env["EXA_API_KEY"] = ONLINE_KEYS["exa"] or ""
        env["TAVILY_API_KEY"] = ONLINE_KEYS["tavily"] or ""
        return tmp, env

    def run_online(self, provider: str, args: list[str]) -> dict:
        _, env = self.make_home(provider)
        proc = subprocess.run(
            [sys.executable, str(SCRIPT_PATH), "search", *args],
            capture_output=True,
            text=True,
            env=env,
            timeout=90,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr[-2000:])
        self.assertEqual(proc.stderr.strip(), "")
        data = json.loads(proc.stdout)
        self.assertTrue(data["ok"], msg=data)
        self.assertNotIn("attempts", data)
        for entry in data["queries"]:
            self.assertNotIn("attempts", entry)
        return data

    @unittest.skipUnless(
        ONLINE_KEYS["exa"],
        "EXA_API_KEY not available in web-search/.env or environment",
    )
    def test_online_exa_search(self):
        data = self.run_online(
            "exa",
            ["--query", "Python programming language official documentation", "--num-results", "2"],
        )
        entry = data["queries"][0]
        self.assertEqual(entry["service_id"], "exa-online")
        self.assertEqual(entry["provider"], "exa")
        self.assertTrue(entry["results"])
        self.assertTrue(entry["results"][0]["title"])
        self.assertTrue(entry["results"][0]["url"].startswith("http"))

    @unittest.skipUnless(
        ONLINE_KEYS["exa"],
        "EXA_API_KEY not available in web-search/.env or environment",
    )
    def test_online_exa_content_and_category(self):
        data = self.run_online(
            "exa",
            [
                "--query",
                "attention is all you need",
                "--category",
                "research_paper",
                "--include-content",
                "--num-results",
                "1",
            ],
        )
        entry = data["queries"][0]
        self.assertEqual(entry["provider"], "exa")
        self.assertTrue(entry["results"])
        self.assertTrue(entry["results"][0]["content"])
        self.assertIsNotNone(entry["results"][0]["published_date"])

    @unittest.skipUnless(
        ONLINE_KEYS["tavily"],
        "TAVILY_API_KEY not available in web-search/.env or environment",
    )
    def test_online_tavily_search(self):
        data = self.run_online(
            "tavily",
            ["--query", "Python programming language official documentation", "--num-results", "2"],
        )
        entry = data["queries"][0]
        self.assertEqual(entry["service_id"], "tavily-online")
        self.assertEqual(entry["provider"], "tavily")
        self.assertTrue(entry["results"])
        self.assertTrue(entry["results"][0]["title"])
        self.assertTrue(entry["results"][0]["url"].startswith("http"))

    @unittest.skipUnless(
        ONLINE_KEYS["tavily"],
        "TAVILY_API_KEY not available in web-search/.env or environment",
    )
    def test_online_tavily_finance_category(self):
        data = self.run_online(
            "tavily",
            ["--query", "S&P 500 market outlook", "--category", "finance", "--num-results", "1"],
        )
        entry = data["queries"][0]
        self.assertEqual(entry["provider"], "tavily")
        self.assertTrue(entry["results"])

    @unittest.skipUnless(
        ONLINE_KEYS["exa"] and ONLINE_KEYS["tavily"],
        "needs both EXA_API_KEY and TAVILY_API_KEY in web-search/.env or environment",
    )
    def test_online_multi_query_with_both_providers(self):
        tmp = temp_dir(self)
        cfgdir = tmp / ".config" / "skills" / "web-search"
        cfgdir.mkdir(parents=True)
        (cfgdir / "config.json").write_text(
            json.dumps(
                {
                    "defaults": {"timeout_seconds": 30, "max_attempts": 2},
                    "services": [
                        {
                            "id": "exa-online",
                            "provider": "exa",
                            "weight": 1,
                            "credentials": {"api_key": "${EXA_API_KEY}"},
                        },
                        {
                            "id": "tavily-online",
                            "provider": "tavily",
                            "weight": 1,
                            "credentials": {"api_key": "${TAVILY_API_KEY}"},
                        },
                    ],
                }
            ),
            encoding="utf-8",
        )
        env = dict(os.environ)
        env["HOME"] = str(tmp)
        env.update({k: v for k, v in DOTENV.items() if v})
        env["EXA_API_KEY"] = ONLINE_KEYS["exa"] or ""
        env["TAVILY_API_KEY"] = ONLINE_KEYS["tavily"] or ""
        proc = subprocess.run(
            [
                sys.executable,
                str(SCRIPT_PATH),
                "search",
                "--queries",
                "Python 3.14 release notes",
                "attention is all you need",
                "--num-results",
                "2",
            ],
            capture_output=True,
            text=True,
            env=env,
            timeout=90,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr[-2000:])
        self.assertEqual(proc.stderr.strip(), "")
        data = json.loads(proc.stdout)
        self.assertTrue(data["ok"])
        self.assertFalse(data["partial"])
        self.assertEqual(len(data["queries"]), 2)
        self.assertTrue(all(entry["ok"] for entry in data["queries"]))
        self.assertTrue(
            all(entry["provider"] in ("exa", "tavily") for entry in data["queries"])
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)
