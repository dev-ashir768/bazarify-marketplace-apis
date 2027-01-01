# Bazarify API: Endpoint Reference

Generated from `docs/openapi.json` (186 operations, 158 paths) on 2026-12-30. For request and response fields open `openapi.json` in Swagger Editor or Postman, or run the API
locally and visit `http://localhost:8003/docs`. Client-facing guide with examples: [API.md](API.md). Related: [ARCHITECTURE.md](ARCHITECTURE.md), [CODING_RULES.md](CODING_RULES.md), [TECH_STACK.md](TECH_STACK.md).
Re-generate this list whenever `openapi.json` changes (`make openapi`).

## Conventions

| | |
|---|---|
| Base URL | `https://api.bazarify.app/api/v1` (local `http://localhost:8003/api/v1`). Paths below omit the prefix |
| Format | JSON (UTF-8). Money is a decimal string (`"1499.00"`), currency PKR. Times are ISO 8601 UTC |
| Auth | `Authorization: Bearer <access_token>` where the table says `Bearer`. Access token 15 min, refresh token 30 days (rotating) |
| Anonymous visitors | Send `X-Session-Id` (client-generated UUID) for recently viewed, recommendations, tracking |
| Pagination | `?limit=&offset=`; response has `items`, `total`, `limit`, `offset` |
| Request id | Every response has `X-Request-ID`; you may send your own (8 to 64 chars of letters, digits, `.`, `_`, `-`) |
| Versioning | `/api/v1` only grows. A breaking change would ship as `/api/v2` |
| CORS | `https://bazarify.app`, `https://www.bazarify.app`, `https://portal.bazarify.app` |

### Errors (every endpoint, every status)

```json
{ "error": { "code": "conflict", "message": "Email already registered", "request_id": "7de68eda..." } }
```

| HTTP | `code` | Meaning |
|---|---|---|
| 400 | `bad_request` | Invalid request the schema could not catch |
| 401 | `unauthorized` | Not logged in or token expired: refresh, else log in |
| 403 | `forbidden` | Logged in but not allowed |
| 404 | `not_found` | Missing or deliberately hidden |
| 405 | `method_not_allowed` | Wrong HTTP method |
| 409 | `conflict` / `quote_changed` | Duplicate or stale data (checkout quote changed) |
| 422 | `validation_error` | `fields[]` of `{field, location, message}` |
| 429 | `rate_limited` | Wait `Retry-After` seconds |
| 500 | `internal_error` | Server bug; quote the request id |

### Rate limits (examples)
Reviews 10/h, reports 20/h, votes 120/h, review image uploads 30/h per user. Limits are Redis-backed (slowapi). A 429 carries `Retry-After`.

## Endpoints

The `Auth` column shows `Bearer` for endpoints that declare a security scheme; admin routes additionally need the permission of their area (for example `catalog:manage`, `orders:read`).

### admin / admin: access & audit

| Method | Path | What it does | Auth |
|---|---|---|---|
| GET | `/admin/audit-logs` | List Audit Logs | Bearer |
| GET | `/admin/permissions` | List Permissions | Bearer |
| GET | `/admin/roles` | List Roles | Bearer |
| POST | `/admin/roles` | Create Role | Bearer |
| DELETE | `/admin/roles/{role_id}` | Delete Role | Bearer |
| PATCH | `/admin/roles/{role_id}` | Update Role | Bearer |
| PUT | `/admin/roles/{role_id}/permissions` | Set Role Permissions | Bearer |
| GET | `/admin/users` | List Users | Bearer |
| POST | `/admin/users` | Invite Staff | Bearer |
| PATCH | `/admin/users/{user_id}` | Update User | Bearer |
| POST | `/admin/users/{user_id}/invite` | Resend Invite | Bearer |

### admin / admin: analytics

