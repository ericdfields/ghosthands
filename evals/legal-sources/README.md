# Eval: verbatim reads of public pages that block scripts

**Status:** spec, not built yet. **Origin:** Picket's cottage-food pSEO planning, 2026-10-08
(flora-stora PR #839, `plans/2026-10-08-cottage-food-pseo-rumsfeld.md`).

**The question:** can an agent get the exact text of a public web page, as a person sees it in a
browser, without a person copying it for them?

## Why: the cottage-food case

Picket's cottage food guides cite state law, and every quote an agent cites is checked against the
live page so agents can't invent law. On 2026-10-08 we probed the primary sources for the five
pilot states. Same Mac, same day:

| Source | Node fetch, bot UA | Node fetch, Chrome UA | curl, Chrome UA | What's wrong |
|---|---|---|---|---|
| Maryland statute (mgaleg) | 200 · 6.9k chars | 200 · 6.9k | — | nothing (control) |
| Maryland agency (health.maryland.gov) | 200 · 1.8k | 200 · 1.8k | — | readable, but stale: "last updated 11/19/2025", while the sales cap changed 2026-10-01 |
| Florida statute (flsenate) | 200 · 6.8k | 200 · 6.8k | — | nothing (control) |
| **Texas statute** (statutes.capitol.texas.gov) | 200 · **1.4k, no statute text** | same | — | page is rendered by JavaScript; a fetch gets the app shell |
| Texas agency (dshs.texas.gov) | 200 · 17.8k | 200 · 17.8k | — | nothing (control) |
| **California statute** (leginfo) | **403, Cloudflare challenge** | **403, challenge** | **403** | blocks every non-browser client |
| California agency (cdph.ca.gov) | TLS error `UNABLE_TO_VERIFY_LEAF_SIGNATURE` | same | 200 | Node's CA bundle only; curl is fine |
| Michigan statute (legislature.mi.gov) | **403** | 200 · 12.8k | — | blocks self-identified bots |
| **Michigan agency** (michigan.gov) | **403, challenge** | **timeout** | **timeout** | bot management stalls non-browsers |

The other ways agents couldn't read the web that day:

- **WebFetch summarizes.** It returns a small model's answer about the page, not the page, so it
  can't supply a verbatim quote.
- **No real search results.** The research agent couldn't see Google: the Chrome extension wasn't
  connected, Bing and DuckDuckGo blocked scraping, and the WebSearch tool is a proxy for rankings.
- **Cloud routines can't reach .gov at all.** Their default network level ("Trusted") allows
  package registries and GitHub, nothing else.

The plan's workaround: **the Founder googles each unreadable page and pastes its text** — a person
in the loop for every California and Texas source, now and at every six-month re-check (Picket
Plan 1, Task 8 Step 8). That's the cost this eval measures ghosthands against.

## What's under test

Two calls an agent can make on the Mac Studio, backed by the Tart VM's guest Safari over the
existing VNC backend (`GH_HANDS=vnc`), so the host screen is never touched.

**`read(url)`** returns JSON:

```json
{
  "url": "…", "final_url": "…", "title": "…",
  "status": "ok | challenge | error | pdf",
  "text": "document.body.innerText of the rendered page, verbatim",
  "chars": 0, "elapsed_s": 0.0, "fetched_at": "ISO-8601",
  "method": "ghosthands-guest-safari", "screenshot": "~/gh-runs/…/final.png"
}
```

- Navigate with the existing AppleScript path, then read text through the guest Safari JS bridge
  (`guest_reader`), not pixels. No model call on the read path.
- Wait until the text stops changing (script-rendered pages) and until a managed challenge clears
  itself ("Just a moment…" pages usually do in a real browser).
- A checkbox challenge gets one HID click through the VNC hands. Anything harder (a puzzle CAPTCHA)
  returns `status: "challenge"` with a screenshot and no further attempts.
- Read-only: navigate, wait, scroll, dismiss cookie banners. No form fills, no logins, no other clicks.
- At most one request per host every 10 seconds. One RFB connection per run (see `docs/tart-vm.md`).

**`search(query)`** returns the top 10 organic Google results as `[{rank, title, url, snippet}]`,
read from guest Safari the same way.

**Stretch:** `status: "pdf"` with extracted text (guest-side PDFKit), and a private tunnel so cloud
routines can call `read` too.

## Cases

`cases.json` holds 9 read cases and 4 search cases, with the baseline results above recorded per
case. Read cases are tagged by failure class:

- `control` — every method reads it (Maryland and Florida statutes, Maryland and Texas agency pages)
- `ua-gated` — a browser user agent is enough (Michigan statute)
- `client-tls` — one HTTP client fails, another succeeds (California agency)
- `script-rendered` — the page has no text until JavaScript runs (Texas statute)
- `challenge` — bot protection blocks or stalls every non-browser client (California statute, Michigan agency)

## Scoring

A **read** case passes when all of these hold:

1. `status` is `ok`.
2. `chars` is at least the case's `min_chars` (after collapsing whitespace).
3. Every `must_contain` phrase appears in `text` after normalization — NFKC, curly quotes to
   straight, dashes to hyphens, soft hyphens removed, whitespace collapsed, lowercase. That's the
   same normalization as Picket's quote checker (`normalizeForMatch` in
   `flora-stora/packages/web/src/lib/cottage-food/quote-check.ts`), so a pass here means a quote
   check would work.
