# domovoi-plugin-kiwix

A [Domovoi](https://github.com/coders-farm-official/domovoi) plugin that
gives your household an **offline knowledge library**. Published by
Coders Farm, MIT licensed.

> "look up quantum entanglement" · "what does the encyclopedia say about sourdough"

On install it provisions a [Kiwix](https://kiwix.org) server (Docker)
over your ZIM archives — Wikipedia, WikiMed, iFixit, Wiktionary,
whatever you keep — and wires them into the assistant three ways:

1. **Progressive voice answers.** The article's lead sentences speak
   *immediately* (extractive — deterministic, offline, sub-second).
   While you listen, the local Ollama model summarizes the full article
   in the background, and the room hears a follow-up when it's ready:
   *"About Sourdough — what I've summarized here is: …"* (rides
   `sdk.speech`, which waits out in-flight speech, so the hand-off
   finishes the current sentence naturally). With the managed server and the
   house's own Ollama, questions stay on your network; pointed at an
   external Kiwix server or Ollama, they go to that server.
2. **Chat grounding.** The handler is chat-exposed: in chat mode the
   tool model consults your archives mid-conversation and answers with
   `[Source: …]`-tagged extracts — RAG over your offline library, no
   extra plumbing.
3. **A Library tab** — server status, an ask-the-library search box,
   the shelf (every archive with size/language/index status), a
   **download manager** browsing the official Kiwix catalog
   (resumable, disk-guarded, multi-GB), and a **History** tab: every
   lookup, failures included, with what was searched and why that
   answer was picked (since 1.3.0).

## Install

Dashboard → **Plugins** → install, with the GitHub URL
`https://github.com/coders-farm-official/domovoi-plugin-kiwix`, the zip from this repository's
[releases](https://github.com/coders-farm-official/domovoi-plugin-kiwix/releases) (check it against the release's `SHA256SUMS`),
or a zip you build with `domovoi plugin pack .`. Requirements: the `docker` CLI. No Python dependencies.

Archives come from two directions, both live from the first tick:

* **Download manager** — Library tab → **get books** (or **add books**
  at the top of "your library") → get. Since 1.2.0 the catalog is a view
  of its own, the first one while the shelf is empty: text search, a
  language filter filled from the catalog's own language list (your
  first search language is the default), shelves on the catalog's
  categories and tags (wikipedia, medicine, how-to, books, dev docs,
  q&a, travel, dictionary, talks, courses), and a size filter (under
  1 GB, 1–10 GB, any), all combined and loaded as you scroll. Each book
  shows its icon, size, date, languages, whether it is text only, and
  get, or that it is queued, downloading, downloaded or already on the
  shelf. Since 1.2.2 it sorts by name (the default), size either way or
  newest, and keeps the library's own best-match order for a search
  unless you pick a sort. The library can't sort, so the Domovoi
  server fetches the whole catalog (about 3,700 books, 4 MB, in pages
  of 500, at most 50,000 entries), keeps it a day, and filters, sorts
  and pages it itself: the order holds across every page. **refresh
  catalog** fetches it again (one fetch at a time, at most every five
  minutes; a failure keeps the old copy and says why; hidden while
  internet access is off). If the catalog can't be fetched the list is
  in the library's own order and says that sorting needs it.
  Since 1.2.3 up to **Downloads at once** archives (1-3, default 2)
  download side by side, each with its own progress; when one
  finishes, the smallest waiting book starts next, so a small book
  never waits behind a huge one. A book starts only when the disk
  holds what the running downloads still have to write plus this one
  (times the disk safety factor); otherwise its row fails saying so.
  Each running download is claimed by the core process running it and
  kept alive by a heartbeat: after a restart a row the old process
  left behind goes back to the queue and resumes from its partial
  file, and no row ever runs twice. Cancel and retry work per
  download while others run.
  shelf. Icons are fetched by the Domovoi server and handed to the
  browser, which never reaches the internet itself. Downloads resume
  after interruptions and are refused when disk headroom is
  insufficient.
* **Drop-folder** — put `.zim` files in the archive folder (default
  `~/Kiwix/zims`); the watchdog notices within a minute and recreates
  the container with the new shelf. Good starters: Simple English
  Wikipedia (~250 MB), WikiMed (~2 GB), iFixit (~3 GB), Wiktionary
  (~1 GB) — or full English Wikipedia if you have ~90 GB to spare.

The Kiwix reader itself is at port **9467** ("ZIMS" on a phone keypad)
for browsing on any LAN device.

## Settings (dashboard → Settings → Plugins → Kiwix)

| Setting | Default | Notes |
|---|---|---|
| Manage the server | on | Off = point the tab at an existing kiwix-serve via "External server URL". |
| HTTP port | `9467` | Container recreates within a tick on change. |
| Archive folder | `~/Kiwix/zims` | Mounted read-only; `.incoming/` stages downloads. |
| Search languages | `eng` | Comma-separated 3-letter codes; voice searches archives in these languages (full-text-indexed ones only). |
| Spoken summaries | on | The progressive second answer via local Ollama (`llama3.2:3b` by default). Off = extract-only. Also extract-only while the household's AI features are off (Settings → Models; cores with SDK 1.7+): no follow-up is promised and the lookup shows `extract only`. |
| Title-suggest fallback | off | Kiwix's private API — useful, but may change without notice. |
| Lookup history | 30 days | How long History keeps each lookup, never longer than Domovoi keeps voice history (on a Domovoi that says how long that is: 1.5.0 and later). 0 sets no limit of its own: lookups then follow the house's voice history, or stay until an admin clears them on older Domovoi versions. A cleanup worker deletes older rows every hour. Was 90 days before 1.3.0. |
| Download timeout | 120 s | Per connect/read/write; a stalled mirror fails the row instead of hanging the worker. |
| Download ceiling | 200 GiB | Only used when the library declares no size — a declared size (plus slack) wins. |

## How it behaves

* Deliberate stops stick (desired-state watchdog, the house blueprint);
  disabling leaves the container running.
* Uninstalling stops the server (and purge removes its data) from
  Domovoi 1.5.0 (plugin 1.4.4 or later), whether the plugin is enabled
  or disabled: the server container (and a `<name>-previous` one an
  interrupted update left behind) is stopped and removed, with **keep**
  and **purge** alike.
  **Purge** also deletes the unfinished downloads (the `.part` files in
  the archive folder's `.incoming` folder; two houses sharing one archive
  folder share that folder too, so give each its own), and Domovoi deletes the
  plugin's lookup history, download list and settings. Your books are
  never deleted: they live in the archive folder you chose (default
  `~/Kiwix/zims`), not in the plugin's data folder; only if you pointed
  the archive folder inside the plugin's own data folder
  (`~/.domovoi/plugins/data/kiwix`) does purge take them with it.
* On older Domovoi, uninstall leaves the server running as before, and
  so does an uninstall whose cleanup failed (Docker not running, say: the
  uninstall still completes and says so). Remove it by hand with
  `docker rm -f <this house's container>` (your archives are just files and
  are never touched). Its name is in the Library tab's server card; to
  list this house's with Domovoi 1.6.0 or later, run
  `docker ps -a --filter label=org.domovoi.house=<your house suffix>`. Only
  a server kept under the old name (`domovoi-kiwix`) is named by the bare
  name, and only on older Domovoi or after an upgrade kept it.
* Library search never mixes languages (kiwix-serve refuses a search
  that does): archives are searched one language at a time, in the
  order of the biggest book. Since 1.1.3 a book that lists several
  languages (a TED collection, say) no longer breaks every search; it
  is left out of full-text search, because kiwix-serve refuses it even
  on its own, and is still found by title when the title-suggest
  fallback is on. A search the server refuses now says so, instead of
  "isn't answering".
* Since 1.2.7 the chat/phone lookup source searches the same way: one
  /search per language group, the first group with hits wins, and a
  multi-language book is left out (1.1.3's fix, which had only been on
  the 1.1.x line, is now on the 1.2.x line; no release carried both).
* Archives without a full-text index are shelved and readable but
  excluded from voice search (the catalog's `_ftindex` tag drives it).
* No archives yet = an honest `no archives yet` state, not a crash
  loop — kiwix-serve won't start with zero ZIMs, so the container
  waits for your first one. Since 1.1.2 the Library tab says so in one
  line (it starts by itself with its first book; download one, or drop
  `.zim` files into the archive folder, named by its real path) instead
  of offering start and recreate, which could do nothing yet. With the
  shelf empty, "get archives" comes first and lists a few small English
  books (Best of Wikipedia, WikiMed, Wikipedia 100, Python Docs; the
  smallest flavour of each) without a click. If the catalog can't load,
  it says whether internet access is turned off (Settings → Internet) or
  the library didn't answer, and points at the folder. A finished
  download refreshes the server at once, and **refresh** with a file
  just dropped in starts it on the spot; the page shows when it last
  checked. A server you stopped on purpose reads `stopped` and offers
  start, because it won't start by itself.
* The container runs as the Domovoi service's own user (`--user
  uid:gid`) on Linux and WSL. The services run under a 0027 umask, so a
  downloaded archive is readable by its owner and group only; before
  1.1.2 the image's own user couldn't open it, kiwix-serve skipped it,
  and the tab said `online · 0 archives` after a finished download. A
  container made by an older version is recreated by itself after the
  upgrade (nothing to re-download), and a server that opens none of the
  folder's archives now reads `error` with the reason.
* Archives the catalog marks without a full-text index (iFixit, DevDocs
  among them) are readable in the reader but the search box and voice
  lookups can't search them; the shelf marks them `no text index`.
* Since 1.2.6 the library is also a **lookup source** for Domovoi's chat
  and the phone app at home (Domovoi SDK 1.8): their lookups search it
  first, before Wikipedia and the web. It is a *local* source, so it is
  asked without the internet question, also while the internet answer is
  No, and a reply that used it says "from your offline library". It
  answers only while the Kiwix server is on your network (the managed
  one, or an external URL on the LAN). Since 1.4.3 its searches are not
  recorded in History: a chat is private to its device (and the house's
  admins), so the words it looks up are too. On an older Domovoi nothing
  changes.
* Failure modes speak plainly: server down → "the knowledge server
  isn't answering"; no match → "the offline library doesn't seem to
  cover that"; summarization down → the instant extract already
  answered, and the Library tab still shows everything.

## History (since 1.3.0)

The Library page's **history** tab lists every lookup asked in a room
or on the Library page, newest first: voice ("look up …"), the chat tool
in a spoken conversation, and ask the library. Since 1.4.3 a lookup
asked in a chat (typed, said into a phone's chat mic, or the chat's own
lookup) is not recorded: chats are private to the device that started
them, and History is read by every paired device. Rows from such
lookups kept by earlier versions are listed for admins only until they
age out. Failures are recorded too:
no library configured, no searchable archives, the server not
answering, a search Kiwix refused (with Kiwix's own reason), no
results, and an article that couldn't be read. Filters: room, status,
book (the book answered from, or any candidate's), where it came from,
a date range and "marked wrong"; it loads as you scroll.

Open a row to see:

* the question as asked and the words actually sent to Kiwix;
* where it came from (room, origin) and when;
* the books searched, by language group, with what each search said
  ("8 hits", "no hits", "refused by server: …", "not searched: an
  earlier group matched"), and every book left out with why ("skipped:
  several languages", "no full-text index", "over search_max_books (8)",
  "not in the search languages (fra)");
* the top candidates (up to 5: title, book, path, snippet);
* the decision and why ("top full-text match: first of 8 full-text hits
  in the eng group", "title-suggest fallback", "no results", "refused by
  server: …");
* the extract read out, the AI summary and the model that wrote it, and
  the answer given (what was spoken, or what the chat got back);
* the timings of the search, the article fetch and the summary.

Links open the article in the Kiwix reader, and run the reader's own
search with the same words over the book answered from ("search this
book") or over each language group searched ("search all eng books").
**This answer was wrong** marks a row with a short note (and can be
taken back); **try again (dry run)** runs the same search now and shows
the candidates and the decision, without reading the article, speaking,
summarizing or adding a row.

Privacy: History stays on the Domovoi server and is deleted after
"Lookup history (days)" (30 by default), and never kept longer than
Domovoi keeps voice history once Domovoi lets plugins read that setting.
An admin can clear it all. Since 1.4.0, when Domovoi announces that
voice history was deleted (a person's "forget me", deleting a person, or
deleting all voice history), the matching lookups are deleted too: that
person's, or every lookup asked by voice. **Domovoi versions that don't
announce it yet (1.4.x and, until it lands, 1.5.0) don't reach this
History**: an admin clears it on the Library tab.
**Who asked** is stored when voice ID knew the speaker, and shown only
to an admin (an admin session, or the admin dashboard cookie); the
household token gets the room and the origin, never the person. The
recent-lookups card on "your library" shows the last five and links to
the tab.

## Docker names: one machine, more than one house

From 1.5.0, on a Domovoi core with SDK 1.27 (Domovoi 1.6.0) or later, the
server is this house's own: `<Container name>-<house suffix>`
(`domovoi-kiwix-1a2b3c4d`), labelled `org.domovoi.house=<suffix>`. A
second Domovoi on the same machine runs its own Library server, and
uninstalling it removes only its own.

**An existing server is kept exactly as it is.** Before its first start on
such a core the plugin looks once at the container under the setting's
name (`domovoi-kiwix`). When it is this house's (this house's own record
says it created it there, on the port it publishes, and it serves this
house's archive folder), that name is kept for good: nothing is renamed or
recreated. Otherwise (nothing there, or another house's) this house's
server gets the new name.

**A record is not proof, so a kept server carries a claim.** Both of two
houses that ran the plugin before 1.6.0 can hold a record that matches the
one old server, and a house restored from a backup carries the original's.
From 1.5.1 the first house to act on the server makes a small labelled
volume (`domovoi-kiwix-claim`), and before this house stops, removes,
replaces or starts the server it checks the claim is its own. If it is
another house's, nothing is changed and the Library says "The Kiwix
container 'domovoi-kiwix' on this machine belongs to another Domovoi house,
so this house leaves it alone": change the **Container name** setting to run
this house's own server. A restore from another house's backup behaves the
same way: the claim decides, and the other house's server is left alone.
Uninstalling removes the claim last, and only when it is this house's. On an
older Domovoi there is no claim, but a container carrying a house label is
never touched.

Known limits: `docker volume prune -a` removes an unused claim volume, and
the next house to act makes it again; two houses that both adopted under
1.5.0 are settled by whichever acts first. The claim records which house acted first, not which house made the server: while the original house hasn't claimed it yet (it still runs an older Domovoi or an older version of this plugin), a copy restored from its backup that runs this version first takes the server.

If this house's own server can't start because an older server under the old
name holds the port, the Library names that container and the two ways out:
remove it by hand (if it is this house's), or give this house's server a
different HTTP port.

Until the core knows the house's identity (its database not answering at
boot), or while Docker doesn't answer, the server is not started, stopped
or removed; its last error says it is waiting. On an older core the old
name stays, as before. Your archives are files in the archive folder and
are never touched by any of this.

## Watched by the container guard

From 1.1.0, on a Domovoi core with SDK 1.5 or later, the core's container
guard watches `domovoi-kiwix` (this house's name for it from SDK 1.27;
the manifest's `[[containers]]`, and
`guard.py` for its live name, image and state): if it goes missing, stops
or keeps restarting the dashboard and paired phones are told; if it runs
a different image than the one the plugin created it with, or with
privileged/host settings, that is treated as tampering. A recreate after
a new archive or a settings change, a deliberate stop, the empty library
before the first archive, and **Manage the server** off never alert. Since
1.4.3 the default image is a fixed kiwix-serve version pinned to its
digest (`provision.DEFAULT_IMAGE`), so the guard checks the very image,
and it changes only with a plugin release. A tag of your own in the
**Docker image** setting is checked by repository and tag only. On an
older core nothing is watched and the plugin works as before.

The container runs with no Linux capabilities, `no-new-privileges`, a
read-only file system (the archives are mounted read-only too), at most
256 processes and a memory limit (**Server memory (MB)**, 1024 by
default). Its port is published on the host's interfaces because the
household's browsers open the reader at the house's own address; the
core itself reaches it on 127.0.0.1. With the household's internet answer
set to never, Docker is told not to pull the image: the server starts
only if the image is already on the machine.

## What a download may be

Queueing an archive is admin-gated, and the URL itself is checked
before anything is written:

* it must be on the configured library's origin ("Remote catalog URL"),
  or on the origin that library's catalog entry for that book names
  (the book is looked up by its name; any of its flavours, maxi, nopic
  or mini, may be picked) — anything else is refused with a `400` and a
  reason, which the page shows as a sentence;
* the file lands as a plain `<name>.zim` basename inside the archive
  folder, taken from the URL but never as a path (query strings and
  separators are dropped; an unusable tail falls back to the book's own
  name);
* the transfer has a per-operation timeout ("Download timeout") and a
  ceiling — the size the library declared plus a little slack, or the
  "Download ceiling" setting when it declared none;
* library links are `.meta4` metalink descriptions. They are read and
  followed to the archive: a mirror on the description's own host first,
  then (only when the description states the archive's SHA-256) the
  other mirrors it lists, over https and on the internet only, trying
  the next when one is down. The finished file must start with the ZIM
  magic bytes and, when the description gave them, match its size and
  SHA-256 before it is installed. A description, an error page or a
  swapped file is deleted and the row fails saying so, instead of a
  30 KB "archive" the server cannot open. (Since 1.1.1: before it, every
  library download was refused, first as "not listed by the library",
  then as "refusing to guess".)
* a description is read whole, up to 16 MB, and never cut short. It lists
  a SHA-1 for every 4 MiB piece, so it grows with the archive (the full
  English Wikipedia's is 1.8 MB); 1.2.0 read only the first 256 KB, and
  every archive over about 17 GB (full Wikipedia, the larger Gutenberg
  shelves) failed with "no archive ... and no checksum". Since 1.2.1,
  when a description states no SHA-256, the library's own
  `<archive>.sha256` file beside the archive is read over https from the
  same host and used instead; with no checksum anywhere the row fails
  with a sentence that says to download the file yourself and drop it
  into the archive folder. A failed row has a **retry** button: the same
  row is queued again after the same checks (the library still offers
  the URL, disk headroom, no other row for the book), and a partial file
  resumes.

## Who may call what

The Library tab's search box (`POST /api/plugins/kiwix/lookup`) and its
status refresh (`POST /api/plugins/kiwix/probe`) are household actions:
they take the household token every paired browser and phone sends
(`X-Device-Token`), or an admin session, on the dashboard AND on the
core's own `/v1/plugins/kiwix/lookup` and `/probe`. A caller with no
credential gets `401` — a lookup is recorded in the recent-lookups feed
and a probe runs the docker CLI, so neither is open to the LAN. Starting,
stopping or recreating the server and queueing or cancelling a download
need an admin session.

The Library tab's one read, `GET /api/plugins/kiwix/overview`, carries
the recent-lookups feed (the room each question came from, the question,
the extract and the summary), so it is a household read too: the
household token (header, or `?device_token=`), an admin Bearer or the
admin dashboard cookie; no credential is `401`. A browser that has not
been paired sees the "pair this browser" prompt instead of the tab. It
also carries the archive folder's path (`archive_folder`), which no open
read or realtime snapshot does. The sidebar badge (a count of active
downloads), the remote-catalog listing and the starter list
(`GET /api/plugins/kiwix/starter`) stay open, as do (since 1.2.0) the
catalog's languages and categories (`/catalog-facets`) and a book's icon
(`/illustration/<uuid>`): public listings of the configured library,
fetched by the Domovoi server. An icon must be a small PNG, JPEG, GIF or
WebP (checked by its first bytes, never SVG) and is cached in memory; a
filter value that isn't a plain word is refused with `400` before the
library is asked.

History (since 1.3.0): `GET /api/plugins/kiwix/history` is a household
read (same credentials as the overview); the person who asked is in its
rows for an admin only. Marking an answer wrong
(`POST …/history/<id>/wrong`) and the dry run (`POST …/history/<id>/dry-run`)
are household actions on both hops; clearing all History
(`POST …/history/clear`) needs an admin session. The overview's
recent-lookups feed and its realtime snapshot never carry the person.
A lookup from the household token (the dashboard search box or a dry
run) is limited to 30 a minute for the house (`429` past that).

Since 1.4.0 the core-side status read (`/v1/plugins/kiwix/state`) no
longer carries the server row, and every server card the household or
the realtime snapshot sees has any user name or password taken out of
the external URL. The plugin follows redirects only on the Kiwix
server's own address, reads at most 16 MB of an answer (64 MB of a
catalog listing), and logs a lookup's request with the article path and
search words left out.

Since 1.1.2 the status refresh also starts the server when the library
was waiting for its first archive and one is now in the folder (the
container the watchdog would create within a minute anyway).

## Licence

MIT. See [LICENSE](LICENSE). The plugin icon is adapted from
[Lucide](https://lucide.dev) (ISC); its notice is in
[THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).

The plugin bundles no Kiwix software and no archives. Docker pulls the
Kiwix server image (`ghcr.io/kiwix/kiwix-serve`, GPL-3.0) when the plugin
provisions its server, and runs it as a separate container; the plugin
talks to it over HTTP. ZIM archives are downloaded only when you choose
them, and each keeps its publisher's licence (Wikipedia's text is
CC BY-SA 4.0, which the plugin names when it reads from it).

## Security

Found a security problem? Please don't open a public issue. Report it
privately as described in [SECURITY.md](SECURITY.md).

## Development

```bash
domovoi plugin dev ./domovoi-plugin-kiwix     # register in place
python -m domovoi.main                         # restart core to load
pytest                                         # unit + DB tiers
KIWIX_INTEGRATION=1 pytest tests/test_integration_real.py   # real server
domovoi plugin pack .                          # installable zip
```

The opt-in integration test runs the REAL kiwix-serve image over a
real (tiny) Wikipedia ZIM and is the authoritative check of the
external contract. It has already caught: the image entrypoint pinning
`--port=8080`, `books.name` rejecting `-z` date-stripped aliases (we
target `books.id` UUIDs instead), and two HTML-extractor bugs on
modern Wikipedia markup. Needs `sdk.speech`, so core SDK >= 1.1.
