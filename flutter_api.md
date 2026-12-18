# Flutter API — current status

This is the source of truth for the Flutter app team: every `action`, every
field it accepts, what the backend fills in automatically vs. what the app
must send, and where the current implementation is incomplete. It was written
by reading the actual handler code (`apps/api/actions.py`,
`packages/storage/repositories/*.py`, `packages/orchestrator/*.py`), not by
copying `API.md` — `API.md` and `flutter_jwt.md` are older and are missing or
wrong in several places called out below. Where they agree, this file just
confirms it; where they disagree, **this file is correct**, because it was
checked against the code on 2026-09-21.

Status tags used throughout:

| tag | meaning |
|---|---|
| ✅ | Live, working, safe to build against |
| ⚠️ | Live but with a real gap — read the note |
| ⛔ | Stub / not implemented — do not build UI that assumes it works |
| 🔒 | Admin-only, not for the app |

---

## 0. What changed vs. the older docs

Read this section first — it's the reason this file exists.

1. **`sync.profile` accepts more than `API.md` shows.** `API.md`'s example
   only has `display_name`, `date_of_birth`, `sex`, `height_cm`, `weight_kg`,
   `pregnancy_status`. It never mentions `age_band`, `goals` (list of
   strings), or `preferences` (list of strings) — all of which the backend
   accepts and actually uses (goals/preferences are rendered straight into
   what the assistant reads about the user). See §4.4.
2. **`date_of_birth` is returned by `context.profile`, but the assistant
   does not use it.** You can send it and read it back (use it to fill the
   Profile date picker), but nothing in the backend derives `age_band` from it.
   If you want the assistant to know the user's age, you must send
   `age_band` yourself — `date_of_birth` alone does nothing. See §4.4.
3. **Health metric names are an allowlist, silently.** `sync.metrics[].metric`
   accepts *any* string with no validation — but only twelve exact names are
   ever surfaced back to the assistant (`build_vitals` in
   `packages/storage/repositories/health.py` filters everything else out
   before the user context is built). Send anything outside that list and it
   sits in the database, fully invisible to chat. Full list and the
   consequences in §4.4.
4. **Blood pressure does not go through `metrics[]`.** Send it via
   `sync.medical.systolic` / `sync.medical.diastolic`, not as metric entries
   named `"systolic"`/`"diastolic"` — those names aren't on the allowlist in
   point 3, so a metric-shaped BP reading is silently dropped.
5. **`upload` now returns OCR text and a ready-to-show reply.** As of this
   session, `upload` runs OCR + an LLM cleanup pass on every image/PDF and
   returns `extracted_text` and `response` per attachment (plus a top-level
   `response` for the common one-attachment case). `API.md` still shows the
   old response shape without these fields. See §4.3.
6. **A document attached in `chat` is now read as context automatically.**
   If a message includes an `attachment_id` from an earlier `upload` call and
   that attachment has OCR text, the backend feeds that text to the model as
   context for the *current* `chat` action — it no longer requires the
   message to be phrased in a particular way, and it no longer routes the
   turn into the product-scan pipeline just because an attachment is present.
   See §4.1 and §4.3.
7. **Restaurant scanning (`scan_type: "restaurant"`) is a stub.** Place
   resolves from a `place_id` (best) or from the restaurant name in `message`
   (looked up via Google, or taken as typed if the lookup fails), and only the **news** evidence stage is live (headlines
   reporting an incident or controversy, from Google News). Regulatory,
   recalls and complaints are not wired to a data source yet. Don't build a
   "trust this result" UI around it yet. See §4.2.
8. **Ingredient rows can be `"draft"` (unreviewed).** A newly discovered
   ingredient is written to the database as `draft` and, depending on an
   admin-only setting not exposed to the app, may stay that way indefinitely.
   `ingredient_table` rows now need to be read for `review_status` /
   `review_label`, not just `hazard_level`. See §5.
9. **`biological_age_calculator` carries a reliability caveat.** The
   response shape is stable and safe to build against, but read §4.5's
   note on the model before presenting its number as authoritative in the
   UI.
10. **(2026-11-18) A scan result can now carry a plain-language "why" block.**
    `payload.blocks` may include one extra block at the very front —
    `{ block_id: "explain_1", type: "text", text: "<paragraph>" }` — a few
    sentences explaining *why* the verdict is what it is. Until today this
    was being generated on some scans and silently dropped on others (any
    scan where unresolved ingredients triggered background chemical
    research never got it, which was most real-world scans); that's now
    fixed so it behaves consistently. `ingredient_table` rows can also carry
    a new optional `explanation` string from the same pass. Full format,
    and exactly when each is present or absent, in §5.
11. **(2026-11-19) New `pros_cons_1` block.** Right after `explain_1`, a
    `{ block_id: "pros_cons_1", type: "pros_cons", data: { pros: [...],
    cons: [...] } }` block — a short bulleted pros/cons list, grounded in
    the same findings as the summary. Works the same way whether the
    product was identified by barcode or the scan was label-only with no
    product name. Full format in §5.
12. **(2026-12-07) A Barcode-mode scan with no decodable barcode no longer
    falls through to OCR, and has its own `reason`.** Until today, a
    `scan_type: "product"` call with no `label_scan` whose photo didn't
    actually contain a barcode (wrong angle, front of pack, no barcode in
    frame) silently OCR'd whatever was in the photo instead — reporting
    marketing text and barcode digit strings as "ingredients". It now
    returns `product_found: false`, `reason: "barcode_not_found"` instead,
    the same way an unlisted barcode already returned `"unlisted_product"`.
    Treat it the same way: prompt the user to switch to a label photo. See
    §4.2.
13. **(2026-12-07) Two things worth checking on this app's own side, found
    while testing #12 live:**
    - The retry screen for a failed product scan looked the same regardless
      of `reason` ("Couldn't read that clearly, hold the phone steady...")
      — that's the `unreadable` copy, and it needs a branch for the new
      `barcode_not_found` value (and ideally the other two) instead of one
      fixed message for every case. Full table and copy in §5's new
      `product_unidentified` section.
    - A "Photo couldn't be used — image too large or an unsupported format"
      error appeared with **no matching request anywhere in the server
      log** — meaning that check is almost certainly running client-side,
      before the file is sent. Worth confirming it's checking against the
      real limits (8 MB, and that `image/heic` is on the accepted list —
      iPhones shoot HEIC by default) rather than a stricter or different
      rule baked into the app. See §4.3.
14. **(2026-12-08) The label-scan call (`label_scan: true`) no longer reads
    the barcode from the photo at all, even if one is in frame.** Until
    today, if the photo also happened to show a decodable barcode that
    matched a database record with an ingredient list already on file, that
    record silently won out over OCR — a label-scan call would return
    `identified_via: "barcode"` instead of running OCR, despite the user
    deliberately photographing the label. The two modes are now fully
    separate: Barcode-mode never touches OCR, and a label scan never touches
    the barcode pipeline. `product.barcode` on a label-scan response comes
    only from the `barcode` you send in the request body (§5.2 below) —
    never from decoding the photo.
15. **(2026-12-09) `explain_1`/`pros_cons_1` text is now written for a reader
    with no scientific background — no change to the wire shape, just
    plainer wording.** Phrases like "hazard level", "personal flag", "IARC
    group N" and "endocrine disruptor" no longer appear literally in
    `overall`/`pros`/`cons`; they're translated into plain sentences (e.g.
    "not enough is known about this one yet" instead of "hazard level:
    unknown"). If your copy ever parsed these fields for specific keywords,
    it shouldn't have been — but worth checking.
16. **(2026-12-09) Two things on the Ingredients/Chemicals/Additives split:**
    - Reminder, not a change: the Ingredients tab must render `rows`, not
      `chemicals`/`additives`. See the warning in §4's `ingredient_table`
      data section — seen live where a scan's Ingredients tab showed only
      the `chemicals`+`additives` count instead of the full panel.
    - New fields `is_chemical`/`is_additive` on every row in `rows[]` —
      previously the only way to know whether a specific ingredient counted
      as a chemical or an additive was to check whether it also appeared in
      the separate `chemicals[]`/`additives[]` arrays (by `position` or
      `chemical_id`). Now each row says so directly. See §4's `rows[]`
      section for the exact semantics.
17. **(2026-12-10) `biological_age_calculator`'s response can now include
    two new kinds of entries in `adjustments[]`: lifestyle (smoking/alcohol/
    nutrition) and blood biomarkers (a 9-marker "PhenoAge" estimate).** The
    `biological_age_calculator` request shape itself is unchanged — you do
    not send anything new to get this. **A new action, `lifestyle.sync`,
    now exists for onboarding/settings screens to set smoking/alcohol/
    nutrition directly** (no more relying on chat for this one) — see
    §4.5.1 for the exact fields and suggested onboarding copy. **Blood
    biomarkers still have no app-facing write action** — that data is
    still populated only through the chatbot (an internal tool call,
    `save_lab_biomarkers`, after the user uploads a lab report or mentions
    a value in chat). If product wants a manual lab-values entry screen
    instead of relying on chat for that part, that's still new, unbuilt
    work — flag it rather than assuming one exists. Full detail in §4.5.1.
18. **(2026-12-15) `biological_age_calculator`'s request shape has changed —
    read this one before building against it.** The app no longer needs to
    send `chronological_age` or `features` at all for the normal case: every
    one of the model's 12 inputs (including age, computed from date of
    birth) is now read directly from the backend's own weekly-averages table
    (`bioage_weekly_input` — the same data `biological_age.inputs` already
    returns), refreshed first so a just-synced value is never stale. A plain
    `{"action": "biological_age_calculator"}` is now a complete, valid
    request for a user with a reasonably complete profile and some synced
    data. `features`/`chronological_age`/`gender` in the body still work
    exactly as before, as explicit overrides on top of the stored values —
    nothing breaks if you keep sending them — but they are no longer
    required, and the old "provide either attachments or features" 400 for
    sending neither is gone (sending neither is now the expected call).
    Three things that come with this:
    - **Six of the 12 are now mandatory**, not just missing-aware-degraded:
      `age`, `gender`, `height_cm`, `weight_kg`, `recovery_score`,
      `day_strain`. If any is unavailable (from the database or an
      override), the call now refuses outright with a 422 instead of
      predicting from a sparser set — see the new `missing_required` field
      below.
    - **The biomarkers layer now says explicitly whether it ran**, via a new
      `biomarkers_status` field — previously it just silently vanished from
      `adjustments[]` with no explanation when the user had fewer than 5 of
      the 9 biomarkers on file.
    - **The result is now also saved server-side**, against the week it was
      computed from (`bioage_weekly_input.calculated_bio_age`) — useful if
      you ever want "my biological age over the last 4 weeks" without
      re-running the calculation.
    Full detail, exact messages, and both biomarkers_status shapes in §4.5
    and §4.5.2.
19. **(2026-12-16) New `plain_reason` field on every `ingredient_table` row.**
    Fixes a real bug: a row's caption could read literally "restricted in
    INTL" — `INTL` is an internal fallback code, not a country, and a raw
    IARC group number or GHS code (e.g. "H317") is meaningless without a
    chemistry background. `plain_reason` is always plain English, safe to
    show as-is; `chemicals[]`/`additives[]`'s existing `reason` field gets
    the same treatment (no wire-shape change there, just better wording).
    The raw fields (`restricted_in`, `iarc_group`, etc.) are unchanged if you
    build your own copy — just don't print them verbatim. See §5's `rows[]`
    section.
    **Action needed on the app side:** find wherever the Ingredients tab
    builds that per-row caption today. If it already just shows the
    backend's string, no change — you're reading a field that now has
    better wording for free. If it instead assembles its own text from
    `restricted_in`/`iarc_group`/`banned_in`/raw GHS codes (the likely
    source of "restricted in INTL"), replace that logic with simply
    displaying `rows[].plain_reason` as-is. Nothing else in the request or
    response shape changes.

---

## 1. Transport

```
Base URL   https://fitness.moveneticsdigital.com/
Method     POST /     everything (auth + every action)
           GET  /     unauthenticated health check
```

One endpoint. The JSON (or multipart) body's `action` field selects the
operation; `action` defaults to `"chat"` if omitted from a JSON body. A
multipart body with file parts and no `action` defaults to `"scan"`.

### Response envelope

Every response, success or failure, has the same outer shape:

```jsonc
// 2xx
{ "success": true, "request_id": "8885a099c83f4a67", "action": "chat", /* action fields */ }

// 4xx / 5xx
{ "success": false, "error": "human-readable reason", "request_id": "..." }
```

`X-Request-Id` is also a response header. Log it — it's the only way to
correlate a bug report with a server-side trace.

| status | meaning |
|---|---|
| 400 | bad body, unknown action, too many attachments, base64 attachment |
| 401 | auth failed (missing/expired/malformed token — the reason is never disclosed) |
| 403 | admin action called by a non-admin principal |
| 404 | job/attachment/FAQ not found |
| 413 | body or file over the size limit |
| 422 | biological_age_calculator only — data loaded but couldn't produce a result (includes the new "required parameters missing" case, §4.5) |
| 429 | rate limited (`Retry-After` header present) |
| 503 | biological_age_calculator only — module/dependency unavailable on the server |
| 504 | `scan` only — worker didn't finish in time; retry `job_status` with the returned job ids |
| 500 | server error — `error` is always the literal string `"internal error"` (except the bio-age action, which returns a more specific message; see §4.5) |

