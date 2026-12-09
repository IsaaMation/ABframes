from datetime import datetime, timezone
from html.parser import HTMLParser
import json
import os
import re
import secrets
import sys
import time
import urllib.parse
import urllib.request
import ssl

# -----------------------------------------------------------------------------
# SSL CONFIGURATION
# Give OpenCV's FFmpeg backend the system CA bundle while keeping TLS
# certificate verification enabled.
# -----------------------------------------------------------------------------
_ssl_paths = ssl.get_default_verify_paths()
_ca_candidates = [
    _ssl_paths.cafile,
    "/etc/ssl/certs/ca-certificates.crt",
    "/usr/lib/ssl/cert.pem",
    "/etc/pki/tls/certs/ca-bundle.crt",
]
_CA_BUNDLE = next(
    (
        candidate
        for candidate in _ca_candidates
        if candidate and os.path.isfile(candidate)
    ),
    None,
)

if _CA_BUNDLE:
    os.environ["OPENCV_FFMPEG_CAPTURE_OPTIONS"] = (
        f"ca_file;{_CA_BUNDLE}|tls_verify;1"
    )
    print(f"🔒 Configured OpenCV/FFmpeg to use trusted CA bundle: {_CA_BUNDLE}")
else:
    print(
        "⚠️ No system CA bundle found for OpenCV/FFmpeg; "
        "HTTPS video verification may fail."
    )

import cv2
from atproto import Client
from atproto.exceptions import AtProtocolError

# -----------------------------------------------------------------------------
# BLUESKY CONFIGURATION
# -----------------------------------------------------------------------------
HANDLE = "astroblastooc.bsky.social"
_raw_app_password = (
    os.getenv("BLUESKY_APP_PASSWORD")
    or os.getenv("BSKY_PASSWORD")
    or ""
)
APP_PASSWORD = _raw_app_password.strip()

# -----------------------------------------------------------------------------
# INTERNET ARCHIVE CONFIGURATION
# The Archive item contains 52 MPEG4 episode files: 26 in each season.
# The item also has H.264 IA derivatives ending in '.ia.mp4'; those are
# deliberately excluded so each episode appears only once in the random pool.
# -----------------------------------------------------------------------------
ARCHIVE_IDENTIFIER = "astroblast-series"
ARCHIVE_ITEM_PAGE = f"https://archive.org/details/{ARCHIVE_IDENTIFIER}"
ARCHIVE_DOWNLOAD_ROOT = f"https://archive.org/download/{ARCHIVE_IDENTIFIER}/"
SERIES_TITLE = "Astroblast!"

# Matches names such as:
# Astroblast! S1E01 Spic 'n' Span.mp4
EPISODE_FILENAME_RE = re.compile(
    r"^Astroblast!\s+S(?P<season>\d{1,2})E(?P<episode>\d{1,2})\s+"
    r"(?P<title>.+)\.mp4$",
    re.IGNORECASE,
)

# -----------------------------------------------------------------------------
# POSTING / LOCAL STATE
# -----------------------------------------------------------------------------
MAX_BYTES = 950_000
TARGET_ASPECT_RATIO = 16 / 9  # Width:height (16:9)
HISTORY_FILE = "random_frame_history.json"
HISTORY_LIMIT = 250
SESSION_FILE = "bsky_session.txt"
TEMP_IMG = "temp_frame.png"
REQUEST_TIMEOUT = 45
VIDEO_OPEN_ATTEMPTS = 3
BLUESKY_POST_ATTEMPTS = 3


