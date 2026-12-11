/* Library page — the kiwix plugin's dashboard page.
 *
 * Loaded per the plugin manifest ([web].scripts), Babel-compiled,
 * exported ONLY through window.DomovoiPlugins.kiwix.pages.LibraryPage.
 *
 * Data sources (all under the plugin's own API prefix):
 *   * GET  /api/plugins/kiwix/overview            — one fetch, everything
 *   * POST /api/plugins/kiwix/lookup              — dashboard search
 *   * GET  /api/plugins/kiwix/history             — History, a page at a time
 *                                                   (filters; who asked: admins)
 *   * POST /api/plugins/kiwix/history/<id>/wrong  — the wrong-answer flag
 *   * POST /api/plugins/kiwix/history/<id>/dry-run — the same search again,
 *                                                   recorded nowhere
 *   * POST /api/plugins/kiwix/history/clear       — clear all (admin)
 *   * GET  /api/people                            — names for who asked (admin view)
 *   * GET  /api/plugins/kiwix/remote-catalog      — the library, a page at a
 *                                                   time (limit + cursor)
 *   * GET  /api/plugins/kiwix/catalog-facets      — its languages + categories
 *   * GET  /api/plugins/kiwix/catalog-status      — when the server's copy of
 *                                                   the whole catalog was fetched
 *   * POST /api/plugins/kiwix/catalog-refresh     — fetch it again (household,
 *                                                   rate-limited on the server)
 *   * GET  /api/plugins/kiwix/illustration/<uuid> — a book's icon, via the core
 *   * GET  /api/plugins/kiwix/starter             — a few small books for an
 *                                                   empty shelf
 *   * POST /api/plugins/kiwix/downloads[...]      — queue/cancel (admin)
 *   * POST /api/plugins/kiwix/server/*            — start/stop/recreate (admin)
 *   * /ws/state · kiwix.server.changed / kiwix.downloads.changed /
 *                 kiwix.lookups.changed            — live refetch nudges
 *
 * The "Open reader" link is built browser-side from
 * window.location.hostname + the server's port (LAN-correct, never
 * 127.0.0.1). Article links point into the reader's /viewer.
 *
 * Three tabs: "your library" (the server, search, the shelf, the last few
 * lookups), "get books" (the download queue, a starter list while the
 * shelf is empty, and the catalog: search, language, shelves, size,
 * loaded as you scroll) and "history" (every lookup with what was
 * searched and why, filters, paging, the wrong-answer flag and a dry
 * run). "get books" is the first view while the shelf is empty.
 *
 * Core-bundle globals used: React, Card, Button, Icon, Pill, Empty,
 * PageHeader, Tabs, useToast, apiGet, apiPost, useApiObject, and when the
 * dashboard has them usePagedList, PagedListFooter, useDebouncedValue.
 *
 * Every page script shares ONE global scope (Babel in the browser), so a
 * new top-level name here starts with `kiwix`: a name another page also
 * declares kills whichever script loads second.
 */

const KIWIX_API = '/api/plugins/kiwix';

const STATUS_TONE = {
  online:   { tone: 'ok',   live: true,  label: 'online' },
  starting: { tone: 'warn', live: true,  label: 'starting' },
  stopped:  { tone: 'idle', live: false, label: 'stopped' },
  offline:  { tone: 'err',  live: false, label: 'offline' },
  error:    { tone: 'err',  live: false, label: 'error' },
  missing:  { tone: 'warn', live: false, label: 'not set up' },
  no_archives: { tone: 'warn', live: false, label: 'no archives yet' },
  unknown:  { tone: 'idle', live: false, label: 'unknown' },
};
const statusMeta = (s) => STATUS_TONE[s] || STATUS_TONE.unknown;

