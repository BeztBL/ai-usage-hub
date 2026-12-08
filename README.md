# ⚡ AI Usage Hub

**Cross-platform (macOS · Windows · Linux) local token & API-equivalent cost dashboard for AI coding agents — zero extra token cost, zero third-party Python dependencies, 100% offline-first privacy.**

一款跨平台（**macOS · Windows · Linux**）原生轻量级 AI 编程用量看板：**0 额外 Token 消耗、0 第三方依赖**，实时解析本机日志并按 **OpenRouter 按日历史单价**统一统计六大 AI 编程工具的 Token 吞吐、缓存命中节省率与等效美元价值。

![AI Usage Hub Dark & Light Preview](assets/preview.png)

---

## ✨ Highlights / 核心特性

- **6-in-1 Multi-Agent Aggregation / 六大渠道统一聚合**
  - **Google Antigravity** (`~/.gemini/antigravity`)
  - **Claude Code** (`~/.claude` / `%APPDATA%\Claude` / `$XDG_CONFIG_HOME/claude`)
  - **OpenAI Codex** (`~/.codex` / `%APPDATA%\Codex`, `.jsonl.zst` rollouts + multi-account & API attribution)
  - **Gemini CLI** (`~/.gemini/tmp/*/chats`)
  - **DeepSeek Harness (`dsh`)** (`~/.dsh`)
  - **xAI Unified Billing CSV** (one-click CSV import with Grok & Imagine metering)
- **Daily Locked OpenRouter Pricing / 按日锁价系统**
  - Automatically syncs live OpenRouter model pricing every 15 minutes while running; locks historical daily rates in `price_history.sqlite3` so past spend never drifts when vendor prices change.
- **Persistent Anti-Deletion Ledger / 防删会话持久化账本**
  - Incrementally archives token steps into a local user-only directory (`0700` permissions), preserving lifetime totals even after old chat transcripts are cleaned up.
- **Native Experience on Every OS / 三端原生体验**
  - **macOS**: Native Cocoa + WKWebView menu bar app (`arm64` + `x86_64` Universal, MacBook notch-aware fallback window).
  - **Windows 10/11**: Zero-dependency Win32 System Tray icon (`ctypes` `Shell_NotifyIconW`) + compact chromeless Edge/Chrome `--app` window + windowless Startup autostart.
  - **Linux**: XDG desktop launcher + autostart + authenticated `127.0.0.1` loopback service.
- **Privacy & Bilingual UI / 隐私脱敏与中英双语**
  - Automatic email/account ID masking, optional `privacyMode` redacting conversation titles in HTML exports, and instant **中文 / English** switching.

---

## 🚀 Quick Start / 三平台安装指南

### 🍎 macOS (13.0+ · Apple Silicon & Intel Universal)

**Build & Install from Source (Recommended — 2s local compile, zero Gatekeeper warning / 推荐源码编译安装)：**
```bash
git clone https://github.com/BeztBL/ai-usage-hub.git
cd ai-usage-hub
sh install.sh
```
*(Requires Xcode Command Line Tools `xcode-select --install` and system Python 3.9+.)*

Or download `AIUsageHub-macOS-Universal.zip` from **Releases** and double-click `Install_AIUsageHub.command`.

---

### 🪟 Windows (10 / 11)

Requires [Python 3.9+](https://www.python.org/downloads/) (`winget install Python.Python.3.12`).

**Option A — Double-click Installer:**
Double-click **`Install_AIUsageHub_Windows.bat`** (copies program files to `%LOCALAPPDATA%\AIUsageHub\program`, creates Desktop & Start Menu shortcuts, and launches the Windows System Tray icon + standalone Edge/Chrome app window).

**Option B — PowerShell / Run Directly:**
```powershell
powershell -ExecutionPolicy Bypass -File .\scripts\windows\install.ps1
# Or run directly without installing:
python windows_app.py
```

---

### 🐧 Linux (x86_64 & ARM64)

Requires `python3` (3.9+):
```bash
sh install.sh
# Or run directly:
python3 linux_app.py
```
Installs to `${XDG_DATA_HOME:-~/.local/share}/AIUsageHub/program` and registers an application desktop launcher.

---

## ⚙️ CLI & Environment Variables / 命令行与环境变量

```bash
python3 engine.py --cli           # Print terminal usage summary table
python3 engine.py --html          # Export full HTML ledger report
python3 engine.py --sync-or       # Force refresh OpenRouter model pricing
```

- `AI_USAGE_HUB_DATA_DIR`: Custom storage directory for ledger and price SQLite DB.
- `AI_USAGE_HUB_OFFLINE=1`: Strictly disable OpenRouter price fetches (offline fallback pricing only).
- `AI_USAGE_HUB_PRIVACY=1`: Redact session prompt titles in exported HTML reports.

---

## 🗂 Repository Layout / 目录结构

- `Sources/main.m` — Native macOS Cocoa + WebKit menu bar & notch-aware popover host
- `desktop_app.py` / `win_tray.py` — Authenticated `127.0.0.1` loopback host & Win32 `ctypes` System Tray
- `engine.py` / `gemini_usage.py` — Incremental multi-agent transcript parser & daily price resolver
- `discovery.py` / `compat.py` — Three-OS path discovery, Python 3.9+ `zstd`/`TOML` fallbacks & file locks
- `dashboard.html` — Bilingual (`中文 / EN`) interactive heatmap, model breakdown & dark/light UI
- `scripts/{macos,windows,linux}/` — Platform installers & packaging helpers
- `tests/` — Isolated cross-platform regression test suite

## 📄 License

[MIT](LICENSE)