### Health check — ✅

```http
GET /
```

No auth required.

```jsonc
{
  "success": true,
  "status": "ok",                  // or "degraded"
  "env": "production",
  "database": { "connected": true, "server": "10.11.16-MariaDB", "name": "..." },
  "versions": { "prompt": "v1", "kb": "v1" },
  "providers": { "openai": true, "deepseek": true, "huggingface": true },
  "actions": ["chat", "scan", "upload", "..."],
  "config_problems": 0
}
```

`status: "degraded"` means the DB is unreachable or the server config has
problems. Treat anything other than `"ok"` as not-ready for your status page.

---

## 2. Authentication — ✅

Full contract lives in **`flutter_jwt.md`** — read that file for the request
policy (refresh-on-401, rotation, storage). This is the summary:

```
Firebase Google login
  -> Firebase ID token
  -> POST { action: "auth.firebase_exchange", firebase_id_token, device_id?, device_name?, platform?, app_version? }
  -> access_token (15 min) + refresh_token (30 days)
```

| action | requires | notes |
|---|---|---|
| `auth.firebase_exchange` | Firebase ID token, no backend JWT | mints the backend session |
| `auth.refresh` | refresh token, no backend JWT | rotates both tokens — replace both on every call |
| `auth.logout` | backend JWT + refresh token | `{"all_devices": true}` to log out everywhere instead |
| `auth.logout_all` | backend JWT | no body needed |

All four auth request bodies are `extra="forbid"` Pydantic models
(`packages/domain/auth.py`) — sending an unknown field is a 400, not ignored.

Every other action needs:

```http
Authorization: Bearer <access_token>
```

`401` never says *why* the token was rejected (missing/expired/malformed all
look identical) — that's deliberate, don't try to branch client logic on the
error text.

### Security rules (non-negotiable)

- **Never sign a JWT in the app.** `JWT_SECRET` lives only on the backend; a
  client that can mint its own token can impersonate any user.
- Never send the Firebase Admin service-account JSON to the app — it doesn't
  need it and never will.
- Never put a `user_id` in a request body to select whose data to read —
  identity comes only from the bearer token.
- Store `access_token`/`refresh_token` in platform secure storage, never in
  plain prefs or logs.
- HTTPS only in production.
- Tokens are HS256, `aud=fitness-api`, `iss=movenetics-api` — these are
  backend config (`JWT_AUDIENCE`/`JWT_ISSUER`), not something the app sets.

### Rate limits — ✅

30 requests/min and 500/day, per user, plus a per-IP ceiling at 3× the
per-minute limit. The limiter **fails open**: if it can't reach the database
the request is allowed rather than blocked, so a limiter outage never takes
the app down. `Retry-After` is set on 429s.

---

## 3. Consent — ✅, call this before `sync`

```jsonc
{ "action": "consent", "op": "grant", "scopes": ["profile", "vitals"] }
// op: "list" (default) | "grant" | "revoke"
```

```jsonc
{ "action": "consent",
  "granted": ["profile", "vitals"],
  "available": ["vitals", "nutrition", "labs", "activity", "location", "profile"] }
```

An unknown scope string is a 400 — `scopes` must come from `available`.

| scope | unlocks | current status |
|---|---|---|
| `profile` | name, age, sex, height, weight, goals, preferences, **and allergies/conditions/medications** (safety facts are read live, not from a cached aggregate — whatever is on file via `sync.medical` is reflected immediately, with no caching delay; as of 2026-12-18 the chatbot itself only reads these, it no longer writes a new one from a chat mention — see docs/chatbot_data_access.md Part 4 item D) | ✅ |
| `vitals` | weight, sleep, heart rate and other §4.4 metrics | ✅ |
| `nutrition` | food logs | ✅ |
| `activity` | workouts | ✅ |
| `labs` | lab *values* (BMI, blood pressure, HbA1c, lipids) in the medical section — separate from the safety facts above, which live under `profile` | ✅ |
| `location` | — | ⛔ accepted and stored, but nothing in the backend currently reads or gates on it. Granting/revoking it has no observable effect yet. |

Without a scope, that section is withheld from the assistant's context and it
says so rather than guessing — it does not silently fall back to a stale
value.

> Revoking a scope invalidates the user's cached answers, because what the
> assistant is allowed to see changed.

`consent` also creates the user's row if it doesn't exist yet, so it's safe
to call first, before any `sync`. Calling `sync` before `consent` stores data
the assistant isn't yet permitted to read (harmless, just pointless).

---

## 4. Actions

### 4.1 `chat` — ✅ the main conversational turn

```jsonc
// request
{
  "action": "chat",
  "message": "how much protein should I eat?",
  "session_id": "optional; omit to start a new one",
  "attachments": [{ "attachment_id": "5095aa07...", "mime_type": "image/jpeg" }],  // optional
  "locale": "en",
  "jurisdiction": "IN"
}
```

| field | required | notes |
|---|---|---|
| `message` | effectively yes (empty string is accepted but produces a smalltalk-ish answer) | max 8000 chars |
| `session_id` | no | **persist this.** Omitting it starts a fresh conversation with no memory of prior turns. |
| `attachments` | no | list of `{attachment_id, mime_type}` handles from a prior `upload`, **or** raw multipart file parts sent directly on this same `chat` call (multipart `chat` requests are accepted — see §4.3) |
| `locale` | no | default `"en"` |
| `jurisdiction` | no | default `"IN"` — selects which regulatory tables apply to product analysis |
| `scan_type` | no, and you shouldn't set it on `chat` yourself | internal — this is how `handle_scan` reuses `handle_chat`; see §4.2 |

**What happens with `attachments` on a plain `chat` call (no `scan_type`):**
for each attachment_id, the backend checks whether OCR text is already stored
for it (from a prior `upload`, or from this same request if you attached raw
files). If text is found, it's prepended to your message as context and that
attachment is dropped from the turn — the model answers using the document
text, and the turn is **not** routed into the product/scan pipeline. An
attachment with no OCR text yet (nothing readable, or OCR still pending) is
left as-is and currently has no effect on a plain chat turn — there is no
"attach a photo to chat and get it product-analysed" behavior any more (see
point 6 in §0). If you want product analysis, call `scan` explicitly.

```jsonc
// response
{
  "success": true,
  "action": "chat",
  "turn_id": "3ad48bb6...",
  "session_id": "10762b7f...",     // KEEP THIS and send it on the next turn
  "message": "plain text, all blocks joined — use as a fallback only",
  "payload": {
    "blocks": [ /* see §5 — render these */ ],
    "citations": [],
    "disclaimers": [],
    "confidence": 0.82,
    "confidence_reason": null,
    "data_gaps": []
  },
  "route": { "label": "FAQ", "confidence": 0.95, "stage": "S1_EXACT" },
  "source": "faq",
  "cache": "MISS",
  "pending_jobs": [],
  "latency_ms": 412
}
```

