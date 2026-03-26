#!/usr/bin/env python3
"""
Instagram Event Scraper (Playwright-based)
==========================================
Uses a real browser to log in to Instagram, scrape posts and stories from a
target account (last 30 days), extract events / dates / opportunities, and
save everything to a downloadable output folder.

Usage:
    python scraper.py <target_username>
    python scraper.py <target_username> --posts-only
    python scraper.py <target_username> --headed   # show the browser

Outputs:  ./output/<target_username>/
"""

import argparse
import json
import os
import re
import sys
import time
import random
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

from playwright.sync_api import sync_playwright, TimeoutError as PwTimeout

from config import INSTAGRAM_USERNAME, INSTAGRAM_PASSWORD
from event_extractor import extract_events


# ── constants ──────────────────────────────────────────────────────────────────

STATE_FILE = Path(".browser-state.json")
BASE_URL = "https://www.instagram.com"

# Set by main() based on --days flag.  None means "all posts, no cutoff".
CUTOFF_DATE: datetime | None = None


def _ensure_dir(path: Path):
    path.mkdir(parents=True, exist_ok=True)


def _sleep(lo: float = 1.5, hi: float = 3.5):
    time.sleep(random.uniform(lo, hi))


# ── login ──────────────────────────────────────────────────────────────────────

def login(page):
    """Log in to Instagram via the real web UI."""
    page.goto(f"{BASE_URL}/accounts/login/", wait_until="domcontentloaded", timeout=30000)
    _sleep(3, 5)

    # Check if already logged in (redirected away from login)
    if "/accounts/login" not in page.url:
        print("[✓] Already logged in (session restored).")
        return

    # Dismiss cookie / consent dialogs — try multiple selectors
    for selector in [
        "button:has-text('Allow essential and optional cookies')",
        "button:has-text('Allow All Cookies')",
        "button:has-text('Allow all cookies')",
        "button:has-text('Accept All')",
        "button:has-text('Accept')",
        "button:has-text('Allow')",
        "button:has-text('Only allow essential cookies')",
    ]:
        try:
            btn = page.locator(selector)
            if btn.count() > 0:
                btn.first.click(timeout=3000)
                print("[…] Dismissed cookie dialog.")
                _sleep(2, 3)
                break
        except Exception:
            continue

    # Wait for login form — try multiple selectors since Instagram's form varies
    print(f"[…] Logging in as @{INSTAGRAM_USERNAME}…")

    # The login form uses aria-label or placeholder, not always name attributes
    username_selectors = [
        'input[name="username"]',
        'input[aria-label="Phone number, username, or email"]',
        'input[aria-label*="username"]',
        'input[aria-label*="email"]',
        'input[type="text"]',
    ]
    password_selectors = [
        'input[name="password"]',
        'input[aria-label="Password"]',
        'input[aria-label*="assword"]',
        'input[type="password"]',
    ]
    submit_selectors = [
        'button[type="submit"]',
        'button:has-text("Log in")',
        'button:has-text("Log In")',
    ]

    # Wait for any username input to appear
    username_input = None
    for sel in username_selectors:
        try:
            page.wait_for_selector(sel, state="visible", timeout=5000)
            username_input = page.locator(sel).first
            break
        except PwTimeout:
            continue

    if not username_input:
        debug_path = Path("debug_login_page.png")
        page.screenshot(path=str(debug_path))
        print(f"[!] Login form not found. Screenshot saved to {debug_path}")
        sys.exit(1)

    # Type credentials like a human
    username_input.click()
    _sleep(0.2, 0.5)
    username_input.type(INSTAGRAM_USERNAME, delay=50)
    _sleep(0.3, 0.6)

    # Find password field
    password_input = None
    for sel in password_selectors:
        loc = page.locator(sel)
        if loc.count() > 0:
            password_input = loc.first
            break

    password_input.click()
    _sleep(0.2, 0.4)
    password_input.type(INSTAGRAM_PASSWORD, delay=50)
    _sleep(0.5, 1)

    # Click login button — try multiple approaches
    clicked = False
    for sel in submit_selectors:
        try:
            loc = page.locator(sel)
            if loc.count() > 0 and loc.first.is_visible():
                loc.first.click(timeout=5000)
                clicked = True
                print("[…] Clicked login button.")
                break
        except Exception:
            continue

    if not clicked:
        # Fallback: press Enter in the password field
        print("[…] Submitting via Enter key…")
        password_input.press("Enter")

    _sleep(3, 5)

    # Wait for login to complete — poll instead of waiting for navigation event
    # (Instagram is an SPA and doesn't always trigger proper navigation events)
    print("[…] Waiting for login to complete…")
    logged_in = False
    for tick in range(60):  # up to ~120 seconds
        _sleep(2, 2.5)
        current_url = page.url
        if "/accounts/login" not in current_url:
            logged_in = True
            break
        # Check if there's an error message on the login page
        if tick == 10:
            page.screenshot(path="debug_after_login_click.png")
            print(f"[…] Still on login page after ~20s. Screenshot: debug_after_login_click.png")
            print(f"    URL: {current_url}")
            # Check for error messages
            try:
                error_el = page.locator('#slfErrorAlert, p[data-testid="login-error-message"], p[role="alert"]')
                if error_el.count() > 0:
                    err_text = error_el.first.inner_text(timeout=2000)
                    print(f"[!] Login error: {err_text}")
                    sys.exit(1)
            except Exception:
                pass
            print("[!] You may need to complete a challenge in the browser (--headed mode).")

    if not logged_in:
        page.screenshot(path="debug_login_failed.png")
        print("[!] Login timed out. Screenshot: debug_login_failed.png")
        print("    Try running with --headed to complete any challenges manually.")
        sys.exit(1)

    _sleep(2, 4)

    # Dismiss "Save login info?" or "Turn on notifications?" dialogs
    for _ in range(5):
        _sleep(1, 2)
        try:
            not_now = page.locator("button:has-text('Not Now'), button:has-text('Not now')")
            if not_now.count() > 0:
                not_now.first.click(timeout=3000)
        except Exception:
            break

    print("[✓] Logged in successfully.")


