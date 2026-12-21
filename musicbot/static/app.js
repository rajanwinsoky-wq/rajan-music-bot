// Falling sakura and hearts, live status refresh, and form feedback.
const petals = document.getElementById('petals');
if (!matchMedia('(prefers-reduced-motion: reduce)').matches) {
  for (let i = 0; i < 26; i++) {
    const p = document.createElement('i');
    const heart = i % 5 === 0;
    p.className = heart ? 'heart' : 'petal';
    if (heart) p.textContent = '♥';
    p.style.cssText = `left:${Math.random() * 100}%;--size:${8 + Math.random() * 10}px;` +
      `--drift:${-80 + Math.random() * 160}px;animation-duration:${9 + Math.random() * 12}s;` +
      `animation-delay:${-Math.random() * 20}s`;
    petals.appendChild(p);
  }
}

// Refresh the live parts every 5s, unless the owner is using a control inside them.
const last = new Map();
setInterval(async () => {
  for (const box of document.querySelectorAll('[data-src]')) {
    if (document.hidden || box.contains(document.activeElement)) continue;
    const r = await fetch(box.dataset.src).catch(() => null);
    if (!r || !r.ok) continue;
    const html = await r.text();
    if (last.get(box) !== html) { last.set(box, html); box.innerHTML = html; }
  }
}, 5000);

document.addEventListener('input', e => {
  if (e.target.type === 'range') e.target.closest('label').querySelector('output').textContent = e.target.value;
});
document.addEventListener('change', e => {
  if (e.target.matches('[data-submit]')) e.target.form.requestSubmit();
});
document.addEventListener('submit', e => {
  const f = e.target;
  if (f.dataset.confirm && !confirm(f.dataset.confirm)) return e.preventDefault();
  if (f.dataset.busy && e.submitter) setTimeout(() => {
    e.submitter.disabled = true;
    e.submitter.textContent = f.dataset.busy;
  });
});
