---
name: verify
description: How to verify Arciv's fetch, crawl, and parse pipeline end to end in a local or network-restricted environment.
---

# Verifying Arciv end to end

Unit tests replace the browser. Real verification means running `arciv get` against a live
server. Use a local HTTPS site when the open internet or browser downloads are unavailable.

## Prepare the environment

From a source checkout:

```bash
uv sync --frozen
scrapling install
```

The browser download may fail in a network-restricted session. When a Chromium build is
already installed, bridge it into the layout expected by Patchright instead of downloading
another copy. Read the pinned Chromium revision from Patchright's `browsers.json`, then
create that revision directory under a temporary browser root. The browser executable must
appear under `chrome-linux64/`.

Set `PLAYWRIGHT_BROWSERS_PATH` to the temporary browser root for commands run in the same
shell. Skip this step if `scrapling install` or the normal browser discovery already works.

## Local HTTPS site

The plumbing guards skip non-HTTPS, localhost, and IP hosts, so the site needs a hostname
alias and TLS. The stealth session sets `ignore_https_errors`, so a self-signed cert works:

```bash
echo "127.0.0.1 book.test" >> /etc/hosts
openssl req -x509 -newkey rsa:2048 -keyout key.pem -out cert.pem -days 7 -nodes \
  -subj "/CN=book.test" -addext "subjectAltName=DNS:book.test"
export no_proxy="$no_proxy,book.test" NO_PROXY="$NO_PROXY,book.test"  # bypass egress proxy
```

Create `/tmp/arciv-site/toc.html` and at least one linked `.html` page. Serve the directory
over HTTPS on port 443 with:

```bash
mkdir -p /tmp/arciv-site
python3 - <<'PY'
import http.server
import ssl
from pathlib import Path

server = http.server.ThreadingHTTPServer(
    ("127.0.0.1", 443),
    lambda *args, **kwargs: http.server.SimpleHTTPRequestHandler(
        *args,
        directory=str(Path("/tmp/arciv-site")),
        **kwargs,
    ),
)
context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
context.load_cert_chain(str(Path.cwd() / "cert.pem"), str(Path.cwd() / "key.pem"))
server.socket = context.wrap_socket(server.socket, server_side=True)
server.serve_forever()
PY
```

Run the server in a separate shell. Keep the content links relative or absolute under
`https://book.test/` so the crawl has work to do.

## Drive it

```bash
export ARCIV_DATA_DIR=/tmp/arciv-data   # keep the archive out of the real data dir
uv run arciv get https://book.test/toc.html --depth 2
uv run arciv status
uv run arciv list
```

Pages need ~50+ words of plain prose or the parse stage rejects them; trafilatura still
rejects some minimal link-only pages with "extraction failed"; that is the parse floor, not
a fetch bug. Rerunning the same command verifies resume (0 new fetches, links still walked
from the HTML on disk).
