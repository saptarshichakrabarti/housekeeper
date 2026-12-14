"""Exercise the installed browser launcher in a clean CLI environment."""

import json
import os
import re
import selectors
import subprocess
import sys
import tempfile
import time
import urllib.parse
import urllib.request
from pathlib import Path


def main():
    with tempfile.TemporaryDirectory(prefix="hk-browser-") as directory:
        root = Path(directory).resolve()
        source = root / "sample"
        source.mkdir()
        for name in ("one.txt", "two.txt"):
            (source / name).write_text("identical contents")
        command = [sys.executable, "-m", "housekeeper", "--workspace", str(root / "inventory"),
                   "gui", "--no-open-browser", "--port", "0"]
        with subprocess.Popen(command, cwd=root, stderr=subprocess.PIPE, env={**os.environ, "NO_COLOR": "1"}) as server:
            try:
                with selectors.DefaultSelector() as selector:
                    selector.register(server.stderr, selectors.EVENT_READ)
                    output = b""
                    while not (match := re.search(rb"http://127\.0\.0\.1:\d+", output)):
                        if not selector.select(timeout=30):
                            raise TimeoutError(output)
                        chunk = os.read(server.stderr.fileno(), 4096)
                        if not chunk:
                            raise RuntimeError(output)
                        output += chunk
                url = match[0].decode()
                opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

                def load(path, **kwargs):
                    with opener.open(urllib.request.Request(url + path, **kwargs), timeout=10) as response:
                        return response.read().decode()

                assert "/control" in load("/")
                token = json.loads(load("/api/csrf"))["token"]
                load("/control/duplicates", data=urllib.parse.urlencode({"path": source}).encode(),
                     headers={"Origin": url, "X-CSRF-Token": token})
                deadline = time.monotonic() + 30
                while time.monotonic() < deadline:
                    result = load("/fragments/control")
                    if "Copy to keep" in result:
                        break
                    time.sleep(0.25)
                else:
                    raise TimeoutError(result[:500])
                assert "one.txt" in result and "two.txt" in result and "/wizard?run_id=" in result
                for page in ("/drives", "/basket", "/history", "/coverage"):
                    load(page)
                assert len(list(source.iterdir())) == 2
                print("Browser-only installation passed scan, scoped review link and storage pages.")
            finally:
                server.terminate()
                try:
                    server.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    server.kill()


if __name__ == "__main__":
    main()
