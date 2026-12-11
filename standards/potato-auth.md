---
id: potato-auth
title: Login with Coditas (Potato)
applies_when_files: ["package.json", "*.py", "*.ts", "*.tsx", "*.js", "*.jsx", "*.go", "*.java"]
applies_when_text: ["login", "signin", "sign-in", "auth", "oauth", "session", "passport", "jwt"]
violation_deps: ["passport-local", "@clerk/", "@auth0/", "auth0*", "@supabase/auth*", "keycloak-js"]
violation_text: ["bcrypt.compare(", "passport.use(new LocalStrategy"]
required_text: ["potato.coditas.org"]
---
# Login with Coditas (Potato)

Every Coditas application signs users in through **Potato**, the central OAuth 2.0 / OpenID Connect
identity layer. Login is Google Workspace, limited to `@coditas.com`. Never build a separate login
(own password forms, own Google OAuth app, another identity provider).

## Facts (from Potato's public docs)
- Production host: `https://potato.coditas.org`. Discovery: `/.well-known/openid-configuration`; keys: `/.well-known/jwks.json`.
- Endpoints: `GET /auth` (authorize), `POST /auth/token`, `GET /auth/userinfo` (Bearer), `POST /auth/logout`.
- User login is the **Authorization Code flow with PKCE** (`code_challenge_method=S256`). PKCE is required.
- Authorize request params: `response_type=code`, `client_id`, `redirect_uri` (must exactly match a registered
  callback URL), `scope=openid profile email`, `code_challenge`, `code_challenge_method=S256`, `state` (CSRF; verify it
  in the callback).
- Verifier: 43-128 URL-safe chars; challenge = base64url(SHA-256(verifier)). The verifier stays on the server.
- Token exchange `POST /auth/token` (JSON): `grant_type=authorization_code`, `code`, `redirect_uri`, `client_id`,
  `client_secret`, `code_verifier`. Because it needs the client secret, doing the exchange server-side is an inference (the docs do not spell it out).
- Token response: `access_token`, `id_token`, `refresh_token`, `token_type: Bearer`, `expires_in` (7 days).
  Refresh with `grant_type=refresh_token`; refresh tokens rotate and expire after 30 days of inactivity.
- Logout: `POST /auth/logout` with Bearer token and `{"refresh_token": ...}`, then clear access, ID and refresh
  tokens from storage (localStorage, cookies, ...).
- Registration: `POST /auth/applications` (name, description, environment, appType, adminId, callbackUrls) returns
  `clientId` and `clientSecret` (shown once). Only registered callback URLs work (example `http://localhost:5173/callback`).
- Environment variable names `POTATO_CLIENT_ID` and `POTATO_CLIENT_SECRET` come from the docs for the API-gateway register action: a convention to reuse, not a mandate for login. Never hard-code the secret or ship it to a browser bundle (the secret is shown only once).
- Button text "Login with Coditas" (an inference from the product name, not a documented requirement).

## Compliance signals (grep)
`potato.coditas.org`, `/auth/token`, `/auth/userinfo`, `/auth/logout`, `code_challenge`, `S256`, `code_verifier`,
`state`, `redirect_uri`, `POTATO_CLIENT_ID`, `POTATO_CLIENT_SECRET`, "Login with Coditas".

## Violation signals
From the docs: an authorize request without `code_challenge`/S256 or `state` (or `state` never verified); client
secret in source or the browser bundle; logout that does not call `/auth/logout` or leaves tokens in storage.
General reasoning (not in the docs): other identity providers or libraries (Auth0, Firebase Auth, Cognito, Clerk,
passport-local, Keycloak, Supabase Auth), username/password forms, accounts not restricted to
`@coditas.com`, an `id_token` used without verifying its signature against the JWKS, implicit flow
(`response_type=token`).

## Not blocked automatically
`next-auth`, `@auth/core` and `firebase` are NOT in the gate's blocked list: Potato has no SDK, so a custom OIDC
provider in next-auth pointed at Potato may be compliant, and Firebase may be used for non-auth features. Using them
with a non-Potato login provider is still a violation (the reviewer judges this).

## Gaps (not in the docs; do not invent)
No standard env var names for login (only the gateway-action ones above). No official SDK. The callback path is not fixed (docs use both `/callback` and `/auth/callback`). Unknown: userinfo
response fields, id_token claims, whether public clients (SPA/mobile) may omit the client secret, id_token
verification guidance, rate limits, post-logout redirect. State assumptions on these explicitly.
