"""Check YouTube, TikTok and a Facebook Page for new clips and post them to Discord.

Settings come from environment variables (GitHub repository secrets):
  DISCORD_WEBHOOK_URL   required. Discord channel webhook link.
  YOUTUBE_CHANNEL       optional. Channel link, @handle, or UC... channel id.
  TIKTOK_USERNAME       optional. TikTok username, with or without @.
  TIKTOK_RSS_URL        optional. Any RSS feed of the TikTok profile (overrides the default).
  FACEBOOK_PAGE_ID      optional. Numeric Page id.
  FACEBOOK_PAGE_TOKEN   optional. Long-lived Page access token.

Seen clip ids are kept in state.json. The first time a platform is checked,
its existing clips are only remembered, so old clips are never announced.
"""

import html as html_lib
import json
import os
import re
import subprocess
import sys
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

STATE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "state.json")
USER_AGENT = "Mozilla/5.0 (compatible; clip-alerts/1.0)"
MAX_REMEMBERED = 200


def fetch(url, data=None, headers=None):
    req = urllib.request.Request(url, data=data, headers={"User-Agent": USER_AGENT, **(headers or {})})
    with urllib.request.urlopen(req, timeout=30) as resp:
        return resp.read().decode("utf-8", errors="replace")


def env(name):
    return os.environ.get(name, "").strip()


# --- YouTube -----------------------------------------------------------------

def youtube_channel_id(value):
    if re.fullmatch(r"UC[\w-]{22}", value):
        return value
    m = re.search(r"/channel/(UC[\w-]{22})", value)
    if m:
        return m.group(1)
    if not value.startswith("http"):
        value = "https://www.youtube.com/" + (value if value.startswith("@") else "@" + value)
    page = fetch(value)
    m = re.search(r'"(?:channelId|externalId)":"(UC[\w-]{22})"', page)
    if not m:
        raise RuntimeError(f"could not find a YouTube channel id at {value}")
    return m.group(1)


def youtube_clips(channel):
    channel_id = youtube_channel_id(channel)
    xml = fetch(f"https://www.youtube.com/feeds/videos.xml?channel_id={channel_id}")
    ns = {"a": "http://www.w3.org/2005/Atom", "yt": "http://www.youtube.com/xml/schemas/2015"}
    clips = []
    for entry in ET.fromstring(xml).findall("a:entry", ns):
        video_id = entry.findtext("yt:videoId", namespaces=ns)
        title = entry.findtext("a:title", default="", namespaces=ns)
        link = entry.find("a:link", ns)
        url = link.get("href") if link is not None else f"https://www.youtube.com/watch?v={video_id}"
        clips.append({"id": video_id, "title": title, "url": url})
    return clips


# --- TikTok ------------------------------------------------------------------

def rss_clips(feed_url):
    root = ET.fromstring(fetch(feed_url))
    clips = []
    for item in root.iter("item"):
        url = (item.findtext("link") or "").strip()
        guid = (item.findtext("guid") or url).strip()
        clips.append({"id": guid, "title": (item.findtext("title") or "").strip(), "url": url})
    return clips


def tiktok_clips(username, feed_url):
    if feed_url:
        return rss_clips(feed_url)
    # TikTok has no official feed, so yt-dlp reads the public profile page.
    username = username.lstrip("@")
    out = subprocess.run(
        ["yt-dlp", "--flat-playlist", "--playlist-end", "10", "-J",
         f"https://www.tiktok.com/@{username}"],
        capture_output=True, text=True, timeout=120,
    )
    if out.returncode != 0:
        raise RuntimeError(out.stderr.strip().splitlines()[-1] if out.stderr.strip() else "yt-dlp failed")
    clips = []
    for entry in json.loads(out.stdout).get("entries") or []:
        video_id = str(entry.get("id") or "")
        url = entry.get("url") or f"https://www.tiktok.com/@{username}/video/{video_id}"
        if not url.startswith("http"):
            url = f"https://www.tiktok.com/@{username}/video/{video_id}"
        title = (entry.get("title") or entry.get("description") or "").split("\n")[0][:150]
        clips.append({"id": video_id, "title": title, "url": url})
    return clips


# --- Facebook Page -----------------------------------------------------------

