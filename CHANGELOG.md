# Changelog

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
