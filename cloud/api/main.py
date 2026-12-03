import datetime
import hashlib
import hmac
import os
import secrets
import sqlite3
import uuid

from fastapi import Cookie, Depends, FastAPI, File, Form, Header, HTTPException, Response, UploadFile
from fastapi.responses import FileResponse, PlainTextResponse
import csv
import io
import re
from pydantic import BaseModel

DATA_DIR = "/data"
DB_PATH = os.path.join(DATA_DIR, "plateforme.db")
FW_DIR = os.path.join(DATA_DIR, "firmware")
GW_DIR = os.path.join(DATA_DIR, "passerelle")   # firmwares de l'ESP32 lui-meme
AGENT_KEY = os.environ.get("AGENT_KEY", "")
MAX_SIZE = 256 * 1024
MAX_SORTIE = 20000
MAX_GW_SIZE = 1536 * 1024                        # partition d'application de l'ESP32 : 1,25 Mo par defaut
ETAPES = {"telechargement", "effacement", "ecriture", "verification", "execution", "restauration"}
DELAI_TRAVAIL = datetime.timedelta(minutes=3)     # au-dela, un travail en cours est abandonne
DELAI_PRESENCE = datetime.timedelta(seconds=20)   # au-dela, la carte est hors ligne
DUREE_SESSION = datetime.timedelta(hours=12)

os.makedirs(FW_DIR, exist_ok=True)
os.makedirs(GW_DIR, exist_ok=True)


def db():
    con = sqlite3.connect(DB_PATH)
    con.row_factory = sqlite3.Row
    return con


with db() as con:
    con.execute(
        """CREATE TABLE IF NOT EXISTS jobs (
            id TEXT PRIMARY KEY,
            filename TEXT NOT NULL,
            size INTEGER NOT NULL,
            sha256 TEXT NOT NULL,
            status TEXT NOT NULL,
            created_at TEXT NOT NULL,
            started_at TEXT,
            finished_at TEXT,
            chip_id TEXT,
            output TEXT,
            end_reason TEXT,
            error TEXT,
            user_id INTEGER
        )"""
    )
    colonnes = [r["name"] for r in con.execute("PRAGMA table_info(jobs)")]
    if "user_id" not in colonnes:
        con.execute("ALTER TABLE jobs ADD COLUMN user_id INTEGER")
    if "etape" not in colonnes:
        con.execute("ALTER TABLE jobs ADD COLUMN etape TEXT")
    con.execute(
        """CREATE TABLE IF NOT EXISTS agent (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            last_seen TEXT
        )"""
    )
    colonnes_agent = [r["name"] for r in con.execute("PRAGMA table_info(agent)")]
    if "version" not in colonnes_agent:
        con.execute("ALTER TABLE agent ADD COLUMN version TEXT")
    con.execute(
        """CREATE TABLE IF NOT EXISTS passerelle (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            version TEXT NOT NULL,
            size INTEGER NOT NULL,
            sha256 TEXT NOT NULL,
            created_at TEXT NOT NULL,
            user_id INTEGER
        )"""
    )
    con.execute(
        """CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            username TEXT UNIQUE NOT NULL,
            password TEXT NOT NULL,
            admin INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL,
            email TEXT
        )"""
    )
    colonnes_users = [r["name"] for r in con.execute("PRAGMA table_info(users)")]
    if colonnes_users and "email" not in colonnes_users:
        con.execute("ALTER TABLE users ADD COLUMN email TEXT")
    con.execute(
        """CREATE TABLE IF NOT EXISTS sessions (
            token TEXT PRIMARY KEY,
            user_id INTEGER NOT NULL,
            expires_at TEXT NOT NULL
        )"""
    )


def maintenant():
    return datetime.datetime.now(datetime.timezone.utc)


def now():
    return maintenant().isoformat(timespec="seconds")


def hacher(mot_de_passe, sel=None):
    sel = sel or secrets.token_bytes(16)
    h = hashlib.pbkdf2_hmac("sha256", mot_de_passe.encode(), sel, 200_000)
    return sel.hex() + "$" + h.hex()


def verifier_mot_de_passe(mot_de_passe, stocke):
    sel_hex = stocke.split("$")[0]
    return hmac.compare_digest(hacher(mot_de_passe, bytes.fromhex(sel_hex)), stocke)


