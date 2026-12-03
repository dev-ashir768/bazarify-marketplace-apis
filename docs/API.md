# Bazarify API guide

For the website (`bazarify.app`) and portal (`portal.bazarify.app`) teams. The complete reference
(every endpoint, field and enum) is [`openapi.json`](openapi.json): open it in Swagger Editor or
Postman, or run the API locally and visit `http://localhost:8000/docs`.

| | |
|---|---|
| Base URL | `https://api.bazarify.app/api/v1` |
| Format | JSON (UTF-8). Money is a decimal string (`"1499.00"`), currency PKR. Times are ISO 8601 UTC. |
| Versioning | `/api/v1` only grows (new fields/endpoints). Breaking changes would ship as `/api/v2`. |
| CORS | Allowed origins: `https://bazarify.app`, `https://www.bazarify.app`, `https://portal.bazarify.app`. |

## 1. Conventions

**Errors** always look like this, for every endpoint and status (including 404/405/500):

```json
{ "error": { "code": "conflict", "message": "Email already registered", "request_id": "7de68eda..." } }
```

Validation errors add `fields`, so forms can show each message under its input:

```json
{ "error": { "code": "validation_error", "message": "Some fields are invalid", "request_id": "...",
             "fields": [ { "field": "customer.phone", "location": "body", "message": "..." } ] } }
```

| HTTP | `code` | Meaning / what the client should do |
|---|---|---|
| 400 | `bad_request` | Invalid request the schema couldn't catch; show `message`. |
| 401 | `unauthorized` | Not logged in / token expired: refresh the token (section 2), else log in. |
| 403 | `forbidden` | Logged in but not allowed. |
| 404 | `not_found` | Missing, or deliberately hidden (e.g. wrong tracking token). |
| 405 | `method_not_allowed` | Wrong HTTP method (a frontend bug). |
| 409 | `conflict` / `quote_changed` | Duplicate or stale data. Checkout: see section 6. |
| 422 | `validation_error` | Show `fields[].message` next to `fields[].field` (dotted path; `null` = whole body, e.g. invalid JSON). |
| 429 | `rate_limited` | Too many requests; wait `Retry-After` seconds. |
| 500 | `internal_error` | Our bug. Show a generic message; the details are in the server logs. |

Every response has an **`X-Request-ID`** header (also `error.request_id`). Show it on error screens
("Ref: ...") so a reported problem can be found in the logs. You may send your own `X-Request-ID`
(8-64 chars of letters, digits, `.`, `_`, `-`) to follow one request end to end.

**Pagination**: `?limit=&offset=`; responses contain `items`, `total`, `limit`, `offset`.

**Anonymous visitors**: generate one random id per browser (e.g. `crypto.randomUUID()`), keep it in
`localStorage`, and send it on every request as `X-Session-Id`. It powers recently viewed,
recommendations, analytics and guest tracking. It identifies a browser, not a person.

## 2. Accounts and sessions

```
POST /auth/register   {email, password, full_name}           -> user
POST /auth/login      {email, password}                      -> {access_token, refresh_token}
POST /auth/refresh    {refresh_token}                        -> NEW {access_token, refresh_token}
POST /auth/logout     {refresh_token}                        -> 204 (this device)
POST /auth/logout-all                     (Bearer)           -> 204 (every device)
GET  /users/profile | PATCH /users/profile {full_name}       (Bearer)
POST /users/password  {current_password, new_password}       (Bearer) -> new tokens; other devices signed out
POST /auth/forgot-password {email}                           -> 202 (always, known email or not)
POST /auth/reset-password  {token, new_password}             -> 204; every device signed out
```

- Forgot password emails a link to `{FRONTEND_URL}/reset-password?token=...`. The website page
  reads `token` from the URL and posts it with the new password. Links last **30 minutes**, work
  once, and requesting a new one cancels older links. 401 = expired/used link: ask to request again.

- Send `Authorization: Bearer <access_token>`. Access tokens last **15 minutes**.
- On a 401, call `/auth/refresh` **once**, then retry the request. **Every refresh returns a new
  refresh token; replace the stored one.** Reusing an old refresh token is treated as theft and ends
  the whole session, so make sure only one refresh runs at a time per tab (two tabs refreshing
  together are tolerated).
- Refresh tokens last 30 days. Store them where scripts from other sites can't read them.
- Login limits: 10 attempts per email and 30 per IP every 15 minutes.

## 3. Catalog and search

```
GET /products/search?q=&category=&brand=&store=&attr=size:M&min_price=&max_price=&in_stock=&sort=
GET /products/suggest?q=                  autocomplete (products, brands, categories)
GET /products/{id or slug}                 detail: variants, offers ("sold by"), images, rating
GET /products/{id}/offers  GET /brands  GET /categories  GET /stores  GET /stores/{slug}
```

