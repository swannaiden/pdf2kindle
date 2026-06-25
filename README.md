# pdf2kindle

Send PDFs and articles from your computer to a **Kindle Scribe** over USB, with a
small, dependency-free Python wrapper around `libmtp` — plus a [Claude Code][cc]
skill so you can just say *"send this to my Kindle."*

macOS has no native MTP support, so the Kindle never shows up in Finder. `libmtp`
speaks the protocol, but every `mtp-*` CLI tool opens its own USB session and the
macOS USB stack often refuses to redetect the device between sessions without a
physical replug. `kindle.py` solves this by doing **all** work inside a single
session.

> Tested against a Kindle Scribe (USB IDs `0x1949:0x9981`) on macOS (Apple
> Silicon). It should work on other MTP-based Kindles and on Linux; see
> [Configuration](#configuration).

## What's in here

| File | Purpose |
|---|---|
| `kindle.py` | The CLI wrapper. Stand-alone — no pip dependencies, just `libmtp`. |
| `SKILL.md` | A Claude Code skill that drives `kindle.py` from natural language. |
| `README.md` | This file. |

## Requirements

- **Python 3.9+** (standard library only).
- **libmtp** — `brew install libmtp` (macOS) or `apt install libmtp9` (Debian/Ubuntu).
- **Google Chrome / Chromium** — only needed for rendering web articles to PDF.

## Install

### As a plain CLI

```bash
git clone https://github.com/swannaiden/pdf2kindle.git
cd pdf2kindle
brew install libmtp           # if you don't have it
./kindle.py --help
```

### As a Claude Code skill

Clone (or symlink) this repo into your skills directory so the skill and its
script sit together:

```bash
git clone https://github.com/swannaiden/pdf2kindle.git ~/.claude/skills/kindle
```

Then in Claude Code: *"send ~/Downloads/paper.pdf to my kindle"*, *"add
arxiv 2604.09100 to my kindle queue"*, *"sync my kindle queue"*, etc.

## Usage

```bash
# One-shot uploads
./kindle.py put paper.pdf documents/Papers
./kindle.py sync ./workspace documents --force

# Inspect the device
./kindle.py ls documents

# Interactive: one USB session, many commands
./kindle.py shell

# Queue things over time, flush them all in one session
./kindle.py queue add 2604.09100 https://example.com/post ~/Downloads/handout.pdf
./kindle.py queue add 'https://arxiv.org/pdf/2310.06824 >> geometry_of_truth :: Course'
./kindle.py queue list
./kindle.py queue sync     # plug in + unlock the Kindle first
```

A queue item is an **arxiv ID**, a **URL** (PDFs downloaded directly; web pages
rendered to a clean, e-reader-friendly PDF via headless Chrome), or a **local
file path**. Optional trailing modifiers:

- `<item> >> <name>` — save as `<name>.pdf` instead of the auto-derived title
- `<item> :: <subdir>` — stage under `workspace/<subdir>/` (uploads to `documents/<subdir>/`)

## Configuration

Environment variables (all optional):

| Var | Default | Meaning |
|---|---|---|
| `KINDLE_HOME` | the script's directory | Where `queue.txt` and `workspace/` live |
| `LIBMTP_PATH` | autodetected | Full path to `libmtp.dylib` / `libmtp.so` |
| `CHROME_PATH` | autodetected | Chrome/Chromium binary for article rendering |

## How it works, and the sharp edges

A few hard-won lessons are baked into `kindle.py` — **don't "fix" them**:

1. **One session per process.** Hold a single `libmtp` session open and do
   everything inside it. Spawning a fresh process per operation is what triggers
   the "device no longer detected, please replug" problem on macOS.

2. **After any crash, replug.** A SIGABRT / exit 134 / kill leaves the USB stack
   wedged; the device won't be found again until it's physically reconnected.

3. **`sync --force` skips the dedup index.** Building the full file listing
   (`LIBMTP_Get_Filelisting`) can SIGABRT on devices holding many files. `--force`
   skips it. You may upload duplicates; delete them on-device if needed.

4. **Deliberate memory leaks.** `kindle.py` never calls `LIBMTP_destroy_file_t`
   after sending a file: libmtp would `free()` a pointer that actually belongs to
   Python (`bytes`), causing a SIGABRT. The structs are intentionally leaked and
   reclaimed at process exit — this is a short-lived CLI, so it's harmless.

5. **Folders ≠ Collections.** Subfolders you create under `documents/` are
   invisible to the Kindle home/library UI. The UI groups by **Collections**,
   which live in the device's internal database and are **not** writable over USB
   (Calibre can't set them either). To put a doc in a collection, long-press it
   on the device → *Add to collection*.

6. **Sideloadable formats:** `pdf`, `azw3`, `mobi`, `azw`, `azw1`, `azw4`. **EPUB
   does not sideload over USB** — render it to PDF instead.

## License

See [LICENSE](LICENSE).

[cc]: https://docs.claude.com/en/docs/claude-code
