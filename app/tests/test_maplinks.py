"""Map links (card: Live navigation from a shared Google or Apple Maps link):
the parser, the redirect following with urllib mocked (no network), and
POST /api/live/resolve."""
from __future__ import annotations

import email.message
import unittest
import urllib.error
from dataclasses import replace
from unittest import mock

from app.routing import geocode, maplinks
from app.routing.maplinks import MapLinkError, Point, Query
from app.tests.route_support import RoutesTestCase

HOCKING = ("https://www.google.com/maps/place/Hocking+Hills+State+Park/@39.43,-82.54,15z/"
           "data=!3m1!4b1!4m6!3m5!1s0x0:0x0!8m2!3d39.4349!4d-82.5393")


class ParseTest(unittest.TestCase):
    def test_google_place_pin_beats_the_viewport(self) -> None:
        self.assertEqual(maplinks.parse(HOCKING), Point(39.4349, -82.5393, "Hocking Hills State Park"))

    def test_google_viewport_is_the_last_resort(self) -> None:
        self.assertEqual(maplinks.parse("https://www.google.com/maps/@39.43,-82.54,12z"), Point(39.43, -82.54))
        self.assertEqual(maplinks.parse("https://www.google.com/maps/place/Old+Man%27s+Cave/@39.43,-82.54,15z"),
                         Point(39.43, -82.54, "Old Man's Cave"))

    def test_google_place_without_coordinates_is_a_query(self) -> None:
        self.assertEqual(maplinks.parse("https://www.google.com/maps/place/Cedar+Falls+Ohio/"), Query("Cedar Falls Ohio"))

    def test_google_query_parameters(self) -> None:
        self.assertEqual(maplinks.parse("https://maps.google.com/?q=39.96,-83.0"), Point(39.96, -83.0))
        self.assertEqual(maplinks.parse("https://www.google.com/maps?q=loc:39.96,-83.0"), Point(39.96, -83.0))
        self.assertEqual(maplinks.parse("https://www.google.com/maps/search/?api=1&query=39.1%2C-84.5"), Point(39.1, -84.5))
        self.assertEqual(maplinks.parse("https://www.google.com/maps/dir/?api=1&destination=39.1,-84.5"), Point(39.1, -84.5))
        self.assertEqual(maplinks.parse("https://maps.google.com/maps?daddr=39.1,-84.5&saddr=40,-83"), Point(39.1, -84.5))
        self.assertEqual(maplinks.parse("https://maps.google.com/maps?ll=39.1,-84.5&z=10"), Point(39.1, -84.5))
        self.assertEqual(maplinks.parse("https://www.google.com/maps?center=39.1,-84.5&zoom=9"), Point(39.1, -84.5))

    def test_google_text_queries(self) -> None:
        self.assertEqual(maplinks.parse("https://www.google.com/maps?q=Ash+Cave+Ohio"), Query("Ash Cave Ohio"))
        self.assertEqual(maplinks.parse("https://www.google.com/maps/search/?api=1&query=Ash%20Cave"), Query("Ash Cave"))
        self.assertEqual(maplinks.parse("https://www.google.com/maps/dir/?api=1&destination=Ash+Cave"), Query("Ash Cave"))
        self.assertEqual(maplinks.parse("https://maps.google.com/maps?daddr=Ash+Cave"), Query("Ash Cave"))
        self.assertEqual(maplinks.parse("https://www.google.com/maps/search/coffee+near+me/"), Query("coffee near me"))

    def test_google_directions_end_at_the_last_stop(self) -> None:
        self.assertEqual(maplinks.parse("https://www.google.com/maps/dir/Columbus,+OH/Ash+Cave,+OH/@39.5,-82.5,10z"),
                         Query("Ash Cave, OH"))
        self.assertEqual(maplinks.parse("https://www.google.com/maps/dir/Columbus/39.4,-82.5/@39.5,-82.5,10z"), Point(39.4, -82.5))
        pinned = ("https://www.google.com/maps/dir/A/B/@39.5,-82.5,10z/data=!4m4!4m3!1m0!1m0!3m1!3d40.1!4d-83.1"
                  "!3d39.4349!4d-82.5393")
        self.assertEqual(maplinks.parse(pinned), Point(39.4349, -82.5393, "B"))

    def test_google_regional_domains(self) -> None:
        self.assertEqual(maplinks.parse("https://www.google.de/maps/@48.1,11.5,12z"), Point(48.1, 11.5))
        self.assertEqual(maplinks.parse("https://maps.google.co.uk/?q=51.5,-0.1"), Point(51.5, -0.1))

    def test_apple(self) -> None:
        self.assertEqual(maplinks.parse("https://maps.apple.com/?ll=39.96,-83.0&q=Columbus"), Point(39.96, -83.0, "Columbus"))
        self.assertEqual(maplinks.parse("https://maps.apple.com/?daddr=39.1,-84.5"), Point(39.1, -84.5))
        self.assertEqual(maplinks.parse("https://maps.apple.com/place?coordinate=39.1,-84.5&name=Falls"), Point(39.1, -84.5, "Falls"))
        self.assertEqual(maplinks.parse("https://maps.apple.com/?sll=39.1,-84.5"), Point(39.1, -84.5))
        self.assertEqual(maplinks.parse("https://maps.apple.com/?q=Ash+Cave"), Query("Ash Cave"))
        self.assertEqual(maplinks.parse("https://maps.apple.com/?address=1+Main+St,+Columbus,+OH"), Query("1 Main St, Columbus, OH"))
        self.assertEqual(maplinks.parse("https://maps.apple.com/?name=Ash%20Cave"), Query("Ash Cave"))
        self.assertEqual(maplinks.parse("https://maps.apple/p/abc123"), None)

    def test_out_of_range_and_other_links_are_nothing(self) -> None:
        self.assertIsNone(maplinks.parse("https://maps.apple.com/?ll=91,-83"))
        self.assertIsNone(maplinks.parse("https://maps.google.com/?q=39.1,-181"))
        self.assertIsNone(maplinks.parse("https://example.com/maps?q=39.1,-84.5"))
        self.assertIsNone(maplinks.parse("https://www.google.com/search?q=39.1,-84.5"))
        self.assertIsNone(maplinks.parse("https://google.evil.com/maps?q=39.1,-84.5"))
        self.assertIsNone(maplinks.parse("not a url"))

    def test_first_url_in_shared_text(self) -> None:
        self.assertEqual(maplinks.first_url("Hocking Hills State Park\nhttps://maps.app.goo.gl/AbC123xyz"),
                         "https://maps.app.goo.gl/AbC123xyz")
        self.assertEqual(maplinks.first_url("see (https://maps.apple.com/?ll=1,2)."), "https://maps.apple.com/?ll=1,2")
        self.assertIsNone(maplinks.first_url("no link here"))


