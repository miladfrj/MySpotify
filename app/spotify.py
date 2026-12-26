import asyncio
import base64
import hashlib
import json
import secrets
import time
from urllib.parse import urlencode, urlsplit

import httpx
from cryptography.fernet import Fernet

from app.config import Settings
from app.database import Database
from app.errors import ArchiveError, SpotifyError

ACCOUNTS = "https://accounts.spotify.com"
API = "https://api.spotify.com/v1"
SCOPES = "playlist-read-private playlist-read-collaborative"


class Spotify:
    def __init__(self, settings: Settings, db: Database, client: httpx.AsyncClient):
        self.settings = settings
        self.db = db
        self.client = client
        self.lock = asyncio.Lock()

    def cipher(self) -> Fernet:
        key = self.settings.spotify_token_key
        if key is None:
            raise ArchiveError("کلید رمزنگاری حساب اسپاتیفای تنظیم نشده است.")
        try:
            return Fernet(key.get_secret_value().encode())
        except ValueError:
            raise ArchiveError("کلید رمزنگاری حساب اسپاتیفای معتبر نیست.") from None

    async def request(self, method: str, url: str, **kwargs) -> dict:
        for attempt in range(5):
            try:
                response = await self.client.request(method, url, **kwargs)
            except httpx.RequestError:
                if attempt == 4:
                    raise ArchiveError("ارتباط با اسپاتیفای برقرار نشد.") from None
                await asyncio.sleep(2**attempt)
                continue
            if (response.status_code == 429 or response.status_code >= 500) and attempt < 4:
                retry_after = response.headers.get("Retry-After", "")
                delay = int(retry_after) if retry_after.isdecimal() else 2**attempt
                if delay <= 300:
                    await asyncio.sleep(delay)
                    continue
            if response.is_error or response.is_redirect:
                try:
                    body = response.json()
                    detail = body.get("error_description") or body.get("error", "")
                    if isinstance(detail, dict):
                        detail = detail.get("message", "")
                    detail = str(detail)[:400]
                except (ValueError, AttributeError):
                    detail = response.reason_phrase
                if method == "POST" and response.status_code != 400:
                    detail = response.reason_phrase
                raise SpotifyError(response.status_code, urlsplit(url).path, detail)
            return response.json()
        raise AssertionError("unreachable")

    def authorization(self) -> tuple[str, str, str]:
        self.cipher()
        if not self.settings.spotify_client_id:
            raise ArchiveError("شناسه برنامه اسپاتیفای تنظیم نشده است.")
        verifier = secrets.token_urlsafe(64)
        state = secrets.token_urlsafe(32)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
        query = urlencode(
            {
                "client_id": self.settings.spotify_client_id,
                "redirect_uri": self.settings.spotify_redirect_uri,
                "response_type": "code",
                "scope": SCOPES,
                "state": state,
                "code_challenge_method": "S256",
                "code_challenge": challenge.rstrip(b"=").decode(),
            }
        )
        return f"{ACCOUNTS}/authorize?{query}", state, verifier

    async def exchange(self, code: str, verifier: str) -> None:
        await self.token_request(
            {
                "grant_type": "authorization_code",
                "code": code,
                "code_verifier": verifier,
                "redirect_uri": self.settings.spotify_redirect_uri,
            }
        )

    async def token_request(self, data: dict, previous: str | None = None) -> str:
        cipher = self.cipher()
        token = await self.request(
            "POST",
            f"{ACCOUNTS}/api/token",
            data={**data, "client_id": self.settings.spotify_client_id},
        )
        stored = {
            "access_token": token["access_token"],
            "refresh_token": token.get("refresh_token") or previous,
            "expires_at": time.time() + int(token["expires_in"]),
        }
        await self.db.put("spotify_token", cipher.encrypt(json.dumps(stored).encode()).decode())
        return stored["access_token"]

    async def token(self, rejected: str | None = None) -> str:
        async with self.lock:
            encrypted = await self.db.get("spotify_token")
            if not encrypted:
                raise ArchiveError("حساب اسپاتیفای متصل نیست. از فرمان auth یا ورود فایل استفاده کنید.")
            from cryptography.fernet import InvalidToken

            try:
                token = json.loads(self.cipher().decrypt(encrypted.encode()))
            except InvalidToken:
                raise ArchiveError("رمزگشایی حساب ممکن نیست. کلید را بررسی کنید.") from None
            if token["expires_at"] > time.time() + 60 and token["access_token"] != rejected:
                return token["access_token"]
            refresh = token["refresh_token"]
            if not refresh:
                raise ArchiveError("اتصال اسپاتیفای نیاز به تأیید دوباره دارد.")
            return await self.token_request(
                {"grant_type": "refresh_token", "refresh_token": refresh}, refresh
            )

    async def get(self, url: str) -> dict:
        parsed = urlsplit(url)
        if parsed.scheme != "https" or parsed.netloc != "api.spotify.com":
            raise ArchiveError("نشانی صفحه بعد اسپاتیفای معتبر نیست.")
        token = await self.token()
        try:
            return await self.request("GET", url, headers={"Authorization": f"Bearer {token}"})
        except SpotifyError as error:
            if error.status != 401:
                raise
        token = await self.token(rejected=token)
        return await self.request("GET", url, headers={"Authorization": f"Bearer {token}"})

    async def pages(self, url: str):
        visited = set()
        while url:
            if url in visited:
                raise ArchiveError("صفحه‌بندی اسپاتیفای تکرار شد.")
            visited.add(url)
            page = await self.get(url)
            for item in page["items"]:
                yield item
            url = page.get("next")

    async def playlists(self) -> list[dict]:
        return [item async for item in self.pages(f"{API}/me/playlists?limit=50") if item]

    async def account_id(self) -> str:
        profile = await self.get(f"{API}/me")
        if not profile.get("id"):
            raise ArchiveError("شناسه حساب اسپاتیفای پیدا نشد.")
        return profile["id"]

    async def items(self, playlist: str) -> list[dict]:
        try:
            return [item async for item in self.pages(f"{API}/playlists/{playlist}/items?limit=50")]
        except SpotifyError as error:
            if error.status not in (404, 405):
                raise
        return [item async for item in self.pages(f"{API}/playlists/{playlist}/tracks?limit=50")]
