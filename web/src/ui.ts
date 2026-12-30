// The dashboard: 4 tabs routed by hash, each a headline number, one chart, 3 fact cards and one
// "Claude says" line. Look, words and layout follow two designs: a phone at 390px
// (dark hero cards, bottom tab bar, receipt as a bottom sheet) and a desktop at 1280px (flat,
// pill tabs, receipt as a side drawer). Same markup for both; style.css switches at 760px.
import { sizeLineSvg } from './charts';
import type { SizePoint, TabLineKey } from './data';
import { day, dow, esc, plural, tok, usd } from './format';
import { OFF, weekDays, weekLine, weekName, weekTips, type Model, type Split, type TipSet } from './model';
import { calm, countUp, num, settle } from './motion';
import { reportDetails, reportFor, tabSay } from './report';

export const TABS = [['overview', 'Overview'], ['spending', 'Spending'], ['runs', 'Chats'], ['size', 'Size']] as const;
type Tab = (typeof TABS)[number][0];

const SPLITS: [Split, string][] = [['repo', 'Project'], ['source', 'Environment'], ['model', 'Model'], ['role', 'Chat type']];
const DL = ['M', 'T', 'W', 'T', 'F', 'S', 'S'];
const RUNS_SHOWN = 10;

/** Heatmap colour step for a day's value. */
const shade = (v: number): number => (v < OFF ? 0 : v < 25 ? 1 : v < 100 ? 2 : v < 300 ? 3 : 4);
/** "Tue 1 Dec". */
const dayLong = (d: string): string => `${dow(d)} ${day(d)}`;

export interface Deps {
  loadSeries: (chatId: string) => Promise<SizePoint[]>;
  /** Left out in demo mode, which has no account: a "Sample data" label shows instead. */
  signOut?: () => void;
}

