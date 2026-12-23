import base64
import contextlib
import hashlib
import json
import os
import secrets
import sqlite3
import sys
import time
import uuid
from pathlib import Path


class Failure(Exception):
    def __init__(self, code, message, **metadata):
        super().__init__(message)
        self.code = code
        self.metadata = metadata


def identifier():
    return uuid.uuid4().hex


class Vault:
    def __init__(self, directory):
        self.directory = directory
        self.service = "com.codev.router"

    def set(self, db, value):
        ref = identifier()
        raw = json.dumps(value)
        if sys.platform == "darwin":
            from keyring.backends.macOS import Keyring

            Keyring().set_password(self.service, ref, raw)
            blob = None
        else:
            nonce = secrets.token_bytes(12)
            blob = nonce + self.cipher().encrypt(nonce, raw.encode(), ref.encode())
        db.execute("INSERT INTO secrets VALUES (?, ?)", (ref, blob))
        return ref

    def cipher(self):
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM

        env = os.environ.get("CODETUBE_ROUTER_MASTER_KEY")
        if env:
            key = base64.b64decode(env, validate=True)
        else:
            path = self.directory / "master.key"
            if not path.exists():
                with path.open("xb") as output:
                    os.fchmod(output.fileno(), 0o600)
                    output.write(secrets.token_bytes(32))
            if path.stat().st_mode & 0o077:
                raise RuntimeError("master.key permissions must be 0600")
            key = path.read_bytes()
        if len(key) != 32:
            raise RuntimeError("Expected 32 byte Router master key")
        return AESGCM(key)

    def get(self, db, ref):
        if not ref:
            return {}
        if sys.platform == "darwin":
            from keyring.backends.macOS import Keyring

            raw = Keyring().get_password(self.service, ref)
        else:
            blob = db.execute(
                "SELECT payload FROM secrets WHERE id=?", (ref,)
            ).fetchone()[0]
            raw = self.cipher().decrypt(blob[:12], blob[12:], ref.encode())
        return json.loads(raw)

    def delete(self, db, ref):
        if ref:
            if sys.platform == "darwin":
                from keyring.backends.macOS import Keyring

                Keyring().delete_password(self.service, ref)
            db.execute("DELETE FROM secrets WHERE id=?", (ref,))


API_KEY_SERVICE = "com.codev.router.api-keys"


