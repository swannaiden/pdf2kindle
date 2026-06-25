#!/usr/bin/env python3
"""
kindle.py — single-session libmtp wrapper for sending PDFs to a Kindle Scribe.

Why this exists: each `mtp-*` CLI tool opens its own USB session, and the macOS
USB stack often refuses to redetect the device between calls. So we open ONE
session and do all the work in-process.

Subcommands:
  ls    [REMOTE_PATH]               List folders/files at remote path (default: root)
  mkdir REMOTE_PATH                 Create folder (recursively, like mkdir -p)
  put   LOCAL_FILE [REMOTE_DIR]     Upload one file (default REMOTE_DIR=documents)
  sync  LOCAL_DIR  [REMOTE_DIR]     Mirror local tree -> remote (default REMOTE_DIR=documents)
  shell                             Interactive prompt — keep one session open and run many commands
  queue add ITEM [ITEM ...]         Add to queue: arxiv ID, URL, or local file path
  queue list                        Show pending queue entries
  queue rm N [N ...]                Remove queue entries by 1-based line number
  queue clear                       Wipe the queue
  queue sync                        Stage every queued item to ./workspace and upload to Kindle

The `shell` mode is the recommended way to do anything beyond a single sync,
because every fresh process opens a new USB session and the macOS USB stack
will often not redetect the Kindle between sessions without a replug.

Configuration (environment variables):
  KINDLE_HOME   Working dir holding queue.txt and workspace/ (default: this script's dir)
  LIBMTP_PATH   Full path to libmtp.dylib / libmtp.so (default: autodetected)

Examples:
  ./kindle.py ls documents
  ./kindle.py put paper.pdf documents/Papers
  ./kindle.py sync ./workspace documents
  ./kindle.py shell
"""

from __future__ import annotations

import argparse
import ctypes
import ctypes.util
import os
import sys
from ctypes import (CDLL, POINTER, Structure, c_char_p, c_int, c_long,
                    c_uint32, c_uint64, c_void_p)

LIBMTP_FILETYPE_UNKNOWN = 44
LIBMTP_FILETYPE_FOLDER = 0


def _find_libmtp() -> str:
    """Locate the libmtp shared library across platforms."""
    env = os.environ.get('LIBMTP_PATH')
    if env:
        return env
    candidates = [
        '/opt/homebrew/lib/libmtp.dylib',          # macOS, Apple Silicon Homebrew
        '/usr/local/lib/libmtp.dylib',             # macOS, Intel Homebrew
        '/usr/lib/libmtp.so.9',                    # Linux
        '/usr/lib/x86_64-linux-gnu/libmtp.so.9',   # Debian/Ubuntu
        '/usr/lib/aarch64-linux-gnu/libmtp.so.9',  # Debian/Ubuntu arm64
    ]
    for c in candidates:
        if os.path.exists(c):
            return c
    found = ctypes.util.find_library('mtp')
    if found:
        return found
    sys.exit('libmtp not found. Install it (macOS: `brew install libmtp`, '
             'Linux: `apt install libmtp9`) or set LIBMTP_PATH to the library file.')


class LIBMTP_folder_t(Structure):
    pass


LIBMTP_folder_t._fields_ = [
    ('folder_id', c_uint32),
    ('parent_id', c_uint32),
    ('storage_id', c_uint32),
    ('name', c_char_p),
    ('sibling', POINTER(LIBMTP_folder_t)),
    ('child', POINTER(LIBMTP_folder_t)),
]


class LIBMTP_file_t(Structure):
    pass


LIBMTP_file_t._fields_ = [
    ('item_id', c_uint32),
    ('parent_id', c_uint32),
    ('storage_id', c_uint32),
    ('filename', c_char_p),
    ('filesize', c_uint64),
    ('modificationdate', c_long),
    ('filetype', c_int),
    ('next', POINTER(LIBMTP_file_t)),
]


