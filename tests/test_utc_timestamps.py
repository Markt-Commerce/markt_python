"""Rider-facing timestamps must say they are UTC (stored naive)."""

from datetime import datetime, timezone

from app.deliveries.schemas import DeliveryJobSchema
from app.libs.datetime_utils import iso_utc


def test_iso_utc_marks_naive_values_as_utc():
    assert iso_utc(datetime(2026, 12, 16, 9, 30)) == "2026-12-16T09:30:00+00:00"


def test_iso_utc_keeps_aware_values_and_none():
    aware = datetime(2026, 12, 16, 9, 30, tzinfo=timezone.utc)
    assert iso_utc(aware) == "2026-12-16T09:30:00+00:00"
    assert iso_utc(None) is None


def test_delivery_job_assigned_at_carries_offset():
    out = DeliveryJobSchema().dump({"assigned_at": datetime(2026, 12, 16, 9, 30)})
    assert out["assigned_at"] == "2026-12-16T09:30:00+00:00"