def expirer(con):
    limite = (maintenant() - DELAI_TRAVAIL).isoformat(timespec="seconds")
    con.execute(
        "UPDATE jobs SET status = 'echec', finished_at = ?, "
        "error = 'delai depasse : la carte n''a pas repondu' "
        "WHERE status = 'en_cours' AND started_at < ?",
        (now(), limite),
    )


def signaler_presence(con, version=None):
    con.execute(
        "INSERT INTO agent (id, last_seen, version) VALUES (1, ?, ?) "
        "ON CONFLICT(id) DO UPDATE SET last_seen = excluded.last_seen, "
        "version = COALESCE(excluded.version, agent.version)",
        (now(), version),
    )


def verifier_id(job_id):
    if not job_id.isalnum():
        raise HTTPException(400, "Identifiant invalide")


app = FastAPI(
    title="Plateforme de programmation STM32",
    docs_url="/api/docs",
    openapi_url="/api/openapi.json",
)


def verifier_agent(x_agent_key: str = Header(default="")):
    if not AGENT_KEY or not hmac.compare_digest(x_agent_key, AGENT_KEY):
        raise HTTPException(401, "Cle d'agent invalide")


def utilisateur(session: str | None = Cookie(default=None)):
    if not session:
        raise HTTPException(401, "Connexion requise")
    with db() as con:
        row = con.execute(
            "SELECT u.id, u.username, u.admin FROM sessions s "
            "JOIN users u ON u.id = s.user_id "
            "WHERE s.token = ? AND s.expires_at > ?",
            (session, now()),
        ).fetchone()
    if row is None:
        raise HTTPException(401, "Session expiree, reconnectez-vous")
    return dict(row)


# ---------- Comptes ----------

class Identifiants(BaseModel):
    username: str
    password: str


@app.post("/api/login")
def connexion(ident: Identifiants, response: Response):
    with db() as con:
        row = con.execute(
            "SELECT id, password FROM users WHERE username = ?", (ident.username,)
        ).fetchone()
        if row is None or not verifier_mot_de_passe(ident.password, row["password"]):
            raise HTTPException(401, "Identifiant ou mot de passe incorrect")
        token = secrets.token_urlsafe(32)
        expire = (maintenant() + DUREE_SESSION).isoformat(timespec="seconds")
        con.execute("DELETE FROM sessions WHERE expires_at < ?", (now(),))
        con.execute(
            "INSERT INTO sessions (token, user_id, expires_at) VALUES (?, ?, ?)",
            (token, row["id"], expire),
        )
    response.set_cookie(
        "session", token, httponly=True, samesite="strict", secure=True,
        max_age=int(DUREE_SESSION.total_seconds()),
    )
    return {"username": ident.username}


@app.post("/api/logout")
def deconnexion(response: Response, session: str | None = Cookie(default=None)):
    if session:
        with db() as con:
            con.execute("DELETE FROM sessions WHERE token = ?", (session,))
    response.delete_cookie("session")
    return {"status": "ok"}


@app.get("/api/me")
def moi(u: dict = Depends(utilisateur)):
    return {"username": u["username"], "admin": bool(u["admin"])}


# ---------- Cote utilisateur ----------

@app.post("/api/jobs", status_code=201)
async def deposer(fichier: UploadFile = File(...), u: dict = Depends(utilisateur)):
    if not fichier.filename.lower().endswith(".bin"):
        raise HTTPException(400, "Seuls les fichiers .bin sont acceptes")
    data = await fichier.read(MAX_SIZE + 1)
    if len(data) == 0 or len(data) > MAX_SIZE:
        raise HTTPException(400, "Taille invalide (256 Ko maximum)")
    job_id = uuid.uuid4().hex[:12]
    with open(os.path.join(FW_DIR, job_id + ".bin"), "wb") as f:
        f.write(data)
    with db() as con:
        con.execute(
            "INSERT INTO jobs (id, filename, size, sha256, status, created_at, user_id) "
            "VALUES (?, ?, ?, ?, 'en_attente', ?, ?)",
            (job_id, fichier.filename, len(data), hashlib.sha256(data).hexdigest(),
             now(), u["id"]),
        )
    return {"id": job_id, "status": "en_attente", "size": len(data)}