# ── post scraping ──────────────────────────────────────────────────────────────

def _extract_posts_from_api(page, target: str) -> list[dict]:
    """
    Use the browser's authenticated session to call Instagram's internal API
    and fetch post data in bulk (much faster than visiting each post page).
    """
    posts = []

    # Get CSRF token and other cookies from the browser context
    cookies = page.context.cookies()
    csrf = ""
    for c in cookies:
        if c["name"] == "csrftoken":
            csrf = c["value"]

    # First, get the user ID from the profile page
    user_id = page.evaluate("""() => {
        try {
            // Instagram stores user data in shared data or in the page's JS
            const scripts = document.querySelectorAll('script[type="application/ld+json"]');
            for (const s of scripts) {
                const d = JSON.parse(s.textContent);
                if (d.mainEntityofPage) return null;
            }
        } catch(e) {}
        // Try meta tag
        const meta = document.querySelector('meta[property="al:ios:url"]');
        if (meta) {
            const m = meta.content.match(/user\\?id=(\\d+)/);
            if (m) return m[1];
        }
        return null;
    }""")

    if not user_id:
        # Fallback: fetch from web profile info API via the browser
        try:
            resp = page.evaluate("""async (username) => {
                const r = await fetch('/api/v1/users/web_profile_info/?username=' + username, {
                    headers: {'X-Requested-With': 'XMLHttpRequest'}
                });
                const d = await r.json();
                return d.data?.user?.id || null;
            }""", target)
            user_id = resp
        except Exception:
            pass

    if not user_id:
        print("  [!] Could not determine user ID, falling back to page scraping…")
        return []

    print(f"  User ID: {user_id}")

    # Fetch posts via the graphql API (the same one the browser uses)
    end_cursor = ""
    has_next = True

    while has_next:
        try:
            result = page.evaluate("""async (args) => {
                const [userId, cursor] = args;
                const variables = JSON.stringify({
                    id: userId,
                    first: 12,
                    after: cursor
                });
                const url = '/graphql/query/?query_hash=e769aa130647d2571c27c44596cb1bd7&variables=' + encodeURIComponent(variables);
                const r = await fetch(url, {
                    headers: {'X-Requested-With': 'XMLHttpRequest'}
                });
                return await r.json();
            }""", [user_id, end_cursor])

            edges = (result.get("data", {})
                     .get("user", {})
                     .get("edge_owner_to_timeline_media", {})
                     .get("edges", []))
            page_info = (result.get("data", {})
                         .get("user", {})
                         .get("edge_owner_to_timeline_media", {})
                         .get("page_info", {}))

            for edge in edges:
                node = edge.get("node", {})
                ts = node.get("taken_at_timestamp", 0)
                post_date = datetime.fromtimestamp(ts, tz=timezone.utc)

                # Stop if older than cutoff (if set)
                if CUTOFF_DATE and post_date < CUTOFF_DATE:
                    has_next = False
                    break

                caption = ""
                caption_edges = (node.get("edge_media_to_caption", {})
                                 .get("edges", []))
                if caption_edges:
                    caption = caption_edges[0].get("node", {}).get("text", "")

                shortcode = node.get("shortcode", "")
                media_urls = []
                if node.get("is_video"):
                    media_urls.append(node.get("video_url", node.get("display_url", "")))
                else:
                    media_urls.append(node.get("display_url", ""))

                # Handle carousels
                sidecar = node.get("edge_sidecar_to_children", {}).get("edges", [])
                if sidecar:
                    media_urls = []
                    for sc in sidecar:
                        sn = sc.get("node", {})
                        if sn.get("is_video"):
                            media_urls.append(sn.get("video_url", sn.get("display_url", "")))
                        else:
                            media_urls.append(sn.get("display_url", ""))

                posts.append({
                    "caption": caption,
                    "post_date": post_date,
                    "post_url": f"{BASE_URL}/p/{shortcode}/",
                    "media_urls": media_urls,
                    "shortcode": shortcode,
                })

            has_next = has_next and page_info.get("has_next_page", False)
            end_cursor = page_info.get("end_cursor", "")

            _sleep(1.5, 3)

        except Exception as e:
            print(f"  [!] API fetch error: {e}")
            break

    return posts


