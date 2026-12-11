"""Deep links to check or book a leg on Skyscanner (the Google Flights link comes from the provider)."""

from __future__ import annotations

from datetime import date


def skyscanner_url(
    from_airport: str, to_airport: str, day: date, adults: int = 1, *,
    return_day: date | None = None, seat: str = "economy",
) -> str:
    dates = f"{day:%y%m%d}/{return_day:%y%m%d}" if return_day is not None else f"{day:%y%m%d}"
    cabin = seat.replace("-", "")
    return (
        f"https://www.skyscanner.net/transport/flights/{from_airport.lower()}/{to_airport.lower()}/"
        f"{dates}/?adultsv2={adults}&cabinclass={cabin}&rtn={int(return_day is not None)}"
    )
