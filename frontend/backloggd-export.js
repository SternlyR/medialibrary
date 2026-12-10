// Backloggd export for the Media Library games diary.
// Run in the browser console on backloggd.com (signed in or not); it reads
// your public Played, Playing and Backlog lists and downloads backloggd-export.json.
(async () => {
  const m = location.pathname.match(/^\/u\/([^/]+)/);
  const user = m ? m[1] : prompt('Your Backloggd username?');
  if (!user) return;
  const lists = {
    played: `/u/${user}/games/played/by/last_played/type:played;/`,
    playing: `/u/${user}/games/added/type:playing;/`,
    backlog: `/u/${user}/games/added/type:backlog;/`,
  };
  const DATE = /\b(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)[a-z]*\.?\s+(\d{1,2}),\s+((?:19|20)\d{2})(?!\d)/;
  const MON = { jan: 1, feb: 2, mar: 3, apr: 4, may: 5, jun: 6, jul: 7, aug: 8, sep: 9, oct: 10, nov: 11, dec: 12 };
  const pad = n => String(n).padStart(2, '0');
  const SKIP = ['lib', 'played', 'playing', 'backlog', 'wishlist'];
  const bigCover = s => {
    if (!s || !s.includes('igdb.com')) return null;
    return (s.startsWith('//') ? 'https:' + s : s).replace(/\/t_[a-z0-9_]+\//, '/t_cover_big_2x/');
  };
  const slugOf = el => ((el.getAttribute('href') || '').match(/\/games\/([^/?#]+)/) || [])[1];
  // The game's card: the largest box around the link that holds no other game.
  const cardOf = (a, slug) => {
    let card = a;
    for (let node = a.parentElement; node && node !== node.ownerDocument.body; node = node.parentElement) {
      const others = [...node.querySelectorAll('a[href*="/games/"]')].some(x => { const s = slugOf(x); return s && s !== slug && !SKIP.includes(s); });
      if (others) break;
      card = node;
    }
    return card;
  };
  // Your rating as 1-10 (half stars out of 5): from a data-rating attribute or the width of the filled stars.
  const ratingOf = card => {
    const tagged = card.matches('[data-rating]') ? card : card.querySelector('[data-rating]');
    if (tagged) {
      const v = tagged.getAttribute('data-rating') || '';
      const n = parseFloat(v);
      if (n > 0) return Math.round(v.includes('.') ? n * 2 : n);
    }
    const filled = card.querySelector('.stars-top, [class*="stars-top"], [class*="star-ratings"] [style*="width"]');
    const pct = filled && parseFloat(((filled.getAttribute('style') || '').match(/width:\s*([\d.]+)%/) || [])[1]);
    return pct > 0 ? Math.max(1, Math.min(10, Math.round(pct / 10))) : null;
  };
  let sampleCard = '';
  const out = { username: user, exported_at: new Date().toISOString() };
  for (const [name, base] of Object.entries(lists)) {
    const seen = new Set();
    const games = [];
    for (let page = 1; page <= 40; page++) {
      const res = await fetch(page === 1 ? base : `${base}?page=${page}`, { credentials: 'include' });
      const doc = new DOMParser().parseFromString(await res.text(), 'text/html');
      let added = 0;
      for (const a of doc.querySelectorAll('a[href*="/games/"]')) {
        const slug = ((a.getAttribute('href') || '').match(/\/games\/([^/?#]+)/) || [])[1];
        if (!slug || seen.has(slug) || SKIP.includes(slug)) continue;
        // The cover is usually inside the link; otherwise take the card's only image.
        let img = a.querySelector('img');
        for (let i = 0, node = a; !img && i < 3 && node.parentElement; i++) {
          node = node.parentElement;
          const imgs = node.querySelectorAll('img');
          if (imgs.length === 1) img = imgs[0];
        }
        if (!img) continue;
        seen.add(slug);
        added++;
        let year = null, date = null;
        for (let i = 0, node = a; i < 4 && node.parentElement; i++) {
          node = node.parentElement;
          const d = (node.textContent || '').match(DATE);
          if (d) { year = +d[3]; date = `${d[3]}-${pad(MON[d[1].slice(0, 3).toLowerCase()])}-${pad(+d[2])}`; break; }
        }
        games.push({
          slug,
          title: (img.getAttribute('alt') || a.getAttribute('title') || a.textContent || slug).trim(),
          cover_url: bigCover(img.getAttribute('src') || img.getAttribute('data-src') || ''),
          year,
          date,
          rating: ratingOf(cardOf(a, slug)),
        });
        if (!sampleCard) sampleCard = cardOf(a, slug).outerHTML.slice(0, 3000);
      }
      console.log(`${name}, page ${page}: ${added} games`);
      if (!added) break;
      await new Promise(r => setTimeout(r, 400));
    }
    out[name] = games;
  }
  const blob = new Blob([JSON.stringify(out, null, 1)], { type: 'application/json' });
  const link = Object.assign(document.createElement('a'), { href: URL.createObjectURL(blob), download: 'backloggd-export.json' });
  document.body.appendChild(link);
  link.click();
  link.remove();
  const rated = [...out.played, ...out.playing].filter(g => g.rating).length;
  console.log(`Saved backloggd-export.json: ${out.played.length} played, ${out.playing.length} playing, ${out.backlog.length} in backlog, ${rated} rated.`);
  if (!rated) console.log('No ratings were found. If you have rated games, send this card\'s HTML to fix the script:\n\n' + sampleCard);
})();
