# Instagram Event Scraper

Scrapes all posts and stories from any Instagram account you can view (public accounts or private accounts you follow). Extracts event metadata like dates, times, locations, and links.

Uses Playwright (real browser automation) to bypass Instagram's anti-bot detection.

## Setup

```bash
# Install dependencies
pip install -r requirements.txt

# Install browser
python -m playwright install chromium

# Configure credentials
cp config.example.py config.py
# Edit config.py with your Instagram username and password
```

## Usage

```bash
# Scrape all posts from an account
python scraper.py <username>

# Show the browser (needed for first login or 2FA)
python scraper.py <username> --headed

# Only posts from the last 30 days
python scraper.py <username> --days 30

# Posts only (skip stories)
python scraper.py <username> --posts-only

# Stories only (skip posts)
python scraper.py <username> --stories-only
```

## Output

Results are saved to `output/<username>/`:

- **`posts.json`** — structured JSON of every post with captions, URLs, dates, and media links
- **`posts_summary.txt`** — human-readable summary of all posts
- **`media/`** — downloaded images and videos

Posts containing events are automatically flagged with extracted metadata:
- Event type (Event, Application/Opportunity, Sale/Promotion)
- Dates and times mentioned
- Locations
- Links
- Requirements / deadlines

## How It Works

1. Logs into Instagram using Playwright (real Chromium browser)
2. Navigates to the target profile
3. Clicks through each post in the grid to extract captions and dates
4. Visits active stories and extracts text overlays
5. Runs event detection on every caption (keyword matching + date/time/location extraction)
6. Saves everything to a downloadable output folder

## Notes

- First run requires `--headed` to handle any login challenges or 2FA
- After the first login, the browser session is saved and reused automatically
- Instagram rate limits apply — the scraper adds random delays between requests
- Works with both public accounts and private accounts you follow
