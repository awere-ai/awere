// Measure the square in the mark's 72-unit grid, independent of pixel density.
// Record every paint so a single rest frame between two moving frames is visible.
button => {
  const canvas = button.querySelector('canvas');
  const ctx = canvas.getContext('2d');
  const transform = ctx.setTransform.bind(ctx);
  const wall = ctx.fill.bind(ctx);
  const fill = ctx.fillRect.bind(ctx);
  const frames = [];
  let unit, pad, kick, glow;
  ctx.setTransform = (...args) => {
    unit = args[0];
    pad = args[4];
    kick = glow = 0;
    transform(...args);
  };
  ctx.fill = (...args) => {
    kick = Math.max(kick, Math.abs(ctx.getTransform().e - pad) / unit);
    if (ctx.fillStyle instanceof CanvasGradient) glow = ctx.globalAlpha;
    wall(...args);
  };
  ctx.fillRect = (...args) => {
    const {a, b, e, f} = ctx.getTransform();
    frames.push({
      kick, glow,
      moving: canvas.hasAttribute('data-moving'),
      x: (e - pad) / unit,
      y: (f - pad) / unit,
      scale: Math.hypot(a, b) / unit,
      angle: Math.atan2(b, a)
    });
    fill(...args);
  };
  window.markFrames = frames;
}
