---
name: kindle
description: Send files (PDFs, articles) from the Mac to a Kindle Scribe over USB using a single-session libmtp wrapper, OR manage a queue of pending uploads. Use when the user asks to "send to kindle", "sync to kindle", "upload to kindle", "put this on my kindle", "add to my kindle queue / reading list", convert a webpage/article to PDF for reading, or stage arxiv papers for the Kindle. Handles the macOS MTP replug dance and routes around libmtp ctypes gotchas baked into the wrapper script.
user-invocable: true
allowed-tools:
  - Read
  - Write
  - Edit
  - Bash
---

# /kindle — send files to the Kindle Scribe over USB

This skill drives `kindle.py` (in this skill's directory), a `libmtp` ctypes
wrapper that sends files to a Kindle Scribe (tested against USB IDs
`0x1949:0x9981`) in a single USB session.

**Paths.** The script lives next to this file. Its canonical install location is
`~/.claude/skills/kindle/kindle.py`; run it from there. By default the queue and
staging workspace live alongside the script (`~/.claude/skills/kindle/queue.txt`
and `~/.claude/skills/kindle/workspace/`). Set the `KINDLE_HOME` env var to put
them elsewhere. In the commands below, `kindle.py` means that installed script.

`$ARGUMENTS` may be: a path to a file or directory, a URL, or empty (status/help).

---

## Hard rules — don't relearn these the hard way

1. **Single session only.** Each invocation of `kindle.py` opens one USB session. After it exits, macOS often won't redetect the Kindle until the user physically replugs. Do *all* the work in **one** `kindle.py sync` (or `shell`) call.

2. **After any crash (SIGABRT, exit 134, kill), the Kindle MUST be replugged before the next attempt.** Don't retry without telling the user to replug.

3. **Always use `--force` for `sync`.** It skips the `LIBMTP_Get_Filelisting` dedup index, which crashes on devices with many files. Duplicate detection isn't worth the abort risk; any dup files can be deleted on-device.

4. **Don't "fix" the deliberate memory leaks in `kindle.py`** by re-adding `LIBMTP_destroy_file_t` calls. They're commented and intentional. libmtp's destroy `free()`s a Python-owned `bytes` pointer and SIGABRTs.

5. **Folders on the Kindle filesystem are invisible to the home/library UI.** The UI groups documents by **Collections**, which live in the Kindle's internal DB and are not writable via USB. The user has to long-press → Add to collection → <name> on-device. Calibre can't set them either; don't promise otherwise.

6. **Sideloadable formats: `pdf`, `azw3`, `mobi`, `azw`, `azw1`, `azw4` only.** EPUB does NOT sideload over USB. If the user asks for EPUB, render to PDF instead (use the Chrome headless flow below) and tell them why.

---

## Default workflow

1. **Stage files in the workspace.** `workspace/` (under `KINDLE_HOME`) is the canonical staging area. Subfolders (e.g. `Papers/`, `Articles/`) become subfolders under `documents/` on the device — but, again, those don't show up in the Kindle UI; they're only useful as filesystem organization.

2. **Confirm Kindle is plugged in and unlocked.** If unsure, ask. A common opener: *"Plug in and unlock the Kindle, then say go."* Don't run `kindle.py` until the user confirms.

3. **Run sync in ONE call:**
   ```bash
   ~/.claude/skills/kindle/kindle.py sync ~/.claude/skills/kindle/workspace documents --force
   ```
   - Default upload pattern: only `.pdf` files. Use `--all` to include other supported formats.
   - The "`Device 0 (VID=...)`" line on stderr after sync is libmtp parting noise; not an error.
   - `sync done: N uploaded, 0 skipped` is the success marker.

4. **Tell the user the one-tap step.** After upload, files appear under "Library" not under any folder/collection. Remind them: long-press a doc on the Kindle → "Add to collection" → choose/create the target.

---

## Dispatching on `$ARGUMENTS`

### `$ARGUMENTS` is a URL (article)

Render to PDF for sideloading. The `queue` path below does this for you
(`kindle.py queue add <url>` then `queue sync`). To do it by hand:
1. Fetch the page with `curl -sL -A "Mozilla/5.0 ..."`.
2. Extract main content (e.g. WordPress: the `entry-content` div). Strip nav/comments/sidebars.
3. Wrap in print-friendly HTML with a 6×8in page, Georgia 11pt, 1.55 line-height (see `_render_url_to_pdf` in `kindle.py` for the CSS skeleton).
4. Render via headless Chrome:
   ```bash
   "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome" \
     --headless --disable-gpu --no-pdf-header-footer \
     --print-to-pdf="$KINDLE_HOME/workspace/Articles/<Title>.pdf" \
     "file:///tmp/article-print.html"
   ```
5. Stage under `workspace/Articles/<Title>.pdf`. Then sync.

### `$ARGUMENTS` is a single file path

Stage it under `workspace/` (Papers/ if it's an arxiv-looking name, Articles/ if HTML-derived, otherwise `workspace/` root). Then sync.

### `$ARGUMENTS` is a directory

Copy/move PDFs into `workspace/<basename>/` (or treat the directory as the new root if user says so). Then sync.

### `$ARGUMENTS` is empty / unclear

Read `workspace/` and report what's currently staged plus what's already on the device:
```bash
find "$KINDLE_HOME/workspace" -type f | sort
~/.claude/skills/kindle/kindle.py ls documents
```
Don't sync without an explicit go-ahead.

### Arxiv batch (papers from a list/digest)

If the user points at a list of papers (a digest, a syllabus, a set of arxiv
links), the fastest path is the queue: resolve each item to an arxiv ID or PDF
URL and `kindle.py queue add` them (one call, multiple items), then `queue sync`.
The queue fetches arxiv titles automatically and names files sensibly. Arxiv
`abs`/`pdf` URLs are auto-detected as arxiv IDs. Concurrent fetch is handled
inside `queue sync`; arxiv tolerates short bursts.

---

## Failure modes & recoveries

| Symptom | What it means | Fix |
|---|---|---|
| `No MTP device found` | macOS dropped the device between sessions | User replugs |
| `Exit code 134` mid-sync | SIGABRT (libmtp memory bug or stale state) | User replugs, retry with `--force` |
| `mtp-detect` works but next call says "no devices" | macOS USB stack didn't release | User replugs (don't run `mtp-detect` casually — it can leave the device wedged) |
| Files synced but invisible on home screen | They went under a hidden folder, OR Kindle is still indexing | Wait ~15s; check Library tab; if still missing, verify with `kindle.py ls documents/<sub>` |
| User says "but I want them in folder X" | They mean Collection X | One-tap on-device step. Cannot be done from CLI. |

---

## Don't do

- Don't run `mtp-detect` or any individual `mtp-*` CLI tool — they each open their own session and worsen the redetect problem.
- Don't try to install calibre to "make this nicer" — the wrapper is sufficient for sideloading.
- Don't suggest writing to `system/collections.json` or any on-device DB — the Scribe doesn't expose its system partition over MTP, and Amazon's cloud sync would clobber writes anyway.
- Don't add a kindle.py subcommand that loops calls inside one session unless asked — the existing `sync` and `shell` commands cover the use cases.

---

## Quick reference — `kindle.py` subcommands

```
kindle.py ls    [REMOTE_PATH]                    # list folders/files (default: root)
kindle.py mkdir REMOTE_PATH                       # mkdir -p remote
kindle.py put   LOCAL_FILE [REMOTE_DIR]           # upload one file
kindle.py sync  LOCAL_DIR  [REMOTE_DIR] [--force] # mirror tree (USE --force)
kindle.py shell                                   # interactive prompt, one session
kindle.py queue add ITEM [ITEM ...]               # arxiv ID, URL, or local path
kindle.py queue list                              # show pending entries
kindle.py queue rm N [N ...]                      # remove by 1-based index
kindle.py queue clear                             # wipe queue
kindle.py queue sync                              # stage all + upload in one session
```

### Queue workflow

The queue (at `$KINDLE_HOME/queue.txt`, one line per item) lets the user collect things over time and flush to the Kindle when they're ready. Each entry is one of:

- **arxiv ID** like `2604.09100` (or `2604.09100v2`) — downloads to `workspace/Papers/<title>.pdf` (title fetched from arxiv API)
- **URL** — if `.pdf` → direct download; if HTML → Chrome-rendered PDF to `workspace/Articles/<title>.pdf`; arxiv abs/pdf URLs auto-treated as arxiv IDs
- **local file path** — copied to `workspace/`

**Optional trailing modifiers** (canonical order: `>> name :: subdir`):
- `<item> >> <custom_name>` — saved as `<custom_name>.pdf` instead of auto-derived title
- `<item> :: <subdir>` — placed under `workspace/<subdir>/` (and uploaded to `documents/<subdir>/`) instead of the default `Papers`/`Articles` bucket
- Both can be combined: `<item> >> <name> :: <subdir>`

Examples:
```
queue add 'https://arxiv.org/pdf/2310.06824 >> week2_Marks_2023_geometry_of_truth :: Course'
queue add ~/Downloads/handout.pdf '>> ECON_pset_3 :: Econ'
```

When the user says *"add X to the kindle queue"* or *"queue X for kindle"*: run `kindle.py queue add <items>`. Multiple items in one call is fine. If they want week/section/course names, use the `>> name :: subdir` syntax — DON'T try to write to the queue file directly.

When the user says *"now send my queue"* / *"kindle is plugged in, sync the queue"*: confirm the device is plugged + unlocked, then run `kindle.py queue sync`. It stages each item, then opens ONE Kindle session and uploads all staged files. Failed-to-stage items remain in the queue with their error printed.

For course/syllabus pages, the standard recipe is:
1. Fetch the schedule page with `curl`.
2. Parse readings per week (look for `<b>Week N</b>` markers, table cells, or list items with paper links).
3. **Filter out non-papers**: lecture slides (`materials/*.pdf` on course-hosted sites), interactive notebooks (Colab, Jupyter), Google Slides links.
4. **De-duplicate** papers listed in multiple weeks (keep earliest week).
5. **Rewrite URLs** for direct PDF access: ACL Anthology `https://aclanthology.org/<ID>/` → `https://aclanthology.org/<ID>.pdf`. Arxiv abs → pdf is auto-handled.
6. Queue with `>> week<N>_<author>_<year>_<topic> :: <CourseName>` per item.

For the deeper "why" behind the libmtp ctypes gotchas, see `README.md`.
