# /// script
# dependencies = ["pillow>=11"]
# ///
"""Render profile cards, README galleries, and full-list Markdown pages.

Cards and their source images live on cdn.akyonlabs.com, backed by the
akyonlabs-public-assets R2 bucket, not in git. Point a featured item's `image` at a
local file and the next render uploads it and stores its CDN URL. Uploads use
CLOUDFLARE_API_TOKEN, a repository secret in CI, or locally the token file
~/.config/akyonlabs/cloudflare-r2-token.
"""

from __future__ import annotations

import argparse
import hashlib
import html
import json
import mimetypes
import os
import re
import shutil
import signal
import subprocess
import tempfile
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from pathlib import Path

from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
DATA_PATH = ROOT / "data/profile.json"
TEMPLATE_PATH = ROOT / "templates/cards.html"
CSS_PATH = ROOT / "templates/cards.css"
README_START = "<!-- profile-cards:start -->"
README_END = "<!-- profile-cards:end -->"
R2_ACCOUNT = "24b962faa5fe5cb7bf6fd87a2fdcbace"
R2_BUCKET = "akyonlabs-public-assets"
CDN_URL = "https://cdn.akyonlabs.com"
GITHUB_MARKDOWN_WIDTH = 894
MARKDOWN_LINK_RE = re.compile(r"\[([^\]]+)\]\(([^)]+)\)")


def r2_token() -> str:
    """Return the Cloudflare API token from env or the local credential file.

    Returns:
        (str): Cloudflare API bearer token.
    """
    return (
        os.environ.get("CLOUDFLARE_API_TOKEN")
        or (Path.home() / ".config/akyonlabs/cloudflare-r2-token").read_text().strip()
    )


SECTIONS = {
    "open_source": {
        "title": "Open source",
        "accent": "#2f81f7",
        "output": "open-source",
        "page": "OPEN_SOURCE.md",
        "view": "View all open-source work",
        "introduction": "Packages, developer tools, research code, and applications I maintain or created.",
        "max_lines": 1,
    },
    "papers": {
        "title": "Research",
        "accent": "#00a6c8",
        "output": "research",
        "page": "PAPERS.md",
        "view": "View all papers",
        "introduction": "Published papers and preprints, listed with their verified venue and year.",
        "max_lines": 2,
    },
    "products": {
        "title": "Products",
        "accent": "#db5b75",
        "output": "products",
        "page": "PRODUCTS.md",
        "view": "View all products",
        "introduction": "Web products I have built and operate.",
        "max_lines": 1,
    },
    "talks": {
        "title": "Public speaking",
        "accent": "#d97706",
        "output": "talks",
        "page": "TALKS.md",
        "view": "View all talks",
        "introduction": "Completed panels, talks, and workshops with links to the original event posts.",
        "max_lines": 2,
    },
    "patents": {
        "title": "Patents",
        "accent": "#16a34a",
        "output": "patents",
        "page": "PATENTS.md",
        "view": "View all patents",
        "introduction": "Granted Turkish patents and PCT applications, linked to their public records.",
        "max_lines": 2,
    },
    "peer_review": {
        "title": "Peer review",
        "accent": "#7c3aed",
        "output": "peer-review",
        "page": "PEER_REVIEW.md",
        "view": "View all peer review",
        "introduction": "Journals I review manuscripts for, linked to their impact factor pages.",
        "max_lines": 2,
    },
    "media": {
        "title": "Media",
        "accent": "#0891b2",
        "output": "media",
        "page": "MEDIA.md",
        "view": "View all media coverage",
        "introduction": "News articles and interviews about my work, linked to the original sources.",
        "max_lines": 2,
    },
}

LAYOUTS = {
    "desktop": {"width": 280, "padding": 6, "media": 160, "content": 154},
    "mobile": {"width": 360, "padding": 8, "media": 210, "content": 184},
}

METRIC_LABELS = {
    "stars": "stars",
    "forks": "forks",
    "downloads_total": "downloads",
    "downloads_month": "downloads · month",
}


def card_label(section: str, item: dict) -> str:
    """Build the small category label shown above a card title.

    Args:
        section (str): Profile section key.
        item (dict): Card data.

    Returns:
        (str): Card label.
    """
    if section == "papers":
        return f"{item['venue']} · {item['year']}"
    if section == "patents":
        return f"{item['assignee']} · {item['year']}"
    if section in ("talks", "media"):
        return f"{item['venue']} · {item['date'][:4]}"
    if section == "peer_review":
        return item["publisher"]
    return item["kind"]


