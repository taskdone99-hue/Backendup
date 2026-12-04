# Phone OTP Auth API — gender field added

This is a clean copy of your `otp-auth-api-instagram-flow` project (source
code only — no `venv/`, `.git/`, or `.env`) with a `gender` field added to
registration.

## What changed

- **`app/models.py`** — new `Gender` enum (`male`, `female`, `non_binary`,
  `prefer_not_to_say`); `gender` column added to both `User` and
  `PendingSignup` (nullable, so existing rows aren't affected).
- **`app/schemas.py`** — `gender` added to `RegisterRequest` as optional
  (defaults to `None` if the frontend doesn't send it) and to `UserOut` so
  it's returned in `/register`, `/login`, `/verify-otp`, and `/me` responses.
- **`app/routers/auth_routes.py`** — `register()` now stores `gender` on the
  pending signup; `verify_otp()` carries it over onto the real `User` record
  once the signup is confirmed.

Gender is optional by design — existing frontend calls to `/register` that
don't send it will keep working exactly as before, with `gender` simply
staying `null` until you're ready to require it.

## Deploy to your server (32.199.119.31)

Same process as last time:

```bash
scp -r otp-auth-api-gender user@32.199.119.31:/home/user/
ssh user@32.199.119.31
cd /home/user/otp-auth-api-gender

python -m venv venv
source venv/bin/activate
pip install -r requirements.txt

cp .env.example .env
nano .env   # fill in real DB_HOST, DB_USER, DB_PASSWORD, DB_NAME, SECRET_KEY
```

Stop whatever is currently running on port 8000:
```bash
sudo lsof -i :8000
sudo kill -9 <PID>
```

Start the new version:
```bash
nohup uvicorn app.main:app --host 0.0.0.0 --port 8000 > api.log 2>&1 &
```

### Important — table already exists on your RDS instance

`Base.metadata.create_all(bind=engine)` in `app/main.py` only creates tables
that don't exist yet — it will **not** add the new `gender` column to your
existing `users` or `pending_signups` tables in RDS, since those tables are
already there.

Add the column manually before starting the new version, connecting to your
RDS database (via SQLTools, MySQL Workbench, or the `mysql` CLI):

```sql
ALTER TABLE users
  ADD COLUMN gender ENUM('male','female','non_binary','prefer_not_to_say') NULL;

ALTER TABLE pending_signups
  ADD COLUMN gender ENUM('male','female','non_binary','prefer_not_to_say') NULL;
```

Run those two statements once, then start the API as normal.

## Verify

```bash
curl -X POST http://32.199.119.31:8000/api/auth/register \
  -H "Content-Type: application/json" \
  -d '{"username":"testuser1","identifier":"test1@example.com","password":"testpass123","date_of_birth":"2000-01-01","gender":"female"}'
```

Then check `/docs` — the `RegisterRequest` schema in Swagger should now show
`gender` as an available (optional) field.

## Move to a new server (32.199.119.31:8000 -> 168.144.222.21:8001)

The database is the shared RDS instance, so it does **not** move. Three
things do: the code, the uploaded media in `app/static/`, and the media
links stored in the database (they contain the old address).

Replace `user` with your SSH user on each machine.

### 1. Prepare the new server

```bash
ssh user@168.144.222.21
sudo apt-get update && sudo apt-get install -y ffmpeg python3-venv rsync
# open the port (pick the one you use):
sudo ufw allow 8001/tcp
# AWS/Cloud: also allow inbound TCP 8001 in the instance's security group,
# and allow the new server's IP in the RDS security group (port 3306).
```

### 2. Copy the code and the media

From your machine (or from the old server):

```bash
rsync -az --exclude venv --exclude __pycache__ --exclude '*.db' \
  user@32.199.119.31:/home/user/otp-auth-api-gender/ ./backendup/
rsync -az ./backendup/ user@168.144.222.21:/home/user/backendup/
```

`app/static/` (avatars, posts, reels, videos, thumbnails, comment and chat
media, quality renditions) comes along inside the project folder. Check it
arrived: `du -sh /home/user/backendup/app/static` on both servers.

### 3. Configure and start on port 8001

```bash
ssh user@168.144.222.21
cd /home/user/backendup
python3 -m venv venv && source venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
nano .env
#   DB_HOST / DB_USER / DB_PASSWORD / DB_NAME / SECRET_KEY: same as the old server
#   PUBLIC_BASE_URL=http://168.144.222.21:8001
nohup uvicorn app.main:app --host 0.0.0.0 --port 8001 > api.log 2>&1 &
```

Startup creates any new tables and columns (`create_all` + `app/schema_sync.py`)
and starts the background media workers.

Check it:

```bash
curl -s http://168.144.222.21:8001/docs | head -5
ls app/static/reels | head -1     # pick a file name, then:
curl -I http://168.144.222.21:8001/static/reels/<that-file>
```

### 4. Switch the stored media links (one time)

Back up the database first, then from `/home/user/backendup` on the new server:

```bash
python -m app.move_media_base_url --old http://32.199.119.31:8000 --new http://168.144.222.21:8001          # dry run: counts only
python -m app.move_media_base_url --old http://32.199.119.31:8000 --new http://168.144.222.21:8001 --apply
```

From this moment every stored link points to the new server.

### 5. Point the app at the new server, then retire the old one

1. Change the app's API base URL to `http://168.144.222.21:8001`.
2. Copy any media uploaded to the old server during the switch, then rerun the dry run in step 4; it should report 0:
   `rsync -az user@32.199.119.31:/home/user/otp-auth-api-gender/app/static/ user@168.144.222.21:/home/user/backendup/app/static/`
3. Stop the old API: `ssh user@32.199.119.31 'pkill -f "uvicorn app.main:app"'`.

Keep the old server (and its `app/static/`) for a few days before deleting
anything, in case an old app build is still calling it.
