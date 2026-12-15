# How `gemini-web2api` Works

This document explains the architecture, protocols, request/credential lifecycles, and deployment mechanics of `gemini-web2api` as observed directly in the repository source files.

---

## 1. Architecture Overview & Parallel Implementations

`gemini-web2api` exposes Google Gemini's web interface (`StreamGenerate` RPC and Scotty resumable upload) as an HTTP API compatible with OpenAI Chat Completions, OpenAI Responses API, and Google Native `v1beta` (`generateContent`) clients.

The repository contains **three parallel implementations** of the proxy, plus a **Chrome extension** for credential extraction:

1. **Modular Python Package (`gemini_web2api/`)** — The primary, actively tested implementation used by `pyproject.toml`, `Dockerfile`, and `tests/test_modular_sync.py`:
   - `gemini_web2api/__init__.py:L1-L2`: Defines `__version__ = "1.1.0"`.
   - `gemini_web2api/__main__.py:L12-L51`: CLI entrypoint (`main()`), parses args, loads config, starts `ThreadedServer`.
   - `gemini_web2api/config.py:L1-L38`: `DEFAULT_CONFIG`, `CONFIG`, `load_config()`, `find_config()`.
   - `gemini_web2api/models.py:L1-L68`: `MODELS` dictionary and `resolve_model()`.
   - `gemini_web2api/gemini.py:L1-L288`: Cookie loading, `SAPISIDHASH` generation, payload encoding, `StreamGenerate` RPC, SSE/text parsing, retries.
   - `gemini_web2api/multimodal.py:L1-L175`: `WIZ_global_data` scraping, MIME sniffing, remote image fetching, Scotty two-step image upload.
   - `gemini_web2api/tools.py:L1-L344`: OpenAI/Responses/Google prompt conversion, tool-call prompt injection, regex tool-call parsing.
   - `gemini_web2api/server.py:L1-L596`: `GeminiHandler` and `ThreadedServer` HTTP server.
2. **Standalone Single-File Python Script (`gemini_web2api.py:L1-L1122`)** — An older monolithic script (`__version__ = "1.1.0"`) that duplicates most logic inline, though `upload_images()` (`gemini_web2api.py:L201`) still imports `gemini_web2api.multimodal`.
3. **Cloudflare Worker (`cloudflare/worker.js:L1-L2686`)** — A JavaScript port (`version: "1.5.0-cf-multifingerprint"`, `cloudflare/worker.js:L2589`) adding per-request config isolation, multi-cookie rotation, browser fingerprint rotation, jitter, and in-memory rate limiting, without multimodal image upload or `temporary_chats`.
4. **Chrome Extension (`gemini-cookie-sync-extension/`)** — A Manifest V3 browser extension (`manifest.json:L1-L20`, `popup.js:L1-L408`) that reads Google cookies and `WIZ_global_data` tokens from an active `gemini.google.com` tab and exports `gemini-auth.json`.

### High-Level Component Flow

```text
Client (OpenAI SDK / Codex CLI / Gemini CLI / curl)
  │  POST /v1/chat/completions | /v1/responses | /v1beta/models/{m}:generateContent
  ▼
HTTP Server (gemini_web2api/server.py: GeminiHandler on ThreadedServer)
  ├── Auth check (_authorized) & body read (_read_request_body, supports chunked)
  ├── Model resolution (gemini_web2api/models.py: resolve_model)
  ├── Prompt & tool injection + image extraction (gemini_web2api/tools.py)
  ├── Image fetch & Scotty upload -> file_refs (gemini_web2api/multimodal.py)
  ▼
Gemini Web RPC Client (gemini_web2api/gemini.py)
  ├── Cookie & SAPISIDHASH headers (_build_headers, load_cookie, make_sapisidhash)
  ├── Double-JSON f.req payload (_build_payload)
  └── POST https://gemini.google.com[/u/{auth_user}]/_/BardChatUi/data/.../StreamGenerate
  ▼
Response Parser & Formatter
  ├── Line-by-line wrb.fr JSON extraction (_extract_texts_from_line, clean_text)
  ├── Incremental delta streaming (generate_stream via httpx) or buffered (generate)
  └── Tool-call regex extraction (parse_tool_calls / parse_google_function_calls)
```

---

## 2. Project Layout, Packaging, and Entrypoints

### Packaging & Dependencies
- `pyproject.toml:L1-L18`: Defines package `gemini-web2api` (`version = "1.1.0"`, `requires-python = ">=3.8"`), zero mandatory runtime dependencies (`dependencies = []`, `L8`), an optional extra `streaming = ["httpx>=0.25"]` (`L10-L11`), setuptools build backend (`L16-L18`), and the console script `gemini-web2api = "gemini_web2api.__main__:main"` (`L13-L14`).
- `requirements.txt:L1`: Lists `httpx>=0.25`.
- When `httpx` is not installed (`HAS_HTTPX = False` in `gemini_web2api/gemini.py:L12-L16`), `generate_stream()` falls back to buffered `generate()` via Python's stdlib `urllib.request` and yields the complete text at once (`gemini_web2api/gemini.py:L245-L249`; reported on startup in `gemini_web2api/__main__.py:L40`).