def scrape_posts(page, target: str, output_dir: Path) -> list[dict]:
    """Fetch ALL posts and return them. Event metadata is added as a bonus."""
    cutoff_label = f"since {CUTOFF_DATE.strftime('%Y-%m-%d')}" if CUTOFF_DATE else "all posts"
    print(f"\n── Scraping posts from @{target} ({cutoff_label}) ──")

    # Navigate to profile first (needed for API context)
    page.goto(f"{BASE_URL}/{target}/", wait_until="domcontentloaded", timeout=30000)
    _sleep(3, 5)

    # Try API-based bulk fetch first
    post_data = _extract_posts_from_api(page, target)

    if not post_data:
        # Fallback: scrape post links from the grid and visit each one
        print("  [!] API fetch failed. Falling back to grid scraping (slower)…")
        post_data = _scrape_posts_from_grid(page, target)

    print(f"  Found {len(post_data)} posts to process.")

    all_posts = []
    media_dir = output_dir / "media" / "posts"
    _ensure_dir(media_dir)
    event_count = 0

    for idx, data in enumerate(post_data):
        shortcode = data.get("shortcode", f"post_{idx}")
        caption = data.get("caption", "")
        post_date = data["post_date"]
        post_url = data.get("post_url", "")
        media_urls = data.get("media_urls", [])

        # Download media
        for mi, murl in enumerate(media_urls):
            if not murl:
                continue
            try:
                ext = ".mp4" if "video" in murl else ".jpg"
                dest = media_dir / f"{shortcode}_{mi}{ext}"
                urllib.request.urlretrieve(murl, str(dest))
            except Exception:
                pass

        # Build the post record — every post gets saved
        post_record = {
            "shortcode": shortcode,
            "post_date": post_date.strftime("%Y-%m-%d %H:%M"),
            "post_url": post_url,
            "caption": caption,
            "media_urls": media_urls,
            "source": "post",
        }

        # Try to extract event info as bonus metadata
        found = extract_events(caption, post_date, post_url, media_urls)
        if found:
            event_count += 1
            ev = found[0]
            post_record["has_event"] = True
            post_record["event_type"] = ev.get("type", "")
            post_record["dates_mentioned"] = ev.get("dates_mentioned", [])
            post_record["times_mentioned"] = ev.get("times_mentioned", [])
            post_record["locations"] = ev.get("locations", [])
            post_record["links"] = ev.get("links", [])
            post_record["requirements"] = ev.get("requirements", [])
            post_record["keywords_matched"] = ev.get("keywords_matched", [])
            if ev.get("opens"):
                post_record["opens"] = ev["opens"]
            if ev.get("closes"):
                post_record["closes"] = ev["closes"]
            print(f"  [{idx+1}/{len(post_data)}] {shortcode} ({post_date.strftime('%Y-%m-%d')}) — EVENT: {ev['type']}")
        else:
            post_record["has_event"] = False
            print(f"  [{idx+1}/{len(post_data)}] {shortcode} ({post_date.strftime('%Y-%m-%d')})")

        all_posts.append(post_record)

    print(f"  Scraped {len(all_posts)} posts ({event_count} contain events).")
    return all_posts