def _bind(lib: CDLL) -> CDLL:
    lib.LIBMTP_Init.argtypes = []
    lib.LIBMTP_Init.restype = None

    lib.LIBMTP_Get_First_Device.argtypes = []
    lib.LIBMTP_Get_First_Device.restype = c_void_p

    lib.LIBMTP_Release_Device.argtypes = [c_void_p]
    lib.LIBMTP_Release_Device.restype = None

    lib.LIBMTP_Get_Folder_List.argtypes = [c_void_p]
    lib.LIBMTP_Get_Folder_List.restype = POINTER(LIBMTP_folder_t)

    lib.LIBMTP_destroy_folder_t.argtypes = [POINTER(LIBMTP_folder_t)]
    lib.LIBMTP_destroy_folder_t.restype = None

    lib.LIBMTP_Create_Folder.argtypes = [c_void_p, c_char_p, c_uint32, c_uint32]
    lib.LIBMTP_Create_Folder.restype = c_uint32

    lib.LIBMTP_new_file_t.argtypes = []
    lib.LIBMTP_new_file_t.restype = POINTER(LIBMTP_file_t)

    lib.LIBMTP_destroy_file_t.argtypes = [POINTER(LIBMTP_file_t)]
    lib.LIBMTP_destroy_file_t.restype = None

    lib.LIBMTP_Send_File_From_File.argtypes = [
        c_void_p, c_char_p, POINTER(LIBMTP_file_t), c_void_p, c_void_p
    ]
    lib.LIBMTP_Send_File_From_File.restype = c_int

    lib.LIBMTP_Get_Filelisting_With_Callback.argtypes = [c_void_p, c_void_p, c_void_p]
    lib.LIBMTP_Get_Filelisting_With_Callback.restype = POINTER(LIBMTP_file_t)

    lib.LIBMTP_Dump_Errorstack.argtypes = [c_void_p]
    lib.LIBMTP_Dump_Errorstack.restype = None

    lib.LIBMTP_Clear_Errorstack.argtypes = [c_void_p]
    lib.LIBMTP_Clear_Errorstack.restype = None
    return lib


mtp = _bind(CDLL(_find_libmtp()))


def _split(path: str) -> list[str]:
    return [p for p in path.strip('/').split('/') if p]