| Method | Path | What it does | Auth |
|---|---|---|---|
| GET | `/admin/analytics` | Overview | Bearer |
| GET | `/admin/analytics/engagement` | Engagement | Bearer |
| GET | `/admin/analytics/executive` | Executive | Bearer |
| GET | `/admin/analytics/images` | Images | Bearer |
| GET | `/admin/analytics/orders` | Orders | Bearer |
| GET | `/admin/analytics/products` | Products | Bearer |
| GET | `/admin/analytics/products/{product_id}` | Product | Bearer |
| GET | `/admin/analytics/ranking` | Ranking | Bearer |
| GET | `/admin/analytics/recommendations` | Recommendations | Bearer |
| GET | `/admin/analytics/search` | Search | Bearer |
| GET | `/admin/analytics/sync` | Sync | Bearer |

### admin / admin: backups

| Method | Path | What it does | Auth |
|---|---|---|---|
| GET | `/admin/backups` | List Backups | Bearer |
| POST | `/admin/backups` | Backup Now | Bearer |
| POST | `/admin/backups/download-link` | Create Download Link | Bearer |
| GET | `/admin/backups/settings` | Get Backup Settings | Bearer |
| PUT | `/admin/backups/settings` | Put Backup Settings | Bearer |
| DELETE | `/admin/backups/{kind}/{stamp}` | Delete Backup | Bearer |

### admin / admin: banners

| Method | Path | What it does | Auth |
|---|---|---|---|
| GET | `/admin/banners` | List Banners | Bearer |
| POST | `/admin/banners` | Create Banner | Bearer |
| GET | `/admin/banners/size-rules` | Banner Size Rules | Bearer |
| DELETE | `/admin/banners/{banner_id}` | Delete Banner | Bearer |
| PATCH | `/admin/banners/{banner_id}` | Update Banner | Bearer |
| PUT | `/admin/banners/{banner_id}/image` | Replace Banner Image | Bearer |

### admin / admin: catalog

| Method | Path | What it does | Auth |
|---|---|---|---|
| POST | `/admin/categories` | Create Category | Bearer |
| DELETE | `/admin/categories/{category_id}` | Delete Category | Bearer |
| PATCH | `/admin/categories/{category_id}` | Rename Category | Bearer |
| GET | `/admin/match-candidates` | List Match Candidates | Bearer |
| POST | `/admin/match-candidates/{candidate_id}/approve` | Approve Match | Bearer |
| POST | `/admin/match-candidates/{candidate_id}/reject` | Reject Match | Bearer |
| GET | `/admin/offers/{offer_id}/history` | Offer History | Bearer |
| GET | `/admin/product-mappings` | List Mappings | Bearer |
| GET | `/admin/products` | List Products | Bearer |
| POST | `/admin/products/bulk-category` | Bulk Category | Bearer |
| GET | `/admin/products/{product_id}` | Get Product | Bearer |
| PATCH | `/admin/products/{product_id}` | Update Product | Bearer |

### admin / admin: customers

| Method | Path | What it does | Auth |
|---|---|---|---|
| GET | `/admin/customers` | List Customers | Bearer |
| GET | `/admin/customers/{customer_id}` | Get Customer | Bearer |
| PATCH | `/admin/customers/{customer_id}` | Update Customer | Bearer |
| POST | `/admin/customers/{customer_id}/sign-out` | Sign Out Everywhere | Bearer |

### admin / admin: images

| Method | Path | What it does | Auth |
|---|---|---|---|
| GET | `/admin/images` | List Images | Bearer |
| POST | `/admin/images/cache/cleanup` | Cache Cleanup | Bearer |
| GET | `/admin/images/cache/stats` | Cache Stats | Bearer |
| GET | `/admin/images/problems` | Image Problems | Bearer |
| POST | `/admin/images/reprocess` | Reprocess Images | Bearer |
| GET | `/admin/images/settings` | Get Image Settings | Bearer |
| PUT | `/admin/images/settings` | Put Image Settings | Bearer |
| GET | `/admin/images/{image_id}` | Get Image | Bearer |
| PATCH | `/admin/images/{image_id}` | Update Image | Bearer |
| POST | `/admin/images/{image_id}/reprocess` | Reprocess Image | Bearer |
| PUT | `/admin/products/{product_id}/images/order` | Reorder Images | Bearer |

