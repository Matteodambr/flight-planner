"""Best-effort repricing of the highest-ranked itinerary for each city."""

from __future__ import annotations

import re
from calendar import month_name
from collections.abc import Callable
from datetime import datetime
from decimal import Decimal
from shutil import which
from urllib.parse import urljoin, urlsplit

from .combine import Combo, WindowResult, sort_key
from .config import Config
from .links import skyscanner_url
from .models import FareCheck, FareQuote, FlightOption, Segment

_CARD = re.compile(r"^Flight option \d+: Total cost ")
_CARD_LINE = re.compile(r"\blink [\"']?Flight option \d+: Total cost ")
_TOTAL = re.compile(r"^(?:[A-Z]{2,3})?[£€$¥]?\s*(\d+(?:,\d{3})*(?:\.\d{1,2})?) total\.$")
_NUMBER = re.compile(r"Flight number ([A-Z0-9 ]+)\.", re.IGNORECASE)
_CARRIER_CODES = {"U2": "EZY", "EC": "EJU", "DS": "EZS", "KL": "KLM", "LH": "DLH", "FR": "RYR"}
_BLOCK_TEXT = re.compile(r"verify (?:that )?you are human|unusual traffic|automated (?:traffic|access)|access denied", re.I)


class SiteBlocked(Exception):
    """Stop the Skyscanner pass when the site refuses the browser."""


def _english_date(value: datetime) -> str:
    return f"{value.day} {month_name[value.month]} {value.year}"


def _flight_numbers(segment: Segment) -> set[str]:
    number = segment.flight_number.replace(" ", "").upper()
    if not number:
        return set()
    carrier, suffix = number[:2], number[2:]
    return {number, _CARRIER_CODES.get(carrier, carrier) + suffix}


def _exact_segments(snapshot: str, visible_text: str, options: tuple[FlightOption, ...]) -> bool:
    segments = [segment for option in options for segment in option.segments]
    details = _NUMBER.split(snapshot.split('heading "Book your ticket"')[0])
    if len(details) != 2 * len(segments) + 1:
        return False
    for segment, (number, description) in zip(segments, zip(details[1::2], details[2::2])):
        if number.replace(" ", "").upper() not in _flight_numbers(segment):
            return False
        code = number.replace(" ", "")
        airports = re.search(
            rf"(?m)\b{re.escape(code)}[^\S\n]*$"
            rf"[\s\S]{{0,150}}?\b{segment.departure:%H:%M}\s+{segment.from_airport}\b"
            rf"[\s\S]{{0,150}}?\b{segment.arrival:%H:%M}\s+{segment.to_airport}\b",
            visible_text,
        )
        if airports is None:
            return False
        visible_text = visible_text[airports.end():]
        for label, when in (
            ("Departing from", segment.departure),
            ("Arriving at", segment.arrival),
        ):
            time_and_date = f"{when:%H:%M}, {_english_date(when)}"
            if not re.search(rf"{label} [^\n]+?, {re.escape(time_and_date)}\.", description):
                return False
    return True


def _candidate_urls(snapshot: str, search_url: str, options: tuple[FlightOption, ...]) -> list[str]:
    """Use the cards to shortlist detail pages. Only the detail page can confirm a fare."""
    urls = []
    card = ""
    search = urlsplit(search_url)
    prefix = search.path.rstrip("/") + "/itinerary/"
    for line in snapshot.splitlines():
        if "Flight option " in line and "link " in line:
            card = line if _CARD_LINE.search(line) else ""
        elif card and "- /url: " in line:
            url = urljoin(search_url, line.split("- /url: ", 1)[1].strip())
            target = urlsplit(url)
            if (target.scheme, target.netloc) == (search.scheme, search.netloc) and target.path.startswith(prefix):
                legs = card.split("Inbound flight with ") if len(options) == 2 else [card]
                if len(legs) == len(options) and all(
                    f"at {option.departure:%H:%M}" in leg and f"at {option.arrival:%H:%M}" in leg
                    for leg, option in zip(legs, options)
                ):
                    urls.append(url)
            card = ""
    return list(dict.fromkeys(urls))


def _price(snapshot: str) -> FareQuote | None:
    _, heading, offers = snapshot.partition('heading "Book your ticket"')
    if not heading:
        return None
    currencies = set(re.findall(r"\bPrices in ([A-Z]{3})\b", offers))
    prices = []
    for line in offers.splitlines():
        label = line.partition(": ")[2].strip('"')
        if match := _TOTAL.fullmatch(label):
            prices.append(Decimal(match[1].replace(",", "")))
    if len(currencies) != 1 or not prices:
        return None
    return FareQuote(min(prices), currencies.pop())


def _visit(page, url: str) -> None:
    response = page.goto(url, wait_until="domcontentloaded", timeout=25_000)
    if response and response.status in (403, 429):
        raise SiteBlocked(f"Skyscanner returned HTTP {response.status}")
    if _BLOCK_TEXT.search(page.title()):
        raise SiteBlocked("Skyscanner refused the browser")