/** Mounts the dashboard; returns a function that unmounts it (listeners, dialog). */
export function mountDashboard(app: HTMLElement, m: Model, deps: Deps): () => void {
  const L = m.weeks.length;
  // In-memory state per tab; switching tabs keeps it.
  const st = {
    week: Math.max(0, L - 2),                      // last week
    day: null as string | null,                    // a tapped day in the week shown
    split: 'repo' as (typeof SPLITS)[number][0],
    run: (m.runs[0]?.id ?? null) as string | null, // the biggest
    comp: m.compacts.length - 1,                   // the newest auto-compact
  };
  const series = new Map<string, Promise<SizePoint[]>>();
  const since = m.first ? `since ${day(m.first)}` : 'so far';

  const account = (cls: string) => (deps.signOut
    ? `<button type="button" class="so ${cls}">Sign out</button>` : `<span class="sample ${cls}">Sample data</span>`);

  app.innerHTML = `<div class="app">
    <header class="top"><div class="brand"><i aria-hidden="true"></i>Claude usage</div><p class="pt" id="pt"></p>
      <nav class="tabs" aria-label="Sections">${TABS.map(([k, l]) => `<a href="#${k}" data-k="${k}">${l}</a>`).join('')}</nav>
      ${account('so-ph')}</header>
    <main id="main"></main>
    <footer class="foot"><span>$ = value at API prices, not your plan bill</span>${account('so-dk')}</footer></div>
    <dialog class="rcpt" id="rcpt" aria-label="Week receipt"></dialog>`;
  app.querySelectorAll('.so').forEach((b) => b.addEventListener('click', () => deps.signOut?.()));
  const main = app.querySelector<HTMLElement>('#main')!;
  const dlg = app.querySelector<HTMLDialogElement>('#rcpt')!;
  dlg.addEventListener('click', (e) => { // a tap on the backdrop (outside the sheet's box) closes it; its own padding doesn't
    if (e.target !== dlg) return;
    const r = dlg.getBoundingClientRect();
    if (e.clientX < r.left || e.clientX > r.right || e.clientY < r.top || e.clientY > r.bottom) dlg.close();
  });

  const insights = (t: TipSet, extra = '') => `<section class="tips" aria-label="Insights"><div class="facts">${t.tips.map((f) =>
    `<div class="tip ${f.tone}"><i class="dot" aria-hidden="true"></i><span class="fl">${esc(f.say)}</span><b class="fn">${esc(f.big)}</b></div>`).join('')}</div>
    <p class="say"><svg width="18" height="18" viewBox="0 0 24 24" aria-hidden="true"><path d="M12 3v4M12 17v4M3 12h4M17 12h4M6 6l2.5 2.5M15.5 15.5 18 18M6 18l2.5-2.5M15.5 8.5 18 6"/></svg><span><span class="mute">Claude says ·</span> ${esc(t.say)}</span></p>${extra}</section>`;
  const chips = (id: string, list: [string, string][], cur: string) =>
    `<div class="chips" id="${id}" role="group" aria-label="Split by">${list.map(([k, l]) => `<button type="button" data-v="${k}" aria-pressed="${cur === k}">${l}</button>`).join('')}</div>`;

  // ---------- Overview: week stepper, big number, a bar per day, receipt, calendar heatmap ----------
  const overview = () => {
    const w = m.weeks[st.week];
    if (!w) return `<section class="hero"><h1 class="big zero">$0</h1><p class="wline">No chats recorded yet.</p></section>` + insights(weekTips(m, 0));
    const days = weekDays(m, st.week), mx = Math.max(OFF, ...days.map((d) => d.v));
    const big = days.reduce((a, d) => (d.v > a.v ? d : a), days[0]!);
    const picked = days.find((d) => d.d === st.day);
    const dayHover = picked ? `${dayLong(picked.d)} · ${usd(picked.v, 0)}` : big.v >= OFF ? `Biggest: ${dayLong(big.d)} · ${usd(big.v, 0)}` : '';
    const rep = reportFor(m.reports, w.w), tips = weekTips(m, st.week);
    if (rep) tips.say = rep.summary;
    const failed = !rep && m.reportsFailed
      ? '<p class="say-err" role="status">Couldn\'t load Claude\'s note for this week. Reload the page to try again.</p>' : '';
    const cols = m.weeks.map((_, c) => `<div class="cc${c === st.week ? ' on' : ''}">${weekDays(m, c).map((d) => d.future || d.before
      ? '<span class="cell nx"></span>'
      : `<button type="button" class="cell s${shade(d.v)}" data-w="${c}" data-d="${d.d}" aria-label="${esc(dayLong(d.d))}: ${esc(usd(d.v, 0))}"></button>`).join('')}</div>`).join('');
    return `<section class="hero ov">
      <div class="ov-l">
        <div class="step"><button type="button" id="wprev" aria-label="Previous week"${st.week === 0 ? ' disabled' : ''}>‹</button><span id="wname" tabindex="-1">${esc(weekName(m, st.week))}</span><button type="button" id="wnext" aria-label="Next week"${st.week >= L - 1 ? ' disabled' : ''}>›</button></div>
        <h1 class="big${w.v < 0.005 ? ' zero' : ''}">${num(w.v, 'usd0')}</h1>
        <p class="wline">${esc(weekLine(m, st.week))}</p>
        <button type="button" class="rbtn" id="ropen">View receipt</button>
      </div>
      <div class="ov-r"><div class="dh"><span>Per day</span><span id="dayh">${esc(dayHover)}</span></div>
        <div class="dbars" id="dbars" role="group" aria-label="Spend per day">${days.map((d, i) =>
          `<button type="button" data-d="${d.d}" aria-pressed="${d.d === st.day}" aria-label="${esc(dayLong(d.d))}: ${d.future ? 'not yet' : esc(usd(d.v, 0))}"${d.future ? ' disabled' : ''}><span class="b growup${d.d === st.day ? ' sel' : big.v >= OFF && d.d === big.d ? ' top' : ''}" style="height:${Math.max(2, (d.v / mx) * 100)}%;animation-delay:${i * 0.04}s"></span><span class="l">${DL[i]}</span></button>`).join('')}</div></div>
    </section>
    <section class="card cal" aria-label="Every day ${esc(since)}"><div class="calh"><span>Every day ${esc(since)} · <b>${esc(usd(m.total, 0))}</b></span><span>Tap a day to jump to its week</span></div>
      <div class="calw" id="calw"><div class="calg">${cols}</div></div></section>
    ${insights(tips, rep ? reportDetails(rep) : failed)}`;
  };

  /** A tab's rule-based tips with Claude's line for that tab, when the newest report has one. */
  const said = (t: TipSet, tab: TabLineKey): TipSet => ({ ...t, say: tabSay(m.reports, tab, t.say, m.today) });

  const receipt = () => {
    const w = m.weeks[st.week];
    if (!w) return;
    dlg.innerHTML = `<button type="button" class="rclose" id="rclose">Close</button>
      <article class="paper"><div class="ph"><p><b>CLAUDE USAGE</b></p><p>${esc(weekName(m, st.week))} · ${esc(day(w.w))}</p></div><hr>
      ${weekDays(m, st.week).map((d) => `<div class="rl"><span>${esc(dayLong(d.d).toUpperCase())}</span><i></i><span>${d.future ? '—' : esc(usd(d.v, 2))}</span></div>`).join('')}
      <hr><div class="rtot"><b>TOTAL</b><b>${esc(usd(w.v, 0))}</b></div><p class="rn">${esc(weekLine(m, st.week))}</p></article>`;
    dlg.querySelector('#rclose')!.addEventListener('click', () => dlg.close());
    if (typeof dlg.showModal === 'function') dlg.showModal(); else dlg.setAttribute('open', '');
  };

  // ---------- Spending: splits + top chats ----------
  const spending = () => {
    const list = m.splits[st.split], mx = Math.max(1, ...list.map((r) => r[1]));
    return `<section class="hero"><p class="kick">Where it went · ${esc(since)}</p><h1 class="big">${num(m.total, 'usd0')}</h1></section>
      <div class="pair"><section class="wide">${chips('split', SPLITS, st.split)}
        ${list.length ? `<div class="rows card-ph">${list.map(([l, v], i) => `<div class="row"><span class="l" title="${esc(l)}">${esc(l)}</span><span class="t"><i class="grow${i === 0 ? ' top' : ''}" style="width:${Math.max(1, (Math.max(0, v) / mx) * 100)}%"></i></span><span class="v">${esc(usd(v, v >= 100 ? 0 : 2))}</span></div>`).join('')}</div>` : '<p class="empty">No data yet.</p>'}</section>
      <aside class="card side"><h2>Most expensive chats</h2>${m.topChats.length ? `<ol class="topl">${m.topChats.slice(0, 5).map((c) =>
        `<li><span class="tt"><span class="tn">${esc(c.title)}</span><small>${esc(day(c.day))}</small></span><b class="v">${esc(usd(c.v, 0))}</b></li>`).join('')}</ol>` : '<p class="empty">No chats yet.</p>'}</aside></div>
      ${insights(said(m.tips.spending, 'spending'))}`;
  };

  // ---------- Chats: orchestrator version comparison + run list / detail ----------
  const runs = () => {
    const vs = m.versions, vmx = Math.max(1, ...vs.map((v) => v.avg ?? 0));
    const before = vs[0]?.avg, latest = [...vs].reverse().find((v) => v.avg != null && v !== vs[0])?.avg;
    const x = before && latest ? before / latest : 0, cheaper = x >= 1.1;
    const head = cheaper ? `${x >= 10 ? Math.round(x) : x.toFixed(1)}× cheaper` : String(m.runCount);
    const sub = cheaper ? 'since the orchestrator skill.' : `${m.runCount === 1 ? 'orchestrator chat' : 'orchestrator chats'}, each with its builders.`;
    const aria = 'Average per chat by skill version: ' + vs.map((v) => `${v.v} ${v.avg == null ? 'none' : usd(v.avg, 0)}`).join(', ');
    const r = m.runs.find((x) => x.id === st.run) ?? m.runs[0];
    const shown = m.runs.slice(0, RUNS_SHOWN);
    if (r && !shown.some((x) => x.id === r.id)) shown.push(r);
    const rmx = m.runs[0]?.total || 1;
    const split = (x: NonNullable<typeof r>) => `<span class="stack" aria-hidden="true"><i class="o" style="flex:${Math.max(0, x.own)}"></i><i class="k" style="flex:${Math.max(0, x.kids)}"></i></span>
      <span class="lg"><span class="o">Orchestrator ${esc(usd(x.own, 0))}</span><span>Builders ${esc(usd(x.kids, 0))}</span></span>`;
    const typical = (x: NonNullable<typeof r>) => (m.runMed ? ` · ${(x.total / m.runMed).toFixed(1)}× typical` : '');
    return `<section class="hero ch"><div class="ch-l"><p class="kick">Orchestrator chats, with their builders</p><h1 class="big">${esc(head)}</h1><p class="wline">${esc(sub)}</p></div>
      <div class="vbars" role="img" aria-label="${esc(aria)}">${vs.map((v, i) => `<div><span class="amt">${v.avg == null ? '–' : esc(usd(v.avg, 0))}</span><span class="b growup${i === 0 ? ' first' : ''}" style="height:${v.avg == null ? 0 : Math.max(3, (v.avg / vmx) * 100)}%;animation-delay:${i * 0.06}s"></span><span class="l">${esc(v.v)}</span></div>`).join('')}</div></section>
      ${r ? `<div class="pair"><div class="wide runs" id="runs">${shown.map((x) => `<button type="button" data-id="${esc(x.id)}" aria-pressed="${x.id === r.id}">
        <span class="rt"><b class="tn">${esc(x.title)}</b><b class="v">${esc(usd(x.total, 0))}</b></span><span class="rb"><i class="grow${x.total > m.runMed * 5 && m.runMed ? ' hot' : ''}" style="width:${(x.total / rmx) * 100}%"></i></span>
        <span class="rm">${esc(day(x.day))} · ${plural(x.builders, 'builder chat')}${typical(x)}</span>${x.id === r.id ? `<span class="rx">${split(x)}</span>` : ''}</button>`).join('')}</div>
        <aside class="card side bd" id="bd"><p class="kick">${esc(day(r.day))} · ${plural(r.builders, 'builder chat')}</p><h2>${esc(r.title)}</h2><p class="bdv">${esc(usd(r.total, 0))}</p>${split(r)}</aside></div>`
        : '<p class="empty">No orchestrator chats yet. They show once a chat starts builder chats.</p>'}
      ${insights(said(m.tips.runs, 'chats'))}`;
  };

  // ---------- Size: headline middle size, compact list, growth chart with a dashed middle line ----------
  const size = () => {
    const c = m.compacts[st.comp];
    if (!c) return `<section class="hero"><p class="kick">Auto-compacts</p><h1 class="big zero">None yet</h1><p class="wline">They show once the laptop hook or a cloud chat records one.</p></section>${insights(said(m.tips.size, 'size'))}`;
    const order = m.compacts.map((x, i) => [x, i] as const).sort((a, b) => b[0].tokens - a[0].tokens);
    const top = Math.max(500000, m.sizeRange[1]), at = (v: number) => Math.min(100, (v / top) * 100);
    const [lo, hi] = m.sizeRange;
    return `<section class="hero sz"><p class="kick">Your chats auto-compact at about</p><h1 class="big">${num(m.mid, 'tok')}</h1><p class="wline">tokens. Range ${tok(lo)}–${tok(hi)} across ${plural(m.compacts.length, 'compact')}.</p></section>
      <div class="pair szp"><div class="wide comps card-ph" id="comp">${order.map(([x, i]) => `<button type="button" data-i="${i}" aria-pressed="${i === st.comp}">
        <span class="ct"><b class="tn">${esc(x.title)}</b><small>${esc(day(x.day))} · ${x.source === 'laptop' ? 'laptop' : 'cloud'}</small></span>
        <span class="trk"><i class="grow${x.tokens >= m.mid ? ' over' : ''}" style="width:${at(x.tokens)}%"></i><em style="left:${at(m.mid)}%"></em></span><b class="v">${tok(x.tokens)}</b></button>`).join('')}</div>
      <aside class="card side szd" id="szd"><p class="kick">How it grew · ${esc(day(c.day))}</p><h2>${esc(c.title)}</h2>
        <svg id="sz" viewBox="0 0 300 160" preserveAspectRatio="none" role="img" aria-label="${esc(`${c.title} grew to ${tok(c.tokens)} before compacting`)}"></svg>
        <p class="note">Dashed line = ${tok(m.mid)}. Drops are earlier compacts.</p></aside></div>
      ${insights(said(m.tips.size, 'size'))}`;
  };

  const V: Record<Tab, () => string> = { overview, spending, runs, size };

  const drawSize = () => {
    const c = m.compacts[st.comp], svg = main.querySelector<SVGSVGElement>('#sz');
    if (!c || !svg) return;
    svg.innerHTML = sizeLineSvg([], c, m.mid);
    if (!series.has(c.chatId)) series.set(c.chatId, deps.loadSeries(c.chatId).catch(() => []));
    const want = st.comp;
    void series.get(c.chatId)!.then((pts) => {
      if (st.comp !== want || !svg.isConnected) return;
      svg.innerHTML = sizeLineSvg(pts, c, m.mid);
    });
  };

  const scrollTo = (el: Element | null) => el?.scrollIntoView({ behavior: calm() ? 'auto' : 'smooth', block: 'nearest' });
  const phone = () => matchMedia('(max-width: 759px)').matches;

  // `fresh` = a new view (entrance plays); otherwise a redraw after a tap (no replay).
  function render(k: Tab, fresh: boolean, focus?: string) {
    const y = scrollY;
    main.innerHTML = `<div class="view v-${k}">${V[k]()}</div>`;
    if (fresh) countUp(main); else { settle(main); window.scrollTo(0, y); }
    app.querySelector('#pt')!.textContent = TABS.find((t) => t[0] === k)![1];
    app.querySelectorAll<HTMLAnchorElement>('.tabs a').forEach((a) => (a.dataset.k === k ? a.setAttribute('aria-current', 'page') : a.removeAttribute('aria-current')));
    const on = (sel: string, fn: (b: HTMLElement) => void) => main.querySelectorAll<HTMLElement>(sel).forEach((b) => b.addEventListener('click', () => fn(b)));
    const again = (f: string) => render(k, false, f);

    // Keep focus on the arrow that was pressed; at either end (it turns disabled) move it to the other arrow.
    const stepFocus = (want: '#wprev' | '#wnext') => {
      const atEnd = want === '#wprev' ? st.week === 0 : st.week >= L - 1;
      const other = want === '#wprev' ? (st.week >= L - 1 ? '#wname' : '#wnext') : (st.week === 0 ? '#wname' : '#wprev');
      return atEnd ? other : want;
    };
    on('#wprev', () => { st.week = Math.max(0, st.week - 1); st.day = null; again(stepFocus('#wprev')); });
    on('#wnext', () => { st.week = Math.min(L - 1, st.week + 1); st.day = null; again(stepFocus('#wnext')); });
    on('#dbars button', (b) => { st.day = b.dataset.d ?? null; again(`#dbars button[data-d="${st.day}"]`); });
    on('#calw button', (b) => { st.week = Number(b.dataset.w); st.day = b.dataset.d ?? null; again(`#calw button[data-d="${st.day}"]`); });
    on('#ropen', receipt);
    on('#split button', (b) => { st.split = b.dataset.v as typeof st.split; again(`#split button[data-v="${st.split}"]`); });
    on('#runs button', (b) => { st.run = b.dataset.id ?? null; again(`#runs button[data-id="${CSS.escape(st.run ?? '')}"]`); if (!phone()) return; scrollTo(main.querySelector('#runs [aria-pressed="true"]')); });
    on('#comp button', (b) => { st.comp = Number(b.dataset.i); again(`#comp button[data-i="${st.comp}"]`); if (phone()) scrollTo(main.querySelector('#szd')); });
    if (k === 'size') drawSize();
    const cw = main.querySelector<HTMLElement>('#calw');
    if (cw) { // keep the week shown in view (the newest weeks are on the right)
      const col = cw.querySelector<HTMLElement>('.cc.on');
      cw.scrollLeft = col ? Math.max(0, col.offsetLeft - cw.clientWidth + col.offsetWidth + 24) : cw.scrollWidth;
    }
    if (focus) main.querySelector<HTMLElement>(focus)?.focus({ preventScroll: true });
  }

  const current = (): Tab => (TABS.find((t) => t[0] === location.hash.slice(1))?.[0] ?? 'overview');
  const route = () => { if (dlg.open) dlg.close(); render(current(), true); window.scrollTo(0, 0); };
  window.addEventListener('hashchange', route);
  route();
  return () => {
    window.removeEventListener('hashchange', route);
    if (dlg.open) dlg.close();
  };
}