@app.get("/api/jobs")
def lister(u: dict = Depends(utilisateur)):
    requete = (
        "SELECT j.id, j.filename, j.size, j.status, j.created_at, us.username "
        "FROM jobs j LEFT JOIN users us ON us.id = j.user_id "
    )
    with db() as con:
        expirer(con)
        if u["admin"]:
            rows = con.execute(requete + "ORDER BY j.created_at DESC LIMIT 50").fetchall()
        else:
            rows = con.execute(
                requete + "WHERE j.user_id = ? ORDER BY j.created_at DESC LIMIT 50",
                (u["id"],),
            ).fetchall()
    return [dict(r) for r in rows]


@app.get("/api/jobs/{job_id}")
def consulter(job_id: str, u: dict = Depends(utilisateur)):
    verifier_id(job_id)
    with db() as con:
        expirer(con)
        row = con.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
    if row is None or (not u["admin"] and row["user_id"] != u["id"]):
        raise HTTPException(404, "Travail introuvable")
    return dict(row)


@app.get("/api/status")
def etat_carte():
    with db() as con:
        expirer(con)
        occupee = con.execute(
            "SELECT 1 FROM jobs WHERE status = 'en_cours' LIMIT 1"
        ).fetchone()
        en_attente = con.execute(
            "SELECT COUNT(*) FROM jobs WHERE status = 'en_attente'"
        ).fetchone()[0]
        row = con.execute("SELECT last_seen FROM agent WHERE id = 1").fetchone()
    derniere = row["last_seen"] if row else None
    if occupee:
        etat = "occupee"
    elif derniere and maintenant() - datetime.datetime.fromisoformat(derniere) < DELAI_PRESENCE:
        etat = "en_ligne"
    else:
        etat = "hors_ligne"
    return {"etat": etat, "derniere_activite": derniere, "en_attente": en_attente}


# ---------- Cote passerelle ESP32 ----------

@app.get("/api/agent/next", dependencies=[Depends(verifier_agent)])
def prochain(x_agent_version: str | None = Header(default=None)):
    with db() as con:
        expirer(con)
        signaler_presence(con, (x_agent_version or "")[:32] or None)
        row = con.execute(
            "SELECT id, size, sha256 FROM jobs WHERE status = 'en_attente' "
            "ORDER BY created_at LIMIT 1"
        ).fetchone()
        if row is None:
            return Response(status_code=204)
        con.execute(
            "UPDATE jobs SET status = 'en_cours', started_at = ?, output = '', etape = NULL "
            "WHERE id = ?",
            (now(), row["id"]),
        )
    return dict(row)


@app.get("/api/agent/jobs/{job_id}/firmware", dependencies=[Depends(verifier_agent)])
def telecharger(job_id: str):
    verifier_id(job_id)
    chemin = os.path.join(FW_DIR, job_id + ".bin")
    if not os.path.isfile(chemin):
        raise HTTPException(404, "Fichier introuvable")
    return FileResponse(chemin, media_type="application/octet-stream")


class Direct(BaseModel):
    etape: str | None = None
    texte: str = ""


@app.post("/api/agent/jobs/{job_id}/direct", dependencies=[Depends(verifier_agent)])
def direct(job_id: str, d: Direct):
    """Suivi en direct : l'ESP32 envoie l'etape en cours et les nouvelles lignes de sortie."""
    verifier_id(job_id)
    if d.etape is not None and d.etape not in ETAPES:
        raise HTTPException(400, "Etape inconnue")
    with db() as con:
        signaler_presence(con)
        cur = con.execute(
            "UPDATE jobs SET etape = COALESCE(?, etape), "
            "output = substr(COALESCE(output, '') || ?, 1, ?) "
            "WHERE id = ? AND status = 'en_cours'",
            (d.etape, d.texte, MAX_SORTIE, job_id),
        )
    if cur.rowcount == 0:
        raise HTTPException(409, "Ce travail n'est pas en cours")
    return {"status": "ok"}


class Resultat(BaseModel):
    succes: bool
    chip_id: str | None = None
    output: str = ""
    end_reason: str = ""
    error: str | None = None


