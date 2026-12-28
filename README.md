# craigslist-connector

`cl_scan.py` runs Craigslist searches and writes the matching postings to a JSON file. It needs Python 3.9+ and uses only the standard library.

It queries the same JSON search API that craigslist.org itself calls, so results match what you would see in a browser. Results are sorted newest first, and the API returns up to 360 per search.

## Run

```powershell
python cl_scan.py                                    # searches.json -> results.json
python cl_scan.py --config my.json --out out.json
python cl_scan.py --site seattle --category bia --query "road bike" --max-price 500 --param purveyor=owner
python cl_scan.py --lat 39.74 --lng -104.99 --radius-miles 10 --query ssd   # nearest site, within 10 miles
```

From Python (this is how [listing-scout](../listing-scout) uses it):

```python
import cl_scan
found = cl_scan.run_search({"latitude": 39.74, "longitude": -104.99, "radius_miles": 10, "query": "ssd"})
for post in found["results"]:
    print(post["price_text"], post["title"], post["distance_miles"], post["url"])
```

## searches.json

| field | meaning |
|---|---|
| `name` | label for the search in the output |
| `site` | the subdomain in `<site>.craigslist.org`, e.g. `seattle`, `sfbay`, `newyork` |
| `latitude` / `longitude` | instead of `site`: search the nearest Craigslist site around this point |
| `radius_miles` | with `latitude` / `longitude`: only postings within this many miles |
| `category` | category code from the search URL: `sss` all for sale (default), `bia` bikes, `fua` furniture, `cta` cars+trucks, `ela` electronics, `apa` apartments |
| `query` | search text |
| `min_price` / `max_price` | price range |
| `params` | any other Craigslist search URL parameter, e.g. `postal` + `search_distance`, `purveyor` (`owner`/`dealer`), `hasPic`, `srchType: "T"` (titles only), `sort` |
| `exclude_words` | drop results whose title contains any of these |
| `require_price` | drop results with no price |
| `max_results` | keep at most N results |
| `spam_check` | mark likely spam with a `spam` field giving the reason (see [Spam check](#spam-check)); postings are marked, not removed |
| `include_nearby` | keep the "results from nearby areas" Craigslist adds when a search has few matches, and postings beyond `radius_miles` (dropped by default) |

To find a parameter, set the filter on craigslist.org and copy it from the address bar.

## Output (results.json)

```json
{
  "scanned_at": "...",
  "searches": [{
    "name": "...", "site": "seattle", "category": "bia", "params": {...},
    "browser_url": "https://seattle.craigslist.org/search/bia?...",
    "total_reported": 408, "returned": 100,
    "results": [{
      "id": 8014124742, "title": "...", "price": 300, "price_text": "$300",
      "updated": "2026-12-14T21:20:18+00:00",
      "url": "https://www.craigslist.org/view/d/.../...",
      "site": "seattle", "subarea": "see", "neighborhood": "First Hill",
      "latitude": 47.61, "longitude": -122.30, "category_id": 68,
      "image_count": 2,
      "image_url": "https://images.craigslist.org/<id>_300x300.jpg",
      "image_urls": ["https://images.craigslist.org/<id>_600x450.jpg", "..."],
      "distance_miles": 3.4
    }]
  }]
}
```

`updated` is when the post was last posted or renewed, which is the time "newest" sorts by. It is not the original post date. `distance_miles` is only there when you searched around a point and the posting has a location.

## Spam check

Craigslist searches the whole posting, so some advertisers paste hundreds of unrelated
words into their descriptions to come up in every search. With `spam_check` (or
`--spam-check`), a posting gets a `spam` field with the reason when:

1. it's a "wanted" / "we buy" / "cash paid" ad with no price, or
2. its title doesn't contain any search word ("cam" also finds "camera"), **and** its
   description is a keyword list: 25 or more short comma-separated terms in a row, or
   150+ words of which under 8% are common words like "the" and "and".

Descriptions are downloaded only for postings whose titles miss the search (at most 20
per search, 3 at a time), and remembered for the rest of the run. A posting whose title
misses but whose description reads normally is kept, and so is one whose page can't be
read. Calibrated on real posts: stuffed descriptions had 2,300+ words with 1–2% common
words; ordinary ones had runs of 9 terms at most and 4–39% common words.

## Tests

```powershell
python -m unittest discover -s tests
```

They use canned API answers, so they don't contact Craigslist.

A search that fails records an `error` and the run exits with code 1. The other searches still complete.

## Notes

- The API is undocumented and Craigslist can change it at any time. The decoding lives in `decode_item()`.
- Craigslist's terms restrict automated access. Keep runs infrequent and personal. The script waits 2 seconds between searches (`--delay`).

## License

MIT. See [LICENSE](LICENSE).
