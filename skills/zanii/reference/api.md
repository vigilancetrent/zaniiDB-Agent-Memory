# Zanii: HTTP API reference

Base URL `https://ledger.zanii.agency`. JSON in/out. Auth via `Authorization: Bearer <token>`.
Prefer the SDKs for anything that builds/verifies proofs; use raw HTTP for account/webhook/dashboard UIs.

## Auth model
- `zk_live_…` (ingest key) → writing receipts.
- `zk_admin_…` (admin key) → managing your org: keys, usage, webhooks.
- No key → all reads, proofs, public pages, stats on `ledger.zanii.agency` (read policy `public`, the default).
- Self-hosted read policies (`ZANII_READ_POLICY`): `restricted` needs a `zk_live_` key for content reads
  (proofs, export, revocations, agents) but leaves `/v1/sth` and `/v1/consistency` open for witnesses;
  `private` needs a key for every read. Web pages answer 404 under both. Pass `apiKey` / `api_key` to
  the SDK read helpers. On restricted/private deployments account admin reads need the account admin key.

## Accounts (self-serve)
- `POST /v1/account/signup` `{name}` → `{org_id, admin_key}` (**admin_key shown once**).
- `POST /v1/account/keys` (admin) `{label, scopes?:["write"]}` → `{api_key}` (**shown once**).
- `GET /v1/account/keys` (admin) → `{keys:[{id,label,scopes,created_at,last_used_at,revoked}]}`.
- `DELETE /v1/account/keys/{id}` (admin) → `{revoked:true}`.
- `GET /v1/account/usage?since=YYYY-MM-DD` (admin) → `{since,total,by_day:[{day,count}]}`.
- `GET /v1/account/me` (admin) → `{org_id,name,plan,active_keys,usage_30d}`.

## Webhooks (admin) — receipt.recorded / receipt.rejected
- `POST /v1/account/webhooks` `{url(https),events?}` → `{id,secret}` (**shown once**). Only public https URLs.
- `GET /v1/account/webhooks` · `DELETE /v1/account/webhooks/{id}`.
- Each delivery has `X-Zanii-Event` and `X-Zanii-Signature: sha256=<HMAC-SHA256(secret, raw_body)>`. **Verify it.**
- Body: `{event, ts, data:{hash,index,agent_id,action,target,ts}}`.

## Writing (ingest key)
- `POST /v1/receipts` `{receipts:[Receipt]}` (max 100) → `{results:[{status:accepted|duplicate|rejected,hash,index,error?}], sth}`.
- `POST /v1/interactions` `{receipt}` (A2A **2-party** co-signed) → `{status,hash,index,sth}`.
- `POST /v1/swarm` `{receipt}` (**N-party** M-of-N co-signed, SPEC §14) → `{status,hash,index,sth}`.
  Verifies **authority per signer** (sig + owner-rooted delegation + target-in-scope + `prev` == chain
  head + not revoked), then `threshold`, then **distinct owners** (default on — one owner's N agents
  cannot fake an M-of-N). Build with `@zanii/swarm` `buildSwarmReceipt`.
- `POST /v1/revocations` `{revocation}` → `{status:accepted|duplicate,cert_hash,index,sth}`; `422` if the record is
  not signed by the cert's issuer. SDK: `submitRevocation` / `submit_revocation` (checks the signature first);
  CLI: `zanii revoke ... --submit`.
- `POST /v1/anchor` (**admin** key) → forces an on-chain anchor of the current STH.

## Reading & proofs (public)
- `GET /v1/sth` → `{v,log_id,size,root,ts,sig}` (signed tree head).
- `GET /v1/proof/{hash}` → `{receipt,hash,index,proof:[…],sth}` (verify offline).
- `GET /v1/consistency?first={size}` → `{first,first_root,second,second_root,proof}` (append-only proof).
- `GET /v1/head/{did}` → `{head}` · `GET /v1/recent?limit=20&offset=0&agent=<did>` (newest first, max 500; `agent` optional, echoed back as `filter`: no `filter` key means the server ignored it, so treat the page as unfiltered; `org` is not a filter) · `GET /v1/agents`.
- `GET /v1/reputation/{did}` → `{receipts,a2a_interactions,distinct_counterparties,first_ts,last_ts,revoked,fully_anchored,…}`.
- `GET /v1/subjects/{tag}?limit=10000` → `{subject_tag,count,receipts:[{receipt,hash,index}],first_ts,last_ts,truncated?,sth}`.
  The **per-subject slice**: every receipt stamped with that `subject_tag`. **Public** — the log is
  public, so the *unguessable, platform-scoped tag* is the privacy boundary, and clients **verify every
  returned receipt offline** (`@zanii/subject` `fetchSubjectHistory` does this: signature + delegation +
  tag match; a receipt bearing a different tag is flagged, never silently shown).
  The index is **tag-agnostic** — it also serves `@zanii/custody` item tags and `@zanii/health`
  *per-episode* tags (see patterns.md: episode tags are deliberately **unlinkable**).