### admin / admin: menus

| Method | Path | What it does | Auth |
|---|---|---|---|
| GET | `/admin/me` | Portal Me | Bearer |
| GET | `/admin/menus` | List Menus | Bearer |
| POST | `/admin/menus` | Create Menu | Bearer |
| PUT | `/admin/menus/order` | Reorder Menus | Bearer |
| DELETE | `/admin/menus/{menu_id}` | Delete Menu | Bearer |
| PATCH | `/admin/menus/{menu_id}` | Update Menu | Bearer |

### admin / admin: orders

| Method | Path | What it does | Auth |
|---|---|---|---|
| GET | `/admin/customers/history` | Get Customer History | Bearer |
| GET | `/admin/orders` | List Orders | Bearer |
| GET | `/admin/orders/{order_id}` | Get Order | Bearer |
| GET | `/admin/vendor-orders/{vendor_order_id}/api-logs` | Vendor Order Api Logs | Bearer |
| POST | `/admin/vendor-orders/{vendor_order_id}/cancel` | Cancel Vendor Order | Bearer |
| POST | `/admin/vendor-orders/{vendor_order_id}/retry` | Retry Vendor Order | Bearer |
| POST | `/admin/vendor-orders/{vendor_order_id}/state` | Set Vendor Order State | Bearer |
| GET | `/admin/vendors/performance` | Get Vendor Performance | Bearer |

### admin / admin: promotions

| Method | Path | What it does | Auth |
|---|---|---|---|
| GET | `/admin/promotions` | List Promotions | Bearer |
| POST | `/admin/promotions` | Create Promotion | Bearer |
| POST | `/admin/promotions/preview` | Preview Promotion | Bearer |
| DELETE | `/admin/promotions/{promo_id}` | Delete Promotion | Bearer |
| PATCH | `/admin/promotions/{promo_id}` | Update Promotion | Bearer |

### admin / admin: providers

| Method | Path | What it does | Auth |
|---|---|---|---|
| GET | `/admin/adapters` | List Adapters | Bearer |
| GET | `/admin/providers` | List Providers | Bearer |
| POST | `/admin/providers` | Create Provider | Bearer |
| GET | `/admin/providers/{provider_id}` | Get Provider | Bearer |
| PATCH | `/admin/providers/{provider_id}` | Update Provider | Bearer |
| PUT | `/admin/providers/{provider_id}/credentials` | Set Credentials | Bearer |
| POST | `/admin/providers/{provider_id}/sync` | Trigger Sync | Bearer |
| GET | `/admin/sync-jobs` | List Sync Jobs | Bearer |
| GET | `/admin/sync-jobs/{job_id}` | Get Sync Job | Bearer |
| GET | `/admin/sync-logs` | List Sync Logs | Bearer |

### admin / admin: ranking & recommendations

| Method | Path | What it does | Auth |
|---|---|---|---|
| GET | `/admin/products/{product_id}/ranking` | Explain Ranking | Bearer |
| GET | `/admin/ranking-rules` | List Rules | Bearer |
| POST | `/admin/ranking-rules` | Create Rule | Bearer |
| PATCH | `/admin/ranking-rules/{rule_id}` | Update Rule | Bearer |
| GET | `/admin/ranking/ml` | Ml Status | Bearer |
| PUT | `/admin/ranking/ml` | Ml Configure | Bearer |
| POST | `/admin/ranking/ml/train` | Ml Train | Bearer |
| POST | `/admin/ranking/recompute` | Recompute | Bearer |
| GET | `/admin/rankings` | List Rankings | Bearer |
| GET | `/admin/recommendations` | Recommendation Status | Bearer |
| PUT | `/admin/recommendations/for-you` | Update For You | Bearer |
| POST | `/admin/recommendations/for-you/preview` | Preview For You | Bearer |
| POST | `/admin/recommendations/recompute` | Recompute Recommendations | Bearer |

