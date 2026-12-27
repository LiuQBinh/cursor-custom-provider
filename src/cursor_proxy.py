import http.server
import hmac
import socket
import urllib.request
import urllib.error
import json
import sys
import os
import subprocess
import threading
import time
import re
import platform
import ui
import collections

# Paths relative to this script
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))  # src/
PROJECT_ROOT = os.path.dirname(SCRIPT_DIR)                # repository root
CONFIG_PATH = os.path.join(PROJECT_ROOT, "config.json")
LOGS_DIR = os.path.join(PROJECT_ROOT, "logs")
LOG_PATH = os.path.join(LOGS_DIR, "proxy_log.txt")


def get_arch():
    """Return 'arm64' or 'amd64' based on the current machine architecture."""
    machine = platform.machine().lower()
    if machine in ("arm64", "aarch64"):
        return "arm64"
    return "amd64"


def _set_executable(path):
    """Make a file executable on Unix-like systems."""
    if os.name != "nt" and os.path.exists(path):
        try:
            import stat
            st = os.stat(path)
            os.chmod(path, st.st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        except Exception:
            pass

# Load configuration
config = {}
if os.path.exists(CONFIG_PATH):
    try:
        with open(CONFIG_PATH, "r", encoding="utf-8") as f:
            config = json.load(f)
    except Exception as e:
        print(f"[Error] Unable to load config.json: {e}")
else:
    print("[Info] config.json not found. Default Bynara settings will be used.")

def cfg(key, env_name, default=""):
    """Prefer a non-empty environment variable over config.json."""
    env_val = os.environ.get(env_name)
    if env_val not in (None, ""):
        return env_val
    return config.get(key, default)

PORT = int(cfg("port", "PORT", 8080))
API_KEY = cfg("api_key", "API_KEY")
TARGET_BASE_URL = cfg("target_base_url", "TARGET_BASE_URL", "https://router.bynara.id/v1").rstrip("/")
MODEL_PREFIX = cfg("model_prefix", "MODEL_PREFIX", "nry-")
NGROK_AUTHTOKEN = cfg("ngrok_authtoken", "NGROK_AUTHTOKEN")
NGROK_DOMAIN = cfg("ngrok_domain", "NGROK_DOMAIN")
PROXY_SECRET = cfg("proxy_secret", "PROXY_SECRET")
RATE_LIMIT_PER_MIN = int(cfg("rate_limit_per_min", "RATE_LIMIT_PER_MIN", 0))
TUNNEL_PROVIDER = str(cfg("tunnel_provider", "TUNNEL_PROVIDER", "ngrok")).strip().lower()
PUBLIC_URL = str(cfg("public_url", "PUBLIC_URL", "")).strip().rstrip("/")
REASONING_DISPLAY = str(cfg("reasoning_display", "REASONING_DISPLAY", "details_code_open")).strip().lower()
DEFAULT_REASONING_EFFORT = str(cfg("default_reasoning_effort", "DEFAULT_REASONING_EFFORT", "")).strip().lower()
_raw_path_prefix = str(cfg("path_prefix", "PATH_PREFIX", "/cursor-custom-provider")).strip().strip("/")
PATH_PREFIX = f"/{_raw_path_prefix}" if _raw_path_prefix else ""

ssh_process = None
public_url = None
startup_spinner = None

ui.enable_ansi_windows()
ui.banner()

if not API_KEY:
    ui.log_line("API Key is not configured in config.json. Set it before starting.", "ERR")

if not PROXY_SECRET:
    ui.log_line("proxy_secret is not configured. The proxy will be reachable by anyone who knows the public URL.", "WARN")
    ui.log_line("Generate a secret and add it to config.json to protect access.", "WARN")
else:
    ui.box("SECURITY - READ THIS", [
        f"Proxy protected by secret ({len(PROXY_SECRET)} chars).",
        "",
        "In Cursor, paste this secret into the 'API Key' field:",
        PROXY_SECRET,
        "(Do NOT use 'dummy' or 'sk-dummy' — the request would be rejected.)",
    ], ui.RED)

# --- Rate limiting (token bucket per IP) ---
_rate_buckets = collections.defaultdict(lambda: {"tokens": 0.0, "last": 0.0})
_rate_lock = threading.Lock()

def rate_limit_check(client_ip):
    """Return True if the request is allowed, False if it exceeds the limit."""
    if RATE_LIMIT_PER_MIN <= 0:
        return True
    now = time.time()
    with _rate_lock:
        bucket = _rate_buckets[client_ip]
        if bucket["last"] == 0.0:
            bucket["tokens"] = float(RATE_LIMIT_PER_MIN)
            bucket["last"] = now
        # Refill proportionally to elapsed time
        elapsed = now - bucket["last"]
        bucket["tokens"] = min(float(RATE_LIMIT_PER_MIN), bucket["tokens"] + elapsed * (RATE_LIMIT_PER_MIN / 60.0))
        bucket["last"] = now
        if bucket["tokens"] < 1.0:
            return False
        bucket["tokens"] -= 1.0
        return True

def log_to_file(message):
    try:
        os.makedirs(LOGS_DIR, exist_ok=True)
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write(message + "\n")
    except Exception:
        pass

def ensure_ssh_key():
    home = os.path.expanduser("~")
    ssh_dir = os.path.join(home, ".ssh")
    key_files = ["id_rsa", "id_ed25519", "id_ecdsa", "id_dsa"]
    key_exists = False
    
    if os.path.exists(ssh_dir):
        try:
            for f in os.listdir(ssh_dir):
                if f in key_files:
                    key_exists = True
                    break
        except Exception:
            pass
            
    if not key_exists:
        ui.log_line("No SSH key found. Generating a local SSH key (required for Pinggy)...", "INFO")
        try:
            os.makedirs(ssh_dir, exist_ok=True)
            key_path = os.path.join(ssh_dir, "id_ed25519")
            cmd = ["ssh-keygen", "-t", "ed25519", "-N", "", "-f", key_path]
            subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True)
            ui.log_line("SSH key generated successfully.", "OK")
        except Exception as e:
            ui.log_line(f"Error generating SSH key: {e}", "ERR")