def _scrape_posts_from_grid(page, target: str) -> list[dict]:
    """Fallback: click each post in the grid to get its data."""
    posts = []
    # Click first post in the grid
    try:
        first_post = page.locator(f'a[href*="/p/"]').first
        first_post.click(timeout=5000)
        _sleep(2, 3)
    except Exception:
        return posts

    for _ in range(1000):  # max 1000 posts
        # Extract from the post modal/overlay
        caption = ""
        try:
            # The caption is usually the longest h1 or the article's inner text
            h1s = page.locator('h1[dir="auto"]')
            best = ""
            for i in range(h1s.count()):
                try:
                    txt = h1s.nth(i).inner_text(timeout=2000)
                    if len(txt) > len(best):
                        best = txt
                except Exception:
                    continue
            if best:
                caption = best
            else:
                # Fallback to full article text
                article = page.locator('article').first
                if article.count() > 0:
                    caption = article.inner_text(timeout=5000)
        except Exception:
            pass

        post_date = datetime.now(timezone.utc)
        try:
            time_el = page.locator("time[datetime]").first
            dt_str = time_el.get_attribute("datetime", timeout=3000)
            if dt_str:
                post_date = datetime.fromisoformat(dt_str.replace("Z", "+00:00"))
        except Exception:
            pass

        if CUTOFF_DATE and post_date < CUTOFF_DATE:
            break

        shortcode = ""
        try:
            url = page.url
            m = re.search(r'/p/([^/]+)', url)
            if m:
                shortcode = m.group(1)
        except Exception:
            pass

        posts.append({
            "caption": caption,
            "post_date": post_date,
            "post_url": page.url,
            "media_urls": [],
            "shortcode": shortcode,
        })

        # Click "Next" arrow to go to next post
        try:
            next_btn = page.locator('button[aria-label="Next"], svg[aria-label="Next"]').first
            if next_btn.count() > 0:
                next_btn.click(timeout=3000)
                _sleep(1.5, 2.5)
            else:
                break
        except Exception:
            break

    # Close modal
    try:
        page.keyboard.press("Escape")
    except Exception:
        pass

    return posts


