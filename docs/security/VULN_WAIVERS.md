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

### Why the other options are unavailable

- **Option B (fork ccxt or patch its setup metadata)** — out of scope for M3;
  would couple our release cadence to maintaining a fork.
- **Option C (remove orjson)** — not possible. `ccxt == 4.5.95` declares
  `orjson<4,>=3.11.9` as a hard install dependency, so pip refuses to install
  ccxt without a matching orjson in the environment. Removing orjson would
  require either dropping ccxt or forking it (Option B).
- **Downgrading orjson to an older 3.x** — ruled out. Earlier 3.x releases
  are affected by the same advisories, so "`pin an older orjson`" would not
  silence `pip-audit` and would not reduce exposure. The plan's "Safety only
  gets stricter" rule also forbids moving backwards on a pinned dependency.

### Exposure analysis

The advisories cover **memory-safety flaws** (use-after-free in the parser,
buffer overflow in the serializer) and a **JSON key-cache substitution** flaw
that lets an attacker who controls parser input replace keys the application
later reads by name. Impact classes include denial-of-service, memory
corruption / arbitrary code execution, and silent data substitution — not
only "parser crashes."

`orjson` is a **transitive-only** dependency in this project, pulled in solely
by `ccxt == 4.5.95`. It is **not** listed in `backend/requirements.txt`, and
no `import orjson` or `from orjson ...` statement exists anywhere under
`backend/` (the CI "orjson waiver guards" step enforces this invariant).
Within ccxt, `orjson` is used along two distinct paths, and the risk is
different on each:

- **Parse side (`orjson.loads`)** — reached when ccxt decodes HTTP response
  bodies from the exchanges we have explicitly configured (Coinbase Advanced,
  Kraken, and one public market-data venue). Attacker-controlled input here
  requires either a compromised exchange endpoint or an attacker already
  inside the exchange's TLS session. The parser memory-safety and
  key-substitution classes live on this side; they are bounded by the trust
  we place in those specific counterparties, not by generic internet input.
- **Serialize side (`orjson.dumps`)** — reached only with data **we build
  ourselves** before sending to the exchange: order params with allowlisted
  symbols, numeric sizes, and our own `client_order_id` values. The
  serializer buffer-overflow class is only reachable via attacker-controlled
  inputs to `dumps`, and no such path exists in this codebase.

Net: the advisory set is real memory-safety / substitution risk, not just
crashes, but every concrete reachability path on either side is bounded by
trusted counterparties and controlled inputs. Risk assessment: low; the
waiver is bounded in time by `review-by` and bounded in scope by the CI
direct-import grep guard.

### Revisit triggers (re-open before `review-by` if any fires)

1. `ccxt` version pin is bumped (the `orjson` constraint may change; re-check
   whether removing orjson becomes feasible).
2. Upstream `orjson` publishes a patched release fixing one or more of
   PYSEC-2026-4403..4406 (drop that CVE from the `--ignore-vuln` list).
3. A **new** CVE is reported against `orjson` outside this set (this waiver
   does not cover it; add it explicitly or address the vulnerability).
4. Any file under `backend/` begins importing `orjson` directly (the CI
   grep guard will already fail the build — remove the waiver in that case
   and reassess exposure on the paths that newly reach `dumps`).
