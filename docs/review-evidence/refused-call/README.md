# UI evidence: a session verb the harness refused

The `cluster ui` page, served by the real UI server from an invented store (`fixture.py`),
with one running cluster whose lead had a `cluster complete` of 20,000 characters refused by
Claude Code's permission check. Taken with the code at commit
`ee180488089a491a2895db2780a315c7bdb72800`, in Google Chrome 159, light colour scheme.

- `01-desktop.png`: 1200 px wide.
- `02-narrow.png`: 400 px wide (a phone), at 2 image pixels per CSS pixel, so the file is
  800 px wide.

Each shows, in one image:
- the "call refused" badge in the cluster's summary line, after its state;
- the whole "Calls the harness refused" callout in the expanded view: the reason, the verb,
  its length, the session, the time and the full hint.

The page opens clusters by default, so nothing was clicked, and nothing was edited. The hint
is `denials.HINTS["complete"]`: the fixture writes the open call and the transcript's refusal,
and `denials.check` records the event as it does for a real session. The fixture writes the
call's row itself because the hook now stops a `cluster` command over 9,000 characters
(`cluster_too_long`) before the harness sees it.

The page is exactly as wide as the window at both widths (no sideways scroll). By the
stylesheet's colours, the contrast is 5.5 for the hint and 5.6 for the badge (WCAG AA asks
for 4.5).

## Reproduce

From the repository root, on macOS with Google Chrome and Node 22 or later (its built-in
`WebSocket`; nothing is installed). In one terminal, the page on a new throwaway home:

    CLUSTER_HOME=$(mktemp -d) uv run python docs/review-evidence/refused-call/fixture.py 8931

In a second one, a headless Chrome with its own profile:

    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome" --headless=new \
      --hide-scrollbars --remote-debugging-port=9333 --user-data-dir=$(mktemp -d) about:blank

In a third one, the captures. The width is set through the devtools protocol because a
headless window cannot be narrower than about 500 px:

    cat > /tmp/shot.mjs <<'JS'
    const [url, out, width, height, scale] = process.argv.slice(2);
    const { writeFileSync } = await import("node:fs");
    const base = "http://127.0.0.1:9333/json";
    const tab = await (await fetch(`${base}/new?about:blank`, { method: "PUT" })).json();
    const ws = new WebSocket(tab.webSocketDebuggerUrl);
    await new Promise((ok) => { ws.onopen = ok; });
    let id = 0;
    const send = (method, params = {}) => new Promise((ok, bad) => {
      const mine = ++id;
      ws.addEventListener("message", function on(m) {
        const r = JSON.parse(m.data);
        if (r.id !== mine) return;
        ws.removeEventListener("message", on);
        r.error ? bad(new Error(r.error.message)) : ok(r.result);
      });
      ws.send(JSON.stringify({ id: mine, method, params }));
    });
    await send("Emulation.setDeviceMetricsOverride",
      { width: +width, height: +height, deviceScaleFactor: +scale, mobile: +width < 640 });
    await send("Page.navigate", { url });
    await new Promise((ok) => setTimeout(ok, 2500)); // the page polls its status on load
    const { result } = await send("Runtime.evaluate", { returnByValue: true, expression:
      `({ inner: innerWidth, scrollWidth: document.documentElement.scrollWidth,
          height: document.documentElement.scrollHeight,
          callout: document.querySelector(".wait-callout").innerText })` });
    console.log(result.value);
    const { data } = await send("Page.captureScreenshot", { format: "png" });
    writeFileSync(out, Buffer.from(data, "base64"));
    await fetch(`${base}/close/${tab.id}`);
    ws.close();
    JS
    D=docs/review-evidence/refused-call
    node /tmp/shot.mjs http://127.0.0.1:8931/ $D/01-desktop.png 1200 530 1
    node /tmp/shot.mjs http://127.0.0.1:8931/ $D/02-narrow.png 400 900 2

Then stop the first two with Ctrl-C.