4. If the case has a `gold_file`: at least 95% of the gold text's sentences (40+ characters, split on
   `.`, `;`, and line breaks) appear in `text` after the same normalization.
5. The host was not touched: the host's frontmost app and cursor position are the same before and
   after the run.

A **search** case passes when it returns at least 8 organic results and at least one of the top 10
URLs is on a host in the case's `expected_hosts`.

Record for every case and method: pass/fail, which check failed, `status`, `chars`, `elapsed_s`,
and the screenshot path.

**Done means:**

- All 9 read cases pass — including Texas statute, California statute, and Michigan agency, which
  no current method reads.
- All 4 search cases pass.
- No host-screen interference anywhere in the run.
- The read path makes no model calls (a challenge click may use the planner; report its cost).
- Read latency p50 ≤ 20 s and p95 ≤ 60 s (soft targets; report them either way).
- A second full run on a different day also passes (sites and challenges change).

Run the baselines next to ghosthands and report them in the same table: Node fetch (bot UA), Node
fetch (Chrome UA), curl (Chrome UA), WebFetch (scored on checks 1–4 by hand), and the Founder's
manual paste (time it once during Picket's Task 8 Step 8).

## Ground truth

- The `must_contain` phrases on readable pages were copied from the live pages on 2026-10-08.
- The three pages nothing can read today have only `"cottage"` and a length floor until the
  Founder pastes their text for Picket (`flora-stora/packages/web/data/cottage-food-sources/<state>/`).
  When that exists, copy it to `evals/legal-sources/gold/` and set the case's `gold_file`. From then
  on the case asks the real question: does ghosthands reproduce what the person produced?
- Pages change. If a control case starts failing for every method, re-verify its phrases before
  blaming ghosthands.

## Harness (to build)

`evals/legal-sources/run_eval.py`:

- loads `cases.json`
- runs each case through adapters: `ghosthands_read` / `ghosthands_search` (the new calls),
  `node_fetch_bot`, `node_fetch_chrome`, `curl_chrome`
- writes `~/gh-runs/eval-legal-sources-<date>/results.jsonl` and a `summary.md` table (case × method)
- exits 1 if ghosthands misses the bar

## Payoff

If ghosthands passes, Picket's quote checker falls back to `read` for sources it can't fetch, the
research agents get a `fetch-text` tool backed by it, and the "Founder pastes the page" blocker
goes away for new states and for every six-month re-check.
