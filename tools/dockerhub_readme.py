#!/usr/bin/env python3
"""Write the Docker Hub description from README.md, so the two never drift.

    python tools/dockerhub_readme.py            # writes build/DOCKERHUB.md
    python tools/dockerhub_readme.py --stdout

Docker Hub renders Markdown but strips raw HTML, and resolves relative links
against hub.docker.com. The README opens with a <picture> banner and puts its
screenshots beside the text with <img align="right">, so it cannot be sent as
it is. This turns those into plain Markdown pictures, drops the layout-only
tags, and makes every relative link absolute (pictures to raw.githubusercontent,
pages to github.com). It stops with an error if any HTML tag survives, so a new
construct in the README fails the workflow instead of reaching Docker Hub broken.

.github/workflows/dockerhub-description.yml runs it on every push to main that
touches the README or its pictures. There is no hand-kept copy to update.

The master copy is Design-Principles/dockerhub_readme.py; every repository with
a Docker Hub page carries it unchanged in tools/ (STYLE-GUIDE 17.2).
"""

from __future__ import annotations

import html
import os
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def repository() -> str:
    """owner/name: from Actions, else from the origin remote."""
    if os.environ.get("GITHUB_REPOSITORY"):
        return os.environ["GITHUB_REPOSITORY"]
    url = subprocess.run(["git", "-C", str(ROOT), "remote", "get-url", "origin"],
                         capture_output=True, text=True, check=True).stdout.strip()
    return re.sub(r"\.git$", "", re.split(r"github\.com[/:]", url)[-1])


REPO = repository()
RAW = f"https://raw.githubusercontent.com/{REPO}/main/"
BLOB = f"https://github.com/{REPO}/blob/main/"


def attr(tag: str, name: str) -> str:
    m = re.search(rf'{name}="([^"]*)"', tag)
    return html.unescape(m.group(1)) if m else ""


def absolute(url: str, picture: bool) -> str:
    if re.match(r"[a-z]+:|#|/", url):
        return url
    return (RAW if picture else BLOB) + url.removeprefix("./")


def inline(text: str) -> str:
    text = re.sub(r"</?b>", "**", text)
    text = re.sub(r"</?i>", "*", text)
    return text


def convert(readme: str) -> str:
    # The banner: <p align="center"><picture>... <img ...> </picture></p>. Docker
    # Hub has one theme, so the dark banner stands for both.
    readme = re.sub(
        r'<p align="center">\s*<picture>.*?(<img [^>]*>).*?</picture>\s*</p>',
        lambda m: f"![{attr(m.group(1), 'alt')}]({attr(m.group(1), 'src')})",
        readme, flags=re.S)
    # A centred paragraph (the blurb) becomes an ordinary one.
    readme = re.sub(r'<p align="center">(.*?)</p>', lambda m: inline(m.group(1).strip()),
                    readme, flags=re.S)
    # A picture beside the text becomes a picture on its own line.
    readme = re.sub(r"<img [^>]*>",
                    lambda m: f"![{attr(m.group(0), 'alt')}]({attr(m.group(0), 'src')})", readme)
    readme = re.sub(r"[ \t]*<br[^>]*>[ \t]*\n?", "", readme)

    out, fence = [], False
    for line in readme.splitlines():
        if line.startswith("```"):
            fence = not fence
        if not fence:
            line = re.sub(r"(!?)\[([^\]]*)\]\(([^)\s]+)\)",
                          lambda m: f"{m.group(1)}[{m.group(2)}]({absolute(m.group(3), bool(m.group(1)))})",
                          line)
            line = inline(line)
        out.append(line)
    text = re.sub(r"\n{3,}", "\n\n", "\n".join(out)).strip() + "\n"

    prose = re.sub(r"```.*?```|`[^`]*`", "", text, flags=re.S)
    left = re.findall(r"<(?!https?://)[a-zA-Z/][^>]*>", prose)
    if left:
        raise SystemExit(f"dockerhub_readme: HTML Docker Hub would strip: {sorted(set(left))}. "
                         "Teach tools/dockerhub_readme.py to turn it into Markdown.")
    return text


def main() -> int:
    text = convert((ROOT / "README.md").read_text(encoding="utf-8"))
    if "--stdout" in sys.argv:
        sys.stdout.write(text)
        return 0
    dest = ROOT / "build" / "DOCKERHUB.md"
    dest.parent.mkdir(exist_ok=True)
    dest.write_text(text, encoding="utf-8")
    print(f"wrote {dest.relative_to(ROOT)} ({len(text)} characters)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