class Kindle:
    def __init__(self) -> None:
        self._leaked: list = []  # holds Python refs that libmtp's C structs point at
        mtp.LIBMTP_Init()
        self.handle = mtp.LIBMTP_Get_First_Device()
        if not self.handle:
            sys.exit('No MTP device found. Plug in and unlock the Kindle.')
        self._reload_folders()

    def close(self) -> None:
        if getattr(self, '_folders', None):
            mtp.LIBMTP_destroy_folder_t(self._folders)
            self._folders = None
        if self.handle:
            mtp.LIBMTP_Release_Device(self.handle)
            self.handle = None

    def __enter__(self) -> 'Kindle':
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def _reload_folders(self) -> None:
        prev = getattr(self, '_folders', None)
        if prev:
            mtp.LIBMTP_destroy_folder_t(prev)
        self._folders = mtp.LIBMTP_Get_Folder_List(self.handle)
        if not self._folders:
            mtp.LIBMTP_Dump_Errorstack(self.handle)
            sys.exit('Could not list device folders.')

    def storage_id(self) -> int:
        return self._folders.contents.storage_id

    @staticmethod
    def _name(folder_ptr) -> str:
        n = folder_ptr.contents.name
        return n.decode('utf-8', 'replace') if n else ''

    def _find_root(self, name: str):
        cur = self._folders
        while cur:
            if self._name(cur) == name:
                return cur
            cur = cur.contents.sibling
        return None

    def _find_child(self, parent, name: str):
        if not parent:
            return None
        cur = parent.contents.child
        while cur:
            if self._name(cur) == name:
                return cur
            cur = cur.contents.sibling
        return None

    def _resolve_pointer(self, parts: list[str]):
        if not parts:
            return None  # caller treats this as "root of storage"
        cur = self._find_root(parts[0])
        for name in parts[1:]:
            if cur is None:
                return None
            cur = self._find_child(cur, name)
        return cur

    def resolve(self, remote_path: str, create: bool = False) -> int:
        """Resolve a path like 'documents/Papers/2026' -> folder_id. 0 == storage root."""
        parts = _split(remote_path)
        if not parts:
            return 0
        for i in range(1, len(parts) + 1):
            ptr = self._resolve_pointer(parts[:i])
            if ptr is not None:
                continue
            if not create:
                return 0  # signal failure with explicit check below
            parent_id = 0 if i == 1 else self._resolve_pointer(parts[: i - 1]).contents.folder_id
            new_id = mtp.LIBMTP_Create_Folder(
                self.handle, parts[i - 1].encode('utf-8'), parent_id, self.storage_id()
            )
            if new_id == 0:
                mtp.LIBMTP_Dump_Errorstack(self.handle)
                raise RuntimeError(f'Could not create folder: {"/".join(parts[:i])}')
            self._reload_folders()
        ptr = self._resolve_pointer(parts)
        if ptr is None:
            raise RuntimeError(f'Path not found: {remote_path}')
        return ptr.contents.folder_id

    def upload(self, local_path: str, remote_dir: str, skip_existing: bool = True) -> int:
        """Upload local_path into remote_dir (creating folders as needed).

        Returns the item_id of the new file, or -1 if skipped because a file
        with the same name already exists in remote_dir.
        """
        if not os.path.isfile(local_path):
            raise FileNotFoundError(local_path)
        parent_id = self.resolve(remote_dir, create=True)
        name = os.path.basename(local_path)
        if skip_existing and name in self._files_in(parent_id):
            return -1
        size = os.path.getsize(local_path)
        f = mtp.LIBMTP_new_file_t()
        f.contents.parent_id = parent_id
        f.contents.storage_id = self.storage_id()
        f.contents.filesize = size
        f.contents.filetype = LIBMTP_FILETYPE_UNKNOWN
        # Hold a Python-side reference so the bytes outlive the C call. Then
        # set the struct field. We deliberately never call LIBMTP_destroy_file_t
        # afterwards — it would free() this Python-owned pointer and SIGABRT.
        name_bytes = name.encode('utf-8')
        f.contents.filename = name_bytes
        rc = mtp.LIBMTP_Send_File_From_File(
            self.handle, local_path.encode('utf-8'), f, None, None
        )
        if rc != 0:
            mtp.LIBMTP_Dump_Errorstack(self.handle)
            raise RuntimeError(f'Upload failed (rc={rc}) for {local_path}')
        item_id = f.contents.item_id
        # Intentionally do NOT call LIBMTP_destroy_file_t: it would free()
        # `f.contents.filename`, which points to Python-owned memory, causing
        # SIGABRT. Hold the pointer + bytes so they outlive this call; let the
        # struct leak (process-lived, no big deal).
        self._leaked.append((f, name_bytes))
        if not skip_existing:
            return item_id
        # Skip-index update only if we actually consulted it; otherwise we never
        # built the index and don't need to maintain it.
        if getattr(self, '_file_index', None) is not None:
            self._file_index.setdefault(parent_id, set()).add(name)
        return item_id

    def _index_setdefault(self, parent_id: int) -> set:
        idx = self.__dict__.setdefault('_file_index', None)
        if idx is None:
            idx = self._build_file_index()
            self._file_index = idx
        return idx.setdefault(parent_id, set())

    def _files_in(self, parent_id: int) -> set:
        return self._index_setdefault(parent_id)

    def _build_file_index(self) -> dict:
        """One pass over the device's full file listing -> {parent_id: {filename, ...}}.

        We intentionally do NOT free the returned chain: doing so via
        LIBMTP_destroy_file_t in a loop crashed the process (SIGABRT) on macOS.
        Leaking is fine — this is a short-lived CLI. Hold onto the head pointer
        so cpython doesn't reclaim it underneath us.
        """
        idx: dict = {}
        files = mtp.LIBMTP_Get_Filelisting_With_Callback(self.handle, None, None)
        self._files_head = files  # keep alive for the life of this Kindle session
        cur = files
        while cur:
            fc = cur.contents
            if fc.filetype != LIBMTP_FILETYPE_FOLDER:
                name = fc.filename.decode('utf-8', 'replace') if fc.filename else ''
                idx.setdefault(fc.parent_id, set()).add(name)
            cur = fc.next
        return idx

    def listing(self, remote_path: str) -> list[tuple[str, str, int, int]]:
        """Return (name, kind, id, size) for entries directly under remote_path."""
        parts = _split(remote_path)
        target_id = 0
        children_iter = self._folders
        if parts:
            ptr = self._resolve_pointer(parts)
            if ptr is None:
                raise RuntimeError(f'Path not found: {remote_path}')
            target_id = ptr.contents.folder_id
            children_iter = ptr.contents.child

        out: list[tuple[str, str, int, int]] = []
        cur = children_iter
        while cur:
            out.append((self._name(cur), 'dir', cur.contents.folder_id, 0))
            cur = cur.contents.sibling

        files = mtp.LIBMTP_Get_Filelisting_With_Callback(self.handle, None, None)
        self._files_head = files  # see note in _build_file_index re: not freeing
        cur_f = files
        while cur_f:
            fc = cur_f.contents
            if fc.parent_id == target_id and fc.filetype != LIBMTP_FILETYPE_FOLDER:
                out.append((
                    fc.filename.decode('utf-8', 'replace') if fc.filename else '',
                    'file', fc.item_id, fc.filesize,
                ))
            cur_f = fc.next
        out.sort(key=lambda x: (x[1] != 'dir', x[0].lower()))
        return out


