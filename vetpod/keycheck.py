"""Contrôle de la clé ANTHROPIC_API_KEY et alerte par issue GitHub.

Usage (dans GitHub Actions) :
  python -m vetpod.keycheck

1. Appel léger et gratuit à l'API (liste des modèles, aucun jeton consommé).
   Une réponse 401/403 signifie que la clé est expirée, révoquée ou invalide.
2. Facultatif : si le secret ANTHROPIC_ADMIN_KEY est présent, lit la date
   d'expiration de la clé (champ `expires_at` de l'Admin API) et prévient
   quand il reste moins de KEY_WARN_DAYS jours (14 par défaut).
3. En cas de problème : ouvre une issue GitHub assignée à ALERT_ASSIGNEE, ou
   commente l'issue d'alerte déjà ouverte. Quand la clé fonctionne de nouveau,
   l'issue est fermée automatiquement.

Code de sortie : 1 si la clé est refusée ou absente (pour que le workflow
échoue), 0 sinon. Une panne réseau ou une erreur 5xx ne déclenche pas d'alerte.
"""
from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.request
from datetime import datetime, timezone

API = "https://api.anthropic.com"
MARKER = "<!-- vetpod:api-key-alert -->"
TITLE = "⚠️ Clé API Anthropic à renouveler"


# ---------- HTTP ----------
def _request(url: str, headers: dict, method: str = "GET", data: dict | None = None):
    body = json.dumps(data).encode() if data is not None else None
    req = urllib.request.Request(url, data=body, method=method, headers=headers)
    if body is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            raw = r.read()
            return r.status, (json.loads(raw) if raw else None)
    except urllib.error.HTTPError as e:
        try:
            payload = json.loads(e.read() or b"null")
        except ValueError:
            payload = None
        return e.code, payload


# ---------- Anthropic ----------
def check_key(key: str) -> tuple[str, str]:
    """Retourne (état, détail) avec état parmi ok / refused / unknown."""
    if not key:
        return "refused", "Le secret ANTHROPIC_API_KEY est absent ou vide."
    try:
        status, payload = _request(f"{API}/v1/models?limit=1",
                                   {"x-api-key": key, "anthropic-version": "2023-06-01"})
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        return "unknown", f"API injoignable ({e})."
    if status == 200:
        return "ok", "Clé acceptée."
    msg = ""
    if isinstance(payload, dict):
        msg = (payload.get("error") or {}).get("message", "")
    if status in (401, 403):
        return "refused", f"L'API a refusé la clé (HTTP {status}{' : ' + msg if msg else ''})."
    return "unknown", f"Réponse inattendue de l'API (HTTP {status}{' : ' + msg if msg else ''})."


def _hint_matches(hint: str, key: str) -> bool:
    """`partial_key_hint` ressemble à « sk-ant-api03-R2D...igAA »."""
    if not hint or "..." not in hint:
        return False
    head, tail = hint.split("...", 1)
    return key.startswith(head) and key.endswith(tail)


def find_expiry(admin_key: str, key: str) -> tuple[str | None, str]:
    """Cherche la date d'expiration de `key` via l'Admin API.

    Retourne (expires_at ou None, note). Ne lève pas d'exception.
    """
    url = f"{API}/v1/organizations/api_keys?limit=100"
    seen = 0
    try:
        for _ in range(20):  # au plus 2 000 clés
            status, payload = None, None
            # L'Admin API accepte x-api-key ; la doc récente montre aussi Bearer.
            for hdrs in ({"x-api-key": admin_key}, {"Authorization": f"Bearer {admin_key}"}):
                hdrs["anthropic-version"] = "2023-06-01"
                status, payload = _request(url, hdrs)
                if status not in (401, 403):
                    break
            if status != 200 or not isinstance(payload, dict):
                return None, f"Admin API inaccessible (HTTP {status}) : date d'expiration non lue."
            for k in payload.get("data", []):
                seen += 1
                if _hint_matches(k.get("partial_key_hint") or "", key):
                    return k.get("expires_at"), f"Clé « {k.get('name', '?')} » trouvée."
            if not payload.get("has_more"):
                break
            url = f"{API}/v1/organizations/api_keys?limit=100&after_id={payload.get('last_id')}"
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        return None, f"Admin API injoignable ({e})."
    return None, f"Clé introuvable parmi les {seen} clés de l'organisation."


