"""Deployment-only administrator account bootstrap script.

Reads credentials strictly from environment variables and never logs secrets.
Usage:
    ADMIN_EMAIL=admin@example.com ADMIN_PASSWORD=<strong-password> ADMIN_NAME="Ops Admin" \
        python -m scripts.bootstrap_admin
"""
import asyncio
import os
import sys

from sqlalchemy import select

from app.db import close_engine, get_session_factory, init_engine
from app.models import User
from app.security import hash_password


async def main() -> None:
    email = (os.getenv("ADMIN_EMAIL") or "").strip().lower()
    password = os.getenv("ADMIN_PASSWORD") or ""
    name = (os.getenv("ADMIN_NAME") or "Platform Admin").strip()

    if not email or "@" not in email:
        print("ERROR: ADMIN_EMAIL must be set to a valid email address.", file=sys.stderr)
        sys.exit(1)
    if len(password) < 12:
        print("ERROR: ADMIN_PASSWORD must be at least 12 characters long.", file=sys.stderr)
        sys.exit(1)

    init_engine()
    try:
        sf = get_session_factory()
        async with sf() as db:
            existing = await db.execute(select(User).where(User.email == email))
            user = existing.scalar_one_or_none()
            if user is not None:
                print(f"Admin account already exists for {email} (id={user.id}, role={user.role}).")
                return

            user = User(
                email=email,
                name=name,
                role="admin",
                password_hash=hash_password(password),
                is_active=True,
            )
            db.add(user)
            await db.commit()
            print(f"Created admin account for {email} (id={user.id}).")
    finally:
        await close_engine()


if __name__ == "__main__":
    asyncio.run(main())