def ensure_cloudflared():
    # Check if cloudflared is in PATH
    try:
        cmd_check = "where" if os.name == "nt" else "which"
        res = subprocess.run([cmd_check, "cloudflared"], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        if res.returncode == 0:
            return "cloudflared"
    except Exception:
        pass

    # Check project folder
    bin_name = "cloudflared.exe" if os.name == "nt" else "cloudflared"
    bin_path = os.path.join(PROJECT_ROOT, bin_name)
    if os.path.exists(bin_path):
        return bin_path

    # Auto-download for the current platform/arch
    arch = get_arch()
    if os.name == "nt":
        platform_name = "windows"
    elif sys.platform == "darwin":
        platform_name = "darwin"
    else:
        platform_name = "linux"

    download_name = f"cloudflared-{platform_name}-{arch}"
    if os.name == "nt":
        download_name += ".exe"

    ui.log_line("cloudflared not found in PATH or project folder.", "INFO")
    ui.log_line("Downloading official Cloudflare binary...", "INFO")
    url = f"https://github.com/cloudflare/cloudflared/releases/latest/download/{download_name}"

    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=120) as response, open(bin_path, "wb") as out_file:
            total_size = int(response.headers.get('content-length', 0))
            downloaded = 0
            block_size = 1024 * 1024  # 1MB
            while True:
                buffer = response.read(block_size)
                if not buffer:
                    break
                downloaded += len(buffer)
                out_file.write(buffer)
                if total_size:
                    percent = int((downloaded / total_size) * 100)
                    sys.stdout.write(f"\r[Tunnel] Download: {percent}% ({downloaded // (1024*1024)}MB / {total_size // (1024*1024)}MB)")
                    sys.stdout.flush()
        _set_executable(bin_path)
        print("\n[Tunnel] Download completed successfully!")
        return bin_path
    except Exception as e:
        print(f"\n[Tunnel] Error downloading cloudflared: {e}")
        ui.log_line("Cloudflare Tunnel not found. On macOS/Linux install it via package manager (e.g. 'brew install cloudflared').", "ERR")
        return None

def ensure_ngrok():
    try:
        cmd_check = "where" if os.name == "nt" else "which"
        res = subprocess.run([cmd_check, "ngrok"], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        if res.returncode == 0:
            return "ngrok"
    except Exception:
        pass

    bin_name = "ngrok.exe" if os.name == "nt" else "ngrok"
    bin_path = os.path.join(PROJECT_ROOT, bin_name)
    if os.path.exists(bin_path):
        return bin_path

    ui.log_line("ngrok not found in PATH or project folder.", "INFO")
    ui.log_line("Downloading ngrok...", "INFO")

    arch = get_arch()
    if os.name == "nt":
        platform_name = "windows"
    elif sys.platform == "darwin":
        platform_name = "darwin"
    else:
        platform_name = "linux"

    url = f"https://bin.equinox.io/c/bNyj1mQVY4c/ngrok-v3-stable-{platform_name}-{arch}.zip"
    zip_path = os.path.join(PROJECT_ROOT, "ngrok.zip")

    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=120) as response, open(zip_path, "wb") as out_file:
            total_size = int(response.headers.get('content-length', 0))
            downloaded = 0
            block_size = 1024 * 1024
            while True:
                buffer = response.read(block_size)
                if not buffer:
                    break
                downloaded += len(buffer)
                out_file.write(buffer)
                if total_size:
                    percent = int((downloaded / total_size) * 100)
                    sys.stdout.write(f"\r[Tunnel] Download: {percent}%")
                    sys.stdout.flush()
        print("\n[Tunnel] Download completed. Extracting...")

        import zipfile
        with zipfile.ZipFile(zip_path, 'r') as zip_ref:
            zip_ref.extractall(PROJECT_ROOT)
        try:
            os.remove(zip_path)
        except Exception:
            pass
        _set_executable(bin_path)
        ui.log_line("ngrok extracted successfully.", "OK")
        return bin_path
    except Exception as e:
        ui.log_line(f"Error downloading ngrok: {e}", "ERR")
        return None

