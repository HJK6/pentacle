// Run in an isolated browser world, inside the sandboxed prepared document.
// Only horizontal structural rails are compared; text and controls vary by engine.
(async (selector) => {
  const deadline = Date.now() + 15000;
  let target;
  while (!(target = document.querySelector(selector)) || !target.getClientRects().length) {
    if (Date.now() > deadline) throw new Error('ready selector not visible: ' + selector);
    await new Promise(resolve => setTimeout(resolve, 50));
  }
  await document.fonts.ready;
  await Promise.all([...document.images].map(image => image.getAttribute('src') ? image.decode() : null));
  await new Promise(resolve => {
    const timer = setTimeout(resolve, 50);
    requestAnimationFrame(() => requestAnimationFrame(() => { clearTimeout(timer); resolve(); }));
  });
  const body = document.body.getBoundingClientRect();
  const result = [['0', body.left, body.right]];
  const visit = (element, path) => {
    const rect = element.getBoundingClientRect(), style = getComputedStyle(element);
    const baseline = element === target || element.matches('main,[role=main]');
    if (element !== document.body && (baseline || rect.width >= 120) &&
        rect.width > 0 && rect.height > 0 &&
        style.visibility === 'visible' && style.display !== 'none' &&
        // Chrome reports a clamped vertical box as flow-root. WebKit keeps -webkit-box.
        (/^(block|flex|grid|flow-root|table)$/.test(style.display) ||
          (style.display === '-webkit-box' && style.webkitBoxOrient === 'vertical' && Number(style.webkitLineClamp) > 0)) &&
        !/^(BUTTON|INPUT|SELECT|TEXTAREA|IMG|SVG|CANVAS|VIDEO)$/.test(element.tagName)) {
      result.push([path, rect.left, rect.right]);
    }
    for (let i = 0; i < element.children.length; i++) visit(element.children[i], path + '.' + i);
  };
  visit(document.body, '0');
  return result;
})