### CLI & Container Entrypoints
- **Modular CLI (`gemini_web2api/__main__.py:L12-L51`)**:
  - Accepts `--port`, `--config`, `--cookie-file`, `--proxy`, and `--version` (`L14-L18`).
  - Resolves config path in order: `--config` → `GEMINI_WEB2API_CONFIG` env var → `find_config()` (`L21`).
  - Applies CLI overrides `--port`, `--cookie-file`, `--proxy` onto `CONFIG` (`L25-L30`), then starts `ThreadedServer((CONFIG["host"], port), GeminiHandler)` (`L33`).
- **Docker (`Dockerfile:L1-L10`, `docker-compose.local.yml:L1-L9`)**:
  - `Dockerfile` uses `python:3.12-slim` (`L1`), installs `requirements.txt` (`L4-L5`), copies `gemini_web2api/` (`L6`) and `config.example.json` to `/app/config.json` (`L7`), exposes `8081` (`L8`), and executes `python -m gemini_web2api --config /app/config.json` (`L10`).
  - `docker-compose.local.yml:L1-L9` builds `.`, maps `8081:8081`, mounts `./config.json:/app/config.json`, and sets `restart: unless-stopped`.

### Package vs. Standalone Script & Test Coverage (`tests/test_modular_sync.py`)
`tests/test_modular_sync.py:L1-L445` imports and tests **only** the modular package (`gemini_web2api.config`, `gemini_web2api.gemini`, `gemini_web2api.server`, `gemini_web2api.tools` at `L9-L12`), not root `gemini_web2api.py`. It verifies:
- `PayloadPersistenceTests` (`L37-L68`): `DEFAULT_CONFIG["temporary_chats"]` is `False`, persistent vs. temporary flags at `inner[41]` and `inner[45]`, and uploaded image references at `inner[0][3]`.
- `MessageParsingTests` (`L71-L138`): `messages_to_prompt()` with OpenAI `image_url` data URLs and Responses `input_image` URLs, ignoring malformed base64 data URLs, and `google_contents_to_prompt()` with `inlineData` images.
- `StreamingEndpointTests` (`L141-L442`): Spins up a live `ThreadedServer(("127.0.0.1", 0), GeminiHandler)` (`L144`) and mocks `generate`, `generate_stream`, `upload_image`, `fetch_image_bytes`, and `parse_tool_calls` to verify `/v1/chat/completions` SSE role-first streaming, `Transfer-Encoding: chunked` body reading, multimodal image upload/502 error handling, `/v1beta/models/...:streamGenerateContent`, and `/v1/responses` complete SSE event sequences (`response.created` → `response.completed`) for both text and function calls.

#### Key Divergences Between `gemini_web2api/` and `gemini_web2api.py`
| Feature | Modular `gemini_web2api/` | Standalone `gemini_web2api.py` |
|---|---|---|
| Models & fallback | 9 models incl. `gemini-3.7-flash` and `gemini-3.1-pro-enhanced` (`extra: {31: 2, 80: 3}`); unknown models fall back to `default` (`models.py:L6-L68`) | 8 models (no `gemini-3.1-pro-enhanced`, `gemini_web2api.py:L73-L106`); unknown models return 400 (`L761-L762`) |
| `@think=` validation | Catches `ValueError` and returns 400 (`models.py:L55-L58`) | Uncaught `ValueError` (`gemini_web2api.py:L759`) |
| Payload array length | `[None] * 102` (`gemini.py:L118`) | `[None] * 80` (`gemini_web2api.py:L225,L316`) |
| `gemini_bl` auto-update | Static from config/default; no auto-fetch | `fetch_latest_bl()` / `update_bl_if_needed()` on startup and HTTP 405 (`gemini_web2api.py:L163-L194,L292,L414,L1094`) |
| Cookie reload | `mtime`-cached in `_cookie_cache` (`gemini.py:L21,L54-L68`) | Re-reads file on every request (`gemini_web2api.py:L124-L134`) |
| `httpx` client & retry | Shared `_httpx_client`, retries `generate_stream` up to `retry_attempts` (`gemini.py:L39-L45,L258-L288`) | New `httpx.Client` per call; only retries on 405 (`gemini_web2api.py:L378-L421`) |
| Tool calling | Supports `tool_choice`, Google native `tools`/`toolConfig`/`function_call` parsing (`tools.py:L36-L53,L200-L344`) | No `tool_choice`, no Google native `tools`; has `PROMPT_MAX_BYTES = 60000` param stripping (`gemini_web2api.py:L468,L534-L537`) |
| Transient error check | Checked in `extract_response_text()` (`gemini.py:L192-L210`) | Checked in `_call_gemini()` (`gemini_web2api.py:L765-L780`) |
| Invalid JSON handling | `_parse_body()` returns 400 (`server.py:L67-L71,L178`) | `json.loads()` raises into `do_POST` 500 (`gemini_web2api.py:L788`) |

---

## 3. Configuration, Credentials, and Chrome Extension