### admin / admin: reviews

| Method | Path | What it does | Auth |
|---|---|---|---|
| GET | `/admin/review-reports` | List Reports | Bearer |
| POST | `/admin/review-reports/{report_id}/resolve` | Resolve Report | Bearer |
| GET | `/admin/reviews` | List Reviews | Bearer |
| POST | `/admin/reviews/import` | Import Reviews | Bearer |
| GET | `/admin/reviews/{review_id}/logs` | Moderation Logs | Bearer |
| POST | `/admin/reviews/{review_id}/moderate` | Moderate | Bearer |

### admin / admin: search

| Method | Path | What it does | Auth |
|---|---|---|---|
| POST | `/admin/search/clear-read-only` | Clear Search Read Only | Bearer |
| POST | `/admin/search/prune-indices` | Prune Search Indices | Bearer |
| POST | `/admin/search/reindex` | Reindex | Bearer |
| GET | `/admin/search/status` | Search Status | Bearer |

### admin / admin: store order

| Method | Path | What it does | Auth |
|---|---|---|---|
| GET | `/admin/store-order` | Get Store Order | Bearer |
| PUT | `/admin/store-order` | Put Store Order | Bearer |

### admin / admin: stores

| Method | Path | What it does | Auth |
|---|---|---|---|
| GET | `/admin/stores` | List Stores | Bearer |
| PATCH | `/admin/stores/{store_id}` | Update Store | Bearer |

### admin / admin: system

| Method | Path | What it does | Auth |
|---|---|---|---|
| GET | `/admin/system/health` | System Health | Bearer |
| GET | `/admin/system/retention` | Retention Status | Bearer |

### admin / admin: vendor sources

| Method | Path | What it does | Auth |
|---|---|---|---|
| GET | `/admin/sources` | List Sources | Bearer |
| PATCH | `/admin/sources/{source_id}` | Update Source | Bearer |
| POST | `/admin/sources/{source_id}/refresh` | Refresh | Bearer |
| GET | `/admin/sources/{source_id}/vendors` | List Vendors | Bearer |
| GET | `/admin/sources/{source_id}/vendors/{vendor_id}` | Get Vendor | Bearer |
| POST | `/admin/sources/{source_id}/vendors/{vendor_id}/import` | Import Vendor | Bearer |
| PUT | `/admin/sources/{source_id}/vendors/{vendor_id}/stores` | Set Stores | Bearer |
| POST | `/admin/sources/{source_id}/vendors/{vendor_id}/sync` | Sync Vendor | Bearer |

### public / auth

| Method | Path | What it does | Auth |
|---|---|---|---|
| POST | `/auth/forgot-password` | Forgot Password | - |
| POST | `/auth/google` | Google Login | - |
| POST | `/auth/login` | Login | - |
| POST | `/auth/logout` | Logout | - |
| POST | `/auth/logout-all` | Logout All | Bearer |
| POST | `/auth/refresh` | Refresh | - |
| POST | `/auth/register` | Register | - |
| POST | `/auth/reset-password` | Reset Password | - |

### public / backups

| Method | Path | What it does | Auth |
|---|---|---|---|
| GET | `/backups/download` | Download Backup | - |

### public / banners

| Method | Path | What it does | Auth |
|---|---|---|---|
| GET | `/banners` | Storefront Banners | - |
| GET | `/banners/images/{banner_id}` | Banner Image | - |

### public / catalog

| Method | Path | What it does | Auth |
|---|---|---|---|
| GET | `/categories` | List Categories | - |
| GET | `/products` | List Products | - |
| GET | `/products/{id_or_slug}` | Get Product | - |
| GET | `/products/{id_or_slug}/offers` | Get Product Offers | - |