def card_stats(section: str, item: dict) -> list[str]:
    """Build the metric strings shown at the bottom of a card.

    Args:
        section (str): Profile section key.
        item (dict): Card data.

    Returns:
        (list[str]): Metric labels.
    """
    if section == "open_source":
        stats = []
        for key in item["card_metrics"]:
            value = item["metrics"][key]
            stats.append(
                f"{value:,} {METRIC_LABELS[key]}" if isinstance(value, int) else f"{value} {METRIC_LABELS[key]}"
            )
        return stats
    if section == "papers":
        citations = item["metrics"]["citations"]
        return [f"{citations:,} citation{'s' if citations != 1 else ''}"]
    if section == "patents":
        return [item["number"], item["status"]]
    if section in ("talks", "media"):
        return [date.fromisoformat(item["date"]).strftime("%b %Y")]
    if section == "peer_review":
        return [f"Impact factor {item['impact_factor']}", item["quartile"]]
    return ["Live web app"]


def render_card(section: str, item: dict) -> str:
    """Render one card as HTML.

    Args:
        section (str): Profile section key.
        item (dict): Card data.

    Returns:
        (str): Card HTML.
    """
    card_class = (
        "card page-top"
        if section in ("papers", "patents", "peer_review")
        else f"card {item['image_fit']}"
        if item.get("image_fit")
        else "card"
    )
    stats = "".join(f'<span class="stat">{html.escape(value)}</span>' for value in card_stats(section, item))
    return (
        f'<article class="{card_class}">'
        f'<div class="media"><img src="{item["image"]}" alt=""></div>'
        '<div class="content">'
        f'<p class="label">{html.escape(card_label(section, item))}</p>'
        f'<h2 class="title">{html.escape(item["name"])}</h2>'
        f'<p class="description">{html.escape(re.sub(r"\[([^]]+)]\([^)]+\)", r"\1", item.get("description", item.get("title", ""))))}</p>'
        f'<div class="stats">{stats}</div>'
        "</div></article>"
    )


def card_slug(value: str) -> str:
    """Convert a card name to a stable filename segment.

    Args:
        value (str): Display name to convert.

    Returns:
        (str): Lowercase hyphenated filename segment.
    """
    return re.sub(r"[^a-z0-9]+", "-", value.lower()).strip("-")


def chrome_path() -> str:
    """Find the Chrome executable used for deterministic screenshots.

    Returns:
        (str): Chrome executable path.
    """
    candidates = [
        os.environ.get("CHROME_PATH"),
        shutil.which("chrome"),
        shutil.which("google-chrome"),
        shutil.which("google-chrome-stable"),
        shutil.which("chromium"),
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    ]
    executable = next((path for path in candidates if path and Path(path).exists()), None)
    if not executable:
        raise FileNotFoundError("Chrome was not found; set CHROME_PATH")
    return executable


def _run_chrome(executable: str, args: list[str], *, capture_stdout: bool = False, timeout: int = 25) -> str:
    """Run headless Chrome with process-group timeout and retry protection.

    Args:
        executable (str): Chrome executable path.
        args (list[str]): Chrome flags and target URL.
        capture_stdout (bool): Whether to capture and return stdout.
        timeout (int): Per-attempt timeout in seconds.

    Returns:
        (str): Captured stdout when requested, otherwise an empty string.
    """
    command = [
        executable,
        "--headless=new",
        "--disable-gpu",
        "--disable-logging",
        "--hide-scrollbars",
        "--log-level=3",
        "--no-sandbox",
        "--password-store=basic",
        "--use-mock-keychain",
        "--force-device-scale-factor=1",
        *args,
    ]
    last_error: Exception | None = None
    for _ in range(3):
        proc = subprocess.Popen(
            command,
            stdout=subprocess.PIPE if capture_stdout else subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )
        try:
            stdout, stderr = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired as exc:
            os.killpg(proc.pid, signal.SIGKILL)
            proc.wait()
            last_error = exc
            continue
        if proc.returncode == 0:
            return stdout or ""
        last_error = subprocess.CalledProcessError(proc.returncode, command, output=stdout, stderr=stderr)
    raise RuntimeError(f"Chrome failed after 3 attempts: {last_error}") from last_error