def cmd_ls(args: argparse.Namespace) -> int:
    with Kindle() as k:
        rows = k.listing(args.path)
        for name, kind, _id, size in rows:
            tag = '/' if kind == 'dir' else ''
            sz = '' if kind == 'dir' else f'  {size:>12,} B'
            print(f'{name}{tag}{sz}')
    return 0


def cmd_mkdir(args: argparse.Namespace) -> int:
    with Kindle() as k:
        fid = k.resolve(args.path, create=True)
        print(f'folder_id={fid}  {args.path}')
    return 0


def cmd_put(args: argparse.Namespace) -> int:
    with Kindle() as k:
        item = k.upload(args.local, args.remote_dir)
        print(f'uploaded item_id={item}  {os.path.basename(args.local)} -> {args.remote_dir}/')
    return 0


def cmd_shell(args: argparse.Namespace) -> int:
    import shlex
    with Kindle() as k:
        print('kindle shell — one session, many commands. type "help" or "quit".')
        while True:
            try:
                line = input('kindle> ').strip()
            except (EOFError, KeyboardInterrupt):
                print()
                break
            if not line:
                continue
            try:
                parts = shlex.split(line)
            except ValueError as e:
                print(f'parse error: {e}')
                continue
            cmd, rest = parts[0], parts[1:]
            try:
                if cmd in ('quit', 'exit'):
                    break
                if cmd == 'help':
                    print('  ls [PATH] | mkdir PATH | put LOCAL [REMOTE_DIR] |')
                    print('  sync LOCAL_DIR [REMOTE_DIR] [--all] | quit')
                elif cmd == 'ls':
                    path = rest[0] if rest else ''
                    for name, kind, _id, size in k.listing(path):
                        tag = '/' if kind == 'dir' else ''
                        sz = '' if kind == 'dir' else f'  {size:>12,} B'
                        print(f'{name}{tag}{sz}')
                elif cmd == 'mkdir':
                    if not rest:
                        print('usage: mkdir PATH'); continue
                    fid = k.resolve(rest[0], create=True)
                    print(f'folder_id={fid}  {rest[0]}')
                elif cmd == 'put':
                    if not rest:
                        print('usage: put LOCAL [REMOTE_DIR]'); continue
                    local = os.path.expanduser(rest[0])
                    remote = rest[1] if len(rest) > 1 else 'documents'
                    item = k.upload(local, remote)
                    print(f'uploaded item_id={item}  {os.path.basename(local)} -> {remote}/')
                elif cmd == 'sync':
                    if not rest:
                        print('usage: sync LOCAL_DIR [REMOTE_DIR] [--all]'); continue
                    local = os.path.expanduser(rest[0])
                    pdfs_only = '--all' not in rest
                    remote_args = [r for r in rest[1:] if r != '--all']
                    remote = remote_args[0] if remote_args else 'documents'
                    _do_sync(k, local, remote, pdfs_only)
                else:
                    print(f'unknown: {cmd}')
            except Exception as e:
                print(f'error: {e}')
    return 0


def _do_sync(k: 'Kindle', local_dir: str, remote_dir: str, pdfs_only: bool, force: bool = False) -> None:
    if not os.path.isdir(local_dir):
        raise RuntimeError(f'Not a directory: {local_dir}')
    uploaded = 0
    skipped = 0
    for dirpath, _dirnames, filenames in os.walk(local_dir):
        rel = os.path.relpath(dirpath, local_dir)
        remote = remote_dir if rel == '.' else f'{remote_dir}/{rel}'
        for fname in sorted(filenames):
            if fname.startswith('.'):
                continue
            if pdfs_only and not fname.lower().endswith('.pdf'):
                continue
            local = os.path.join(dirpath, fname)
            print(f'-> {remote}/{fname}', flush=True)
            item_id = k.upload(local, remote, skip_existing=not force)
            if item_id == -1:
                print(f'   (already on device, skipped)', flush=True)
                skipped += 1
            else:
                uploaded += 1
    print(f'sync done: {uploaded} uploaded, {skipped} skipped')