### Configuration (`gemini_web2api/config.py`, `config.example.json`)
`DEFAULT_CONFIG` (`gemini_web2api/config.py:L5-L20`) defines:
- `port`: `8081`
- `host`: `"0.0.0.0"`
- `retry_attempts`: `3`
- `retry_delay_sec`: `2`
- `request_timeout_sec`: `180`
- `gemini_bl`: `"boq_assistant-bard-web-server_20260716.08_p0"`
- `auth_user`: `None`
- `xsrf_token`: `None`
- `default_model`: `"gemini-3.6-flash"`
- `log_requests`: `True`
- `cookie_file`: `None`
- `proxy`: `None`
- `api_keys`: `[]` (Note: `config.example.json:L11-L13` sets `["sk-gemini"]`)
- `temporary_chats`: `False`

`find_config()` (`gemini_web2api/config.py:L33-L38`) searches `./config.json`, then `~/.config/gemini-web2api/config.json`. `load_config()` (`L25-L30`) merges the JSON file into the global `CONFIG` dict via `CONFIG.update(...)`.

### Credential Loading & `SAPISIDHASH` (`gemini_web2api/gemini.py`)
`load_cookie()` (`gemini_web2api/gemini.py:L48-L71`) reads `CONFIG.get("cookie_file")`:
- **Mtime caching (`L54-L56,L67`)**: Compares `os.path.getmtime(cookie_file)` against `_cookie_cache["mtime"]`. If the file changes on disk, it reloads on the next request without a server restart.
- **Two supported file formats (`L59-L66`)**:
  1. **JSON** (`content.startswith("{")`): Reads `data.get("cookie", "")` and `data.get("sapisid", "")`. Other fields exported by the Chrome extension (`auth_user`, `xsrf_token`, `gemini_bl`) are **not** read from `cookie_file`—they must be placed into `config.json` (as documented in `gemini-cookie-sync-extension/SETUP.md:L57-L69`).
  2. **Plain cookie header string**: Treats the trimmed file text as `cookie_str` and splits on `"; "` / `"="` to extract `SAPISID` (`L63-L66`).
- **`SAPISIDHASH` generation (`make_sapisidhash()`, `L74-L77`)**: Computes `sha1(f"{int(time.time())} {sapisid} https://gemini.google.com")` and formats `Authorization: SAPISIDHASH {ts}_{hex}`.

### Chrome Cookie Sync Extension (`gemini-cookie-sync-extension/`)
- **`manifest.json:L1-L20`**: Manifest V3 extension (`"Gemini Cookie Sync"`, v1.0) requesting permissions `cookies`, `downloads`, `tabs`, `scripting` (`L6-L11`) and host permissions `https://google.com/*`, `https://*.google.com/*` (`L12-L15`).
- **`popup.html:L49-L55`**: Provides `Open Gemini`, `Inspect session`, and `Export gemini-auth.json` buttons, noting that nothing is sent over the network.
- **`popup.js:L1-L408`**:
  - **Cookie collection (`readGoogleCookies()`, `L90-L112`)**: Iterates all Chrome cookie stores (`chrome.cookies.getAllCookieStores()`), queries all cookies plus URL-specific lookups for `https://gemini.google.com/app`, `https://accounts.google.com/`, `https://www.google.com/`, and `https://google.com/` (`LOOKUP_URLS`, `L32-L37`), filters to `google.com` / `*.google.com` (`L53-L56`), and deduplicates by `(storeId, name, domain, path, partitionKey)` (`L58-L67`).
  - **Cookie selection & validation (`selectBestCookies()`, `scoreCookie()`, `validateSelection()`, `L69-L88,L114-L136`)**: Selects the highest-scoring cookie per name in `EXPORT_ORDER` (`L5-L30`, 24 Google/SID/PSID cookie names), favoring `.google.com` > `google.com` > `.gemini.google.com` > `gemini.google.com` > `.accounts.google.com`, `path === "/"`, `secure`, `httpOnly`, unpartitioned, and persistent cookies. Requires `SAPISID` (`CORE_REQUIRED`) and at least one of `__Secure-1PSID`, `__Secure-3PSID`, or `SID` (`SESSION_ALTERNATIVES`).
  - **Page metadata extraction (`getActiveGeminiAccount()`, `readGeminiPageMetadata()`, `L149-L258`)**:
    - Extracts `auth_user` from `/u/(\d+)` in open `gemini.google.com` tab URLs (`L149-L161`).
    - Uses `chrome.scripting.executeScript` in `world: "MAIN"` (`L179-L182`) on the active (or first) `gemini.google.com/*` tab to read:
      - `xsrfToken`: `WIZ_global_data.SNlM0e` or regex `"SNlM0e"` in `document.documentElement.innerHTML` (`L227`).
      - `geminiBl`: `WIZ_global_data.cfb2h`, `?bl=` query param from `performance.getEntriesByType("resource")` entries matching `gemini.google.com`, or regex `"cfb2h"` in HTML (`L211-L228`).
  - **Export (`L371-L408`)**: Requires valid cookies and `xsrfToken`, builds `{cookie, sapisid, auth_user, xsrf_token, gemini_bl}` (`L383-L389`), and triggers a local `chrome.downloads.download` (`saveAs: true`) for `gemini-auth.json` (`L336-L350,L391`).

---

## 4. Core Gemini Web Client & Protocol (`gemini_web2api/gemini.py`)

