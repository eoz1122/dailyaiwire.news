"""Article text and metadata extraction from a single guarded download."""
from urllib.parse import urljoin

import trafilatura
from bs4 import BeautifulSoup

from services import public_fetch


def extract_content(url: str) -> tuple[str, str, str]:
    """Return text, image URL and author, or three empty fields if unavailable."""
    downloaded = public_fetch.fetch_public_html(url)
    if not downloaded:
        return "", "", ""

    content = trafilatura.extract(downloaded)

    # Extract Image with multiple fallbacks
    soup = BeautifulSoup(downloaded, 'html.parser')
    og_image = ""

    # 1. Try OG:Image
    img_tag = soup.find("meta", property="og:image")
    if img_tag:
        og_image = img_tag.get("content", "")

    # 2. Try Twitter:Image
    if not og_image:
        twitter_tag = soup.find("meta", attrs={"name": "twitter:image"})
        if twitter_tag:
            og_image = twitter_tag.get("content", "")

    # 3. Try broad image search if metadata failed
    if not og_image:
        for img in soup.find_all('img', src=True):
            src = img['src']
            if src.startswith('http') and not any(x in src.lower() for x in ['pixel', 'logo', 'icon', 'sprite', 'ad']):
                og_image = src
                break

    # 4. Defensive check: Avoid small icons or tracking pixels
    if og_image and any(x in og_image.lower() for x in ['pixel', 'logo', 'icon', 'sprite', '1x1', 'tracking']):
        og_image = ""

    # 5. Resolve relative URLs
    if og_image and not og_image.startswith('http'):
        og_image = urljoin(url, og_image)

    # 6. Extract Metadata (Author)
    metadata = trafilatura.extract_metadata(downloaded)
    author = metadata.author if metadata else None

    return content or "", og_image, author or ""