class FakeResponse:
    def close(self) -> None:
        pass


def redirect(url: str, location: str, code: int = 302) -> urllib.error.HTTPError:
    headers = email.message.Message()
    headers["Location"] = location
    return urllib.error.HTTPError(url, code, "Found", headers, None)


class FakeOpener:
    """Stands for urllib's opener: routes maps a URL to a redirect target, an
    exception or None (a 200). Every request is kept."""

    def __init__(self, routes: dict[str, object], head_refused: bool = False) -> None:
        self.routes, self.requests, self.head_refused = routes, [], head_refused

    def open(self, request, timeout=None):  # type: ignore[no-untyped-def]
        self.requests.append((request.get_method(), request.full_url))
        if self.head_refused and request.get_method() == "HEAD":
            raise urllib.error.HTTPError(request.full_url, 405, "no", email.message.Message(), None)
        target = self.routes.get(request.full_url)
        if isinstance(target, Exception):
            raise target
        if isinstance(target, str):
            raise redirect(request.full_url, target)
        return FakeResponse()


def patched(opener: FakeOpener):  # type: ignore[no-untyped-def]
    return mock.patch("urllib.request.build_opener", return_value=opener)


SHORT = "https://maps.app.goo.gl/AbC123xyz"


class ResolveTest(unittest.TestCase):
    def test_shared_text_with_a_short_link(self) -> None:
        opener = FakeOpener({SHORT: HOCKING})
        with patched(opener):
            found = maplinks.resolve(f"Hocking Hills State Park\n{SHORT}")
        self.assertEqual(found, Point(39.4349, -82.5393, "Hocking Hills State Park"))
        self.assertEqual(opener.requests, [("HEAD", SHORT)])

    def test_full_links_are_not_fetched(self) -> None:
        with patched(FakeOpener({})) as opener:
            self.assertEqual(maplinks.resolve(HOCKING), Point(39.4349, -82.5393, "Hocking Hills State Park"))
            self.assertEqual(maplinks.resolve("Go here https://maps.apple.com/?daddr=39.1,-84.5"), Point(39.1, -84.5))
        opener.assert_not_called()

    def test_text_without_a_map_link_is_nothing_and_fetches_nothing(self) -> None:
        with patched(FakeOpener({})) as opener:
            self.assertIsNone(maplinks.resolve("lunch at noon"))
            self.assertIsNone(maplinks.resolve("https://example.com/maps?q=1,2"))
        opener.assert_not_called()

    def test_relative_redirects_and_an_apple_short_link(self) -> None:
        apple = "https://maps.apple/p/abc123"
        opener = FakeOpener({apple: "https://maps.apple.com/p/abc123", "https://maps.apple.com/p/abc123": "/?ll=39.96,-83.0&q=Columbus"})
        with patched(opener):
            self.assertEqual(maplinks.resolve(apple), Point(39.96, -83.0, "Columbus"))

    def test_google_consent_redirect_is_read_not_fetched(self) -> None:
        consent = "https://consent.google.com/m?continue=https%3A%2F%2Fwww.google.com%2Fmaps%2Fplace%2FAsh%2BCave%2F%4039.4%2C-82.5%2C15z&gl=DE"
        opener = FakeOpener({SHORT: "https://www.google.com/maps/place/Ash+Cave/data=!4m2", "https://www.google.com/maps/place/Ash+Cave/data=!4m2": consent})
        with patched(opener):
            found = maplinks.resolve(SHORT)
        # The place name alone is a query; the consent page's continue= gives the viewport version.
        self.assertEqual(found, Query("Ash Cave"))
        self.assertNotIn(consent, [url for _, url in opener.requests])
        opener = FakeOpener({SHORT: consent})
        with patched(opener):
            self.assertEqual(maplinks.resolve(SHORT), Point(39.4, -82.5, "Ash Cave"))

    def test_head_refused_falls_back_to_get(self) -> None:
        opener = FakeOpener({SHORT: HOCKING}, head_refused=True)
        with patched(opener):
            self.assertEqual(maplinks.resolve(SHORT).lat, 39.4349)  # type: ignore[union-attr]
        self.assertEqual(opener.requests, [("HEAD", SHORT), ("GET", SHORT)])

    def test_off_allowlist_hop_is_refused_and_never_fetched(self) -> None:
        opener = FakeOpener({SHORT: "https://evil.example.com/maps?q=1,2"})
        with patched(opener), self.assertRaises(MapLinkError):
            maplinks.resolve(SHORT)
        self.assertEqual(opener.requests, [("HEAD", SHORT)])
        for target in ("http://www.google.com/maps?q=1,2", "https://www.google.com@evil.example.com/", "https://www.google.com:8443/x"):
            with patched(FakeOpener({SHORT: target})), self.assertRaises(MapLinkError, msg=target):
                maplinks.resolve(SHORT)

    def test_hop_cap(self) -> None:
        def chain(length: int) -> FakeOpener:
            urls = [SHORT] + [f"https://goo.gl/maps/h{i}" for i in range(1, length + 1)]
            routes: dict[str, object] = {urls[i]: urls[i + 1] for i in range(length)}
            routes[urls[length]] = "https://www.google.com/maps/@39.5,-82.5,10z"
            return FakeOpener(routes)

        with patched(chain(maplinks.MAX_HOPS - 1)):
            self.assertEqual(maplinks.resolve(SHORT), Point(39.5, -82.5))
        with patched(chain(maplinks.MAX_HOPS + 1)), self.assertRaises(MapLinkError):
            maplinks.resolve(SHORT)

    def test_network_and_http_errors(self) -> None:
        with patched(FakeOpener({SHORT: urllib.error.URLError("no route")})), self.assertRaises(MapLinkError):
            maplinks.resolve(SHORT)
        with patched(FakeOpener({SHORT: TimeoutError()})), self.assertRaises(MapLinkError):
            maplinks.resolve(SHORT)
        gone = urllib.error.HTTPError(SHORT, 404, "gone", email.message.Message(), None)
        with patched(FakeOpener({SHORT: gone})), self.assertRaises(MapLinkError):
            maplinks.resolve(SHORT)

    def test_short_link_that_lands_on_nothing_useful(self) -> None:
        with patched(FakeOpener({SHORT: "https://www.google.com/maps/"})):
            self.assertIsNone(maplinks.resolve(SHORT))


