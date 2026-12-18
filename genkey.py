"""Run once:  python genkey.py   -> paste the output into SESSION_KEY in your .env / host variables."""
from cryptography.fernet import Fernet

print(Fernet.generate_key().decode())
