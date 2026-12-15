"""Unit tests for custom_components.omawatti pure logic and async API client."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta, timezone
import ast
import importlib.util
import json
from pathlib import Path
import sys
import types
import unittest
from unittest.mock import patch
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
COMPONENT_DIR = REPO_ROOT / "custom_components" / "omawatti"


def _load_omawatti_api():
    """Load const.py and api.py without triggering HA imports in __init__.py."""
    pkg = types.ModuleType("omawatti_test_pkg")
    pkg.__path__ = [str(COMPONENT_DIR)]
    sys.modules["omawatti_test_pkg"] = pkg

    const_spec = importlib.util.spec_from_file_location(
        "omawatti_test_pkg.const", COMPONENT_DIR / "const.py"
    )
    assert const_spec and const_spec.loader
    const_mod = importlib.util.module_from_spec(const_spec)
    sys.modules["omawatti_test_pkg.const"] = const_mod
    const_spec.loader.exec_module(const_mod)

    api_spec = importlib.util.spec_from_file_location(
        "omawatti_test_pkg.api", COMPONENT_DIR / "api.py"
    )
    assert api_spec and api_spec.loader
    api_mod = importlib.util.module_from_spec(api_spec)
    sys.modules["omawatti_test_pkg.api"] = api_mod
    api_spec.loader.exec_module(api_mod)
    return const_mod, api_mod


const, api = _load_omawatti_api()


class _FakeResponse:
    def __init__(
        self,
        status: int,
        body: Any = None,
        text: str = "",
        *,
        json_error: Exception | None = None,
    ) -> None:
        self.status = status
        self._body = body
        self._text = text
        self._json_error = json_error

    async def json(self, content_type: Any = None) -> Any:
        if self._json_error is not None:
            raise self._json_error
        return self._body

    async def text(self) -> str:
        return self._text

    async def __aenter__(self) -> _FakeResponse:
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        return None


class _FakeSession:
    def __init__(self, post_responses: list[_FakeResponse], get_responses: list[_FakeResponse]) -> None:
        self._post_responses = list(post_responses)
        self._get_responses = list(get_responses)
        self.post_calls: list[dict[str, Any]] = []
        self.get_calls: list[dict[str, Any]] = []

    def post(self, url: str, *, json: Any = None, headers: Any = None) -> _FakeResponse:
        self.post_calls.append({"url": url, "json": json, "headers": headers})
        return self._post_responses.pop(0)

    def get(self, url: str, *, params: Any = None, headers: Any = None) -> _FakeResponse:
        self.get_calls.append({"url": url, "params": params, "headers": headers})
        return self._get_responses.pop(0)


class TestOmaWattiParsing(unittest.TestCase):
    """Test contract parsing, time-series aggregation, DST, and summaries."""

    def test_slugify_finnish(self) -> None:
        self.assertEqual(api.slugify_fi("Mäntymäentie"), "mantymaentie")
        self.assertEqual(api.slugify_fi("Åkerlundinkatu 5"), "akerlundinkatu_5")
        self.assertEqual(api.slugify_fi("Öljytie / Varasto"), "oljytie_varasto")
        self.assertEqual(api.slugify_fi("!!!"), "meter")

    def test_parse_active_contracts_filters_expired_and_deduplicates(self) -> None:
        raw = [
            {
                "customerNumber": "100001",
                "usagePlaceType": "ELE",
                "validTo": "toistaiseksi",
                "productDescription": "Yleissiirto TEHO",
                "meteringPoint": {
                    "Number": "643007000000000001",
                    "StreetName": "Testitie",
                    "HouseNumber": "1",
                    "City": "LAHTI",
                },
            },
            # Duplicate metering point (e.g. energy sales + grid transfer on same GSRN)
            {
                "customerNumber": "100001",
                "usagePlaceType": "ELE",
                "validTo": "toistaiseksi",
                "productDescription": "Pörssisähkö",
                "meteringPoint": {
                    "Number": "643007000000000001",
                    "StreetName": "Testitie",
                    "HouseNumber": "1",
                    "City": "LAHTI",
                },
            },
            # Second ELE meter on same street -> gets _2 slug suffix
            {
                "customerNumber": "100001",
                "usagePlaceType": "ELE",
                "validTo": "toistaiseksi",
                "productDescription": "Yleissiirto",
                "meteringPoint": {
                    "Number": "643007000000000002",
                    "StreetName": "Testitie",
                    "HouseNumber": "2",
                    "City": "LAHTI",
                },
            },
            # Expired contract -> must be filtered out
            {
                "customerNumber": "100001",
                "usagePlaceType": "ELE",
                "validTo": "31.12.2023",
                "productDescription": "Vanha sopimus",
                "meteringPoint": {
                    "Number": "643007000000000099",
                    "StreetName": "Vanhatie",
                    "HouseNumber": "9",
                    "City": "LAHTI",
                },
            },
            # Active district heating contract on same street -> shares clean slug
            {
                "customerNumber": "100001",
                "usagePlaceType": "HEA",
                "validTo": "toistaiseksi",
                "productDescription": "Tilaustehotuote",
                "meteringPoint": {
                    "Number": "123456",
                    "StreetName": "Testitie",
                    "HouseNumber": "1",
                    "City": "LAHTI",
                },
            },
        ]

        contracts = api.parse_active_contracts(raw, today=date(2026, 11, 24))
        self.assertEqual(len(contracts), 3)

        ele = [c for c in contracts if c.usage_place_type == "ELE"]
        hea = [c for c in contracts if c.usage_place_type == "HEA"]
        self.assertEqual([c.slug for c in ele], ["testitie", "testitie_2"])
        self.assertEqual([c.slug for c in hea], ["testitie"])
        # Ensure slug never embeds GSRN or house number
        for c in contracts:
            self.assertNotIn("643007", c.slug)
            self.assertNotIn("123456", c.slug)
        # Ensure UI label includes recognizable address and last 4 digits
        self.assertIn("Testitie 1, Lahti (…0001)", ele[0].ui_label)

    def test_aggregate_quarterly_to_hourly_filters_nulls_and_handles_dst(self) -> None:
        # Finnish autumn DST transition: 2026-10-25 with explicit +03:00 and +02:00
        readings = [
            {"time": "2026-10-25T03:00:00+03:00", "value": 0.25, "status": "Mitattu"},
            {"time": "2026-10-25T03:15:00+03:00", "value": 0.25, "status": "Mitattu"},
            {"time": "2026-10-25T03:30:00+03:00", "value": 0.25, "status": "Mitattu"},
            {"time": "2026-10-25T03:45:00+03:00", "value": 0.25, "status": "Mitattu"},
            {"time": "2026-10-25T03:00:00+02:00", "value": 0.50, "status": "Mitattu"},
            {"time": "2026-10-25T03:15:00+02:00", "value": 0.50, "status": "Mitattu"},
            {"time": "2026-10-25T03:30:00+02:00", "value": 0.50, "status": "Mitattu"},
            {"time": "2026-10-25T03:45:00+02:00", "value": 0.50, "status": "Mitattu"},
            # Future unmeasured null slot must be skipped
            {"time": "2026-10-25T04:00:00+02:00", "value": None, "status": ""},
        ]

        hourly = api.aggregate_quarterly_to_hourly(readings)
        self.assertEqual(len(hourly), 2)
        self.assertEqual(hourly[0].start, datetime(2026, 10, 25, 0, 0, tzinfo=UTC))
        self.assertAlmostEqual(hourly[0].value, 1.0)
        self.assertEqual(hourly[1].start, datetime(2026, 10, 25, 1, 0, tzinfo=UTC))
        self.assertAlmostEqual(hourly[1].value, 2.0)

    def test_dst_fall_back_duplicate_offset_hourly_electricity(self) -> None:
        # OmaWatti API bug (issue #1): both 03:00 hours labeled +02:00
        readings = [
            {"time": "2026-10-25T00:00:00+03:00", "value": 0.65},
            {"time": "2026-10-25T01:00:00+03:00", "value": 1.92},
            {"time": "2026-10-25T02:00:00+03:00", "value": 5.18},
            {"time": "2026-10-25T03:00:00+02:00", "value": 9.14},
            {"time": "2026-10-25T03:00:00+02:00", "value": 10.51},
            {"time": "2026-10-25T04:00:00+02:00", "value": 11.05},
        ]

        hourly = api.aggregate_quarterly_to_hourly(readings)
        self.assertEqual(
            [(p.start, p.value) for p in hourly],
            [
                (datetime(2026, 10, 24, 21, 0, tzinfo=UTC), 0.65),
                (datetime(2026, 10, 24, 22, 0, tzinfo=UTC), 1.92),
                (datetime(2026, 10, 24, 23, 0, tzinfo=UTC), 5.18),
                (datetime(2026, 10, 25, 0, 0, tzinfo=UTC), 9.14),
                (datetime(2026, 10, 25, 1, 0, tzinfo=UTC), 10.51),
                (datetime(2026, 10, 25, 2, 0, tzinfo=UTC), 11.05),
            ],
        )

    def test_dst_fall_back_duplicate_offset_quarterly_and_missing_slot(self) -> None:
        # 15-min readings where both 03:xx passes carry +02:00, and 03:30 is absent in pass 2
        readings = [
            {"time": "2026-10-25T02:45:00+03:00", "value": 1.00},
            {"time": "2026-10-25T03:00:00+02:00", "value": 2.00},
            {"time": "2026-10-25T03:15:00+02:00", "value": 2.10},
            {"time": "2026-10-25T03:30:00+02:00", "value": 2.20},
            {"time": "2026-10-25T03:45:00+02:00", "value": 2.30},
            {"time": "2026-10-25T03:00:00+02:00", "value": 3.00},
            {"time": "2026-10-25T03:15:00+02:00", "value": 3.10},
            {"time": "2026-10-25T03:45:00+02:00", "value": 3.30},
            {"time": "2026-10-25T04:00:00+02:00", "value": 4.00},
        ]

        hourly = api.aggregate_quarterly_to_hourly(readings)
        self.assertEqual(
            [(p.start, p.value) for p in hourly],
            [
                (datetime(2026, 10, 24, 23, 0, tzinfo=UTC), 1.00),
                (datetime(2026, 10, 25, 0, 0, tzinfo=UTC), 8.60),
                (datetime(2026, 10, 25, 1, 0, tzinfo=UTC), 9.40),
                (datetime(2026, 10, 25, 2, 0, tzinfo=UTC), 4.00),
            ],
        )

    def test_dst_fall_back_duplicate_offset_heating_and_delta_t(self) -> None:
        raw_energy = [
            {"time": "2026-10-25T02:00:00+03:00", "value": 0.001},
            {"time": "2026-10-25T03:00:00+02:00", "value": 0.002},
            {"time": "2026-10-25T03:00:00+02:00", "value": 0.003},
            {"time": "2026-10-25T04:00:00+02:00", "value": 0.004},
        ]
        energy = api.parse_hourly_readings(raw_energy, multiplier=1000.0)
        self.assertEqual(
            [(p.start, p.value) for p in energy],
            [
                (datetime(2026, 10, 24, 23, 0, tzinfo=UTC), 1.0),
                (datetime(2026, 10, 25, 0, 0, tzinfo=UTC), 2.0),
                (datetime(2026, 10, 25, 1, 0, tzinfo=UTC), 3.0),
                (datetime(2026, 10, 25, 2, 0, tzinfo=UTC), 4.0),
            ],
        )

        raw_in = [
            {"time": "2026-10-25T03:00:00+02:00", "value": 60.0},
            {"time": "2026-10-25T03:00:00+02:00", "value": 67.0},
        ]
        raw_out = [
            {"time": "2026-10-25T03:00:00+02:00", "value": 24.0},
            {"time": "2026-10-25T03:00:00+02:00", "value": 25.0},
        ]
        delta_t = api.compute_delta_t(
            api.parse_hourly_readings(raw_in),
            api.parse_hourly_readings(raw_out),
        )
        self.assertEqual(
            [(p.start, p.value) for p in delta_t],
            [
                (datetime(2026, 10, 25, 0, 0, tzinfo=UTC), 36.0),
                (datetime(2026, 10, 25, 1, 0, tzinfo=UTC), 42.0),
            ],
        )

    def test_dst_fall_back_edge_cases_nulls_multi_year_spring_and_non_dst(self) -> None:
        # Null second pass preserves first pass at 00:00Z
        partial = [
            {"time": "2026-10-25T02:00:00+03:00", "value": 5.0},
            {"time": "2026-10-25T03:00:00+02:00", "value": 9.0},
            {"time": "2026-10-25T03:00:00+02:00", "value": None},
        ]
        self.assertEqual(
            [(p.start, p.value) for p in api.parse_hourly_readings(partial)],
            [
                (datetime(2026, 10, 24, 23, 0, tzinfo=UTC), 5.0),
                (datetime(2026, 10, 25, 0, 0, tzinfo=UTC), 9.0),
            ],
        )

        # Multi-year backfill (2025 + 2026) disambiguates each autumn independently
        multi_year = [
            {"time": "2025-10-26T03:00:00+02:00", "value": 1.1},
            {"time": "2025-10-26T03:00:00+02:00", "value": 1.2},
            {"time": "2026-10-25T03:00:00+02:00", "value": 2.1},
            {"time": "2026-10-25T03:00:00+02:00", "value": 2.2},
        ]
        self.assertEqual(
            [(p.start, p.value) for p in api.aggregate_quarterly_to_hourly(multi_year)],
            [
                (datetime(2025, 10, 26, 0, 0, tzinfo=UTC), 1.1),
                (datetime(2025, 10, 26, 1, 0, tzinfo=UTC), 1.2),
                (datetime(2026, 10, 25, 0, 0, tzinfo=UTC), 2.1),
                (datetime(2026, 10, 25, 1, 0, tzinfo=UTC), 2.2),
            ],
        )

        # Duplicate +03:00 offsets also disambiguate cleanly to 00:00Z and 01:00Z
        dup_summer = [
            {"time": "2026-10-25T03:00:00+03:00", "value": 3.1},
            {"time": "2026-10-25T03:00:00+03:00", "value": 3.2},
        ]
        self.assertEqual(
            [(p.start, p.value) for p in api.parse_hourly_readings(dup_summer)],
            [
                (datetime(2026, 10, 25, 0, 0, tzinfo=UTC), 3.1),
                (datetime(2026, 10, 25, 1, 0, tzinfo=UTC), 3.2),
            ],
        )

        # Isolated single 03:00+02:00 (no wraparound) trusts its explicit offset
        isolated = [
            {"time": "2026-10-25T03:00:00+02:00", "value": 4.0},
            {"time": "2026-10-25T04:00:00+02:00", "value": 5.0},
        ]
        self.assertEqual(
            [(p.start, p.value) for p in api.parse_hourly_readings(isolated)],
            [
                (datetime(2026, 10, 25, 1, 0, tzinfo=UTC), 4.0),
                (datetime(2026, 10, 25, 2, 0, tzinfo=UTC), 5.0),
            ],
        )

        # Non-DST duplicate must NEVER be shifted back by 1 hour
        non_dst_dup = [
            {"time": "2026-01-01T00:00:00+02:00", "value": 1.0},
            {"time": "2026-01-01T00:00:00+02:00", "value": 2.0},
        ]
        self.assertEqual(
            [(p.start, p.value) for p in api.parse_hourly_readings(non_dst_dup)],
            [(datetime(2025, 12, 31, 22, 0, tzinfo=UTC), 2.0)],
        )

        # Spring forward (2026-03-29: 02:00+02:00 -> 04:00+03:00) stays untouched
        spring = [
            {"time": "2026-03-29T02:00:00+02:00", "value": 1.5},
            {"time": "2026-03-29T04:00:00+03:00", "value": 2.5},
        ]
        self.assertEqual(
            [(p.start, p.value) for p in api.aggregate_quarterly_to_hourly(spring)],
            [
                (datetime(2026, 3, 29, 0, 0, tzinfo=UTC), 1.5),
                (datetime(2026, 3, 29, 1, 0, tzinfo=UTC), 2.5),
            ],
        )

        # Fallback without ZoneInfo (fixed UTC+2 tzinfo) still disambiguates Oct fall-back
        resolved_fallback = api._resolve_reading_utc_hours(
            [
                {"time": "2026-10-25T03:00:00+02:00", "value": 9.14},
                {"time": "2026-10-25T03:00:00+02:00", "value": 10.51},
            ],
            local_tz=timezone(timedelta(hours=2)),
        )
        self.assertEqual(
            resolved_fallback,
            [
                (datetime(2026, 10, 25, 0, 0, tzinfo=UTC), 9.14),
                (datetime(2026, 10, 25, 1, 0, tzinfo=UTC), 10.51),
            ],
        )

    def test_heat_mwh_to_kwh_and_delta_t(self) -> None:
        raw_energy = [
            {"time": "2026-01-01T00:00:00+02:00", "value": 0.004, "status": "Mitattu"},
            {"time": "2026-01-01T01:00:00+02:00", "value": 0.002, "status": "Mitattu"},
            {"time": "2026-01-01T02:00:00+02:00", "value": None, "status": ""},
        ]
        energy_kwh = api.parse_hourly_readings(raw_energy, multiplier=1000.0)
        self.assertEqual(len(energy_kwh), 2)
        self.assertAlmostEqual(energy_kwh[0].value, 4.0)
        self.assertAlmostEqual(energy_kwh[1].value, 2.0)

        t_in = api.parse_hourly_readings(
            [
                {"time": "2026-01-01T00:00:00+02:00", "value": 87.5},
                {"time": "2026-01-01T01:00:00+02:00", "value": 89.0},
            ]
        )
        t_out = api.parse_hourly_readings(
            [
                {"time": "2026-01-01T00:00:00+02:00", "value": 34.0},
            ]
        )
        delta = api.compute_delta_t(t_in, t_out)
        self.assertEqual(len(delta), 1)
        self.assertAlmostEqual(delta[0].value, 53.5)

    def test_cumulative_statistics_monotonic_with_anchor(self) -> None:
        pts = [
            api.HourlyPoint(datetime(2026, 11, 20, 0, 0, tzinfo=UTC), 1.25),
            api.HourlyPoint(datetime(2026, 11, 20, 1, 0, tzinfo=UTC), 0.75),
            api.HourlyPoint(datetime(2026, 11, 20, 2, 0, tzinfo=UTC), 2.00),
        ]
        rows = api.build_cumulative_statistics(pts, initial_sum=100.5)
        self.assertEqual([r["sum"] for r in rows], [101.75, 102.5, 104.5])
        self.assertEqual([r["state"] for r in rows], [1.25, 0.75, 2.0])

    def test_iter_year_chunks_multi_year_backfill(self) -> None:
        chunks = api.iter_year_chunks(date(2024, 3, 15), date(2026, 11, 24))
        self.assertEqual(
            chunks,
            [
                (date(2024, 3, 15), date(2024, 12, 31)),
                (date(2025, 1, 1), date(2025, 12, 31)),
                (date(2026, 1, 1), date(2026, 11, 24)),
            ],
        )

    def test_compute_metric_summary_skips_partial_today(self) -> None:
        tz = timezone(timedelta(hours=2))
        points = []
        # 8 complete days (Nov 15 .. Nov 22): 24h each, 1.0 kWh/h -> 24 kWh/day
        start = datetime(2026, 11, 15, 0, 0, tzinfo=tz)
        for h in range(8 * 24):
            points.append(api.HourlyPoint((start + timedelta(hours=h)).astimezone(UTC), 1.0))
        # Partial Nov 23: only 3 hours (should NOT become latest_day_total!)
        partial_start = datetime(2026, 11, 23, 0, 0, tzinfo=tz)
        for h in range(3):
            points.append(
                api.HourlyPoint((partial_start + timedelta(hours=h)).astimezone(UTC), 0.5)
            )

        summary = api.compute_metric_summary(points, local_tz=tz)
        self.assertEqual(summary.latest_day_date, "2026-11-22")
        self.assertAlmostEqual(summary.latest_day_total, 24.0)
        self.assertEqual(summary.latest_day_hours, 24)
        self.assertAlmostEqual(summary.last_7d_total, 7 * 24.0)
        self.assertAlmostEqual(summary.latest_value, 0.5)


class TestOmaWattiClientAsync(unittest.IsolatedAsyncioTestCase):
    """Test async auth header, automatic 401 re-login, and error mapping."""

    async def test_uses_frends_header_and_retries_once_on_401(self) -> None:
        session = _FakeSession(
            post_responses=[
                _FakeResponse(
                    200,
                    {"success": True, "data": {"token": "jwt-1", "customerNumber": "100001"}},
                ),
                _FakeResponse(
                    200,
                    {"success": True, "data": {"token": "jwt-2", "customerNumber": "100001"}},
                ),
            ],
            get_responses=[
                _FakeResponse(401, text="expired"),
                _FakeResponse(
                    200,
                    {
                        "success": True,
                        "data": {
                            "readings": [
                                {"time": "2026-11-23T00:00:00+02:00", "value": 0.005}
                            ]
                        },
                    },
                ),
            ],
        )
        client = api.OmaWattiClient(session, "demo_user", "demo_pass")
        readings = await client.async_fetch_readings(
            "heat-energy", "123456", date(2026, 11, 23), date(2026, 11, 23)
        )
        self.assertEqual(len(readings), 1)
        self.assertEqual(len(session.post_calls), 2)
        self.assertEqual(len(session.get_calls), 2)
        self.assertEqual(
            session.get_calls[0]["headers"]["x-frends-bearer-token"], "Bearer jwt-1"
        )
        self.assertEqual(
            session.get_calls[1]["headers"]["x-frends-bearer-token"], "Bearer jwt-2"
        )
        self.assertNotIn("Authorization", session.get_calls[1]["headers"])

    async def test_invalid_credentials_raises_auth_error(self) -> None:
        session = _FakeSession(
            post_responses=[_FakeResponse(401, text="unauthorized")],
            get_responses=[],
        )
        client = api.OmaWattiClient(session, "bad", "creds")
        with self.assertRaises(api.OmaWattiAuthError):
            await client.async_authenticate()

    async def test_auth_server_error_does_not_leak_response_body(self) -> None:
        session = _FakeSession(
            post_responses=[_FakeResponse(500, text="sensitive-backend-trace")],
            get_responses=[],
        )
        client = api.OmaWattiClient(session, "demo", "pass")
        with self.assertRaises(api.OmaWattiApiError) as ctx:
            await client.async_authenticate()
        self.assertIn("HTTP 500", str(ctx.exception))
        self.assertNotIn("sensitive-backend-trace", str(ctx.exception))

    async def test_outage_503_raises_api_error(self) -> None:
        session = _FakeSession(
            post_responses=[
                _FakeResponse(
                    200,
                    {"success": True, "data": {"token": "jwt-1", "customerNumber": "100001"}},
                )
            ],
            get_responses=[_FakeResponse(503, text="Maintenance outage")],
        )
        client = api.OmaWattiClient(session, "demo", "pass")
        with self.assertRaises(api.OmaWattiApiError):
            await client.async_get_contracts()

    def test_parse_active_outage_window_and_routes(self) -> None:
        payload = {
            "success": True,
            "data": {
                "entities": [
                    {
                        "published": {
                            "from": "2026-12-17T18:00:00.000Z",
                            "to": "2026-12-17T21:00:00.000Z",
                            "active": False,
                        },
                        "description": "Future inactive outage",
                        "route": "all",
                    },
                    {
                        "published": {
                            "from": "2026-12-15T18:00:00.000Z",
                            "to": "2026-12-15T22:00:00.000Z",
                            "active": True,
                        },
                        "description": "Asiakastietojärjestelmän päivityksestä johtuen OmaWatissa on huoltokatko 15.12.2026 klo 20-00.",
                        "route": "all",
                    },
                    {
                        "published": {
                            "from": "2026-12-15T18:00:00.000Z",
                            "to": "2026-12-15T20:00:00.000Z",
                            "active": True,
                        },
                        "description": "Kulutuslukemien haku ei onnistu.",
                        "route": "usage-statistics",
                    },
                ]
            },
        }
        during = datetime(2026, 12, 15, 19, 0, tzinfo=UTC)
        outage = api.parse_active_outage(payload, now=during, routes=const.OUTAGE_ROUTES_AUTH)
        self.assertIsNotNone(outage)
        assert outage is not None
        self.assertEqual(outage.route, "all")
        self.assertIn("huoltokatko 15.12.2026", outage.description)

        # Within +15 min grace window after scheduled end still matches
        overrun = datetime(2026, 12, 15, 22, 10, tzinfo=UTC)
        self.assertIsNotNone(
            api.parse_active_outage(payload, now=overrun, routes=const.OUTAGE_ROUTES_AUTH)
        )

        # Long after scheduled end or well before start is ignored even if active=True
        stale = datetime(2026, 12, 16, 10, 0, tzinfo=UTC)
        self.assertIsNone(
            api.parse_active_outage(payload, now=stale, routes=const.OUTAGE_ROUTES_ALL)
        )
        early = datetime(2026, 12, 15, 12, 0, tzinfo=UTC)
        self.assertIsNone(
            api.parse_active_outage(payload, now=early, routes=const.OUTAGE_ROUTES_ALL)
        )

        # usage-statistics outage matches data routes, not auth-only routes
        usage_only = {
            "success": True,
            "data": {
                "entities": [payload["data"]["entities"][2]],
            },
        }
        self.assertIsNone(
            api.parse_active_outage(usage_only, now=during, routes=const.OUTAGE_ROUTES_AUTH)
        )
        usage_outage = api.parse_active_outage(
            usage_only, now=during, routes=const.OUTAGE_ROUTES_ALL
        )
        self.assertIsNotNone(usage_outage)
        assert usage_outage is not None
        self.assertEqual(usage_outage.route, "usage-statistics")

    async def test_missing_token_without_outage_raises_api_error_not_auth_error(self) -> None:
        no_outage = {"success": True, "data": {"entities": []}}
        session = _FakeSession(
            post_responses=[_FakeResponse(200, {"success": True, "data": {}})],
            get_responses=[_FakeResponse(200, no_outage)],
        )
        client = api.OmaWattiClient(session, "demo", "pass")
        with self.assertRaises(api.OmaWattiApiError) as ctx:
            await client.async_authenticate()
        self.assertNotIsInstance(ctx.exception, api.OmaWattiAuthError)
        self.assertNotIsInstance(ctx.exception, api.OmaWattiOutageError)
        self.assertIn("missing token or customerNumber", str(ctx.exception))

    async def test_missing_token_during_active_outage_raises_outage_error(self) -> None:
        now = datetime.now(UTC)
        active_outage = {
            "success": True,
            "data": {
                "entities": [
                    {
                        "published": {
                            "from": (now - timedelta(hours=1)).isoformat(),
                            "to": (now + timedelta(hours=2)).isoformat(),
                            "active": True,
                        },
                        "description": "OmaWatissa on huoltokatko.",
                        "route": "all",
                    }
                ]
            },
        }
        session = _FakeSession(
            post_responses=[_FakeResponse(200, {"success": True, "data": {}})],
            get_responses=[_FakeResponse(200, active_outage)],
        )
        client = api.OmaWattiClient(session, "demo", "pass")
        with self.assertRaises(api.OmaWattiOutageError) as ctx:
            await client.async_authenticate()
        self.assertIsInstance(ctx.exception, api.OmaWattiApiError)
        self.assertIn("OmaWatissa on huoltokatko.", str(ctx.exception))
        self.assertEqual(session.get_calls[0]["url"], const.API_OUTAGE_URL)

    async def test_auth_404_during_active_outage_raises_outage_error_not_auth_error(self) -> None:
        now = datetime.now(UTC)
        active_outage = {
            "success": True,
            "data": {
                "entities": [
                    {
                        "published": {
                            "from": (now - timedelta(minutes=30)).isoformat(),
                            "to": (now + timedelta(hours=2)).isoformat(),
                            "active": True,
                        },
                        "description": "Asiakastietojärjestelmän päivitys.",
                        "route": "all",
                    }
                ]
            },
        }
        session = _FakeSession(
            post_responses=[_FakeResponse(404, text="Request failed with status code 404")],
            get_responses=[_FakeResponse(200, active_outage)],
        )
        client = api.OmaWattiClient(session, "demo", "pass")
        with self.assertRaises(api.OmaWattiOutageError) as ctx:
            await client.async_authenticate()
        self.assertIn("Asiakastietojärjestelmän päivitys.", str(ctx.exception))

    async def test_auth_404_without_outage_still_raises_auth_error(self) -> None:
        no_outage = {"success": True, "data": {"entities": []}}
        session = _FakeSession(
            post_responses=[_FakeResponse(404, text="Not found")],
            get_responses=[_FakeResponse(200, no_outage)],
        )
        client = api.OmaWattiClient(session, "bad", "creds")
        with self.assertRaises(api.OmaWattiAuthError):
            await client.async_authenticate()

    async def test_auth_non_json_maintenance_html_raises_outage_or_api_error(self) -> None:
        no_outage = {"success": True, "data": {"entities": []}}
        session = _FakeSession(
            post_responses=[
                _FakeResponse(200, text="<html>Maintenance</html>", json_error=ValueError("bad json"))
            ],
            get_responses=[_FakeResponse(200, no_outage)],
        )
        client = api.OmaWattiClient(session, "demo", "pass")
        with self.assertRaises(api.OmaWattiApiError) as ctx:
            await client.async_authenticate()
        self.assertNotIsInstance(ctx.exception, api.OmaWattiAuthError)

    async def test_usage_statistics_outage_on_data_fetch_raises_outage_error(self) -> None:
        now = datetime.now(UTC)
        usage_outage = {
            "success": True,
            "data": {
                "entities": [
                    {
                        "published": {
                            "from": (now - timedelta(minutes=15)).isoformat(),
                            "to": (now + timedelta(hours=1)).isoformat(),
                            "active": True,
                        },
                        "description": "Kulutuslukemien haku ei onnistu tällä hetkellä.",
                        "route": "usage-statistics",
                    }
                ]
            },
        }
        session = _FakeSession(
            post_responses=[
                _FakeResponse(
                    200,
                    {"success": True, "data": {"token": "jwt-1", "customerNumber": "100001"}},
                )
            ],
            get_responses=[
                _FakeResponse(503, text="Service unavailable"),
                _FakeResponse(200, usage_outage),
            ],
        )
        client = api.OmaWattiClient(session, "demo", "pass")
        with self.assertRaises(api.OmaWattiOutageError) as ctx:
            await client.async_fetch_readings(
                "electricity-consumption", "643007000000000001", date(2026, 12, 14), date(2026, 12, 15)
            )
        self.assertIn("Kulutuslukemien haku ei onnistu", str(ctx.exception))


class TestCoordinatorAndButtonBehavior(unittest.IsolatedAsyncioTestCase):
    """Test coordinator outage retention and refresh button availability using lightweight HA stubs."""

    def _load_coordinator_and_button(self) -> tuple[Any, Any, type[Exception], type[Exception]]:
        class ConfigEntryAuthFailed(Exception):
            pass

        class UpdateFailed(Exception):
            pass

        class DataUpdateCoordinator:
            def __class_getitem__(cls, _item: Any) -> type:
                return cls

            def __init__(self, hass: Any, logger: Any, *, name: str, config_entry: Any, update_interval: Any) -> None:
                self.hass = hass
                self.logger = logger
                self.name = name
                self.config_entry = config_entry
                self.update_interval = update_interval
                self.data: Any = None
                self.last_update_success = True

            def async_set_updated_data(self, data: Any) -> None:
                self.data = data

        class CoordinatorEntity:
            def __class_getitem__(cls, _item: Any) -> type:
                return cls

            def __init__(self, coordinator: Any) -> None:
                self.coordinator = coordinator

            @property
            def available(self) -> bool:
                return bool(self.coordinator.last_update_success)

        class ButtonEntity:
            pass

        class DeviceInfo(dict):
            pass

        stub_ha = types.ModuleType("homeassistant")
        stub_comp = types.ModuleType("homeassistant.components")
        stub_button = types.ModuleType("homeassistant.components.button")
        stub_button.ButtonEntity = ButtonEntity  # type: ignore[attr-defined]
        stub_rec = types.ModuleType("homeassistant.components.recorder")
        stub_rec.get_instance = lambda hass: None  # type: ignore[attr-defined]
        stub_rec_models = types.ModuleType("homeassistant.components.recorder.models")
        stub_rec_models.StatisticData = dict  # type: ignore[attr-defined]
        stub_rec_models.StatisticMeanType = types.SimpleNamespace(NONE="none", ARITHMETIC="arithmetic")  # type: ignore[attr-defined]
        stub_rec_models.StatisticMetaData = dict  # type: ignore[attr-defined]
        stub_rec_stats = types.ModuleType("homeassistant.components.recorder.statistics")
        stub_rec_stats.async_add_external_statistics = lambda *a, **kw: None  # type: ignore[attr-defined]
        stub_rec_stats.get_last_statistics = lambda *a, **kw: {}  # type: ignore[attr-defined]
        stub_rec_stats.statistics_during_period = lambda *a, **kw: {}  # type: ignore[attr-defined]
        stub_cfg = types.ModuleType("homeassistant.config_entries")
        stub_cfg.ConfigEntry = object  # type: ignore[attr-defined]
        stub_const = types.ModuleType("homeassistant.const")
        stub_const.UnitOfEnergy = types.SimpleNamespace(KILO_WATT_HOUR="kWh")  # type: ignore[attr-defined]
        stub_const.UnitOfTemperature = types.SimpleNamespace(CELSIUS="°C")  # type: ignore[attr-defined]
        stub_const.UnitOfVolume = types.SimpleNamespace(CUBIC_METERS="m³")  # type: ignore[attr-defined]
        stub_core = types.ModuleType("homeassistant.core")
        stub_core.HomeAssistant = object  # type: ignore[attr-defined]
        stub_exc = types.ModuleType("homeassistant.exceptions")
        stub_exc.ConfigEntryAuthFailed = ConfigEntryAuthFailed  # type: ignore[attr-defined]
        stub_helpers = types.ModuleType("homeassistant.helpers")
        stub_dev = types.ModuleType("homeassistant.helpers.device_registry")
        stub_dev.DeviceInfo = DeviceInfo  # type: ignore[attr-defined]
        stub_ep = types.ModuleType("homeassistant.helpers.entity_platform")
        stub_ep.AddEntitiesCallback = Any  # type: ignore[attr-defined]
        stub_uc = types.ModuleType("homeassistant.helpers.update_coordinator")
        stub_uc.CoordinatorEntity = CoordinatorEntity  # type: ignore[attr-defined]
        stub_uc.DataUpdateCoordinator = DataUpdateCoordinator  # type: ignore[attr-defined]
        stub_uc.UpdateFailed = UpdateFailed  # type: ignore[attr-defined]
        stub_util = types.ModuleType("homeassistant.util")
        stub_dt = types.ModuleType("homeassistant.util.dt")
        stub_dt.now = lambda: datetime(2026, 12, 15, 21, 0, tzinfo=UTC)  # type: ignore[attr-defined]
        stub_dt.get_default_time_zone = lambda: UTC  # type: ignore[attr-defined]
        stub_util.dt = stub_dt  # type: ignore[attr-defined]
        stub_unit_conv = types.ModuleType("homeassistant.util.unit_conversion")
        stub_unit_conv.EnergyConverter = types.SimpleNamespace(UNIT_CLASS="energy")  # type: ignore[attr-defined]
        stub_unit_conv.TemperatureConverter = types.SimpleNamespace(UNIT_CLASS="temperature")  # type: ignore[attr-defined]
        stub_unit_conv.VolumeConverter = types.SimpleNamespace(UNIT_CLASS="volume")  # type: ignore[attr-defined]

        stubs = {
            "homeassistant": stub_ha,
            "homeassistant.components": stub_comp,
            "homeassistant.components.button": stub_button,
            "homeassistant.components.recorder": stub_rec,
            "homeassistant.components.recorder.models": stub_rec_models,
            "homeassistant.components.recorder.statistics": stub_rec_stats,
            "homeassistant.config_entries": stub_cfg,
            "homeassistant.const": stub_const,
            "homeassistant.core": stub_core,
            "homeassistant.exceptions": stub_exc,
            "homeassistant.helpers": stub_helpers,
            "homeassistant.helpers.device_registry": stub_dev,
            "homeassistant.helpers.entity_platform": stub_ep,
            "homeassistant.helpers.update_coordinator": stub_uc,
            "homeassistant.util": stub_util,
            "homeassistant.util.dt": stub_dt,
            "homeassistant.util.unit_conversion": stub_unit_conv,
        }

        with patch.dict(sys.modules, stubs):
            coord_spec = importlib.util.spec_from_file_location(
                "omawatti_test_pkg.coordinator", COMPONENT_DIR / "coordinator.py"
            )
            assert coord_spec and coord_spec.loader
            coord_mod = importlib.util.module_from_spec(coord_spec)
            sys.modules["omawatti_test_pkg.coordinator"] = coord_mod
            coord_spec.loader.exec_module(coord_mod)

            btn_spec = importlib.util.spec_from_file_location(
                "omawatti_test_pkg.button", COMPONENT_DIR / "button.py"
            )
            assert btn_spec and btn_spec.loader
            btn_mod = importlib.util.module_from_spec(btn_spec)
            sys.modules["omawatti_test_pkg.button"] = btn_mod
            btn_spec.loader.exec_module(btn_mod)

        return coord_mod, btn_mod, ConfigEntryAuthFailed, UpdateFailed

    async def test_coordinator_retains_previous_data_during_outage(self) -> None:
        coord_mod, btn_mod, ConfigEntryAuthFailed, UpdateFailed = self._load_coordinator_and_button()

        class _StubClient:
            def __init__(self, exc: Exception) -> None:
                self._exc = exc

            async def async_authenticate(self, *, force: bool = False) -> tuple[str, str]:
                raise self._exc

        entry = types.SimpleNamespace(entry_id="entry-1", data={"contracts": []})

        # 1. Existing data is preserved during an active maintenance outage
        cached = {"ELE:123": {"electricity": api.MetricSummary(latest_day_total=19.66)}}
        coord = coord_mod.OmaWattiCoordinator(
            hass=object(),
            entry=entry,
            client=_StubClient(api.OmaWattiOutageError("Huoltokatko")),
        )
        coord.data = cached
        result = await coord._async_update_data()
        self.assertIs(result, cached)

        # 2. First refresh (no cached data) raises UpdateFailed (retryable), never ConfigEntryAuthFailed
        coord_initial = coord_mod.OmaWattiCoordinator(
            hass=object(),
            entry=entry,
            client=_StubClient(api.OmaWattiOutageError("Huoltokatko")),
        )
        with self.assertRaises(UpdateFailed):
            await coord_initial._async_update_data()

        # 3. Missing token/customerNumber (OmaWattiApiError) raises UpdateFailed, not ConfigEntryAuthFailed
        coord_api_err = coord_mod.OmaWattiCoordinator(
            hass=object(),
            entry=entry,
            client=_StubClient(api.OmaWattiApiError("OmaWatti response missing token or customerNumber")),
        )
        with self.assertRaises(UpdateFailed):
            await coord_api_err._async_update_data()

        # 4. Real auth failure still raises ConfigEntryAuthFailed
        coord_auth_err = coord_mod.OmaWattiCoordinator(
            hass=object(),
            entry=entry,
            client=_StubClient(api.OmaWattiAuthError("Invalid credentials")),
        )
        with self.assertRaises(ConfigEntryAuthFailed):
            await coord_auth_err._async_update_data()

        # 5. Manual refresh button stays available even when last_update_success is False
        coord_api_err.last_update_success = False
        button = btn_mod.OmaWattiRefreshButton(coord_api_err, entry)
        self.assertTrue(button.available)


class TestIntegrationMetadataFiles(unittest.TestCase):
    """Validate manifest, translations JSON, and Python syntax for all files."""

    def test_json_files_valid(self) -> None:
        for rel in (
            "manifest.json",
            "strings.json",
            "translations/fi.json",
            "translations/en.json",
        ):
            data = json.loads((COMPONENT_DIR / rel).read_text(encoding="utf-8"))
            self.assertIsInstance(data, dict)

        manifest = json.loads((COMPONENT_DIR / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["domain"], "omawatti")
        self.assertTrue(manifest["config_flow"])
        self.assertIn("recorder", manifest["dependencies"])
        self.assertEqual(manifest["requirements"], [])
        self.assertEqual(const.MIN_IMPORT_START_DATE, date(2000, 1, 1))

    def test_all_python_files_parse(self) -> None:
        for py_file in sorted(COMPONENT_DIR.glob("*.py")):
            ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))


if __name__ == "__main__":
    unittest.main()
