---
title: ChainSight
emoji: 📦
colorFrom: indigo
colorTo: gray
sdk: docker
app_port: 7860
pinned: false
license: mit
---

# ChainSight

Pre-dispatch late-delivery risk and order margin on a leakage-audited feature set, behind a
cost-sensitive decision engine. Source: <https://github.com/Surge77/ChainSightAI>

---

## Deploying this

This file belongs at the **root of the Space repository**, not in the GitHub repository —
Hugging Face reads the front matter above to decide that the Space is a Docker Space and
that the container listens on 7860.

### 1. Pack the model

`artifacts/` is not committed, because loading a `.joblib` executes whatever is inside it.
The model travels separately, as one archive so that `registry.json` and the artefact it
points at cannot arrive from different builds:

```sh
python scripts/fetch_artefacts.py --pack
```

That writes `dist/chainsight-artefacts.tar.gz` and prints its SHA-256. Upload the archive
as a GitHub Release asset and keep the hash — the build refuses any other bytes.

### 2. Create the database

A container filesystem is discarded on every rebuild, so the SQLite default would lose every
account on the next push. Create a free Postgres database (Neon and Supabase both do this)
and keep its connection string. Nothing in the schema is SQLite-specific and there is no
migration tool: `create_all` builds the tables on first boot.

### 3. Create the Space

New Space → Docker → blank. Then push this repository to it, with this file as the Space's
`README.md`, and set under **Settings → Variables and secrets**:

| Name | Kind | Value |
|---|---|---|
| `CHAINSIGHT_SESSION_SECRET` | secret | `python -c "import secrets; print(secrets.token_urlsafe(32))"` |
| `CHAINSIGHT_DATABASE` | secret | `postgresql+psycopg://user:password@host/db?sslmode=require` |
| `ARTEFACTS_URL` | variable | where you uploaded the archive |
| `ARTEFACTS_SHA256` | variable | the hash `--pack` printed |

`CHAINSIGHT_HOST`, `CHAINSIGHT_PORT` and `CHAINSIGHT_ARTEFACTS` are already set in the
`Dockerfile`. There is no default session secret anywhere, by design: the application
refuses to start without one rather than inventing a key that is published beside the code
that uses it.

### 4. Make the first administrator

Once, from your own machine, against the same database the Space uses:

```sh
CHAINSIGHT_SESSION_SECRET=anything CHAINSIGHT_DATABASE='postgresql+psycopg://...' \
  python -m chainsight_web init --email you@example.com
```

The account persists because the database does. The container does not need to be involved,
which is the point of keeping the state outside it.

### 5. Keep it awake

A free Space sleeps after about 48 hours idle. `.github/workflows/keepalive.yml` pings it
daily; set the repository variable `SPACE_URL` to the Space root for it to do anything.

Do not point a keep-alive at the database. Neon's compute suspends after a few minutes and
resumes in well under a second on its own, and pinging it only spends the free compute hours
that the suspension exists to save.

---

## What this deployment does not do

**Retraining is off.** `admin/models` retrains from `CHAINSIGHT_DATASET`, which is a 92 MB
file that is not ours to redistribute and is not in the image. The page says so rather than
failing: `settings.dataset.is_file()` is checked before anything is fitted.

**Promotion does not survive a rebuild.** `registry.json` is the source of truth for which
model is live, and it is on the container filesystem, while `model_versions` is a read model
of it in Postgres. Promote from the admin pages, push a code change, and the database still
claims a version the rebuilt image does not have. Treat promotion as something that happens
before an image is built, not on a running Space.

**There is still no TLS termination of our own and no account recovery.** Hugging Face
terminates TLS in front of the container, which covers the first. The second is unchanged
and `SECURITY.md` says so.
