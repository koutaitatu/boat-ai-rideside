"""Validate inline JavaScript shipped in the main Safari page with Node's parser."""
from html.parser import HTMLParser
from pathlib import Path
import shutil
import subprocess
import tempfile


class InlineScripts(HTMLParser):
    def __init__(self):
        super().__init__()
        self.scripts = []
        self._capture = False
        self._src = False
        self._parts = []

    def handle_starttag(self, tag, attrs):
        if tag.lower() == "script":
            self._capture = True
            self._src = any(key.lower() == "src" for key, _ in attrs)
            self._parts = []

    def handle_data(self, data):
        if self._capture and not self._src:
            self._parts.append(data)

    def handle_endtag(self, tag):
        if tag.lower() == "script" and self._capture:
            if not self._src and "".join(self._parts).strip():
                self.scripts.append("".join(self._parts))
            self._capture = False
            self._src = False
            self._parts = []


def test_inline_javascript_parses():
    node = shutil.which("node")
    assert node, "Node.js is required to syntax-check inline browser scripts"
    html = Path("static/index.html").read_text(encoding="utf-8")
    parser = InlineScripts()
    parser.feed(html)
    assert parser.scripts, "No inline scripts found in static/index.html"

    with tempfile.TemporaryDirectory() as directory:
        for number, script in enumerate(parser.scripts, start=1):
            path = Path(directory) / f"inline-{number}.js"
            path.write_text(script, encoding="utf-8")
            result = subprocess.run(
                [node, "--check", str(path)],
                capture_output=True,
                text=True,
                check=False,
            )
            assert result.returncode == 0, (
                f"Inline script #{number} in static/index.html has invalid JavaScript:\n"
                f"{result.stderr}"
            )
