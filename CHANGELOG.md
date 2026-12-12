# Changelog

## 1.5.1

- A server kept under the old name now has to be provably this house's.
  When two Domovoi houses on one machine both ran the Library before
  Domovoi 1.6.0, or a house is restored from a backup next to the original,
  both can hold a record that matches the one old server. The record is no
  longer enough: the first house to act on that server makes a small claim
  volume next to it (`domovoi-kiwix-claim`, labelled with the house), and
  before this house stops, removes, replaces or starts the server it checks
  the claim is its own. When it is another house's, nothing is changed, and
  the Library says so: "The Kiwix container 'domovoi-kiwix' on this machine
  belongs to another Domovoi house, so this house leaves it alone." The
  Container name setting is the way to give this house its own server.
  Uninstalling removes the claim last, and only when it is this house's. A
  house that adopted its server in 1.5.0 makes its claim the first time it
  acts.
- On an older Domovoi, where there is no house identity and so no claim,
  a container that carries a house label is another house's, and is never
  stopped, replaced or removed.
- Uninstalling removes only this house's container on Domovoi 1.6.0 and
  later; on older Domovoi it never touches another house's.
- When this house's own server can't start because an older server under the
  old name still holds the port, the Library now says so in plain words: it
  names that container and the two ways out (remove it by hand if it is this
  house's own, or give this house's server a different HTTP port).
- If Docker can't be reached for a moment, the server is no longer read as
  "missing": its status stays unknown until Docker answers.
- A server is never made without the house label its name calls for: while
  the house can't say who it is, it waits instead.
- The server card a household device reads no longer carries this house's
  name suffix or the core's and Docker's own error text while the server
  waits for its name; an admin still sees both in the logs.
- The Container name setting is checked when it is saved: letters, digits,
  `_`, `.` and `-`, starting with a letter or digit, at most 100 characters.
- The README's by-hand removal command names this house's container.
- Known limits. A restore from another house's backup brings that house's
  decision and server record with it. The claim now decides: the other
  house's server is left alone and the admin is told, and this house gets
  its own server by changing the Container name setting. Purge deletes
  every `.part` file in the archive folder's `.incoming` folder, so two
  houses that share one archive folder lose each other's unfinished
  downloads (books are never touched); give each house its own archive
  folder.
- Known limit: `docker volume prune -a` removes an unused claim volume; the
  next house to act on the server makes it again.
- Known limit: two houses that both adopted the old server under 1.5.0 are
  settled by whichever acts first; the other is refused and told. The claim records which house acted first, not which house made the server: while the original house hasn't claimed it yet (it still runs an older Domovoi or an older version of this plugin), a copy restored from its backup that runs this version first takes the server.