const readerUrl = (server) => {
  if (!server) return null;
  // Always ends in "/": article and search links are appended to it.
  if (!server.managed && server.external_url) return server.external_url.replace(/\/*$/, '/');
  if (server.managed && server.http_port) {
    return `${window.location.protocol}//${window.location.hostname}:${server.http_port}/`;
  }
  return null;
};

const articleUrl = (server, book, path) => {
  const base = readerUrl(server);
  return base ? `${base}viewer#${book}/${path}` : null;
};

/* ---- Server card ------------------------------------------------- */
/* The archive folder as the Domovoi server sees it, or words for it
 * while the overview hasn't got it (core down, or a row from before 1.1.2). */
const kiwixFolder = (folder) => (folder
  ? <span className="mono" style={{ fontSize: 12 }}>{folder}</span>
  : 'the archive folder');

const ServerCard = ({ server, overview, busy, onAction, onGetBooks }) => {
  const meta = statusMeta(server.status);
  const url = readerUrl(server);
  // kiwix-serve won't start with zero archives, so start and recreate
  // could only toast. While the library waits for its first book they
  // give way to what actually starts it.
  const waiting = server.managed && server.status === 'no_archives';
  // A container that runs can be stopped, not started, whatever the
  // probe made of it (an "error" server may well be running).
  const running = server.status === 'online' || server.status === 'starting'
    || server.container_state === 'running';
  return (
    <Card>
      <div style={{ padding: 16, display: 'flex', flexDirection: 'column', gap: 12 }}>
        <div style={{ display: 'flex', alignItems: 'center', gap: 10 }}>
          <Pill tone={meta.tone} live={meta.live}>{meta.label}</Pill>
          <div style={{ fontSize: 15, fontWeight: 600 }}>Kiwix</div>
          {server.book_count != null && (
            <span className="mono" style={{ fontSize: 11, color: 'var(--fg-faint)' }}>
              {server.book_count} archives
            </span>
          )}
          <span className="mono" style={{ marginLeft: 'auto', fontSize: 11, color: 'var(--fg-faint)' }}>
            {server.managed
              ? `container ${server.container_name} · port ${server.http_port}`
              : (server.external_url || 'external server')}
          </span>
        </div>
        {server.status === 'error' && server.last_error && (
          <div className="mono" style={{ fontSize: 11, color: 'var(--err-ink, var(--err))' }}>
            {server.last_error}
          </div>
        )}
        <div style={{ display: 'flex', gap: 8, flexWrap: 'wrap' }}>
          {url && server.status === 'online' && (
            <a href={url} target="_blank" rel="noreferrer" style={{ textDecoration: 'none' }}>
              <Button variant="primary" icon="external-link">Open reader</Button>
            </a>
          )}
          {server.managed && !waiting && !running && (
            <Button icon="play" disabled={busy} onClick={() => onAction('start')}>start</Button>
          )}
          {server.managed && running && (
            <Button icon="square" disabled={busy} onClick={() => onAction('stop')}>stop</Button>
          )}
          {server.managed && !waiting && (
            <Button icon="rotate-cw" disabled={busy} onClick={() => onAction('recreate')}>
              recreate container
            </Button>
          )}
        </div>
        {waiting && (
          <div style={{ fontSize: 13, color: 'var(--fg-muted)' }}>
            The library starts by itself when it has its first book.{' '}
            <a href="#" onClick={(e) => { e.preventDefault(); onGetBooks(); }}
               style={{ color: 'var(--fg)' }}>Get one</a>,
            or drop .zim files into {kiwixFolder(overview.archive_folder)}.
          </div>
        )}
        {server.managed && overview.docker_available === false && (
          <div style={{ fontSize: 12, color: 'var(--warn-ink, var(--warn))' }}>
            docker not found on the Domovoi server — install Docker Desktop, or
            turn off "Manage the server" in Settings and point at an external URL
          </div>
        )}
      </div>
    </Card>
  );
};

/* ---- Ask the library --------------------------------------------- */
const AskBox = ({ server, fire }) => {
  const [q, setQ] = React.useState('');
  const [busy, setBusy] = React.useState(false);
  const [result, setResult] = React.useState(null);

  const ask = async () => {
    const query = q.trim();
    if (!query || busy) return;
    setBusy(true);
    try {
      const res = await apiPost(`${KIWIX_API}/lookup`, { query });
      setResult(res);
      if (!res.ok) fire(res.message || 'nothing found');
    } catch (e) {
      fire(`lookup failed: ${e.message}`);
    } finally {
      setBusy(false);
    }
  };

  return (
    <Card title="ask the library">
      <div style={{ padding: '4px 16px 14px', display: 'flex', flexDirection: 'column', gap: 10 }}>
        <div style={{ display: 'flex', gap: 8 }}>
          <input
            className="cal-inp" style={{ flex: 1, minWidth: 0 }}
            placeholder="look up anything — searches every archive"
            value={q} onChange={e => setQ(e.target.value)}
            onKeyDown={e => e.key === 'Enter' && ask()}
          />
          <Button variant="primary" icon="search" disabled={busy} onClick={ask}>
            {busy ? 'searching…' : 'search'}
          </Button>
        </div>
        {result?.ok && (
          <div style={{ fontSize: 13, display: 'flex', flexDirection: 'column', gap: 6 }}>
            <div style={{ fontWeight: 600 }}>{result.article_title}</div>
            <div style={{ color: 'var(--fg-muted)' }}>{result.extract}</div>
            <div>
              {articleUrl(server, result.book_name, result.article_path) && (
                <a href={articleUrl(server, result.book_name, result.article_path)}
                   target="_blank" rel="noreferrer" style={{ fontSize: 12 }}>
                  read the full article →
                </a>
              )}
              <span className="mono" style={{ marginLeft: 8, fontSize: 11, color: 'var(--fg-faint)' }}>
                {result.book_name}
              </span>
            </div>
          </div>
        )}
      </div>
    </Card>
  );
};

/* ---- Shelf -------------------------------------------------------- */
const Shelf = ({ zims }) => (
  <Card title="on the shelf">
    {zims.length === 0 ? (
      <Empty title="no archives yet"
             sub="a book from get books, or a .zim file dropped into the archive folder, shows up here by itself"/>
    ) : (
      <div style={{ padding: '4px 8px 10px' }}>
        {zims.map(z => (
          <div key={z.name}
               style={{ display: 'flex', alignItems: 'center', gap: 10,
                        padding: '8px 8px', borderTop: '1px solid var(--border-soft)' }}>
            <Icon name="book-open" size={14}/>
            <div style={{ flex: 1, minWidth: 0 }}>
              <div style={{ fontSize: 13, fontWeight: 500 }}>{z.title || z.name}</div>
              <div style={{ fontSize: 11, color: 'var(--fg-muted)',
                            overflow: 'hidden', textOverflow: 'ellipsis',
                            whiteSpace: 'nowrap' }}>
                {z.description}
              </div>
            </div>
            {!z.has_fts && <Pill tone="warn">no text index</Pill>}
            <span className="mono" style={{ fontSize: 11, color: 'var(--fg-faint)' }}>
              {z.language} · {kiwixSize(z.size_bytes)}
            </span>
          </div>
        ))}
      </div>
    )}
  </Card>
);

/* A refused action as a sentence: the server's own reason, not
 * `400 Bad Request: {"detail": ...}` (plugin board F-P023). Uses the
 * dashboard's mutationErrorText when it has one (it also stays quiet while
 * the sign-in prompt owns a refusal); an older dashboard gets the reason
 * pulled out of the error by hand. */
const kiwixFailureText = (verb, e) => {
  if (typeof mutationErrorText === 'function') return mutationErrorText(e, verb, { kept: false });
  const said = e && e.detail && typeof e.detail.detail === 'string' ? e.detail.detail : null;
  return `${verb} failed: ${said || (e && e.message) || e}`;
};

/* ---- Get books: the queue, the starter list, the catalog ----------- */
/* Sizes as people read them: 4 MB, 280 MB, 3.4 GB. */
const kiwixSize = (bytes) => {
  if (!bytes) return 'size unknown';
  if (bytes < 2 ** 20) return '<1 MB';
  if (bytes < 2 ** 30) return `${Math.round(bytes / 2 ** 20)} MB`;
  return `${(bytes / 2 ** 30).toFixed(1)} GB`;
};

/* A book's languages: "eng", or "eng, fra +26" for a many-language one. */
const kiwixLangs = (codes) => {
  const all = String(codes || '').split(',').map(c => c.trim()).filter(Boolean);
  return all.length > 3 ? `${all.slice(0, 2).join(', ')} +${all.length - 2}` : all.join(', ');
};

/* Where a catalog book stands here: on the shelf, or what the download
 * queue says (pending / active / done, waiting for the server to load
 * it); null when it can be got (a failed download can be got again). */
const kiwixBookState = (downloads, shelfNames, name) => {
  if (shelfNames.has(name)) return 'shelf';
  const d = downloads.find(x => x.book_name === name);
  return d && (d.status === 'pending' || d.status === 'active' || d.status === 'done')
    ? d.status : null;
};

const KIWIX_STATE_PILL = {
  shelf:   { tone: 'ok',    label: 'on the shelf' },
  done:    { tone: 'ok',    label: 'downloaded' },
  active:  { tone: 'brand', label: 'downloading', live: true },
  pending: { tone: 'idle',  label: 'queued' },
};

const KIWIX_UNAVAILABLE = {
  internet_off: 'Internet access is turned off for this box (Settings → Internet), so the catalog can’t load.',
  unreachable: 'The Kiwix library didn’t answer (network error), so the catalog can’t load.',
  core_offline: 'The core service is unreachable, so the catalog can’t load.',
};

/* The catalog can't load: say why, and the other way in. */
const KiwixUnavailable = ({ why, archiveFolder, onRetry, retrying }) => (
  <div style={{ fontSize: 13, display: 'flex', flexDirection: 'column', gap: 8,
                alignItems: 'flex-start', padding: '4px 0' }}>
    <div>
      {KIWIX_UNAVAILABLE[why] || KIWIX_UNAVAILABLE.unreachable} Drop .zim files
      into {kiwixFolder(archiveFolder)} instead; the library picks them up within
      a minute, or press refresh.
    </div>
    {onRetry && (
      <Button icon="rotate-cw" disabled={retrying} onClick={onRetry}>
        {retrying ? 'trying…' : 'try again'}
      </Button>
    )}
  </div>
);

/* A book's catalog icon, fetched by the core (the browser never reaches
 * the internet for it); the book glyph when there is none. */
const KiwixBookIcon = ({ entry }) => {
  const [failed, setFailed] = React.useState(false);
  const box = { width: 40, height: 40, flex: 'none', borderRadius: 6,
                border: '1px solid var(--border)', background: 'var(--sunken)',
                display: 'flex', alignItems: 'center', justifyContent: 'center',
                overflow: 'hidden', color: 'var(--fg-faint)' };
  if (!entry.uuid || !entry.has_illustration || failed) {
    return <span style={box}><Icon name="book-open" size={16}/></span>;
  }
  return (
    <span style={box}>
      <img src={`${KIWIX_API}/illustration/${encodeURIComponent(entry.uuid)}`} alt=""
           width={40} height={40} loading="lazy" onError={() => setFailed(true)}
           style={{ width: 40, height: 40, objectFit: 'cover' }}/>
    </span>
  );
};

/* One catalog book: icon, title, description, what it is, and get (or
 * where it stands). */
const KiwixBookRow = ({ entry, state, onGet }) => {
  const pill = state && KIWIX_STATE_PILL[state];
  const facts = [
    kiwixSize(entry.size_bytes),
    entry.updated ? entry.updated.slice(0, 7) : null,
    kiwixLangs(entry.language),
    entry.pictures === false ? 'text only' : 'pictures',
    entry.flavour || null,
    entry.has_fts === false ? 'no text index' : null,
  ].filter(Boolean);
  return (
    <div style={{ display: 'flex', alignItems: 'center', gap: 12, padding: '10px 0',
                  borderTop: '1px solid var(--border-soft)', fontSize: 12, minWidth: 0 }}>
      <KiwixBookIcon entry={entry}/>
      <div style={{ flex: 1, minWidth: 0 }}>
        <div style={{ fontWeight: 500, fontSize: 13, overflow: 'hidden',
                      textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>{entry.title}</div>
        <div style={{ color: 'var(--fg-muted)', overflow: 'hidden',
                      textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
          {entry.description}
        </div>
        <div className="mono" style={{ fontSize: 11, color: 'var(--fg-faint)', marginTop: 2,
                                       overflow: 'hidden', textOverflow: 'ellipsis',
                                       whiteSpace: 'nowrap' }}>
          {facts.join(' · ')}
        </div>
      </div>
      {pill
        ? <Pill tone={pill.tone} live={!!pill.live}>{pill.label}</Pill>
        : <Button icon="download" onClick={() => onGet(entry)}>get</Button>}
    </div>
  );
};

/* Queue a book (admin), with the refusal said as a sentence. */
const useKiwixGet = (fire, refresh) => React.useCallback(async (entry) => {
  try {
    await apiPost(`${KIWIX_API}/downloads`, {
      url: entry.download_url, book_name: entry.name,
      title: entry.title, size_bytes: entry.size_bytes,
    });
    fire(`queued ${entry.title}`);
    refresh();
  } catch (e) {
    const msg = kiwixFailureText(`get ${entry.title}`, e);
    if (msg) fire(msg);
  }
}, [fire, refresh]);

/* The download queue: what is coming, what failed, cancel. */
const KiwixQueue = ({ downloads, fire, refresh, atOnce }) => {
  const [retrying, setRetrying] = React.useState(null);
  // A failed row can be tried again as it is (a partial file resumes);
  // the server re-checks the URL, the disk and duplicates first.
  const retry = async (d) => {
    setRetrying(d.id);
    try {
      await apiPost(`${KIWIX_API}/downloads/${d.id}/retry`);
      fire(`retrying ${d.title || d.book_name}`);
      refresh();
    } catch (e) {
      const msg = kiwixFailureText('retry', e);
      if (msg) fire(msg);
    } finally {
      setRetrying(null);
    }
  };
  const cancel = async (d) => {
    try {
      await apiPost(`${KIWIX_API}/downloads/${d.id}/cancel`);
      fire(`cancelled ${d.title || d.book_name}`);
      refresh();
    } catch (e) {
      const msg = kiwixFailureText('cancel', e);
      if (msg) fire(msg);
    }
  };
  if (!downloads.length) return null;
  const waiting = downloads.filter(d => d.status === 'pending').length;
  return (
    <Card title="downloads">
      <div style={{ padding: '4px 16px 12px', display: 'flex', flexDirection: 'column', gap: 8 }}>
        {waiting > 0 && (
          <div style={{ fontSize: 12, color: 'var(--fg-muted)' }}>
            {atOnce ? `up to ${atOnce} at once; ` : ''}the smallest waiting book starts next
          </div>
        )}
        {downloads.map(d => (
          <div key={d.id} style={{ display: 'flex', alignItems: 'center', gap: 10, fontSize: 12,
                                   flexWrap: 'wrap' }}>
            <Pill tone={d.status === 'active' ? 'brand' : d.status === 'failed' ? 'err'
                        : d.status === 'done' ? 'ok' : 'idle'}
                  live={d.status === 'active'}>
              {d.status}
            </Pill>
            <span style={{ flex: 1, minWidth: 120 }}>{d.title || d.book_name}</span>
            {d.status === 'active' && d.total_bytes > 0 && (
              <span className="mono" style={{ color: 'var(--fg-muted)' }}>
                {Math.floor(100 * d.downloaded_bytes / d.total_bytes)}% of {kiwixSize(d.total_bytes)}
              </span>
            )}
            {(d.status === 'pending' || d.status === 'active') && (
              <Button icon="x" onClick={() => cancel(d)}>cancel</Button>
            )}
            {d.status === 'failed' && (
              <Button icon="rotate-cw" disabled={retrying === d.id} onClick={() => retry(d)}>
                {retrying === d.id ? 'retrying…' : 'retry'}
              </Button>
            )}
            {d.status === 'failed' && d.error && (
              /* A refusal is a sentence that says what to do, not a crash
                 dump: plain text on its own line. */
              <div style={{ flexBasis: '100%', fontSize: 12, color: 'var(--fg-muted)' }}>
                {d.error}
              </div>
            )}
          </div>
        ))}
      </div>
    </Card>
  );
};

/* A few small books for an empty shelf, loaded without a click. */
const KiwixStarter = ({ downloads, shelfNames, onGet }) => {
  const { data } = useApiObject(`${KIWIX_API}/starter`, { quiet: true });
  const entries = (data && data.entries) || [];
  // The catalog card below says why the library can't be reached; once
  // is enough.
  if (data && data.unavailable) return null;
  return (
    <Card title="start with a small book">
      <div style={{ padding: '0 16px 10px' }}>
        {!data ? (
          <div style={{ fontSize: 12, color: 'var(--fg-muted)', padding: '8px 0' }}>loading…</div>
        ) : entries.length === 0 ? (
          <div style={{ fontSize: 12, color: 'var(--fg-muted)', padding: '8px 0' }}>
            nothing to suggest right now; browse the catalog below
          </div>
        ) : entries.map(entry => (
          <KiwixBookRow key={entry.uuid || entry.name} entry={entry}
                        state={kiwixBookState(downloads, shelfNames, entry.name)} onGet={onGet}/>
        ))}
      </div>
    </Card>
  );
};

/* Shelves people look for, on the catalog's own categories and tags. A
 * category chip shows only when the library has that category. */
const KIWIX_SHELVES = [
  { id: 'wikipedia',  label: 'wikipedia',  category: 'wikipedia' },
  { id: 'medicine',   label: 'medicine',   tag: 'medical' },
  { id: 'howto',      label: 'how-to',     category: 'iFixit' },
  { id: 'books',      label: 'books',      category: 'gutenberg' },
  { id: 'devdocs',    label: 'dev docs',   tag: 'devdocs' },
  { id: 'qa',         label: 'q&a',        category: 'stack_exchange' },
  { id: 'travel',     label: 'travel',     category: 'wikivoyage' },
  { id: 'dictionary', label: 'dictionary', category: 'wiktionary' },
  { id: 'talks',      label: 'talks',      category: 'ted' },
  { id: 'courses',    label: 'courses',    category: 'mooc' },
];

const KIWIX_SIZES = [
  { id: '',       label: 'any size' },
  { id: 'small',  label: 'under 1 GB' },
  { id: 'medium', label: '1–10 GB' },
];

const KiwixChip = ({ active, onClick, children }) => (
  <button type="button" onClick={onClick} aria-pressed={active}
          style={{ font: 'inherit', fontSize: 12, height: 28, padding: '0 12px',
                   borderRadius: 9999, cursor: 'pointer', whiteSpace: 'nowrap',
                   border: `1px solid ${active ? 'var(--brand)' : 'var(--border)'}`,
                   background: active ? 'var(--brand-soft)' : 'var(--sunken)',
                   color: active ? 'var(--fg)' : 'var(--fg-muted)' }}>
    {children}
  </button>
);

/* The dashboard's paged-list hook and debounce when it has them (every
 * current dashboard); an older one gets the first page and no paging. */
const kiwixUsePaged = typeof usePagedList === 'function' ? usePagedList
  : (basePath, { pick }) => {
    const { data, loading, error, refresh } = useApiObject(
      basePath ? `${basePath}&limit=30` : null, { quiet: true });
    return { items: (data && pick(data)) || [], total: data ? data.total : null,
             hasMore: false, loading, error, extra: data,
             loadMore: () => {}, retry: refresh, reload: refresh };
  };
const kiwixUseDebounced = typeof useDebouncedValue === 'function' ? useDebouncedValue
  : (value) => value;

/* Sorts. "relevance" is the library's own order (offered with a search);
 * the others are cut from the whole catalog on the server, so they hold
 * across every page. */
const KIWIX_SORTS = [
  { id: 'relevance', label: 'best match', searchOnly: true },
  { id: 'name',      label: 'name' },
  { id: 'size_asc',  label: 'smallest first' },
  { id: 'size_desc', label: 'largest first' },
  { id: 'newest',    label: 'newest' },
];

/* "catalog updated 3h ago" and the refresh catalog button. The server
 * fetches at most once every few minutes and one fetch at a time; a
 * failure keeps the old copy and says why. */
const KiwixCatalogFreshness = ({ status, onRefreshed }) => {
  const [busy, setBusy] = React.useState(false);
  const [note, setNote] = React.useState(null);
  if (!status) return null;
  if (status.internet_off) {
    return (
      <div style={{ fontSize: 12, color: 'var(--fg-muted)' }}>
        catalog can’t be refreshed: internet access is turned off for this box (Settings → Internet)
      </div>
    );
  }
  const running = busy || status.refreshing;
  const refresh = async () => {
    if (running) return;
    setBusy(true);
    setNote(null);
    try {
      const res = await apiPost(`${KIWIX_API}/catalog-refresh`);
      if (res && res.refreshed) onRefreshed();
      else setNote((res && res.reason) || 'the catalog wasn’t refreshed');
      if (res && !res.refreshed) onRefreshed(false);
    } catch (e) {
      setNote(kiwixFailureText('refresh catalog', e) || null);
    } finally {
      setBusy(false);
    }
  };
  const when = status.fetched_at ? Date.parse(status.fetched_at) : null;
  return (
    <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap',
                  fontSize: 12, color: 'var(--fg-muted)' }}>
      <span className="mono" style={{ fontSize: 11 }}
            title={when ? new Date(when).toLocaleString() : undefined}>
        {running ? 'refreshing…'
          : when ? `catalog updated ${kiwixCheckedAgo(when)}` : 'catalog not fetched yet'}
      </span>
      <Button icon={running ? 'loader' : 'refresh-cw'} disabled={running} onClick={refresh}>
        {running ? 'refreshing…' : 'refresh catalog'}
      </Button>
      {note && !running && <span style={{ flexBasis: '100%' }}>{note}</span>}
    </div>
  );
};

const KiwixCatalog = ({ downloads, shelfNames, onGet, archiveFolder, defaultLang }) => {
  const [q, setQ] = React.useState('');
  const [lang, setLang] = React.useState(null);       // null = the household's language
  const [shelf, setShelf] = React.useState('');
  const [size, setSize] = React.useState('');
  const [sort, setSort] = React.useState(null);       // null = best match with a search, else name
  const query = kiwixUseDebounced(q.trim(), 350);
  const { data: facets } = useApiObject(`${KIWIX_API}/catalog-facets`, { quiet: true });
  const { data: status, refresh: refreshStatus } = useApiObject(
    `${KIWIX_API}/catalog-status`, { quiet: true });
  const wantSort = sort === 'relevance' && !query ? 'name'
    : (sort || (query ? 'relevance' : 'name'));

  const languages = (facets && facets.languages) || [];
  const known = new Set(languages.map(l => l.code));
  const wantLang = lang !== null ? lang
    : (defaultLang && (!languages.length || known.has(defaultLang)) ? defaultLang : '');
  const categories = facets && facets.categories && facets.categories.length
    ? new Set(facets.categories) : null;
  const shelves = KIWIX_SHELVES.filter(s => !s.category || !categories || categories.has(s.category));
  const picked = KIWIX_SHELVES.find(s => s.id === shelf) || null;

  const params = new URLSearchParams();
  if (query) params.set('q', query);
  if (wantLang) params.set('lang', wantLang);
  if (picked && picked.category) params.set('category', picked.category);
  if (picked && picked.tag) params.set('tag', picked.tag);
  if (size) params.set('size', size);
  if (wantSort !== 'relevance') params.set('sort', wantSort);
  const basePath = `${KIWIX_API}/remote-catalog?${params.toString()}`;

  const list = kiwixUsePaged(basePath, {
    pageSize: 30, quiet: true, pick: d => d && d.items,
    key: it => it.uuid || `${it.name}:${it.download_url}`,
  });
  const why = (list.extra && list.extra.unavailable) || (facets && facets.unavailable) || null;
  const filtered = !!(query || picked || size);
  const fallback = !!(list.extra && list.extra.sort_fallback);
  // A sorted page fetched the catalog: the freshness line follows it.
  const fetchedAt = list.extra && list.extra.catalog_fetched_at;
  React.useEffect(() => { if (fetchedAt) refreshStatus(); }, [fetchedAt, refreshStatus]);
  const onRefreshed = React.useCallback((changed = true) => {
    refreshStatus();
    if (changed && list.reload) list.reload();
  }, [refreshStatus, list.reload]);

  return (
    <Card title="browse the catalog">
      <div style={{ padding: '0 16px 4px', display: 'flex', flexDirection: 'column', gap: 10 }}>
        <div style={{ display: 'flex', gap: 8, flexWrap: 'wrap' }}>
          <input className="cal-inp" style={{ flex: '1 1 220px', minWidth: 0 }}
                 placeholder="search the kiwix catalog" aria-label="search the catalog"
                 value={q} onChange={e => setQ(e.target.value)}/>
          <select className="cal-inp" aria-label="language" value={wantLang}
                  onChange={e => setLang(e.target.value)} style={{ flex: '0 1 200px', minWidth: 0 }}>
            <option value="">all languages</option>
            {wantLang && !known.has(wantLang) && <option value={wantLang}>{wantLang}</option>}
            {languages.map(l => (
              <option key={l.code} value={l.code}>{l.name} ({l.count})</option>
            ))}
          </select>
          <select className="cal-inp" aria-label="size" value={size}
                  onChange={e => setSize(e.target.value)} style={{ flex: '0 1 140px', minWidth: 0 }}>
            {KIWIX_SIZES.map(s => <option key={s.id} value={s.id}>{s.label}</option>)}
          </select>
          <select className="cal-inp" aria-label="sort" value={wantSort}
                  onChange={e => setSort(e.target.value)} style={{ flex: '0 1 150px', minWidth: 0 }}>
            {KIWIX_SORTS.filter(o => !o.searchOnly || query).map(o => (
              <option key={o.id} value={o.id}>{o.label}</option>
            ))}
          </select>
        </div>
        <KiwixCatalogFreshness status={status} onRefreshed={onRefreshed}/>
        {fallback && (
          <div style={{ fontSize: 12, color: 'var(--fg-muted)' }}>
            Sorting needs the whole catalog, which couldn’t be fetched just now, so these
            books are in the library’s own order.
          </div>
        )}
        <div style={{ display: 'flex', gap: 6, flexWrap: 'wrap' }}>
          <KiwixChip active={!picked} onClick={() => setShelf('')}>everything</KiwixChip>
          {shelves.map(s => (
            <KiwixChip key={s.id} active={shelf === s.id}
                       onClick={() => setShelf(shelf === s.id ? '' : s.id)}>{s.label}</KiwixChip>
          ))}
        </div>
        {why && !list.items.length ? (
          <KiwixUnavailable why={why} archiveFolder={archiveFolder}
                            onRetry={() => list.retry()} retrying={list.loading}/>
        ) : (
          <div>
            {list.items.map(entry => (
              <KiwixBookRow key={entry.uuid || `${entry.name}:${entry.download_url}`} entry={entry}
                            state={kiwixBookState(downloads, shelfNames, entry.name)} onGet={onGet}/>
            ))}
            {!list.loading && !list.error && list.items.length === 0 && !list.hasMore && (
              <div style={{ fontSize: 12, color: 'var(--fg-muted)', padding: '10px 0' }}>
                {filtered ? 'no books match' : 'the catalog is empty'}
              </div>
            )}
          </div>
        )}
      </div>
      {!(why && !list.items.length) && (typeof PagedListFooter === 'function'
        ? <PagedListFooter list={list} noun="books"/>
        : list.loading && <div style={{ padding: 12, fontSize: 11, color: 'var(--fg-muted)' }}>loading…</div>)}
    </Card>
  );
};

/* ---- Recent lookups ------------------------------------------------ */
/* The last few; the History tab has every lookup, with why. */
const Lookups = ({ server, lookups, onHistory }) => (
  <Card title="recent lookups">
    {lookups.length > 0 && onHistory && (
      <div style={{ padding: '0 16px', fontSize: 12 }}>
        <a href="#" onClick={(e) => { e.preventDefault(); onHistory(); }}>
          see every lookup, and why, in history →
        </a>
      </div>
    )}
    {lookups.length === 0 ? (
      <Empty title="no lookups yet"
             sub='try "look up quantum entanglement" on any satellite'/>
    ) : (
      <div style={{ padding: '4px 16px 10px' }}>
        {lookups.slice(0, 5).map(l => (
          <div key={l.id} style={{ padding: '8px 0', borderTop: '1px solid var(--border-soft)' }}>
            <div style={{ display: 'flex', gap: 8, alignItems: 'center', fontSize: 12 }}>
              <span style={{ fontWeight: 600 }}>{l.question}</span>
              <Pill tone={kiwixHistoryStatus(l.status).tone}
                    live={l.status === 'summarizing'}>
                {kiwixHistoryStatus(l.status).label}
              </Pill>
              <span className="mono" style={{ marginLeft: 'auto', fontSize: 11, color: 'var(--fg-faint)' }}>
                {kiwixOrigin(l.origin)}{l.room_id ? ` · ${l.room_id}` : ''}
              </span>
            </div>
            {(l.summary || l.extract) && (
              <div style={{ fontSize: 12, color: 'var(--fg-muted)', marginTop: 4 }}>
                {l.summary || l.extract}
              </div>
            )}
            {l.book_name && l.article_path &&
              articleUrl(server, l.book_name, l.article_path) && (
              <a href={articleUrl(server, l.book_name, l.article_path)}
                 target="_blank" rel="noreferrer" style={{ fontSize: 11 }}>
                {l.article_title} →
              </a>
            )}
          </div>
        ))}
      </div>
    )}
  </Card>
);

/* ---- History ------------------------------------------------------- */
/* Every lookup asked in a room or on this page (voice, the chat tool in
 * a spoken conversation, ask the library), failures included, with what
 * was searched and why it was decided. Lookups asked in a chat are
 * private like the chat and not kept (1.4.3); older ones are listed for
 * an admin only. GET /history is household-tier; who asked (person_id)
 * is in the rows for an admin only, and named from the dashboard's own
 * people list. The wrong-answer flag and the dry run are household
 * actions; clear all is admin. */

const KIWIX_HISTORY_STATUS = {
  done:         { tone: 'ok',    label: 'done' },
  extract_only: { tone: 'ok',    label: 'extract only' },
  summarizing:  { tone: 'brand', label: 'summarizing', live: true },
  no_results:   { tone: 'idle',  label: 'no results' },
  refused:      { tone: 'warn',  label: 'refused' },
  unreadable:   { tone: 'warn',  label: 'unreadable' },
  error:        { tone: 'err',   label: 'error' },
  failed:       { tone: 'warn',  label: 'summary failed' },   // rows from before 1.3.0
};
const kiwixHistoryStatus = (s) => KIWIX_HISTORY_STATUS[s] || { tone: 'idle', label: String(s || '').replace('_', ' ') };

const KIWIX_ORIGINS = {
  voice: 'voice', chat: 'chat tool', web: 'ask the library',
  lookup_source: 'chat & phone lookup', dry_run: 'dry run',
};
const kiwixOrigin = (o) => KIWIX_ORIGINS[o] || o;

/* The Kiwix reader's own full-text search (kiwix-serve /search, HTML),
 * over these books by id (names can differ under the server's -z
 * aliases), with the same words. null when there is no reader link. */
const kiwixSearchUrl = (server, books, pattern) => {
  const base = readerUrl(server);
  if (!base || !pattern || !books.length) return null;
  const params = new URLSearchParams();
  params.set('pattern', pattern);
  books.forEach(b => (b.uuid ? params.append('books.id', b.uuid) : params.append('books.name', b.name)));
  return `${base}search?${params.toString()}`;
};

const kiwixMs = (ms) => (ms == null ? '—' : ms < 1000 ? `${ms} ms` : `${(ms / 1000).toFixed(1)} s`);
const kiwixDayStart = (d) => (d ? new Date(`${d}T00:00:00`).toISOString() : null);
const kiwixDayAfter = (d) => {
  if (!d) return null;
  const t = new Date(`${d}T00:00:00`);
  t.setDate(t.getDate() + 1);
  return t.toISOString();
};

const KiwixField = ({ label, children }) => (
  <div style={{ display: 'flex', flexDirection: 'column', gap: 3 }}>
    <div className="mono" style={{ fontSize: 10, color: 'var(--fg-faint)', textTransform: 'uppercase',
                                   letterSpacing: '0.04em' }}>{label}</div>
    <div style={{ fontSize: 12, overflowWrap: 'anywhere' }}>{children}</div>
  </div>
);

const KiwixLink = ({ href, children }) => (href
  ? <a href={href} target="_blank" rel="noreferrer" style={{ fontSize: 12 }}>{children}</a>
  : null);

/* Books searched, by language group, and the ones left out. */
const KiwixHistoryBooks = ({ books }) => {
  const groups = (books && books.groups) || [];
  const skipped = (books && books.skipped) || [];
  const suggest = (books && books.suggest) || [];
  if (!groups.length && !skipped.length) return <span style={{ color: 'var(--fg-muted)' }}>none</span>;
  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: 4 }}>
      {groups.map((g, i) => (
        <div key={i}>
          <span className="mono" style={{ fontSize: 11 }}>{g.language || 'no language'}</span>
          {' · '}{(g.books || []).map(b => b.title || b.name).join(', ')}
          {g.outcome && <span style={{ color: 'var(--fg-muted)' }}> — {g.outcome}</span>}
        </div>
      ))}
      {suggest.length > 0 && (
        <div style={{ color: 'var(--fg-muted)' }}>
          title suggestions: {suggest.map(s => `${s.book} (${s.outcome})`).join(', ')}
        </div>
      )}
      {skipped.map((s, i) => (
        <div key={`s${i}`} style={{ color: 'var(--fg-muted)' }}>
          skipped {s.title || s.name}: {s.reason}
        </div>
      ))}
    </div>
  );
};

const KiwixCandidates = ({ server, candidates }) => (!candidates || !candidates.length)
  ? <span style={{ color: 'var(--fg-muted)' }}>none</span>
  : (
    <ol style={{ margin: 0, paddingLeft: 18, display: 'flex', flexDirection: 'column', gap: 4 }}>
      {candidates.map((c, i) => (
        <li key={i}>
          {articleUrl(server, c.book, c.path)
            ? <a href={articleUrl(server, c.book, c.path)} target="_blank" rel="noreferrer">{c.title}</a>
            : c.title}
          <span className="mono" style={{ fontSize: 11, color: 'var(--fg-faint)' }}> {c.book} · {c.path}</span>
          {c.snippet && <div style={{ color: 'var(--fg-muted)' }}>{c.snippet}</div>}
        </li>
      ))}
    </ol>
  );

/* "This answer was wrong", with a short note; or take the mark back. */
const KiwixWrong = ({ row, fire, onChanged }) => {
  const [open, setOpen] = React.useState(false);
  const [note, setNote] = React.useState('');
  const [busy, setBusy] = React.useState(false);
  const send = async (wrong) => {
    setBusy(true);
    try {
      const res = await apiPost(`${KIWIX_API}/history/${row.id}/wrong`, { wrong, note: wrong ? note : '' });
      onChanged({ wrong: res.wrong, wrong_note: res.wrong_note, wrong_at: res.wrong_at });
      fire(wrong ? 'marked as a wrong answer' : 'wrong-answer mark removed');
      setOpen(false);
    } catch (e) {
      const msg = kiwixFailureText('mark the answer', e);
      if (msg) fire(msg);
    } finally {
      setBusy(false);
    }
  };
  if (row.wrong) {
    return (
      <div style={{ display: 'flex', gap: 8, alignItems: 'center', flexWrap: 'wrap', fontSize: 12 }}>
        <Pill tone="err">marked wrong</Pill>
        {row.wrong_note && <span>{row.wrong_note}</span>}
        <Button icon="x" disabled={busy} onClick={() => send(false)}>not wrong after all</Button>
      </div>
    );
  }
  if (!open) return <Button icon="flag" onClick={() => setOpen(true)}>this answer was wrong</Button>;
  return (
    <div style={{ display: 'flex', gap: 8, flexWrap: 'wrap' }}>
      <input className="cal-inp" style={{ flex: '1 1 220px', minWidth: 0 }} maxLength={500}
             placeholder="what was wrong (optional)" aria-label="what was wrong"
             value={note} onChange={e => setNote(e.target.value)}
             onKeyDown={e => e.key === 'Enter' && send(true)}/>
      <Button variant="primary" icon="flag" disabled={busy} onClick={() => send(true)}>mark wrong</Button>
      <Button disabled={busy} onClick={() => setOpen(false)}>cancel</Button>
    </div>
  );
};

/* Try again (dry run): the same search now, candidates and decision
 * only. Nothing is read out, summarized or recorded. */
const KiwixDryRun = ({ server, row, fire }) => {
  const [busy, setBusy] = React.useState(false);
  const [result, setResult] = React.useState(null);
  const run = async () => {
    setBusy(true);
    try {
      setResult(await apiPost(`${KIWIX_API}/history/${row.id}/dry-run`));
    } catch (e) {
      const msg = kiwixFailureText('try again', e);
      if (msg) fire(msg);
    } finally {
      setBusy(false);
    }
  };
  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
      <div>
        <Button icon={busy ? 'loader' : 'rotate-cw'} disabled={busy} onClick={run}>
          {busy ? 'searching…' : 'try again (dry run)'}
        </Button>
        <span style={{ marginLeft: 8, fontSize: 11, color: 'var(--fg-muted)' }}>
          searches again now; nothing is spoken, summarized or added to History
        </span>
      </div>
      {result && (
        <div style={{ borderLeft: '2px solid var(--border)', paddingLeft: 10,
                      display: 'flex', flexDirection: 'column', gap: 8 }}>
          <KiwixField label="now">
            <Pill tone={kiwixHistoryStatus(result.status).tone}>{kiwixHistoryStatus(result.status).label}</Pill>
            {' '}{result.decision}{result.decision_reason ? ` — ${result.decision_reason}` : ''}
            {result.search_ms != null && <span className="mono" style={{ fontSize: 11, color: 'var(--fg-faint)' }}> · search {kiwixMs(result.search_ms)}</span>}
          </KiwixField>
          <KiwixField label="candidates now"><KiwixCandidates server={server} candidates={result.candidates}/></KiwixField>
          <KiwixField label="books now"><KiwixHistoryBooks books={result.books}/></KiwixField>
        </div>
      )}
    </div>
  );
};