@app.post("/api/agent/jobs/{job_id}/result", dependencies=[Depends(verifier_agent)])
def resultat(job_id: str, r: Resultat):
    verifier_id(job_id)
    with db() as con:
        signaler_presence(con)
        cur = con.execute(
            "UPDATE jobs SET status = ?, finished_at = ?, chip_id = ?, output = ?, "
            "end_reason = ?, error = ? WHERE id = ? AND status = 'en_cours'",
            ("termine" if r.succes else "echec", now(), r.chip_id,
             r.output[:MAX_SORTIE], r.end_reason, r.error, job_id),
        )
    if cur.rowcount == 0:
        raise HTTPException(409, "Ce travail n'est pas en cours")
    return {"status": "ok"}


# ---------- Mise a jour a distance de la passerelle (OTA de l'ESP32) ----------

def derniere_version(con):
    return con.execute(
        "SELECT id, version, size, sha256, created_at FROM passerelle ORDER BY id DESC LIMIT 1"
    ).fetchone()


def administrateur(u: dict = Depends(utilisateur)):
    if not u["admin"]:
        raise HTTPException(403, "Reserve a l'administrateur")
    return u


@app.get("/api/passerelle")
def etat_passerelle(u: dict = Depends(administrateur)):
    with db() as con:
        agent = con.execute("SELECT version FROM agent WHERE id = 1").fetchone()
        derniere = derniere_version(con)
    return {
        "version_en_service": agent["version"] if agent else None,
        "derniere": dict(derniere) if derniere else None,
    }


@app.post("/api/passerelle", status_code=201)
async def deposer_passerelle(
    version: str = Form(...),
    fichier: UploadFile = File(...),
    u: dict = Depends(administrateur),
):
    version = version.strip()
    if not version or len(version) > 32 or not all(c.isalnum() or c in ".-_" for c in version):
        raise HTTPException(400, "Version invalide (lettres, chiffres, . - _)")
    if not fichier.filename.lower().endswith(".bin"):
        raise HTTPException(400, "Seuls les fichiers .bin sont acceptes")
    data = await fichier.read(MAX_GW_SIZE + 1)
    if len(data) == 0 or len(data) > MAX_GW_SIZE:
        raise HTTPException(400, "Taille invalide (1,5 Mo maximum)")
    if data[0] != 0xE9:
        raise HTTPException(400, "Ce fichier n'est pas un programme ESP32 (octet magique 0xE9 absent)")
    with db() as con:
        cur = con.execute(
            "INSERT INTO passerelle (version, size, sha256, created_at, user_id) VALUES (?, ?, ?, ?, ?)",
            (version, len(data), hashlib.sha256(data).hexdigest(), now(), u["id"]),
        )
        gw_id = cur.lastrowid
    with open(os.path.join(GW_DIR, f"{gw_id}.bin"), "wb") as f:
        f.write(data)
    return {"version": version, "size": len(data)}


@app.get("/api/agent/passerelle", dependencies=[Depends(verifier_agent)])
def version_voulue():
    """La passerelle demande quelle version elle doit faire tourner."""
    with db() as con:
        row = derniere_version(con)
    if row is None:
        return Response(status_code=204)
    return {"version": row["version"], "size": row["size"], "sha256": row["sha256"]}


@app.get("/api/agent/passerelle/firmware", dependencies=[Depends(verifier_agent)])
def firmware_passerelle():
    with db() as con:
        row = derniere_version(con)
    chemin = os.path.join(GW_DIR, f"{row['id']}.bin") if row else ""
    if not row or not os.path.isfile(chemin):
        raise HTTPException(404, "Aucun firmware de passerelle")
    return FileResponse(chemin, media_type="application/octet-stream")


# ---------- Gestion des comptes depuis la page (administrateur) ----------

class NouveauCompte(BaseModel):
    username: str
    password: str
    admin: bool = False
    email: str | None = None


class NouvelEmail(BaseModel):
    email: str | None = None


MOTIF_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def verifier_email(email):
    email = (email or "").strip()
    if not email:
        return None
    if len(email) > 254 or not MOTIF_EMAIL.match(email):
        raise HTTPException(400, "Adresse e-mail invalide")
    return email.lower()


class NouveauMotDePasse(BaseModel):
    password: str