class ArchiveLinkParser(HTMLParser):
    """Collect anchor hrefs from an Internet Archive item page or listing."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.hrefs = []

    def handle_starttag(self, tag, attrs):
        if tag.lower() != "a":
            return
        href = dict(attrs).get("href")
        if href:
            self.hrefs.append(href)


def request_text(url, timeout=REQUEST_TIMEOUT):
    request = urllib.request.Request(
        url,
        headers={
            "User-Agent": "Mozilla/5.0 (compatible; ABframesRandomBot/1.0)"
        },
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        charset = response.headers.get_content_charset() or "utf-8"
        return response.read().decode(charset, errors="replace")


def parse_episode_links(html, source_url):
    """Extract only the normal MPEG4 episode files, excluding .ia.mp4 copies."""
    parser = ArchiveLinkParser()
    parser.feed(html)

    episodes_by_key = {}
    for href in parser.hrefs:
        if href.startswith(("#", "?", "../", "./")):
            continue

        absolute_url = urllib.parse.urljoin(source_url, href)
        parsed = urllib.parse.urlsplit(absolute_url)
        filename = urllib.parse.unquote(parsed.path.rsplit("/", 1)[-1])

        if not filename.lower().endswith(".mp4"):
            continue
        if filename.lower().endswith(".ia.mp4"):
            continue

        match = EPISODE_FILENAME_RE.match(filename)
        if not match:
            continue

        season = int(match.group("season"))
        episode_number = int(match.group("episode"))
        title = match.group("title").strip().rstrip(".")

        # Construct the canonical Archive download URL from the original file
        # name. quote() safely encodes spaces, apostrophes and punctuation.
        encoded_filename = urllib.parse.quote(filename, safe="")
        video_url = ARCHIVE_DOWNLOAD_ROOT + encoded_filename
        key = (season, episode_number)

        episodes_by_key[key] = {
            "season": season,
            "episode": episode_number,
            "title": title,
            "filename": filename,
            "url": video_url,
        }

    return list(episodes_by_key.values())


def fetch_episode_catalog():
    """Read the Archive item page and discover the 52 MPEG4 episode files."""
    urls_to_try = [ARCHIVE_ITEM_PAGE, ARCHIVE_DOWNLOAD_ROOT]
    last_error = None

    for page_url in urls_to_try:
        print(f"📚 Reading Internet Archive listing: {page_url}")
        html = None

        for attempt in range(1, 4):
            try:
                html = request_text(page_url)
                break
            except Exception as exc:
                last_error = exc
                print(
                    f"⚠️ Archive listing attempt {attempt}/3 failed: {exc}"
                )
                if attempt < 3:
                    time.sleep(attempt * 4)

        if html is None:
            continue

        episodes = parse_episode_links(html, page_url)
        if episodes:
            episodes.sort(
                key=lambda item: (item["season"], item["episode"])
            )
            season_counts = {}
            for item in episodes:
                season_counts[item["season"]] = (
                    season_counts.get(item["season"], 0) + 1
                )
            for season in sorted(season_counts):
                print(
                    f"   Found {season_counts[season]} MPEG4 episode(s) "
                    f"in Season {season}."
                )
            return episodes

    raise RuntimeError(
        "Could not discover Astroblast MPEG4 episodes from Internet Archive. "
        "The item page or its file listing may have changed. "
        f"Last request error: {last_error}"
    )


def load_history():
    """Load recent episode/frame selections to reduce immediate repeats."""
    if not os.path.exists(HISTORY_FILE):
        return []

    try:
        with open(HISTORY_FILE, "r", encoding="utf-8") as history_file:
            data = json.load(history_file)
    except (OSError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"Could not read {HISTORY_FILE}: {exc}") from exc

    if not isinstance(data, dict) or not isinstance(data.get("recent"), list):
        raise RuntimeError(
            f"{HISTORY_FILE} has an unexpected format. Inspect it before "
            "replacing the posting history."
        )

    # ABframes was initially copied from the Felix project. Ignore any old
    # Felix entries in the copied history file so the two accounts remain
    # logically independent. The next successful Astroblast post will save
    # a clean Astroblast-only history.
    all_recent = data["recent"]
    astroblast_recent = [
        item
        for item in all_recent
        if isinstance(item, dict)
        and isinstance(item.get("filename"), str)
        and item["filename"].lower().startswith("astroblast!")
    ]
    ignored_count = len(all_recent) - len(astroblast_recent)
    if ignored_count:
        print(
            f"🧹 Ignoring {ignored_count} history record(s) from another show."
        )

    return astroblast_recent[-HISTORY_LIMIT:]


def save_history(history):
    """Write history atomically after a confirmed successful Bluesky post."""
    data = {
        "version": 1,
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "recent": history[-HISTORY_LIMIT:],
    }
    temporary_path = HISTORY_FILE + ".tmp"
    with open(temporary_path, "w", encoding="utf-8") as history_file:
        json.dump(data, history_file, ensure_ascii=False, indent=2)
        history_file.write("\n")
    os.replace(temporary_path, HISTORY_FILE)


def resolve_archive_url(url):
    """Resolve Archive.org's redirect to a storage endpoint when possible."""
    try:
        request = urllib.request.Request(
            url,
            method="HEAD",
            headers={"User-Agent": "Mozilla/5.0"},
        )
        with urllib.request.urlopen(request, timeout=25) as response:
            return response.url
    except Exception as exc:
        print(
            "⚠️ Could not pre-resolve Archive.org redirect; using the original "
            f"download URL: {exc}"
        )
        return url