# ── story scraping ─────────────────────────────────────────────────────────────

def scrape_stories(page, target: str, output_dir: Path) -> list[dict]:
    """Open the target's story and scrape through each item."""
    print(f"\n── Scraping stories from @{target} ──")
    all_stories = []
    media_dir = output_dir / "media" / "stories"
    _ensure_dir(media_dir)

    # Go directly to the stories URL
    page.goto(f"{BASE_URL}/stories/{target}/", wait_until="domcontentloaded", timeout=30000)
    _sleep(4, 6)

    # Check if we're actually viewing stories
    if "/stories/" not in page.url:
        # Try navigating to profile and clicking story ring
        page.goto(f"{BASE_URL}/{target}/", wait_until="domcontentloaded", timeout=30000)
        _sleep(3, 4)
        try:
            # Look for the story ring (profile picture with gradient border)
            story_ring = page.locator(f'header a[href="/{target}/"] img, header canvas').first
            if story_ring.count() > 0:
                story_ring.click(timeout=5000)
                _sleep(3, 5)
        except Exception:
            pass

    if "/stories/" not in page.url:
        print("  No active stories found.")
        return all_stories

    # Take a screenshot to debug what the story viewer looks like
    page.screenshot(path=str(output_dir / "debug_story.png"))

    story_count = 0
    seen_urls = set()

    for _ in range(50):  # max 50 story items
        current_url = page.url
        if current_url in seen_urls:
            break  # looped back
        seen_urls.add(current_url)

        if "/stories/" not in current_url:
            break

        story_count += 1
        _sleep(1, 2)

        # Pause the story (press space or click pause button) to prevent auto-advance
        try:
            page.keyboard.press("Space")
        except Exception:
            pass

        # Extract ALL visible text from the story viewer
        caption = ""
        try:
            # The story viewer is typically in a section or div with role="dialog"
            # or role="presentation". Get text from visible elements.
            viewer_selectors = [
                'section[role="presentation"]',
                'div[role="dialog"]',
                'div[role="presentation"]',
            ]
            for vs in viewer_selectors:
                viewer = page.locator(vs).first
                if viewer.count() > 0:
                    caption = viewer.inner_text(timeout=3000)
                    if caption and len(caption) > 20:
                        break
        except Exception:
            pass

        # Also try to get any link stickers or overlays
        story_links = []
        try:
            link_els = page.locator('a[href*="l.instagram.com"], a[role="link"]')
            for i in range(link_els.count()):
                href = link_els.nth(i).get_attribute("href")
                if href:
                    story_links.append(href)
        except Exception:
            pass

        if story_links:
            caption += "\n" + "\n".join(story_links)

        # Extract date
        story_date = datetime.now(timezone.utc)
        try:
            time_el = page.locator("time[datetime]").first
            dt_str = time_el.get_attribute("datetime", timeout=3000)
            if dt_str:
                story_date = datetime.fromisoformat(dt_str.replace("Z", "+00:00"))
        except Exception:
            pass

        # Download story media
        try:
            video = page.locator("video source[src], video[src]").first
            if video.count() > 0:
                src = video.get_attribute("src") or ""
                if src and src.startswith("http"):
                    dest = media_dir / f"story_{story_count}.mp4"
                    urllib.request.urlretrieve(src, str(dest))
            else:
                img = page.locator('img[src*="cdninstagram"]')
                for i in range(img.count()):
                    src = img.nth(i).get_attribute("src")
                    if src and "150x150" not in src:  # skip tiny thumbnails
                        dest = media_dir / f"story_{story_count}.jpg"
                        urllib.request.urlretrieve(src, str(dest))
                        break
        except Exception:
            pass

        # Build story record — every story gets saved
        story_record = {
            "shortcode": f"story_{story_count}",
            "post_date": story_date.strftime("%Y-%m-%d %H:%M"),
            "post_url": current_url,
            "caption": caption,
            "media_urls": [],
            "source": "story",
            "has_event": False,
        }

        # Try to extract event info as bonus metadata
        found = extract_events(caption, story_date, media_urls=[])
        if found:
            ev = found[0]
            story_record["has_event"] = True
            story_record["event_type"] = ev.get("type", "")
            story_record["dates_mentioned"] = ev.get("dates_mentioned", [])
            story_record["times_mentioned"] = ev.get("times_mentioned", [])
            story_record["locations"] = ev.get("locations", [])
            story_record["links"] = ev.get("links", [])
            story_record["keywords_matched"] = ev.get("keywords_matched", [])
            print(f"  [EVENT] story #{story_count}")
        else:
            print(f"  [    ]  story #{story_count}")

        all_stories.append(story_record)

        # Advance to next story — click right side or press right arrow
        try:
            page.keyboard.press("ArrowRight")
        except Exception:
            break

        _sleep(1.5, 2.5)

    event_count = sum(1 for s in all_stories if s.get("has_event"))
    print(f"  Scanned {story_count} story item(s), {event_count} contain events.")
    return all_stories


