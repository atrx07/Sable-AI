# Google Vertex AI provider

Sable can use Google Vertex AI Gemini models through the `generateContent`
REST API. Live-verified 2026-12-22 against `gemini-3.1-pro-preview` with a
standard project-scoped API key at the global location: model discovery,
chat, tool calling with thought-signature round-trip, and a full plan-mode
task writing a counts-only usage record. Groq remains the default provider.

## Which key? Billing depends on it

Three different Google keys look alike and bill differently:

- **Standard Vertex AI API key + project** (recommended): requests are
  project-scoped and bill that Google Cloud project, including promotional
  credits attached to it.
- **Vertex AI Express mode API key** (no project configured): requests use
  the unscoped endpoint. Express mode has a limited model catalogue and
  quotas, may not serve preview models, and does not bill a project the
  same way.
- **AI Studio Gemini API key**: not a Vertex credential. It will not work
  here and would not burn Google Cloud credits anyway.

## Configure it

1. In the Google Cloud console, enable the Vertex AI API for your project
   and create a Vertex AI API key.
2. Start Sable and run `/config`. Set the main/fast model IDs (for example
   `gemini-3.1-pro-preview`), then set `provider` to `google-vertex` and
   enter `google_vertex_project` and `google_vertex_location` when prompted.
   Leave the project unset only if you intentionally want Express mode.
3. Run `/keys` and enter the Vertex API key when prompted.
4. Run `sable doctor .` — it reports the provider, whether a key is
   configured, and the resolved endpoint (project/location or Express)
   without any network call.

Preview models such as `gemini-3.1-pro-preview` are served from the
**global** location only, and preview models use API version `v1beta1`
(the default). A regional location (for example `us-central1`) switches the
host to `<location>-aiplatform.googleapis.com`; a model that is not served
there returns a `model_not_found` error with that hint.

`/models` does not call Google: Vertex publisher-model discovery is not
available with a bare API key, so Sable lists the configured model plus a
small curated set. That list is not a guarantee of availability in your
project.

## Environment variables

Instead of storing values in `~/.sable/config.json`:

```sh
export SABLE_GOOGLE_VERTEX_API_KEY=<redacted>
export GOOGLE_CLOUD_PROJECT=<your-project-id>
export GOOGLE_CLOUD_LOCATION=global
```

Environment values are resolved at use time, win over saved config, and are
not copied into Sable's persisted config. `google_vertex_api_version` can be
changed in the config file if a model needs a different API version.

## Runtime behavior

- Non-streaming `generateContent` only; temperature and the per-turn token
  cap map to `generationConfig`. Reasoning effort maps to
  `thinkingConfig`: `thinkingLevel` (LOW/MEDIUM/HIGH) on Gemini 3,
  `thinkingBudget` on Gemini 2.5. The unset Gemini 3 default is HIGH;
  Sable's `reasoning_effort` config (default `auto`: medium for main
  turns, low for fast/final-summary calls) keeps thought tokens bounded.
- Tool definitions are translated to Gemini `functionDeclarations`. JSON
  schema keys Gemini rejects (`additionalProperties`, `minimum`,
  `minItems`, ...) are stripped during conversion; Sable still validates
  tool arguments itself.
- Gemini 3 returns a `thoughtSignature` on function calls and requires it
  echoed back in later turns. Sable caches signatures in memory for the
  running session. **Limitation:** after a restart or session resume the
  cache is empty, and replaying earlier tool calls to a Gemini 3 model may
  be rejected by the API.
- HTTP `401`/`403` is `authentication`, `404` is `model_not_found`, `429`
  is a retryable `rate_limited`, and blocked prompts/responses surface as
  `content_blocked` instead of an empty reply.
- Usage is normalized from `usageMetadata`; cached-content tokens map to
  `cache_read_tokens` and thoughts to `reasoning_tokens`.
- Explicit `cachedContent` is opt-in (`google_vertex_cached_content`,
  default off; `google_vertex_cache_ttl_seconds`, default 3600). It caches
  the system+tools prefix only, requires a project (not Express), is
  skipped below ~4k estimated prefix tokens, invalidates on any
  system/tools/model/project change (content hash), and falls back to an
  uncached request on creation or use failure. It has not been
  live-verified; mocked tests cover create/reuse/fallback.

Sable does not fail over from Google Vertex AI to Groq when a main-model
request fails. Fast helper routes still use Sable's existing deterministic
fallback behavior.

## Secrets and privacy

Keep API keys out of project files and prompts. Sable redacts known secret
patterns (including Google `AIza...` keys) and blocks its own
credential/state paths from model context, but repository context selected
for a task is sent to Google Vertex AI for inference. Review Google's
current terms and privacy documentation before sending sensitive content.