def cmd_sync(args: argparse.Namespace) -> int:
    with Kindle() as k:
        _do_sync(k, args.local_dir, args.remote_dir, args.pdfs_only, force=args.force)
    return 0


# ─── queue ─────────────────────────────────────────────────────────────────────
# A queue.txt at KINDLE_HOME/queue.txt collects items to send. One per line.
# Each item is one of:
#   * arxiv ID            e.g.  2604.09100  or  2604.09100v2
#   * URL                 http(s)://...  (arxiv links auto-detected; other pages -> Chrome-rendered PDF)
#   * local path          absolute or starting with ~/

ROOT = os.environ.get('KINDLE_HOME') or os.path.dirname(os.path.abspath(__file__))
QUEUE_PATH = os.path.join(ROOT, 'queue.txt')
WORKSPACE = os.path.join(ROOT, 'workspace')

_ARXIV_ID_RE = __import__('re').compile(r'^\s*(\d{4}\.\d{4,5})(v\d+)?\s*$')
_ARXIV_URL_RE = __import__('re').compile(r'arxiv\.org/(?:abs|pdf)/(\d{4}\.\d{4,5})(?:v\d+)?(?:\.pdf)?')
_SAFE_NAME_RE = __import__('re').compile(r'[/\\:*?"<>|\x00-\x1f]')


def _queue_read() -> list[str]:
    if not os.path.exists(QUEUE_PATH):
        return []
    lines = []
    with open(QUEUE_PATH, 'r', encoding='utf-8') as f:
        for ln in f:
            ln = ln.strip()
            if ln and not ln.startswith('#'):
                lines.append(ln)
    return lines


def _queue_write(items: list[str]) -> None:
    os.makedirs(os.path.dirname(QUEUE_PATH), exist_ok=True)
    with open(QUEUE_PATH, 'w', encoding='utf-8') as f:
        for it in items:
            f.write(it + '\n')


def _safe_filename(title: str, ext: str = '.pdf', limit: int = 180) -> str:
    re = __import__('re')
    name = _SAFE_NAME_RE.sub(' ', title).strip().rstrip('.')
    name = re.sub(r'\s+', ' ', name)
    if len(name) + len(ext) > limit:
        name = name[: limit - len(ext) - 1].rstrip()
    return name + ext


def _arxiv_title(arxiv_id: str) -> str:
    """Fetch paper title from arxiv API. Falls back to the ID if anything goes wrong."""
    import urllib.request, re
    url = f'https://export.arxiv.org/api/query?id_list={arxiv_id}'
    try:
        with urllib.request.urlopen(url, timeout=20) as r:
            xml = r.read().decode('utf-8', 'replace')
        # The feed has one <title> (the query name) followed by entry titles.
        # Take the SECOND <title> (the entry's).
        titles = re.findall(r'<title>([^<]+)</title>', xml, re.S)
        if len(titles) >= 2:
            return re.sub(r'\s+', ' ', titles[1]).strip()
    except Exception:
        pass
    return arxiv_id


def _download_pdf(url: str, out_path: str) -> None:
    import urllib.request
    req = urllib.request.Request(url, headers={'User-Agent': 'kindle-queue/1.0'})
    with urllib.request.urlopen(req, timeout=60) as r, open(out_path, 'wb') as f:
        while True:
            buf = r.read(64 * 1024)
            if not buf:
                break
            f.write(buf)
    if os.path.getsize(out_path) < 1024:
        os.unlink(out_path)
        raise RuntimeError(f'download too small (<1KB): {url}')


def _chrome_binary() -> str:
    """Locate a Chrome/Chromium binary for headless PDF rendering."""
    env = os.environ.get('CHROME_PATH')
    if env:
        return env
    candidates = [
        '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome',
        '/Applications/Chromium.app/Contents/MacOS/Chromium',
        '/usr/bin/google-chrome',
        '/usr/bin/chromium',
        '/usr/bin/chromium-browser',
    ]
    for c in candidates:
        if os.path.exists(c):
            return c
    raise RuntimeError('Chrome/Chromium not found for PDF rendering. '
                       'Install it or set CHROME_PATH.')