### Token Handling
Unlike full browser automation, `gemini_web2api/gemini.py` does **not** automatically fetch `SNlM0e` or `bl`, and none of the implementations use an `f.sid` session query parameter:
- `bl` (`gemini_bl` query parameter) is read from `CONFIG["gemini_bl"]` (`gemini.py:L156`). *(Note: `gemini_web2api.py:L163-L194` scrapes `boq_assistant-bard-web-server_...` from `https://gemini.google.com/app`, while `gemini_web2api/` leaves `gemini_bl` static unless configured.)*
- `at` (XSRF form field, corresponding to `SNlM0e`) is sent only if `CONFIG.get("xsrf_token")` is set (`gemini.py:L145-L146`).
- `multimodal.py:L15-L60` separately fetches `https://gemini.google.com/app` for upload tokens (`qKIAYe` → `push_id`, `Ylro7b` → `pctx`, `thykhd` → `at`), though its extracted `at` token is never passed to `gemini.py`.

### `StreamGenerate` RPC & Request Headers
- **URL (`_get_url()`, `gemini.py:L150-L157`)**:
  `https://gemini.google.com{account_prefix}/_/BardChatUi/data/assistant.lamda.BardFrontendService/StreamGenerate?bl={CONFIG['gemini_bl']}&hl=en&_reqid={reqid}&rt=c`
  where `reqid = int(time.time()) % 1000000` and `account_prefix` is `f"/u/{auth_user}"` when `CONFIG["auth_user"]` is non-empty (`_account_prefix()`, `L80-L85`).
- **Headers (`_build_headers()`, `gemini.py:L88-L104`)**:
  - `Content-Type: application/x-www-form-urlencoded`
  - `Origin: https://gemini.google.com`
  - `Referer: https://gemini.google.com{account_prefix}/app`
  - `X-Same-Domain: 1`
  - `User-Agent: Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36`
  - `X-Goog-AuthUser`: set to `str(CONFIG["auth_user"])` if `account_prefix` is non-empty (`L97-L98`)
  - `Cookie`: set if `cookie_str` is non-empty (`L100-L101`)
  - `Authorization`: `SAPISIDHASH ...` if `sapisid` is present (`L102-L103`)

### Payload Encoding (`_build_payload()`, `gemini.py:L107-L147`)
Constructs a 102-element array (`inner = [None] * 102`, `L118`):
- `inner[0]`: `[prompt, 0, None, refs, None, None, 0]`, where `refs = [[None, None, ref] for ref in file_refs]` if `file_refs` is provided, else `None` (`L119-L123`).
- `inner[1] = ["en"]` (`L124`).
- `inner[2] = ["", "", "", None, None, None, None, None, None, ""]` (`L125`): Always empty strings, meaning **every request starts a new conversation** with no server-side conversation/response/choice IDs. Multi-turn context is simulated by flattening prior messages into `prompt`.
- `inner[6] = [0]`, `inner[7] = 1`, `inner[10] = 1`, `inner[11] = 0` (`L126-L129`).
- `inner[17] = [[think_mode]]` (`L130`).
- `inner[18] = 0`, `inner[27] = 1`, `inner[30] = [4]` (`L131-L133`).
- `_apply_chat_persistence_flags(inner)` (`L107-L115`):
  - When `CONFIG["temporary_chats"]` is `True`: `inner[41] = [1]` and `inner[45] = 1`.
  - Otherwise: `inner[41] = [2]` (`inner[45]` remains `None`).
- `inner[53] = 0`, `inner[59] = str(uuid.uuid4())`, `inner[61] = []`, `inner[68] = 1` (`L135-L138`).
- `inner[79] = model_id` (`L139`, `MODE_CATEGORY`).
- `extra_fields` (`L140-L142`): Applies arbitrary index overrides (used by `gemini-3.1-pro-enhanced` for `{31: 2, 80: 3}`).
- **Envelope (`L143-L147`)**: `outer = [None, json.dumps(inner)]`, URL-encoded as `f.req=json.dumps(outer)` (plus `&at=...` if `xsrf_token` is set).

### Response Decoding, Streaming, Retries, and Proxies
- **Line Extraction (`_extract_texts_from_line()`, `gemini.py:L169-L189`)**:
  - Ignores lines not containing `'"wrb.fr"'` or shorter than `200` chars (`L171`).
  - Parses line JSON `arr`, extracts `inner_str = arr[0][2]` (`>= 50` chars), parses `inner`, reads `inner[4]` candidate parts, and extracts string items from `part[1]` (`L174-L187`).
- **Text Sanitization (`clean_text()`, `gemini.py:L160-L166`)**:
  - Removes ```` ```(?:python|javascript|text)\?code_(?:reference|stdout)&code_event_index=\d+\n.*?``` ```` blocks.
  - Removes `http://googleusercontent.com/card_content/\d+\n?` URLs.