def days_left(expires_at: str, now: datetime | None = None) -> float:
    exp = datetime.fromisoformat(expires_at.replace("Z", "+00:00"))
    now = now or datetime.now(timezone.utc)
    return (exp - now).total_seconds() / 86400


# ---------- GitHub ----------
class GitHub:
    def __init__(self, repo: str, token: str):
        self.base = f"https://api.github.com/repos/{repo}"
        self.h = {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
                  "X-GitHub-Api-Version": "2022-11-28"}

    def open_alert(self) -> dict | None:
        status, issues = _request(f"{self.base}/issues?state=open&per_page=100", self.h)
        if status != 200:
            print(f"::warning::Lecture des issues impossible (HTTP {status}).")
            return None
        for i in issues or []:
            if "pull_request" not in i and MARKER in (i.get("body") or ""):
                return i
        return None

    def alert(self, text: str, assignee: str) -> None:
        existing = self.open_alert()
        if existing:
            n = existing["number"]
            status, _ = _request(f"{self.base}/issues/{n}/comments", self.h, "POST",
                                 {"body": f"Toujours en échec :\n\n{text}"})
            print(f"Issue d'alerte #{n} mise à jour (HTTP {status}).")
            return
        body = f"{MARKER}\n{text}\n\n{HOWTO}"
        data = {"title": TITLE, "body": body}
        if assignee:
            data["assignees"] = [assignee]
        status, issue = _request(f"{self.base}/issues", self.h, "POST", data)
        if status == 201:
            print(f"Issue d'alerte #{issue['number']} ouverte.")
        else:
            print(f"::warning::Création de l'issue impossible (HTTP {status}).")

    def resolve(self) -> None:
        existing = self.open_alert()
        if not existing:
            return
        n = existing["number"]
        _request(f"{self.base}/issues/{n}/comments", self.h, "POST",
                 {"body": "La clé est de nouveau acceptée par l'API. Fermeture automatique."})
        _request(f"{self.base}/issues/{n}", self.h, "PATCH", {"state": "closed"})
        print(f"Issue d'alerte #{n} fermée : la clé fonctionne.")


HOWTO = """**Que faire**
1. Créez une nouvelle clé dans la console Claude (Settings → API keys).
2. Dans ce dépôt : *Settings → Secrets and variables → Actions* → mettez à jour `ANTHROPIC_API_KEY`.
3. Relancez le workflow « Contrôle de la clé API » (onglet Actions → Run workflow) : cette issue se fermera toute seule si la clé fonctionne."""


# ---------- main ----------
def main() -> int:
    key = os.getenv("ANTHROPIC_API_KEY", "").strip()
    admin_key = os.getenv("ANTHROPIC_ADMIN_KEY", "").strip()
    warn_days = float(os.getenv("KEY_WARN_DAYS", "14") or 14)
    assignee = os.getenv("ALERT_ASSIGNEE", "").strip()
    repo, token = os.getenv("GITHUB_REPOSITORY", ""), os.getenv("GITHUB_TOKEN", "")
    gh = GitHub(repo, token) if repo and token else None

    state, detail = check_key(key)
    print(f"Contrôle de la clé : {state} — {detail}")
    problem = None
    if state == "refused":
        problem = (f"La clé `ANTHROPIC_API_KEY` ne fonctionne plus : {detail}\n"
                   "Elle est probablement expirée ou révoquée. L'épisode du lundi ne pourra pas être généré.")
    elif state == "ok" and admin_key:
        expires_at, note = find_expiry(admin_key, key)
        print(note)
        if expires_at:
            left = days_left(expires_at)
            print(f"Expiration : {expires_at} (dans {left:.1f} jours).")
            if left <= warn_days:
                problem = (f"La clé `ANTHROPIC_API_KEY` expire le **{expires_at[:10]}** "
                           f"(dans {max(left, 0):.0f} jours).")
        elif note.startswith("Clé «"):
            print("Cette clé n'a pas de date d'expiration.")

    if gh:
        if problem:
            gh.alert(problem, assignee)
        elif state == "ok":
            gh.resolve()
    elif problem:
        print("::warning::GITHUB_TOKEN/GITHUB_REPOSITORY absents : pas d'issue créée.")

    if problem:
        print(f"::error::{problem.splitlines()[0]}")
    return 1 if state == "refused" else 0


if __name__ == "__main__":
    sys.exit(main())
