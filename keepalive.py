"""Optional tiny web server - some free hosts only keep a process alive if it listens on $PORT."""
from aiohttp import web


async def start_keepalive(port: int):
    async def ok(_request):
        return web.Response(text="ok")

    app = web.Application()
    app.router.add_get("/", ok)
    app.router.add_get("/health", ok)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", port).start()
    return runner