def _render_url_to_pdf(url: str, out_path: str) -> None:
    """Fetch a webpage, extract main content, render to PDF via headless Chrome."""
    import re, tempfile, urllib.request, subprocess
    req = urllib.request.Request(url, headers={
        'User-Agent': 'Mozilla/5.0 (Macintosh; Intel Mac OS X 14_0) kindle-queue/1.0'})
    with urllib.request.urlopen(req, timeout=30) as r:
        html = r.read().decode('utf-8', 'replace')

    # Try common main-content containers; fall back to <body>.
    content = None
    for pat in (
        r'<div[^>]*class="[^"]*entry-content[^"]*"[^>]*>',
        r'<article\b[^>]*>',
        r'<main\b[^>]*>',
    ):
        m = re.search(pat, html)
        if not m:
            continue
        start = m.end()
        close_tag = 'div' if 'div' in pat else ('article' if 'article' in pat else 'main')
        depth, i, end = 1, start, start
        open_re = re.compile(rf'<{close_tag}\b', re.I)
        close_re = re.compile(rf'</{close_tag}>', re.I)
        while i < len(html) and depth > 0:
            om, cm = open_re.search(html, i), close_re.search(html, i)
            if not cm:
                break
            if om and om.start() < cm.start():
                depth += 1; i = om.end()
            else:
                depth -= 1; end = cm.start(); i = cm.end()
        content = html[start:end]
        break
    if content is None:
        body = re.search(r'<body[^>]*>(.*)</body>', html, re.S | re.I)
        content = body.group(1) if body else html

    title_m = re.search(r'<title>([^<]+)</title>', html)
    title = title_m.group(1).strip().split('|')[0].strip() if title_m else url

    styled = f"""<!DOCTYPE html><html><head><meta charset="utf-8"><title>{title}</title>
<style>
  @page {{ size: 6in 8in; margin: 0.5in 0.6in; }}
  html {{ font-family: Georgia, serif; font-size: 11pt; line-height: 1.55; }}
  body {{ color: #111; }}
  h1 {{ font-size: 18pt; line-height: 1.25; margin: 0 0 0.3em; }}
  h2 {{ font-size: 14pt; margin-top: 1.6em; }}
  h3 {{ font-size: 12pt; margin-top: 1.4em; }}
  p {{ margin: 0 0 0.8em; }}
  blockquote {{ margin: 0.8em 0; padding-left: 0.8em; border-left: 2px solid #888; color: #333; font-style: italic; }}
  pre, code {{ font-family: Menlo, Consolas, monospace; font-size: 9.5pt; }}
  pre {{ background: #f4f4f4; padding: 0.6em; border-radius: 4px; white-space: pre-wrap; }}
  a {{ color: #003366; text-decoration: none; border-bottom: 1px dotted #888; }}
  img {{ max-width: 100%; height: auto; }}
  .meta {{ color: #666; font-size: 10pt; margin-bottom: 1.5em; }}
  .button-wrapper, .wp-block-button, nav, header, footer, aside, .comments, #comments {{ display: none; }}
</style></head><body>
<h1>{title}</h1>
<p class="meta">{url}</p>
{content}
</body></html>"""
    with tempfile.NamedTemporaryFile('w', suffix='.html', delete=False, encoding='utf-8') as tf:
        tf.write(styled)
        tmp = tf.name
    subprocess.run([
        _chrome_binary(),
        '--headless', '--disable-gpu', '--no-pdf-header-footer',
        f'--print-to-pdf={out_path}',
        f'file://{tmp}',
    ], check=True, capture_output=True, timeout=120)
    os.unlink(tmp)


