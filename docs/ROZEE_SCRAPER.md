# Rozee scraper contract

Verified against Rozee's public industry search in October 2026.

## Listing pages

- Industry links redirect to a search URL such as
  `/EN/job/jsearch/q/all/fin/41`.
- Pagination is a stable path suffix: `/fpn/20`, `/fpn/40`, and so on.
- Each public `.job` card is server-rendered and includes a title/link,
  company, location, summary, posted date, experience, optional salary, and
  skill labels.
- The outer `.job` container must be parsed, not only `.jcont`, because the
  metadata is in the sibling `.jfooter`.

`_extract_listing_jobs()` is therefore the collection baseline. A listing can
be stored even when the private detail service is unavailable.

## Detail enrichment

`POST /services/job/jobDetail` may enrich a listing with the full description,
education, career level, explicit gender field, and verification state. It is
not a documented interface and has returned 403 intermittently, so it must
remain optional. The scraper retries it once per job and switches to listing-only mode
after three consecutive failures (both values are configurable).

If this endpoint or token format changes, disable `source.detail_api.enabled`
instead of stopping collection.

## Durability rules

- A URL is added to the durable `seen_urls` set only after its Supabase batch
  commits successfully.
- A category update failure is fatal to the current attempt and is retried.
- A Cloudflare page is never interpreted as an empty result page.
- A capped `max_jobs` run is incomplete and retains a resume offset.
- An orchestrator exit code of zero means there are no pending, failed, or
  in-progress categories.

When selectors change, update the fixture in `tests/test_rozee_listing.py` with
sanitized HTML and keep public-card extraction independent from the detail API.