class LiveResolveApiTest(RoutesTestCase):
    def send(self, text: str) -> tuple[int, dict]:
        return self.call("POST", "/api/live/resolve", cookie=self.user_cookie,
                         body={"text": text, "csrf_token": self.csrf(self.user_cookie)})

    def test_point_from_a_full_link(self) -> None:
        status, reply = self.send(f"Hocking Hills State Park\n{HOCKING}")
        self.assertEqual(status, 200, reply)
        self.assertEqual(reply, {"lat": 39.4349, "lon": -82.5393, "label": "Hocking Hills State Park"})

    def test_point_from_a_short_link(self) -> None:
        with patched(FakeOpener({SHORT: HOCKING})):
            status, reply = self.send(SHORT)
        self.assertEqual((status, reply["lat"]), (200, 39.4349))

    def test_query_goes_through_place_search(self) -> None:
        with mock.patch("app.routing.geocode.search", return_value=[geocode.Place("Ash Cave, Ohio", 39.4, -82.5)]) as search:
            status, reply = self.send("https://maps.apple.com/?q=Ash+Cave")
        self.assertEqual((status, reply), (200, {"lat": 39.4, "lon": -82.5, "label": "Ash Cave, Ohio"}))
        self.assertEqual(search.call_args.args[1], "Ash Cave")

    def test_query_with_no_match_or_search_off(self) -> None:
        with mock.patch("app.routing.geocode.search", return_value=[]):
            self.assertEqual(self.send("https://maps.apple.com/?q=Nowhere")[0], 404)
        with mock.patch("app.routing.geocode.search", side_effect=geocode.GeocodeError("down")):
            self.assertEqual(self.send("https://maps.apple.com/?q=Nowhere")[0], 404)
        file = self.holder.get().file
        self.set_config(file=replace(file, routing=replace(file.routing, geocoder_url="")))
        self.assertEqual(self.send("https://maps.apple.com/?q=Nowhere")[0], 404)

    def test_bad_text_and_unfollowable_links(self) -> None:
        self.assertEqual(self.send("lunch at noon")[0], 400)
        self.assertEqual(self.send("https://example.com/")[0], 400)
        self.assertEqual(self.call("POST", "/api/live/resolve", cookie=self.user_cookie,
                                   body={"text": "", "csrf_token": self.csrf(self.user_cookie)})[0], 400)
        with patched(FakeOpener({SHORT: "https://evil.example.com/"})):
            self.assertEqual(self.send(SHORT)[0], 400)


if __name__ == "__main__":
    unittest.main()
