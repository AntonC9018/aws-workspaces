"""Conservative month-to-date Compute Engine spend estimate kept by the controller.

Google's billing data and budget alerts lag by hours, so the controller meters what it can see
itself: instance run time, boot-disk lifetime, and custom image storage, priced at list prices.
"""
from __future__ import annotations

import datetime as dt
import json
import math
from pathlib import Path

# europe-west1 on-demand list prices in USD, recorded 2026-12 and rounded up. Re-check them at
# https://cloud.google.com/compute/all-pricing when changing region or when Google reprices.
# Sustained-use discounts and free-tier allowances are ignored on purpose.
MACHINE_HOURLY = {
    "e2-small": 0.0185,
    "e2-medium": 0.0369,
    "e2-standard-2": 0.0738,
    "e2-standard-4": 0.1475,
    "e2-standard-8": 0.2949,
}
EXTERNAL_IPV4_HOURLY = 0.005  # In-use external IPv4 on a standard VM.
PD_BALANCED_GB_MONTH = 0.11
IMAGE_STORAGE_GB_MONTH = 0.085
HOURS_PER_MONTH = 730
REFRESH_SECONDS = 60
RUNNING_STATES = {"PROVISIONING", "STAGING", "RUNNING", "STOPPING", "SUSPENDING"}


def _parse(value: str | None) -> dt.datetime | None:
    if not value:
        return None
    parsed = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=dt.timezone.utc)


def _iso(value: dt.datetime) -> str:
    return value.astimezone(dt.timezone.utc).isoformat()


def month_window(now: dt.datetime) -> tuple[dt.datetime, dt.datetime]:
    start = now.astimezone(dt.timezone.utc).replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    end = (start + dt.timedelta(days=32)).replace(day=1)
    return start, end


def billed_hours(start: dt.datetime | None, end: dt.datetime | None, window: tuple[dt.datetime, dt.datetime],
                 now: dt.datetime) -> int:
    """Whole hours of [start, end or now) inside the window, rounding any partial hour up."""
    if start is None:
        return 0
    lower = max(start, window[0])
    upper = min(end or now, window[1], now)
    seconds = (upper - lower).total_seconds()
    return math.ceil(seconds / 3600) if seconds > 0 else 0


def hourly_rate(size: str) -> float:
    """Machine plus external IPv4 per running hour; unknown sizes are charged at the largest size."""
    return MACHINE_HOURLY.get(size, max(MACHINE_HOURLY.values())) + EXTERNAL_IPV4_HOURLY


def projected_cost(size: str, *, run_hours: float, disk_gb: int = 0, disk_hours: float = 0) -> float:
    return (math.ceil(run_hours) * hourly_rate(size)
            + disk_gb * math.ceil(disk_hours) * PD_BALANCED_GB_MONTH / HOURS_PER_MONTH)


class SpendLedger:
    """Run intervals and storage lifetimes of every managed instance and image, persisted as JSON."""

    def __init__(self, path: Path):
        self.path = path
        self.data = json.loads(path.read_text()) if path.exists() else {}
        self.data.setdefault("instances", {})
        self.data.setdefault("images", {})

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, indent=2, sort_keys=True))
        tmp.replace(self.path)

    def is_fresh(self, now: dt.datetime) -> bool:
        refreshed = _parse(self.data.get("refreshed"))
        return refreshed is not None and (now - refreshed).total_seconds() < REFRESH_SECONDS

    def observe(self, instances: list[dict], images: list[dict], now: dt.datetime) -> None:
        """Fold one gcloud listing of all managed instances and images into the ledger."""
        seen = set()
        for raw in instances:
            seen.add(raw["name"])
            self._observe_instance(raw, now)
        for name, record in self.data["instances"].items():
            if name not in seen and not record.get("deleted"):
                # Gone since the last listing: charge until now, the latest moment it may have existed.
                record["deleted"] = _iso(now)
                for run in record["runs"]:
                    if run[1] is None:
                        run[1] = _iso(now)
        seen_images = set()
        for raw in images:
            seen_images.add(raw["name"])
            record = self.data["images"].setdefault(raw["name"], {"deleted": None})
            record["created"] = raw.get("creationTimestamp") or record.get("created") or _iso(now)
            record["disk_gb"] = int(raw.get("diskSizeGb") or record.get("disk_gb") or 0)
        for name, record in self.data["images"].items():
            if name not in seen_images and not record.get("deleted"):
                record["deleted"] = _iso(now)
        self._prune(now)
        self.data["refreshed"] = _iso(now)

    def _observe_instance(self, raw: dict, now: dt.datetime) -> None:
        labels = raw.get("labels", {})
        metadata = {item["key"]: item.get("value", "") for item in raw.get("metadata", {}).get("items", [])}
        disks = raw.get("disks") or [{}]
        record = self.data["instances"].setdefault(raw["name"], {"runs": [], "deleted": None})
        record["workspace"] = metadata.get("WorkspaceName") or record.get("workspace") or raw["name"]
        record["size"] = labels.get("instance_size") or raw.get("machineType", "").rsplit("/", 1)[-1]
        record["disk_gb"] = int(disks[0].get("diskSizeGb") or record.get("disk_gb") or 0)
        record["created"] = raw.get("creationTimestamp") or record.get("created") or _iso(now)
        record["deleted"] = None
        runs = record["runs"]
        running = raw.get("status") in RUNNING_STATES
        start = raw.get("lastStartTimestamp") or (record["created"] if running else None)
        if start and not any(run[0] == start for run in runs):
            # A newer start closes any run whose stop this ledger never saw, at the latest possible time.
            for run in runs:
                if run[1] is None:
                    run[1] = start
            runs.append([start, None])
        if not running:
            stop = raw.get("lastStopTimestamp")
            for run in runs:
                if run[1] is None:
                    run[1] = stop if stop and _parse(stop) >= _parse(run[0]) else _iso(now)

    def _prune(self, now: dt.datetime) -> None:
        """Forget storage deleted before the previous month began; it can no longer affect an estimate."""
        horizon = month_window(month_window(now)[0] - dt.timedelta(days=1))[0]
        for kind in ("instances", "images"):
            self.data[kind] = {name: record for name, record in self.data[kind].items()
                               if not record.get("deleted") or _parse(record["deleted"]) >= horizon}

    def breakdown(self, now: dt.datetime) -> dict[str, float]:
        """Month-to-date estimate per workspace name, plus one entry per custom image."""
        window = month_window(now)
        costs: dict[str, float] = {}
        for record in self.data["instances"].values():
            run_hours = sum(billed_hours(_parse(start), _parse(end), window, now) for start, end in record["runs"])
            disk_hours = billed_hours(_parse(record["created"]), _parse(record["deleted"]), window, now)
            cost = projected_cost(record["size"], run_hours=run_hours, disk_gb=record["disk_gb"], disk_hours=disk_hours)
            costs[record["workspace"]] = costs.get(record["workspace"], 0.0) + cost
        for name, record in self.data["images"].items():
            hours = billed_hours(_parse(record.get("created")), _parse(record.get("deleted")), window, now)
            cost = record["disk_gb"] * hours * IMAGE_STORAGE_GB_MONTH / HOURS_PER_MONTH
            if cost:
                costs[f"image {name}"] = cost
        return costs

    def month_to_date(self, now: dt.datetime) -> float:
        return sum(self.breakdown(now).values())