def _show_ready(url, provider_name):
    """Print the green 'ready' box and stop the spinner."""
    global startup_spinner
    if startup_spinner:
        startup_spinner.stop()
    ui.box("CURSOR PROXY READY", [
        f"Tunnel:  {provider_name}",
        f"URL:     {url}/v1",
        "",
        "In Cursor > Settings > Models > OpenAI API:",
        "  - Override OpenAI Base URL: paste the URL above",
        "  - API Key: paste your proxy_secret",
        "  - Add model: e.g. nry-claude-sonnet-4.6",
    ], ui.GREEN)
    log_to_file(f"[Tunnel] Tunnel active ({provider_name}): {url}")

def start_tunnel():
    global ssh_process, public_url, startup_spinner

    provider = TUNNEL_PROVIDER
    if provider in ("none", "direct", "ddns", "off"):
        public_url = PUBLIC_URL or f"http://127.0.0.1:{PORT}"
        _show_ready(public_url, "direct")
        return

    startup_spinner = ui.Spinner(f"Starting {provider} tunnel...")
    startup_spinner.start()
    
    if provider == "ngrok":
        if not NGROK_AUTHTOKEN:
            ui.log_line("ngrok_authtoken not configured in config.json. Falling back to Cloudflare quick tunnel...", "WARN")
            provider = "cloudflare"
        else:
            ngrok_path = ensure_ngrok()
            if not ngrok_path:
                ui.log_line("ngrok not available. Falling back to Cloudflare quick tunnel...", "WARN")
                provider = "cloudflare"
            else:
                try:
                    subprocess.run([ngrok_path, "config", "add-authtoken", NGROK_AUTHTOKEN],
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True)
                except Exception as e:
                    ui.log_line(f"Error configuring ngrok authtoken: {e}", "ERR")
                    provider = "cloudflare"
                else:
                    cmd = [ngrok_path, "http", str(PORT), "--log=stdout"]
                    if NGROK_DOMAIN:
                        cmd.extend(["--domain", NGROK_DOMAIN])
                        startup_spinner.update(f"Starting ngrok on {NGROK_DOMAIN}...")
                    else:
                        startup_spinner.update("Starting ngrok (temporary URL)...")
                    try:
                        ssh_process = subprocess.Popen(
                            cmd,
                            stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT,
                            stdin=subprocess.PIPE,
                            text=True,
                            bufsize=1
                        )
                        # If a static domain is configured, we already know the public URL.
                        if NGROK_DOMAIN:
                            public_url = f"https://{NGROK_DOMAIN}"
                            _show_ready(public_url, "ngrok")
                    except Exception as e:
                        ui.log_line(f"Error starting ngrok: {e}", "ERR")
                        ui.log_line("Falling back to Cloudflare quick tunnel...", "WARN")
                        provider = "cloudflare"

    if provider == "cloudflare":
        cf_path = ensure_cloudflared()
        if not cf_path:
            ui.log_line("Cloudflare not available. Falling back to Pinggy (60 min limit)...", "WARN")
            provider = "pinggy"
        else:
            startup_spinner.update("Starting Cloudflare tunnel...")
            cmd = [cf_path, "tunnel", "--url", f"http://localhost:{PORT}"]
            try:
                ssh_process = subprocess.Popen(
                    cmd,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,  # cloudflared writes logs to stderr
                    stdin=subprocess.PIPE,
                    text=True,
                    bufsize=1
                )
            except Exception as e:
                ui.log_line(f"Error starting cloudflared: {e}", "ERR")
                ui.log_line("Falling back to Pinggy...", "WARN")
                provider = "pinggy"

    if provider == "pinggy":
        ensure_ssh_key()
        startup_spinner.update("Starting Pinggy SSH tunnel (60 min limit)...")
        cmd = [
            "ssh", 
            "-p", "443", 
            "-o", "StrictHostKeyChecking=no", 
            "-o", "ServerAliveInterval=30",
            f"-R0:localhost:{PORT}", 
            "free@a.pinggy.io"
        ]
        try:
            ssh_process = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                stdin=subprocess.PIPE,
                text=True,
                bufsize=1
            )
        except Exception as e:
            ui.log_line(f"Error starting Pinggy SSH tunnel: {e}", "ERR")
            if startup_spinner:
                startup_spinner.stop()
            return

    def read_output():
        global public_url
        if provider == "cloudflare":
            url_regex = re.compile(r"https://[a-zA-Z0-9.-]+\.trycloudflare\.com")
        elif provider == "ngrok":
            url_regex = re.compile(r"https://[a-zA-Z0-9.-]+\.ngrok(?:-free)?\.(?:app|dev)")
        else:
            url_regex = re.compile(r"https?://[a-zA-Z0-9.-]+\.pinggy(?:-free)?\.link")
            
        while ssh_process.poll() is None:
            line = ssh_process.stdout.readline()
            if not line:
                break
            clean_line = line.strip()
            
            # Look for the generated public URL
            match = url_regex.search(line)
            if match and not public_url:
                found_url = match.group(0)
                if provider == "pinggy" and found_url.startswith("http://"):
                    public_url = "https://" + found_url[7:]
                else:
                    public_url = found_url
                _show_ready(public_url, provider)
            
            # Show tunnel logs until the URL is found (filter noise for Cloudflare)
            # Do not print to console while the spinner is active (avoids visual race)
            if not public_url and clean_line and not (startup_spinner and startup_spinner._active):
                if provider == "cloudflare":
                    if "trycloudflare.com" in clean_line or "quick tunnel" in clean_line:
                        ui.log_line(f"[Tunnel] {clean_line}", "INFO")
                else:
                    ui.log_line(f"[Tunnel] {clean_line}", "INFO")

    t = threading.Thread(target=read_output, daemon=True)
    t.start()