- `GET /v1/export/{did}` → the agent's full **audit bundle**, unchanged version 1 (verify with `verifyAuditBundle`).
  **Paged (additive):** `GET /v1/export/{did}?limit=1..1000&offset=0&size=<tree size>` → a
  `zanii-audit-bundle-page`: `{v,bundle_type,log_id,agent_id,sth,page:{offset,limit,total,next_offset},receipts,revocations,anchors}`,
  every page pinned to tree size `size` (default: current), so later writes never appear. A page alone
  fails `verifyAuditBundle` by design. `400` for a bad `limit`/`offset`/`size`. Use
  `fetchAndVerifyBundlePaged` / `fetch_and_verify_bundle_paged`; older servers ignore the parameters
  and return the full bundle, which the SDK verifies as one page.
- `GET /v1/revocations` → `{revocations:[{cert_hash,index,ts}]}` (SDK `listRevocations` / `checkRevocation`).
- `GET /v1/anchors` · `GET /v1/stats` (`{receipts,agents,anchors,last_anchor_ts,last_receipt_ts}`) · `GET /v1/stream` (SSE live feed).

## Public pages / embeds (no key)
`/verify/{hash}` (proof page + QR), `/agent/{did}` (shareable profile), `/badge/{did}.svg`,
`/qr/{hash}.svg`, `/dashboard` (live console).

## Post-quantum co-signatures (when the log enables them)
A log runs with a policy: off, `accept` (optional, a wrong one is rejected) or `require`.
- `POST /v1/pq/bindings` `{binding, transition}`: publish an agent's or owner's PQ key binding. `transition` is the hash of its recorded `pq.transition` receipt. `GET /v1/pq/bindings/{did}` reads it.
- `POST /v1/receipts` also takes `pq: {"<receipt hash>": "mldsa65:..."}`. `GET /v1/pq/cosignatures/{hash}` reads one back.
- `POST /v1/interactions` and `POST /v1/swarm` take `pq: {"<signer did>": "mldsa65:..."}`, one per signer. Read with `GET /v1/pq/cosignatures/{hash}?signer=<did>`.
- `POST /v1/pq/certs` `{cert, sig_pq}`: the issuer's co-signature on a delegation certificate, published once. `GET /v1/pq/certs/{cert hash}`.
- `POST /v1/revocations` takes `pq: {"<issuer did>": "mldsa65:..."}`.
- `GET /v1/sth/pq`: the tree head with the log's ML-DSA signature, when the log has a PQ key. 404 otherwise.
- `POST /v1/account/pq-policy` (admin key) `{policy}`: an organisation can tighten the policy for its own keys.
Use the SDK helpers instead of building these by hand: `enablePq`, `pqCosigner`, `pqBodyCosigner`, `publishCertCosignature`.

## Data shapes
- **Receipt**: `{v,agent_id,delegation:[Cert],action,target,payload_hash,ts,prev,sig}` — `payload_hash` is a **salted** hash (`sha256(nonce‖payload)`, nonce off-log); the payload never leaves your systems. Optional provenance fields when set: `runtime_hash`, `model_id`, `manifest_hash` (covered by the signature).
- **Cert**: `{v,issuer,subject,scopes,exp,sig}`.
- Identities `did:key` (Ed25519); hashes `sha256:…` over RFC 8785 (JCS) canonical JSON.

## Errors
`{error}` with `400` (validation), `401` (bad/missing key), `403` (scope), `404`, `422` (verification failed), `429` (rate limit), `503` (feature off).
`POST /v1/receipts` answers per receipt (`accepted|duplicate|rejected`); a batch where every receipt is
rejected can come back as `422` with the same `results` body. The SDKs surface non-success answers as
`ZaniiHttpError` (`code: HTTP_ERROR`, `status`, `serverCode` / `server_code` when the body carries an
UPPER_SNAKE code) and refuse success-looking bodies that do not answer the request (`INVALID_RESPONSE`).

## Version 2 routes (when the log runs `ZANII_V2=1`)
`POST /v2/bridge` (admin), `POST /v2/identities`, `GET /v2/identities/{did}`, `POST /v2/delegations`, `GET /v2/delegations/{id}`, `POST /v2/revocations`, `POST /v2/receipts {receipts, seal}`, `POST /v2/seals`, `POST /v2/interactions`, `POST /v2/swarm`, `POST /v2/gaps`, `GET /v2/head/{did}`, `GET /v2/checkpoint`, `GET /v2/proof/{id}`, `GET /v2/consistency`, `GET /v2/bridge`, `GET /v2/export/{did}`, `GET /v2/verify/{id}`. Details: `docs/API.md` section 7b; migration: `docs/MIGRATION-V1-TO-V2.md`.