`source` identifies who produced the final answer: `faq` (stored template),
`llm` (model-generated), or `system` (deterministic — smalltalk, safety
notice, or a completed background job's structured result). `route.stage` is
one of `S0_RULES`, `S1_EXACT`, `S2_EMBEDDING`, `S3_SEMANTIC_CACHE`, `S4_LLM`,
`FALLBACK`. `cache` is `L1`/`L2`/`L3`/`MISS`.

**Render `payload.blocks`, not `message`.** `message` is a flattened fallback
for notifications/accessibility; it loses the verdict badge, the ingredient
table structure, and `personal_flags`.

---

### 4.2 `scan` — ✅ product; ⚠️ restaurant (place search live, evidence stages not connected — see §4.13) — analyse images, product or place

**Multipart only.** Base64 is rejected everywhere in this API.

```js
const fd = new FormData();
fd.append("action", "scan");
fd.append("scan_type", "product");            // or "restaurant"
fd.append("message", "can I eat this?");       // required context for restaurant; optional for product
fd.append("file", photoBlob, "label.jpg");     // repeat "file" for multiple frames
await fetch(BASE, { method: "POST", headers: { Authorization: `Bearer ${jwt}` }, body: fd });
```

| field | required | notes |
|---|---|---|
| `scan_type` | recommended | `"product"` or `"restaurant"`. If omitted, legacy behaviour applies: any attachment selects product analysis; text alone with a restaurant/review-intent phrasing selects restaurant analysis. **Always send it explicitly** — see the routing change in §0 point 6. |
| `file` | product: yes; restaurant: no (optional) | repeatable form field; also accepted under `files`/`image`/`images`/`attachment`/`attachments`. Several angles of one pack improve barcode confidence through multi-frame voting. |
| `message` | product: no; restaurant: **yes, in practice** | for restaurant, this is the only query text the background investigation gets — put the restaurant name/place here |
| `place_id` | restaurant only, optional — exact branch; without it the name in `message` is looked up | see status note below |

Max **8 MB per file**, **5 files**, accepted MIME types: `image/jpeg`,
`image/png`, `image/webp`, `image/heic`, `application/pdf`.

**Product (`scan_type: "product"`) — ✅ fully implemented.** Barcode decode →
OCR → ingredient resolution → deterministic hazard rules → optional LLM
explanation layer. The request blocks until the scan job (and any
ingredient-research child jobs) finish, or `SCAN_WAIT_SECONDS` (default 120s)
elapses, in which case you get a `504` with the pending job ids to poll via
`job_status`. **Scans take 20–30 seconds** — set a client timeout of at least
60s and show real progress.

**Restaurant (`scan_type: "restaurant"`) — ⛔ not functionally ready.**
Concretely, from `packages/restaurant/analyzer.py`:
- Place resolution (`_resolve_place`) uses `place_id` when given. With only a
  name in `message` it searches Google Places for the best match, and if that
  is unavailable it carries on with the name as typed (`place.place_id` null,
  summary says the branch could not be confirmed). It fails to resolve only
  when there is no name at all, and the app then receives:
  *"I couldn't identify a specific branch for '&lt;query&gt;', so I can't
  report anything reliable about it."*
- The **news** stage is live: it returns recent headlines (last 2 years) that
  name the restaurant and report an incident (food poisoning, licence
  suspended, raid, hygiene lapse, lawsuit, recall, controversy). Each finding
  has `kind`, `summary` ("News report: ..."), `source` (outlet), `url`, `date`,
  `verified: false`, `scope: "brand"`. If the news feed can't be reached the
  stage is listed in `stages_unavailable`, not treated as "no news".
  Regulatory records, recall notices and public complaints are still stubs
  that return "stage unavailable".
- There is no equivalent of the product pipeline's draft/publish review gate
  for restaurant findings (a setting for this exists at the database level —
  `review_status_control_of_restaurant` — but nothing yet uses it to hold
  back a result; see §5's review-status note).

Don't build restaurant-scan UI that promises real findings yet; it will
currently always report "no adverse findings" or "couldn't identify a
branch," never an actual hazard.

**Product** response shape is the `chat` envelope with `payload.blocks`
replaced by the finished analysis (see §5), plus scan convenience fields
lifted to the top level:

```jsonc
{
  "action": "scan",
  /* ...all chat fields... */
  "verdict": "Use with caution",       // omitted/absent for restaurant or unidentified products
  "reason": "...",
  "flag_count": 2,
  "ingredient_count": 14,
  "unresolved_count": 1,
  "scan_job_results": [ /* raw completed job result payload(s) */ ]
}
```

**Restaurant is different, and this is important: `payload.blocks` and
`message` are never updated with the restaurant findings.**
`_complete_scan_jobs` in `apps/api/actions.py` only swaps the finished job
result into `payload.blocks` when that result has a top-level `"blocks"`
key — the product-scan job produces one, the restaurant-investigation job
does not (it returns `{query, place_resolved, summary, findings,
no_adverse_findings, stages_completed, stages_unavailable,
review_status_control}` instead). So for a restaurant scan, `payload.blocks`
stays whatever the initial "still working on it" placeholder was, and
`message`/`verdict`/`reason`/`flag_count` etc. are **not** populated at all.
**Read the real result from `scan_job_results[0]`** — `summary` is the
ready-to-show sentence, `findings[]` is the structured list (each with
`kind`, `scope`, `summary`, `source`, `url`, `date`, `verified`,
`counts_towards_assessment`), and `no_adverse_findings` /
`stages_completed` / `stages_unavailable` tell you how much of the
investigation actually ran. Given the stub status above, expect
`no_adverse_findings: true` and every stage in `stages_unavailable` for the
foreseeable future.

The cPanel worker cron must be running for `scan` to ever return before the
timeout:

```cron
* * * * * cd /home/USER/fitness-api && /home/USER/virtualenv/fitness-api/3.12/bin/python -m apps.worker.worker --once >> /home/USER/worker.log 2>&1
```

---

#### Product identity, how it was identified, and a score

Every product `scan` response (and each `scan_job_results[]` entry) carries,
at the top level:

```jsonc
{ "product": { "name": "Choco Bar", "brand": "Acme", "quantity": "50 g",
               "barcode": "8901234567890", "image_url": "https://…/front.jpg" },
  "identified_via": "barcode",        // "barcode" | "ocr" | "text"
  "score": { "value": 72, "scale_max": 100, "label": "Use with caution" } }
```

* `product.*` fields are `null` when unknown; `barcode` is the decoded code
  whenever one was read, even if the ingredients then had to be read by OCR.
* `identified_via`: `barcode` = the code matched a product record that
  supplied the ingredients; `ocr` = ingredients were read from the label photo
  (this includes "barcode decoded but not in any database"); `text` is
  reserved for typed ingredients and is not produced yet. `null` when the
  product could not be identified at all.
* `score` is derived from the rules-engine verdict and findings and never
  contradicts it (Generally suitable 70–100, Use with caution 40–69, Not
  recommended 0–39). It is `null` for "Insufficient data" — hide the row.
* `quantity` / `image_url` only exist for products found in Open Food / Beauty /
  Products Facts; products read by OCR have them `null`.

#### Barcode not found → add the product from its label

Neither **a barcode that's read but in no product database**, nor **a
Barcode-mode photo that doesn't decode to a barcode at all**, falls through to
OCR any more (that produced random text — marketing copy, batch codes — when
the photo wasn't an ingredient panel). Both return a "product not found"
answer instead, distinguished only by `reason` and whether `product.barcode`
is set:

```jsonc
// reason: "unlisted_product" — a barcode WAS read
{ "action": "scan", "product_found": false,
  "verdict": "unidentified", "reason": "unlisted_product",
  "next_action": "photograph_ingredient_panel",
  "product": { "name": null, "brand": null, "quantity": null,
               "barcode": "8901234567890", "image_url": null },
  "identified_via": null, "score": null }
```

```jsonc
// reason: "barcode_not_found" — no barcode decoded from the photo at all
{ "action": "scan", "product_found": false,
  "verdict": "unidentified", "reason": "barcode_not_found",
  "next_action": "photograph_ingredient_panel",
  "product": { "name": null, "brand": null, "quantity": null,
               "barcode": null, "image_url": null },
  "identified_via": null, "score": null }
```

`product_found` is `true` for every analysed product and `false` here. `reason`
is one of:

- `unlisted_product` — a barcode WAS read, but the product is unknown (or
  known by name with no ingredient list on record). `product.barcode` is set.
- `barcode_not_found` — Barcode-mode scan (no `label_scan`), no barcode
  decoded from the photo at all (wrong angle, front of pack, no barcode in
  frame). `product.barcode` is `null`. **Not** the same claim as
  `unlisted_product` — no barcode was ever read, so don't show the barcode
  back to the user. Recommended copy (what the server's own text says, if
  this block's `text` field is shown rather than app-authored copy): *"The
  barcode is not found in the database. Please upload a photo of the
  ingredient label and I'll analyse it directly."*
- `non_retail_symbol` — the code read is not a retail product barcode (a QR
  code or internal/logistics symbol).
- `unreadable` — no barcode and (in a `label_scan` call) OCR found nothing
  usable either.

For `unlisted_product` and `barcode_not_found`, show "Product not found — scan
its label to add the details" and let the user photograph the label;
`next_action` is `photograph_ingredient_panel` for both.

**Second call — the label scan.** Same `scan` action, with the label photo and
`label_scan: true`. This call runs OCR only — the barcode is never decoded
from the photo on this call, even if one is in frame, so it can never
silently fall back into the barcode pipeline. Optionally send what the user
typed:

```jsonc
{ "action": "scan", "scan_type": "product",
  "label_scan": true,
  "barcode": "8901234567890",     // optional, 6–14 digits — the one from the first response
  "product_name": "Choco Bar",    // optional
  "brand": "Acme" }               // optional
// + the label photo as a multipart file part (or the usual attachments)
```

The result is a normal analysis (`identified_via: "ocr"`) and `product` carries
the barcode / name / brand you sent — there is no database lookup on this
call for those to be checked against. Without `label_scan: true`, `barcode`,
`product_name` and `brand` are ignored. An invalid `barcode` is a `400`.

⚠️ The analysis is for that scan only: the label details are **not** saved for
other users (a wrong label must not change the answer for everyone), so
scanning the same barcode again returns "not found" until it is in a database.

A Barcode-mode photo (no `label_scan`) that doesn't decode to a barcode at all
— wrong angle, front of pack, or a non-product code such as a QR code — is
**not** OCR'd any more either; it returns `barcode_not_found` or
`non_retail_symbol` the same way, prompting the same label-photo follow-up.
OCR only ever runs on the dedicated `label_scan: true` call above.

#### Product search → analyse the product the user picks

**1. Search by name — `product.search`**

```jsonc
{ "action": "product.search", "query": "amul butter",
  "limit": 10,                    // optional, 1–20, default 10
  "product_type": "food" }        // optional: "food" | "cosmetic" (default: both)
```
```jsonc
{ "action": "product.search", "query": "amul butter", "remote_available": true,
  "products": [
    { "barcode": "8901262010153", "name": "amul butter", "brand": null, "quantity": "100 g",
      "image_url": "https://images.openfoodfacts.org/…/front_en.3.200.jpg",
      "category": "Dairies", "product_class": "food", "source": "off",
      "has_ingredients": null } ] }
```

- `query` must be 2–100 characters (`400` otherwise). Debounce type-ahead (e.g.
  ~400 ms) — upstream search is rate-limited.
- Products we already know come first (`source: "local"`), then Open Food Facts
  (`off`, food) and Open Beauty Facts (`obf`, cosmetics). Each product appears once.
- `brand`, `quantity`, `image_url`, `category` can be `null`.
- `has_ingredients`: `true`/`false` when known, **`null` when the source cannot
  say** (food results from Open Food Facts never include ingredient text). Do not
  treat `null` as "no ingredients".
- `remote_available`: `false` means the public database could not be reached, so
  the list may be incomplete (local results still return); `null` means we did
  not need to ask it. `503 product search is currently unavailable` means nothing
  could be searched at all — an **empty `products` list with `200` means no match**.

**2. Analyse the chosen result — `scan` with the barcode and no photo**

```jsonc
{ "action": "scan", "scan_type": "product", "barcode": "8901262010153" }
```

This returns the same response as a photo scan: `verdict`, `payload.blocks`,
`product`, `identified_via: "barcode"`, `score`, `product_found: true`. If the
product has no ingredient list on record it returns `product_found: false`,
`reason: "unlisted_product"` and `next_action: "photograph_ingredient_panel"` —
continue with the label-scan step above. `barcode` must be 6–14 digits (`400`
otherwise); it is ignored if a photo is also sent.

---

### 4.3 `upload` — ✅ store a file, get OCR text and a ready reply

Use this to upload once and reference the handle later (in `chat` or `scan`),
or to get an immediate OCR summary without starting a full conversational
turn.

```js
const fd = new FormData();
fd.append("action", "upload");
fd.append("file", blob, "report.jpg");
```

```jsonc
// response
{
  "action": "upload",
  "attachments": [{
    "attachment_id": "5095aa07...",
    "mime_type": "image/jpeg",
    "size_bytes": 137783,
    "sha256": "661b173e...",
    "deduplicated": false,
    "extracted_text": "Blood glucose (fasting): 94 mg/dL\nHbA1c: 5.4%\n...",
    "response": "I've had a look at what you uploaded — it looks like a fasting blood glucose and HbA1c panel. Both values are within typical ranges..."
  }],
  "errors": [],
  "response": "I've had a look at what you uploaded — ..."   // convenience: first non-empty per-attachment response
}
```

What happens server-side, automatically, per file: for a **PDF** the text
inside it is read directly (scanned PDFs are rendered and OCRed when that is
installed); for an image, OCR runs (an external OCR service, cached by content
hash). Then — if OCR produced text — an LLM pass
cleans the raw OCR text (fixes scan artefacts, never invents values) and
drafts `response`, a short reply describing what the document contains.
**Both `extracted_text` and `response` are `null`/absent if nothing readable
was found or the file isn't the kind of document with text on it** (e.g. a
photo of a barcode) — this is not an upload failure. Each attachment also has
`extraction_status` (`"ok"`, `"empty"` or `"failed"`) and `extraction_error`
(a plain-language reason, e.g. a password-protected or damaged PDF) so the app
can tell the user why. If `chat` references a **PDF** that has no readable
text, it returns HTTP **422** with that reason instead of a generic reply.
A PDF uploaded earlier without text is read again when `chat` first uses it.

The stored `extracted_text` is what a later `chat` call automatically
surfaces as context if you reference the same `attachment_id` (§4.1).

`deduplicated: true` means those exact bytes were already stored for this
user — a free re-upload, not an error. One bad file doesn't sink the others:
it appears in `errors` while the rest still store.

Attachments expire and are deleted after `ATTACHMENT_TTL_DAYS` (default
**30 days**) — don't treat an `attachment_id` as permanent storage.

Then reference the handle in a later turn:

```jsonc
{ "action": "chat", "message": "what does my report say about my sugar levels?",
  "attachments": [{ "attachment_id": "5095aa07...", "mime_type": "image/jpeg" }] }
```

Same limits as `scan` (§4.2), because both go through the same multipart
parsing in `main.py`: **max 8 MB per file, 5 files per request**, accepted
MIME types `image/jpeg`, `image/png`, `image/webp`, `image/heic`,
`application/pdf`. Over either limit is a `413` with the exact reason in
`error` (e.g. `"'photo.jpg' is 9437184 bytes; the limit is 8388608"` — both
numbers are always bytes, 8388608 = 8 MB) — this `413` has a real
`request_id` and a line in the server's own request log, so if the app ever
needs to confirm whether the backend actually saw and rejected a file versus
never receiving it at all, that's the thing to check.

**(2026-12-07) A user-reported "Photo couldn't be used — image too large or
an unsupported format" never showed up in the backend logs for that session**
— no request, no `413`, nothing, at the timestamp it happened. That means
this check is almost certainly running client-side, before the file is even
sent, which is fine in principle (fail fast, save the upload) — but worth
double-checking this app's local size/format check is reading the *real*
limits above (8 MB, and specifically that `image/heic` is allowed — iPhones
default to shooting HEIC, and a client check that doesn't recognise it would
block a perfectly valid photo before it ever reaches the server).

---

### 4.4 `sync` — ✅ push health data (with the gaps from §0)

```jsonc
{
  "action": "sync",
  "profile": {
    "display_name": "...",
    "date_of_birth": "1994-03-02",   // stored, but NEVER read back — see below
    "age_band": "25-34",             // send this if you want the assistant to know age at all
    "sex": "female",
    "height_cm": 168,
    "weight_kg": 61.5,
    "pregnancy_status": "none",      // free text column; no server-side enum, but see note below
    "goals": ["lose fat", "run a 10k"],
    "preferences": ["vegetarian", "no early-morning sessions"]
  },
  "metrics": [{ "metric": "weight", "measured_on": "2026-08-01", "value": 61.5, "unit": "kg", "source": "manual" }],
  "nutrition": [{ "consumed_on": "2026-08-01", "calories": 2100, "protein_g": 130 }],
  "activities": [{ "started_at": "2026-08-01T06:30:00Z", "activity_type": "run", "duration_min": 42 }],
  "medical": { "report_date": "2026-07-20", "bmi": 22.1, "systolic": 118, "diastolic": 76,
               "hba1c": 5.4, "conditions": ["PCOS"], "allergies": ["peanuts"], "medications": ["metformin"] }
}
```

```jsonc
{ "action": "sync", "written": { "profile": 1, "metrics": 1 }, "ignored": {}, "aggregate_job_id": "..." }
```

All four top-level sections (`profile`, `metrics`, `nutrition`, `activities`,
`medical`) are independently optional — send only what changed.

**(2026-12-08) What is kept and what is replaced:**
- **`ignored`** lists field names the backend did not recognise, per section,
  e.g. `{"profile": ["weight"]}` means `weight` was not stored (use
  `weight_kg`). It should always be `{}`; anything in it is a bug in the app.
- A field you **leave out** keeps its stored value. A field you send as
  `null` (or `[]` for a list) **clears** it, so leave out what the user did
  not touch instead of sending `null`.
- `medical`: one record per `report_date`. A new date starts from the latest
  earlier record, so blood pressure or allergies saved before are not lost
  when only `conditions` is sent. `allergies: []` means "no allergies".
- `nutrition`: resending a day updates only the fields sent. Also accepts
  `entries` (the meal list, any JSON) and `diet_quality` (a number).
- Numbers in `medical` and `nutrition` must be numbers or `null`; anything
  else is a `400` and nothing from the call is stored.

### Dashboard read contract

After syncing Health Connect data, request the values used by the Dashboard,
Recovery Pattern, Sleep, and Goals screens:

```jsonc
{ "action": "dashboard" }
```

The response contains `recovery` (0–100), `strain` (0–21), `sleep` (0–100),
exactly seven `recovery_history` calendar entries, and the most recent
`body_fat` reading. Each score includes `source: synced | derived | unavailable`
so the UI can distinguish a wearable-provided score from a backend estimate.
The optional ISO `date` field supports historical dashboard reads and defaults
to the server's current date. See `API.md` for the full response example.

#### `profile` fields — accepted vs. actually usable

| field | type | accepted | read back by the assistant |
|---|---|---|---|
| `display_name` | string | ✅ | ✅ |
| `date_of_birth` | ISO date | ✅ stored in `user_profile.date_of_birth` | ⛔ **never read.** No code anywhere computes `age_band` from it. If you only send this, the assistant knows nothing about the user's age. |
| `age_band` | free string | ✅ | ✅ — used directly, e.g. `"age 25-34"` in the context summary. No enum is enforced server-side; pick a consistent format across the app (`"25-34"` or an exact age as a string both work; just be consistent) |
| `sex` | free string | ✅ | ✅ |
| `height_cm` | number | ✅ | ✅ |
| `weight_kg` | number | ✅ | ✅ |
| `pregnancy_status` | free string, `VARCHAR(32)` | ✅ | ✅. No server-side enum on this endpoint, but the chat-side auto-capture that extracts this from conversation only ever writes one of `pregnant` / `breastfeeding` / `trying` / `none` — send the same four values from the app for consistency. |
| `goals` | list of strings | ✅ (was missing from `API.md`) | ✅ — appears verbatim as "goals: ..." in what the model reads |
| `preferences` | list of strings | ✅ (was missing from `API.md`) | ✅ — same, "preferences: ..." |

Any other key inside `profile` is not stored; it is listed in the response's
`ignored` so the mistake is visible.

#### `metrics[]` — the canonical metric-name allowlist

```jsonc
{ "metric": "weight", "measured_on": "2026-08-01", "value": 61.5, "unit": "kg", "source": "manual" }
```

`sync` writes *any* `metric` string you send to the database with no
validation. But only these **exact** twelve names are ever surfaced back into
what the assistant can see or reason about (`KNOWN_METRICS` in
`packages/storage/repositories/health.py`, used to filter both the "latest
metrics" snapshot and every rolling-average/trend lookup):

```
recovery, strain, sleep, sleep_hours, rhr, hrv,
weight, steps, spo2, respiratory_rate, body_fat, vo2max
```

Notably **not** on this list, so don't send them as metrics — they either go
elsewhere or aren't tracked at all:
- **`height`, `waist`** — not tracked as metrics anywhere; height lives on
  `profile.height_cm` and there is no waist field at all currently.
- **`systolic`, `diastolic`** — send these under `medical.systolic` /
  `medical.diastolic` instead (see below), not as metrics.
- **`resting_hr`** — the metric name is `rhr`, not `resting_hr`. (Note: the
  chat-side auto-capture from conversation actually uses `resting_hr`
  internally when a user *mentions* their resting heart rate in a message —
  that's a separate, pre-existing inconsistency in the backend, not
  something the app needs to work around. From the app, always use `rhr`.)

`measured_on` (ISO date), `unit`, and `source` are optional; `source` is part
of the row's uniqueness — a wearable-sourced and a manually-entered value for
the same day are both kept, not overwritten. Sync is idempotent on
`(user, metric, measured_on, source)` — safe to re-send.

#### `nutrition[]`

```jsonc
{ "consumed_on": "2026-08-01", "calories": 2100, "protein_g": 130, "carbs_g": 220,
  "fat_g": 70, "fiber_g": 28, "sugar_g": 45, "sodium_mg": 2100, "water_ml": 2000 }
```

One row per day (`consumed_on`), upserted — re-sending the same date
overwrites, it doesn't add a second entry.

#### `activities[]`

```jsonc
{ "started_at": "2026-08-01T06:30:00Z", "activity_type": "run", "duration_min": 42,
  "distance_m": 8000, "calories": 410, "load": 62 }
```

`activity_type` is a free string (no enum) — pick consistent values across
the app since `weekly_volume_by_type` groups by the exact string.

`started_at` is required (`activity_session.started_at` is `DATETIME(3) NOT
NULL`) and is now parsed with `datetime.fromisoformat` after normalising a
trailing `Z` to `+00:00` — both `"2026-08-01T06:30:00Z"` and
`"2026-08-01T06:30:00.551571Z"` (any 1–6 fractional digits) are accepted;
MySQL rounds anything past millisecond precision. **Before this fix,
`started_at` was passed straight through to the SQL layer unparsed** — MySQL
doesn't accept the ISO-8601 `T`/`Z` syntax for an implicit string→DATETIME
conversion, so every `sync` call carrying an activity failed with a bare
`500 "internal error"` no matter how the timestamp was formatted, and a
missing `started_at` hit the `NOT NULL` constraint the same way. Both now
fail cleanly with a `400` naming `activities[].started_at` instead. If you
were seeing 500s on activity sync, this was it — no client-side change is
required, but the app can now also rely on a `400` (not a 500) for a
malformed or missing timestamp.

#### `medical`

```jsonc
{ "report_date": "2026-07-20", "bmi": 22.1, "systolic": 118, "diastolic": 76, "hba1c": 5.4,
  "lipids": {"ldl": 110, "hdl": 55}, "labs": {}, "flags": [],
  "conditions": ["PCOS"], "allergies": ["peanuts"], "medications": ["metformin"] }
```

Every `sync.medical` call inserts a brand-new `medical_report` row (it's not
an upsert), and the assistant only ever reads the single most recent row —
so whatever `allergies`/`conditions`/`medications` you send here becomes the
**whole** list the assistant sees, not a merge with what was sent before.
Send the complete current list every time, not just what changed. This is
different from the chat-side auto-capture, which only ever *adds* to the
existing list and never removes — so a manual edit through `sync` (which can
drop an item) should be a deliberate, explicit user action in the UI, not
something triggered from an inferred suggestion.

---

### 4.4a Value limits on `sync` (400 when outside)

`profile.weight_kg` 25–400, `profile.height_cm` 80–250; metrics: `weight` 25–400 kg
(lb is converted), `body_fat` 3–70 %, `steps` 0–100000, `spo2` 50–100, `rhr` 20–200,
`hrv` 1–500, `sleep_hours` 0–24. Outside → HTTP 400 with the field named. Validate in the app too.

Nutrition totals per day are limited too: `calories` 0–10000, `protein_g` 0–500, `carbs_g` 0–1000,
`fat_g` 0–500, `fiber_g` 0–200, `sugar_g` 0–1000, `sodium_mg` 0–20000, `water_ml` 0–15000 (400 otherwise).
Meal names do NOT go at the top of a nutrition day (`name` is reported in `ignored`): put each meal inside `entries`, e.g. `"entries":[{"name":"chicken","calories":300}]`.
Saving `profile.weight_kg` also updates today's stored `weight` metric, so `context.latest_metrics` and the profile always agree.

### 4.4b `dashboard.history` — a run of days in one call

Request: `{"action":"dashboard.history","days":30,"date":"2026-12-09"}` (`days` 1–90, default 30; `date` optional).
Response: `{"action":"dashboard.history","from":"...","to":"...","history":[{"date":"2026-11-10","recovery":{"value":72,"source":"calculated"},"strain":{...},"sleep":{...}}]}` oldest first.
Use this for the 30-day chart instead of 30 `dashboard` calls.

`biological_age_calculator`: as of 2026-12-15, you no longer need to send `features` or
`chronological_age` at all — every one of the 12 inputs is read from the backend's own weekly-averages
table (`bioage_weekly_input`) by default. Anything you *do* send in `features`/`chronological_age`/`gender`
overrides just that name; the response lists which names came from storage in `filled_from_account`. Full
detail, including the six parameters that are now mandatory, in §4.5.
`sleep.sync` now stores under source `health_connect`, so there is one `sleep_hours` per day.

**Strain timing and sleep without stages**
- `dashboard` is calculated on every request. A workout is saved before `sync` / `health.sync` responds, so call
  `dashboard` right after; do not wait for or poll `aggregate_job_id` (it only refreshes chatbot context).
- A synced `strain` lower than what the stored activity implies is ignored (`source: "derived"`).
  Strain has one decimal: a very short workout (1 min, under 1 kcal) adds only about 0.1.
- A sleep session with no stage records returns `time_asleep_mins`, `bed_time` and `wake_time`; `stages`,
  `sleep_efficiency` and `time_in_bed_mins` stay `null` by design (they cannot be measured). Show `--`.

`sync` `profile` also accepts `fitness_level` (`Beginner`, `Intermediate`, `Advanced`, `Elite`, or `null`); anything else is a 400.
It is one of the 12 biological-age inputs, which the backend now keeps as weekly averages (`docs/biological_age_weekly_inputs.md`).

### 4.5 `biological_age_calculator` — ⚠️ biological age, read the caveat

A single "missing-aware" Linear Regression model over 12 recognised
parameters. **As of 2026-12-15, the normal call needs no body at all** —
every one of the 12 (including age, from date of birth) is read from the
backend's own weekly-averages table (`bioage_weekly_input`, refreshed
first so a just-synced value is never stale; the same data
`biological_age.inputs` — §4.5.2 — returns on its own). Three ways to call
it, in practice:

**A — the normal call, nothing sent:**

```jsonc
{ "action": "biological_age_calculator" }
```

**B — `features`/`chronological_age`/`gender` as overrides.** Anything you
send here wins over the stored value for that specific name only; anything
you don't send still comes from storage. Useful for a "what if" screen, or
while you're not yet confident the stored data is right for a given user —
not required for ordinary use:

```jsonc
{
  "action": "biological_age_calculator",
  "chronological_age": 45,
  "gender": "male",
  "features": { "sleep_hours": 7.5, "resting_heart_rate": 60, "hrv": 55, "recovery_score": 70 }
}
```

**C — a file** (multipart, or JSON with a stored `attachment_id`): a CSV or
JSON of daily metrics. One row's worth of the 12 recognised columns is
used — if the file has several rows, numeric columns are averaged and
categorical columns take the first non-null value. This predicts from one
snapshot, not the stored weekly data, and **`chronological_age` is still
required** for this path specifically (a CSV has no date of birth to read
age from):

```js
const fd = new FormData();
fd.append("action", "biological_age_calculator");
fd.append("chronological_age", "45");
fd.append("gender", "male");
fd.append("file", csvBlob, "daily_metrics.csv");
```

| field | required | value |
|---|---|---|
| `chronological_age` | only with `attachments` (a file) | number, 1–120; otherwise defaults to the stored week's age |
| `gender` | no | an actual model input (one-hot encoded); defaults to the stored profile sex |
| `return_features` | no | boolean, default `false` — file path only |
| `features` | no | object of biometric values, as an override — see the parameter table below |
| `attachments` (or a stored `attachment_id`) | no | one CSV/JSON file of daily metrics, instead of the stored weekly data |

**Recognised `features` keys** (anything else is ignored, reported back in
`additional_input_detected`, not rejected):

| key | type / range | aliases also accepted | mandatory? |
|---|---|---|---|
| `age` | filled in automatically from `chronological_age` — don't send it separately | — | ✅ |
| `gender` | free string, e.g. `"male"`/`"female"` | — | ✅ |
| `height_cm` | numeric, 30–250 | `height` | ✅ |
| `weight_kg` | numeric, 1–500 | `weight` | ✅ |
| `recovery_score` | numeric, 0–100 | — | ✅ |
| `day_strain` | numeric, 0–100 | `strain` | ✅ |
| `hrv` | numeric, 0–1000 (ms) | — | optional |
| `resting_heart_rate` | numeric, 20–250 (bpm) | `resting_hr`, `rhr` | optional |
| `calories_burned` | numeric, 0–100000 (daily expenditure) | `calories` | optional |
| `sleep_hours` | numeric, 0–24 | `sleep`, `sleep_mean` | optional |
| `activity_type` | free string, e.g. `"Running"`, `"Yoga"`, `"Rest Day"` | — | optional |
| `fitness_level` | free string, e.g. `"Beginner"`, `"Advanced"` | — | optional |

A recognised key with an out-of-range or wrong-type value is a 400.

**⚠️ Six of the 12 — marked ✅ above — are now mandatory: `age`, `gender`,
`height_cm`, `weight_kg`, `recovery_score`, `day_strain`.** These are
checked after overrides are merged with the stored values, so an override
can supply one the database doesn't have. If any of the six is still
missing, the call refuses outright (422) rather than predicting from a
sparser set — it does **not** fall back to the old "at least one
non-age parameter" behaviour. The other 6 are unchanged: missing-aware,
degrade `data_quality_percent` but never block a prediction. **In practice
this should rarely trip** for a user with a date of birth, profile sex,
height/weight on file, and any recovery/strain data synced for the current
week — all six are exactly what the weekly table already fills in for a
normally-onboarded, syncing user.

Max **8 MB**, **1 file** (extras ignored, first used) for the file path.

```jsonc
{
  "action": "biological_age_calculator",
  "can_predict": true,
  "predicted_biological_age": 29.8,
  "chronological_age": 30.0,
  "gender": "male",
  "biological_age_advance": -0.2,
  "prediction_method": "Missing-Aware Linear Regression Model",
  "model_type": "Scikit-Learn Linear Regression (availability-mask features)",
  "model_description": "...",
  "data_period": "Single snapshot",
  "parameters_source": "database",
  "filled_from_account": ["age", "day_strain", "gender", "height_cm", "recovery_score", "sleep_hours", "weight_kg"],
  "features_used": { "age": 30.0, "gender": "male", "height_cm": 178.0, "weight_kg": 75.0, "sleep_hours": 7.5, "resting_heart_rate": 60.0, "hrv": 55.0, "recovery_score": 70.0, "day_strain": 6.0 },
  "unavailable": [
    { "name": "calories_burned", "reason": "Not supplied, or supplied but invalid/unverified." }
    /* ...one entry per unsupplied key... */
  ],
  "additional_input_detected": [],
  "data_quality_percent": 75.0,
  "adjustments": [ /* see §4.5.1 — lifestyle/biomarkers, independent of this layer */ ],
  "biomarkers_status": { /* see §4.5.2 just below — always present when can_predict is true */ },
  "explanations": ["Missing-aware linear model inference: 29.8 yrs from 9 of 12 recognised parameters (...)."]
  // + "features": {...} only when return_features=true (file path)
  // "parameters_source"/"filled_from_account" only present on the database-sourced path (A/B above), not the file path (C)
}
```

`data_quality_percent` is `(recognised features supplied) / 12 * 100` — use
it to show how complete the input was. `prediction_method`/`model_type`
identify what answered (currently always the one model). `explanations` is
plain-text, safe to show directly; `unavailable` lists which of the 12 keys
weren't usable and why. `parameters_source: "database"` tells you this
call used the stored weekly data (path A/B); it's absent on the file path
(C).

**The 422 "missing required data" response** — when one or more of the six
mandatory parameters above aren't available at all (new in this change):

```jsonc
// HTTP 422
{
  "success": false,
  "error": "Minimum required data is not available to calculate biological age. Missing: gender, day_strain. These parameters must always be available: age, gender, height_cm, weight_kg, recovery_score, day_strain.",
  "request_id": "..."
}
```

The `error` string always names exactly which of the six are missing, by
the same key names as the parameter table above — safe to show directly,
or parse out the names after "Missing: " if you want a more custom UI
(e.g. "We need your height, weight and gender to calculate this — add
them in your profile"). There is no structured JSON body on a non-2xx
response (see §1's envelope) — the names are only in this string.

> **Read before presenting this as authoritative.** This model was trained
> on a public dataset against a **biological-age label computed by a
> formula** from the same inputs (HRV, resting heart rate, sleep, recovery),
> not an independently measured one. The source dataset also has a
> confirmed data-quality defect: a small percentage of rows have physically
> impossible values (e.g. `calories_burned` far outside any plausible
> daily range) that weren't filtered out before training. Treat a result
> from this model as an informed heuristic, not a clinical measurement —
> present it to users accordingly (e.g. not as a medical result).

| status | meaning |
|---|---|
| 400 | input validation (age out of range, an out-of-range feature value, a file path with no `chronological_age`, missing/oversized/unreadable file) |
| 422 | couldn't produce a result — either the new "required parameters missing" case (names them in `error`, see above) or the older "nothing recognised besides age" case |
| 503 | biological-age module unavailable on this deploy |
| 500 | internal processing error, with a specific message and stage in `error` — not the generic `"internal error"` other actions return |

**`biological_age.inputs` — read-only, the exact stored data above, without
running the model.** Useful for a "here's what we know about you" or a
weekly-trend screen, and for debugging why a calculation came back with
fewer parameters than expected:

```jsonc
// request
{ "action": "biological_age.inputs", "weeks": 4 }
```

```jsonc
// response — weeks newest first; only the kept weeks exist (currently the
// last 4: the running week plus the 3 before it)
{
  "action": "biological_age.inputs",
  "weeks": [{
    "week_start": "2026-12-07", "week_end": "2026-12-13", "days_in_window": 7,
    "age": 35, "gender": "Male", "height_cm": 180.0, "weight_kg": 78.0,
    "hrv": 46.0, "resting_heart_rate": 62.0, "calories_burned": 300.0,
    "activity_type": "Running", "activity_type_raw": "Running",
    "fitness_level": "Intermediate", "recovery_score": 71.4, "day_strain": 6.2,
    "sleep_hours": 7.5, "calculated_bio_age": 29.8,
    "days_with_data": { "hrv": 7, "resting_heart_rate": 2, "calories_burned": 2,
                        "recovery_score": 7, "day_strain": 7, "sleep_hours": 7 }
  }]
}
```

`weeks` (request) is 1–52, default 8 — only the weeks actually kept exist.
`calculated_bio_age` is new (2026-12-15): the last `biological_age_calculator`
result computed from that week's data, written back automatically every
time that action succeeds — `null` until a calculation has run for that
week. `days_with_data` tells you how many of the days behind an average
actually had data (e.g. HRV averaged over 7 days vs. just 1) — useful for
a confidence indicator next to each value. Full column-by-column detail in
`docs/biological_age_weekly_inputs.md`.

#### 4.5.1 Lifestyle + biomarker layers (2026-12-10, lifestyle.sync added 2026-12-10) — ⚠️ read before building onboarding around this

Two additive layers on top of the model above: a **lifestyle** layer
(smoking, alcohol, nutrition — threshold-based, not part of the ML model)
and a **biomarkers** layer (a 9-blood-marker "PhenoAge" estimate). Both are
**optional and missing-aware** — a user with neither contributes nothing,
and the response is byte-for-byte what it was before either existed.

**The `biological_age_calculator` request itself never changes** for
either layer — call it exactly as in §4.5. Whatever lifestyle/biomarker
data the account has on file (from either path below) is picked up
automatically. The response differs in two ways when it is:

1. `predicted_biological_age` and `biological_age_advance` **already have
   both layers' effect baked in** — do not re-apply anything from
   `adjustments[]` yourself, it is shown for transparency/breakdown only,
   not for you to add on top.
2. `adjustments[]` (always present, usually `[]`) gains up to two entries:

```jsonc
"adjustments": [
  { "layer": "lifestyle", "years": 1.8, "by_factor": { "smoking": 0.0, "alcohol": 1.8, "nutrition": 0.0 } },
  { "layer": "biomarkers", "years": -0.6, "phenoage": 29.4 }
]
```

**Lifestyle now has a dedicated write action — `lifestyle.sync` — built
for exactly the onboarding-screen case:**

```jsonc
{
  "action": "lifestyle.sync",
  "smoking": { "years_active": 0 },
  "alcohol": { "avg_drinks_per_week": 3 },
  "nutrition": { "score": 62 }
}
```

Send any subset of the three — a single onboarding screen that only asks
about smoking can send just `smoking`. Response: `{"action": "lifestyle.sync", "written": {"smoking": {"years_active": 0}, ...}}` —
`written` echoes back only what that call actually changed.

**Within one factor, a field you don't send is left untouched, not
blanked** — if an earlier `lifestyle.sync` call already stored
`years_active` for this user, and a later screen sends only
`years_since_quit`, the stored `years_active` survives; only the fields
you actually include change. So re-sending the same factor later (e.g. the
user edits their answer in settings) only needs to include the field that
changed. (`lifestyle.sync` is this data's only write path now — the
chatbot can read it back but, as of 2026-12-18, no longer writes it.)

**Biomarkers still have no dedicated app action** — no `sync`-style write
for the 9 blood markers exists yet; that table is populated only by the
chatbot reading an uploaded lab report or a value mentioned in chat (via
an internal tool call, not something the app calls). If product wants a
manual lab-values entry screen instead of depending on chat, that is new,
unbuilt work — say so rather than assuming it exists.

**How to ask for each lifestyle factor (onboarding copy guidance):**

- **Smoking** — ask as a flow, not one field: first "Have you ever smoked
  or vaped?" (No → send `{"years_active": 0}` and stop there). If yes:
  "Are you currently smoking/vaping, or did you quit?" then ask the
  relevant numbers — currently smoking: *how many years* (`years_active`)
  and *how much per day* (`intensity_per_day` — cigarettes/day, or a
  vaping frequency+strength number); quit: the same two, plus *how many
  years since quitting* (`years_since_quit`). Every numeric field here is
  independently optional — if the user can answer "yes, currently" but
  doesn't want to give an exact cigarette count, send `years_active` alone.
- **Alcohol** — one question: "On average, how many standard drinks per
  week?" A clear "I don't drink" maps to `{"avg_drinks_per_week": 0}` —
  send the explicit 0, don't just skip the field; skipping means "unknown"
  to the backend, not "none".
- **Nutrition** — this is a 0–100 diet-quality score the app itself must
  compute (from whatever food-logging/diet-quiz data the app already has)
  and send as `score` — the backend does not derive it from raw food logs.
  If the app has no such score for this user, **don't ask the user to
  self-estimate a number out of 100** — just don't send `nutrition` at all
  until a real score exists; this field is designed to be skippable for
  exactly that reason.

*Biomarkers — any subset of 9, each with a value and the unit it was
measured in (the server converts units itself — never pre-convert before
sending/saying it in chat):*

| marker | canonical unit | other accepted units |
|---|---|---|
| Albumin | g/L | g/dL |
| Creatinine | µmol/L | mg/dL |
| Glucose | mmol/L | mg/dL |
| CRP (hs-CRP) | mg/dL | mg/L, nmol/L |
| Lymphocyte percent | % | — (an absolute count, e.g. 10^9/L, is a different quantity and is rejected, not converted) |
| MCV | fL | — |
| RDW | % (RDW-CV) | — (RDW-SD in fL is a different measurement and is rejected) |
| ALP | U/L | IU/L |
| WBC count | 1000 cells/µL (≡ 10^9/L) | a raw cells/µL count |

Fewer than 5 of the 9 present → the biomarkers layer contributes nothing
to `adjustments[]` (no partial entry) — same missing-aware philosophy as
the physiological model's own 12 inputs. As of 2026-12-15 this is no
longer silent: see `biomarkers_status` just below, always present
whenever `can_predict` is `true`.

#### 4.5.2 `biomarkers_status` — whether the 9-biomarker layer actually ran

Whenever `can_predict` is `true`, the response now always includes a
`biomarkers_status` field reporting on the blood-biomarkers layer above —
previously it just silently vanished from `adjustments[]` with no
explanation when there wasn't enough data; now it always says why, one way
or the other.

**Fewer than 5 of the 9 biomarkers on file — no values sent at all, just a
caption:**

```jsonc
"biomarkers_status": {
  "available_count": 3,
  "required_minimum": 5,
  "sufficient": false,
  "message": "Biomarkers available (3) are fewer than the minimum of 5 required to include this layer."
}
```

Show `message` directly, or build your own copy from `available_count`/
`required_minimum` — e.g. "3 of 9 lab values on file; add 2 more to
include this in your biological age." No `used` key in this case — by
design, partial biomarker values are never sent when there aren't enough
of them to be used.

**5 or more of the 9 available — the layer ran, and reports exactly which
ones and their values:**

```jsonc
"biomarkers_status": {
  "available_count": 6,
  "required_minimum": 5,
  "sufficient": true,
  "used": {
    "albumin_g_per_l": 45.0, "creatinine_umol_per_l": 80.0, "glucose_mmol_per_l": 5.0,
    "crp_mg_per_dl": 0.12, "lymphocyte_percent": 30.0, "wbc_k_per_ul": 6.2
  }
}
```

The same `used` values also appear inside the corresponding
`adjustments[]` entry (`{"layer": "biomarkers", "years": ..., "phenoage": ..., "used": {...}}`)
— `biomarkers_status.used` exists as a standalone field so you don't have
to search `adjustments[]` for the biomarkers entry just to show which labs
were considered. `sufficient: true`/`false` is the single field to branch
your UI on; the rest is for building whatever copy you want around it.

---

### 4.6 `context` — ✅ what the assistant currently knows

```jsonc
{ "action": "context" }
```

```jsonc
{
  "action": "context",
  "profile": { "display_name": "...", "date_of_birth": "1994-03-02", "age_band": "25-34",
               "sex": "female", "height_cm": 168, "weight_kg": 61.5,
               "pregnancy_status": "none", "goals": ["run a 10k"], "preferences": [] },
  "profile_version": 4,
  "consent": ["profile", "vitals"],
  "aggregate_versions": { "vitals": "12", "nutrition": "8" },
  "latest_metrics": [{ "metric": "weight", "value": 61.5, "unit": "kg", "measured_on": "2026-08-01" }]
}
```

Useful for a "your data" debug screen. Note `latest_metrics` here is
**unfiltered** — it shows every metric name you've ever synced, including
ones outside the `KNOWN_METRICS` allowlist from §4.4. That's the one place in
the API where an off-list metric name is visible; it still won't be used by
chat.

---

`context.profile` always returns `date_of_birth` (ISO date or `null`), `goals`
(list, possibly empty) and `pregnancy_status` (string or `null`), so the Profile
screen can be filled from this one call. `date_of_birth` is for display only —
it is never put in the assistant's prompt; send `age_band` for that.

---

### 4.7 `history.sessions` and `history` — ✅ restore chats

Authenticated. Use these after a reinstall or on a new device.

**List the user's conversations** (most recently active first):

```jsonc
{ "action": "history.sessions", "limit": 20, "offset": 0 }   // both optional, limit max 100
```
```jsonc
{ "action": "history.sessions",
  "sessions": [{ "session_id": "...", "title": "How can I sleep better?",
                 "last_message": "Keep a regular bedtime...", "message_count": 6,
                 "started_at": "2026-12-01 09:10:00", "updated_at": "2026-12-01 09:14:22" }],
  "has_more": false, "next_offset": null }
```

`title` is the first thing the user asked. Times are UTC. Sessions holding only
a scan (nothing typed) are not listed.

**Open one conversation:**

```jsonc
{ "action": "history", "session_id": "...", "limit": 20, "offset": 0 }   // session_id required
```
```jsonc
{ "action": "history", "session_id": "...",
  "turns": [{ "turn_id": "...", "role": "user", "content": "...",
              "created_at": "2026-08-05 12:01:33", "rating": null }],
  "has_more": true, "next_offset": 20 }
```

The first page is the **newest** messages, listed oldest to newest. Send
`offset: next_offset` for older ones (limit max 100). `rating` is `"up"`,
`"down"` or `null` on assistant replies; use `turn_id` with `chat.feedback`.
`content` is plain text: cards/blocks and attachments are not returned.

To continue a conversation, send its `session_id` with the next `chat` call.

---

### 4.8 `memory` — ✅ durable facts, user-visible and user-deletable

```jsonc
{ "action": "memory", "op": "list" }                                 // or omit op
{ "action": "memory", "op": "list", "kind": "goal" }                 // filter
{ "action": "memory", "op": "remember", "kind": "goal", "value": "run a 10k" }
{ "action": "memory", "op": "forget", "memory_id": 42 }
```

`op` is `list` | `remember` | `forget` — anything else is a 400.

```jsonc
{ "action": "memory", "memories": [{"id": 42, "kind": "goal", "value": "run a 10k", "confidence": 1.0, "updated_at": "..."}] }
{ "action": "memory", "stored": true }
{ "action": "memory", "forgotten": 1 }
```

**`kind` is a free string on this endpoint — the backend does not validate
it against a fixed list when called from the app.** For UI consistency
(grouping, icons, filters) use the same kinds the automatic chat-extraction
uses: `goal`, `dietary_restriction`, `disliked_exercise`, `preferred_exercise`,
`constraint`, `injury`, `schedule`, `equipment`, `motivation`. The assistant
captures facts from conversation automatically into these same kinds —
**build a screen for this.** Users need to see and delete what the assistant
has inferred about them; that's both a trust and a privacy requirement, not
an optional nicety.

---

### 4.9 `job_status` / `job_enqueue` — ✅ (client use is mostly `job_status`)

```jsonc
{ "action": "job_status", "job_id": "abc..." }     // one job
{ "action": "job_status" }                          // this user's recent jobs, limit default 20
```

```jsonc
{ "action": "job_status",
  "job": { "job_id": "...", "job_type": "chemical_research", "status": "succeeded", "attempts": 1, "result": {...} } }
```

`status`: `queued` | `running` | `succeeded` | `failed` | `cancelled`.

`job_enqueue` lets a caller start a job directly (`job_type` + `payload`).
**The app normally never needs this** — `chat`/`scan`/`sync` enqueue
background jobs for you automatically (ingredient research, context
aggregation, restaurant investigation, etc.), and `job_type: "etl_chemical_kb"`
is admin-only (403 otherwise). Only reach for `job_enqueue` if a specific
feature explicitly calls for starting one of these job types yourself:
`chemical_research`, `product_scan`, `deep_research`, `restaurant_investigation`,
`memory_summarise`, `profile_capture`, `context_aggregate`,
`embedding_backfill`, `ocr`.

---

### 4.10 `admin.*` — 🔒 not for the app

`admin.cache`, `admin.faq`, `admin.jobs`. All require `principal.is_admin`
(403 otherwise). Not used by the mobile client; listed here only so you don't
accidentally wire them up. Two settings relevant to what the app *displays*
(but not callable by the app) are covered in §5.

---

### 4.11 `auth.delete_account` — ✅ permanently delete the account

Authenticated (Bearer). The app re-authenticates with Firebase (password
dialog) and sends the **fresh** ID token:

```jsonc
{ "action": "auth.delete_account", "firebase_id_token": "<fresh token>" }
```
```jsonc
{ "action": "auth.delete_account", "deleted": true, "firebase_deleted": true,
  "removed": { "profile": 1, "metrics": 42, "chat_history": 18, "attachments": 3 } }
```

Deletes profile, metrics, nutrition, activities, medical rows, memories, chat
history and summaries, attachments (rows, files and their OCR text), jobs,
reminders, cached answers, consents and **all sessions** (refresh tokens stop
working), then deletes the Firebase user.

| status | meaning |
|---|---|
| 400 | `firebase_id_token` missing |
| 401 | token invalid, or the sign-in is older than 5 minutes (`recent sign-in required`) — re-authenticate and retry |
| 403 | the token belongs to a different Firebase account than the signed-in one |
| 502 | data **was** deleted but removing the Firebase user failed — call again with a fresh token to finish |

Idempotent: calling again after success returns `deleted: true`
(`firebase_deleted: false` when the Firebase user was already gone). After
success, discard all local tokens. An access token issued earlier stays valid
until it expires (≤15 min), so make no further calls with it.

---

### 4.12 `export.request` — ✅ export all health data

```jsonc
{ "action": "export.request", "format": "pdf" }     // "json" (default) | "csv" | "pdf"
```
```jsonc
{ "action": "export.request", "job_id": "...", "status": "queued", "format": "pdf", "poll_action": "job_status" }
```

| `format` | file you get | contents |
|---|---|---|
| `csv` | `health-data-export.zip` — one CSV per section (`profile.csv`, `metrics.csv`, `nutrition.csv`, `activities.csv`, `medical.csv`, `memories.csv`, `reminders.csv`, `chat_history.csv`, …) plus `README.txt`. Sections with no data are left out. UTF-8; opens in Excel, Numbers and Google Sheets. | **Everything** |
| `pdf` | `health-data-export.pdf` — a readable summary report: profile, latest value and 30-day average per metric, last 30 days of nutrition, last 30 activities, latest medical report, saved facts, reminders. | A **summary**: no chat history or attachment list. Non-Latin characters (e.g. Hindi) print as `?` — use CSV/JSON for the original text. |
| `json` | `health-data-export.json` | **Everything**, machine-readable |

Add `"force": true` to always start a **new** export instead of reusing a recent
one (use it for a "Regenerate" button, or to retry after a failed download).
An unknown `format` is a `400`. `pdf` returns `503 PDF export is not available
on this server` if the server lacks the PDF library. A user can have one fresh
export per format; asking again for the same format within 24 h returns that
job. Poll `{ "action": "job_status", "job_id": "..." }`. `job.status` goes
`queued → running → succeeded | failed`. While `running`,
`job.result = { "stage": "reading metrics", "progress": 40 }` (0–100). On
success:

```jsonc
"result": { "stage": "done", "progress": 100,
            "format": "pdf", "filename": "health-data-export.pdf",
            "download_url": "https://…/?export_token=…",
            "expires_at": "2026-10-25T10:00:00+00:00", "size_bytes": 48211,
            "emailed": true }
```

`download_url` is a signed link that expires after 24 h (`EXPORT_LINK_TTL_HOURS`).
**Use it exactly as returned** — it is a plain `GET` on the root path with an
`export_token` query parameter (the production host only routes `/` to the API;
any other path returns the web server's HTML 500, so never rewrite it to
`/export/download`). Opening it needs no Authorization header and downloads the file in the
requested format (the response sets `Content-Type` and a
`Content-Disposition: attachment; filename=…` header, so save it with that
name). `emailed` is true only when the
server has SMTP configured — **do not promise an email unless the deployment
has it**; `download_url` is always present. Requesting again within 24 h
returns the same job rather than starting another. An expired link returns 410.

---

### 4.13 `places.search` — ✅ restaurant search / autocomplete

```jsonc
{ "action": "places.search", "query": "truffles", "lat": 12.93, "lng": 77.62,   // lat/lng optional (bias only)
  "session_token": "uuid-per-typing-session", "limit": 5 }
```
```jsonc
{ "action": "places.search", "query": "truffles",
  "places": [{ "place_id": "ChIJ…", "name": "Truffles", "address": "Koramangala, Bengaluru" }] }
```

`query` ≥ 2 chars. Reuse one `session_token` for all keystrokes of one search.
A 503 means the place provider is not configured or unreachable (an empty
`places` list means genuinely no match). Pass the chosen `place_id` to `scan`:

```jsonc
{ "action": "scan", "scan_type": "restaurant", "place_id": "ChIJ…", "message": "Truffles" }
```

Without a `place_id` the name in `message` is searched; `place_resolved` is false only if there is no name at all.

`scan_job_results[0]` for a restaurant:

```jsonc
{ "query": "Truffles", "place_resolved": true,
  "place": { "place_id": "ChIJ…", "name": "Truffles", "address": "Koramangala, Bengaluru" },
  "summary": "No adverse findings located for Truffles in place resolution. I could not check regulatory records, recall notices, news, public complaints, so this is not a complete picture.",
  "no_adverse_findings": true,
  "stages_completed": ["place resolution"],
  "stages_unavailable": ["regulatory records", "recall notices", "news", "public complaints"],
  "findings": [{ "kind": "inspection|licence|recall|news|complaint|closure",
                 "scope": "branch|brand|unresolved", "summary": "…", "source": "…",
                 "url": "…", "date": "2026-03-01", "verified": true,
                 "counts_towards_assessment": true }] }
```

⚠️ **Only the news stage has a data source.** Regulatory records, recall notices
and public complaints are always in `stages_unavailable`. `findings` can hold
news items (reported, unverified, brand-level). Show unavailable stages as "not checked", never
as "all clear": `no_adverse_findings: true` with unavailable stages means
"nothing was checked", not "nothing was found".

---

### 4.14 `reminders` — ✅ create / list / update / delete

Categories: `dosage`, `feeding`, `medication`, `activity`, `health`, `petcare`.

```jsonc
{ "action": "reminders", "op": "create",
  "category": "dosage", "title": "Vitamin D", "subtitle": "1 tablet",
  "time": "08:30",                 // required, 24-hour HH:mm
  "days": [1, 3, 5],               // optional, 1 = Mon … 7 = Sun  -> weekly
  "date": "2026-11-02",            // optional, YYYY-MM-DD          -> one-off
  "enabled": true,                 // optional, default true
  "supplement_id": "…", "pet_id": "…", "item": "…" }   // optional, stored as sent
```

Schedule: `date` = one-off; `days` = weekly on those days; neither = daily.
Sending both `date` and `days` is a 400. Responses carry the reminder:

```jsonc
{ "action": "reminders", "reminder": { "id": "…", "category": "dosage", "enabled": true,
    "title": "Vitamin D", "subtitle": "1 tablet", "time": "08:30", "date": null,
    "days": [1, 3, 5], "supplement_id": null, "pet_id": null, "item": null } }
```

| op | request | response |
|---|---|---|
| `list` | optional `category` | `{ "reminders": [reminder, …] }` ordered by time |
| `create` | fields above (`category`, `title`, `time` required) | `{ "reminder": … }` |
| `update` | `id` + any fields to change (setting `date` clears `days` and vice versa) | `{ "reminder": … }` |
| `delete` | `id` | `{ "deleted": true or false, "id": "…" }` (already gone → `false`, not an error) |

400 for invalid fields (the message names the field), 404 for `update` on an
unknown id. Max 200 reminders per user. The backend only stores reminders —
scheduling the local/push notification is the app's job.

---

### 4.15 Forgot password (email → 5-digit OTP → new password) — ✅

Four actions, all **unauthenticated** (no `Authorization` header). They map to the
screens: email → OTP → new password → success. The password is changed in
Firebase Authentication; all existing sessions (Firebase and this API) are
signed out afterwards, so the success screen should send the user to Login.

**1. Email screen — `auth.password_reset.request`**
```jsonc
{ "action": "auth.password_reset.request", "email": "jane@example.com" }
```
```jsonc
{ "action": "auth.password_reset.request", "sent": true,
  "otp_length": 5, "expires_in": 600, "resend_after": 60 }
```
The response is **identical whether or not the email has an account** (and for
accounts that only use Google/Apple sign-in, which have no password). Show
"If an account exists, we've sent a code" — never "email not found".

**2. Resend — `auth.password_reset.resend`**
Same request and response as above (action name differs). It issues a new code and
the previous one stops working. Start a `resend_after`-second countdown on the OTP
screen and disable the button until it ends.

**3. OTP screen — `auth.password_reset.verify`**
```jsonc
{ "action": "auth.password_reset.verify", "email": "jane@example.com", "otp": "48213" }
```
```jsonc
{ "action": "auth.password_reset.verify", "verified": true,
  "reset_token": "<jwt>", "expires_in": 600 }
```
Keep `reset_token` in memory only. A wrong, expired or unknown code always returns
the same `400 invalid or expired code`. After **5 wrong attempts** the code is
void (`429 too many incorrect attempts; request a new code`) — send the user back to
resend.

**4. New-password screen — `auth.password_reset.confirm`**
```jsonc
{ "action": "auth.password_reset.confirm", "reset_token": "<jwt>", "new_password": "NewPassw0rd!" }
```
```jsonc
{ "action": "auth.password_reset.confirm", "reset": true }
```
Password rules (validate in the UI too): 8–128 characters, at least one letter
and one number. A rejected password returns `400` with the reason and the token
stays usable, so the user can correct it and retry. The token is single-use.

| status | meaning |
|---|---|
| 400 | invalid email / code / password; `invalid or expired code`; expired or used reset token |
| 429 | resend cooldown (60 s), more than 5 codes in an hour, too many wrong guesses, or too many requests from the IP. Honour the `Retry-After` header (seconds). |
| 502 | Firebase could not be reached; the token is not consumed, retry `confirm` |
| 503 | the server has no email delivery configured |

Limits: code valid 10 minutes; reset token valid 10 minutes; max 5 codes per email
per hour. Codes are never stored in plain text.

---

### 4.16 Change email (new-email OTP) — ✅ email/password accounts only

Three actions, all **authenticated** (Bearer token). Same 5-digit code, 10-minute
expiry, 60 s resend cooldown and 5-codes-per-hour limit as §4.15. The code is
emailed to the **new** address. The app should block Google/Apple users and
re-authenticate the user with their current password (Firebase) before calling.

**1. `auth.email_change.request`** (and **`auth.email_change.resend`**, identical)
```json
{ "action": "auth.email_change.request", "new_email": "new@example.com" }
```
```json
{ "action": "auth.email_change.request", "sent": true,
  "otp_length": 5, "expires_in": 600, "resend_after": 60 }
```
Resend invalidates the previous code. Unlike forgot-password, ineligible requests
get a reason, so the app can show it.

**2. `auth.email_change.confirm`**
```json
{ "action": "auth.email_change.confirm", "new_email": "new@example.com", "otp": "48213" }
```
```json
{ "action": "auth.email_change.confirm", "updated": true, "email": "new@example.com" }
```
Updates Firebase (email set and marked verified, password unchanged) and our
database. The code only works for the address it was sent to.

| status | meaning |
|---|---|
| 400 | invalid `new_email`; same as the current email; already in use by another account; Google/Apple-only account (`email can only be changed for accounts that sign in with email and password`); `invalid or expired code` |
| 401 | missing/invalid access token |
| 429 | resend cooldown (60 s), more than 5 codes per hour, or 5 wrong guesses. Honour `Retry-After`. After the 5th wrong guess the code is dead: request a new one. |
| 502 | the sign-in service or the code email failed; nothing was changed, retry |
| 503 | the server has no email delivery configured |

After a successful change Firebase may sign the user out of other sessions when
their ID token next refreshes: be ready to re-authenticate and refresh the
Firebase token. The backend session (our access token) is not revoked.

---

### 4.17 `chat.feedback` — ✅ thumbs up / down on a reply

Authenticated. Send the `turn_id` from the `chat` response of the reply being
rated. The server stores the question, the answer and the user's name itself.

```json
{ "action": "chat.feedback", "turn_id": "<turn_id from chat>", "rating": "down",
  "reason_code": "incomplete", "reason": "It did not mention diet." }
```
```json
{ "action": "chat.feedback", "saved": true, "turn_id": "<turn_id>", "rating": "down",
  "reason_code": "incomplete", "reason": "It did not mention diet." }
```

- `rating`: `"up"`, `"down"`, or `"none"` to remove an earlier rating.
- `reason_code` and `reason` are both optional, for both ratings; send either or both.
  - up: `accurate`, `helpful`, `easy_to_understand`, `other`
  - down: `inaccurate`, `not_helpful`, `incomplete`, `unsafe`, `hard_to_understand`, `other`
  - `reason` is free text, at most 1000 characters.
- One rating per reply: sending again replaces it (including its reason).
- `400` invalid input; `404` the reply does not exist or is not this user's.

---

### 4.18 Sleep (`sleep.settings`, `sleep.sync`, `sleep.habits`, `sleep.summary`) — ✅

Authenticated. These are the endpoints of the Sleep Intelligence spec, as actions
on `POST /`. **A day is dated by the morning the user woke up.**

**Settings** (send only what changes; send nothing to read):
```json
{ "action": "sleep.settings", "sleep_goal_mins": 480, "wake_alarm_time": "06:30" }
```
Goal 240-720 minutes (default 480). Alarm `HH:MM` 24-hour, or `null`.

**Sync** (up to 90 days per call; resending a day updates only the fields sent):
```json
{ "action": "sleep.sync", "days": [{
  "date": "2026-12-05", "time_asleep_mins": 386, "time_in_bed_mins": 413,
  "latency_mins": 7, "nap_mins": 20,
  "stages": { "deep_mins": 70, "rem_mins": 85, "light_mins": 231, "awake_mins": 27 },
  "bed_time": "2026-12-04T23:10:00", "wake_time": "2026-12-05T06:03:00",
  "habits": { "evening_walk": true, "afternoon_nap": false } }] }
```
`nap_mins` is naps taken during that calendar day. Send `latency_mins: null` when
the device does not track it (0 is stored as null). `habits` here takes only the
auto-detected `evening_walk` and `afternoon_nap`; send them dated the day they
happened. `sleep_score` (0-100) is optional; without it the score is derived
from duration. Also updates the dashboard's sleep data.

**Preferred: send the raw sessions** and let the backend calculate. Same action,
`sessions` instead of `days` (up to 300 per call):
```json
{ "action": "sleep.sync", "sessions": [{
  "start": "2026-12-04T23:10:00+05:30", "end": "2026-12-05T06:03:00+05:30",
  "source": "health_connect",
  "stages": [
    { "stage": "awake_in_bed", "start": "2026-12-04T23:10:00+05:30", "end": "2026-12-04T23:17:00+05:30" },
    { "stage": "light", "start": "2026-12-04T23:17:00+05:30", "end": "2026-12-05T06:03:00+05:30" }
  ] }] }
```
Pass each record as the device gives it; do not total anything. A UTC offset is
required. Stages: `light`, `deep`, `rem`, `sleeping`, `awake`, `awake_in_bed`,
`out_of_bed`, `unknown` (Health Connect); `in_bed`, `asleep_unspecified`,
`asleep_core`, `asleep_deep`, `asleep_rem`, `awake` (HealthKit). For HealthKit,
group the samples of one night into one session. The backend derives time asleep,
time in bed, stages, latency, bed/wake time, naps (a session starting 10:00-18:00
and under 3 hours) and the `afternoon_nap` habit. Always send every session of a
day you sync. Resending a session with the same `start` replaces it.
`evening_walk` is detected from the workouts sent with `health.sync` (4.19).

**Journal** (`true`/`false`; `null` clears; a manual answer overrides detection):
```json
{ "action": "sleep.habits", "date": "2026-12-04",
  "habits": { "late_dinner": true, "caffeine_after_2pm": false } }
```
Keys: `late_dinner`, `caffeine_after_2pm`, `screen_time_before_bed`,
`hydration_before_bed`, `evening_walk`, `afternoon_nap`. `date` is the day the
habit happened.

**Screen data:**
```json
{ "action": "sleep.summary", "date": "2026-12-05" }
```
```json
{ "action": "sleep.summary", "date": "2026-12-05", "has_data": true,
  "sleep_score": 88.7, "time_asleep_mins": 386, "time_in_bed_mins": 413,
  "sleep_efficiency": 0.935, "latency_mins": 7, "bed_time": "...", "wake_time": "...",
  "stages": { "deep": { "mins": 70, "percent": 17 }, "rem": {}, "light": {}, "awake": {} },
  "sleep_goal_mins": 480, "sleep_bank_mins": -189, "tonight_sleep_debt_mins": 47,
  "strain_score": 12.4, "strain_bonus_mins": 15, "today_nap_mins": 20,
  "sleep_needed_mins": 522, "avg_sleep_efficiency": 0.9,
  "wake_alarm_time": "06:30", "time_in_bed_needed_mins": 580,
  "target_bedtime": "20:50", "wind_down_time": "20:05",
  "bank_nights": [{ "date": "2026-12-05", "weight": 1.0, "diff_mins": -94,
                    "time_asleep_mins": 386, "nap_mins": 0 }],
  "habits_today": { "late_dinner": true },
  "habits_last_night": { "caffeine_after_2pm": true },
  "what_affected_sleep": [{ "habit_key": "late_dinner", "label": "Late dinner",
    "status": "unlocked", "impact_percent": -11, "yes_count": 12, "no_count": 18,
    "days_remaining": 0, "significant": true }] }
```
Values the device did not provide are `null` (never 0): show `--`. `stages` is
`null` if none were synced. `target_bedtime`/`wind_down_time` are `null` until an
alarm is set. A habit is `locked` until 5 yes and 5 no days that each have a
following night. `impact_percent` is the difference in average sleep score
(points) between yes and no days, over 90 days.

---

### 4.19 Raw device data (`health.sync`) — ✅

Authenticated. Send Health Connect / HealthKit records as they are; the backend
totals them and calculates strain and recovery. Up to 5000 samples and 300
workouts per call.
```json
{ "action": "health.sync",
  "samples": [
    { "metric": "steps", "start": "2026-12-04T09:00:00+05:30", "end": "2026-12-04T09:10:00+05:30",
      "value": 640, "source": "watch" },
    { "metric": "hrv", "start": "2026-12-05T03:00:00+05:30", "value": 52, "source": "watch" } ],
  "workouts": [
    { "activity_type": "walking", "start": "2026-12-04T18:00:00+05:30",
      "end": "2026-12-04T18:30:00+05:30", "calories": 120, "distance_m": 2100 } ] }
```
```json
{ "action": "health.sync", "stored_samples": 2, "stored_workouts": 1 }
```
- `metric`: `steps` (count for the interval), `heart_rate`, `resting_heart_rate`
  (bpm), `hrv` (ms). `start` needs a UTC offset. `source` identifies the device
  or app that recorded it.
- Resending a record with the same `start` replaces it. **Send all of a day's
  records for a source**, not only the new total.
- Daily values: steps are summed per source and the largest source is used;
  HRV and resting heart rate are averaged. `heart_rate` is stored but not yet
  used in any score. Resting heart rate is not estimated from it.
- A workout over 15 minutes starting 5-9 PM logs the `evening_walk` habit.
- Then call `dashboard` for the scores.
- **Stop sending** `strain`, `recovery`, `sleep`, `sleep_hours`, `steps`, `rhr`,
  `hrv` and `activities` through `sync` once this is used: a synced score
  overrides the backend's calculation, and activities would count twice.

---

## 5. Rendering `payload.blocks`

Each block is `{ block_id, type, text, data }`. Render by `type`; fall back
to `text` for any type you don't handle yet, so a new block type never
breaks the UI. `block_id` is unique within one response, not globally — the
same id (e.g. `personal_1`) means something different depending on which
route produced it.

| type | contains | render as |
|---|---|---|
| `text` | `text` | paragraph |
| `faq_answer` | `text`, `data.faq_id`, `data.version` | paragraph |
| `hazard_badge` | `data.verdict` | **coloured badge — the headline** |
| `ingredient_table` | `data.rows[]` | table (see below) |
| `metric_card` | `data.metrics[]`, `data.trends` | cards / chart |
| `evidence_list` | `data.sources[]` | citation list |
| `product_unidentified` | `data.reason`, `data.action` | retry prompt |
| `job_pending` | `data.job_ids`, `data.poll_action` | "working on it" note |
| `safety_notice` | `text`, `data.kind` | prominent notice — see below |
| `action_prompt` | `data.flags[]` | call-to-action / highlighted list |
| `pros_cons` | `data.pros[]`, `data.cons[]` | Pros/Cons card (see below) |

### `product_unidentified` retry prompt — check this reads `data.reason` (added 2026-12-07)

If this app renders a fixed "retry prompt" component here instead of falling
back to the block's `text`, make sure its copy/buttons are keyed by
**`data.reason`**, not just shown once for every "product not found" case —
`data.reason` now has 4 distinct values, each wanting a different message and
a different next step (full detail, including exact copy, in §4.2):

| `data.reason` | what happened | `data.action` |
|---|---|---|
| `unreadable` | no barcode, and (label-photo call) OCR found nothing usable | `retake_photo` |
| `non_retail_symbol` | the code read isn't a retail barcode (QR/logistics symbol) | `photograph_ingredient_panel` |
| `unlisted_product` | a barcode **was** read, just not in any database | `photograph_ingredient_panel` |
| `barcode_not_found` | **(new)** no barcode decoded from the photo at all | `photograph_ingredient_panel` |

If this screen currently shows the same "Couldn't read that clearly, hold
the phone steady..." copy for all four, that's the `unreadable` text being
shown for everything — `barcode_not_found` specifically should read "The
barcode is not found in the database. Please upload a photo of the
ingredient label and I'll analyse it directly." instead (§4.2 has the other
three's recommended copy too).

### `explain_1` — the "why" block (added 2026-11-18)

A scan response's `payload.blocks[]` may contain one extra block, always
first in the array (before `product_1`, `verdict_1`, etc.):

```jsonc
{
  "block_id": "explain_1",
  "type": "text",
  "text": "No personal flags were raised for you in these findings. Two ingredients are flagged at a moderate hazard level and are listed as restricted in the EU: Sodium Benzoate and Phenoxyethanol. For both, the findings note that they are permitted only below a concentration limit, and the label does not state the concentration. ...",
  "data": {}
}
```

Read `text` and render it as the lead paragraph, above the `hazard_badge`.
There is nothing else to parse out of it — it is one plain-language
paragraph (max ~1200 characters), already written for a non-expert reader,
narrating the same hazards `ingredient_table`/`hazard_badge` already carry
as data. It never introduces a verdict, hazard level, or ingredient that
isn't already in the structured blocks — treat it as explanatory copy, not
a new source of truth.

**It is not always present — code defensively, same as any other optional
block:**
- Absent when the rules engine found no hazard-flagged ingredient at all
  (nothing to explain).
- Absent if no model provider answered in time (rate limits, timeouts,
  provider downtime) — a scan never blocks or fails because of this, it
  just ships without the paragraph that turn.
- **Until 2026-11-18 it was also absent whenever the scan needed background
  chemical research** (i.e. whenever `pending_jobs` was non-empty on the
  first response) — that was a bug, not an availability signal, and is now
  fixed. If you built any UI logic keyed on "no `explain_1` this turn", drop
  it; the only two reasons left are the two bullets above.

Separately, `ingredient_table` rows (§5, `rows[]`) may each carry one more
optional field from the same pass:

```jsonc
{
  "name": "Sodium Benzoate",
  // ...all the fields already documented above, plus:
  "explanation": "Flagged at a moderate hazard level and listed as restricted in the EU. The findings state that it is permitted only below a concentration limit, and that the label does not state the concentration."
}
```

`explanation` is per-ingredient plain-language colour, matched to the row by
name — present only on the handful of rows the model chose to comment on
(not every row, and never on an unresolved/unrecognised row), absent (field
missing entirely, not an empty string) everywhere else. Show it as
secondary/expandable text under the row if you show it at all; `hazard_level`
and `personal_flags` on the same row remain the fields that drive colour and
sort order.

### `pros_cons_1` — a Pros/Cons section (added 2026-11-19)

A new block, from the same explanation pass, placed right after `explain_1`
(so the order at the front of `payload.blocks[]` is: `explain_1`,
`pros_cons_1`, then the rest):

```jsonc
{
  "block_id": "pros_cons_1",
  "type": "pros_cons",
  "text": null,
  "data": {
    "pros": [
      "Aqua has a low hazard level.",
      "Glycerin has no hazard level."
    ],
    "cons": [
      "Sodium Benzoate has a moderate hazard level and is restricted in the EU.",
      "Sodium Benzoate's concentration limit is not stated on the label.",
      "Limonene is an allergen."
    ]
  }
}
```

Render it as its own "Pros / Cons" card or two-column section, right under
the summary paragraph. Both `pros` and `cons` are flat arrays of short
headline strings (not sentences to parse further) — render each as one
bullet, in the order given. Up to 5 items per list; either list can be
empty (e.g. an entirely clean panel has no `cons`, or a panel with nothing
but hazard-flagged ingredients has no `pros`) — treat a missing/empty array
as "nothing to show there," not an error.

Same availability rule as `explain_1`, and they always appear or are absent
together: no hazard-flagged ingredient at all → no block; model didn't
answer in time that turn → no block. When there is no identified product
(a label-only scan with no barcode match), the bullets are about the
ingredients only — never a guess at the product's name, brand or category.

### Verdicts — exactly four values, a fixed enum from the rules engine

| `data.verdict` | suggested colour |
|---|---|
| `"Generally suitable"` | green |
| `"Use with caution"` | amber |
| `"Not recommended for you"` | red |
| `"Insufficient data"` | grey |

These come from the deterministic rules engine, never the model — safe to
`switch` on. `"Insufficient data"` means too little of the panel could be
assessed, not "safe" — render it grey/neutral, never green.

### `ingredient_table` data

`data` on this block now carries four things: the full panel (`rows`), two
filtered views for a tabbed scan screen (`chemicals`, `additives`), and the
counts for each (`totals`). All four are derived from the same analysis in one
pass server-side — nothing here needs a second request or client-side
classification.

```jsonc
{
  "rows": [ /* every ingredient read from the panel, resolved or not */ ],
  "chemicals": [ /* resolved ingredients with a real hazard/regulatory signal */ ],
  "additives": [ /* resolved ingredients with an E-number or additive function */ ],
  "totals": { "ingredients": 12, "chemicals": 1, "additives": 2 },
  "kb_version": "v1"
}
```

A substance can appear in both `chemicals` and `additives` — e.g. a
preservative that is both E-numbered and hazard-flagged shows in both lists
rather than being forced into one. It never appears in neither if it is
hazard-flagged or E-numbered; a plain ingredient with no hazard signal and no
additive function (e.g. "Water", "Wheat Flour") appears only in `rows`.

⚠️ **(2026-12-09) If the Ingredients tab ever shows fewer rows than
`totals.ingredients`, that screen is reading `chemicals`/`additives` instead
of `rows`.** `chemicals` and `additives` are deliberately small, filtered
subsets — a product where most ingredients genuinely are additives (true for
some snack panels) can make them look like "the list," but they are never
the source for an "all ingredients" screen. The Ingredients tab must always
render every entry in `rows` (its length is `totals.ingredients`); the
Chemicals and Additives tabs are separate, smaller views built from the
*same* response, not a replacement for it.

#### `rows[]` — the full panel

```jsonc
{
  "position": 10,
  "name": "hydrolysed groundnut protein",
  "raw": "hydrolysed groundnut protein",
  "amount": null,                     // "20%" / "60mg" when the label states one, else null
  "recognised": false,
  "resolution": "unresolved",
  "confidence": 0.0,
  "review_status": "draft",
  "review_label": "unverified / pending review",
  "hazard_level": "unknown",          // none | low | moderate | high | unknown
  "iarc_group": null,
  "endocrine": false,
  "allergen": false,
  "banned_in": [],
  "restricted_in": [],
  "caveat": null,
  "rules_fired": [],
  "plain_reason": "not recognised in our ingredient database yet", // (2026-12-16) see below
  "is_chemical": false,                // (2026-12-09) true for exactly the items also in chemicals[]
  "is_additive": false,                // (2026-12-09) true for exactly the items also in additives[]
  "personal_flags": ["contains groundnut, which is the same allergen as your declared peanuts"]
}
```

**`plain_reason` (added 2026-12-16) — show this, don't build your own caption
from `restricted_in`/`iarc_group`/raw GHS codes.** Real bug this closes: a
row's caption read literally **"restricted in INTL"** — `INTL` is an
internal fallback code (no specific country was on file for that
restriction), not a country, and a raw IARC group number or GHS H-code
(e.g. `"H317"`) is equally meaningless to someone with no chemistry
background. `plain_reason` is the same deterministic translation already
used for `chemicals[]`/`additives[]`'s `reason` field (below) — e.g.
`"restricted in some countries"`, `"restricted in the EU and India"`,
`"may irritate skin"`, `"known to cause cancer in humans"` vs. `"possibly
causes cancer in humans"` (the IARC group distinction is kept, just put in
plain words — never flattened to one generic phrase, since that would lose
a real safety-relevant difference). The raw fields (`restricted_in`,
`iarc_group`, etc.) are unchanged and still there if you want to build
custom copy — just don't print any of them verbatim to the user.

**`is_chemical`/`is_additive` (added 2026-12-09)** answer your "chemical or
additive" question directly on each row — no need to cross-reference
`chemicals[]`/`additives[]` by `position`/`chemical_id` to tag or filter a
row in the Ingredients tab. They're computed with the exact same rule that
builds those two lists, so filtering `rows` by these flags always produces
the identical set `chemicals[]`/`additives[]` already give you — use
whichever is more convenient for a given screen; they will never disagree.
A row can have both `true` (same substance is both), both `false` (a plain
ingredient like "Water"), or unresolved (always both `false` — nothing is
classified until it's identified).

**`personal_flags` is the most important field on the screen** — user-specific
and safety-critical. Sort flagged rows to the top and make them unmissable.

**`review_status`/`review_label`** (added since `API.md` was written): a
newly-discovered ingredient starts as `"draft"` and shows
`review_label: "unverified / pending review"` until it's published — either
by an admin, or automatically, depending on a database-only admin setting
(`review_status_control_of_product`, not reachable or settable from the app).
Show `review_label` when present — a "not yet reviewed" chip next to the row
— rather than treating a draft ingredient's `hazard_level: "unknown"` as
identical to a fully-assessed, genuinely-hazard-free one.

Distinguish `hazard_level: "unknown"` (nobody has assessed it, or it's still
in draft) from `"none"` (assessed, nothing found). Never render `"unknown"`
as safe.

#### `chemicals[]` / `additives[]` — the two filtered tabs

Same item shape in both lists:

```jsonc
{
  "chemical_id": "tbhq",
  "name": "TBHQ",
  "e_number": null,                   // "E322" etc. when the dossier has one
  "amount": null,                     // declared quantity, same as rows[].amount
  "functions": ["preservative"],      // dossier function tags, e.g. ["preservative"], ["sweetener"]
  "hazard_level": "high",             // none | low | moderate | high | unknown
  "allergen": false,
  "endocrine": false,
  "banned_in": [],
  "restricted_in": [],
  "review_status": "published",
  "personal_flags": [],               // reasons tied to this ingredient's position, if any
  "position": 4,                      // 1-based, matches rows[].position
  "status": "avoid",                  // avoid | caution | good | unverified
  "reason": "Preservative"            // short, deterministic, plain language — safe to show as-is (see plain_reason above for the same guarantee on rows[])
}
```

`status` is derived deterministically from `hazard_level` and any
`personal_flags` tied to that ingredient: `avoid` (high hazard or a
critical/high personal flag), `caution` (moderate/low hazard, an allergen, or
a moderate/low personal flag), `unverified` (hazard_level is `unknown` —
nobody has assessed it yet, never render this as safe), otherwise `good`.

An item lands in `chemicals` when it carries a real hazard/regulatory signal
(`hazard_level` of low/moderate/high, an endocrine flag, a GHS code, or a
banned/restricted jurisdiction) and in `additives` when it has an `e_number`
or a dossier function such as `preservative`, `colour`, `emulsifier`,
`sweetener`, `acidity regulator`, `antioxidant`, `thickener` — regardless of
whether it also appears in `chemicals`.

### `safety_notice` blocks

Fixed, reviewed copy — never model-generated. `data.kind` is one of
`self_harm`, `emergency_symptom`, `disordered_eating` (the other
`SafetyFlagKind` values can block a turn without necessarily producing this
specific block). Render prominently; these already contain crisis-line
numbers for India plus a general international pointer — don't append your
own boilerplate on top.

---

## 6. Two flows to implement

### Onboarding

```
1. Firebase login -> auth.firebase_exchange -> store access/refresh tokens
2. POST { action: "consent", op: "grant", scopes: [...] }   <- before any data
3. POST { action: "sync", profile: {...}, medical: {...} }  <- include age_band, not just date_of_birth
4. POST { action: "chat", message: "..." }                  <- keep session_id
```

### Scan

```
1. capture 1-3 frames of the pack (barcode side + ingredients panel)
2. multipart POST: action=scan, scan_type=product, file (repeated)
3. render explain_1 -> pros_cons_1 (both if present) -> hazard_badge -> personal_flags -> ingredient_table (watch review_label)
4. if pending_jobs, show the job_pending note; poll job_status, don't hammer it
```

### Document upload + follow-up question (new)

```
1. multipart POST: action=upload, file=<photo of a report>
2. show response.response immediately (or attachments[0].response)
3. later, in the same session:
   POST { action: "chat", message: "...", attachments: [{attachment_id, mime_type}] }
   -> the document's OCR text is used as context automatically
```

---

## 7. Things that will bite you

| | |
|---|---|
| **Don't send base64.** | Rejected with a 400. Use multipart — repeat the `file` field for multiple images. |
| **Don't discard `session_id`.** | Every turn without it is a cold start with no memory. |
| **Don't render `message` instead of `payload.blocks`.** | You lose the verdict badge, the ingredient table, `personal_flags`, and `review_label`. |
| **Don't treat `"Insufficient data"` or `hazard_level: "unknown"` as safe.** | Both mean unassessed, not clean. |
| **Don't send `date_of_birth` and expect age personalisation.** | Send `age_band` too — nothing derives it for you. |
| **Don't invent metric names.** | Only the 12 names in §4.4 are ever read back by the assistant; anything else is stored but invisible. |
| **Don't send blood pressure as metrics.** | Use `sync.medical.systolic`/`diastolic`. |
| **Don't build a "trusted restaurant safety report" UI yet.** | `scan_type: "restaurant"` has no real data sources wired up (§4.2). |
| **Don't attach a product photo to `chat` expecting a scan.** | That routing was removed — call `scan` explicitly. |
| **Don't poll `job_status` in a tight loop.** | Rate limit is 30/min; chemical research takes 10–60s in the background. |
| **Don't sign JWTs in the app, or send a `user_id` field to select whose data to read.** | Identity comes only from the bearer token. |
| **Set a 60s+ client timeout for `scan`.** | 20–30s is normal for product scans. |
| **Don't key any logic on whether `explain_1`/`pros_cons_1` is present.** | Both are optional copy (§5), not an availability/status signal — absent just means no hazard to explain, or the model didn't answer in time that turn. They appear or are absent together. |
| **Log `request_id`.** | It's how anything gets diagnosed server-side. |

---

## 8. Quick reference

```
POST /   Authorization: Bearer <jwt>   (except auth.firebase_exchange / auth.refresh)

action                      purpose                              content-type   status
---------------------------  -----------------------------------  -------------  ------
auth.firebase_exchange      mint backend session from Firebase    json           ✅
auth.refresh                 rotate tokens                        json           ✅
auth.logout / logout_all     revoke session(s)                    json           ✅
chat                        conversational turn                  json           ✅
scan (scan_type=product)     analyse product images                multipart      ✅
scan (scan_type=restaurant)  analyse a restaurant/place             multipart      ⛔ stub
upload                      store a file; get OCR text + reply    multipart      ✅
sync                        push health data                      json           ✅ (see §4.4 gaps)
biological_age_calculator    biological age, DB-sourced by default  multipart/json ⚠️ see §4.5
biological_age.inputs        the stored 12 weekly inputs, read-only  json           ✅ see §4.5
lifestyle.sync               smoking/alcohol/nutrition              json           ✅ see §4.5.1
consent                     grant/revoke/list scopes               json           ✅
context                     what the assistant currently knows     json           ✅
history                     recent turns in a session              json           ✅
memory                      list/remember/forget durable facts     json           ✅
job_status / job_enqueue     background job state                  json           ✅
admin.cache / admin.faq / admin.jobs   admin-only                  json           🔒
```

Limits: 30 req/min, 500/day per user; 8 MB/file, 5 files/request, 2 MB JSON
body; attachments expire after 30 days.