def facebook_clips(page_id, token):
    # Reels and videos posted on the Page also show up as Page posts.
    params = urllib.parse.urlencode({
        "fields": "id,message,permalink_url",
        "limit": 10,
        "access_token": token,
    })
    data = json.loads(fetch(f"https://graph.facebook.com/v21.0/{page_id}/posts?{params}"))
    clips = []
    for post in data.get("data", []):
        url = post.get("permalink_url") or f"https://www.facebook.com/{post['id']}"
        text = post.get("message") or ""
        clips.append({"id": post["id"], "title": text.split("\n")[0][:150], "url": url})
    return clips


# --- Valorant ----------------------------------------------------------------

def strip_tags(html):
    return re.sub(r"\s+", " ", html_lib.unescape(re.sub(r"<[^>]+>", " ", html))).strip()


def valorant_matches(page_url="https://www.vlr.gg/matches"):
    """Every match on a vlr.gg match list, with its status (LIVE, Upcoming, Completed)."""
    page = fetch(page_url)
    starts = list(re.finditer(r'<a href="(/\d+/[^"]+)"[^>]*class="[^"]*\bmatch-item\b', page))
    matches = []
    for i, m in enumerate(starts):
        block = page[m.start():starts[i + 1].start() if i + 1 < len(starts) else len(page)]
        teams = [strip_tags(t) for t in re.findall(
            r'class="match-item-vs-team-name">(.*?)</div>\s*</div>', block, re.S)]
        scores = [strip_tags(x) for x in re.findall(
            r'class="match-item-vs-team-score[^"]*">(.*?)</div>', block, re.S)]
        winner = re.findall(r'class="match-item-vs-team( mod-winner)?\s*"', block)
        status = re.search(r'class="ml-status">\s*([^<]+)', block)
        event = re.search(r'class="match-item-event[^"]*">(.*?)</a>|class="match-item-event[^"]*">(.*)', block, re.S)
        event_text = strip_tags(next(g for g in event.groups() if g)) if event else ""
        series = re.search(r'class="match-item-event-series[^"]*">(.*?)</div>', block, re.S)
        series_text = strip_tags(series.group(1)) if series else ""
        if series_text and event_text.startswith(series_text):
            event_text = event_text[len(series_text):].strip()
        matches.append({
            "id": m.group(1),
            "url": "https://www.vlr.gg" + m.group(1),
            "teams": teams[:2],
            "scores": scores[:2],
            "winner": next((teams[j] for j, w in enumerate(winner[:2]) if w and j < len(teams)), ""),
            "status": status.group(1).strip() if status else "",
            "event": event_text,
            "series": series_text,
        })
    return matches


def event_matches(event, event_filter):
    """True when the event name contains the filter and none of the words in VALORANT_EVENT_EXCLUDE."""
    name = event.lower()
    excluded = [w.strip().lower() for w in env("VALORANT_EVENT_EXCLUDE").split(",") if w.strip()]
    return event_filter.lower() in name and not any(w in name for w in excluded)


def valorant_live(event_filter):
    return [
        {"id": m["id"], "url": m["url"], "teams": m["teams"], "event": m["event"], "series": m["series"]}
        for m in valorant_matches()
        if m["status"].upper() == "LIVE" and event_matches(m["event"], event_filter)
    ]


def valorant_results(event_filter):
    return [
        m for m in valorant_matches("https://www.vlr.gg/matches/results")
        if m["status"].lower() == "completed" and event_matches(m["event"], event_filter)
    ]


# --- Discord -----------------------------------------------------------------

def post(webhook, content):
    body = json.dumps({"content": content}).encode()
    fetch(webhook, data=body, headers={"Content-Type": "application/json"})


def announce(webhook, platform, clip):
    if platform == "Valorant":
        teams = " vs ".join(clip["teams"]) or "A match"
        where = " · ".join(x for x in (clip["event"], clip["series"]) if x)
        post(webhook, f"🔴 **LIVE NOW: {teams}**\n{where}\n<{clip['url']}>")
        return
    if platform == "Valorant result":
        a, b = (clip["teams"] + ["?", "?"])[:2]
        sa, sb = (clip["scores"] + ["", ""])[:2]
        where = " · ".join(x for x in (clip["event"], clip["series"]) if x)
        lines = [f"🏆 **FINAL: {a} {sa}–{sb} {b}**"]
        if clip["winner"]:
            lines.append(f"**{clip['winner']}** win!")
        post(webhook, "\n".join(lines + [where, f"<{clip['url']}>"]))
        return
    title = clip["title"] or "New clip"
    post(webhook, f"🎬 **New {platform} clip is up!**\n{title}\n{clip['url']}")


