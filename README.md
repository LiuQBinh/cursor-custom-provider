# Cursor Custom Provider ![Version](https://img.shields.io/badge/version-1.0-blue)
**Proxy for Custom AI Providers in Cursor IDE**

> [!NOTE]
> **v2 is in development and will be released soon.** This README describes the current 1.0 release.

![Cursor AI](https://img.shields.io/badge/Cursor_AI-000000?style=for-the-badge&logo=cursor&logoColor=white)
![Python](https://img.shields.io/badge/Python-3776AB?style=for-the-badge&logo=python&logoColor=white)


![cursor-custom-provider Banner](assets/banner.png)

A lightweight, self-contained proxy that allows **Cursor IDE** users to integrate OpenAI-compatible AI providers and custom models, bypassing native IDE restrictions.

> **Please Note:** This tool does NOT provide free models. You must bring your own provider account and a valid API key. The proxy simply routes Cursor's requests to your chosen endpoint, bypassing Cursor's built-in model restrictions.

---

## Basalt + Tailscale Funnel Setup (Thinking Fix for Cursor)

When using **Override OpenAI Base URL** (BYOK), Cursor currently hides native `reasoning_content` / `<think>` panels and omits `reasoning_effort` from outgoing requests. This proxy wraps **Basalt** (port `18080`) on port `18081` to make thinking visible and controllable inside Cursor while leaving Basalt's native UI and endpoints untouched at `/`.

### Proxy Flow (`Basalt <-> cursor-custom-provider`)

```text
Internet / Cursor / Browser
            │
            ▼
  Tailscale Funnel (HTTPS :443)
   ├── /                        ──► http://127.0.0.1:18080  (Basalt native UI & API)
   └── /cursor-custom-provider  ──► http://127.0.0.1:18081  (cursor-custom-provider proxy)
                                              │
          ┌───────────────────────────────────┘
          ▼
  Request pipeline (18081 -> 18080):
   1. Validate Authorization: Bearer <proxy_secret> + rate limit
   2. Normalize path (strips optional /cursor-custom-provider prefix)
   3. Translate model ID (strips optional model_prefix, e.g. local-qwen4 -> qwen4)
   4. Strip prior proxy-injected thinking blocks from assistant history
   5. Inject default_reasoning_effort (e.g. "high") if client omitted thinking controls
   6. Forward POST /v1/chat/completions to Basalt (http://127.0.0.1:18080/v1)
          │
          ▼
  Response pipeline (18080 -> 18081 -> Cursor):
   1. Read SSE chunks from Basalt (delta.reasoning_content + delta.content + tool_calls)
   2. Fold reasoning_content into delta.content using reasoning_display mode
      (default: details_blockquote -> <details><summary>Thinking</summary> + > blockquote)
   3. Auto-close </details> cleanly before content, tool_calls, finish_reason, or [DONE]
   4. Stream chunked SSE directly to Cursor with TCP_NODELAY & no buffering
```

### How to Start

1. **Start Basalt** on port `18080` (default via Basalt Manager or `serve.server --port 18080`).

2. **Create / edit `config.json`** (from `config.json.example`):

   ```json
   {
     "port": 18081,
     "target_base_url": "http://127.0.0.1:18080/v1",
     "api_key": "<YOUR_BASALT_API_KEY>",
     "model_prefix": "local-",
     "tunnel_provider": "none",
     "public_url": "https://<your-host>.ts.net",
     "ngrok_authtoken": "",
     "ngrok_domain": "",
     "proxy_secret": "<YOUR_BASALT_API_KEY_OR_CUSTOM_SECRET>",
     "rate_limit_per_min": 0,
     "reasoning_display": "details_blockquote",
     "default_reasoning_effort": "high",
     "path_prefix": "/cursor-custom-provider"
   }
   ```

   > Tip: Setting `proxy_secret` to the same key as Basalt lets you reuse one API key across both `/` (Basalt) and `/cursor-custom-provider` (proxy).

3. **Start the proxy** (port `18081`):

   - **Windows (PowerShell / CMD):**
     ```powershell
     python src/cursor_proxy.py
     ```
     Or double-click `scripts/run.bat`.
   - **macOS / Linux:**
     ```bash
     ./scripts/run.sh
     ```
   - **Validate config:**
     ```powershell
     python src/test.py
     ```

4. **Expose via Tailscale Funnel (one-time setup, persists in background):**

   ```powershell
   # Default: route everything to Basalt (18080)
   tailscale funnel --bg --https=443 --set-path=/ http://127.0.0.1:18080

   # Dedicated path: route Cursor proxy to port 18081
   tailscale funnel --bg --https=443 --set-path=/cursor-custom-provider http://127.0.0.1:18081

   # Verify active routes
   tailscale funnel status
   ```

5. **Configure Cursor (`Settings → Models → OpenAI API`):**

   - **Override OpenAI Base URL:** `https://<your-host>.ts.net/cursor-custom-provider/v1`
   - **OpenAI API Key:** your `proxy_secret`
   - **Custom Model:** `qwen4`, `inkling`, `mistral` (or with `local-` prefix, e.g. `local-qwen4`)

### Reasoning & Routing Options (`config.json` / Env Vars)

| Key | Env Var | Default | Description |
|---|---|---|---|
| `reasoning_display` | `REASONING_DISPLAY` | `details_blockquote` | How `reasoning_content` is rendered in Cursor: `details_blockquote` (collapsed `<details>` with dimmed `>` blockquote inside), `details_open` (expanded `<details open>` + `>`), `details` (plain `<details>`), `blockquote` (`> *Thinking...*` + `---`), `think_tags` (`<think>...</think>`), `plain` (raw text), or `none` (pass through untouched). |
| `default_reasoning_effort` | `DEFAULT_REASONING_EFFORT` | `""` | Injected as `reasoning_effort` (e.g. `high`, `xhigh`, `low`) only when the client omits thinking controls (`reasoning_effort`, `reasoning`, `enable_thinking`, `reasoning_budget`, and `chat_template_kwargs`). |
| `path_prefix` | `PATH_PREFIX` | `/cursor-custom-provider` | Optional URL path prefix stripped by the proxy so both `/v1/...` and `/cursor-custom-provider/v1/...` work. |
| `tunnel_provider` | `TUNNEL_PROVIDER` | `ngrok` | Set to `none` (or `direct`) when exposing the proxy via Tailscale Funnel, Caddy, or another reverse proxy. |

---

## What problem does this solve?

Cursor IDE has two main limitations when you want to use a custom provider (such as OpenRouter, Bynara, DeepSeek, etc.):

1.  **"Access to private networks is forbidden"** — Cursor blocks `localhost` / `127.0.0.1` as custom API endpoints. cursor-custom-provider spins up a public HTTPS tunnel so Cursor can reach the proxy.
2.  **"Model name is not valid"** — Cursor intercepts model names starting with `claude-` or `gpt-` and routes them to its native integrations. This proxy prefixes model names (e.g., `custom-claude-sonnet-4.6`) and translates them back before forwarding them to your provider.

---

## Before & After

### Without cursor-custom-provider
Trying to use `glm-5.2` directly in Cursor fails because Cursor intercepts the model name and routes it to its native integration:

![Without fix](assets/withoutfix.png)

### With cursor-custom-provider
Using the configured prefix (`nry-glm-5.2`) routes the request through your own provider and works correctly:

![With fix](assets/withfix.png)

The proxy translates `nry-glm-5.2` back to `glm-5.2` before forwarding it to your provider:

![Proxy log](assets/clifix.png)

> **Note:** The prefix is only needed for model names that Cursor intercepts or rejects natively (commonly `claude-*`, `gpt-*`, or `glm-*`). If a model already works directly with your provider in Cursor, you don't need to add the prefix.

---

## Features

-   🔌 **Zero external Python dependencies** — Uses only the standard library (`http.server`, `urllib`, `subprocess`).
-   🌐 **Stable public URL** — ngrok static domain support, so you configure Cursor once and never touch it again.
-   🔄 **Model-name translation** — Adds a custom prefix (e.g., `nry-`) to bypass Cursor's model validation.
-   🔒 **Proxy authentication** — A `proxy_secret` prevents anyone with the public URL from burning your API credits.
-   🛡️ **Per-IP rate limiting** — A token-bucket rate limit to blunt abuse if the URL leaks.
-   🎨 **Polished CLI** — ANSI banner, bordered panels, spinner, and colored request logs for a better user experience.

---

## How it works

The following diagram illustrates the request flow through cursor-custom-provider:

![Architecture Diagram](assets/architecture.png)

---

## Requirements

-   **Cursor Pro plan or higher** is required to use custom API keys / BYOK (Bring Your Own Key). The free tier does not expose the "Override OpenAI Base URL" option.
-   A **provider account** with an OpenAI-compatible endpoint and a valid API key.
-   Python 3.8 or newer.
-   An [ngrok](https://ngrok.com) account (free tier is enough) for a stable public URL, or fallback to Cloudflare / Pinggy.

---

## Quick Start

1.  **Clone the repository**

    ```bash
    git clone https://github.com/xFurti/cursor-custom-provider.git
    cd cursor-custom-provider
    ```

2.  **Copy the example config**

    ```bash
    cp config.json.example config.json
    ```

3.  **Edit `config.json`**

    ```json
    {
      "port": 8080,
      "target_base_url": "YOUR_PROVIDER_URL_BASE",
      "api_key": "YOUR_PROVIDER_API_KEY",
      "model_prefix": "custom-",
      "tunnel_provider": "ngrok",
      "ngrok_authtoken": "YOUR_NGROK_AUTHTOKEN",
      "ngrok_domain": "your-name.ngrok-free.app",
      "proxy_secret": "GENERATE_A_SECRET_RANDOM_HERE",
      "rate_limit_per_min": 30 //it  depends on your provider
    }
    ```

    | Key | Description |
    |---|---|
    | `port` | Local port the proxy listens on. |
    | `target_base_url` | Your provider's OpenAI-compatible base URL. |
    | `api_key` | Your provider's API key. |
    | `model_prefix` | Prefix added to model names in Cursor. Only required for models that Cursor intercepts natively (e.g. `claude-*`, `gpt-*`, `glm-*`). Models that already route correctly can be used without the prefix. |
    | `tunnel_provider` | `ngrok`, `cloudflare`, or `pinggy`. |
    | `ngrok_authtoken` | Your ngrok authtoken. |
    | `ngrok_domain` | A static domain claimed in your ngrok dashboard. |
    | `proxy_secret` | The secret Cursor must send as its "API Key". |
    | `rate_limit_per_min` | Max requests per minute per IP (`0` = unlimited). |

4.  **Run the proxy**

    -   **Windows**: double-click `scripts/run.bat` or run `python src/cursor_proxy.py`
    -   **macOS / Linux**:
        ```bash
        chmod +x scripts/run.sh
        ./scripts/run.sh
        ```
        Or run directly with `python src/cursor_proxy.py`.

5.  **Configure Cursor**

    1.  Open **Cursor Settings → Models**.
    2.  Enable **OpenAI API**.
    3.  In **API Key**, paste your `proxy_secret`.
    4.  Click **Override OpenAI Base URL** and paste the URL shown in the terminal (e.g., `https://your-name.ngrok-free.app/v1`).
    5.  Under **Models**, click **+ Add model** and type the model name with your prefix, e.g., `custom-claude-sonnet-4.6`.

---

## Tunnel Providers

### ngrok (recommended)

1.  Create a free account at [ngrok.com](https://ngrok.com).
2.  Copy your **authtoken** from the dashboard.
3.  Go to **Domains** and claim a free static domain (e.g., `your-name.ngrok-free.app`).
4.  Fill both values into `config.json`.

### Cloudflare (fallback)

Set `tunnel_provider` to `cloudflare`. The tool will download `cloudflared.exe` automatically on Windows. The URL changes on every restart, so you must update Cursor each time.

### Pinggy (fallback)

Set `tunnel_provider` to `pinggy`. Uses SSH reverse tunneling. Free sessions last 60 minutes.

---

## Security

-   **Always set `proxy_secret`**. The public tunnel URL can be guessed or leaked; the secret ensures only Cursor can send requests through your proxy.
-   The proxy validates the `Authorization: Bearer <proxy_secret>` header on every request.
-   Client-facing errors are generic; full details are written only to `logs/proxy_log.txt`.

---

## ⚠️ Disclaimer

-   This tool is provided **as-is** for educational and personal use.
-   Bypassing Cursor's model routing may violate Cursor's Terms of Service. Use at your own risk.
-   The authors are not responsible for any account restrictions, API charges, or other issues arising from the use of this tool.

---

## License

This project is licensed under the [MIT License](LICENSE).
