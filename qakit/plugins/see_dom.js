// 读普通网页上看得见的字和能点的东西。返回 [{text, x, y, w, h, tap, name}]，坐标是页面里的像素
window.__qaSee = async () => {
  const out = [], ok = 'a,button,input,select,textarea,label,summary,[role=button],[onclick]';
  for (const e of document.body ? document.body.querySelectorAll('*') : []) {
    const own = Array.from(e.childNodes).filter((n) => n.nodeType === 3).map((n) => n.data).join('').trim();
    const text = (own || (e.matches('input,textarea') ? e.value || e.placeholder : '') || '').replace(/\s*\n\s*/g, '/');
    const tap = !!e.closest(ok);
    if (!text && !e.matches(ok)) continue;
    const r = e.getBoundingClientRect();
    if (!r.width || !r.height || r.right <= 0 || r.bottom <= 0 || r.left >= innerWidth || r.top >= innerHeight) continue;
    if (e.checkVisibility && !e.checkVisibility({ checkOpacity: true, checkVisibilityCSS: true })) continue;
    if (!text && e.querySelector('*')) continue;
    const x = r.left + r.width / 2, y = r.top + r.height / 2, top = tap ? document.elementFromPoint(x, y) : null;
    out.push({ text, x, y, w: r.width, h: r.height, tap, name: e.id || e.getAttribute('aria-label') || e.tagName.toLowerCase(),
      ...(top && !e.contains(top) && !top.contains(e) && top.closest(ok) !== e.closest(ok) ? { over: top.id || top.innerText?.trim().slice(0, 20) || top.tagName.toLowerCase() } : {}) });
  }
  return out;
};