### public / checkout & orders

| Method | Path | What it does | Auth |
|---|---|---|---|
| GET | `/checkout/cities` | Checkout Cities | - |
| POST | `/checkout/orders` | Place Order | Bearer |
| POST | `/checkout/quote` | Quote | - |
| GET | `/orders/track` | Track Order | - |
| GET | `/users/orders` | My Orders | Bearer |
| GET | `/users/orders/{number}` | My Order | Bearer |

### public / health

| Method | Path | What it does | Auth |
|---|---|---|---|
| GET | `/health` | Health | - |
| GET | `/ready` | Ready | - |

### public / media

| Method | Path | What it does | Auth |
|---|---|---|---|
| GET | `/media/{image_id}/metadata` | Image Metadata | - |
| GET | `/media/{image_id}/{variant}` | Serve Image | - |

### public / promotions

| Method | Path | What it does | Auth |
|---|---|---|---|
| GET | `/promotions/home` | Home Shelves | - |

### public / recommendations

| Method | Path | What it does | Auth |
|---|---|---|---|
| GET | `/products/{product_id}/related` | Related | - |
| GET | `/recommendations` | For You | Bearer |
| GET | `/recommendations/popular` | Popular | - |
| GET | `/recommendations/similar/{product_id}` | Similar | - |
| GET | `/recommendations/trending` | Trending | - |

### public / reviews

| Method | Path | What it does | Auth |
|---|---|---|---|
| GET | `/products/{product_id}/rating` | Rating Summary | - |
| GET | `/products/{product_id}/reviews` | List Reviews | - |
| POST | `/products/{product_id}/reviews` | Create Review | Bearer |
| GET | `/products/{product_id}/reviews/mine` | My Review | Bearer |
| GET | `/reviews/images/{image_id}` | Serve Review Image | - |
| DELETE | `/reviews/{review_id}` | Delete Review | Bearer |
| PATCH | `/reviews/{review_id}` | Update Review | Bearer |
| POST | `/reviews/{review_id}/images` | Upload Review Image | Bearer |
| DELETE | `/reviews/{review_id}/images/{image_id}` | Delete Review Image | Bearer |
| POST | `/reviews/{review_id}/report` | Report Review | Bearer |
| DELETE | `/reviews/{review_id}/vote` | Remove Vote | Bearer |
| PUT | `/reviews/{review_id}/vote` | Vote | Bearer |

### public / search

| Method | Path | What it does | Auth |
|---|---|---|---|
| GET | `/products/search` | Search Products | Bearer |
| GET | `/products/suggest` | Suggest Products | - |

### public / stores

| Method | Path | What it does | Auth |
|---|---|---|---|
| GET | `/stores` | List Stores | - |
| GET | `/stores/{slug}` | Get Store | - |

### public / tracking

| Method | Path | What it does | Auth |
|---|---|---|---|
| POST | `/events` | Track Events | Bearer |
| GET | `/recommendations/recently-viewed` | Recently Viewed | Bearer |
| GET | `/users/wishlist` | Get Wishlist | Bearer |
| DELETE | `/users/wishlist/{product_id}` | Remove From Wishlist | Bearer |
| PUT | `/users/wishlist/{product_id}` | Add To Wishlist | Bearer |

### public / users

| Method | Path | What it does | Auth |
|---|---|---|---|
| GET | `/users/addresses` | List Addresses | Bearer |
| POST | `/users/addresses` | Add Address | Bearer |
| DELETE | `/users/addresses/{address_id}` | Delete Address | Bearer |
| PATCH | `/users/addresses/{address_id}` | Update Address | Bearer |
| POST | `/users/password` | Change Password | Bearer |
| GET | `/users/profile` | Get Profile | Bearer |
| PATCH | `/users/profile` | Update Profile | Bearer |
