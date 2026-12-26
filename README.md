# AutoClip (Personal Fork — `bimoich/autoclip`)

Personal fork of **[zhouxiaoka/autoclip](https://github.com/zhouxiaoka/autoclip)** adding direct YouTube publishing, remote mobile access (PWA + Cloudflare Tunnel / Tailscale), and desktop frontend performance & navigation improvements.

For full installation guides, supported LLM/ASR providers, architecture, and upstream documentation, see the **[upstream repository](https://github.com/zhouxiaoka/autoclip)**.

---

## What's Added in This Fork

### 1. YouTube Direct Upload (Data API v3)
- Direct publishing gateway (`youtube_direct`) via Google OAuth 2.0 installed-app flow (loopback redirect + PKCE S256) — no third-party overseas gateway required; falls back to Zernio / Upload-Post when unconfigured.
- **Multi-channel support**: connect multiple YouTube channels under the same Google account and pick the target channel in Settings or per publish.
- **Resumable uploads**: 256 KB-aligned chunked uploads with `308 Resume Incomplete` recovery, live progress reporting, custom thumbnail upload (`thumbnails.set`), playlist insertion (`playlistItems.insert`), scheduled publishing (`publishAt` + `private`), and local daily quota guard (100 uploads/day, Pacific reset).
- Credentials stored locally in `<data_dir>/youtube_direct.json` (`0600`).

### 2. Remote Access & Mobile PWA
- Manage and publish clips from your phone while away from home (with your PC powered on and AutoClip Desktop running).
- **Settings → Application → Remote Access**:
  - Toggle Remote Access on/off, set your Public URL (e.g. Cloudflare Tunnel `https://autoclip.yourdomain.com` or Tailscale `tailscale serve`), and configure the fixed local port (default `8000`).
  - Auto-generated secret token (`<data_dir>/remote_access.json`, `0600`) with **Rotate Token**, **Copy pairing link**, and **QR Code** for 1-tap phone pairing (`POST /api/v1/auth/pair` sets an `HttpOnly` cookie for native video streaming/downloads).
  - Local desktop requests from `127.0.0.1` remain frictionless; remote requests are gated by `AUTOCLIP_ALLOWED_HOSTS` + `RemoteAuthMiddleware`.
- Installable **PWA** (`manifest.json` + mobile responsive layout for 390px–640px phone screens).

### 3. Smart Batch Schedule & Custom Clip Watermark
- **Rotating Time Slots**: Schedule clips across rotating local time slots (default `07:00, 10:00, 12:30, 15:30, 18:30, 21:00`, editable with `HH:MM` + duplicate validation) and choose a **Starting slot** offset per batch.
- **Per-Clip Overrides & Full Preflight**: Override individual clip timestamps inline (persisted across schedule changes, with 1-click Reset), validate every clip against platform lead-time/window rules, and surface a non-blocking warning when scheduling with `Only me` visibility.
- **YouTube Direct in Batch & Calendar**: Select the target YouTube channel directly in Smart Batch Schedule, with full Publish Calendar sync, cancel, and retry support for `youtube_direct`.
- **Custom Clip Watermark (Settings → Branding)**: Toggle `"Made with AutoClip"` off completely or replace it with custom text (e.g. your channel name) across rendered HTML clip templates.

### 4. Frontend UX & Performance Improvements
- **Collapsible Styles Library**: Collapsed by default on Home so **My projects** stays immediately visible above the fold.
- **Loading Spinners**: Clear `LoadingSpinner` feedback on cold boot, Project Detail loading, and lazy route transitions.
- **Sticky Back Navigation**: Always-reachable back button in the sticky top-left header across all sub-pages.
- **Scroll Position Retention**: Restores scroll position automatically when navigating back to previous pages (`useScrollRestoration`).
- **Performance Optimizations**:
  - Removed hidden full-video `<video>` thumbnail decoding & synchronous `localStorage` writes on Home (`ProjectCard.tsx`).
  - Removed global `dayjs` `zh-cn` locale override in `ProjectCard.tsx`.
  - Memoized `ProjectCard`, `EditorInspector`, `EditorTopbar`, and `HomePage` derived lists + targeted Zustand selectors.
  - Paused background pollers when the window is hidden (`document.hidden`).
  - Removed expensive full-viewport `backdrop-filter: blur` on dialog backdrops.

### 5. Fork CI Compatibility
- Updated `scripts/windows_upgrade_smoke.ps1` to fall back to `zhouxiaoka/autoclip` releases when the fork has no GitHub Releases yet.

---

## Building the Windows `.exe` from This Fork

Run the existing **Desktop Build** GitHub Action (`workflow_dispatch`) on branch `main`:
- **Build macOS arm64 DMG**: unchecked
- **Build Windows x64 installer**: checked
- **SignPath Windows signing policy**: `unsigned`

Download the resulting installer from the **`autoclip-desktop-windows-x64`** workflow artifact.

---

## Upstream

All core video clipping, AI analysis, ASR, templates, and desktop packaging belong to **[zhouxiaoka/autoclip](https://github.com/zhouxiaoka/autoclip)**.