def open_random_episode(episode):
    """Open a remote episode with FFmpeg and return its frame count."""
    stream_url = resolve_archive_url(episode["url"])
    print(f"🔗 Stream endpoint: {stream_url}")

    for attempt in range(1, VIDEO_OPEN_ATTEMPTS + 1):
        cap = cv2.VideoCapture(stream_url, cv2.CAP_FFMPEG)
        if cap.isOpened():
            total_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
            if total_frames > 0:
                print(f"📊 Video opened. Total frames: {total_frames:,}")
                return cap, total_frames
            cap.release()
            print("⚠️ Video opened, but OpenCV returned no frame count.")
        else:
            cap.release()
            print(
                f"⚠️ Video connection attempt {attempt}/"
                f"{VIDEO_OPEN_ATTEMPTS} failed."
            )

        if attempt < VIDEO_OPEN_ATTEMPTS:
            time.sleep(attempt * 4)

    raise RuntimeError(
        "Could not open the selected Astroblast episode or read its frame count."
    )


def choose_random_frame(episode, total_frames, recent_keys):
    """Choose a random frame, avoiding exact episode/frame repeats in history."""
    for _ in range(200):
        frame_index = secrets.randbelow(total_frames)
        selection_key = f"{episode['filename']}::{frame_index}"
        if selection_key not in recent_keys:
            return frame_index, selection_key

    # Fallback is extraordinarily unlikely with a history of only 250 entries.
    frame_index = secrets.randbelow(total_frames)
    selection_key = f"{episode['filename']}::{frame_index}"
    return frame_index, selection_key


def extract_frame(cap, frame_index):
    """Seek to a zero-based frame index and decode the selected frame."""
    seek_ok = cap.set(cv2.CAP_PROP_POS_FRAMES, frame_index)
    if not seek_ok:
        print(
            "⚠️ OpenCV did not confirm the seek; attempting to read the "
            "selected frame anyway."
        )

    success, frame = cap.read()
    if not success or frame is None:
        raise RuntimeError(
            f"Failed to extract selected frame {frame_index + 1:,}."
        )
    return frame


def crop_frame_to_aspect_ratio(frame):
    """Center-crop to 16:9 without stretching or distorting the image."""
    height, width = frame.shape[:2]
    current_ratio = width / height

    if current_ratio > TARGET_ASPECT_RATIO:
        # Too wide: crop the left and right edges.
        cropped_width = max(1, round(height * TARGET_ASPECT_RATIO))
        left = (width - cropped_width) // 2
        frame = frame[:, left:left + cropped_width]
    elif current_ratio < TARGET_ASPECT_RATIO:
        # Too tall: crop the top and bottom edges.
        cropped_height = max(1, round(width / TARGET_ASPECT_RATIO))
        top = (height - cropped_height) // 2
        frame = frame[top:top + cropped_height, :]

    cropped_height, cropped_width = frame.shape[:2]
    print(
        f"✂️ Center-cropped frame to 16:9: "
        f"{cropped_width}x{cropped_height}."
    )
    return frame


def write_compressed_frame(frame):
    """Save PNG and reduce dimensions until it fits the upload target."""
    write_ok = cv2.imwrite(
        TEMP_IMG,
        frame,
        [int(cv2.IMWRITE_PNG_COMPRESSION), 3],
    )
    if not write_ok:
        raise RuntimeError("OpenCV could not write the extracted frame image.")

    file_size = os.path.getsize(TEMP_IMG)
    scale_factor = 0.90

    while file_size > MAX_BYTES:
        original_height, original_width = frame.shape[:2]
        new_width = int(original_width * scale_factor)
        new_height = int(original_height * scale_factor)

        if new_width < 320 or new_height < 180:
            raise RuntimeError(
                f"Image remains too large ({file_size:,} bytes) even after "
                "resizing; refusing to create an excessively small image."
            )

        frame = cv2.resize(
            frame,
            (new_width, new_height),
            interpolation=cv2.INTER_AREA,
        )
        write_ok = cv2.imwrite(
            TEMP_IMG,
            frame,
            [int(cv2.IMWRITE_PNG_COMPRESSION), 4],
        )
        if not write_ok:
            raise RuntimeError("OpenCV could not write the resized frame image.")
        file_size = os.path.getsize(TEMP_IMG)

    print(f"🖼️ Prepared upload image: {file_size:,} bytes.")
    return file_size