def upload(path: Path) -> str:
    """Upload a file to the Akyon Labs CDN under its content hash.

    Args:
        path (Path): Local file to upload.

    Returns:
        (str): Public CDN URL of the file.
    """
    body = path.read_bytes()
    key = f"fcakyon/static/{hashlib.sha256(body).hexdigest()[:16]}/{path.name}"
    urllib.request.urlopen(
        urllib.request.Request(
            f"https://api.cloudflare.com/client/v4/accounts/{R2_ACCOUNT}/r2/buckets/{R2_BUCKET}/objects/{key}",
            data=body,
            method="PUT",
            headers={
                "Authorization": f"Bearer {r2_token()}",
                "Content-Type": mimetypes.guess_type(path)[0],
                "Cache-Control": "public, max-age=31536000, immutable",
            },
        )
    ).close()
    return f"{CDN_URL}/{key}"


def render_screenshot(executable: str, input_path: Path, width: int, height: int) -> Path:
    """Render one prepared card page with headless Chrome.

    Args:
        executable (str): Chrome executable path.
        input_path (Path): Prepared card page.
        width (int): Window width in pixels.
        height (int): Window height in pixels.

    Returns:
        (Path): Rendered WebP card next to the input page.
    """
    png_path = input_path.with_suffix(".png")
    _run_chrome(
        executable,
        [
            f"--window-size={width},{height}",
            f"--screenshot={png_path}",
            "--run-all-compositor-stages-before-draw",
            "--virtual-time-budget=1000",
            input_path.as_uri(),
        ],
    )
    output_path = input_path.with_suffix(".webp")
    with Image.open(png_path) as image:
        image.save(output_path, "WEBP", quality=88, method=6)
    return output_path


def render_cards(data: dict) -> dict[str, str]:
    """Render and upload every featured card in light, dark, desktop, and mobile forms.

    A featured item whose `image` is still a local path is uploaded first, and its field is set to the CDN URL.

    Args:
        data (dict): Canonical profile data, updated in place with uploaded image URLs.

    Returns:
        (dict[str, str]): CDN URL of each card, keyed by card name.
    """
    template = TEMPLATE_PATH.read_text()
    css = CSS_PATH.read_text()
    executable = chrome_path()

    with tempfile.TemporaryDirectory(prefix="fcakyon-cards-") as temporary:
        temporary_dir = Path(temporary)
        jobs = {}
        for section, config in SECTIONS.items():
            for item in (entry for entry in data[section] if entry.get("featured")):
                if not item["image"].startswith(CDN_URL):
                    item["image"] = upload(ROOT / item["image"])
                slug = card_slug(item["name"])
                for layout_name, layout in LAYOUTS.items():
                    height = 2 * layout["padding"] + layout["media"] + layout["content"]
                    for theme in ("light", "dark"):
                        values = {
                            "theme": theme,
                            "css": css,
                            "width": str(layout["width"]),
                            "height": str(height),
                            "padding": str(layout["padding"]),
                            "accent": config["accent"],
                            "media_height": str(layout["media"]),
                            "content_height": str(layout["content"]),
                            "layout": layout_name,
                            "card": render_card(section, item),
                        }
                        page = template
                        for key, value in values.items():
                            page = page.replace(f"{{{{{key}}}}}", value)
                        name = f"{config['output']}-{slug}-{layout_name}-{theme}"
                        input_path = temporary_dir / f"{name}.html"
                        input_path.write_text(page)
                        jobs[name] = (input_path, layout["width"], height)
        with ThreadPoolExecutor(max_workers=4) as executor:
            urls = executor.map(lambda job: upload(render_screenshot(executable, *job)), jobs.values())
            return dict(zip(jobs, urls))


def render_picture(config: dict, item: dict, cards: dict[str, str]) -> str:
    """Render one linked, theme-aware README card.

    Args:
        config (dict): Section rendering configuration.
        item (dict): Featured card data.
        cards (dict[str, str]): CDN URL of each card, keyed by card name.

    Returns:
        (str): Linked HTML picture element.
    """
    prefix = f"{config['output']}-{card_slug(item['name'])}"
    variants = (
        ("mobile-dark", "(max-width: 700px) and (prefers-color-scheme: dark)"),
        ("mobile-light", "(max-width: 700px)"),
        ("desktop-dark", "(prefers-color-scheme: dark)"),
        ("desktop-light", ""),
    )
    animation_sources = []
    if animations := item.get("animated_cards"):
        for variant, condition in variants:
            media = " and ".join(filter(None, (condition, "(prefers-reduced-motion: no-preference)")))
            animation_sources.append(
                f'<source media="{media}" srcset="{html.escape(animations[variant], quote=True)}">'
            )
    still_sources = [
        f'<source media="{condition}" srcset="{cards[f"{prefix}-{variant}"]}">'
        for variant, condition in variants
        if condition
    ]
    return (
        f'<a href="{html.escape(item["url"], quote=True)}"><picture>'
        + "".join(animation_sources + still_sources)
        + f'<img src="{cards[prefix + "-desktop-light"]}" width="170" alt="{html.escape(item["name"], quote=True)}">'
        + "</picture></a>"
    )


