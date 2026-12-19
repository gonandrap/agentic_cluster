# UI evidence for t-0789009f (#163 item 4, PR #167 and its reopen)

The `cluster ui` page with an order failed as `start_refused`
(rule `vendor_files_in_tree`), rendered from fixture data, not a live cluster home.

- `01-desktop.png`: 1400 px wide.
- `02-narrow.png`: 560 px wide, the page's narrow layout (at most 640 px). Headless
  Chrome will not lay out below about 500 px, so a narrower capture only crops the page.

Each shows:
- the "Needs you" failed notice:
  `failed: start_refused (vendor_files_in_tree: <detail>; <hint>)`;
- the finished-orders row with `start_refused (vendor_files_in_tree)` in the reason cell.

The detail is the real agy message. `agy.found_roots` runs on a clone tree that tracks
`.agents` and `.claude/skills`, and the message is formatted as
`agy_holder.roots_check` does. Under a cluster home path as long as production's, it is
311 characters. `refusals.record` (the supervisor's own path) clips it to 300, ending in
"…". It wraps inside the box at both widths, and the table keeps its layout.

## Reproduce

    H=/tmp/ui-evidence/contribution/production/state/cluster-relay-home
    mkdir -p $H && CLUSTER_HOME=$H uv run python docs/review-evidence/t-0789009f/fixture.py
    # prints "serving ('127.0.0.1', <port>)"; then
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome" --headless=new \
      --hide-scrollbars --virtual-time-budget=5000 --window-size=1400,440 \
      --screenshot=01-desktop.png http://127.0.0.1:<port>/