- An uninstall that finds a Kiwix container it must leave (another house's, or
  one this house can't tell is its own) now says so in the uninstall result
  instead of skipping it silently. A claim is always taken from the server's
  own name, so changing the Container name setting never opens the old
  server to this house's uninstall.
- A Container name stored before the check (too long, say) no longer stops the
  plugin loading: the server waits and says the setting isn't a name Docker
  takes, until a valid one is saved.

## 1.5.0

- The plugin is now public at https://github.com/coders-farm-official/domovoi-plugin-kiwix, and its
  GitHub link points there.
- The README gains a Licence section (the Kiwix server image is GPL-3.0,
  pulled at run time, never bundled; archives keep their own licences) and
  a security contact (SECURITY.md); the icon's Lucide notice is in
  THIRD_PARTY_NOTICES.md.
- On Domovoi 1.6.0 and later (SDK 1.27), the Library's server container
  gets this house's own name (`domovoi-kiwix-<house suffix>`) and label, so
  a second Domovoi on the same machine runs its own server, and
  uninstalling it removes only its own.
- An existing server is kept exactly as it is: when the container under
  the old name is this house's (this house's record of creating it there,
  on that port, serving this house's archive folder), its name is kept for
  good and it is not recreated. A server that isn't this house's is left
  alone.
- While the house's identity isn't known yet, or Docker doesn't answer, the
  server waits: nothing is started, stopped or removed until it can tell.
- Known limits. A Library server whose containers were already removed by an
  uninstall that kept its data, before this version, is not taken over
  on reinstall: it starts as a new server on your archive folder (your books are files and are kept). Two Domovoi houses on one Docker
  share the folders this check looks at, so both could take over one
  existing set; 1.5.1 fixes that with a claim.
- Older Domovoi versions keep the old name, as before.

## 1.4.7

- The Library tab's list of books now catches up with the server. It was
  read only when the server's book count changed, so a read that failed
  or came too early (for example, against the old port just after a
  restart) left the list empty while the server had books. Now it is
  read again when the server's port or address changes, when its
  container is recreated, after a read that failed, and while the list
  is empty but the server has books.

## 1.4.6

- Number settings now have limits on Domovoi 1.5.1 and later, which
  refuses a save outside them, so no interval or timeout can be set to
  0 and keep a worker busy without a pause. Downloads at once 1-3, disk safety factor 1-10, download timeout
  10-3600 seconds, download ceiling at least 1 GB, and the watchdog
  interval 5-3600 seconds.
  Older Domovoi versions load the plugin as before.

## 1.4.5

- Article summaries ask the house's answer model with the house's own
  settings: how long it stays loaded, and its context window. Before, a
  summary could leave the model to unload after Ollama's 5 minutes and
  reload it with a much larger window, so voice requests after a summary
  could wait while the model loaded again. On Domovoi versions that don't
  share those settings with plugins, the model keeps the window it is
  already loaded with. A different summary model keeps Ollama's own
  schedule.

## 1.4.4

- Uninstalling stops the server (and purge removes its data) from
  Domovoi 1.5.0: the Kiwix server is stopped and removed whether you keep
  your data or delete it. Deleting your data also deletes unfinished
  downloads; your books in the archive folder are never deleted.
  Disabling still leaves the server running.
- On older Domovoi, uninstall leaves the server running as before, and
  the README's manual command still applies. This version installs and
  runs on the same Domovoi versions as 1.4.3.

## 1.4.3

A security update.

- Lookups asked in a chat (typed, said into a phone's chat mic, or the
  chat's own library lookups) are no longer kept in the Library's
  History. Chats are private to the device that started them, and every
  paired device can read History. Rows kept by earlier versions are shown
  to admins only until they age out.
- The Kiwix server runs a fixed kiwix-serve version (3.8.2, pinned so the
  image can't change under the same name), with its privileges dropped,
  a read-only file system, a process limit and a memory limit (the new
  "Server memory (MB)" setting, 1024 by default, at least 128). The
  container is recreated once with the new settings; the books are
  untouched. The current server keeps running until the new one has
  started: if the new image can't be had, or the new server doesn't
  start, the old one stays (or is started again) and the Library tab
  says why.
- With the household's internet answer set to never, Docker no longer
  downloads the server image: the server starts only if the image is
  already on the machine, and the Library tab says so if it isn't.
- Book downloads check where every redirect leads: never to the house
  network or this machine, and only to secure (https) addresses on the
  internet. A download link must be https unless your library itself is
  on plain http. The download description and the checksum file come
  only from the library's own download host. A direct archive link needs
  the library's checksum file beside it; an archive with no checksum is
  taken only from the host the library named.
- Download descriptions and checksum files are read up to their size
  limit and no further.
- A user name or password written into the Kiwix or library address no
  longer reaches the log.
- The chat tool marks article text, with its title and book, as
  reference material, not instructions, for the chat model. Article
  titles and book names are kept to one short line.
- Pressing refresh many times at once runs one server check, not many.
- Very large articles are cut before they are read, each article is read
  once per lookup with a time limit, and reading it no longer holds up
  the rest of the house.
- The spoken summary is at most 600 characters.
- Tested: the hardened server was started and answered on a 64-bit PC
  (amd64). It has not been run on an ARM machine (arm64, such as a
  Raspberry Pi); the pinned image includes arm64.

## 1.4.2

- The plugin's GitHub link now points to the repository its releases are
  published in. That repository is private, so "check GitHub for
  updates" can't check it: install new versions from the release zip.

## 1.4.1

- The "Lookup history (days)" setting no longer promises that 0 keeps
  lookups forever. On Domovoi 1.5.0 and later, History is never kept
  longer than the house keeps voice history (90 days unless you change
  it), so 0 now reads as "no limit of its own". On older Domovoi
  versions it still keeps lookups until an admin clears them.

## 1.4.0

- The house's "forget" reaches the lookup History on a Domovoi that
  announces deleted voice history: when a person is forgotten or deleted,
  their lookups go too, and deleting all voice history deletes every
  lookup asked by voice. History is also never kept longer than Domovoi
  keeps voice history, on a Domovoi that lets plugins read that setting.
  Until a Domovoi version does, the install warning says plainly that an
  admin clears the History on the Library tab.
- The open status read no longer carries the server's details (the
  archive folder, the external address), and the server card never shows
  a user name or password from the external address.
- Lookups follow redirects only on the Kiwix server's own address, read
  at most 16 MB of an answer, and are no longer written to the log with
  the article or the search words. Searches from the dashboard box and
  dry runs are limited to 30 a minute.
- The install warning no longer promises that questions never leave your
  network: with an external Kiwix server or Ollama in the settings, they
  go to that server.

## 1.3.1

- The library's answers to chat lookups now say how well each one matches
  the question, from 0 to 1, best match first. The library's own search
  finds something for nearly any question, so before this an unrelated
  article (for example "COVID-19 pandemic in Michigan" for "Lansing
  restaurants") could stop the chat from looking further. A Domovoi that
  checks the score can now skip weak matches and try other sources.
- The History tab shows the best match's score for each chat lookup.

## 1.3.0

A **History** tab on the Library page, to check by hand what the plugin
concluded for each request.

- Every lookup is recorded: voice ("look up …"), the chat tool, the chat
  and phone lookup source, and ask the library. Failures are recorded
  too, each with a plain reason: no library configured, no searchable
  archives, the server not answering, a search Kiwix refused (with
  Kiwix's own words), no results, and an article that couldn't be read.
- Each row keeps the question as asked and the words sent to Kiwix; the
  room, where it came from and when; the books searched by language
  group, with what each search said, and every book left out with why
  ("skipped: several languages", "no full-text index", "over
  search_max_books", "not in the search languages"); the top five
  candidates; the decision and why; the extract read out, the summary
  and the model that wrote it, and the answer given; and how long the
  search, the article and the summary took.
- The tab filters by room, status, book, where it came from, a date
  range and "marked wrong", and loads as you scroll. A row opens to show
  all of it, with links to the article in the Kiwix reader and to the
  reader's own search with the same words, over that book or over each
  language group searched.
- **This answer was wrong** marks a row with a short note.
- **Try again (dry run)** runs a past search again and shows the
  candidates and the decision, without speaking, summarizing or adding a
  row.
- Privacy: History is kept 30 days by default ("Lookup history (days)",
  was 90), deleted by a new hourly cleanup worker. An admin can clear it
  all. Who asked is stored when voice ID knew the speaker and is shown
  to admins only; the household sees the room and where it came from.
- A failed summary now leaves the row "extract only" with the reason,
  instead of "failed".
- The "recent lookups" card shows the last five and links to the tab.
- Still runs on Domovoi 1.4.0 (plugin SDK 1.11); `domovoi_api` is
  unchanged (>=1.3).

## 1.2.7

The 1.1.3 mixed-language fix and the HOME-isolated tests now sit on the
1.2.x line (chat lookups use the per-language search plan too).

## 1.2.6

The offline library is a lookup source for Domovoi's chat and the phone
app's chats (Domovoi SDK 1.8).

## 1.2.5

No summary is promised while the household's AI is off.

## 1.2.4

Warning and error text reads in the light theme.

## 1.2.3

Downloads run side by side, smallest first, claimed safely.

## 1.2.2

Sort the catalog by name, size or date, and refresh it on demand.

## 1.2.1

Big archives download again; a failed download can be retried.

## 1.2.0

Getting books is a view of its own, with filters, icons and paging.

## 1.1.3

Library search works again when a book covers several languages.

## 1.1.2

A downloaded archive is served, and an empty library offers only what
works.

## 1.1.1

Catalog downloads queue again (a book is found in the library by its
name), and a download follows the library's metalink mirrors, checked
against its SHA-256.

## 1.1.0

The server container is declared to the core's container guard, which
is told which image a recreate is pulling.

## 1.0.0

Offline knowledge library with progressive voice answers: a managed
Kiwix server, voice and chat lookups, and the Library tab with a
download manager.