# ── output ─────────────────────────────────────────────────────────────────────

def save_results(posts: list[dict], output_dir: Path, target: str):
    """Save all scraped posts as JSON and a human-readable summary."""
    # ── JSON (all data) ──
    json_path = output_dir / "posts.json"
    with open(json_path, "w") as f:
        json.dump(posts, f, indent=2, default=str)
    print(f"\n[✓] Saved {len(posts)} post(s) to {json_path}")

    # ── Human-readable summary ──
    txt_path = output_dir / "posts_summary.txt"
    event_count = sum(1 for p in posts if p.get("has_event"))
    with open(txt_path, "w") as f:
        f.write(f"All Posts from @{target}\n")
        f.write(f"Scraped on {datetime.now().strftime('%Y-%m-%d %H:%M')}\n")
        if CUTOFF_DATE:
            f.write(f"Covering posts since {CUTOFF_DATE.strftime('%Y-%m-%d')}\n")
        else:
            f.write(f"Covering all posts\n")
        f.write(f"Total: {len(posts)} posts  |  {event_count} contain event info\n")
        f.write("=" * 60 + "\n\n")

        if not posts:
            f.write("No posts found.\n")
        else:
            for i, p in enumerate(posts, 1):
                f.write(f"{'─' * 60}\n")
                if p.get("has_event"):
                    f.write(f"Post #{i}  ★ EVENT: {p.get('event_type','')}  (from {p.get('source','post')})\n")
                else:
                    f.write(f"Post #{i}  (from {p.get('source','post')})\n")
                f.write(f"{'─' * 60}\n")
                f.write(f"Posted:      {p['post_date']}\n")
                if p.get('post_url'):
                    f.write(f"Post URL:    {p['post_url']}\n")
                if p.get('shortcode'):
                    f.write(f"Shortcode:   {p['shortcode']}\n")

                # Caption
                caption = p.get("caption", "")
                if caption:
                    # Trim for readability but show the full text
                    f.write(f"\nCaption:\n  {caption}\n")
                else:
                    f.write(f"\nCaption:  (none)\n")

                # Event-specific metadata (if present)
                if p.get("has_event"):
                    if p.get('dates_mentioned'):
                        f.write(f"\nDates mentioned:  {', '.join(p['dates_mentioned'])}\n")
                    if p.get('opens'):
                        f.write(f"Opens:            {p['opens']}\n")
                    if p.get('closes'):
                        f.write(f"Closes/Deadline:  {p['closes']}\n")
                    if p.get('times_mentioned'):
                        f.write(f"Time(s):          {', '.join(p['times_mentioned'])}\n")
                    if p.get('locations'):
                        f.write(f"Location(s):      {', '.join(p['locations'])}\n")
                    if p.get('links'):
                        f.write(f"\nLinks:\n")
                        for url in p['links']:
                            f.write(f"  • {url}\n")
                    if p.get('requirements'):
                        f.write(f"\nRequirements / Details:\n")
                        for req in p['requirements']:
                            f.write(f"  • {req}\n")
                    if p.get('keywords_matched'):
                        f.write(f"\nKeywords matched: {', '.join(p['keywords_matched'])}\n")

                f.write("\n")

    print(f"[✓] Saved human-readable summary to {txt_path}")