def verifier_nom(nom):
    if not 3 <= len(nom) <= 32 or not all(c.isalnum() or c in "._-" for c in nom):
        raise HTTPException(400, "Identifiant invalide : 3 a 32 caracteres, lettres, chiffres, . _ -")


def verifier_mdp(mdp):
    if len(mdp) < 8:
        raise HTTPException(400, "Mot de passe trop court : 8 caracteres minimum")


@app.get("/api/comptes")
def lister_comptes(u: dict = Depends(administrateur)):
    with db() as con:
        rows = con.execute(
            "SELECT us.username, us.email, us.admin, us.created_at, COUNT(j.id) AS envois "
            "FROM users us LEFT JOIN jobs j ON j.user_id = us.id "
            "GROUP BY us.id ORDER BY us.admin DESC, us.username"
        ).fetchall()
    return [{**dict(r), "admin": bool(r["admin"]), "moi": r["username"] == u["username"]} for r in rows]


@app.post("/api/comptes", status_code=201)
def creer_compte(c: NouveauCompte, u: dict = Depends(administrateur)):
    nom = c.username.strip()
    verifier_nom(nom)
    verifier_mdp(c.password)
    email = verifier_email(c.email)
    with db() as con:
        if con.execute("SELECT 1 FROM users WHERE username = ?", (nom,)).fetchone():
            raise HTTPException(409, "Cet identifiant existe deja")
        con.execute(
            "INSERT INTO users (username, password, admin, created_at, email) VALUES (?, ?, ?, ?, ?)",
            (nom, hacher(c.password), int(c.admin), now(), email),
        )
    return {"username": nom, "admin": c.admin, "email": email}


@app.post("/api/comptes/{nom}/email")
def changer_email(nom: str, e: NouvelEmail, u: dict = Depends(administrateur)):
    email = verifier_email(e.email)
    with db() as con:
        cur = con.execute("UPDATE users SET email = ? WHERE username = ?", (email, nom))
    if cur.rowcount == 0:
        raise HTTPException(404, "Compte introuvable")
    return {"username": nom, "email": email}


@app.get("/api/comptes.csv")
def exporter_comptes(u: dict = Depends(administrateur)):
    """Liste des comptes pour le professeur. Les mots de passe n'y figurent jamais."""
    with db() as con:
        rows = con.execute(
            "SELECT us.username, us.email, us.admin, us.created_at, COUNT(j.id) AS envois "
            "FROM users us LEFT JOIN jobs j ON j.user_id = us.id GROUP BY us.id ORDER BY us.username"
        ).fetchall()
    flux = io.StringIO()
    w = csv.writer(flux, delimiter=";")
    w.writerow(["identifiant", "email", "role", "cree_le", "envois"])
    for r in rows:
        w.writerow([r["username"], r["email"] or "", "administrateur" if r["admin"] else "etudiant",
                    r["created_at"], r["envois"]])
    return PlainTextResponse(
        "\ufeff" + flux.getvalue(), media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="comptes.csv"'},
    )


@app.post("/api/comptes/{nom}/mot-de-passe")
def changer_mot_de_passe(nom: str, m: NouveauMotDePasse, u: dict = Depends(administrateur)):
    verifier_mdp(m.password)
    with db() as con:
        cur = con.execute("UPDATE users SET password = ? WHERE username = ?", (hacher(m.password), nom))
        if cur.rowcount == 0:
            raise HTTPException(404, "Compte introuvable")
        # Les sessions ouvertes avec l'ancien mot de passe sont fermees.
        con.execute(
            "DELETE FROM sessions WHERE user_id = (SELECT id FROM users WHERE username = ?)", (nom,)
        )
    return {"status": "ok"}


@app.delete("/api/comptes/{nom}")
def supprimer_compte(nom: str, u: dict = Depends(administrateur)):
    if nom == u["username"]:
        raise HTTPException(400, "Vous ne pouvez pas supprimer votre propre compte")
    with db() as con:
        row = con.execute("SELECT id FROM users WHERE username = ?", (nom,)).fetchone()
        if row is None:
            raise HTTPException(404, "Compte introuvable")
        con.execute("DELETE FROM sessions WHERE user_id = ?", (row["id"],))
        con.execute("DELETE FROM users WHERE id = ?", (row["id"],))
    return {"status": "ok"}