def _stage_item(item: str, subdir: str | None = None) -> tuple[str | None, str | None]:
    """Stage one queue item into the workspace.

    Item syntax:
      <thing>                      — auto-named (arxiv title, page title, or basename)
      <thing> >> <custom_name>     — saved as <custom_name>.pdf (extension added if missing)
      <thing> :: <subdir>          — placed under workspace/<subdir>/ instead of default
      Both modifiers can be combined.

    Returns (staged_local_path, error_msg). On success error is None.
    """
    import shutil, urllib.parse
    item = item.strip()

    # Parse trailing modifiers. Canonical order is ` >> name :: subdir`.
    # We strip ` :: ` first (rightmost), then ` >> `, so the name can't accidentally
    # absorb the `::` clause.
    custom_name: str | None = None
    if ' :: ' in item:
        item, subdir_override = [s.strip() for s in item.rsplit(' :: ', 1)]
        subdir = subdir_override or subdir
    if ' >> ' in item:
        item, custom_name = [s.strip() for s in item.rsplit(' >> ', 1)]

    def _final_path(default_dir: str, default_name: str) -> str:
        d = os.path.join(WORKSPACE, subdir) if subdir else default_dir
        os.makedirs(d, exist_ok=True)
        if custom_name:
            name = custom_name if custom_name.lower().endswith('.pdf') else custom_name + '.pdf'
            name = _safe_filename(name[:-4], '.pdf') if name.lower().endswith('.pdf') else _safe_filename(name)
        else:
            name = default_name
        return os.path.join(d, name)

    # 1. arxiv ID?
    m = _ARXIV_ID_RE.match(item)
    arxiv_id = m.group(1) if m else None
    # 2. arxiv URL?
    if not arxiv_id:
        m2 = _ARXIV_URL_RE.search(item)
        if m2:
            arxiv_id = m2.group(1)

    if arxiv_id:
        default_dir = os.path.join(WORKSPACE, 'Papers')
        default_name = _safe_filename(_arxiv_title(arxiv_id))
        out = _final_path(default_dir, default_name)
        if os.path.exists(out) and os.path.getsize(out) > 1024:
            return out, None  # already staged
        try:
            _download_pdf(f'https://arxiv.org/pdf/{arxiv_id}.pdf', out)
            return out, None
        except Exception as e:
            return None, f'arxiv {arxiv_id}: {type(e).__name__}: {e}'

    # 3. local file path?
    if item.startswith('~'):
        item = os.path.expanduser(item)
    if os.path.isfile(item):
        default_dir = WORKSPACE
        default_name = os.path.basename(item)
        dest = _final_path(default_dir, default_name)
        if not os.path.exists(dest):
            shutil.copy2(item, dest)
        return dest, None

    # 4. URL → download (if .pdf) or render (otherwise)
    if item.startswith('http://') or item.startswith('https://'):
        default_dir = os.path.join(WORKSPACE, 'Articles')
        path = urllib.parse.urlparse(item).path
        if path.lower().endswith('.pdf'):
            default_name = _safe_filename(os.path.basename(path) or 'article', '.pdf')
            out = _final_path(default_dir, default_name)
            if os.path.exists(out) and os.path.getsize(out) > 1024:
                return out, None
            try:
                _download_pdf(item, out)
                return out, None
            except Exception as e:
                return None, f'download {item}: {type(e).__name__}: {e}'
        # else: render via Chrome headless
        try:
            # If we know the custom name, render directly to final path.
            if custom_name:
                out = _final_path(default_dir, _safe_filename('placeholder'))
                _render_url_to_pdf(item, out)
                return out, None
            # else: render to temp, then rename based on page title
            import tempfile
            tmp_out = tempfile.NamedTemporaryFile(suffix='.pdf', delete=False).name
            _render_url_to_pdf(item, tmp_out)
            import urllib.request, re
            with urllib.request.urlopen(urllib.request.Request(item, headers={
                'User-Agent': 'Mozilla/5.0 kindle-queue/1.0'}), timeout=20) as r:
                title_m = re.search(r'<title>([^<]+)</title>', r.read().decode('utf-8', 'replace'))
            title = title_m.group(1).strip().split('|')[0].strip() if title_m else 'article'
            final = _final_path(default_dir, _safe_filename(title))
            os.replace(tmp_out, final)
            return final, None
        except Exception as e:
            return None, f'render {item}: {type(e).__name__}: {e}'

    return None, f'unrecognized item: {item}'