const KiwixHistoryDetail = ({ server, row, fire, onChanged }) => {
  const pattern = row.search_pattern || row.question;
  const groups = (row.books && row.books.groups) || [];
  const known = (row.candidates || []).find(c => c.book === row.book_name && c.book_uuid);
  const answered = !row.book_name ? []
    : [known ? { uuid: known.book_uuid } : { name: row.book_name }];
  return (
    <div style={{ padding: '8px 0 12px', display: 'flex', flexDirection: 'column', gap: 10 }}>
      <div style={{ display: 'grid', gap: 10, gridTemplateColumns: 'repeat(auto-fit, minmax(220px, 1fr))' }}>
        <KiwixField label="asked">{row.question}</KiwixField>
        <KiwixField label="searched for"><span className="mono">{pattern}</span></KiwixField>
        <KiwixField label="from">
          {kiwixOrigin(row.origin)}{row.room_id ? ` · ${row.room_id}` : ''}
          {row.who ? ` · ${row.who}` : ''}
        </KiwixField>
        <KiwixField label="time">
          {row.created_at ? new Date(row.created_at).toLocaleString() : '—'}
          <div className="mono" style={{ fontSize: 11, color: 'var(--fg-muted)' }}>
            search {kiwixMs(row.search_ms)} · article {kiwixMs(row.fetch_ms)} · summary {kiwixMs(row.summary_ms)}
          </div>
        </KiwixField>
      </div>
      <KiwixField label="decision">
        <b>{row.decision || '—'}</b>{row.decision_reason ? ` — ${row.decision_reason}` : ''}
      </KiwixField>
      <KiwixField label="books"><KiwixHistoryBooks books={row.books}/></KiwixField>
      <KiwixField label="candidates"><KiwixCandidates server={server} candidates={row.candidates}/></KiwixField>
      {row.extract && <KiwixField label="extract read out">{row.extract}</KiwixField>}
      {row.summary && (
        <KiwixField label={`summary${row.summary_model ? ` · ${row.summary_model}` : ''}`}>{row.summary}</KiwixField>
      )}
      {row.answer && (
        <KiwixField label="answer given">
          <div style={{ whiteSpace: 'pre-wrap', maxHeight: 220, overflowY: 'auto' }}>{row.answer}</div>
        </KiwixField>
      )}
      <div style={{ display: 'flex', gap: 14, flexWrap: 'wrap' }}>
        {row.book_name && row.article_path && (
          <KiwixLink href={articleUrl(server, row.book_name, row.article_path)}>open the article →</KiwixLink>
        )}
        {answered.length > 0 && (
          <KiwixLink href={kiwixSearchUrl(server, answered, pattern)}>search this book →</KiwixLink>
        )}
        {groups.map((g, i) => (
          <KiwixLink key={i} href={kiwixSearchUrl(server, g.books || [], pattern)}>
            search all {g.language ? `${g.language} ` : ''}books →
          </KiwixLink>
        ))}
      </div>
      <KiwixWrong row={row} fire={fire} onChanged={onChanged}/>
      <KiwixDryRun server={server} row={row} fire={fire}/>
    </div>
  );
};

