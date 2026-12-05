"""Per-site accounts for the shadow cockpit. Serve through HTTPS on a dedicated origin."""

from __future__ import annotations

import argparse
import hashlib
import os
import secrets
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Literal
from uuid import UUID, uuid4

from fastapi import HTTPException, Request, Response
from fastapi.security import HTTPBasic
from pydantic import BaseModel, ConfigDict, Field

from services.api.decision_journal import Person
from services.site_storage import SiteStorage

Role = Literal["reader", "operator", "integration"]
LABELS = {"reader": "Lecture seule", "operator": "Opérateur", "integration": "Intégration"}
basic = HTTPBasic(auto_error=False)


class Account(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    subject: UUID
    hospital: str
    login: str = Field(pattern=r"^[a-zA-Z0-9_.-]{1,64}$")
    name: str = Field(min_length=1, max_length=80)
    role: Role
    digest: str = Field(pattern=r"^[0-9a-f]{64}$")

    def person(self) -> Person:
        return Person(
            id=f"site:{self.hospital}:{self.subject}", name=self.name, role=LABELS[self.role]
        )


def fingerprint(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def permitted(role: Role, method: str, route: str) -> bool:
    if method == "GET":
        if route in {"/health", "/login"}:
            return True
        if role == "integration":
            return route == "/hybrid/latent/scenarios/{forecast_id}/outcome"
        return route in {
            "/hybrid/live",
            "/hybrid/decisions",
            "/hybrid/dynamics/observations",
            "/hybrid/dynamics/observations/{episode_id}",
            "/hybrid/dynamics/monitor",
            "/hybrid/dynamics/monitor/{episode_id}",
            "/hybrid/latent/comparisons",
            "/hybrid/latent/comparisons/{forecast_id}",
            "/hybrid/latent/scenarios/{forecast_id}",
            "/hybrid/latent/scenarios/{forecast_id}/outcome",
        }
    if method != "POST":
        return False
    if role == "integration":
        return route in {
            "/hybrid/latent/outcome",
            "/hybrid/dynamics/observations/{episode_id}/receipts",
        }
    return role == "operator" and route in {
        "/hybrid/decisions",
        "/hybrid/plan",
        "/hybrid/shadow",
        "/hybrid/dynamics/shadow",
        "/hybrid/latent/forecast",
        "/hybrid/latent/scenarios",
        "/hybrid/latent/scenarios/replay",
    }


@dataclass(frozen=True)
class Accounts:
    site: SiteStorage

    def path(self, login: str) -> Path:
        return self.site.directory / "accounts" / (fingerprint(login) + ".json")

    def issue(self, login: str, name: str, role: Role, *, replace: bool = False) -> str:
        # Only generated high-entropy credentials are accepted by the provisioning tool.
        secret = secrets.token_urlsafe(32)
        path = self.path(login)
        subject = uuid4()
        if replace:
            old = Account.model_validate_json(path.read_bytes())
            if old.hospital != self.site.hospital or old.login != login:
                raise ValueError("Account does not belong to this site")
            subject = old.subject
        account = Account(
            subject=subject,
            hospital=self.site.hospital,
            login=login,
            name=name,
            role=role,
            digest=fingerprint(secret),
        )
        if account.login != login:
            raise ValueError("Invalid login")
        path.parent.mkdir(mode=0o700, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
            stream.write(account.model_dump_json().encode())
        temp = Path(stream.name)
        try:
            if replace:
                os.replace(temp, path)
            else:
                os.link(temp, path)
        finally:
            temp.unlink(missing_ok=True)
        return secret

    async def authorize(self, request: Request, response: Response) -> None:
        # Only top-level login navigation should prompt. Background polling has a short timeout.
        scheme = "Basic" if request.scope["route"].path == "/login" else "HospitalOS"
        denied = HTTPException(
            401,
            "Connexion requise",
            headers={
                "WWW-Authenticate": f'{scheme} realm="HospitalOS-{self.site.hospital}"',
                "Cache-Control": "no-store",
            },
        )
        credentials = await basic(request)
        if credentials is None:
            raise denied
        try:
            account = Account.model_validate_json(self.path(credentials.username).read_bytes())
        except FileNotFoundError:
            raise denied from None
        except (OSError, ValueError):
            raise HTTPException(503, "Registre des comptes indisponible") from None
        if (
            account.hospital != self.site.hospital
            or account.login != credentials.username
            or not secrets.compare_digest(account.digest, fingerprint(credentials.password))
        ):
            raise denied
        if not permitted(account.role, request.method, request.scope["route"].path):
            raise HTTPException(403, "Droit insuffisant pour cette opération")
        if request.method == "POST":
            media = request.headers.get("content-type", "").split(";")[0].strip().lower()
            if media != "application/json" or request.headers.get("sec-fetch-site") in (
                "cross-site",
                "same-site",
            ):
                raise HTTPException(403, "Envoi JSON de même origine requis")
        response.headers["Cache-Control"] = "private, no-store"
        request.state.person = account.person()
        request.state.can_decide = account.role == "operator"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=["create", "rotate", "revoke"])
    parser.add_argument("--root", required=True, type=Path)
    parser.add_argument("--site", required=True)
    parser.add_argument("--login", required=True)
    parser.add_argument("--name")
    parser.add_argument("--role", choices=list(LABELS))
    args = parser.parse_args()
    accounts = Accounts(SiteStorage.open(args.root, args.site))
    path = accounts.path(args.login)
    if args.operation == "revoke":
        path.unlink()
        return
    if args.operation == "rotate" and not path.exists():
        parser.error("Unknown account")
    if not args.name or not args.role:
        parser.error("--name and --role required")
    print(accounts.issue(args.login, args.name, args.role, replace=args.operation == "rotate"))


if __name__ == "__main__":
    main()