- **Non-streaming (`generate()`, `extract_response_text()`, `gemini.py:L192-L240`)**:
  - Checks `raw` for `BardErrorInfo [(\d+)]` (`L199-L201`); raises `RuntimeError` if matched.
  - Selects the longest extracted text string across all lines, cleans it, and raises `RuntimeError` if it begins with `"I encountered an error doing what you asked."` (`_TRANSIENT_ERROR_PREFIXES`, `L192-L194,L208-L209`).
  - Uses `urllib.request` with `CONFIG["proxy"]` (if set) or system defaults, retrying any exception up to `CONFIG["retry_attempts"]` (default `3`) with a fixed `CONFIG["retry_delay_sec"]` (default `2`s) sleep (`L222-L240`).
- **Streaming (`generate_stream()`, `gemini.py:L243-L288`)**:
  - Reuses a singleton `httpx.Client` (`_get_httpx_client()`, `L39-L45`, configured with `CONFIG["proxy"]` if set and `verify=True`).
  - Streams lines from `resp.iter_text()`. Checks for `BardErrorInfo` in the accumulated buffer (`L265-L270`).
  - Tracks `emitted_raw_text`; skips duplicate/shorter strings, requires `t.startswith(emitted_raw_text)` (else raises `"Gemini stream content changed during retry"`, `L276-L277`), and yields `clean_text(t[len(emitted_raw_text):], strip=False)`.
  - Retries on exceptions up to `retry_attempts` with `retry_delay_sec` delay (`L258-L288`).
- **Cookie Rotation**: Not implemented in Python (`gemini.py` uses a single `cookie_file`). Multi-cookie rotation exists only in `cloudflare/worker.js`.

---

## 5. Models, Multimodal, and Tool Calling

### Models (`gemini_web2api/models.py:L1-L68`)
Model IDs map to Gemini frontend `MODE_CATEGORY` integers (documented as extracted from `028-6eb337387583.js`, `models.py:L3-L4`):

| Model Name | `mode` (`inner[79]`) | `think` (`inner[17]`) | `extra` | Source |
|---|---|---|---|---|
| `gemini-3.7-flash` | `1` (FAST) | `4` | — | `models.py:L7-L10` |
| `gemini-3.6-flash` | `1` (FAST) | `4` | — | `models.py:L11-L14` |
| `gemini-3.5-flash` | `1` (FAST) | `4` | — | `models.py:L15-L18` |
| `gemini-3.5-flash-thinking` | `2` (THINKING) | `0` | — | `models.py:L19-L22` |
| `gemini-3.1-pro` | `3` (PRO) | `4` | — | `models.py:L23-L26` |
| `gemini-3.1-pro-enhanced` | `3` (PRO) | `4` | `{31: 2, 80: 3}` | `models.py:L27-L30` |
| `gemini-auto` | `4` (AUTO) | `4` | — | `models.py:L31-L34` |
| `gemini-3.5-flash-thinking-lite` | `5` (FAST_DYNAMIC_THINKING) | `0` | — | `models.py:L35-L38` |
| `gemini-flash-lite` | `6` (FLASH_LITE) | `4` | — | `models.py:L39-L42` |

`resolve_model(model_name, default="gemini-3.6-flash")` (`models.py:L46-L68`):
- Parses optional `@think=<int>` suffix (`L53-L58`), returning an error tuple on non-integer values.
- For unknown model names (`L59-L64`), logs a warning and falls back to `default` (`"gemini-3.6-flash"`) rather than failing.

### Multimodal Image Input (`gemini_web2api/multimodal.py`, `tools.py`, `server.py`)
Only **input images** are supported; **generated images/attachments from Gemini responses are not parsed or returned** (`_extract_texts_from_line` only extracts text strings from `inner[4][*][1]`, and `clean_text()` strips `card_content` URLs).

1. **Extraction from Requests (`tools.py:L56-L101,L138-L146,L278-L287`)**:
   - **OpenAI / Responses**: `_image_from_part()` handles `type: "image_url"`, `"input_image"`, and `"image"`, reading `image_url`/`url` (string or `{url, mime_type}`) or `data`/`base64` (`L79-L101`). `_decode_data_url()` decodes `data:...;base64,...` or URL-encoded `data:` URLs (`L56-L68`), while HTTP(S) URLs are kept as string URLs (`L71-L76`). Appends `"[Image attached]"` to message text (`L145`).
   - **Google Native**: `google_contents_to_prompt()` decodes `part["inlineData"]` (`data` base64 + `mimeType`) and appends `"[Image attached]"` (`L278-L287`).
   - *(Note: `MAX_IMAGE_B64_SIZE` and `_compress_b64_if_needed()` in `tools.py:L10-L33` are unused legacy helpers.)*
2. **Fetch & MIME Detection (`server.py:L23-L43`, `multimodal.py:L63-L85,L155-L175`)**:
   - `_upload_images()` (`server.py:L23-L43`) calls `fetch_image_bytes(url)` for string URLs (which enforces `http`/`https` scheme only, `multimodal.py:L157-L160`), then calls `detect_image_mime()` (`multimodal.py:L63-L85`), which inspects magic bytes for PNG, JPEG, GIF, WEBP, BMP, TIFF, AVIF, and HEIC. Empty bytes or upload exceptions raise `RuntimeError`, mapped to HTTP `502`.
