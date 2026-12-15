// Range practice: the shots of the range session (this server's /range/shots, GSPro's own record of
// the range) and the Play / Range mode (/mode), shared by the floor (/floor) and the TV (/range/tv).
//
//   RangeData.load()                 -> { mode, shots: [...oldest first], message, demo }
//   RangeData.byClub(shots)          -> [{ club, n, carry, total, ball, launch, spin, apex, offline, left, right, spread }]
//   RangeData.watchMode(fn)          calls fn(mode) now and whenever it changes
//   RangeData.setMode('range'), RangeData.newSession()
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

  return {
    load, byClub, watchMode, mean, sd, f,
    setMode: mode => post('/mode', { mode }),
    newSession: () => post('/range/session', { action: 'new' }),
    allShots: () => post('/range/session', { action: 'all' }),
  };
})();