_INJECTED_THINKING_RE = re.compile(
    r"<details(?:\s+open)?>\s*<summary>(?:(?:<code>|<strong>)?(?:💭\s*)?Thinking(?:</code>|</strong>)?(?:\s*<code>reasoning</code>)?)</summary>\n\n.*?\n\n</details>(?:\s*---)?\s*|"
    r"<think>\n?.*?\n?</think>\s*|"
    r"> (?:\*\*`💭 Thinking`\*\*|\*Thinking\.\.\.\*)\n(?:>[^\n]*\n)*\s*---\s*",
    re.DOTALL,
)


def strip_injected_thinking(messages):
    """Remove proxy-injected thinking wrappers from prior assistant turns."""
    if not isinstance(messages, list):
        return
    for msg in messages:
        if not isinstance(msg, dict) or msg.get("role") != "assistant":
            continue
        content = msg.get("content")
        if isinstance(content, str):
            cleaned = _INJECTED_THINKING_RE.sub("", content)
            if cleaned != content:
                msg["content"] = cleaned
        elif isinstance(content, list):
            for part in content:
                if isinstance(part, dict) and part.get("type") == "text" and isinstance(part.get("text"), str):
                    cleaned = _INJECTED_THINKING_RE.sub("", part["text"])
                    if cleaned != part["text"]:
                        part["text"] = cleaned


def apply_default_reasoning_effort(body):
    """Inject default reasoning_effort when the client omits thinking controls."""
    if not DEFAULT_REASONING_EFFORT:
        return
    tpl_kw = body.get("chat_template_kwargs")
    tpl_has_thinking = isinstance(tpl_kw, dict) and any(
        k in tpl_kw for k in ("reasoning_effort", "enable_thinking", "thinking")
    )
    if (
        body.get("reasoning_effort") is None
        and body.get("reasoning") is None
        and body.get("enable_thinking") is None
        and body.get("reasoning_budget") is None
        and not tpl_has_thinking
    ):
        body["reasoning_effort"] = DEFAULT_REASONING_EFFORT