3. **Scotty Resumable Upload (`multimodal.py:L15-L60,L88-L152`)**:
   - `_cached_page_tokens()` (`L55-L60`) fetches `https://gemini.google.com/app` (600s TTL) to regex-extract `push_id` (`"qKIAYe"`, default `"feeds/mcudyrk2a4khkz"`) and `pctx` (`"Ylro7b"`, default `"CgcSBWjK7pYx"`) (`L38-L45,L90-L92`).
   - **Step 1 (`L98-L131`)**: `POST https://content-push.googleapis.com/upload/` with empty body and headers `Push-ID`, `X-Tenant-Id: bard-storage`, `X-Client-Pctx`, `X-Goog-Upload-Header-Content-Length`, `X-Goog-Upload-Header-Content-Type`, `X-Goog-Upload-Protocol: resumable`, `X-Goog-Upload-Command: start`, plus `Cookie` and `Authorization: SAPISIDHASH` if present. Extracts `X-Goog-Upload-URL` from response headers (`L127`).
   - **Step 2 (`L133-L152`)**: `POST` raw `image_bytes` to `upload_url` with `X-Goog-Upload-Command: upload, finalize`, `X-Goog-Upload-Offset: 0`, `Content-Type: application/octet-stream`. Reads the returned `file_ref` (must start with `"/"`, `L147-L149`), which `_build_payload()` places in `inner[0][3]` (`gemini.py:L120-L121`).

### Tool / Function Calling (`gemini_web2api/tools.py`)
Tool calling is implemented via **prompt injection and regex output parsing**:
- **OpenAI & Responses (`messages_to_prompt()`, `parse_tool_calls()`, `tools.py:L36-L53,L104-L194`)**:
  - When `tools` is present and `tool_choice != "none"`, prepends a `# Tool Use` instruction block instructing Gemini to output only ```` ```tool_call\n{"name": "func_name", "arguments": {...}}\n``` ```` blocks, followed by JSON tool definitions and optional `_build_tool_choice_instruction()` constraints for `"none"`, `"required"`, or `{"type": "function", "function": {"name": ...}}` (`L36-L53,L112-L130`).
  - History roles are serialized as `[System instruction]: ...`, `[Assistant]: ...` (with `tool_calls` re-encoded as ```` ```tool_call``` ```` blocks), `[Tool result for {name}]: ...`, and plain user text, joined by `"\n\n"` (`L148-L167`).
  - `parse_tool_calls()` (`L171-L194`) matches ```` r'```tool_call\s*\n(.*?)\n```' ```` blocks, converts valid JSON into OpenAI `tool_calls` (`id: "call_<8 hex>"`, `type: "function"`, `function: {"name", "arguments"}`), and strips matched blocks from the response text.
- **Google Native (`build_tool_prompt()`, `google_contents_to_prompt()`, `parse_google_function_calls()`, `tools.py:L200-L344`)**:
  - Extracts `functionDeclarations` (`parameters` or `parametersJsonSchema`) and `toolConfig.functionCallingConfig` (`mode`: `AUTO`, `NONE`, `ANY` + `allowedFunctionNames`, `L219-L257`).
  - Injects `# Tool Use` prompt using ```` ```function_call\n{"name": "<tool_name>", "args": {<arguments>}}\n``` ```` format (`L200-L216`).
  - Serializes `functionCall` parts as ```` ```function_call``` ```` blocks and `functionResponse` parts as `[Tool result for {name}]: {json}` (`L288-L297`).
  - `parse_google_function_calls()` (`L307-L344`) parses 3 formats: fenced ```` ```function_call\n...\n``` ````, unfenced `function_call\n{...}`, and raw JSON containing `"name"` + (`"args"` or `"arguments"`).

---

## 6. HTTP API Server & Request Lifecycle (`gemini_web2api/server.py`)

`ThreadedServer(ThreadingMixIn, HTTPServer)` (`server.py:L594-L596`) handles requests concurrently via `GeminiHandler`.

### Endpoints
| Method & Path | Handler | Purpose | Auth Required? |
|---|---|---|---|
| `OPTIONS *` | `do_OPTIONS` (`L118-L123`) | CORS preflight (`204`, `Access-Control-*`) | No |
| `GET /` | `do_GET` (`L142-L143`) | Health/status + model list | No |
| `GET /v1/models` | `do_GET` (`L130-L135`) | OpenAI model list | Yes (`path.startswith("/v1")`) |
| `GET /v1beta/models` | `do_GET` (`L136-L141`) | Google Native model list | Yes (`path.startswith("/v1")` matches `/v1beta`) |
| `POST /v1/chat/completions` | `_handle_chat` (`L176-L262`) | OpenAI Chat Completions | Yes |
| `POST /v1/responses` | `_handle_responses` (`L266-L486`) | OpenAI Responses API (Codex CLI) | Yes |
| `POST /v1beta/models/{m}:streamGenerateContent` | `_handle_google_generate(..., stream=True)` (`L490-L591`) | Google Native streaming | Yes (`path.startswith("/v1")`) |
| `POST /v1beta/models/{m}:generateContent` | `_handle_google_generate(..., stream=False)` (`L490-L591`) | Google Native non-streaming | Yes (`path.startswith("/v1")`) |