def announce_changelog(webhook, stories):
    lines = ["🌍 **New on Earth's Changelog**"]
    for story in stories:
        line = f"• {story['title']} <{story['url']}>"
        if len("\n".join(lines + [line])) > 1900:
            lines.append("…and more at <https://www.changelog.earth>")
            break
        lines.append(line)
    post(webhook, "\n".join(lines))


# --- Main --------------------------------------------------------------------

def load_state():
    try:
        with open(STATE_FILE) as f:
            return json.load(f)
    except FileNotFoundError:
        return {}


def save_state(state):
    with open(STATE_FILE, "w") as f:
        json.dump(state, f, indent=2, sort_keys=True)
        f.write("\n")


def main():
    webhook = env("DISCORD_WEBHOOK_URL")
    if not webhook:
        sys.exit("DISCORD_WEBHOOK_URL is not set")

    if env("SEND_TEST") == "true":
        announce(webhook, "test", {"title": "This is a test. Real clip alerts will look like this.", "url": "https://github.com/nowhere405/clip-alerts"})
        if env("VALORANT_WEBHOOK_URL"):
            announce(env("VALORANT_WEBHOOK_URL"), "Valorant", {
                "teams": ["Team A", "Team B"],
                "event": "This is a test. Real match alerts will look like this.",
                "series": "",
                "url": "https://www.vlr.gg/matches",
            })
            announce(env("VALORANT_WEBHOOK_URL"), "Valorant result", {
                "teams": ["Team A", "Team B"], "scores": ["2", "1"], "winner": "Team A",
                "event": "This is a test. Real results will look like this.",
                "series": "", "url": "https://www.vlr.gg/matches/results",
            })
        print("test message sent")
        return

    sources = []
    if env("YOUTUBE_CHANNEL"):
        sources.append(("YouTube", lambda: youtube_clips(env("YOUTUBE_CHANNEL"))))
    if env("TIKTOK_USERNAME") or env("TIKTOK_RSS_URL"):
        sources.append(("TikTok", lambda: tiktok_clips(env("TIKTOK_USERNAME"), env("TIKTOK_RSS_URL"))))
    if env("FACEBOOK_PAGE_ID") and env("FACEBOOK_PAGE_TOKEN"):
        sources.append(("Facebook", lambda: facebook_clips(env("FACEBOOK_PAGE_ID"), env("FACEBOOK_PAGE_TOKEN"))))
    if env("CHANGELOG_FEED"):
        sources.append(("Changelog", lambda: rss_clips(env("CHANGELOG_FEED"))))
    if env("VALORANT_EVENT"):
        sources.append(("Valorant", lambda: valorant_live(env("VALORANT_EVENT"))))
        sources.append(("Valorant result", lambda: valorant_results(env("VALORANT_EVENT"))))
    if not sources:
        sys.exit("No platforms are set up yet")

    state = load_state()
    failed = []
    for platform, get_clips in sources:
        try:
            clips = get_clips()
        except Exception as e:
            print(f"{platform}: check failed: {e}", file=sys.stderr)
            failed.append(platform)
            continue

        # Old clips are only remembered on a first run; live matches are news right away.
        first_run = platform not in state and platform != "Valorant"
        seen = state.setdefault(platform, [])
        new = []
        for c in clips:
            if c["id"] and c["id"] not in seen and c["id"] not in (n["id"] for n in new):
                new.append(c)
        # Feeds list newest first; announce oldest first so Discord reads in order.
        if platform == "Changelog" and new and not first_run:
            # A few stories land at once each day, so they go out as one message.
            announce_changelog(env("CHANGELOG_WEBHOOK_URL") or webhook, list(reversed(new)))
            print(f"Changelog: announced {len(new)} stories")
        for clip in reversed(new):
            if not first_run and platform != "Changelog":
                announce(env("VALORANT_WEBHOOK_URL") or webhook if platform.startswith("Valorant") else webhook, platform, clip)
                print(f"{platform}: announced {clip['url']}")
            seen.append(clip["id"])
        state[platform] = seen[-MAX_REMEMBERED:]
        print(f"{platform}: {len(clips)} clips checked, {0 if first_run else len(new)} new")

    # A daily change keeps the repo active so GitHub never pauses the schedule.
    state["last_run_day"] = time.strftime("%Y-%m-%d", time.gmtime())
    save_state(state)
    if failed and len(failed) == len(sources):
        sys.exit("Every platform check failed")


if __name__ == "__main__":
    main()