def render_readme(data: dict, cards: dict[str, str]) -> None:
    """Replace the generated README gallery between its markers.

    Args:
        data (dict): Canonical profile data.
        cards (dict[str, str]): CDN URL of each card, keyed by card name.
    """
    path = ROOT / "README.md"
    readme = path.read_text()
    before, marker, remainder = readme.partition(README_START)
    _, end, after = remainder.partition(README_END)
    if not marker or not end:
        raise RuntimeError("README card markers are missing")

    rounded_citations = (data["scholar_citations"] // 100) * 100
    updated_before, replacements = re.subn(
        r"my research has \[[\d,]+\+ citations\]",
        f"my research has [{rounded_citations:,}+ citations]",
        before,
        count=1,
    )
    if replacements != 1:
        raise RuntimeError("README citation summary pattern not found")

    lines = []
    for section, config in SECTIONS.items():
        lines.extend([f"## {config['title'].lower()}", "", "<p>"])
        lines.extend(render_picture(config, item, cards) for item in data[section] if item.get("featured"))
        lines.extend(["</p>", "", f"[{config['view']}]({config['page']})", ""])
    gallery = "\n".join(lines).rstrip()
    path.write_text(f"{updated_before}{README_START}\n\n{gallery}\n\n{README_END}{after}")


def format_section_bullets(section: str, items: list[dict]) -> list[str]:
    """Format the bullet lines for one full-list Markdown section.

    Args:
        section (str): Profile section key.
        items (list[dict]): Section items.

    Returns:
        (list[str]): Markdown list items starting with `- `.
    """
    lines = []
    for item in items:
        if section == "papers":
            citations = item["metrics"]["citations"]
            count = f"{citations:,} citation{'s' if citations != 1 else ''}"
            lines.append(f"- [{item['title']}]({item['url']}) ({item['venue']}, {item['year']}, {count})")
        elif section == "patents":
            lines.append(
                f"- [{item['title']}]({item['url']}) ({item['number']}, {item['assignee']}, {item['status'].lower()} {item['year']})"
            )
        elif section in ("talks", "media"):
            event_date = date.fromisoformat(item["date"]).strftime("%B %Y")
            lines.append(f"- [{item['title']}]({item['url']}) ({item['venue']}, {event_date}): {item['description']}")
        elif section == "peer_review":
            lines.append(
                f"- [{item['name']}]({item['url']}) ({item['publisher']}, impact factor {item['impact_factor']}, {item['quartile']}): {item['description']}"
            )
        elif section == "open_source":
            stars = item.get("metrics", {}).get("stars")
            total = f" ({stars:,} star{'s' if stars != 1 else ''})" if stars is not None else ""
            lines.append(f"- [{item['name']}]({item['url']}){total}: {item['description']}")
        else:
            lines.append(f"- [{item['name']}]({item['url']}): {item['description']}")
    return lines


def format_markdown_pages(data: dict) -> dict[str, str]:
    """Format the full-list Markdown pages keyed by filename.

    Args:
        data (dict): Canonical profile data.

    Returns:
        (dict[str, str]): Mapping from Markdown filename to page contents.
    """
    pages = {}
    for section, config in SECTIONS.items():
        lines = [
            f"# {config['title']}",
            "",
            "[Back to profile](README.md)",
            "",
            config["introduction"],
            "",
            *format_section_bullets(section, data[section]),
        ]
        pages[config["page"]] = "\n".join(lines) + "\n"
    return pages


def _markdown_inline_to_html(text: str) -> str:
    """Convert plain text containing Markdown links into escaped HTML.

    Args:
        text (str): Single Markdown bullet body without leading `- `.

    Returns:
        (str): Escaped HTML fragment for inside an `<li>` element.
    """
    parts = []
    pos = 0
    for match in MARKDOWN_LINK_RE.finditer(text):
        parts.append(html.escape(text[pos : match.start()]))
        label, url = match.groups()
        parts.append(f'<a href="{html.escape(url, quote=True)}">{html.escape(label)}</a>')
        pos = match.end()
    parts.append(html.escape(text[pos:]))
    return "".join(parts)


def check_markdown_lists(data: dict, *, verify_files: bool = False) -> None:
    """Validate that Markdown list pages match data and fit per-item line limits.

    Args:
        data (dict): Canonical profile data.
        verify_files (bool): Also verify checked-in `.md` files match generated output.
    """
    violations: list[str] = []
    pages = format_markdown_pages(data)
    if verify_files:
        for page, expected in pages.items():
            current = (ROOT / page).read_text() if (ROOT / page).exists() else ""
            if current != expected:
                violations.append(f"{page}: out of sync with data/profile.json")

    expected_items = 0
    section_html = []
    for section, config in SECTIONS.items():
        page = config["page"]
        max_lines = config["max_lines"]
        items_html = []
        for idx, bullet in enumerate(format_section_bullets(section, data[section])):
            if "\n" in bullet:
                violations.append(f"{page} item {idx + 1}: contains embedded newline")
                continue
            body = bullet.removeprefix("- ")
            expected_items += 1
            items_html.append(
                f'<li data-page="{html.escape(page, quote=True)}" data-max="{max_lines}" '
                f'data-text="{html.escape(body, quote=True)}">{_markdown_inline_to_html(body)}</li>'
            )
        section_html.append(f"<section><ul>{''.join(items_html)}</ul></section>")

    measure_doc = (
        "<!doctype html><html><head><meta charset='utf-8'><style>"
        f".markdown-body{{box-sizing:border-box;width:{GITHUB_MARKDOWN_WIDTH}px;margin:0;padding:0;"
        'font-family:-apple-system,BlinkMacSystemFont,"Segoe UI","Noto Sans",Helvetica,Arial,sans-serif,"Apple Color Emoji","Segoe UI Emoji";'
        "font-size:16px;line-height:1.5;word-wrap:break-word;}"
        ".markdown-body ul{margin:0 0 16px;padding-left:2em;}"
        ".markdown-body li+li{margin-top:.25em;}"
        "</style></head><body>"
        f'<article class="markdown-body">{"".join(section_html)}</article>'
        "<script>"
        "const r = document.createRange();"
        "for (const li of document.querySelectorAll('li')) {"
        "  r.selectNodeContents(li);"
        "  const tops = Array.from(r.getClientRects())"
        "    .filter((rect) => rect.width > 0 && rect.height > 0)"
        "    .map((rect) => rect.top)"
        "    .sort((a, b) => a - b);"
        "  let lines = 0;"
        "  let lastTop = -Infinity;"
        "  for (const top of tops) {"
        "    if (top - lastTop > 8) { lines += 1; lastTop = top; }"
        "  }"
        "  li.dataset.lines = String(lines);"
        "}"
        "</script></body></html>"
    )
    executable = chrome_path()
    with tempfile.TemporaryDirectory(prefix="fcakyon-lists-") as temporary:
        html_path = Path(temporary) / "lists.html"
        html_path.write_text(measure_doc)
        dom = _run_chrome(
            executable,
            [f"--window-size={GITHUB_MARKDOWN_WIDTH},1200", "--dump-dom", html_path.as_uri()],
            capture_stdout=True,
        )

    measured_items = re.findall(r"<li\s+([^>]+)>", dom)
    if len(measured_items) != expected_items:
        raise RuntimeError(f"Expected {expected_items} measured list items, got {len(measured_items)}")

    for attrs in measured_items:
        values = dict(re.findall(r'data-(page|max|lines|text)="([^"]*)"', attrs))
        if not {"page", "max", "lines", "text"} <= values.keys():
            raise RuntimeError(f"Failed to measure rendered line count for <li>: {attrs}")
        actual = int(values["lines"])
        limit = int(values["max"])
        if actual == 0 or actual > limit:
            violations.append(f"{values['page']}: {actual} lines (max {limit}) -> {html.unescape(values['text'])}")

    if violations:
        raise RuntimeError("Markdown list check failed:\n" + "\n".join(violations))


def render_markdown(data: dict) -> None:
    """Render the full-list Markdown pages.

    Args:
        data (dict): Canonical profile data.
    """
    check_markdown_lists(data)
    for page, content in format_markdown_pages(data).items():
        (ROOT / page).write_text(content)


def main() -> None:
    """Render cards and Markdown from the canonical data file, or verify list wrapping."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--check-lists",
        action="store_true",
        help="Verify full-list Markdown pages match data/profile.json and respect per-item line limits.",
    )
    args = parser.parse_args()

    data = json.loads(DATA_PATH.read_text())
    if args.check_lists:
        check_markdown_lists(data, verify_files=True)
        print("Verified all Markdown list pages and per-item line limits")
        return

    render_readme(data, render_cards(data))
    DATA_PATH.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n")
    render_markdown(data)
    print("Rendered profile cards and Markdown pages")


if __name__ == "__main__":
    main()