> **Note**: Neither `server.py`, `gemini_web2api.py`, nor `cloudflare/worker.js` implements Anthropic API endpoints (e.g., `/v1/messages`) or HTTP cookie-update endpoints. Cookies are updated out-of-band via `cookie_file` on disk (auto-reloaded by `mtime` in `gemini.py:L54-L68`) or Cloudflare Worker environment variables.

### Authentication & Body Reading
- `_authorized()` (`server.py:L99-L116`): Active whenever `CONFIG["api_keys"]` is non-empty (`L100-L102`). Accepts `Authorization: Bearer <key>`, `x-api-key`, `x-goog-api-key`, or `?key=<key>` query param. Checked in `do_GET` (`L127`) and `do_POST` (`L151`) for `self.path.startswith("/v1")` (which also covers `/v1beta/...`), returning `401` on failure.
- `_read_request_body()` (`server.py:L73-L97`): Decodes `Transfer-Encoding: chunked` framing or reads `Content-Length` bytes.

### End-to-End Request Lifecycle
1. **Chat Completions (`_handle_chat`, `L176-L262`)**:
   - Parses JSON (`400` on invalid JSON), resolves model + `@think=` (`400` on invalid `@think=`), builds `(prompt, images)` via `messages_to_prompt()` (`400` if empty), uploads images via `_upload_images()` (`502` on failure).
   - **True streaming path (`stream and (not tools or tool_choice == "none")`, `L202-L232`)**: Sends SSE headers (`200`), emits initial `{delta: {"role": "assistant"}}` chunk, streams deltas from `generate_stream()`, emits final `finish_reason: "stop"` chunk and `data: [DONE]`.
   - **Buffered path (non-streaming or active tools, `L234-L262`)**: Calls `generate()` (`502` on error), runs `parse_tool_calls()` if tools are active (`finish_reason` becomes `"tool_calls"` or `"stop"`), and returns either a single SSE chunk + `[DONE]` (if `stream=True`) or a `chat.completion` JSON object with estimated `len // 4` token counts.
2. **Responses API (`_handle_responses`, `L266-L486`)**:
   - Normalizes `instructions`, `input` (string or list of `function_call_output`, `input_text`/`input_image`/`image`, `assistant` messages with `output_text`/`function_call`, or generic role messages), and flat `tools` definitions (`L277-L321`).
   - Uploads images and **always** calls buffered `generate()` (`L327-L328`), then `parse_tool_calls()`.
   - Builds `output` items (`function_call` items + `message` item with `output_text`).
   - If `stream=True` (`L348-L482`), emits numbered SSE events (`sequence_number` 1..N): `response.created`, `response.in_progress`, per-item `response.output_item.added` → (`response.function_call_arguments.delta/done` or `response.content_part.added` → `response.output_text.delta/done` → `response.content_part.done`) → `response.output_item.done`, and `response.completed`.
3. **Google Native API (`_handle_google_generate`, `L490-L591`)**:
   - Extracts model name via `r'/v1beta/models/([^:?]+)'` (`L495`), converts `req` via `google_contents_to_prompt()`, uploads `inlineData` images (`L505-L511`).
   - If `stream and not has_tools` (`L517-L546`), streams incremental `candidates` SSE chunks via `generate_stream()`, ending with `finishReason: "STOP"` + `usageMetadata` (`promptTokenCount`/`candidatesTokenCount`/`totalTokenCount` as `len // 4`).
   - Otherwise (`L548-L591`), calls buffered `generate()`, parses `functionCall` parts via `parse_google_function_calls()` if `has_tools`, or falls back to `"I apologize, but I was unable to generate a response. Please try again."` if `text` is empty (`L568`), and writes either one SSE `data:` frame or JSON.

### Error Handling Summary
- `400`: Invalid JSON, invalid `@think=` integer, empty prompt/input/content.
- `401`: Missing/invalid API key on `/v1*` (including `/v1beta/*`) when `api_keys` is configured.
- `404`: Unmatched GET/POST route.
- `500`: Uncaught exceptions in `do_POST` (`server.py:L167-L172`).
- `502`: Image fetch/upload errors or upstream `generate()` failures. Once SSE `200` headers are sent in true streaming routes, upstream errors are logged (`L231,L545`) without changing HTTP status.

---

## 7. Cloudflare Worker (`cloudflare/worker.js`, `cloudflare/README.MD`)

`cloudflare/worker.js` (`version: "1.5.0-cf-multifingerprint"`, `L2589`) is an ES-module Worker (`export default { async fetch(request, env, ctx) }`, `L2495-L2686`):