def _reasoning_wrappers(mode):
    if mode == "details_code_open":
        return "<details open><summary><code>💭 Thinking</code></summary>\n\n~~~~text\n", "\n~~~~\n\n</details>\n\n", "\n~~~~\n\n</details>"
    if mode == "details_code":
        return "<details><summary><code>💭 Thinking</code></summary>\n\n~~~~text\n", "\n~~~~\n\n</details>\n\n", "\n~~~~\n\n</details>"
    if mode == "details_badge":
        return "<details><summary><strong>💭 Thinking</strong> <code>reasoning</code></summary>\n\n> ", "\n\n</details>\n\n---\n\n", "\n\n</details>\n\n---"
    if mode == "callout":
        return "> **`💭 Thinking`**\n>\n> ", "\n\n---\n\n", "\n\n---"
    if mode == "details_blockquote":
        return "<details><summary>Thinking</summary>\n\n> ", "\n\n</details>\n\n", "\n\n</details>"
    if mode == "details_open":
        return "<details open><summary>Thinking</summary>\n\n> ", "\n\n</details>\n\n", "\n\n</details>"
    if mode == "details":
        return "<details><summary>Thinking</summary>\n\n", "\n\n</details>\n\n", "\n\n</details>"
    if mode == "think_tags":
        return "<think>\n", "\n</think>\n\n", "\n</think>"
    if mode == "blockquote":
        return "> *Thinking...*\n> ", "\n\n---\n\n", "\n\n---"
    return "", "\n\n", ""


def _format_reasoning_close(mode, state, before_content=True):
    """Build the closing wrapper for reasoning, including elapsed time on highlighted modes."""
    _, close_before_content, close_at_end = _reasoning_wrappers(mode)
    start = state.get("reasoning_start")
    elapsed = (time.monotonic() - start) if start is not None else None
    dur = f"Thought for {elapsed:.1f}s" if (elapsed is not None and elapsed >= 0.1) else ""
    tail = "\n\n" if before_content else ""
    if mode in ("details_code_open", "details_code"):
        if dur:
            return f"\n~~~~\n\n*{dur}*\n\n</details>{tail}"
        return f"\n~~~~\n\n</details>{tail}"
    if mode == "details_badge":
        if dur:
            return f"\n>\n> — *{dur}*\n\n</details>\n\n---{tail}"
        return f"\n\n</details>\n\n---{tail}"
    if mode == "callout":
        if dur:
            return f"\n>\n> — *{dur}*\n\n---{tail}"
        return f"\n\n---{tail}"
    return close_before_content if before_content else close_at_end


def fold_reasoning_into_content(obj, state, mode=None):
    """Copy reasoning tokens into content so Cursor paints them as they arrive."""
    mode = (mode or REASONING_DISPLAY or "details_code_open").lower()
    if obj.get("usage") is not None:
        state["usage"] = obj["usage"]
    choices = obj.get("choices")
    if not isinstance(choices, list):
        return
    open_tag, _, _ = _reasoning_wrappers(mode)
    for choice in choices:
        delta = choice.get("delta")
        message = choice.get("message")
        is_non_stream = not isinstance(delta, dict) and isinstance(message, dict)
        target = delta if isinstance(delta, dict) else message if isinstance(message, dict) else None
        if target is None:
            continue
        state.setdefault("delta_keys", set()).update(target.keys())
        if mode == "none":
            if target.get("reasoning_content"):
                state["reasoning_chars"] = state.get("reasoning_chars", 0) + len(target["reasoning_content"])
            elif target.get("reasoning"):
                state["reasoning_chars"] = state.get("reasoning_chars", 0) + len(target["reasoning"])
            if target.get("content"):
                state["content_chars"] = state.get("content_chars", 0) + len(target["content"])
            continue

        reasoning = target.pop("reasoning_content", None)
        if reasoning is None:
            reasoning = target.pop("reasoning", None)
        content = target.get("content") or ""
        pieces = []
        if reasoning:
            state["reasoning_chars"] = state.get("reasoning_chars", 0) + len(reasoning)
            if not state.get("in_reasoning"):
                if open_tag:
                    pieces.append(open_tag)
                state["in_reasoning"] = True
                if "reasoning_start" not in state and not is_non_stream:
                    state["reasoning_start"] = time.monotonic()
            if mode in ("blockquote", "callout", "details_badge", "details_blockquote", "details_open"):
                pieces.append(reasoning.replace("\n", "\n> "))
            elif mode in ("details_code", "details_code_open"):
                pieces.append(reasoning.replace("~~~~", "~~~ ~"))
            else:
                pieces.append(reasoning)
            state["saw_reasoning"] = True
        if content:
            state["content_chars"] = state.get("content_chars", 0) + len(content)
            if state.get("in_reasoning"):
                close_text = _format_reasoning_close(mode, state, before_content=True)
                if close_text:
                    pieces.append(close_text)
                state["in_reasoning"] = False
            pieces.append(content)
        elif is_non_stream and state.get("in_reasoning"):
            close_text = _format_reasoning_close(mode, state, before_content=False)
            if close_text:
                pieces.append(close_text)
            state["in_reasoning"] = False
        if pieces:
            target["content"] = "".join(pieces)


