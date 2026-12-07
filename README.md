# Daily Spotters

Personal daily radiology spotter quiz.

- `scripts/build_daily.py` runs every morning on GitHub Actions (06:40 IST), pulls open-access cases
  (Europe PMC radiology case-report journals, Wikimedia Commons Radiopaedia category), asks Gemini Flash
  to reject unsuitable images and write a spoiler-free history, and writes `docs/data/today.json`.
- `docs/index.html` is the phone quiz page (GitHub Pages). Progress, review queue and stats live in the
  phone's browser storage.

Images are linked from their source, with licence and attribution shown on every card. For personal,
non-commercial education only.
