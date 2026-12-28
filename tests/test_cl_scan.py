"""Tests for cl_scan.py with Craigslist's API replaced by canned answers (no network).
Rows follow the shape of the real search API; titles, IDs and places are made up."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import cl_scan  # noqa: E402

AREAS = [
    {"AreaID": 1, "Hostname": "sfbay", "Abbreviation": "sfo", "Country": "US", "Latitude": 37.5, "Longitude": -122.25},
    {"AreaID": 36, "Hostname": "denver", "Abbreviation": "den", "Country": "US",
     "Latitude": 39.7392, "Longitude": -104.9903},
    {"AreaID": 99, "Hostname": "nowhere", "Abbreviation": "nwh", "Country": "US"},  # no coordinates
]
DECODE = {"minPostingId": 8000000000, "minPostedDate": 1760000000,
          "locations": [[1, "denver", "den"], [36, "denver", None]], "locationDescriptions": ["", "Downtown"]}
ROW = [12345, 3600, 7, 249, "1:1~39.74~-105.02", "0lM0CI", [13, "KEY123"],
       [4, "3:00L0L_abcDEF_0lM0CI", "3:00T0T_ghiJKL_0lM0CI"], [6, "example-ssd-1tb"], [10, "$249"],
       "Example 1TB SSD"]
ROW_NO_PHOTO = [12346, 7200, 7, -1, "", "0lM0CI", [13, "KEY124"], [6, "example-free"], "Free example"]


def answer(items):
    return {"data": {"items": items, "decode": DECODE, "totalResultCount": len(items)}}


@mock.patch.object(cl_scan, "load_areas", lambda: AREAS)
class Scan(unittest.TestCase):
    def test_decode_item(self):
        item = cl_scan.decode_item(ROW, DECODE, "denver")
        self.assertEqual(item["id"], 8000012345)
        self.assertEqual((item["title"], item["price"], item["price_text"]), ("Example 1TB SSD", 249, "$249"))
        self.assertEqual(item["url"], "https://www.craigslist.org/view/d/example-ssd-1tb/KEY123")
        self.assertEqual((item["latitude"], item["longitude"], item["neighborhood"]), (39.74, -105.02, "Downtown"))
        self.assertEqual(item["image_count"], 2)
        self.assertEqual(item["image_url"], "https://images.craigslist.org/00L0L_abcDEF_0lM0CI_300x300.jpg")
        self.assertEqual(item["image_urls"][1], "https://images.craigslist.org/00T0T_ghiJKL_0lM0CI_600x450.jpg")

    def test_decode_item_without_photo_or_price(self):
        item = cl_scan.decode_item(ROW_NO_PHOTO, DECODE, "denver")
        self.assertIsNone(item["price"])
        self.assertIsNone(item["image_url"])
        self.assertEqual((item["image_urls"], item["image_count"]), ([], 0))

    def test_nearest_area(self):
        self.assertEqual(cl_scan.nearest_area(40.02, -105.27)["Hostname"], "denver")
        self.assertEqual(cl_scan.nearest_area(37.77, -122.42)["Hostname"], "sfbay")

    def test_distance_miles(self):
        self.assertAlmostEqual(cl_scan.distance_miles(39.7400, -104.9900, 40.0150, -105.2705), 24.1, delta=0.5)

    def test_search_by_point(self):
        urls = []

        def fetch(url, timeout=30):
            urls.append(url)
            return answer([ROW, ROW_NO_PHOTO])

        with mock.patch.object(cl_scan, "http_get_json", fetch):
            out = cl_scan.run_search({"latitude": 39.74, "longitude": -104.99, "radius_miles": 10,
                                      "query": "ssd", "max_price": 300})
        self.assertEqual(out["site"], "denver")
        self.assertIn("batch=36-0-360-0-0", urls[0])
        for part in ("lat=39.74", "lon=-104.99", "search_distance=10", "query=ssd", "max_price=300"):
            self.assertIn(part, urls[0])
        self.assertIn("lat=39.74", out["browser_url"])
        self.assertAlmostEqual(out["results"][0]["distance_miles"], 1.6, delta=0.3)
        self.assertNotIn("distance_miles", out["results"][1])  # no location given

    def test_search_by_site_has_no_distance(self):
        with mock.patch.object(cl_scan, "http_get_json", lambda url, timeout=30: answer([ROW])):
            out = cl_scan.run_search({"site": "denver", "query": "ssd"})
        self.assertNotIn("lat=", out["browser_url"])
        self.assertNotIn("distance_miles", out["results"][0])

    def test_search_needs_a_place(self):
        with self.assertRaisesRegex(cl_scan.ScanError, "site"):
            cl_scan.run_search({"query": "ssd"})
        with self.assertRaisesRegex(cl_scan.ScanError, "out of range"):
            cl_scan.run_search({"latitude": 95, "longitude": 0})

    def test_filters(self):
        rows = [ROW, ROW_NO_PHOTO]
        with mock.patch.object(cl_scan, "http_get_json", lambda url, timeout=30: answer(rows)):
            out = cl_scan.run_search({"site": "denver", "require_price": True})
            self.assertEqual([r["title"] for r in out["results"]], ["Example 1TB SSD"])
            out = cl_scan.run_search({"site": "denver", "exclude_words": ["ssd"]})
            self.assertEqual([r["title"] for r in out["results"]], ["Free example"])

    def test_nearby_padding_is_dropped(self):
        far = [ROW[0] + 50, 3600, 7, 99, "1:1~36.50~-79.50", "0lM0CI", [13, "KEY125"], "Far away post"]
        reply = answer([ROW, ROW_NO_PHOTO, far])
        reply["data"]["firstNearbyResultId"] = DECODE["minPostingId"] + far[0]
        with mock.patch.object(cl_scan, "http_get_json", lambda url, timeout=30: reply):
            out = cl_scan.run_search({"site": "denver", "query": "ssd"})
            self.assertEqual([r["title"] for r in out["results"]], ["Example 1TB SSD", "Free example"])
            out = cl_scan.run_search({"site": "denver", "query": "ssd", "include_nearby": True})
            self.assertEqual(len(out["results"]), 3)

    def test_radius_is_enforced(self):
        far = [ROW[0] + 50, 3600, 7, 99, "1:1~36.50~-79.50", "0lM0CI", [13, "KEY125"], "Far away post"]
        with mock.patch.object(cl_scan, "http_get_json", lambda url, timeout=30: answer([ROW, ROW_NO_PHOTO, far])):
            out = cl_scan.run_search({"latitude": 39.74, "longitude": -104.99, "radius_miles": 10})
        # The 70-mile post goes; the one without a location stays.
        self.assertEqual([r["title"] for r in out["results"]], ["Example 1TB SSD", "Free example"])

    def test_title_mentions(self):
        self.assertTrue(cl_scan.title_mentions("Ring Indoor Cam (1st Gen)", "pet cam"))
        self.assertTrue(cl_scan.title_mentions("Nikon camera body", "cam"))       # prefix
        self.assertTrue(cl_scan.title_mentions("Two dressers", "dresser"))         # plural
        self.assertFalse(cl_scan.title_mentions("Wanted OLD Motorcycles CALL", "pet cam"))
        self.assertTrue(cl_scan.title_mentions("anything", "the"))                 # nothing to match

    def test_wanted_ad(self):
        self.assertTrue(cl_scan.is_wanted_ad({"title": "WANTED old motorcycles", "price": None}))
        self.assertTrue(cl_scan.is_wanted_ad({"title": "We buy cameras, CASH PAID", "price": None}))
        self.assertFalse(cl_scan.is_wanted_ad({"title": "Wanted: gone, selling my bike", "price": 50}))
        self.assertFalse(cl_scan.is_wanted_ad({"title": "Free couch", "price": None}))

    def test_stuffing_reason(self):
        normal = ("Selling my Trek road bike. It has new tires and was tuned up last month. "
                  "Shifts well, a few scratches on the frame. Size 56 cm, fits riders 5'9 to 6'1. ") * 3
        self.assertIsNone(cl_scan.stuffing_reason(normal))
        self.assertIsNone(cl_scan.stuffing_reason("Specs: 1TB, NVMe, PCIe 4, M.2, 7000 MB/s"))  # short list
        commas = "Call now. " + ", ".join(f"word{n}" for n in range(80))
        self.assertIn("keyword list", cl_scan.stuffing_reason(commas))
        spaces = " ".join(f"brand{n} model{n}" for n in range(100))
        self.assertEqual(cl_scan.stuffing_reason(spaces), "description is mostly keywords")

    def test_post_text(self):
        page = ('<html><section id="postingbody"><div class="print-information print-qrcode-container">'
                '<p class="print-qrcode-label">QR Code Link to This Post</p></div>Great &amp; cheap<br>bike'
                '</section></html>')
        self.assertEqual(cl_scan.post_text(page).split(), ["Great", "&", "cheap", "bike"])

    def test_spam_check(self):
        stuffed = '<section id="postingbody">' + ", ".join(f"kw{n}" for n in range(100)) + "</section>"
        normal = '<section id="postingbody">' + ("A cam that watches the pets while you are out. " * 10) + "</section>"
        pages = {"https://www.craigslist.org/view/d/stuffed/S1": stuffed,
                 "https://www.craigslist.org/view/d/normal/N1": normal}
        fetched = []

        def fetch(url, timeout=30):
            fetched.append(url)
            return pages[url]

        def row(n, price, slug, key, title):
            return [n, 3600, 7, price, "1:1~39.74~-105.02", "0lM0CI", [13, key], [6, slug], title]

        rows = [row(1, 40, "ring", "R1", "Ring Indoor Cam"),                  # title matches: no fetch
                row(2, -1, "wanted", "W1", "WANTED old motorcycles CASH"),    # wanted, no price
                row(3, 10, "stuffed", "S1", "Old motorcycle parts"),         # stuffed description
                row(4, 25, "normal", "N1", "Wyze v3 indoor camera")]
        rows[3][-1] = "Wyze v3 indoor gadget"                                 # title misses, body normal
        cl_scan._body_verdicts.clear()
        with mock.patch.object(cl_scan, "http_get_json", lambda url, timeout=30: answer(rows)), \
             mock.patch.object(cl_scan, "http_get_text", fetch):
            out = cl_scan.run_search({"site": "denver", "query": "pet cam", "spam_check": True})
            plain = cl_scan.run_search({"site": "denver", "query": "pet cam"})
        spam = {r["title"]: r.get("spam") for r in out["results"]}
        self.assertIsNone(spam["Ring Indoor Cam"])
        self.assertEqual(spam["WANTED old motorcycles CASH"], "wanted ad with no price")
        self.assertIn("keyword list", spam["Old motorcycle parts"])
        self.assertIsNone(spam["Wyze v3 indoor gadget"])
        self.assertEqual(sorted(fetched), sorted(pages))  # only the two whose titles missed
        self.assertFalse(any("spam" in r for r in plain["results"]))

    def test_spam_check_keeps_posts_it_cannot_read(self):
        rows = [[1, 3600, 7, 10, "", "0lM0CI", [13, "X1"], [6, "x"], "Unrelated title"]]

        def fail(url, timeout=30):
            raise cl_scan.ScanError("HTTP 403")

        cl_scan._body_verdicts.clear()
        with mock.patch.object(cl_scan, "http_get_json", lambda url, timeout=30: answer(rows)), \
             mock.patch.object(cl_scan, "http_get_text", fail):
            out = cl_scan.run_search({"site": "denver", "query": "pet cam", "spam_check": True})
        self.assertNotIn("spam", out["results"][0])

    def test_unknown_site(self):
        with self.assertRaisesRegex(cl_scan.ScanError, "Did you mean: denver"):
            cl_scan.resolve_area("denve")


if __name__ == "__main__":
    unittest.main()
