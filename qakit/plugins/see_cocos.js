// 读 Cocos Creator 3.x 网页包画面上看得见的字和能点的节点。画面是画出来的，网页里没有按钮，得去场景里找。
// 打包会裁掉没用到的类，cc.UITransform 这些名字可能取不到：组件按自己有什么来认，不按类名
window.__qaSee = async () => {
  const cc = window.cc ?? (window.System ? await window.System.import('cc').catch(() => null) : null);
  const scene = cc?.director?.getScene?.();
  if (!scene) return [];
  const canvas = cc.game.canvas, r = canvas.getBoundingClientRect(), v = cc.view.getViewportRect(), k = r.width / canvas.width;
  const sx = cc.view.getScaleX() * k, sy = cc.view.getScaleY() * k, out = [];
  const comp = (n, test) => (n.components ?? []).find((c) => c && c.enabled !== false && test(c));
  const box = (n) => {
    const t = comp(n, (c) => typeof c.getBoundingBoxToWorld === 'function');
    if (!t) return null;
    // 只要自己的大小：不带子节点（带上的话按钮中心会偏）
    const p = n.worldPosition, s = n.worldScale, w = t.contentSize.width * Math.abs(s.x), h = t.contentSize.height * Math.abs(s.y);
    const cx = p.x + (0.5 - t.anchorPoint.x) * w, cy = p.y + (0.5 - t.anchorPoint.y) * h;
    return { x: r.left + v.x * k + cx * sx, y: r.top + r.height - v.y * k - cy * sy, w: w * sx, h: h * sy };
  };
  const seen = (b) => b && b.w > 0 && b.h > 0 && b.x > 0 && b.y > 0 && b.x < innerWidth && b.y < innerHeight;
  const pads = []; // 会接住点击的节点，按画的先后：后画的在上面
  const walk = (n, alpha, hit) => {
    if (!n.active) return;
    const o = comp(n, (c) => typeof c.opacity === 'number');
    alpha *= (o ? o.opacity : 255) / 255;
    if (alpha < 0.05) return;
    const mine = !!comp(n, (c) => Array.isArray(c.clickEvents)) || ['touch-end', 'touch-start'].some((t) => n.hasEventListener?.(t));
    if (mine) hit = n;
    const l = comp(n, (c) => typeof c.string === 'string' && c.string && !(c.color && c.color.a < 13)), at = out.length, b = box(n);
    if (mine && b) pads.push({ n, b });
    if (l && seen(b)) out.push({ text: l.string.replace(/\s*\n\s*/g, '/'), ...b, tap: !!hit, name: n.name, hit });
    for (const c of n.children) walk(c, alpha, hit);
    if (mine && seen(b) && !out.slice(at).some((i) => i.text)) out.push({ text: '', ...b, tap: true, name: n.name, hit: n }); // 只有图、没有字的按钮
  };
  for (const c of scene.children) walk(c, 1, null);
  const under = (a, b) => { for (let p = a; p; p = p.parent) if (p === b) return true; return false; };
  const label = (n) => n.name + (n.parent ? `（在 ${n.parent.name} 里）` : '');
  for (const i of out) {
    const top = i.hit && pads.filter(({ b }) => Math.abs(i.x - b.x) < b.w / 2 && Math.abs(i.y - b.y) < b.h / 2).pop();
    if (top && !under(top.n, i.hit) && !under(i.hit, top.n)) i.over = label(top.n); // 上面盖着别的，点下去多半点到它
    delete i.hit;
  }
  return out;
};
