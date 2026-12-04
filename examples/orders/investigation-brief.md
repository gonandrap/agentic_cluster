Checkout p95 latency went from about 400 ms to about 800 ms between two releases last week.

Find the cause. Compare the two releases' diffs on the checkout path, read the query plans of
the checkout queries, and measure with the load script under `scripts/load/`.

Report: the cause with evidence, what you ruled out, and the fix you recommend (do not apply it).
