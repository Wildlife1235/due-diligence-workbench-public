/**
 * Data Storytelling Hero Spotlight Engine (GPU Idle-Aware)
 * Runs ONLY on the top 4K Hero banner (#hero), sleeping automatically when scrolled past.
 */

const SPOTLIGHT_R = 260;
const heroEl = document.getElementById('hero');
const revealEl = document.getElementById('heroRevealImg');
const fixedNav = document.getElementById('fixedNav');
const folioCard = document.getElementById('report3dCard');

const mouse = { x: window.innerWidth * 0.52, y: window.innerHeight * 0.54 };
const smooth = { x: window.innerWidth * 0.52, y: window.innerHeight * 0.54 };
let rafId = 0;

function buildSpotlightMask(x, y, radius) {
  return `radial-gradient(${radius}px circle at ${x.toFixed(1)}px ${y.toFixed(1)}px, rgba(255,255,255,1) 0%, rgba(255,255,255,1) 40%, rgba(255,255,255,0.75) 60%, rgba(255,255,255,0.4) 75%, rgba(255,255,255,0.12) 88%, rgba(255,255,255,0) 100%)`;
}

function scheduleTick() {
  if (!rafId && !document.hidden) {
    rafId = requestAnimationFrame(tickSpotlights);
  }
}

window.setDocSpotlightScan = () => {};
window.wakeSpotlights = scheduleTick;

function tickSpotlights() {
  rafId = 0;
  if (document.hidden) return;

  if (revealEl && heroEl) {
    const rect = heroEl.getBoundingClientRect();
    if (rect.bottom > -40 && rect.top < window.innerHeight + 40) {
      const dx = mouse.x - smooth.x;
      const dy = mouse.y - smooth.y;
      smooth.x += dx * 0.12;
      smooth.y += dy * 0.12;
      const mask = buildSpotlightMask(smooth.x - rect.left, smooth.y - rect.top, SPOTLIGHT_R);
      revealEl.style.webkitMaskImage = mask;
      revealEl.style.maskImage = mask;
      if (Math.abs(dx) > 0.15 || Math.abs(dy) > 0.15) {
        scheduleTick();
      }
    }
  }
}

window.addEventListener(
  'mousemove',
  (e) => {
    mouse.x = e.clientX;
    mouse.y = e.clientY;
    scheduleTick();
  },
  { passive: true },
);

window.addEventListener(
  'touchmove',
  (e) => {
    if (e.touches && e.touches[0]) {
      mouse.x = e.touches[0].clientX;
      mouse.y = e.touches[0].clientY;
      scheduleTick();
    }
  },
  { passive: true },
);

function syncNavScroll() {
  if (!fixedNav || !heroEl) return;
  const threshold = Math.max(120, heroEl.offsetHeight - 180);
  fixedNav.classList.toggle('scrolled', window.scrollY > threshold);
  scheduleTick();
}
window.addEventListener('scroll', syncNavScroll, { passive: true });
document.addEventListener('visibilitychange', () => {
  if (!document.hidden) scheduleTick();
});

if (folioCard) {
  folioCard.addEventListener(
    'pointermove',
    (e) => {
      const r = folioCard.getBoundingClientRect();
      const nx = (e.clientX - r.left) / r.width - 0.5;
      const ny = (e.clientY - r.top) / r.height - 0.5;
      folioCard.style.transform = `rotateY(${(nx * 9).toFixed(2)}deg) rotateX(${(-ny * 9).toFixed(2)}deg)`;
    },
    { passive: true },
  );
  folioCard.addEventListener('pointerleave', () => {
    folioCard.style.transform = 'rotateY(0deg) rotateX(0deg)';
  });
}

syncNavScroll();
scheduleTick();
