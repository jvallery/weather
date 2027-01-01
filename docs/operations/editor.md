# Weather editor

The private editor (#44) lets Jason correct video descriptions and events, tag, favorite and
keep private notes at `https://weather.vallery.net/editor`, and read raw Tempest receipts.
Design: the editor rules in [architecture.md](../architecture.md#design-rules) and
the operator section of the [API contract](../contracts/api-contract.md#private-editor-implemented-44).
Code: `app/weather/editorial/` (API, CAS writes, projection, receipts) and
`web/app/routes/editor.tsx`.

## Request path and trust

```text
browser ──> public tunnel ──> externally managed edge
   Editor routes (priority 200):
      /editor*            → web:80 (client-only shell)
      /api/v1/operator*   → api-operator:8001
    Both rules run:
      identity-header stripping → security headers → editor forward-auth → rate limit
```

The live routes and middleware are maintained outside this repository. The public-safe
`web/e2e/ingress-contract.yaml` describes the fixture simulation, not deployed edge resources.

- Authentik application `weather-editor` (`forward_single`, Jason-only binding,
  MFA, 24 h) issues the session. The app sets no cookies and has no login of its own.
- The api pod runs two listeners: the public one on 8000 (role `weather_api`, read-only) and
  the operator one on 8001 (role `weather_editor`). NetworkPolicy `api-ingress` admits 8001
  only from the designated ingress proxy pods: not the web pods, monitoring or anything else.
  Service `api-operator` exposes 8001 alone; Service `api` never does.
- The public listener has no operator routes: `/api/v1/operator/*` there is a 404, and it
  never reads `X-authentik-*`.
- Every operator request needs exactly one `X-authentik-username` and
  `X-authentik-meta-app: weather-editor`, checked against `weather.editorial_operator` on
  each request (no cache): 401 without an identity, 403 when not allowlisted.
- Mutations (PATCH, POST) also need `Origin: https://weather.vallery.net` exactly, no
  cross-site `Sec-Fetch-Site`, and a JSON body of at most 64 KiB (403, 415, 413).
- Every operator response is `Cache-Control: no-store, private`. The web serves `/editor` as a
  static shell; all private data is fetched by the browser and kept only in memory, and
  mutations are never retried automatically.

## Writes

`PATCH /api/v1/operator/subjects/{video or event id}` with
`{"expected_revision": n, "reason": "...", "changes": {...}}`. For description writes, event corrections and
rebases, include `expected_evidence` alongside `expected_revision`. Copy the displayed
`description.current` object (both hashes, including nulls) or `event.current.revision`
(number). The event revision is checked again under the event lock. A missing or changed
binding returns 409 `rebase_required`. Reload the subject, compare the refreshed evidence
with the draft, then save or explicitly rebase if the human revision is stale. The editor
keeps the draft and never retries a write automatically. Clearing a description and editing
private notes need no binding.

One transaction, as `weather_editor`:

1. CAS on `weather.editorial_subject` (the head). A second PATCH with the same
   `expected_revision` waits on the row, then gets 409 `revision_conflict` before writing
   anything.
2. Event changes call #41's `override` (label, visibility; withdrawal reason `operator`).
3. An immutable `editorial_revision` (the whole state: human description and its binding,
   public/private tags, favorite, note, event revision) and an immutable `editorial_audit`
   row (actor, time, reason, old/new revision, validated input, media SHA-256, evidence hash,
   event evidence IDs and revision). Both reject UPDATE and DELETE; a revert is a new edit.
4. One `editorial.changed` outbox row (payload `public` says whether public content changed),
   and, when the description, its binding or the public tags changed, the search projection:
   the new public text replaces the old documents, so the old text stops matching at commit.
   A favorite, note or private-tag edit moves nothing public: not the public revision
   (`Timelapse.editorial.revision`), not search, not the handler.

`POST /api/v1/operator/events` writes a manual event through #41's `write_manual`, with the
same revision, audit and outbox rows (action `manual_event`). Its interval must have ended at
least 600 s ago (the public embargo). The page sends a `request_id` that it keeps until the
event is stored or the form is cleared: a request sent again after a lost answer finds the stored event and writes nothing. Event tags are private only. A trigger lets only
`weather_editor` append an `operator` event revision, so the worker can never forge one.

### Human descriptions and evidence

A human description is bound to the video's web-rendition SHA-256 and the current analysis
evidence hash. It is public only while both still match (`weather.video_editorial_state`, the
one definition the API, search and AI share):

- An AI rerun on unchanged evidence keeps it active; the AI path re-projects through the same
  function and keeps the human text in search.
- New web bytes or changed measured evidence withdraw it from the API and search (the
  validated AI text, if any, becomes effective) but keep the revision. The editor shows the
  bound and current evidence; new description text or an event change then needs
  `"rebase": true` (409 `rebase_required` otherwise), audited as action `rebase`. Clearing
  (`null`) never needs one.
- `"description": null` clears the override; only eligible validated AI text remains.

Events follow #41: a rule rerun withdraws a stale operator override with `override_stale`;
`rebase` re-applies the last operator decision (or the requested change) to the current
evidence. While an override lacks evidence, the last decision stays in history and the
editor refuses corrections and rebases. A rule-only withdrawal for invalid evidence can still
be made private or withdrawn explicitly. Once it returns, review the latest revision before rebasing.

### Poster selection (#78)

The poster picker lists twelve evenly spaced frames of the video (plus the current choice) and
previews each one in the browser from the public web rendition. Saving sends only
`changes.poster = {frame}`. The frame is an output-frame index of the published renditions, at
60 fps. It goes through the same CAS, audit and outbox as any edit, and it moves the public
revision. A poster choice can be changed but never cleared.

The editor never writes media: the operator listener has only the read-only media key. The
camera's pipeline publishes the choice after its videos and keograms, one video per loop
(`weather/pipeline/poster.py`):
1. It streams the published **web** rendition (about 30–150 MB) into its `/tmp`.
2. It decodes exactly that frame and writes the same six poster roles finalize writes: JPEG and
   WebP at 1920, 960 and 480 px, never upscaled. Pillow writes no EXIF or GPS.
3. It publishes them as revision N+1 of the video, carrying every other role. The posters are
   content-addressed and keep the video's own embargo.
4. In the commit transaction it records `editorial_poster_applied` (frame, video revision,
   poster SHA-256) and queues `editorial.changed` to re-project search.

A choice is live while some applied row for its frame carries the SHA-256 of the video's current
`poster` asset. The editor shows that as "is live", or as "is being published" while it is
pending. A pipeline re-render (or any other new video revision) replaces the poster, so the
choice becomes pending again and is re-published: no rerun overwrites a human poster. Re-running
analysis is not triggered, because the web rendition bytes are unchanged.

The only source is the published web rendition, by design. Deriving a poster from the private
originals is a separate, deferred follow-up behind its own flag. It is not implemented, and no
switch here enables it.

Checks:
- `weather_pipeline_human_posters_total{camera}` counts publications.
- `weather_pipeline_failures_total{stage="poster"}` counts failures. A failed choice waits five
  minutes from failure. The next loop prefers untried films, then the oldest due retry.
- `weather_pipeline_poster_withdrawn_total{camera}` and `poster_withdrawn` record a publication
  refusal. The editor may still show this choice as pending. Choose a different frame. The
  pipeline skips the refused frame for that web rendition even across unrelated edits.
  A changed rendition is eligible again. Restarting the pipeline clears both kinds of retry
  state, so it may try once again. Publication checks still enforce withdrawal.
- `poster_published` log events.
- A choice pending for more than a few loops means the pipeline cannot read the web rendition
  or publish. Check its logs for `Pipeline poster failed (<camera>, <type>)`.

## Raw receipts

`GET /api/v1/operator/telemetry/receipts?start=&end=&family=&limit=&cursor=` returns at most
100 receipts over at most 24 h (400 `range_too_large` beyond), ordered by `(received_at, id)`,
with base64 bytes re-hashed against the stored SHA-256 before serving. Cursors are signed with
`CURSOR_HMAC_KEY`, bound to the filters and to the first page's `inserted_at` snapshot (database
clock − 120 s), so late spool drains never shift an export. The bytes carry device and hub
serials: never paste a response into an issue, log or chat.

## Checks

The security-header middleware runs before forward-auth so that the sign-in redirect
also carries HSTS, `X-Content-Type-Options: nosniff` and
`Referrer-Policy: strict-origin-when-cross-origin`. Keep identity stripping first.
Rate limiting stays after authentication: its existing budget applies to requests
that pass authentication, not sign-in redirects. Moving it earlier would change that
budget and introduce rate-limit responses before the authentication check.

Check these three headers on the 302 responses below, without following the redirect.
Framing remains the web application's path-specific policy: ordinary pages refuse
framing, while `/embed/weather` permits the configured parent. Do not add a global
framing policy to the shared header middleware.

```sh
# Unauthenticated and forged requests end at Authentik (302), never at the API.
for p in /editor /api/v1/operator/subjects/x /api/v1/operator/telemetry/receipts; do
  headers='%header{strict-transport-security} %header{x-content-type-options} %header{referrer-policy}'
  curl -s -o /dev/null -w "$p %{http_code} $headers\n" "https://weather.vallery.net$p"
  curl -s -o /dev/null -w "$p forged %{http_code} $headers\n" -H 'X-authentik-username: synthetic-operator' \
    -H 'X-authentik-meta-app: weather-editor' "https://weather.vallery.net$p"
done
# The operator port is unreachable from a web pod (expect a timeout).
kubectl --context vallery -n weather exec deploy/web -- node -e \
  "fetch('http://api-operator:8001/api/v1/operator/session',{signal:AbortSignal.timeout(3000)}).then(r=>console.log(r.status),e=>console.log('blocked',e.name))"
```

Have the live edge configuration checked externally for the middleware order above.
The browser fixture excludes the generic `auth-header-strip` and `editor-forward-auth`
steps; it does not prove identity stripping, sign-in redirects or live access control.
The unauthenticated and forged-request checks above must pass against the live edge.

```sql
-- As weather_editor: recent edits (no text is printed).
SELECT subject_id, action, actor, recorded_at, old_revision, new_revision
FROM weather.editorial_audit ORDER BY recorded_at DESC LIMIT 10;
```

## Operations

- **Allowlist.** One row, `jason` via `weather-editor`, seeded by `0013_editorial`. Change it
  only with a new migration; Authentik's own binding (kept outside this repository) stays the first gate.
- **Editor credentials.** The operator listener reads `weather-pg-editor` at
  `/var/run/weather-db-editor`. Without them every operator route answers 503 and the public
  API is unaffected.
- **Outbox.** The scheduler routes `editorial.changed` (job kind `editorial.changed`) and
  re-projects the video's search documents, converging a race with an AI publication.
- **Sidecars** carry no description text (automated or human), so an edit never needs a
  sidecar revision.

## Failure signals

| Signal | Meaning / action |
|---|---|
| `weather_operator_denied_total{reason}` rising | `identity`: a request reached the listener without Authentik headers (have the externally maintained edge authentication chain checked); `allowlist`: a signed-in non-operator; `origin`/`content_type`/`body`: a refused cross-origin or malformed write |
| `weather_operator_requests_total{status="503"}` | Editor database role or credentials unavailable; check `weather-pg-editor` (metadata only) and `weather-pg` |
| 409 `rebase_required` in the editor | Missing or outdated comparison, or stale human revision. Reload with the draft, compare, then save or rebase |
| `weather_outbox_quarantined_total` with `editorial.changed` | A scheduler without the route ran; deploy the current scheduler |