def _check_block(page) -> None:
    if _BLOCK_TEXT.search(page.locator("body").inner_text(timeout=3_000)):
        raise SiteBlocked("Skyscanner refused the browser")


def _quote(page, url: str, options: tuple[FlightOption, ...], timeout_error) -> FareQuote | None:
    _visit(page, url)
    try:
        cards = page.get_by_role("link", name=_CARD)
        consent = page.get_by_role("button", name="Accept essential only")
        cards.or_(consent).first.wait_for(timeout=18_000)
        if consent.is_visible():
            consent.click(timeout=3_000)
        cards.first.wait_for(timeout=18_000)
    except timeout_error:
        _check_block(page)
        return None

    candidates = _candidate_urls(page.locator("body").aria_snapshot(), url, options)
    more = page.get_by_role("button", name="Show more flights", exact=True)
    if not candidates and more.is_visible():
        more.click(timeout=3_000)
        candidates = _candidate_urls(page.locator("body").aria_snapshot(), url, options)
    for candidate in candidates[:2]:
        _visit(page, candidate)
        try:
            detail_heading = page.get_by_role("heading", name="Flight details", exact=True)
            welcome = page.get_by_role("button", name="Continue", exact=True)
            detail_heading.or_(welcome).first.wait_for(timeout=12_000)
            if welcome.is_visible():
                welcome.click(timeout=3_000)
            detail_heading.wait_for(timeout=12_000)
            details = page.get_by_role("button", name=re.compile(r"^Leg \d+.*Details$"), expanded=False)
            for button in details.all():
                if button.is_visible():
                    button.click(timeout=3_000)
            page.get_by_text(re.compile(r"^Prices in [A-Z]{3}$")).first.wait_for(timeout=12_000)
            page.get_by_text(_TOTAL).first.wait_for(timeout=12_000)
            page.get_by_role("heading", name="Book your ticket", exact=True).wait_for(timeout=12_000)
        except timeout_error:
            _check_block(page)
            continue
        snapshot = page.locator("body").aria_snapshot()
        if _exact_segments(snapshot, page.locator("main").inner_text(), options):
            quote = _price(snapshot)
            if quote is not None:
                return quote
    return None


def _check_winners(
    winners: list[Combo], cfg: Config, lookup: Callable[[str, tuple[FlightOption, ...]], FareQuote | None],
) -> None:
    for combo in winners:
        for traveler in cfg.travelers:
            outbound, inbound = (pick.option for pick in combo.legs[traveler.name])
            filters = traveler.filters
            baggage_or_fare_rules = any(
                getattr(filters, key) if getattr(filters, key) is not None else getattr(cfg.filters, key)
                for key in ("carry_on_bags", "checked_bags", "exclude_basic_economy")
            )
            if baggage_or_fare_rules:
                combo.skyscanner[traveler.name] = FareCheck(note="Baggage or fare restrictions require verification")
                continue
            seat = filters.seat or cfg.filters.seat or "economy"
            if outbound.origin == inbound.destination and outbound.destination == inbound.origin:
                url = skyscanner_url(outbound.origin, outbound.destination, outbound.departure.date(),
                                     return_day=inbound.departure.date(), seat=seat)
                fare = lookup(url, (outbound, inbound))
                if fare is not None:
                    combo.skyscanner[traveler.name] = FareCheck(round_trip=fare)
                    continue
            out_fare = lookup(skyscanner_url(outbound.origin, outbound.destination, outbound.departure.date(),
                                           seat=seat), (outbound,))
            combo.skyscanner[traveler.name] = FareCheck(outbound=out_fare)
            back_fare = lookup(skyscanner_url(inbound.origin, inbound.destination, inbound.departure.date(),
                                            seat=seat), (inbound,))
            combo.skyscanner[traveler.name] = FareCheck(outbound=out_fare, inbound=back_fare)


def reprice_city_winners(results: list[WindowResult], cfg: Config) -> str | None:
    winners = {}
    for combo in sorted((c for wr in results for cr in wr.cities for c in cr.combos), key=sort_key(cfg)):
        winners.setdefault(combo.city, combo)
    if not winners:
        return "No ranked trips to check."
    from playwright.sync_api import Error, TimeoutError, sync_playwright

    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(executable_path=which("chromium"))
            page = browser.new_page(locale="en-GB")
            page.set_default_timeout(8_000)
            checked = {}

            def lookup(url: str, options: tuple[FlightOption, ...]) -> FareQuote | None:
                key = (url, tuple(o.segments for o in options))
                if key not in checked:
                    try:
                        checked[key] = _quote(page, url, options, TimeoutError)
                    except TimeoutError:
                        _check_block(page)
                        checked[key] = None
                return checked[key]

            _check_winners(list(winners.values()), cfg, lookup)
    except SiteBlocked as exc:
        return str(exc)
    except Error as exc:
        if "Executable doesn't exist" in str(exc):
            return "Chromium is missing. Run `uv run playwright install chromium` to enable fare checks."
        return f"Browser check ended ({str(exc).splitlines()[0]})."
    return None