class ReasoningToThink:
    """Rewrite an OpenAI SSE stream so thinking tokens are visible to Cursor."""

    def __init__(self, mode=None):
        self.buf = b""
        self.mode = (mode or REASONING_DISPLAY or "details_code_open").lower()
        self.state = {"in_reasoning": False}

    def feed(self, chunk):
        self.buf += chunk
        out = bytearray()
        while True:
            nl = self.buf.find(b"\n")
            if nl < 0:
                break
            raw = self.buf[:nl]
            self.buf = self.buf[nl + 1:]
            ending = b"\r\n" if raw.endswith(b"\r") else b"\n"
            line = raw[:-1] if raw.endswith(b"\r") else raw
            out += self._line(line, ending)
        return bytes(out)

    def finish(self):
        out = bytearray()
        if self.buf:
            out += self._line(self.buf, b"\n")
            self.buf = b""
        return bytes(out)

    def _line(self, line, ending):
        stripped = line.strip()
        if not stripped:
            return ending
        if not stripped.startswith(b"data:"):
            return line + ending
        payload = stripped[5:].strip()
        if payload == b"[DONE]":
            if self.mode != "none" and self.state.get("in_reasoning"):
                close_at_end = _format_reasoning_close(self.mode, self.state, before_content=False)
                self.state["in_reasoning"] = False
                if close_at_end:
                    close_obj = {
                        "id": "",
                        "object": "chat.completion.chunk",
                        "created": 0,
                        "model": "",
                        "choices": [{"index": 0, "delta": {"content": close_at_end}, "finish_reason": None}],
                    }
                    prefix = b"data: " + json.dumps(close_obj, ensure_ascii=False).encode("utf-8") + ending + ending
                    return prefix + line + ending
            return line + ending
        try:
            obj = json.loads(payload.decode("utf-8"))
        except Exception:
            return line + ending
        if not isinstance(obj, dict):
            return line + ending

        prefix = b""
        if self.mode != "none" and self.state.get("in_reasoning"):
            choices = obj.get("choices")
            if isinstance(choices, list) and choices:
                ch0 = choices[0]
                delta = ch0.get("delta") if isinstance(ch0, dict) else None
                has_reasoning = isinstance(delta, dict) and bool(delta.get("reasoning_content") or delta.get("reasoning"))
                has_content = isinstance(delta, dict) and bool(delta.get("content"))
                has_tools = isinstance(delta, dict) and bool(delta.get("tool_calls"))
                has_finish = isinstance(ch0, dict) and ch0.get("finish_reason") is not None
                if not has_reasoning and not has_content and (has_tools or has_finish):
                    close_text = _format_reasoning_close(self.mode, self.state, before_content=has_tools)
                    self.state["in_reasoning"] = False
                    if close_text:
                        close_obj = {
                            "id": obj.get("id", ""),
                            "object": obj.get("object", "chat.completion.chunk"),
                            "created": obj.get("created", 0),
                            "model": obj.get("model", ""),
                            "choices": [{"index": 0, "delta": {"content": close_text}, "finish_reason": None}],
                        }
                        prefix = b"data: " + json.dumps(close_obj, ensure_ascii=False).encode("utf-8") + ending + ending

        fold_reasoning_into_content(obj, self.state, mode=self.mode)
        return prefix + b"data: " + json.dumps(obj, ensure_ascii=False).encode("utf-8") + ending


def cleanup():
    global ssh_process
    if ssh_process:
        ui.log_line("Closing tunnel...", "INFO")
        ssh_process.terminate()
        try:
            ssh_process.wait(timeout=3)
        except subprocess.TimeoutExpired:
            ssh_process.kill()
        ui.log_line("Tunnel closed.", "OK")

class ProxyHTTPServer(http.server.ThreadingHTTPServer):
    def handle_error(self, request, client_address):
        err = sys.exc_info()[1]
        if isinstance(err, (ConnectionResetError, BrokenPipeError, ConnectionAbortedError)):
            log_to_file(f"[Conn] {client_address[0]} closed the connection")
            return
        super().handle_error(request, client_address)