- `sort`: `relevance` (default; ranked when there's no `q`), `price_asc`, `price_desc`, `newest`,
  `rating`, `popularity`.
- Typos are tolerated (`gadgte` finds `gadget`); SKUs/barcodes match exactly.
- `facets` contains brands, categories, price range, in-stock count and attributes, with counts
  that stay correct for multi-select filters. Show `did_you_mean` when present.
- Each search returns a `search_id`: send it with clicks (section 5) so search quality is measurable.
- `degraded: true` means search ran in fallback mode (no facets/typo tolerance); still render results.

**Images**: `image.urls` maps size names to URLs (`thumbnail` 150, `small` 300, `medium` 500,
`large` 800, `detail` 1200, `zoom` 1600). Use them in `srcset`, set `width`/`height` from the image to
avoid layout shift, use `object-fit: contain`, and lazy-load. Only sizes the source supports are
listed (images are never upscaled). A URL may first redirect to the original while the optimized
copy is being prepared, which is fine for `<img>`.

## 4. Reviews and wishlist

```
GET  /products/{id}/reviews?sort=helpful|newest|rating_high|rating_low&rating=&with_images=
GET  /products/{id}/rating                  average, count, star distribution
POST /products/{id}/reviews {rating, title, body}          (Bearer) -> status approved | pending
PATCH|DELETE /reviews/{id}  PUT|DELETE /reviews/{id}/vote {helpful}  POST /reviews/{id}/report {reason}
POST /reviews/{id}/images  (multipart "file")               (Bearer, max 5 per review)
GET /users/wishlist  PUT|DELETE /users/wishlist/{product_id}   (Bearer)
```

A review with links or phone numbers comes back `pending` (moderation). Tell the customer it will
appear after review.

## 5. Tracking and recommendations

```
POST /events {events: [{event_type, product_id, source, context}]}   (X-Session-Id or Bearer; batch <= 50)
GET  /recommendations            personalized ("cold_start" for new visitors)
GET  /recommendations/trending|popular?category=   GET /recommendations/similar/{id}
GET  /products/{id}/related      GET /recommendations/recently-viewed
```

- Client events: `view` (product page), `click` (in a list), `add_to_cart`, `remove_from_cart`.
  Purchases, wishlist and reviews are recorded by the server.
- `source`: `search` | `category` | `recommendation` | `home` | `direct` | `other`.
- `context`: for search clicks `{"search_id": "...", "position": 3}`; for recommendation clicks
  `{"rec_kind": "<kind from the response>"}`.
- Batch events and send them every few seconds, and on page hide (`navigator.sendBeacon`).

## 6. Checkout (cash on delivery)

```
POST /checkout/quote   {items: [{variant_id, quantity}]}
POST /checkout/orders  {items, customer, expected_total}   header Idempotency-Key   (guest or Bearer)
GET  /orders/track?number=&token=   |   GET /orders/track?number=&phone=
GET  /users/orders   GET /users/orders/{number}             (Bearer)
```

1. **Cart page**: call `quote`. It returns one group per vendor, each with its **own delivery fee**,
   plus `grand_total` and `problems` (`unavailable`, `insufficient_stock`, `not_orderable`). Show the
   per-vendor split: each vendor ships separately.
2. **Checkout page**: create one `Idempotency-Key` (a UUID) when the page opens and reuse it for
   every submit and retry of that checkout. A double click or network retry then returns the same order.
3. **Place**: send the `grand_total` the customer saw as `expected_total`.
   - `201`: success. Show `number`. **Guests**: store `tracking_token` (shown once) and build the
     tracking link `/orders/track?number=...&token=...`. Logged-in customers see `/users/orders`.
   - `409 quote_changed`: prices or stock changed. The body contains a fresh `quote`; show it and let
     the customer confirm again (a new `expected_total`, same Idempotency-Key is fine).
4. **Customer fields**: `name`, `phone` (any format, e.g. `0300-1234567`; normalized to
   `+923001234567`), `address_line`, `city`, optional `email`, `area`, `postal_code`, `notes`.
5. Limits: 10 orders per hour per IP, 5 per phone.

**Order status** (`status`): `placed` -> `processing` -> `shipped` / `partially_shipped` ->
`delivered` / `partially_delivered`; also `cancelled`, `action_required` (our team is resolving a
vendor problem; show "processing"). Each vendor part has its own `state` and `tracking_number`.

## 7. Admin (portal)

### Login, permissions and menus

```
GET /admin/me      (Bearer) -> {id, email, roles, is_super_admin, permissions[], menus[tree]}
```

- Call `/admin/me` right after login. **403 = not a portal user** (a customer): show "no access".
- Draw the sidebar from `menus`: each item is `{key, title, icon, path, children[]}`, sorted, any
  depth. Items the user may not use are already removed. A group has `path: null`.
- Use `permissions` to show/hide buttons (e.g. show "Cancel order" only with `orders:manage`).
  The API checks again on every request, so hiding is only for the UI.

### Roles

- **super_admin**: everything, always. Built in; can't be edited or deleted. Only a super admin
  can give or remove it, and the last active one can't be removed. Create the first one with
  `python -m app.cli create-super-admin you@example.com`.
- Other roles (admin, pm, ...) are created by the super admin:
  `POST /admin/roles {name, permission_codes}`, `PATCH /admin/roles/{id} {name?, permission_codes?}`,
  `DELETE /admin/roles/{id}`; list with `GET /admin/roles`, `GET /admin/permissions`.
- Assign: `PATCH /admin/users/{id} {roles: [...]}` (needs `roles:manage`; activate/deactivate needs
  `users:manage`).
- No escalation: anyone can only grant permissions they have and assign roles within their own
  access. 403 with a message explains which part was refused.

### Menu editor (`menus:manage`)

```
GET    /admin/menus                    full tree, inactive items included
POST   /admin/menus                    {key, title, icon?, path?, permission_code?, parent_id?, sort_order?, is_active?}
PATCH  /admin/menus/{id}               any of the above (parent_id: null = top level)
PUT    /admin/menus/order              [{id, parent_id, sort_order}, ...]  (drag-and-drop save)
DELETE /admin/menus/{id}               removes the item and everything under it
```

A menu is visible when it's active and the user has its `permission_code` (none = all portal
users). Give a role a permission and its menus appear automatically.

### Areas

All admin endpoints are under `/admin/*` and need a user with the right permission (see
`GET /admin/permissions`). Every change is written to the audit log. Main areas: providers & sync,
products/brands/categories/stores, match review, images, reviews moderation, orders, ranking rules,
analytics, users & roles, audit log, backups, system health and retention. See the tags in
`openapi.json`.