def get_authenticated_client():
    """Resume a saved session if available; otherwise use this account's app password."""
    client = Client()

    if os.path.exists(SESSION_FILE):
        try:
            with open(SESSION_FILE, "r", encoding="utf-8") as session_file:
                session_string = session_file.read().strip()
            if session_string:
                print("🔑 Resuming saved Bluesky session...")
                client.login(session_string=session_string)
                with open(SESSION_FILE, "w", encoding="utf-8") as session_file:
                    session_file.write(client.export_session_string())
                return client
        except Exception as exc:
            print(
                "⚠️ Saved session could not be resumed; "
                f"logging in fresh: {exc}"
            )

    if not APP_PASSWORD:
        raise RuntimeError(
            "Bluesky app password is missing. Set the ABframes repository "
            "secret BLUESKY_APP_PASSWORD."
        )

    print("🔐 Performing fresh login with Bluesky App Password...")
    client.login(HANDLE, APP_PASSWORD)
    with open(SESSION_FILE, "w", encoding="utf-8") as session_file:
        session_file.write(client.export_session_string())
    return client


def make_post_text(episode, frame_index, total_frames):
    episode_code = f"S{episode['season']:02d}E{episode['episode']:02d}"
    return (
        "🎲 Random Frame\n"
        f"{SERIES_TITLE}\n"
        f"{episode_code} — {episode['title']}\n"
        f"Frame {frame_index + 1:,} of {total_frames:,}"
    )


def main():
    print(
        "🚀 Astroblast Random Frame execution started at "
        f"{datetime.now().strftime('%H:%M:%S')}"
    )

    if not APP_PASSWORD and not os.path.exists(SESSION_FILE):
        raise RuntimeError(
            "Bluesky app password is not configured. Add the secret "
            "BLUESKY_APP_PASSWORD to the ABframes repository."
        )

    print("🌐 Discovering Astroblast episodes from Internet Archive...")
    episodes = fetch_episode_catalog()
    print(f"📚 Episode library ready: {len(episodes)} MPEG4 episode(s).")

    if len(episodes) != 52:
        print(
            f"⚠️ Expected 52 MPEG4 episodes, but discovered {len(episodes)}. "
            "The current Archive listing may have changed."
        )

    history = load_history()
    recent_keys = {
        item.get("key")
        for item in history
        if isinstance(item, dict) and isinstance(item.get("key"), str)
    }

    # Every available episode has an equal chance of being selected.
    episode = secrets.choice(episodes)
    print(
        f"🎬 Selected episode: S{episode['season']:02d}E{episode['episode']:02d} "
        f"— {episode['title']}"
    )

    cap = None
    try:
        cap, total_frames = open_random_episode(episode)
        frame_index, selection_key = choose_random_frame(
            episode,
            total_frames,
            recent_keys,
        )
        print(
            f"🎲 Random frame selected: {frame_index + 1:,} / "
            f"{total_frames:,}"
        )

        frame = extract_frame(cap, frame_index)
        frame = crop_frame_to_aspect_ratio(frame)
        write_compressed_frame(frame)

        post_text = make_post_text(episode, frame_index, total_frames)
        with open(TEMP_IMG, "rb") as image_file:
            image_data = image_file.read()

        posted = False
        for attempt in range(1, BLUESKY_POST_ATTEMPTS + 1):
            try:
                client = get_authenticated_client()
                client.send_image(
                    text=post_text,
                    image=image_data,
                    image_alt=(
                        f"Astroblast!, season {episode['season']}, "
                        f"episode {episode['episode']}, frame {frame_index + 1:,}"
                    ),
                )
                posted = True
                print(
                    "🎯 SUCCESS: Posted random frame "
                    f"{frame_index + 1:,} from "
                    f"S{episode['season']:02d}E{episode['episode']:02d}."
                )
                break
            except AtProtocolError as exc:
                print(
                    f"⚠️ Bluesky API error (attempt {attempt}/"
                    f"{BLUESKY_POST_ATTEMPTS}): {exc}"
                )
                if attempt == BLUESKY_POST_ATTEMPTS:
                    raise
                wait_seconds = 15 * attempt
                print(f"⏳ Waiting {wait_seconds} seconds before retrying...")
                time.sleep(wait_seconds)

        if not posted:
            raise RuntimeError("Bluesky post did not complete successfully.")

        # Only record a frame after Bluesky confirms the post succeeded.
        history.append(
            {
                "key": selection_key,
                "season": episode["season"],
                "episode": episode["episode"],
                "title": episode["title"],
                "filename": episode["filename"],
                "frame_index": frame_index,
                "posted_at": datetime.now(timezone.utc).isoformat(),
            }
        )
        save_history(history)
        print(f"💾 Saved recent-post history to {HISTORY_FILE}.")

    finally:
        if cap is not None:
            cap.release()
        if os.path.exists(TEMP_IMG):
            try:
                os.remove(TEMP_IMG)
            except OSError as exc:
                print(f"⚠️ Could not remove temporary image: {exc}")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"❌ ERROR: {exc}")
        sys.exit(1)
