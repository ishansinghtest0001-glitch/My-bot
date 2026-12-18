"""Session strings give FULL access to a Telegram account, so they are encrypted at rest."""
from cryptography.fernet import Fernet, InvalidToken


class Crypt:
    def __init__(self, key: str):
        try:
            self._f = Fernet(key.encode())
        except Exception as exc:  # noqa: BLE001
            raise SystemExit(
                "SESSION_KEY is not a valid Fernet key. Generate one with:  python genkey.py"
            ) from exc

    def encrypt(self, text: str) -> str:
        return self._f.encrypt(text.encode()).decode()

    def decrypt(self, token: str) -> str:
        try:
            return self._f.decrypt(token.encode()).decode()
        except InvalidToken as exc:
            raise RuntimeError(
                "Cannot decrypt a stored session - SESSION_KEY changed since it was saved."
            ) from exc
