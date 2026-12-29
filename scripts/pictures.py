# /// script
# requires-python = ">=3.12"
# dependencies = ["pillow>=11", "playwright>=1.49"]
# ///
"""Take the pictures for the README from the recorded replay, so that they show the real page.

    uv run --script scripts/pictures.py        # once before: uvx playwright install chromium-headless-shell

Writes docs/images: an animation of the first story and a still, each for light and for dark pages.
"""

import io
from pathlib import Path

from PIL import Image
from playwright.sync_api import Page, sync_playwright

DOCS = Path(__file__).resolve().parents[1] / "docs"
WIDTH, HEIGHT = 1200, 840
STILL = 16  # the frame in which the rollback is being watched
FIRST = 4  # enough of a calm sea before the trouble starts
Picture = Image.Image


def look(page: Page, frame: int) -> tuple[Picture, str]:
    page.evaluate(
        """n => {
            const slider = document.querySelector("#time");
            slider.value = n;
            slider.dispatchEvent(new Event("input"));
        }""",
        frame,
    )
    page.wait_for_timeout(40)
    return Image.open(io.BytesIO(page.screenshot())).convert("RGB"), page.inner_text("#headline")


def smaller(picture: Picture, palette: Picture | None = None) -> Picture:
    return picture.quantize(256 if palette is None else 255, palette=palette, dither=Image.Dither.NONE)


def animation(page: Page, path: Path) -> None:
    last = int(page.get_attribute("#time", "max") or 0)
    looks = [look(page, n) for n in range(FIRST, last + 1)]
    pictures = [picture for picture, _ in looks]
    # Stay for as long as it takes to read a new headline, and hurry through everything else.
    stay = [
        130 if n < FIRST + 6 else 260 if n and headline == looks[n - 1][1] else 1700
        for n, (_, headline) in enumerate(looks)
    ]
    stay[-1] = 3500
    # One palette for all frames, or colours would flicker.
    sample = Image.new("RGB", (WIDTH, HEIGHT * 3))
    for n, picture in enumerate((pictures[0], pictures[STILL - FIRST], pictures[-1])):
        sample.paste(picture, (0, HEIGHT * n))
    palette = smaller(sample)
    first, *rest = (smaller(p, palette) for p in pictures)
    first.save(path, save_all=True, append_images=rest, duration=stay, loop=0, optimize=True)


def main() -> None:
    images = DOCS / "images"
    images.mkdir(exist_ok=True)
    with sync_playwright() as play:
        browser = play.chromium.launch()
        for scheme in ("dark", "light"):
            for scale in (1, 2):
                page = browser.new_page(
                    viewport={"width": WIDTH, "height": HEIGHT},
                    color_scheme=scheme,
                    reduced_motion="reduce",
                    device_scale_factor=scale,
                )
                page.goto((DOCS / "replay/index.html").as_uri())
                page.wait_for_selector("#time")
                page.add_style_tag(content="#controls { display: none !important }")  # nobody can press them
                if scale == 1:
                    animation(page, images / f"rescue-{scheme}.gif")
                else:
                    smaller(look(page, STILL)[0]).save(images / f"rescue-{scheme}.png", optimize=True)
        browser.close()
    for path in sorted(images.iterdir()):
        print(f"{path.name:<20}{path.stat().st_size / 1024:>6.0f} KB")


if __name__ == "__main__":
    main()
