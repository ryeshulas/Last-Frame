# Changelog

## 1.7.0 — 2026-12-23
- **Size buttons (S / M / L)** next to the frame controls: Small is the previous size (~3 per row), Medium ~2 per row, Large one full-width frame per row (shown at full resolution). Remembered like the other settings

## 1.6.0 — 2026-12-23
- **First or last frames:** a First / Last switch next to the frame count. Each upload now captures both the first 12 and last 12 frames, so switching is instant — including for History entries processed from now on (older ones only have last frames)
- The choice is remembered on the server, like the frame count
- Frame labels, the FIRST/LAST tag, downloads, ZIPs and download counts all follow the chosen side

## 1.5.0 — 2026-12-23
- **Frames to show** box under the drop area: pick 3–12 (blank = 5). It's saved on the server, so it sticks across browsers and devices until you change it
- The app now always extracts the last 12 frames, so changing the number instantly re-shows the current video — no re-upload needed (older videos have 10)
- `FRAME_COUNT` env var removed (replaced by the in-app setting)

## 1.4.1 — 2026-12-08
- **Fix:** videos that don't report a duration (common with browser/screen recordings, some WebM/MKV) could make frame extraction retry forever, pinning ~2 CPU cores. The search is now capped and falls back to one full decode.
- ffmpeg runs at lower priority (`nice`) and is limited to 2 threads by default (`FFMPEG_THREADS`); each run is stopped after 15 min (`FFMPEG_TIMEOUT`)

## 1.4.0 — 2026-12-05
- Each frame has its own **↓ Download** button (full-resolution PNG); download count badge moved next to the timestamp

## 1.3.1 — 2026-11-28
- Clear button is now a solid red button, same size and weight as Download

## 1.3.0 — 2026-11-28
- **Clear** button (or press `C`) removes the displayed frames from the screen; the video stays in History
- App version shown in the header (hover for the exact build) and on the PIN screen

## 1.2.0 — 2026-11-28
- Larger frame previews (≈3 per row on desktop), rendered at 1280px
- History is now a hidden slide-out drawer — open with the ☰ History button or `H`

## 1.1.0 — 2026-11-28
- PIN works as a stack-manager secret (e.g. Dockhand): compose passes `PIN: "${PIN}"`; `.env` is optional
- Also reads `PIN_FILE` / `/run/secrets/pin`; clearer startup errors for missing, masked or malformed PINs

## 1.0.0 — 2026-11-28
- Initial release: drag-and-drop upload, exact last-10-frame extraction, PNG/ZIP download, history with download tracking, 4-digit PIN with lockout