# ── main ───────────────────────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(
        description="Scrape Instagram posts & stories for events and special dates."
    )
    parser.add_argument("target", help="Instagram username to scrape (without @)")
    parser.add_argument("--posts-only", action="store_true", help="Skip stories")
    parser.add_argument("--stories-only", action="store_true", help="Skip posts")
    parser.add_argument("--headed", action="store_true",
                        help="Show the browser window (useful for 2FA)")
    parser.add_argument("--days", type=int, default=0,
                        help="Only scrape posts from the last N days (0 = all posts, default)")
    args = parser.parse_args()

    # Set the global cutoff date
    global CUTOFF_DATE
    if args.days > 0:
        CUTOFF_DATE = datetime.now(timezone.utc) - timedelta(days=args.days)
        print(f"[…] Limiting to posts from the last {args.days} day(s).")
    else:
        CUTOFF_DATE = None
        print("[…] Scraping ALL posts (no date limit).")

    target = args.target.lstrip("@")
    output_dir = Path("output") / target
    _ensure_dir(output_dir)

    if not INSTAGRAM_USERNAME or not INSTAGRAM_PASSWORD:
        print("ERROR: Set INSTAGRAM_USERNAME and INSTAGRAM_PASSWORD in config.py")
        sys.exit(1)

    with sync_playwright() as pw:
        # Launch browser — reuse saved state if available
        browser = pw.chromium.launch(headless=not args.headed)
        context = browser.new_context(
            storage_state=str(STATE_FILE) if STATE_FILE.exists() else None,
            viewport={"width": 1280, "height": 900},
            user_agent=(
                "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/131.0.0.0 Safari/537.36"
            ),
        )
        page = context.new_page()

        # Login
        login(page)

        # Save browser state for next run
        context.storage_state(path=str(STATE_FILE))

        # Navigate to profile to verify access
        page.goto(f"{BASE_URL}/{target}/", wait_until="domcontentloaded", timeout=30000)
        _sleep(2, 3)

        # Check if profile loaded
        if "Page Not Found" in (page.title() or ""):
            print(f"ERROR: Profile @{target} not found.")
            browser.close()
            sys.exit(1)

        # Try to get profile name
        try:
            name_el = page.locator("header section span, header h2").first
            profile_name = name_el.inner_text(timeout=5000)
            print(f"\nTarget: @{target}  ({profile_name})")
        except Exception:
            print(f"\nTarget: @{target}")

        all_posts = []

        if not args.stories_only:
            all_posts.extend(scrape_posts(page, target, output_dir))

        if not args.posts_only:
            all_posts.extend(scrape_stories(page, target, output_dir))

        # Sort by post date (most recent first)
        all_posts.sort(key=lambda e: e["post_date"], reverse=True)

        save_results(all_posts, output_dir, target)

        # Save state again
        context.storage_state(path=str(STATE_FILE))
        browser.close()

    event_count = sum(1 for p in all_posts if p.get("has_event"))
    print(f"\n{'=' * 60}")
    print(f"Done! {len(all_posts)} total post(s) scraped ({event_count} contain events).")
    print(f"All output saved to:  {output_dir.resolve()}")
    print(f"{'=' * 60}")


if __name__ == "__main__":
    main()
