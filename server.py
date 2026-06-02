import asyncio
import json
import re
import random
import os
from flask import Flask, request, jsonify
from playwright.async_api import async_playwright

app = Flask(__name__)

# ── Helpers ──────────────────────────────────────────────

def get_shortcode(url):
    match = re.search(r'/(reel|p)/([A-Za-z0-9_-]+)', url)
    return match.group(2) if match else None

def clean_url(url):
    return re.sub(r'\?.*$', '/', url.rstrip('/')) + '/'

def shortcode_to_media_id(shortcode):
    alphabet = 'ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_'
    media_id = 0
    for char in shortcode:
        media_id = media_id * 64 + alphabet.index(char)
    return media_id

# ── Core scraper (mirrors your Colab logic exactly) ──────

async def extract_metrics(page, context, url):
    result = {
        "url": url,
        "likes": None,
        "comments": None,
        "views": None,
        "status": "ok"
    }

    shortcode = get_shortcode(url)
    if not shortcode:
        result["status"] = "error: could not parse shortcode"
        return result

    clean = clean_url(url)
    media_id = shortcode_to_media_id(shortcode)

    # ── Step 1: Main page ──
    try:
        await page.goto(clean, wait_until="domcontentloaded", timeout=40000)
        await asyncio.sleep(4)

        scripts = await page.evaluate("""() => {
            return [...document.querySelectorAll('script')]
                .map(s => s.innerText)
                .filter(t => t.includes('like_count') || t.includes('comment_count'))
                .join('|||')
        }""")

        like_m    = re.search(r'"like_count"\s*:\s*(\d+)', scripts)
        comment_m = re.search(r'"comment_count"\s*:\s*(\d+)', scripts)
        if like_m:    result["likes"]    = int(like_m.group(1))
        if comment_m: result["comments"] = int(comment_m.group(1))

        view_m = (re.search(r'"play_count"\s*:\s*(\d+)', scripts) or
                  re.search(r'"video_view_count"\s*:\s*(\d+)', scripts))
        if view_m:
            result["views"] = int(view_m.group(1))

        if result["comments"] is None:
            meta = await page.evaluate("""() => {
                const d = document.querySelector('meta[name="description"]');
                return d ? d.getAttribute('content') : '';
            }""")
            m = re.search(r'([\d,]+)\s+comments?', meta, re.I)
            if m:
                result["comments"] = int(m.group(1).replace(',', ''))

    except Exception as e:
        result["status"] = f"error: {e}"

    # ── Step 2: Internal API with media_id ──
    if result["views"] is None:
        try:
            api_page = await context.new_page()
            await api_page.goto(
                f"https://i.instagram.com/api/v1/media/{media_id}/info/",
                wait_until="domcontentloaded",
                timeout=20000
            )
            await asyncio.sleep(2)
            content = await api_page.content()

            view_m    = (re.search(r'"play_count"\s*:\s*(\d+)', content) or
                         re.search(r'"video_view_count"\s*:\s*(\d+)', content))
            like_m    = re.search(r'"like_count"\s*:\s*(\d+)', content)
            comment_m = re.search(r'"comment_count"\s*:\s*(\d+)', content)

            if view_m: result["views"] = int(view_m.group(1))
            if like_m and result["likes"] is None:
                result["likes"] = int(like_m.group(1))
            if comment_m and result["comments"] is None:
                result["comments"] = int(comment_m.group(1))

            await api_page.close()
        except Exception as e:
            print(f"[api error]: {e}")

    # ── Step 3: GraphQL fallback ──
    if result["views"] is None:
        try:
            gql_page = await context.new_page()
            await gql_page.set_extra_http_headers({
                "X-IG-App-ID": "936619743392459",
                "X-Requested-With": "XMLHttpRequest",
                "Accept": "application/json",
            })
            variables = json.dumps({"shortcode": shortcode})
            gql_url = (
                f"https://www.instagram.com/graphql/query/"
                f"?query_hash=9f8827793ef34641b2fb195d4d41151c&variables={variables}"
            )
            await gql_page.goto(gql_url, wait_until="domcontentloaded", timeout=20000)
            await asyncio.sleep(2)
            content = await gql_page.content()

            view_m = (re.search(r'"play_count"\s*:\s*(\d+)', content) or
                      re.search(r'"video_view_count"\s*:\s*(\d+)', content))
            if view_m:
                result["views"] = int(view_m.group(1))

            await gql_page.close()
        except Exception as e:
            print(f"[graphql error]: {e}")

    return result


async def run_scraper(urls, session_id):
    cookies = [{
        "name": "sessionid",
        "value": session_id,
        "domain": ".instagram.com",
        "path": "/"
    }]

    results = []

    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        context = await browser.new_context(
            user_agent=(
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/120.0.0.0 Safari/537.36"
            ),
            viewport={"width": 1280, "height": 800},
            extra_http_headers={
                "Accept-Language": "en-US,en;q=0.9",
                "X-IG-App-ID": "936619743392459",
            }
        )
        await context.add_cookies(cookies)

        page = await context.new_page()
        await page.route(
            "**/*.{png,jpg,jpeg,gif,webp,woff,woff2}",
            lambda r: r.abort()
        )

        for url in urls:
            result = await extract_metrics(page, context, url)
            results.append(result)
            print(f"  → {url} | likes:{result['likes']} comments:{result['comments']} views:{result['views']}")
            await asyncio.sleep(random.uniform(2, 5))

        await browser.close()

    return results


# ── API Endpoint ─────────────────────────────────────────

@app.route("/fetch", methods=["POST"])
def fetch_metrics():
    """
    POST /fetch
    Body: { "session_id": "...", "urls": ["https://...", ...] }
    Returns: { "results": [ { url, likes, comments, views, status }, ... ] }
    """
    data = request.get_json()

    if not data:
        return jsonify({"error": "No JSON body"}), 400

    session_id = data.get("session_id", "").strip()
    urls = data.get("urls", [])

    if not session_id:
        return jsonify({"error": "session_id is required"}), 400
    if not urls or not isinstance(urls, list):
        return jsonify({"error": "urls must be a non-empty list"}), 400

    # Clean URLs
    urls = [u.strip() for u in urls if u.strip()]

    try:
        results = asyncio.run(run_scraper(urls, session_id))
        return jsonify({"results": results})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/health", methods=["GET"])
def health():
    return jsonify({"status": "ok"})


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 8080))
    app.run(host="0.0.0.0", port=port)
