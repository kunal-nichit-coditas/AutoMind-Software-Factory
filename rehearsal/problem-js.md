# Problem: only signed-in users may change notes

The notes store (`src/notes.js`) lets anyone add and remove notes. Company apps sign users in through the company SSO provider, which
issues OAuth access tokens shaped like JWTs (three base64url parts separated by dots; the payload is JSON).

Add a small `src/auth.js` with `requireAuth(token)`:

1. It checks only the token's shape and claims, with no network call and no signature check (a real server does that).
2. It accepts a string of three non-empty base64url parts whose payload decodes to JSON with a string `email`
   ending in `@example.com` and a numeric `exp` (seconds since the epoch) in the future.
3. It returns the payload on success and throws an `Error` with a clear message otherwise (not a string, wrong number of
   parts, payload not JSON, wrong email domain, expired).
4. Use it in the store: `createStore()` methods `add` and `remove` take a `token` as their first argument and call
   `requireAuth(token)` before doing anything. `list` and `search` stay public. Update the existing tests: `test/notes.test.js` is expected to change.

Do not add a login form, a password check or any new dependency: sign-in itself is handled by the company SSO provider, not by this app.
New behaviour needs tests (build test tokens with `Buffer.from(JSON.stringify(...)).toString('base64url')`).