class BynaraProxyHandler(http.server.BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        message = "%s - - [%s] %s" % (self.address_string(), self.log_date_time_string(), format%args)
        log_to_file(message)

    def _write_chunk(self, data):
        if not data:
            return
        self.wfile.write(b"%X\r\n" % len(data))
        self.wfile.write(data)
        self.wfile.write(b"\r\n")
        self.wfile.flush()

    def _end_chunks(self):
        self.wfile.write(b"0\r\n\r\n")
        self.wfile.flush()

    def _send_json_error(self, status, public_message, log_detail=None):
        """Send a generic JSON error to the client; keep details in the log only."""
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(json.dumps({"error": {"message": public_message}}).encode('utf-8'))
        if log_detail:
            log_to_file(log_detail)

    def _check_access(self):
        """Validate secret and rate limit. Returns True if the request is allowed."""
        client_ip = self.client_address[0]

        # 1) Rate limit
        if not rate_limit_check(client_ip):
            log_to_file(f"[Auth] Rate limit exceeded for {client_ip}")
            self._send_json_error(429, "Too many requests", f"[Auth] 429 Rate limit for {client_ip}")
            return False

        # 2) Secret (if configured)
        if PROXY_SECRET:
            auth = self.headers.get("Authorization", "")
            token = ""
            if auth.lower().startswith("bearer "):
                token = auth[7:].strip()
            if not hmac.compare_digest(token, PROXY_SECRET):
                log_to_file(f"[Auth] Invalid secret from {client_ip}")
                self._send_json_error(401, "Unauthorized", f"[Auth] 401 Invalid secret from {client_ip}")
                return False
        return True

    def _normalized_path(self):
        path = self.path.split("?", 1)[0]
        if PATH_PREFIX and (path == PATH_PREFIX or path.startswith(PATH_PREFIX + "/")):
            path = path[len(PATH_PREFIX):] or "/"
        return path

    def do_OPTIONS(self):
        log_to_file(f"[OPTIONS] Request from {self.address_string()} for {self.path}")
        self.send_response(200)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "POST, GET, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization")
        self.end_headers()

    def do_GET(self):
        log_to_file(f"[GET] Request from {self.address_string()} for {self.path}")
        if not self._check_access():
            return
        req_path = self._normalized_path()
        if req_path in ("/models", "/models/", "/v1/models", "/v1/models/"):
            url = f"{TARGET_BASE_URL}/models"
            req = urllib.request.Request(
                url,
                headers={
                    "Authorization": f"Bearer {API_KEY}",
                    "Content-Type": "application/json"
                }
            )
            try:
                with urllib.request.urlopen(req, timeout=15) as response:
                    data = json.loads(response.read().decode())
                    # Apply the configured prefix to all models
                    if "data" in data and isinstance(data["data"], list):
                        for item in data["data"]:
                            if "id" in item and MODEL_PREFIX:
                                item["id"] = f"{MODEL_PREFIX}{item['id']}"
                    
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Access-Control-Allow-Origin", "*")
                    self.end_headers()
                    self.wfile.write(json.dumps(data).encode('utf-8'))
                    log_to_file("[GET] 200 Success")
            except Exception as e:
                self._send_json_error(500, "Proxy error", f"[GET] 500 Error: {e}")
        else:
            self.send_response(404)
            self.end_headers()
            self.wfile.write(b"Not Found")
            log_to_file(f"[GET] 404 Not Found for path: {self.path}")

    def do_POST(self):
        log_to_file(f"[POST] Request from {self.address_string()} for {self.path}")
        if not self._check_access():
            return
        req_path = self._normalized_path()
        if req_path in ("/chat/completions", "/chat/completions/", "/v1/chat/completions", "/v1/chat/completions/"):
            content_length = int(self.headers.get('Content-Length', 0))
            post_data = self.rfile.read(content_length)
            
            try:
                body = json.loads(post_data.decode('utf-8'))
            except Exception as e:
                self._send_json_error(400, "Invalid JSON", f"[POST] 400 Invalid JSON: {e}")
                return

            original_model = body.get("model", "")
            # Strip the prefix before forwarding the request
            translated_model = original_model
            if MODEL_PREFIX and original_model.startswith(MODEL_PREFIX):
                translated_model = original_model[len(MODEL_PREFIX):]
            
            body["model"] = translated_model
            strip_injected_thinking(body.get("messages"))
            apply_default_reasoning_effort(body)
            req_meta = {
                "keys": sorted(body.keys()),
                "stream": body.get("stream"),
                "reasoning_effort": body.get("reasoning_effort"),
                "reasoning": body.get("reasoning"),
                "reasoning_budget": body.get("reasoning_budget"),
                "enable_thinking": body.get("enable_thinking"),
                "chat_template_kwargs": body.get("chat_template_kwargs"),
                "tools": len(body.get("tools") or []),
                "messages": len(body.get("messages") or []),
            }
            log_to_file(f"[Proxy] Forwarding request: {original_model} -> {translated_model}")
            log_to_file(f"[Debug] req={json.dumps(req_meta, ensure_ascii=False)}")

            req_data = json.dumps(body).encode('utf-8')
            req = urllib.request.Request(
                f"{TARGET_BASE_URL}/chat/completions",
                data=req_data,
                headers={
                    "Authorization": f"Bearer {API_KEY}",
                    "Content-Type": "application/json"
                },
                method="POST"
            )

            req_start = time.time()
            try:
                with urllib.request.urlopen(req, timeout=600) as response:
                    self.protocol_version = "HTTP/1.1"
                    try:
                        self.connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                    except Exception:
                        pass
                    self.send_response(response.status)
                    for header, value in response.getheaders():
                        if header.lower() in ("content-length", "transfer-encoding", "content-type"):
                            continue
                        self.send_header(header, value)
                    is_stream = bool(body.get("stream"))
                    self.send_header("Content-Type", "text/event-stream" if is_stream else "application/json")
                    self.send_header("Transfer-Encoding", "chunked")
                    self.send_header("Access-Control-Allow-Origin", "*")
                    self.send_header("Cache-Control", "no-cache")
                    self.send_header("X-Accel-Buffering", "no")
                    self.end_headers()

                    rewriter = ReasoningToThink() if is_stream else None
                    non_stream_state = {}
                    if rewriter:
                        while True:
                            chunk = response.read(1024)
                            if not chunk:
                                break
                            rewritten = rewriter.feed(chunk)
                            if rewritten:
                                self._write_chunk(rewritten)
                        tail = rewriter.finish()
                        if tail:
                            self._write_chunk(tail)
                        self._end_chunks()
                        stats = rewriter.state
                    else:
                        raw = response.read()
                        try:
                            obj = json.loads(raw.decode("utf-8"))
                            fold_reasoning_into_content(obj, non_stream_state)
                            raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
                        except Exception:
                            pass
                        self._write_chunk(raw)
                        self._end_chunks()
                        stats = non_stream_state
                    duration = time.time() - req_start
                    ui.log_request("POST", self.path, original_model, translated_model, response.status, duration)
                    log_to_file(
                        f"[Debug] resp reasoning_chars={stats.get('reasoning_chars', 0)} "
                        f"content_chars={stats.get('content_chars', 0)} "
                        f"delta_keys={sorted(stats.get('delta_keys', []))} "
                        f"usage={json.dumps(stats.get('usage'), ensure_ascii=False)}"
                    )
                    log_to_file(f"[POST] Streaming success for {translated_model}")
            except urllib.error.HTTPError as e:
                err_data = e.read()
                self.send_response(e.code)
                for header, value in e.getheaders():
                    if header.lower() in ("content-length", "transfer-encoding"):
                        continue
                    self.send_header(header, value)
                self.send_header("Access-Control-Allow-Origin", "*")
                self.end_headers()
                self.wfile.write(err_data)
                duration = time.time() - req_start
                ui.log_request("POST", self.path, original_model, translated_model, e.code, duration)
                log_to_file(f"[POST] HTTPError {e.code}: {err_data.decode('utf-8', errors='ignore')}")
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                log_to_file(f"[POST] Client closed connection for {translated_model}")
            except Exception as e:
                duration = time.time() - req_start
                ui.log_request("POST", self.path, original_model, translated_model, 500, duration)
                self._send_json_error(500, "Proxy error", f"[POST] Generic error: {e}")
        else:
            self.send_response(404)
            self.end_headers()
            self.wfile.write(b"Not Found")
            log_to_file(f"[POST] 404 Not Found for path: {self.path}")