const KiwixHistoryRow = ({ server, row, open, onToggle, fire, onChanged }) => {
  const st = kiwixHistoryStatus(row.status);
  return (
    <div style={{ borderTop: '1px solid var(--border-soft)' }}>
      <button type="button" onClick={onToggle} aria-expanded={open}
              style={{ all: 'unset', cursor: 'pointer', display: 'flex', gap: 8, alignItems: 'center',
                       flexWrap: 'wrap', width: '100%', padding: '9px 0', fontSize: 12 }}>
        <Icon name={open ? 'chevron-down' : 'chevron-right'} size={12}/>
        <span style={{ fontWeight: 600, minWidth: 0, overflowWrap: 'anywhere' }}>{row.question}</span>
        <Pill tone={st.tone} live={!!st.live}>{st.label}</Pill>
        {row.wrong && <Pill tone="err">wrong</Pill>}
        <span className="mono" style={{ marginLeft: 'auto', fontSize: 11, color: 'var(--fg-faint)' }}>
          {kiwixOrigin(row.origin)}{row.room_id ? ` · ${row.room_id}` : ''}{row.who ? ` · ${row.who}` : ''}
          {' · '}{row.created_at ? kiwixCheckedAgo(Date.parse(row.created_at)) : ''}
        </span>
        {(row.article_title || row.decision_reason) && (
          <span style={{ flexBasis: '100%', paddingLeft: 20, color: 'var(--fg-muted)',
                         overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
            {row.article_title ? `${row.article_title} · ${row.book_name}` : row.decision_reason}
          </span>
        )}
      </button>
      {open && <div style={{ paddingLeft: 20 }}>
        <KiwixHistoryDetail server={server} row={row} fire={fire} onChanged={onChanged}/>
      </div>}
    </div>
  );
};

const KiwixHistory = ({ server, fire }) => {
  const [room, setRoom] = React.useState('');
  const [status, setStatus] = React.useState('');
  const [book, setBook] = React.useState('');
  const [origin, setOrigin] = React.useState('');
  const [from, setFrom] = React.useState('');
  const [to, setTo] = React.useState('');
  const [wrongOnly, setWrongOnly] = React.useState(false);
  const [openId, setOpenId] = React.useState(null);
  const [patches, setPatches] = React.useState({});
  const [clearing, setClearing] = React.useState(false);

  const params = new URLSearchParams();
  if (room) params.set('room', room);
  if (status) params.set('status', status);
  if (book) params.set('book', book);
  if (origin) params.set('origin', origin);
  if (from) params.set('since', kiwixDayStart(from));
  if (to) params.set('until', kiwixDayAfter(to));
  if (wrongOnly) params.set('wrong', 'true');
  const list = kiwixUsePaged(`${KIWIX_API}/history?${params.toString()}`, {
    pageSize: 25, quiet: true, pick: d => d && d.items, key: it => it.id,
    eventTypes: ['kiwix.lookups.changed'],
  });
  const extra = list.extra || {};
  const facets = extra.facets || { rooms: [], books: [], origins: [] };
  const admin = !!extra.admin;
  // Admins see who asked: named from the dashboard's people list (the
  // household's own read), "person #id" when it can't say.
  const { data: people } = useApiObject(admin ? '/api/people' : null, { quiet: true });
  const names = React.useMemo(() => {
    const m = {};
    (Array.isArray(people) ? people : []).forEach(p => { m[p.id] = p.name || p.display_name; });
    return m;
  }, [people]);
  const rows = list.items.map(r => {
    const row = Object.assign({}, r, patches[r.id] || {});
    if (admin && row.person_id != null) row.who = names[row.person_id] || `person #${row.person_id}`;
    return row;
  });
  const filtered = !!(room || status || book || origin || from || to || wrongOnly);

  const clearAll = async () => {
    if (!window.confirm('Delete every lookup in History? This can’t be undone.')) return;
    setClearing(true);
    try {
      const res = await apiPost(`${KIWIX_API}/history/clear`);
      fire(`History cleared (${res.deleted} lookups)`);
      setPatches({});
      if (list.reload) list.reload();
    } catch (e) {
      const msg = kiwixFailureText('clear History', e);
      if (msg) fire(msg);
    } finally {
      setClearing(false);
    }
  };

  const sel = (label, value, set, options) => (
    <select className="cal-inp" aria-label={label} value={value} onChange={e => set(e.target.value)}
            style={{ flex: '0 1 170px', minWidth: 0 }}>
      {options.map(([v, l]) => <option key={v} value={v}>{l}</option>)}
    </select>
  );

  return (
    <Card title="history">
      <div style={{ padding: '0 16px 4px', display: 'flex', flexDirection: 'column', gap: 10 }}>
        <div style={{ fontSize: 12, color: 'var(--fg-muted)' }}>
          Every lookup asked by voice in a room or with ask the library, with what was searched
          and why the answer was picked. Lookups asked in a chat stay private and aren't kept.
          Old lookups are deleted after the days set in
          Settings (30 by default).{admin ? ' As an admin you also see who asked.' : ''}
        </div>
        <div style={{ display: 'flex', gap: 8, flexWrap: 'wrap', alignItems: 'center' }}>
          {sel('room', room, setRoom, [['', 'every room'], ['-', 'no room'],
            ...facets.rooms.map(r => [r, r])])}
          {sel('status', status, setStatus, [['', 'any status'],
            ...Object.keys(KIWIX_HISTORY_STATUS).map(s => [s, KIWIX_HISTORY_STATUS[s].label])])}
          {sel('book', book, setBook, [['', 'any book'], ...facets.books.map(b => [b, b])])}
          {sel('origin', origin, setOrigin, [['', 'from anywhere'],
            ...facets.origins.map(o => [o, kiwixOrigin(o)])])}
          <label style={{ fontSize: 12, display: 'flex', gap: 4, alignItems: 'center' }}>
            from <input type="date" className="cal-inp" value={from} onChange={e => setFrom(e.target.value)}/>
          </label>
          <label style={{ fontSize: 12, display: 'flex', gap: 4, alignItems: 'center' }}>
            to <input type="date" className="cal-inp" value={to} onChange={e => setTo(e.target.value)}/>
          </label>
          <KiwixChip active={wrongOnly} onClick={() => setWrongOnly(!wrongOnly)}>marked wrong</KiwixChip>
          {admin && (
            <span style={{ marginLeft: 'auto' }}>
              <Button icon="trash-2" disabled={clearing} onClick={clearAll}>
                {clearing ? 'clearing…' : 'clear all history'}
              </Button>
            </span>
          )}
        </div>
        <div>
          {rows.map(r => (
            <KiwixHistoryRow key={r.id} server={server} row={r} fire={fire}
                             open={openId === r.id}
                             onToggle={() => setOpenId(openId === r.id ? null : r.id)}
                             onChanged={(patch) => setPatches(p => Object.assign({}, p, { [r.id]: Object.assign({}, p[r.id] || {}, patch) }))}/>
          ))}
          {!list.loading && !list.error && rows.length === 0 && !list.hasMore && (
            <div style={{ fontSize: 12, color: 'var(--fg-muted)', padding: '10px 0' }}>
              {filtered ? 'no lookups match' : 'no lookups yet: try "look up quantum entanglement" on any satellite'}
            </div>
          )}
        </div>
      </div>
      {typeof PagedListFooter === 'function'
        ? <PagedListFooter list={list} noun="lookups"/>
        : list.loading && <div style={{ padding: 12, fontSize: 11, color: 'var(--fg-muted)' }}>loading…</div>}
    </Card>
  );
};

/* ---- Page ----------------------------------------------------------- */
/* "just now" / "3m ago" for the refresh stamp. */
const kiwixCheckedAgo = (at) => {
  const s = (Date.now() - at) / 1000;
  if (s < 30) return 'just now';
  if (s < 90) return '1m ago';
  if (s < 3600) return `${Math.round(s / 60)}m ago`;
  if (s < 86400) return `${Math.round(s / 3600)}h ago`;
  return `${Math.round(s / 86400)}d ago`;
};

const LibraryPage = () => {
  const [fire, toastNode] = useToast();
  const [busy, setBusy] = React.useState(false);
  // refresh re-reads visibly: the button says "checking…" while the probe
  // runs, then a stamp says when the page last checked.
  const [checking, setChecking] = React.useState(false);
  const [checkedAt, setCheckedAt] = React.useState(null);
  const [tab, setTab] = React.useState(null);      // null = by the shelf
  const [, setKiwixTick] = React.useState(0);
  React.useEffect(() => {
    if (!checkedAt) return;
    const id = setInterval(() => setKiwixTick(n => n + 1), 15000);
    return () => clearInterval(id);
  }, [checkedAt]);

  const { data: overview, loading, refresh } = useApiObject(
    `${KIWIX_API}/overview`,
    { eventTypes: ['kiwix.server.changed', 'kiwix.downloads.changed', 'kiwix.lookups.changed'] },
  );

  const onAction = async (action) => {
    setBusy(true);
    try {
      await apiPost(`${KIWIX_API}/server/${action}`);
      fire(`${action} requested`);
      setTimeout(async () => {
        try { await apiPost(`${KIWIX_API}/probe`); await refresh(); } catch {}
      }, 1500);
    } catch (e) {
      fire(`${action} failed: ${e.message}`);
    } finally {
      setBusy(false);
    }
  };

  const checkNow = async () => {
    if (checking) return;
    setChecking(true);
    try {
      await apiPost(`${KIWIX_API}/probe`);
      await refresh();
      setCheckedAt(Date.now());
    } catch (e) {
      const msg = kiwixFailureText('refresh', e);
      if (msg) fire(msg);
    } finally {
      setChecking(false);
    }
  };

  const server = overview?.server || null;
  const meta = server ? statusMeta(server.status) : null;
  const zims = overview?.zims || [];
  const shelfEmpty = zims.length === 0;
  const downloads = overview?.downloads || [];
  const shelfNames = React.useMemo(() => new Set(zims.map(z => z.name)), [zims]);
  const onGet = useKiwixGet(fire, refresh);
  // Getting books is always one tab away; while the shelf is empty it is
  // where the page opens.
  const view = tab || (shelfEmpty ? 'get' : 'library');
  const waiting = !!server && server.managed && server.status === 'no_archives';

  return (
    <div className="page">
      <PageHeader
        title="Library"
        sub={server
          ? `kiwix offline knowledge · ${server.managed ? 'managed by domovoi' : 'external'} · ${meta.label}`
          : 'kiwix offline knowledge'}
        actions={
          <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
            {checkedAt && !checking && (
              <span className="mono" style={{ fontSize: 11, color: 'var(--fg-faint)' }}
                    title={new Date(checkedAt).toLocaleString()}>
                checked {kiwixCheckedAgo(checkedAt)}
              </span>
            )}
            <Button icon={checking ? 'loader' : 'refresh-cw'} disabled={checking} onClick={checkNow}>
              {checking ? 'checking…' : 'refresh'}
            </Button>
            {server && view === 'library' && (
              <Button variant="primary" icon="plus" onClick={() => setTab('get')}>add books</Button>
            )}
          </div>
        }
      />

      {overview && overview.core_online === false && (
        <Card>
          <div style={{ padding: '10px 16px', fontSize: 12, color: 'var(--warn-ink, var(--warn))' }}>
            core service unreachable — showing the last known state
          </div>
        </Card>
      )}

      {loading && !overview ? (
        <div style={{ padding: 28, textAlign: 'center', fontSize: 12, color: 'var(--fg-muted)' }}>
          loading…
        </div>
      ) : !server ? (
        <Card>
          <Empty title="no library yet"
                 sub="the plugin is provisioning — this page updates live"/>
        </Card>
      ) : (
        <div style={{ display: 'flex', flexDirection: 'column', gap: 16 }}>
          <Tabs value={view} onChange={setTab} tabs={[
            { id: 'library', label: 'your library', count: zims.length },
            { id: 'get', label: 'get books' },
            { id: 'history', label: 'history' },
          ]}/>
          {view === 'library' ? (
            <React.Fragment>
              <ServerCard server={server} overview={overview} busy={busy} onAction={onAction}
                          onGetBooks={() => setTab('get')}/>
              {/* An empty library can't answer a search. */}
              {!shelfEmpty && <AskBox server={server} fire={fire}/>}
              <KiwixQueue downloads={downloads} fire={fire} refresh={refresh}
                          atOnce={overview.downloads_at_once}/>
              <Shelf zims={zims}/>
              <Lookups server={server} lookups={overview.lookups || []}
                       onHistory={() => setTab('history')}/>
            </React.Fragment>
          ) : view === 'history' ? (
            <KiwixHistory server={server} fire={fire}/>
          ) : (
            <React.Fragment>
              {waiting && (
                <div style={{ fontSize: 13, color: 'var(--fg-muted)' }}>
                  The library starts by itself when it has its first book: get one here,
                  or drop .zim files into {kiwixFolder(overview.archive_folder)}.
                </div>
              )}
              <KiwixQueue downloads={downloads} fire={fire} refresh={refresh}
                          atOnce={overview.downloads_at_once}/>
              {shelfEmpty && (
                <KiwixStarter downloads={downloads} shelfNames={shelfNames} onGet={onGet}/>
              )}
              <KiwixCatalog downloads={downloads} shelfNames={shelfNames} onGet={onGet}
                            archiveFolder={overview.archive_folder}
                            defaultLang={overview.search_lang}/>
            </React.Fragment>
          )}
        </div>
      )}

      {toastNode}
    </div>
  );
};

/* Namespaced window registry — the only global export. */
window.DomovoiPlugins = window.DomovoiPlugins || {};
window.DomovoiPlugins.kiwix = window.DomovoiPlugins.kiwix || {};
window.DomovoiPlugins.kiwix.pages = Object.assign(
  {}, window.DomovoiPlugins.kiwix.pages, { LibraryPage },
);