- **Per-Request Config Isolation (`getRequestConfig(env)`, `L519-L683`)**: Deep-copies `DEFAULT_CONFIG` (`L157-L254`) per request and explicitly resets `authUser` and `xsrfToken` to `null` if missing in `env` (`L566-L567`), preventing state leakage across warm Cloudflare Isolate reuse. Default `apiKeys` is `['sk-gemini']` (`L209`) and `requestTimeoutSec` is `28` (`L172`).
- **Multi-Cookie Rotation & `SAPISIDHASH` (`L581-L633,L810-L832`)**: Splits `env.COOKIE_STRING` and `env.SAPISID` on `|`, picks a random index, matches same-index `SAPISID` if lengths match (or falls back to `/SAPISID=([^;]+)/` regex), and computes SHA-1 `SAPISIDHASH` via Web Crypto `crypto.subtle.digest('SHA-1', ...)`.
- **Fingerprint Rotation & Jitter (`L281-L423,L1034-L1095,L1138-L1141`)**:
  - Weighted random `User-Agent` across 8 Chrome/Firefox/Safari strings (`UA_WEIGHTS` summing to `100`, `L281-L342`).
  - Uniform random `Accept-Language` across 6 values (`L355-L372`).
  - When `User-Agent` contains `"Chrome"`, adds `Sec-Ch-Ua` (3 versions), `Sec-Ch-Ua-Mobile: ?0`, and `Sec-Ch-Ua-Platform` (randomly chosen from Windows/macOS/Linux independently of the selected UA's OS, `L1068-L1072`).
  - Adds `0..fingerprintJitterMs` ms (default `1500`) random delay before non-streaming calls and retries (`L1138-L1141,L1160-L1163`).
- **Rate Limiting (`checkRateLimit()`, `L1644-L1715`)**: Sliding window per `CF-Connecting-IP` in module-level `rateLimitStore` `Map` (`3000` req / `60`s default), with a 5% probabilistic sweep pruning expired keys (`L1697-L1712`), returning `429` (`L2558-L2566`).
- **Protocol & Endpoint Differences vs. Python**:
  - Payload is 80 elements (`inner[41] = [2]`, no `temporary_chats`, no image uploads/references, no `extra_fields`, `L901-L981`).
  - Non-streaming `geminiStreamGenerate()` (`L1134-L1240`) uses exponential backoff (`retryDelaySec * 2^attempt`), respects `Retry-After` on `429`, and fails fast on `405` and `403`.
  - Streaming `/v1/chat/completions` (`L2015-L2254`) pipes `fetch()` `ReadableStream` deltas, sends `: heartbeat\n\n` every 2 seconds, sets `delta: { content: "" }` in the final chunk (`L2055`), and emits `data: {"error": ...}` on stream errors (`L2231-L2233`).
  - Adds `GET /health` (`L2586`) and a catch-all `POST /v1/*` fallback to `handleChatCompletions` (`L2673-L2675`).
  - `/v1/responses` (`L2281-L2417`) does not support `stream: true` or image inputs; `/v1beta/models/...` (`L2431-L2489`) does not support true streaming, `tools`, or `inlineData`.

---

## 8. Documentation vs. Implementation Discrepancies

1. **Docker Compose filename (`README.md:L199` vs. `docker-compose.local.yml`)**: `README.md` says `docker compose up -d`, but the repository provides `docker-compose.local.yml` (requiring `-f docker-compose.local.yml`), not `docker-compose.yml`.
2. **Primary Python entrypoint (`README.md:L9,L28` vs. `Dockerfile:L10`, `pyproject.toml:L13-L14`)**: `README.md` describes `gemini-web2api` as a single file (`python gemini_web2api.py`), whereas packaging, Docker, and tests target the modular `gemini_web2api/` package (`python -m gemini_web2api`). Even `gemini_web2api.py:L201` depends on `gemini_web2api.multimodal`.
3. **Model list completeness (`README.md:L87-L98` vs. `gemini_web2api/models.py:L6-L43`)**: `README.md` omits `gemini-3.7-flash` and `gemini-3.1-pro-enhanced` (both in `models.py`), and claims `gemini-3.1-pro` requires a cookie for real Pro routing while `models.py` also falls back unknown model names to `default` (whereas `gemini_web2api.py` and `worker.js` return 400).
4. **API key auth scope & headers (`README.md:L185` vs. `gemini_web2api/server.py:L99-L116,L127,L151`)**: `README.md` only mentions `Authorization: Bearer` and `x-api-key` on `/v1/*`; the server also accepts `x-goog-api-key` and `?key=`, and because `self.path.startswith("/v1")` matches `/v1beta/...`, Google Native endpoints are also auth-gated when `api_keys` is configured.
5. **Default `api_keys` (`config.example.json:L11-L13` vs. `gemini_web2api/config.py:L18`)**: `DEFAULT_CONFIG["api_keys"]` is `[]` (auth disabled), whereas `config.example.json` sets `["sk-gemini"]` (matching `cloudflare/worker.js:L209`).
6. **Image support on Google Native API (`README.md:L253-L254` vs. `gemini_web2api/tools.py:L278-L287`)**: `README.md` only documents image input for Chat Completions and Responses API, though `google_contents_to_prompt()` and `_handle_google_generate()` also support `inlineData` images.
7. **Cloudflare `/health` response (`cloudflare/README.MD:L65-L72` vs. `cloudflare/worker.js:L2587-L2593`)**: `cloudflare/README.MD` shows `hasCookie` and `hasSapisid` fields in the `/health` JSON, which `worker.js` does not return (`worker.js` returns `status`, `version`, `platform`, `models`, `defaultModel`).
8. **Extension setup port/service example (`gemini-cookie-sync-extension/SETUP.md:L88,L92`)**: References `systemctl --user restart gemini-proxy` and port `10012` as an example environment rather than the repository default port `8081`.
