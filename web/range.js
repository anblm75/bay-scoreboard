// Range practice: the shots of the range session (this server's /range/shots, GSPro's own record of
// the range) and the Play / Range mode (/mode), shared by the floor (/floor) and the TV (/range/tv).
//
//   RangeData.load()                 -> { mode, shots: [...oldest first], message, demo }
//   RangeData.byClub(shots)          -> [{ club, n, carry, total, ball, launch, spin, apex, offline, left, right, spread }]
//   RangeData.watchMode(fn)          calls fn(mode) now and whenever it changes
//   RangeData.setMode('range'), RangeData.newSession()
//   RangeData.view() / setView({chart, tv, club})   what the TV shows in Range mode (the iPad sets it)
//   RangeData.usual(days)            -> Map club -> { carry, total, offline, n }: the saved sessions'
//                                       averages (/range/history/sessions), leaving out the one on now
//   RangeData.drawLanding(canvas, shots, { all, highlight })   the top-down landing chart: one club's
//                                       shots, or every club a colour each (all), the target line up the middle
const RangeData = (() => {
  const mean = xs => xs.length ? xs.reduce((a, b) => a + b, 0) / xs.length : null;
  const sd = xs => {
    if (xs.length < 2) return null;
    const m = mean(xs);
    return Math.sqrt(xs.reduce((a, x) => a + (x - m) ** 2, 0) / (xs.length - 1));
  };
  const nums = (shots, key) => shots.map(s => s[key]).filter(v => typeof v === 'number');

  async function load() {
    const r = await fetch('/range/shots', { cache: 'no-store' });
    if (!r.ok) throw new Error(`range ${r.status}`);
    return r.json();
  }

  // One row per club, in the order the clubs were first hit. Mouse shots are left out of the numbers.
  function byClub(shots) {
    const groups = new Map();
    for (const s of shots) {
      if (s.mouse) continue;
      const key = s.club ?? '?';
      if (!groups.has(key)) groups.set(key, []);
      groups.get(key).push(s);
    }
    return [...groups].map(([club, list]) => {
      const off = nums(list, 'offline_yd');
      return {
        club, n: list.length, shots: list,
        carry: mean(nums(list, 'carry_yd')), carry_sd: sd(nums(list, 'carry_yd')),
        total: mean(nums(list, 'total_yd')), ball: mean(nums(list, 'ball_mph')),
        launch: mean(nums(list, 'launch_deg')), spin: mean(nums(list, 'spin_rpm')),
        apex: mean(nums(list, 'apex_ft')), offline: mean(off),
        left: off.length ? Math.min(...off) : null, right: off.length ? Math.max(...off) : null,
        spread: sd(off),
      };
    });
  }

  function watchMode(fn, every = 1500) {
    let last = null;
    const poll = async () => {
      try {
        const m = (await fetch('/mode', { cache: 'no-store' }).then(r => r.json())).mode;
        if (m !== last) { last = m; fn(m); }
      } catch { /* the server is restarting: keep the mode shown */ }
    };
    poll();
    return setInterval(poll, every);
  }

  const post = (path, body) => fetch(path, {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body),
  }).then(r => r.json());

  // Formatting: whole yards and mph, signed offline ("4 R", "12 L"), spin in thousands of rpm.
  const f = {
    yd: v => v == null ? '–' : `${Math.round(v)}`,
    mph: v => v == null ? '–' : `${Math.round(v)}`,
    deg: v => v == null ? '–' : `${v.toFixed(1)}°`,
    rpm: v => v == null ? '–' : `${Math.round(v).toLocaleString('en-US')}`,
    side: v => v == null ? '–' : Math.round(v) === 0 ? '0' : `${Math.abs(Math.round(v))} ${v < 0 ? 'L' : 'R'}`,
    dir: v => v == null ? '–' : Math.abs(v) < 0.05 ? '0.0°' : `${Math.abs(v).toFixed(1)}° ${v < 0 ? 'L' : 'R'}`,
  };

  // The saved sessions' averages by club, weighted by balls, without the session on now.
  async function usual(days = 30) {
    const [h, now] = await Promise.all([
      fetch(`/range/history/sessions?days=${days}`, { cache: 'no-store' }).then(r => r.json()),
      fetch('/range/shots', { cache: 'no-store' }).then(r => r.json()).catch(() => ({})),
    ]);
    const acc = new Map();
    for (const s of h.sessions || []) {
      if (s.key === now.history_key) continue;
      for (const c of s.clubs) {
        const a = acc.get(c.club) || { n: 0, sessions: 0, sums: {}, counts: {} };
        a.n += c.n; a.sessions++;
        for (const k of ['carry', 'total', 'offline', 'ball_mph']) if (c[k] != null) { a.sums[k] = (a.sums[k] || 0) + c[k] * c.n; a.counts[k] = (a.counts[k] || 0) + c.n; }
        acc.set(c.club, a);
      }
    }
    const out = new Map();
    for (const [club, a] of acc) {
      const v = k => a.counts[k] ? a.sums[k] / a.counts[k] : null;
      out.set(club, { n: a.n, sessions: a.sessions, carry: v('carry'), total: v('total'), offline: v('offline'), ball: v('ball_mph') });
    }
    return out;
  }

  const COLORS = ['#163a2c', '#2563eb', '#d97706', '#7c3aed', '#d0342c', '#0e7490', '#be185d', '#65a30d', '#92400e', '#475569'];
  const colorOf = (club, clubs) => COLORS[Math.max(0, clubs.indexOf(club)) % COLORS.length];

  // Top-down: where each ball landed, the target line up the middle. One club: its shots, the
  // average and one spread either way as a ring, the highlighted shot gold. All clubs: every
  // shot coloured by club, with each club's average marked and named.
  function drawLanding(cv, shots, { all = false, highlight = null, club = null, max = 60, font = 'Lexend, sans-serif' } = {}) {
    const r = cv.getBoundingClientRect(), dpr = window.devicePixelRatio || 1;
    cv.width = Math.max(1, r.width * dpr); cv.height = Math.max(1, r.height * dpr);
    const g = cv.getContext('2d'); g.scale(dpr, dpr);
    const w = r.width, h = r.height, fs = Math.max(11, Math.min(15, h * 0.05));
    g.clearRect(0, 0, w, h);
    const groups = byClub(shots);
    const names = groups.map(c => c.club);
    const shown = all ? groups : groups.filter(c => c.club === club);
    const pts = shown.flatMap(c => c.shots).filter(s => s.carry_yd != null && s.offline_yd != null).slice(-(all ? max * 3 : max));
    g.font = `400 ${fs}px ${font}`; g.textBaseline = 'middle';
    if (!pts.length) {
      g.fillStyle = '#86a093'; g.textAlign = 'center';
      g.fillText(all ? 'No shots yet' : 'No shots with this club yet', w / 2, h / 2); return;
    }
    const carries = pts.map(s => s.carry_yd);
    const lo = Math.max(0, Math.floor((Math.min(...carries) - 15) / 10) * 10), hi = Math.ceil((Math.max(...carries) + 10) / 10) * 10;
    const side = Math.max(15, ...pts.map(s => Math.abs(s.offline_yd) + 5));
    const pad = Math.max(26, fs * 2), X = v => w / 2 + v / side * (w / 2 - pad), Y = v => h - pad - (v - lo) / (hi - lo) * (h - 2 * pad);
    g.strokeStyle = '#dfe9e2'; g.lineWidth = 1; g.fillStyle = '#86a093'; g.textAlign = 'left';
    const step = (hi - lo) > 160 ? 40 : (hi - lo) > 80 ? 20 : 10;
    for (let v = lo; v <= hi; v += step) { g.beginPath(); g.moveTo(pad, Y(v)); g.lineTo(w - 4, Y(v)); g.stroke(); g.fillText(v, 2, Y(v)); }
    g.strokeStyle = '#1f7a52'; g.setLineDash([6, 6]); g.lineWidth = 2;
    g.beginPath(); g.moveTo(X(0), pad / 2); g.lineTo(X(0), h - pad / 2); g.stroke(); g.setLineDash([]);
    const dot = Math.max(5, Math.min(8, h / 45));
    if (!all) {
      const c = shown[0];
      if (c && c.carry != null && c.offline != null) {
        const sx = (c.spread ?? 0) / side * (w / 2 - pad), sy = (c.carry_sd ?? 0) / (hi - lo) * (h - 2 * pad);
        g.fillStyle = 'rgba(31,122,82,.12)'; g.strokeStyle = 'rgba(31,122,82,.5)';
        g.beginPath(); g.ellipse(X(c.offline), Y(c.carry), Math.max(sx, 6), Math.max(sy, 6), 0, 0, Math.PI * 2); g.fill(); g.stroke();
      }
      const hi_ = highlight ?? pts[pts.length - 1].id;
      for (const s of pts) {
        const on = s.id === hi_;
        if (on) continue;
        g.beginPath(); g.arc(X(s.offline_yd), Y(s.carry_yd), dot, 0, Math.PI * 2); g.fillStyle = '#163a2c'; g.fill();
      }
      const on = pts.find(s => s.id === hi_);
      if (on) {
        g.beginPath(); g.arc(X(on.offline_yd), Y(on.carry_yd), dot + 3, 0, Math.PI * 2);
        g.fillStyle = '#f5c95c'; g.fill(); g.strokeStyle = '#8a6a08'; g.lineWidth = 2; g.stroke();
      }
    } else {
      const newest = pts[pts.length - 1].id;
      for (const s of pts) {
        g.beginPath(); g.arc(X(s.offline_yd), Y(s.carry_yd), s.id === newest ? dot + 2 : dot - 1, 0, Math.PI * 2);
        g.globalAlpha = s.id === newest ? 1 : 0.75; g.fillStyle = colorOf(s.club ?? '?', names); g.fill(); g.globalAlpha = 1;
        if (s.id === newest) { g.strokeStyle = '#f5c95c'; g.lineWidth = 3; g.stroke(); }
      }
      g.textAlign = 'left'; g.font = `600 ${fs}px ${font}`;
      for (const c of shown) {           // each club's average: a ring and its name
        if (c.carry == null || c.offline == null) continue;
        const x = X(c.offline), y = Y(c.carry), col = colorOf(c.club, names);
        g.beginPath(); g.arc(x, y, dot + 5, 0, Math.PI * 2); g.strokeStyle = col; g.lineWidth = 2.5; g.stroke();
        const label = `${c.club} ${Math.round(c.carry)}`;
        const tw = g.measureText(label).width, lx = Math.min(x + dot + 9, w - tw - 8);
        g.fillStyle = 'rgba(255,255,255,.85)'; g.fillRect(lx - 3, y - fs * 0.7, tw + 6, fs * 1.4);
        g.fillStyle = col; g.fillText(label, lx, y);
      }
      g.font = `400 ${fs}px ${font}`;
    }
    g.fillStyle = '#4d6b5d'; g.textAlign = 'center';
    g.fillText('L', pad + 6, h - 8); g.fillText('R', w - 10, h - 8);
  }

  return {
    load, byClub, watchMode, mean, sd, f, usual, drawLanding, colorOf,
    view: () => fetch('/range/view', { cache: 'no-store' }).then(r => r.json()),
    setView: changes => post('/range/view', changes),
    setMode: mode => post('/mode', { mode }),
    newSession: () => post('/range/session', { action: 'new' }),
    allShots: () => post('/range/session', { action: 'all' }),
  };
})();