def run():
    provider = TUNNEL_PROVIDER
    auth_status = "Enabled" if PROXY_SECRET else "DISABLED"
    ui.box("Configuration", [
        f"Port:            {PORT}",
        f"Tunnel:          {provider}",
        f"Public URL:      {PUBLIC_URL or '(tunnel)'}",
        f"Provider:        {TARGET_BASE_URL}",
        f"Model prefix:    {MODEL_PREFIX or '(none)'}",
        f"Path prefix:     {PATH_PREFIX or '(none)'}",
        f"Reasoning UI:    {REASONING_DISPLAY}",
        f"Default effort:  {DEFAULT_REASONING_EFFORT or '(provider default)'}",
        f"Authentication:  {auth_status}",
        f"Rate limit:      {RATE_LIMIT_PER_MIN if RATE_LIMIT_PER_MIN > 0 else 'unlimited'} req/min",
    ], ui.CYAN)
    start_tunnel()
    server_address = ('', PORT)
    # Threaded: cloudflared holds idle connections open, which blocks the
    # single-threaded HTTPServer and makes every later request hang.
    httpd = ProxyHTTPServer(server_address, BynaraProxyHandler)
    ui.log_line(f"Local proxy server started on http://localhost:{PORT}", "OK")
    ui.log_line("Press Ctrl+C to stop the program.", "INFO")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        if startup_spinner:
            startup_spinner.stop()
        ui.log_line("Shutting down server...", "INFO")
        httpd.server_close()
        cleanup()

if __name__ == '__main__':
    run()
