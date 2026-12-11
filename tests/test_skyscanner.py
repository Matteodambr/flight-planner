from dataclasses import replace
from datetime import datetime
from decimal import Decimal

import pytest

from flight_planner import cli, skyscanner
from flight_planner.models import FareQuote, FlightOption, Segment
from flight_planner.report import combo_table
from flight_planner.skyscanner import _candidate_urls, _check_winners, _exact_segments, _price

from .test_combine_report import _run


@pytest.mark.parametrize(("args", "checks"), [([], 1), (["--no-skyscanner"], 0), (["--dry-run"], 0)])
def test_cli_checks_skyscanner_by_default(cfg, tmp_path, monkeypatch, args, checks):
    calls = []
    monkeypatch.setattr(cli, "load_config", lambda path: cfg)
    monkeypatch.setattr(cli, "run_searches", lambda *args: {})
    monkeypatch.setattr(cli, "write_all", lambda *args, **kwargs: None)
    monkeypatch.setattr(skyscanner, "reprice_city_winners", lambda *args: calls.append(args))
    assert cli.main(["--cache-dir", str(tmp_path), *args]) == 0
    assert len(calls) == checks


def test_match_checks_segment_airports_numbers_and_local_times():
    outbound = Segment("MXP", "AMS", datetime(2027, 3, 5, 18, 20), datetime(2027, 3, 5, 20, 20), 120, "U2 3855")
    flight = FlightOption(41, ("easyJet",), (outbound,))
    snapshot = """
  - generic: Leg 1 flight with easyJet. Flight number EZY3855.
  - generic: Departing from Milan Malpensa, 18:20, 5 March 2027.
  - generic: 18:20
  - generic: MXP Milan Malpensa
  - generic: Arriving at Amsterdam Schiphol, 20:20, 5 March 2027.
  - generic: 20:20
  - generic: AMS Amsterdam Schiphol
  - heading "Book your ticket" [level=2]
  - generic: Prices in GBP
  - generic: Prices in GBP •
  - paragraph: £125 total.
  - paragraph: £121 total.
"""
    visible = "EZY3855\n18:20\nMXP Milan Malpensa\nDirect\n20:20\nAMS Amsterdam Schiphol"
    assert _exact_segments(snapshot, visible, (flight,))
    wrong_airport = replace(flight, segments=(replace(outbound, from_airport="LIN"),))
    assert not _exact_segments(snapshot, visible, (wrong_airport,))
    assert not _exact_segments(snapshot.replace("EZY3855", "EZY3854"), visible, (flight,))
    assert not _exact_segments(snapshot.replace("20:20", "20:25"), visible, (flight,))
    assert not _exact_segments(snapshot, visible.replace("MXP Milan Malpensa", "AMS Amsterdam Schiphol"), (flight,))
    assert _price(snapshot) == FareQuote(Decimal("121"), "GBP")
    assert _price(snapshot.replace("GBP •", "EUR •")) is None


def test_cards_filter_by_times_and_search_route():
    outbound = Segment("MXP", "AMS", datetime(2027, 3, 5, 18, 20), datetime(2027, 3, 5, 20, 20), 120, "U2 3855")
    inbound = Segment("AMS", "MXP", datetime(2027, 3, 8, 21, 15), datetime(2027, 3, 8, 22, 55), 100, "U2 3856")
    options = tuple(FlightOption(50, ("easyJet",), (segment,)) for segment in (outbound, inbound))
    search = "https://www.skyscanner.net/transport/flights/mxp/ams/270305/270308/"
    card = ('  - link "Flight option 5: Total cost £121. Outbound flight with easyJet. Departing at 18:20, '
            'arriving at 20:20. Inbound flight with easyJet. Departing at 21:15, arriving at 22:55.":\n')
    link = search + "itinerary/example"
    snapshot = card + "    - /url: " + link
    assert _candidate_urls(snapshot, search, options) == [link]
    assert not _candidate_urls(snapshot.replace("22:55", "22:35"), search, options)
    assert not _candidate_urls(snapshot.replace("www.skyscanner.net", "example.test"), search, options)


def test_repricing_reports_partial_and_complete_matches(cfg, tmp_path):
    _, _, ranked = _run(cfg, tmp_path)
    winner = next(city.best for window in ranked for city in window.cities if city.best)
    price = FareQuote(Decimal("100"), "GBP")
    requests = []

    def lookup(url, options):
        requests.append((url, options))
        if len(options) == 2 or options[0].destination == "NUE":
            return None
        return price

    _check_winners([winner], cfg, lookup)
    assert winner.skyscanner["A"].total == FareQuote(Decimal("200"), "GBP")
    assert winner.skyscanner["B"].outbound == price
    assert winner.skyscanner["B"].inbound is None
    assert winner.skyscanner["B"].total is None
    assert sum(len(options) == 1 for _, options in requests) == 4
    partial = combo_table([winner], cfg)[-1]
    assert "Skyscanner out GBP 100.00 · back unmatched" in partial
    assert "Skyscanner GBP 300.00" not in partial
    winner.skyscanner["B"] = replace(winner.skyscanner["B"], inbound=price)
    assert "Skyscanner GBP 400.00" in combo_table([winner], cfg)[-1]
