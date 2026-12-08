# Spec: run record for a Jarvis-OS-planned, cluster-built feature order

## 1. Overview

Deliverable: one new file `docs/runs/2026-12-07-jarvis-os-feature.md`, a run record of a feature
order that Jarvis OS planned and `agentic_cluster` built. Plus one link line in
`docs/runs/README.md`. Docs only — no code changes, nothing touched outside `docs/runs/` (this
spec file itself lives under `docs/superpowers/specs/`, outside that boundary, and is not part of
any child's work). The whole record file must stay at or under 30 lines, including its H1 and
blank lines.

Open point, not decided here: the record's H1 title must carry a short codename for this run,
chosen by the client, not invented by any worker. Section 2 below owns asking for it.

## 2. Create the file and the "How the feature was planned" section

Owner: child `planned-section`.

Creates `docs/runs/2026-12-07-jarvis-os-feature.md`. Before writing its H1, ask the client for a
short codename for this run — via this work order's own ask channel (the same
`jarvis wo ask <your-wo-id> "..."` contract every Jarvis work order has) — and wait for the literal
answer. Do not invent one, expand it, or guess a placeholder and move on. Do not open this child's
pull request until the client has answered; file-skeleton and section-body drafting may happen
before the answer arrives, but the PR (and the H1 it carries) must not go out without it.

H1 format: `# Run: <codename>` (or as close to that as the literal answer allows — the answer
supplies the codename, not the whole line's wording).

Immediately under the H1, write:

```
## How the feature was planned
```

followed by 3-5 sentences covering, in this order: (1) the OS planner wrote a plan and a short
spec; (2) the plan was reviewed on the OS; (3) the approved plan went to the cluster as one order
carrying the OS's policy bundle; (4) the feature's manager on the OS answers the cluster's
questions first. Keep it to sentences, no sub-headings, no bullet list.

Line budget: H1 + blank + heading + body should total no more than ~12 lines. Section 3 below needs
headroom in the remaining ~18 to stay under the file's 30-line cap — do not pad this section to
fill space.

## 3. Add the "How the cluster built it" section

Owner: child `built-section`.

Read `docs/runs/2026-12-07-jarvis-os-feature.md` first. It already contains one H1 line and one
`## How the feature was planned` section, written by a sibling. Do not edit, reorder, delete, or
rewrite any existing line in that file — not the H1, not its codename, not the first section's
wording. Add only, strictly after the file's current last line:

```
## How the cluster built it
```

followed by 3-5 sentences covering, in this order: (1) the lead split the work into tasks; (2)
workers delivered internal pull requests into the cluster branch; (3) the final pull request to
`main` was reviewed by the OS's validation panel; (4) that pull request was merged by the OS. Keep
it to sentences, no sub-headings, no bullet list.

After adding it, count the file's lines and confirm the total is at or under 30; if it would go
over, tighten this section's wording (never the sibling's) until it fits.

## 4. Link the record from `docs/runs/README.md`

Owner: child `readme-link`.

`docs/runs/README.md` is prose-only today — it describes the folder but links no files, because
this will be the first run record in it. Open `docs/runs/2026-12-07-jarvis-os-feature.md`, read
only its first line (the H1), strip the leading `# ` from it, and use that exact string as the
link text — do not re-derive, shorten, or paraphrase a title yourself. Append exactly one new
Markdown line to `docs/runs/README.md`:

```
- [<title>](2026-12-07-jarvis-os-feature.md)
```

where `<title>` is that stripped H1 text. Append after the file's current last line; do not alter
any of the five existing lines. Do not touch the target `.md` file itself — content and length are
owned by sections 2 and 3. If this task ever reruns, do not add the line a second time.

## Agent profile

You are a Jarvis OS work-order worker building one child of a docs-only feature order on
`agentic_cluster`, a standalone Python CLI repo (see `docs/design.md` for what the cluster is, if
you need orientation — you do not need to understand its internals to do this work). Your entire
job is markdown prose in the `docs/runs/` folder; you touch no Python, no tests, no other docs
directory.

You see only your own work-order description and the one numbered section of this spec it names.
You do not see this spec's other sections, the plan that created you, or any sibling's session —
if a sibling's output already exists in a file you're editing, read that file to learn its current
state; never assume its content from description alone.

Rules you must follow:
- Never invent, guess, or placeholder a value the spec says to ask a human for (the codename in
  section 2). If you're the child that must ask and the answer has not arrived, wait — hand back
  rather than fabricate.
- Never edit a line you were not asked to write. A sibling's prose, once on disk, is not yours to
  reorder, "improve," or reflow, even if you think it reads better another way.
- Keep every sentence count and the file's 30-line ceiling exact rather than approximate; recount
  after you edit, don't estimate.
- Make no change outside the one file your section names. No code, no CI config, no other doc.
- If the file your section depends on is missing content you expected (e.g. no H1, no prior
  section), stop and report rather than guessing its shape and writing around it.
- Open a pull request as your unit of delivery, exactly as any other Jarvis work order would.
