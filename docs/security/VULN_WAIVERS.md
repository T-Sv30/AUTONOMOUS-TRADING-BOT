# Vulnerability waivers

Living list of pip-audit vulnerabilities this repo intentionally suppresses,
why, and when the decision must be re-examined. The CI "orjson waiver guards"
step fails the build if the review date has passed, or if any direct `import
orjson` / `from orjson` appears under `backend/`.

review-by: 2027-01-31

## orjson 3.13.0 (PYSEC-2026-4403..4406)

- **Waived:** PYSEC-2026-4403, PYSEC-2026-4404, PYSEC-2026-4405, PYSEC-2026-4406
- **Waived-by:** owner
- **Waived-on:** 2026-12-21
- **Package:** `orjson == 3.13.0`
- **Status:** no upstream fix available

### Exposure analysis

`orjson` is a **transitive** dependency, pulled in solely by `ccxt == 4.5.95`
(ccxt's setup metadata hard-pins `orjson<4,>=3.11.9`, so Option C — pinning an
older `orjson` in `backend/requirements.txt` — is not viable without forking
ccxt). `orjson` is **not** listed in `backend/requirements.txt`, and no
`import orjson` or `from orjson ...` statement exists anywhere under
`backend/`. The CVE class (JSON parser crashes / UB on malicious input) is
only reachable when the application feeds untrusted JSON to `orjson.loads` /
`orjson.dumps`. In this codebase the only path that reaches `orjson` is the
`ccxt` HTTP client parsing responses from exchanges we have explicitly
configured (Coinbase Advanced, Kraken, public market-data venue). Those
venues are trusted counterparties, not arbitrary internet input. Risk
assessment: low; waiver is bounded in time by `review-by` and bounded in
scope by the CI direct-import grep guard.

### Revisit triggers (re-open before `review-by` if any fires)

1. `ccxt` version pin is bumped (the `orjson` constraint may change; re-check
   Option C).
2. Upstream `orjson` publishes a patched release fixing one or more of
   PYSEC-2026-4403..4406 (drop that CVE from the `--ignore-vuln` list).
3. A **new** CVE is reported against `orjson` outside this set (this waiver
   does not cover it; add it explicitly or address the vulnerability).
4. Any file under `backend/` begins importing `orjson` directly (the CI
   grep guard will already fail the build — remove the waiver in that case).
