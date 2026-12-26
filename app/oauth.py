import asyncio
import secrets
from urllib.parse import parse_qs, urlsplit

from app.errors import ArchiveError
from app.spotify import Spotify


async def authorize(spotify: Spotify, bind: str) -> None:
    redirect = urlsplit(spotify.settings.spotify_redirect_uri)
    if redirect.scheme != "http" or redirect.hostname != "127.0.0.1" or not redirect.port:
        raise ArchiveError("برای ورود محلی از نشانی بازگشت HTTP با 127.0.0.1 و شماره پورت استفاده کنید.")
    url, state, verifier = spotify.authorization()
    result = asyncio.get_running_loop().create_future()

    async def callback(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        status = "400 Bad Request"
        message = b"Invalid callback."
        try:
            request = (await asyncio.wait_for(reader.readline(), timeout=5)).decode().split()
            if len(request) == 3 and request[0] == "GET":
                target = urlsplit(request[1])
                query = parse_qs(target.query)
                received = query.get("state", [""])[0]
                if (
                    target.path == redirect.path
                    and secrets.compare_digest(received.encode(), state.encode())
                    and not result.done()
                ):
                    result.set_result(query.get("code", [""])[0])
                    status = "200 OK"
                    message = b"Callback received. Check the terminal for the result."
            writer.write(
                f"HTTP/1.1 {status}\r\nCache-Control: no-store\r\n"
                f"Content-Type: text/plain\r\nContent-Length: {len(message)}\r\n"
                "Connection: close\r\n\r\n".encode()
                + message
            )
            await writer.drain()
        except (ValueError, TimeoutError, OSError):
            pass
        finally:
            writer.close()
            await writer.wait_closed()

    server = await asyncio.start_server(callback, bind, redirect.port, limit=8192)
    async with server:
        print(f"Open this URL in your browser:\n{url}", flush=True)
        try:
            code = await asyncio.wait_for(result, timeout=300)
        except TimeoutError:
            raise ArchiveError("مهلت تأیید حساب اسپاتیفای پایان یافت.") from None
    if not code:
        raise ArchiveError("ورود به اسپاتیفای تأیید نشد.")
    await spotify.exchange(code, verifier)
