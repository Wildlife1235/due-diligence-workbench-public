"""Serve the offline workbench beside the authenticated API, with no Node runtime."""
from pathlib import Path

from fastapi import HTTPException
from fastapi.responses import FileResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles


def mount_web(app, directory: Path):
    root = directory.resolve(strict=True)
    modern = all((root / item).is_file() for item in
                 ('index.html', 'app.js', 'styles.css', 'js/api.js', 'js/template-renderer.js'))
    required = ('home.html', 'workbench.html', 'favicon.svg', 'assets', 'report-samples')
    if not modern and any(not (root / item).exists() for item in required):
        raise ValueError('incomplete_web_build')

    def html(name):
        return FileResponse(root / name, headers={
            'Cache-Control': 'no-store', 'X-Content-Type-Options': 'nosniff',
            # Enforce same-origin browser requests even if a remote fallback is added later.
            'Content-Security-Policy': "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; img-src 'self' data: blob:; font-src 'self' data:; media-src 'self'; connect-src 'self'; frame-src 'self' blob:; object-src 'none'; base-uri 'self'; frame-ancestors 'self'",
        })

    if modern:
        @app.get('/', include_in_schema=False)
        @app.get('/home.html', include_in_schema=False)
        @app.get('/workbench', include_in_schema=False)
        @app.get('/workbench/', include_in_schema=False)
        @app.get('/workbench.html', include_in_schema=False)
        async def modern_index():
            return html('index.html')

        app.mount('/js', StaticFiles(directory=root / 'js', follow_symlink=False), name='web-js')

        @app.get('/{asset}', include_in_schema=False)
        async def modern_asset(asset: str):
            allowed = {'app.js', 'effects.js', 'styles.css', 'bg-1-4k.jpg', 'bg-2-4k.jpg',
                       'icon-apple-shield.png', 'favicon-32.png', 'favicon-64.png',
                       'favicon.ico', 'apple-touch-icon.png'}
            path = root / asset
            if asset not in allowed or path.is_symlink() or not path.is_file():
                raise HTTPException(404)
            cache = 'no-store' if path.suffix in {'.js', '.css'} else 'public, max-age=3600'
            return FileResponse(path, headers={'Cache-Control': cache, 'X-Content-Type-Options': 'nosniff'})

        return

    @app.get('/', include_in_schema=False)
    async def index():
        return RedirectResponse('/home.html', status_code=307)

    @app.get('/home.html', include_in_schema=False)
    async def home():
        return html('home.html')

    @app.get('/hero.html', include_in_schema=False)
    async def old_home():
        return RedirectResponse('/home.html', status_code=308)

    @app.get('/workbench', include_in_schema=False)
    @app.get('/workbench.html', include_in_schema=False)
    async def workbench():
        return html('workbench.html')

    # Explicit public assets only. Never mount the code/config/data parent directory.
    for name in ('assets', 'report-samples'):
        app.mount('/' + name, StaticFiles(directory=root / name), name='web-' + name)

    @app.get('/{asset}', include_in_schema=False)
    async def image_or_video(asset: str):
        if asset not in {'favicon.svg', 'cosmos.png', 'due-diligence-hero.mp4'} or not (root / asset).is_file():
            raise HTTPException(404)
        return FileResponse(root / asset)