class Store:
    def __init__(self, directory):
        self.root = Path(directory)
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.vault = Vault(self.root)
        with self.db() as db:
            db.executescript("""
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS secrets(id TEXT PRIMARY KEY,payload BLOB);
                CREATE TABLE IF NOT EXISTS connections(id TEXT PRIMARY KEY,name TEXT NOT NULL UNIQUE,type TEXT,provider TEXT,config TEXT,enabled INTEGER,ref TEXT);
                CREATE TABLE IF NOT EXISTS api_keys(id TEXT PRIMARY KEY,digest TEXT UNIQUE,role TEXT,policy TEXT);
                CREATE TABLE IF NOT EXISTS key_audit(created REAL,actor TEXT,action TEXT,key_id TEXT);
                CREATE TABLE IF NOT EXISTS key_masks(id TEXT PRIMARY KEY,mask TEXT);
                CREATE TABLE IF NOT EXISTS requests(id TEXT PRIMARY KEY,key_id TEXT,started REAL,finished REAL,model TEXT,connection TEXT,status INTEGER,usage TEXT,cost REAL,attempts TEXT);
                CREATE INDEX IF NOT EXISTS key_requests ON requests(key_id,started);
                CREATE TABLE IF NOT EXISTS budget_holds(request_id TEXT PRIMARY KEY,amount REAL NOT NULL);
                PRAGMA user_version=1;
            """)

    @contextlib.contextmanager
    def db(self):
        db = sqlite3.connect(self.root / "router.sqlite3", timeout=10)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    @staticmethod
    def validate_policy(policy):
        role = policy.get("role", "client")
        if role not in ("admin", "client"):
            raise Failure(400, "Invalid role")
        for name in ("rpm", "budget"):
            value = policy.get(name)
            if value is not None and (
                type(value) not in (int, float)
                or value < 0
                or name == "rpm"
                and type(value) != int
            ):
                raise Failure(400, "Invalid key policy")
        models = policy.get("allowed_models")
        if models is not None and (
            not isinstance(models, list) or not all(isinstance(m, str) for m in models)
        ):
            raise Failure(400, "Invalid model allowlist")
        return role

    def keyring(self):
        if sys.platform == "darwin":
            from keyring.backends.macOS import Keyring

            return Keyring()
        return None

    def remember_key(self, kid, token):
        if self.authenticate("Bearer " + token)["id"] != kid:
            raise Failure(400, "Key does not match selected ID")
        ring = self.keyring()
        if ring is None:
            raise Failure(400, "macOS Keychain unavailable")
        ring.set_password(API_KEY_SERVICE, kid, token)
        if ring.get_password(API_KEY_SERVICE, kid) != token:
            raise RuntimeError("Unable to verify Router key in Keychain")

    def recover_key(self, kid):
        ring = self.keyring()
        if ring is None:
            return None
        token = ring.get_password(API_KEY_SERVICE, kid)
        if token:
            try:
                if self.authenticate("Bearer " + token)["id"] == kid:
                    return token
            except Failure:
                pass
        return None

    def forget_key(self, kid):
        ring = self.keyring()
        if ring is not None and ring.get_password(API_KEY_SERVICE, kid):
            ring.delete_password(API_KEY_SERVICE, kid)

    def key(self, policy, bootstrap=False, actor="bootstrap"):
        role = self.validate_policy(policy)
        token = "cvr-" + secrets.token_urlsafe(32)
        kid = identifier()
        ring = self.keyring()
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            if bootstrap and db.execute("SELECT 1 FROM api_keys LIMIT 1").fetchone():
                raise Failure(409, "Router already initialized")
            db.execute(
                "INSERT INTO api_keys VALUES (?,?,?,?)",
                (
                    kid,
                    hashlib.sha256(token.encode()).hexdigest(),
                    role,
                    json.dumps(policy),
                ),
            )
            db.execute("INSERT INTO key_masks VALUES (?,?)", (kid, token[:4] + "****" + token[-2:]))
            db.execute("INSERT INTO key_audit VALUES (strftime('%s','now'),?,?,?)", (actor,"create",kid))
            if ring is not None:
                try:
                    ring.set_password(API_KEY_SERVICE, kid, token)
                    if ring.get_password(API_KEY_SERVICE, kid) != token:
                        raise RuntimeError("Unable to verify Router key in Keychain")
                    db.commit()
                except BaseException:
                    self.forget_key(kid)
                    raise
        return {"id": kid, "key": token}

    def authenticate(self, header):
        if not header.startswith("Bearer cvr-"):
            raise Failure(401, "Router key required")
        with self.db() as db:
            row = db.execute(
                "SELECT id,role,policy FROM api_keys WHERE digest=?",
                (hashlib.sha256(header[7:].encode()).hexdigest(),),
            ).fetchone()
        if not row:
            raise Failure(401, "Invalid Router key")
        return dict(row, policy=json.loads(row["policy"]))

    def start(self, key, model, reservation=0, transaction=None):
        policy = key["policy"]
        if (
            policy.get("allowed_models") is not None
            and model not in policy["allowed_models"]
        ):
            raise Failure(403, "Model unavailable for this key")
        now = time.time()
        rid = identifier()
        with (self.db() if transaction is None else contextlib.nullcontext(transaction)) as db:
            if transaction is None:
                db.execute("BEGIN IMMEDIATE")
            count = db.execute(
                "SELECT count(*) FROM requests WHERE key_id=? AND started>?",
                (key["id"], now - 60),
            ).fetchone()[0]
            if policy.get("rpm") is not None and count >= policy["rpm"]:
                raise Failure(429, "Rate limit reached")
            if policy.get("budget") is not None:
                spent, active = db.execute(
                    "SELECT coalesce(sum(coalesce(cost,amount)),0),count(CASE WHEN finished IS NULL THEN 1 END) FROM requests LEFT JOIN budget_holds ON requests.id=budget_holds.request_id WHERE key_id=?",
                    (key["id"],),
                ).fetchone()
                if (
                    spent >= policy["budget"]
                    or spent + reservation > policy["budget"]
                    or active
                ):
                    raise Failure(402, "Budget unavailable")
            db.execute(
                "INSERT INTO requests(id,key_id,started,model) VALUES(?,?,?,?)",
                (rid, key["id"], now, model),
            )
            if reservation:
                db.execute("INSERT INTO budget_holds VALUES(?,?)", (rid, reservation))
        return rid

    def finish(self, rid, connection, status, usage, cost, attempts, final=True):
        with self.db() as db:
            if final and (cost is not None or status in (400, 401, 403, 404, 429)):
                db.execute("DELETE FROM budget_holds WHERE request_id=?", (rid,))
            db.execute(
                "UPDATE requests SET finished=?,connection=?,status=?,usage=?,cost=?,attempts=? WHERE id=? AND finished IS NULL",
                (
                    time.time() if final else None,
                    connection,
                    status,
                    json.dumps(usage),
                    cost,
                    json.dumps(attempts),
                    rid,
                ),
            )
