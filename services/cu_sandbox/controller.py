"""Bounded screenshot-to-click controller for the synthetic desk."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import urllib.request
from dataclasses import dataclass
from typing import Any, Protocol
from urllib.parse import urlsplit

from services.cu_sandbox.ledger import Ledger, Refused
from services.cu_sandbox.replay import image_ok
from services.cu_sandbox.workflows import MODEL, expected_target


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        raise Refused("Redirection du service de vision refusée.")


@dataclass(frozen=True)
class Snapshot:
    png: bytes
    controls: tuple[str, ...]
    points: tuple[tuple[str, float, float], ...] = ()
    synthetic_surface: bool = False
    action: str | None = None

    @property
    def sha256(self) -> str:
        return hashlib.sha256(self.png).hexdigest()


@dataclass(frozen=True)
class Decision:
    target: str
    screen_sha256: str
    confidence: float


class Planner(Protocol):
    def choose(self, snapshot: Snapshot, intent: dict[str, str], expected: str) -> Decision: ...


class Screen(Protocol):
    def open(self, episode: str, token: str) -> None: ...
    def snapshot(self) -> Snapshot: ...
    def click(self, target: str) -> None: ...
    def receipt(self) -> dict[str, Any] | None: ...
    def reference(self) -> None: ...  # Raises unless the H4 order is still current.
    def close(self) -> None: ...


class Qwen27B:
    """OpenAI-compatible vision endpoint. It never receives a lease or archive identifiers."""

    def __init__(self, base_url: str, api_key: str, timeout: float = 45.0):
        origin = urlsplit(base_url)
        if (
            not origin.hostname
            or origin.username is not None
            or origin.password is not None
            or origin.query
            or origin.fragment
            or not (
                origin.scheme == "https"
                or (
                    origin.scheme == "http" and origin.hostname in {"127.0.0.1", "localhost", "::1"}
                )
            )
        ):
            raise ValueError(
                "Le service de vision doit utiliser HTTPS ou une boucle locale isolée."
            )
        self.url = base_url.rstrip("/") + "/v1/chat/completions"
        self.api_key = api_key
        self.timeout = timeout
        self.transport = urllib.request.build_opener(NoRedirect())

    def choose(self, snapshot: Snapshot, intent: dict[str, str], expected: str) -> Decision:
        if not (
            snapshot.synthetic_surface
            and snapshot.action == intent.get("action")
            and expected in snapshot.controls
            and image_ok(snapshot.png)
        ):
            raise Refused("Aucune image envoyée : surface synthétique non attestée.")
        fields = ("action", "unit", "from_unit", "target")
        safe_intent = {k: intent[k] for k in fields if k in intent}
        prompt = (
            "Tu contrôles uniquement un poste hospitalier fictif. Réponds par un objet JSON strict "
            "avec target, screen_sha256 et confidence. N’invente aucun contrôle. "
            f"Action approuvée: {json.dumps(safe_intent, sort_keys=True)}. "
            f"Étape attendue: {expected}. Contrôles visibles: {list(snapshot.controls)}. "
            f"Empreinte écran: {snapshot.sha256}."
        )
        body = {
            "model": MODEL,
            "temperature": 0,
            "max_tokens": 120,
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": prompt},
                        {
                            "type": "image_url",
                            "image_url": {
                                "url": "data:image/png;base64,"
                                + base64.b64encode(snapshot.png).decode()
                            },
                        },
                    ],
                }
            ],
        }
        request = urllib.request.Request(
            self.url,
            data=json.dumps(body).encode(),
            headers={
                "Authorization": "Bearer " + self.api_key,
                "Content-Type": "application/json",
            },
        )
        with self.transport.open(request, timeout=self.timeout) as response:
            data = response.read(65537)
        if len(data) > 65536:
            raise Refused("Réponse du service de vision trop volumineuse.")
        result = json.loads(data)
        content = result["choices"][0]["message"]["content"]
        if isinstance(content, list):
            content = "".join(part.get("text", "") for part in content if isinstance(part, dict))
        return self.parse(content)

    @staticmethod
    def parse(content: str) -> Decision:
        raw = json.loads(content)
        if not isinstance(raw, dict) or set(raw) != {"target", "screen_sha256", "confidence"}:
            raise Refused("Décision visuelle invalide.")
        target, sha, confidence = raw["target"], raw["screen_sha256"], raw["confidence"]
        if not (
            isinstance(target, str)
            and isinstance(sha, str)
            and re.fullmatch(r"[a-f0-9]{64}", sha)
            and type(confidence) in (float, int)
            and 0 <= confidence <= 1
        ):
            raise Refused("Décision visuelle invalide.")
        return Decision(target, sha, float(confidence))


def execute(ledger: Ledger, episode: str, planner: Planner, screen: Screen) -> bool:
    token = ledger.claim(episode)
    if token is None:
        return False
    stage = "open"
    try:
        intent, written = ledger.assignment(episode, token)
        if not isinstance(intent, dict) or not str(intent.get("site", "")).startswith("cu-demo-"):
            raise Refused("Le worker est limité au poste fictif.")
        screen.open(episode, token)
        # A known order needs readback only, even after an interrupted first run.
        targets = () if written else (expected_target(intent), "submit")
        confirmed = written
        for expected in targets:
            stage = "inspect"
            snapshot = screen.snapshot()
            if snapshot.synthetic_surface and snapshot.action != intent["action"]:
                raise Refused("Écran différent du parcours approuvé.")
            source = ledger.record_step(
                episode,
                token,
                "inspect",
                target=expected,
                png=snapshot.png if snapshot.synthetic_surface else None,
            )
            decision = planner.choose(snapshot, intent, expected)
            if (
                decision.screen_sha256 != snapshot.sha256
                or decision.target not in snapshot.controls
                or decision.target != expected
                or not 0.80 <= decision.confidence <= 1
            ):
                raise Refused("L’écran ou le contrôle proposé par Qwen requiert une revue.")
            if not confirmed:
                # The worker has no H4 store: it asks the service before its first click.
                stage = "reference"
                screen.reference()
                confirmed = True
            if expected == "submit":
                ledger.submitting(episode, token)
                stage = "submit"
            screen.click(decision.target)
            point = next(((x, y) for name, x, y in snapshot.points if name == expected), None)
            ledger.record_step(
                episode,
                token,
                "click",
                target=expected,
                point=point,
                image_ref=source,
            )
        stage = "readback"
        seen = screen.receipt()
        if seen is None:
            raise Refused("Aucun reçu relu sur le poste fictif.")
        final = screen.snapshot()
        if final.synthetic_surface and final.action != intent["action"]:
            raise Refused("Écran de relecture différent du parcours approuvé.")
        ledger.record_step(
            episode,
            token,
            "receipt",
            png=final.png if final.synthetic_surface else None,
        )
        ledger.verify(episode, token, seen)
        return True
    except Exception:
        # Do not log model output, URLs, credentials or desk content in a failure.
        details = {
            "open": "Poste inaccessible ; vérifier sa disponibilité.",
            "inspect": "Écran ou décision non validés ; vérifier le poste et le service Qwen.",
            "reference": "Bulletin H4 remplacé ou indisponible : aucun clic.",
            "submit": "Envoi sans confirmation ; ne pas le répéter.",
            "readback": "Relecture non concordante ou indisponible ; vérifier le registre.",
        }
        ledger.hold(episode, token, details[stage], stage)
        raise
    finally:
        screen.close()


def planner_from_env() -> Qwen27B:
    endpoint = os.environ.get("QWEN_BASE_URL")
    key = os.environ.get("QWEN_API_KEY")
    if not endpoint or not key:
        raise RuntimeError("QWEN_BASE_URL and QWEN_API_KEY are required")
    return Qwen27B(endpoint, key)