def cmd_queue(args: argparse.Namespace) -> int:
    action = args.action
    if action == 'add':
        if not args.items:
            print('usage: queue add ITEM [ITEM ...]'); return 2
        cur = _queue_read()
        cur.extend(args.items)
        _queue_write(cur)
        print(f'queue now has {len(cur)} item(s).')
        return 0
    if action == 'list':
        items = _queue_read()
        if not items:
            print('queue is empty.')
            return 0
        for i, it in enumerate(items, 1):
            print(f'  {i:>2}. {it}')
        return 0
    if action == 'rm':
        if not args.indices:
            print('usage: queue rm N [N ...]'); return 2
        items = _queue_read()
        to_drop = {int(n) - 1 for n in args.indices}
        kept = [it for i, it in enumerate(items) if i not in to_drop]
        _queue_write(kept)
        print(f'removed {len(items) - len(kept)} item(s); {len(kept)} remain.')
        return 0
    if action == 'clear':
        _queue_write([])
        print('queue cleared.')
        return 0
    if action == 'sync':
        items = _queue_read()
        if not items:
            print('queue is empty; nothing to sync.')
            return 0
        print(f'staging {len(items)} item(s)...')
        staged_paths: list[str] = []
        failures: list[tuple[str, str]] = []
        for i, it in enumerate(items, 1):
            print(f'  [{i:>2}/{len(items)}] {it}', flush=True)
            path, err = _stage_item(it)
            if err:
                print(f'      FAIL: {err}')
                failures.append((it, err))
            else:
                print(f'      ok: {os.path.relpath(path, WORKSPACE)}')
                staged_paths.append(path)
        if not staged_paths:
            print('nothing staged successfully; queue unchanged.')
            return 1
        print(f'\nuploading {len(staged_paths)} file(s) to Kindle in one session...')
        with Kindle() as k:
            for path in staged_paths:
                # Choose remote dir based on workspace subdir
                rel = os.path.relpath(path, WORKSPACE)
                remote = 'documents/' + os.path.dirname(rel) if os.path.dirname(rel) else 'documents'
                print(f'-> {remote}/{os.path.basename(path)}', flush=True)
                k.upload(path, remote, skip_existing=False)
        # Rewrite queue with just the failures (so user can fix and retry)
        _queue_write([it for it, _ in failures])
        if failures:
            print(f'\n{len(failures)} item(s) kept in queue after failures:')
            for it, err in failures:
                print(f'  {it}\n      {err}')
        else:
            print('queue drained.')
        return 0
    print(f'unknown action: {action}')
    return 2


def main() -> int:
    p = argparse.ArgumentParser(description='Send files to a Kindle Scribe via libmtp (single session).')
    sub = p.add_subparsers(dest='cmd', required=True)

    p_ls = sub.add_parser('ls', help='List entries under a remote path')
    p_ls.add_argument('path', nargs='?', default='', help='remote path (default: root)')
    p_ls.set_defaults(func=cmd_ls)

    p_mk = sub.add_parser('mkdir', help='Create remote folder (recursive)')
    p_mk.add_argument('path')
    p_mk.set_defaults(func=cmd_mkdir)

    p_put = sub.add_parser('put', help='Upload one file')
    p_put.add_argument('local')
    p_put.add_argument('remote_dir', nargs='?', default='documents')
    p_put.set_defaults(func=cmd_put)

    p_sync = sub.add_parser('sync', help='Mirror a local directory tree to a remote folder')
    p_sync.add_argument('local_dir')
    p_sync.add_argument('remote_dir', nargs='?', default='documents')
    p_sync.add_argument('--all', dest='pdfs_only', action='store_false',
                        help='Upload all files, not just .pdf (default: PDFs only)')
    p_sync.add_argument('--force', action='store_true',
                        help='Skip the dedup index (avoids LIBMTP_Get_Filelisting; faster, may upload duplicates)')
    p_sync.set_defaults(pdfs_only=True, force=False, func=cmd_sync)

    p_sh = sub.add_parser('shell', help='Interactive prompt holding one session')
    p_sh.set_defaults(func=cmd_shell)

    p_q = sub.add_parser('queue', help='Manage the pending-uploads queue')
    q_sub = p_q.add_subparsers(dest='action', required=True)
    q_add = q_sub.add_parser('add', help='Append items: arxiv IDs, URLs, or local paths')
    q_add.add_argument('items', nargs='+')
    q_sub.add_parser('list', help='Show pending queue entries')
    q_rm = q_sub.add_parser('rm', help='Remove items by 1-based line number')
    q_rm.add_argument('indices', nargs='+')
    q_sub.add_parser('clear', help='Wipe the queue')
    q_sub.add_parser('sync', help='Stage every queued item and upload to Kindle in one session')
    p_q.set_defaults(func=cmd_queue)

    args = p.parse_args()
    return args.func(args)


if __name__ == '__main__':
    raise SystemExit(main())
