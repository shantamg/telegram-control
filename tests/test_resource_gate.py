import argparse
import fcntl
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import unittest.mock

GATE = Path(__file__).resolve().parents[1] / "deploy/resource-gate.py"
SPEC = importlib.util.spec_from_file_location("resource_gate", GATE)
gate = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(gate)
CLEANUP_SCRIPT = Path(__file__).resolve().parents[1] / "scripts/redact-gate-memory.py"
CLEANUP_SPEC = importlib.util.spec_from_file_location("redact_gate_memory", CLEANUP_SCRIPT)
cleanup = importlib.util.module_from_spec(CLEANUP_SPEC)
CLEANUP_SPEC.loader.exec_module(cleanup)

RELAXED = {"cpu_pressure_pct": 100, "spawn_pressure_pct": 100, "spawn_pressure_spike_pct": 100, "load_per_cpu": 10_000,
           "min_mem_available_pct": 0, "max_disk_used_pct": 101}
# A pressure limit must lie in (0, 100], and a live host's PSI can read 0.00, so the reliable overload is memory.
OVERLOADED = {**RELAXED, "min_mem_available_pct": 101}
# A waiter looks again every 0.2 s here, not every 5 s, and loses its place after 3 s without looking.
FAST_WAITS = {"wait_poll_s": 0.2, "stale_wait_s": 3}


class ClassifyTest(unittest.TestCase):
    CASES = {
            "git status && cat package.json | grep jest": None,
            "rg tsc src/": None,
            "ls node_modules/.bin/jest": None,
            "npm run dev": None,
            "npx jest": "heavy",
            "cd app && pnpm test": "heavy",
            "CI=1 npx --yes vitest run": "heavy",
            "timeout 600 npx tsc --noEmit": "heavy",
            "./node_modules/.bin/tsc -b": "heavy",
            "pnpm --filter web run typecheck": "heavy",
            "npm run test:unit": "heavy",
            "pnpm install": "heavy",
            "python3 -m pytest": "heavy",
            "python3 synth/train_cnn.py --epochs 3": "heavy",
            "blender -b scene.blend -t 4": "heavy",
            "npx jest src/foo.test.ts": "narrow",
            "npm test -- src/a.spec.tsx": "narrow",
            "pytest tests/test_x.py::test_one": "narrow",
            "gate run 'npx jest'": "gated",
            "gate run --wait -- pnpm test && git push": "gated",
            "gate run -- npx jest && npm run build": "heavy",
            "systemd-run --user ./launch_full.sh": "job",
            "bash -lc 'cd x && npx tsc'": "heavy",
            "hc exec --on mmc-bot 'cd akasha && npm test'": "remote-heavy",
            "hc exec --on mmc-bot 'uptime'": None,
            "hc run --bg --on mmc-bot claude 'do things'": "spawn",
            "herdr-spawn --name x -- 'task'": "gated",
            "git -C repo worktree add ../wt -b feat": "disk",
            "git worktree list": None,
            "# run the suite\nnpm test": "heavy",
            "python3 - <<'EOF'\nsubprocess.run(['systemd-run', 'x'])\nnpm test\nEOF": None,
            "cat > f <<EOF\nnpx jest\nEOF\nnpm test": "heavy",
            "cat >> notes.md <<'EOF'\nstarts `systemd-run --user --scope` after a probe\nEOF": None,
            "nice -n 10 npm test": "heavy",
            "env -u CI npx jest": "heavy",
            "flock -w 10 /tmp/heavy.lock pnpm build": "heavy",
            "echo $(npx tsc --noEmit)": "heavy",
            "out=`npm run build`": "heavy",
            "sh -c -- 'npm test'": "heavy",
            "hc run --bg --on=mmc-bot claude 'task'": "spawn",
            "echo ok\n  npx tsc  # typecheck": "heavy",
            "~/akasha/transcripts-local/2026-12-01/eldon-hannah-shantam/heavy.sh npx jest": "heavy",
            "flock ~/.local/state/lovely/heavy.lock pnpm build": "heavy",
    }

    def test_commands(self):
        for command, expected in self.CASES.items():
            with self.subTest(command=command):
                self.assertEqual(gate.classify(command), expected)


class RedactTest(unittest.TestCase):
    # Invented secrets only.
    CASES = {
        "FOO_SECRET=hunter2-invented npm test": "FOO_SECRET=[redacted] npm test",
        "export gh_token='a b c' && make": "export gh_token=[redacted] && make",
        'DB_PASSWORD="x\\"y" API_KEY=zz9 SESSION_COOKIE=c1 AUTH_HEADER=h1 MY_CREDENTIALS=c2 DB_PASSWD=p2 pytest':
            "DB_PASSWORD=[redacted] API_KEY=[redacted] SESSION_COOKIE=[redacted] AUTH_HEADER=[redacted] "
            "MY_CREDENTIALS=[redacted] DB_PASSWD=[redacted] pytest",
        "cli --token abc --password=qq --api-key k1 --secret s1 --client-secret s2 --token --verbose":
            "cli --token [redacted] --password=[redacted] --api-key [redacted] --secret [redacted] "
            "--client-secret [redacted] --token --verbose",
        "mysql -u root -pInventedPw db": "mysql -u root -p[redacted] db",
        "mysqldump -h db -pInventedPw x > out.sql": "mysqldump -h db -p[redacted] x > out.sql",
        "git clone https://bob:inv3nted@example.com/x/y.git": "git clone https://bob:[redacted]@example.com/x/y.git",
        "curl -H 'Authorization: Bearer abc.def' 'https://x.example/?token=abc&q=1'":
            "curl -H 'Authorization: Bearer [redacted]' 'https://x.example/?token=[redacted]&q=1'",
        'curl -H "Authorization: Basic dXNlcjpw" -H "X-Api-Key: k123" u':
            'curl -H "Authorization: Basic [redacted]" -H "X-Api-Key: [redacted]" u',
        "echo Bearer tok123": "echo Bearer [redacted]",
        "use ghp_" + "A" * 36 + " github_pat_" + "1" * 30 + " sk-ant-" + "b" * 24 + " xoxb-1234-" + "c" * 12
        + " AKIA" + "D" * 16: "use [redacted] [redacted] [redacted] [redacted] [redacted]",
        # (a) the whole shell word: $'...', quotes glued to more text
        "MY_SECRET=$'a b inv3nted' make": "MY_SECRET=[redacted] make",
        "MY_SECRET=ab'c d'inv3nted make": "MY_SECRET=[redacted] make",
        "bash -c 'X_TOKEN=\"a b\" make'": "bash -c 'X_TOKEN=[redacted] make'",
        'bash -c "X_TOKEN=\\"a b\\" make"': 'bash -c "X_TOKEN=[redacted] make"',
        # (b) a quote left open, as in a command cut at 200 characters, runs to the end
        'npm test && MY_SECRET="abc inv3nted': "npm test && MY_SECRET=[redacted]",
        "cli --token 'abc inv3nted": "cli --token [redacted]",
        # (c) curl -u, sshpass, openssl, one-dash flags, underscore flags, --auth
        "curl -u bob:inv3nted https://h": "curl -u bob:[redacted] https://h",
        "curl --user 'bob:in v3nted' h": "curl --user 'bob:[redacted]' h",
        "sshpass -p inv3nted ssh h && sshpass -pinv3nted ssh h":
            "sshpass -p [redacted] ssh h && sshpass -p[redacted] ssh h",
        "openssl enc -pass pass:inv3nted -passin pass:x2": "openssl enc -pass [redacted] -passin [redacted]",
        "tool -p inv3nted -password inv3nted --api_key k1 --api_key=k2 --auth a1":
            "tool -p [redacted] -password [redacted] --api_key [redacted] --api_key=[redacted] --auth [redacted]",
        # (d) JSON secret keys, quoted, bare, and escaped inside a double-quoted argument
        """curl -d '{"password":"inv3nted","api_key": "k1","apikey":k2,"auth":true,"name":"x"}' h""":
            """curl -d '{"password":"[redacted]","api_key": "[redacted]","apikey":[redacted],"auth":[redacted],"""
            """"name":"x"}' h""",
        'curl -d "{\\"secret\\": \\"inv3nted\\"}" h': 'curl -d "{\\"secret\\": \\"[redacted]\\"}" h',
        # (e) a URL password holding @ or /, and a token as the whole userinfo
        "curl https://bob:ab@inv3nted@h/ https://bob:a/inv3nted@h/":
            "curl https://bob:[redacted]@h/ https://bob:[redacted]@h/",
        "git clone https://Inv3ntedT0ken@github.com/x/y": "git clone https://[redacted]@github.com/x/y",
        # (f) names without the secret words
        "PGPASS=x1 SESSIONID=x2 DB_PASS=x3 curl 'https://h/x?sig=x4&X-Amz-Signature=x5' -b connect.sid=x6":
            "PGPASS=[redacted] SESSIONID=[redacted] DB_PASS=[redacted] curl "
            "'https://h/x?sig=[redacted]&X-Amz-Signature=[redacted]' -b connect.sid=[redacted]",
        # key: a name ending in KEY, or holding API_KEY, ACCESS_KEY, PRIVATE_KEY or SECRET_KEY
        "KEY=k1 SSH_KEY=k2 tls-key=k3 OPENAI_APIKEY=k4 AWS_ACCESS_KEY_ID=k5 PRIVATE_KEY_PEM=k6 SECRET_KEY_BASE=k7 x":
            "KEY=[redacted] SSH_KEY=[redacted] tls-key=[redacted] OPENAI_APIKEY=[redacted] AWS_ACCESS_KEY_ID=[redacted] "
            "PRIVATE_KEY_PEM=[redacted] SECRET_KEY_BASE=[redacted] x",
        # (g) more token shapes, and tokens glued after letters or digits
        "echo ASIA" + "G" * 16 + " glpat-" + "h" * 20 + " eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.c2ln X=abcghp_" + "B" * 36
        + " foosk-" + "c" * 30: "echo [redacted] [redacted] [redacted] X=abc[redacted] foo[redacted]",
    }
    UNCHANGED = ["mysql -u root -p db", "cp -pr a b", "mkdir -p x", "npx jest src/keyboard.test.ts",
                 "pytest -k test_auth", "gate run --remote auto --wait 'npm test'", "cd ~/desk-something-long-name",
                 "git push origin HEAD:refs/heads/x", "python3 -m unittest tests.test_resource_gate", "",
                 "ssh -p 2222 h", "docker run -p 8080:80 -u 1000:1000 img", "git clone https://git@example.com/x",
                 "curl http://localhost:8080/@scope/pkg", "mysql -u root -p db", "bash -c 'mkdir -p out'",
                 "git add -p", "pytest -p no:cacheprovider", "echo design=a assign=b passthrough=c",
                 "KEYBOARD=us MONKEY=1 CACHE_KEY_PREFIX=v1 keymap=dvorak make --sort-keys=name"]

    def test_secret_values_are_redacted_and_the_rest_kept(self):
        for command, redacted in self.CASES.items():
            with self.subTest(command=command):
                self.assertEqual(cleanup.redact(command), redacted)
                self.assertEqual(cleanup.redact(redacted), redacted)

    def test_commands_without_secrets_are_unchanged(self):
        for command in [*self.UNCHANGED, *ClassifyTest.CASES]:
            with self.subTest(command=command):
                self.assertEqual(cleanup.redact(command), command)

    def test_the_round_two_shapes_that_are_cheap_to_catch(self):
        cases = {
            "MY_SECRET=$(echo a b inv3nted) make": "MY_SECRET=[redacted] make",
            "MY_SECRET=x$(printf inv3nted)y make": "MY_SECRET=[redacted] make",
            "MY_SECRET=`echo a inv3nted` make": "MY_SECRET=[redacted] make",
            "redis-cli -u redis://:inv3nted@h:6379": "redis-cli -u redis://:[redacted]@h:6379",
            "echo npm_" + "q" * 36 + " hf_" + "q" * 34 + " AIza" + "q" * 35 + " sk_live_" + "q" * 24
            + " xapp-1-" + "q" * 20 + " pypi-AgEI" + "q" * 50: "echo " + " ".join(["[redacted]"] * 6),
        }
        for command, redacted in cases.items():
            with self.subTest(command=command):
                self.assertEqual(cleanup.redact(command), redacted)

    def test_redaction_is_idempotent_and_bounded_in_time(self):
        # The -u forms are the round-two fuzz finds: a quote opened in the user part used to swallow more next time.
        for command in ["-u 'pass:{\"password\":$'MY_SECRET= uMY_SECRET=Authorization: ",
                        ":-u '=Authorization: $'-pX }", *SummaryTest.HARNESS_LONG.values()]:
            with self.subTest(command=command[:40]):
                started = time.monotonic()
                once = cleanup.redact(command)
                self.assertLess(time.monotonic() - started, 5)
                self.assertLessEqual(len(once), cleanup.MAX_FIELD)
                self.assertEqual(cleanup.redact(once), once)

    def test_the_memory_cleanup_script_rewrites_only_lines_with_secrets(self):
        script = CLEANUP_SCRIPT
        lines = [{"cwd": "/w", "command": "FOO_SECRET=invented-one npm test", "peak_mb": 10},
                 {"cwd": "/w", "command": "FOO_SECRET=invented-two npm test", "peak_mb": 12},
                 {"cwd": "/w", "command": "npm test", "peak_mb": 11}]
        text = "".join(json.dumps(line) + "\n" for line in lines) + "not json --token invented-three\n"
        for backup in (False, True):
            with self.subTest(backup=backup), tempfile.TemporaryDirectory() as directory:
                memory = Path(directory) / "memory.jsonl"
                memory.write_text(text)
                memory.chmod(0o644)
                done = subprocess.run([sys.executable, str(script), str(memory), *(["--backup"] if backup else [])],
                                      capture_output=True, text=True, timeout=60)
                self.assertEqual((done.returncode, done.stdout, done.stderr), (0, "3\n", ""))
                self.assertNotIn("invented", memory.read_text())
                self.assertEqual(memory.stat().st_mode & 0o777, 0o600)
                rows = memory.read_text().splitlines()
                self.assertEqual(json.loads(rows[0]), {**lines[0], "command": "FOO_SECRET=[redacted] npm test"})
                self.assertEqual(json.loads(rows[0])["command"], json.loads(rows[1])["command"])
                self.assertEqual(rows[2:], [json.dumps(lines[2]), "not json --token [redacted]"])
                kept = sorted(Path(directory).glob("memory.jsonl.bak-*"))
                self.assertEqual(len(kept), int(backup))
                for path in kept:
                    self.assertEqual((path.read_text(), path.stat().st_mode & 0o777), (text, 0o600))
                again = subprocess.run([sys.executable, str(script), str(memory)], capture_output=True, text=True)
                self.assertEqual(again.stdout, "0\n")


class SummaryTest(unittest.TestCase):
    """A lease, a wait marker and `gate status` hold the command's summary, never its text."""
    EXAMPLES = {
        "npm test": "npm test",
        "cd app && pnpm --filter web run typecheck": "pnpm run typecheck",
        "CI=1 FOO_SECRET=invented sudo -u bob env -u X nice -n 5 timeout 60 python3 -m pytest -q": "python3 -m pytest",
        "git push origin main": "git push",
        "bash -lc 'MY_SECRET=invented make'": "bash -c make",
        "bash -lc 'cd x && make check'": "bash -c make check",
        "sh -c 'cat x'": "sh -c cat",
        "cargo test -p invented": "cargo test -p",
        "echo invented | docker login --password-stdin": "echo",
        "make -j8 all": "make",
        "make -j4 test": "make test",
        "gh secret set FOO --body invented": "gh",
        "MY_SECRET=$(echo invented) make test": "make test",
        "A=1;MY_SECRET=invented;make": "make",
        "/usr/local/bin/tsc -b": "tsc",
        "npm run test:unit": "npm run",
        # not installed here, or not a plain lowercase name: the program is "?"
        "invented run": "?",
        "AKIAINVENTED0EXAMPLE list": "?",
        "/opt/invented/bin/tool run": "?",
        # a wrapper option the gate does not know: its value could be taken for the program
        "env -P invented ls": "?",
        "flock lock -c 'curl -u u:invented'": "?",
        "sudo --chdir invented ls": "ls",
        "": "",
    }
    INSTALLED = {"npm", "pnpm", "python3", "git", "bash", "sh", "cat", "make", "cargo", "echo", "docker", "gh", "ls",
                 "/usr/local/bin/tsc", "curl", "bw", "mysqladmin", "redis-cli", "openssl", "ssh", "xargs", "psql"}

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.state = Path(directory.name) / "resource-gate"
        for patch in (unittest.mock.patch.object(gate, "STATE", self.state),
                      unittest.mock.patch.object(gate.shutil, "which",
                                                 lambda name: name if name in self.INSTALLED else None)):
            patch.start()
            self.addCleanup(patch.stop)

    def fingerprint(self, command: str) -> str:
        key = (self.state / "summary.key").read_bytes()
        return "fp:" + __import__("hmac").new(key, command.encode(), "sha256").hexdigest()[:10]

    S = "Zq9fakeVAL7x"  # the verifier's invented secrets, from its two round-two harnesses
    L = "q" * 20
    HARNESS_ONE = {
        "env upper": f"MY_SECRET={S} make test",
        "env lower": f"my_secret={S} make",
        "env mixed": f"Api_Token={S} npm test",
        "export": f"export DB_PASSWORD={S}; npm test",
        "env VAR=": f"env GITHUB_TOKEN={S} pytest",
        "PASS (no word)": f"PGPASS={S} psql",
        "PGPASSWORD": f"PGPASSWORD={S} psql",
        "APIKEY": f"OPENAI_APIKEY={S} x",
        "PRIVATE_KEY": f"PRIVATE_KEY={S} x",
        "DSN": f"DATABASE_URL=postgres://u:{S}@h/db x",
        "SESSION": f"SESSIONID={S} curl",
        "dq spaces": f'MY_SECRET="a b {S}" make',
        "sq spaces": f"MY_SECRET='a b {S}' make",
        "dq escaped quote": f'MY_SECRET="a\\" {S}" make',
        "ansi-c": f"MY_SECRET=$'a b {S}' make",
        "concat quote": f"MY_SECRET=ab'c d'{S} make",
        "flag=": f"tool --api-key={S}",
        "flag sp": f"tool --api-key {S}",
        "flag token sp": f"gh --token {S}",
        "flag password sq": f"tool --password 'a b {S}'",
        "flag -p short": f"tool -p {S}",
        "flag single-dash": f"tool -password {S}",
        "flag --pass": f"openssl --pass {S}",
        "openssl pass:": f"openssl enc -pass pass:{S}",
        "flag --secret-key": f"aws --secret-key {S}",
        "flag --secret_access_key=": f"x --secret_access_key={S}",
        "flag underscore sp": f"x --api_key {S}",
        "flag --auth": f"x --auth {S}",
        "curl -u": f"curl -u user:{S} https://h",
        "curl -H auth": f"curl -H 'Authorization: token {S}' https://h",
        "curl -H bearer": f'curl -H "Authorization: Bearer {S}" https://h',
        "curl -H x-api-key": f"curl -H 'X-Api-Key: {S}' https://h",
        "url user:pass": f"git clone https://bob:{S}@github.com/x/y",
        "url token only": f"git clone https://{S}@github.com/x/y",
        "url x-access-token": f"git push https://x-access-token:{S}@github.com/x/y",
        "url pass with @": f"curl https://bob:ab@{S}@h/",
        "url pass with /": f"curl https://bob:a/{S}@h/",
        "url query token": f"curl 'https://h/x?access_token={S}&a=1'",
        "url query sig": f"curl 'https://h/x?sig={S}'",
        "ghp in string": f"echo prefix_ghp_{'A'*36}_suffix",
        "ghp mid": f"X=abcghp_{'B'*36}",
        "sk- in word": f"echo foosk-{'c'*30}",
        "sk-proj": f"echo sk-proj-{'d'*40}",
        "sk-ant": f"echo sk-ant-api03-{'e'*40}",
        "AKIA": f"echo AKIA{'F'*16}",
        "ASIA": f"echo ASIA{'G'*16}",
        "glpat": f"echo glpat-{'h'*20}",
        "xoxb": f"echo xoxb-{'1'*10}-{'j'*10}",
        "jwt": "echo eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.Zq9fakeVAL7xsig",
        "heredoc": f"cat <<EOF > .env\nMY_SECRET={S}\nEOF\nmake",
        "heredoc bare": f"psql <<EOF\nALTER USER x PASSWORD '{S}';\nEOF",
        "bash -c sq": f"bash -c 'MY_SECRET={S} make test'",
        "bash -c dq": f'bash -c "export API_TOKEN={S}; make"',
        "bash -c flag": f"bash -c 'tool --token {S}'",
        "json arg": f"""curl -d '{{"password":"{S}"}}' https://h""",
        "json spaced": f"""curl -d '{{"api_key": "{S}"}}' https://h""",
        "yaml colon": f"echo 'password: {S}'",
        "mysql -p": f"mysql -uroot -p{S} db",
        "sshpass": f"sshpass -p {S} ssh h",
        "docker -e": f"docker run -e API_TOKEN={S} img",
        "kv sep": f"helm --set db.password={S}",
        "gh secret set": f"gh secret set FOO --body {S}",
        "echo pipe": f"echo {S} | docker login --password-stdin",
        "no-space semicolon": f"A=1;MY_SECRET={S};make",
    }
    HARNESS_TWO = {
        # shell words
        "$(...) spaces": f"MY_SECRET=$(echo a b {S}) make",
        "$(...) nospace": f"MY_SECRET=$(printf {S}) make",
        "backtick spaces": f"MY_SECRET=`echo a {S}` make",
        "backslash-space": f"MY_SECRET=a\\ b\\ {S} make",
        "nested dq in sq": f"bash -c 'MY_SECRET=\"a b {S}\" make'",
        "nested sq in dq": f"bash -c \"MY_SECRET='a b {S}' make\"",
        "escaped dq in dq": f"sh -c \"MY_SECRET=\\\"a b {S}\\\" make\"",
        "ansi-c esc quote": f"MY_SECRET=$'a\\' b {S}' make",
        "sq-close trick": f"bash -c 'MY_SECRET='\"'\"'a b {S}'\"'\"' make'",
        "${VAR:-default}": f"MY_SECRET=${{X:-{S}}} make",
        "brace ${..} space": f"MY_SECRET=\"${{X:-a b}} {S}\" make",
        # narrowed key rule (should redact)
        "PASSPHRASE env": f"GPG_PASSPHRASE={S} gpg",
        "--passphrase flag": f"gpg --passphrase {S} -d f",
        "KEY_ mid name": f"SIGNING_KEY_PEM={S} x",
        "APP_KEY_BASE64": f"APP_KEY_BASE64={S} x",
        "PASS_ mid": f"DB_PASS_PLAIN={S} x",
        "camel dbPassword=": f"x dbPassword={S}",
        "SSH_KEY tail": f"SSH_KEY={S} x",
        # JSON
        "json nested obj": f"""curl -d '{{"auth":{{"token":"{S}"}}}}' h""",
        "json array": f"""curl -d '{{"credentials":["a","{S}"]}}' h""",
        "json passphrase": f"""curl -d '{{"passphrase":"{S}"}}' h""",
        "json esc in dq arg": f'curl -d "{{\\"password\\":\\"a\\\\\\"b {S}\\"}}" h',
        "json sq inside": f"""curl -d '{{"password":"it'\\''s {S}"}}' h""",
        "json unicode key": f"""curl -d '{{"pass\\u0077ord":"{S}"}}' h""",
        "json clientSecret": f"""curl -d '{{"clientSecret":"{S}"}}' h""",
        # URL userinfo
        "redis empty user": f"redis-cli -u redis://:{S}@h:6379",
        "url %40 in pass": f"curl https://bob:a%40{S}@h/",
        "url lowercase token": f"git clone https://{S.lower()}@github.com/x/y",
        "url user:pass:port": f"psql postgres://u:{S}@h:5432/db",
        "url in json": f"""x '{{"url":"https://u:{S}@h"}}'""",
        "url no scheme": f"git clone bob:{S}@github.com:x/y",
        # token prefixes
        "npm_": f"echo npm_{'q'*36}",
        "hf_": f"echo hf_{'q'*34}",
        "AIza": f"echo AIza{'q'*35}",
        "sk_live_": f"echo sk_live_{'q'*24}",
        "xapp-": f"echo xapp-1-{'q'*20}",
        "pypi-": f"echo pypi-AgEI{'q'*50}",
        "ghp_ word start": f"echo ghp_{'q'*36}",
        "ghs_ in word": f"echo foo/ghs_{'q'*36}/bar",
        "xoxp in word": f"echo abcxoxp-{'q'*20}",
        "glpat glued": f"echo zglpat-{'q'*20}",
        "Basic b64": f"curl -H 'Authorization: Basic {S}=' h",
        "token: no space hdr": f"curl -H 'X-Auth-Token:{S}' h",
        "-p long cmd name": f"sshpass -p{S} ssh h",
        "--password=": f"x --password={S}",
        "-P upper": f"x -P {S}",
        # long
        "long 10K prefix": "x "*5000 + f"MY_SECRET={S}",
        "long value": f"MY_SECRET={S}" + "y"*10000,
    }
    HARNESS_LONG = {
        "many NAME=": "X_TOKEN=a " * 1000, "many -p": "tool -p a " * 1100, "many --token": "--token a " * 1000,
        "many sk-": "sk-" * 3400, "a-a- run": "a-" * 5000 + ":", "scheme run": "a+" * 5000 + "://x",
        "url no @": "https://a:" + "b" * 10000, "dq unterminated": 'X="' + "\\a" * 5000, "json key run": '"' + "a." * 5000 + "token",
        "quotes many": "'a' " * 2500 + "X_TOKEN=v", "nested $'": "$'" * 5000, "bearer run": "Bearer " * 1400,
        "json many": '{"token":"a",' * 800, "url many": "https://u:p@h " * 800, "pass: many": "pass:a " * 1400,
        "header many": "auth: x " * 1250, "-u many": "-u a:b " * 1400, "AKIA run": "AKIA" * 2500,
    }

    W = "hunterhorse"  # round three: a lowercase word that passed a shape check
    HARNESS_THREE = {
        "program=literal token": "ghp_INVENTED0123abcdXYZ --x",
        "program=AKIA": "AKIAINVENTED0EXAMPLE list",
        "abs path secret dir": "/opt/ghp_INVENTED0123abcd/bin/tool run",
        "lowercase positional": f"bw unlock {W}",
        "mysqladmin password": f"mysqladmin password {W}",
        "redis auth": f"redis-cli auth {W}",
        "openssl passwd": f"openssl passwd {W}",
        "lowercase program": f"{W} run",
        "xargs": f"xargs {W}",
        "nohup": f"nohup {W} run",
        "time": f"time {W}",
        "stdbuf -oL": f"stdbuf -oL {W}",
        "ssh host cmd": f"ssh prodhost {W}",
        "sudo --chdir": f"sudo --chdir {W} ls",
        "env -P": f"env -P {W} ls",
        "flock -c": f"flock lock -c 'curl -u u:{W}'",
        "git word": f"git {W}",
        "bash -c word": f"bash -c '{W} run'",
        "wrapped dir": f"/opt/{W}/bin/psql x",
    }

    # Runs of the harnesses' invented values; a 10-hex fingerprint holding one of these is a 1 in 10^10 chance.
    MARKERS = [S, S.lower(), "Zq9", "INVENTED", W, *(char * 10 for char in "qABcdeFGhj")]

    def test_the_summary_is_the_program_and_allowlisted_words_and_a_fingerprint(self):
        for command, words in self.EXAMPLES.items():
            with self.subTest(command=command):
                summary = gate.command_summary(command)
                self.assertEqual(summary, f"{words} {self.fingerprint(command)}".strip())

    def test_runs_that_differ_only_in_a_secret_share_the_words_not_the_fingerprint(self):
        one, two = (gate.command_summary(f"FOO_SECRET={value} npm test") for value in ("invented-1", "invented-2"))
        self.assertEqual((one.split()[:2], two.split()[:2]), (["npm", "test"], ["npm", "test"]))
        self.assertNotEqual(one, two)

    def test_the_fingerprint_key_is_private_to_this_machine(self):
        command = "MY_SECRET=invented npm test"
        first = gate.command_summary(command)
        key = self.state / "summary.key"
        self.assertEqual((len(key.read_bytes()), key.stat().st_mode & 0o777), (32, 0o600))
        self.assertEqual(gate.command_summary(command), first)
        self.assertEqual(sorted(path.name for path in self.state.iterdir()), ["summary.key"])
        key.write_bytes(os.urandom(32))  # another machine's key: the same line has another fingerprint
        self.assertNotEqual(gate.command_summary(command), first)
        self.assertNotIn(__import__("hashlib").sha256(command.encode()).hexdigest()[:10], first)

    def test_nested_substitutions_take_linear_time(self):
        command = "X=" + "$(echo " * 20000 + ")" * 20000 + " npm test"
        started = time.monotonic()
        self.assertEqual(gate.command_summary(command).split()[:2], ["npm", "test"])
        self.assertLess(time.monotonic() - started, 2)

    def test_the_busiest_processes_show_their_summary_not_their_arguments(self):
        ps = (f"  4242 99.0 sh -c GH_TOKEN=ghp_INVENTEDinvented0123; while :; do :; done\n"
              f"  4343 75.0 /opt/{self.S}/bin/tool --token {self.S}\n")
        with unittest.mock.patch.object(gate.subprocess, "check_output", return_value=ps):
            lines = gate.busiest()
        self.assertEqual(len(lines), 2)
        self.assertRegex(lines[0], r"pid 4242 .* sh -c$")
        self.assertRegex(lines[1], r"pid 4343 .* \?$")
        for line in lines:
            self.assertNotIn("INVENTED", line)
            self.assertNotIn(self.S, line)

    def test_no_invented_secret_from_the_harnesses_reaches_a_stored_record(self):
        cases = {**self.HARNESS_ONE, **self.HARNESS_TWO, **self.HARNESS_LONG, **self.HARNESS_THREE}
        self.assertEqual(len(cases), 64 + 48 + 18 + len(self.HARNESS_THREE))
        with tempfile.TemporaryDirectory() as root:
            for name, command in cases.items():
                with self.subTest(case=name):
                    stored = []
                    for remote in (False, True):
                        with unittest.mock.patch.dict(os.environ):
                            os.environ.pop("GATE_REMOTE_COMMAND", None)
                            if remote:  # the remote side's lease: the command arrives in the environment
                                os.environ["GATE_REMOTE_COMMAND"] = command
                            record = gate.lease_record("heavy", "n", "true" if remote else command, slot=1)
                        self.assertEqual(record["command"], gate.command_summary(command))
                        marker = Path(root) / "wait-1.json"
                        gate.write_json(marker, {**record, "pool": "wait:heavy"})
                        stored += [marker.read_text(), *gate.holder_lines([record], gate.DEFAULTS)]
                    for text in stored:
                        for secret in self.MARKERS:
                            self.assertNotIn(secret, text)


class WaitSettingsTest(unittest.TestCase):
    """wait_poll_s and stale_wait_s: positive numbers, the poll below the stale limit; else the defaults."""

    def settings_from(self, values):
        with tempfile.TemporaryDirectory() as root:
            (Path(root) / "config.json").write_text(json.dumps(values))
            with unittest.mock.patch.object(gate, "CONFIG", Path(root)), \
                    unittest.mock.patch("sys.stderr", new_callable=__import__("io").StringIO) as err:
                cfg = gate.settings()
        return (cfg["wait_poll_s"], cfg["stale_wait_s"]), err.getvalue()

    def test_good_values_are_kept_quietly(self):
        self.assertEqual(self.settings_from({"wait_poll_s": 0.2, "stale_wait_s": 3}), ((0.2, 3), ""))

    def test_bad_values_fall_back_to_the_defaults_with_a_warning(self):
        defaults = (gate.DEFAULTS["wait_poll_s"], gate.DEFAULTS["stale_wait_s"])
        for values in ({"wait_poll_s": 0}, {"stale_wait_s": -1}, {"wait_poll_s": "5"}, {"wait_poll_s": True},
                       {"wait_poll_s": 60, "stale_wait_s": 30}, {"wait_poll_s": 10, "stale_wait_s": 10},
                       {"stale_wait_s": float("nan")}, {"wait_poll_s": None}):
            with self.subTest(values=values):
                got, warning = self.settings_from(values)
                self.assertEqual(got, defaults)
                self.assertIn("gate: wait_poll_s", warning)


class PressureSettingsTest(unittest.TestCase):
    """cpu_pressure_pct, spawn_pressure_pct and spawn_pressure_spike_pct: a finite number, else the default."""

    def test_a_bad_type_falls_back_to_the_default_with_a_warning(self):
        snap = {"cpu_pressure_pct": 50.0, "cpu_pressure_avg60_pct": 50.0, "load1": 0.0, "mem_available_pct": 50.0,
                "disk_used_pct": 10.0}
        for key in ("cpu_pressure_pct", "spawn_pressure_pct", "spawn_pressure_spike_pct"):
            for value in ("60", None, True, [60], float("nan"), float("inf")):
                with self.subTest(key=key, value=value), tempfile.TemporaryDirectory() as root:
                    (Path(root) / "config.json").write_text(json.dumps({key: value}))
                    with unittest.mock.patch.object(gate, "CONFIG", Path(root)), \
                            unittest.mock.patch("sys.stderr", new_callable=io.StringIO) as err:
                        cfg = gate.settings()
                        gate.overloads(snap, cfg, "spawn")
                        gate.overloads(snap, cfg, "heavy")
                    self.assertEqual(cfg[key], gate.DEFAULTS[key])
                    self.assertIn(f"gate: {key} {value!r}", err.getvalue())

    def test_a_percentage_out_of_range_falls_back_to_the_default_with_a_warning(self):
        for key in ("cpu_pressure_pct", "spawn_pressure_pct", "spawn_pressure_spike_pct"):
            for value in (0, -1, 100.5, 500):
                with self.subTest(key=key, value=value), tempfile.TemporaryDirectory() as root:
                    (Path(root) / "config.json").write_text(json.dumps({key: value}))
                    with unittest.mock.patch.object(gate, "CONFIG", Path(root)), \
                            unittest.mock.patch("sys.stderr", new_callable=io.StringIO) as err:
                        cfg = gate.settings()
                    self.assertEqual(cfg[key], gate.DEFAULTS[key])
                    self.assertIn(f"gate: {key} {value!r}", err.getvalue())
                    self.assertIn("above 0 and at most 100", err.getvalue())

    def test_numbers_in_range_are_kept_quietly(self):
        with tempfile.TemporaryDirectory() as root:
            (Path(root) / "config.json").write_text(json.dumps({"cpu_pressure_pct": 0.5, "spawn_pressure_pct": 100,
                                                                "spawn_pressure_spike_pct": 90.5}))
            with unittest.mock.patch.object(gate, "CONFIG", Path(root)), \
                    unittest.mock.patch("sys.stderr", new_callable=io.StringIO) as err:
                cfg = gate.settings()
        self.assertEqual((cfg["cpu_pressure_pct"], cfg["spawn_pressure_pct"], cfg["spawn_pressure_spike_pct"]),
                         (0.5, 100, 90.5))
        self.assertEqual(err.getvalue(), "")


class PrefilterTest(unittest.TestCase):
    def test_prefilter_lets_every_gated_command_reach_python(self):
        with tempfile.TemporaryDirectory() as directory:
            hook = Path(directory) / "hook"
            hook.write_text(gate.hook_script("echo reached"))
            hook.chmod(0o755)
            for command, expected in ClassifyTest.CASES.items():
                call = json.dumps({"tool_input": {"command": command}})
                out = subprocess.run([str(hook)], input=call, capture_output=True, text=True).stdout
                if expected not in (None, "gated"):
                    self.assertIn("reached", out, command)
            quiet = subprocess.run([str(hook)], input='{"tool_input":{"command":"git status"}}',
                                   capture_output=True, text=True).stdout
            self.assertEqual(quiet, "")


class GateProcessTest(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        root = Path(self.directory.name)
        self.env = {**os.environ, "XDG_STATE_HOME": str(root / "state"), "XDG_CONFIG_HOME": str(root / "config"),
                    "HC_TERMINAL_ID": "t9z"}
        self.env.pop("GATE_LEASE", None)
        self.config = root / "config/resource-gate"
        self.config.mkdir(parents=True)
        self.limits(RELAXED, heavy_slots=1)

    def tearDown(self):
        self.directory.cleanup()

    def limits(self, values, **extra):
        (self.config / "config.json").write_text(json.dumps({**FAST_WAITS, **values, **extra}))

    def gate(self, *args, stdin=None):
        return subprocess.run([sys.executable, str(GATE), *args], env=self.env, input=stdin,
                              capture_output=True, text=True, timeout=60)

    def hook(self, command):
        result = self.gate("hook", stdin=json.dumps({"tool_name": "Bash", "tool_input": {"command": command}}))
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)["hookSpecificOutput"] if result.stdout.strip() else None

    def hold_slot(self, seconds="30"):
        holder = subprocess.Popen([sys.executable, str(GATE), "run", "--name", "holder", "--", "sleep", seconds],
                                  env=self.env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        deadline = time.time() + 10
        while "holder" not in self.gate("status").stdout:
            self.assertLess(time.time(), deadline, "holder never appeared in status")
            time.sleep(0.1)
        return holder

    def capacity_launch(self):
        # No arbitrary executable can be passed to launch-spawn. Stand in for the
        # installed Herdr client, which announces that a launch is in flight.
        home = Path(self.directory.name) / "home"
        hc = home / ".local/bin/hc"
        hc.parent.mkdir(parents=True)
        hc.write_text('#!/bin/sh\nprintf "%s\\n" "$@"\ncase "$*" in *hold-start*) read -r x;; esac\n')
        hc.chmod(0o755)
        self.env["HOME"] = str(home)
        return ("launch-spawn", "--name", "child", "--cwd", str(home), "--", "claude")

    def test_a_lease_records_the_commands_summary_not_its_text(self):
        lease = 'cat "$XDG_STATE_HOME/resource-gate/heavy-1.json"'
        command = f"FOO_SECRET=invented-one sh -c '{lease}'"
        shown = self.gate("run", "--", command)
        self.assertEqual(shown.returncode, 0, shown.stderr)
        self.assertNotIn("invented", shown.stdout)
        with unittest.mock.patch.object(gate, "STATE", Path(self.env["XDG_STATE_HOME"]) / "resource-gate"):
            self.assertEqual(json.loads(shown.stdout)["command"], gate.command_summary(command))
        self.assertRegex(json.loads(shown.stdout)["command"], r"^sh -c cat fp:[0-9a-f]{10}$")

    def test_capacity_launch_ignores_heavy_slots_but_refuses_host_pressure(self):
        launch = self.capacity_launch()
        holder = self.hold_slot()
        try:
            allowed = self.gate(*launch, "Do work")
            self.assertEqual(allowed.returncode, 0, allowed.stderr)
            self.assertEqual(allowed.stdout.splitlines(),
                             ["run", "--bg", "--json", "--name", "child", "--cwd", self.env["HOME"],
                              "--label", "spawned-by=t9z", "--no-parent", "claude", "Do work"])
            for limits, reason in (({"min_mem_available_pct": 101}, "memory"),
                                   ({"max_disk_used_pct": -1}, "disk"), (OVERLOADED, "spawn")):
                self.limits({**RELAXED, **limits})
                refused = self.gate(*launch, "Do work")
                self.assertEqual((refused.returncode, refused.stdout), (gate.REFUSED, ""))
                self.assertIn(reason, refused.stderr)
            self.assertIn("holder", self.gate("status").stdout)
        finally:
            holder.terminate()
            holder.communicate(timeout=10)

    def test_capacity_launch_refuses_concurrent_launch_then_releases_lock(self):
        launch = self.capacity_launch()
        with subprocess.Popen([sys.executable, str(GATE), *launch, "hold-start"], env=self.env,
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as starting:
            try:
                self.assertEqual(starting.stdout.readline(), "run\n")
                refused = self.gate(*launch, "Do other work")
                self.assertEqual((refused.returncode, refused.stdout), (gate.REFUSED, ""))
                self.assertIn("another terminal is starting", refused.stderr)
            finally:
                starting.stdin.close()
                starting.wait(timeout=10)
        allowed = self.gate(*launch, "Retry")
        self.assertEqual(allowed.returncode, 0, allowed.stderr)

    def test_capacity_launch_rejects_other_commands_and_fails_when_off(self):
        launch = self.capacity_launch()
        for invalid in ((*launch[:-1], "sh", "Run this"), (*launch, "--on=mmc-bot")):
            refused = self.gate(*invalid)
            self.assertNotEqual(refused.returncode, 0)
            self.assertEqual(refused.stdout, "")
        self.assertEqual(self.gate("off", "test").returncode, 0)
        refused = self.gate(*launch, "Do work")
        self.assertEqual((refused.returncode, refused.stdout), (gate.REFUSED, ""))
        self.assertIn("resource admission is off", refused.stderr)

    def metrics(self) -> list[dict]:
        state = Path(self.env["XDG_STATE_HOME"]) / "resource-gate"
        return [json.loads(line) for path in sorted(state.glob("metrics-*.jsonl"))
                for line in path.read_text().splitlines()]

    def test_runs_log_admission_and_end_with_a_fingerprint_not_the_command(self):
        home = Path(self.directory.name) / "home"  # an hc that knows t9z's labels, never the live server
        hc = home / ".local/bin/hc"
        hc.parent.mkdir(parents=True)
        hc.write_text('#!/bin/sh\n[ "$1 $2" = "get t9z" ] && echo \'{"labels": {"desk": "/x/desks/demo", '
                      '"role": "verifier", "item": "abcd"}}\'\n')
        hc.chmod(0o755)
        self.env["HOME"] = str(home)
        command = "FOO_SECRET=invented-two sh -c 'exit 3'"
        self.assertEqual(self.gate("run", "--", command).returncode, 3)
        holder = self.hold_slot()
        try:
            self.assertEqual(self.gate("run", "--", command).returncode, gate.REFUSED)
            self.assertEqual(self.gate("run", "--wait", "--max-wait", "0.5", "--", command).returncode, gate.REFUSED)
        finally:
            holder.terminate()
            holder.communicate(timeout=10)
        events = self.metrics()
        self.assertNotIn("invented", json.dumps(events))
        self.assertNotIn("FOO_SECRET", json.dumps(events))
        mine = [e for e in events if e.get("fp") or e["ev"] == "end"]
        admit, end = mine[0], mine[1]
        self.assertEqual({k: admit[k] for k in ("ev", "pool", "outcome", "reasons", "slots_used", "slots_total",
                                                "term", "desk", "role", "item")},
                         {"ev": "admit", "pool": "heavy", "outcome": "admitted", "reasons": [], "slots_used": 1,
                          "slots_total": 1, "term": "t9z", "desk": "demo", "role": "verifier", "item": "abcd"})
        with unittest.mock.patch.object(gate, "STATE", Path(self.env["XDG_STATE_HOME"]) / "resource-gate"):
            self.assertEqual(admit["fp"], gate.command_fingerprint(command))
        for key in ("psi_some_avg10", "psi_some_avg60", "load1", "mem_avail_pct", "waiters", "wait_s"):
            self.assertIn(key, admit)
        self.assertEqual({k: end[k] for k in ("ev", "run_id", "placement", "exit", "oom")},
                         {"ev": "end", "run_id": admit["run_id"], "placement": "local", "exit": 3, "oom": 0})
        self.assertGreaterEqual(end["mem_peak_mb"], 0)
        refused = [e for e in events if e["ev"] == "admit" and e.get("fp") == admit["fp"]][1:]
        self.assertEqual([(e["outcome"], e["reasons"]) for e in refused],
                         [("refused", ["slots_full"]), ("gave_up", ["slots_full"])])
        self.assertGreaterEqual(refused[1]["wait_s"], 0.5)

    def test_spawn_checks_and_launches_log_each_attempt(self):
        launch = self.capacity_launch()  # its fake hc also keeps these checks off the live server
        self.limits(OVERLOADED)
        for _ in range(2):
            self.assertEqual(self.gate("check", "spawn", "--attempt-of", "lead:item-1").returncode, gate.REFUSED)
        self.limits(RELAXED)
        self.assertEqual(self.gate("check", "spawn", "--attempt-of", "lead:item-1").returncode, 0)
        self.assertEqual(self.gate("check", "spawn").returncode, 0)
        self.assertNotEqual(self.gate("check", "spawn", "--attempt-of", "../x").returncode, 0)
        self.assertEqual(self.gate("launch-spawn", "--attempt-of", "w2", *launch[1:], "Do work").returncode, 0)
        self.gate("off", "test")
        self.assertEqual(self.gate("launch-spawn", "--attempt-of", "w2", *launch[1:], "Do work").returncode,
                         gate.REFUSED)
        self.gate("on")
        self.assertNotEqual(self.gate("launch-spawn", "--attempt-of", "w2", "--name", "bad name", "--cwd",
                                      self.env["HOME"], "claude", "x").returncode, 0)
        spawns = [e for e in self.metrics() if e["ev"] == "spawn"]
        self.assertEqual([(e["outcome"], e["attempt"]) for e in spawns],
                         [("refused_memory", 1), ("refused_memory", 2), ("started", 3), ("started", 1),
                          ("started", 1), ("off", 2), ("error", 3)])
        self.assertGreater(spawns[2]["since_first_s"], 0)
        self.assertEqual(spawns[3]["since_first_s"], 0)
        for event in spawns:
            self.assertTrue({"psi_some_avg10", "psi_some_avg60", "live_sessions"} <= set(event))

    def slow_hc(self, seconds: int):
        """A fake hc whose `ls` and `get` take this long; every call is appended to hc.calls."""
        launch = self.capacity_launch()
        calls = Path(self.env["HOME"]) / "hc.calls"
        (Path(self.env["HOME"]) / ".local/bin/hc").write_text(
            f'#!/bin/sh\necho "$*" >> "{calls}"\n'
            f'case "$1" in ls|get) exec sleep {seconds};; run) printf "%s\\n" "$@";; esac\n')
        return launch, calls

    def test_a_held_attempt_lock_never_holds_up_a_spawn_check(self):
        state = Path(self.env["XDG_STATE_HOME"]) / "resource-gate/spawn-attempts"
        state.mkdir(parents=True)
        with (state / ".lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            began = time.monotonic()
            checked = subprocess.run([sys.executable, str(GATE), "check", "spawn", "--attempt-of", "w5"],
                                     env=self.env, capture_output=True, text=True, timeout=20)
            self.assertLess(time.monotonic() - began, 10)
        self.assertEqual(checked.returncode, 0, checked.stderr)
        [event] = [e for e in self.metrics() if e["ev"] == "spawn"]
        self.assertEqual((event["outcome"], event["attempt"], event["since_first_s"]), ("started", None, None))

    def test_spawn_metrics_ask_hc_once_briefly_and_after_the_start_lock(self):
        launch, calls = self.slow_hc(30)
        began = time.monotonic()
        first = subprocess.Popen([sys.executable, str(GATE), *launch, "Do work"], env=self.env,
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            deadline = time.time() + 10
            while not (calls.exists() and any(line.startswith(("ls", "get")) for line in calls.read_text().splitlines())):
                self.assertLess(time.time(), deadline, "the first launch never logged its spawn")
                time.sleep(0.05)
            second = self.gate(*launch, "Other work")  # the first is now writing its metrics
            self.assertEqual(second.returncode, 0, second.stderr)
            first.communicate(timeout=20)
        finally:
            first.kill()
        self.assertEqual(first.returncode, 0)
        self.assertLess(time.monotonic() - began, 15)  # each hc call gives up after 2 s, not 30
        metric_calls = [line for line in calls.read_text().splitlines() if not line.startswith("run")]
        self.assertEqual(sorted(metric_calls), sorted(["ls --json", "get t9z --json"] * 2))
        self.assertEqual([(e["outcome"], e["live_sessions"]) for e in self.metrics() if e["ev"] == "spawn"],
                         [("started", None)] * 2)

    def test_a_metrics_failure_never_changes_a_spawn_exit_code(self):
        launch = self.capacity_launch()
        state = Path(self.env["XDG_STATE_HOME"]) / "resource-gate"
        state.mkdir(parents=True)
        (state / "spawn-attempts").write_text("in the way")  # the attempt counter cannot be written
        self.limits(OVERLOADED)
        refused = self.gate("check", "spawn", "--attempt-of", "w3")
        self.assertEqual(refused.returncode, gate.REFUSED, refused.stderr)
        self.assertIn("gate: could not write the metrics log", refused.stderr)
        self.limits(RELAXED)
        self.assertEqual(self.gate("check", "spawn", "--attempt-of", "w3").returncode, 0)
        started = self.gate("launch-spawn", "--attempt-of", "w3", *launch[1:], "Do work")
        self.assertEqual(started.returncode, 0, started.stderr)
        self.assertIn("gate: could not write the metrics log", started.stderr)
        if os.geteuid() != 0:  # root writes through the mode
            (state / "spawn-attempts").unlink()
            self.limits(OVERLOADED)
            state.chmod(0o500)
            try:
                refused = self.gate("check", "spawn", "--attempt-of", "w4")
            finally:
                state.chmod(0o700)
            self.assertEqual(refused.returncode, gate.REFUSED, refused.stderr)

    def test_a_concurrent_launch_logs_the_start_lock(self):
        launch = self.capacity_launch()
        with subprocess.Popen([sys.executable, str(GATE), *launch, "hold-start"], env=self.env,
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as starting:
            try:
                self.assertEqual(starting.stdout.readline(), "run\n")
                self.assertEqual(self.gate(*launch, "Other").returncode, gate.REFUSED)
            finally:
                starting.stdin.write("started\n")  # the fake hc finishes its launch
                starting.stdin.close()
                starting.wait(timeout=10)
        self.assertEqual([e["outcome"] for e in self.metrics() if e["ev"] == "spawn"], ["start_lock", "started"])

    @unittest.skipUnless(sys.platform.startswith("linux"), "systemd user units")
    def test_install_enables_the_sample_timer_and_uninstall_disables_it(self):
        home = Path(self.directory.name) / "home"
        bin_dir = home / "bin"
        bin_dir.mkdir(parents=True)
        calls = home / "systemctl.calls"
        for tool in ("systemctl", "systemd-run"):
            (bin_dir / tool).write_text(f'#!/bin/sh\necho "{tool} $*" >> "{calls}"\n')
            (bin_dir / tool).chmod(0o755)
        self.env.update(HOME=str(home), PATH=f"{bin_dir}:{self.env['PATH']}")
        installed = self.gate("install")
        self.assertEqual(installed.returncode, 0, installed.stderr)
        units = home / ".config/systemd/user"
        timer = (units / "gate-sample.timer").read_text()
        self.assertIn("OnUnitActiveSec=60", timer)
        self.assertIn(f"{home}/.local/share/herdr-tools/resource-gate.py sample",
                      (units / "gate-sample.service").read_text())
        self.assertIn("systemctl --user enable --now gate-sample.timer", calls.read_text())
        self.assertEqual(json.loads(installed.stdout)["timer"],
                         [str(units / "gate-sample.service"), str(units / "gate-sample.timer")])
        again = self.gate("install")
        self.assertEqual(json.loads(again.stdout)["timer"], [])
        self.assertEqual(self.gate("uninstall").returncode, 0)
        self.assertIn("systemctl --user disable --now gate-sample.timer", calls.read_text())
        self.assertTrue((units / "gate-sample.timer").exists())
        sampled = self.gate("sample")
        self.assertEqual(sampled.returncode, 0, sampled.stderr)
        self.assertEqual(self.metrics()[-1]["ev"], "sample")

    def test_light_commands_pass_silently(self):
        self.limits(OVERLOADED)
        for command in ("git status", "cat x | grep y", "sed -i s/a/b/ f"):
            self.assertIsNone(self.hook(command))

    def test_unwrapped_heavy_command_is_redirected_to_gate_run(self):
        decision = self.hook("npx jest")
        self.assertEqual(decision["permissionDecision"], "deny")
        self.assertIn("gate run 'npx jest'", decision["permissionDecisionReason"])

    def test_full_slots_refuse_with_holder_and_wait_command(self):
        holder = self.hold_slot()
        try:
            refused = self.gate("run", "npm test")
            self.assertEqual(refused.returncode, gate.REFUSED)
            self.assertIn("all 1 heavy slots are in use", refused.stderr)
            self.assertIn("t9z", refused.stderr)
            self.assertIn("holder", refused.stderr)
            self.assertIn("gate run --wait 'npm test'", refused.stderr)
            self.assertIn("hc send t9z", refused.stderr)
            hooked = self.hook("npm test")
            self.assertIn("all 1 heavy slots are in use", hooked["permissionDecisionReason"])
        finally:
            holder.kill()
            holder.wait()

    def test_wait_runs_once_the_slot_frees(self):
        holder = self.hold_slot("3")
        started = time.time()
        waited = self.gate("run", "--wait", "--", "echo", "ran")
        self.assertEqual(waited.returncode, 0, waited.stderr)
        self.assertEqual(waited.stdout.strip(), "ran")
        self.assertIn("gate: waiting", waited.stderr)
        self.assertRegex(waited.stderr, r"admitted after \d+s\.")
        self.assertGreater(time.time() - started, 2)
        holder.wait()

    def waiter(self, name, log, env=None, gate_file=GATE):
        return subprocess.Popen([sys.executable, str(gate_file), "run", "--wait", "--name", name, "--",
                                 "sh", "-c", f"echo {name} >> {log}"],
                                env=env or self.env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)

    def read_until(self, process, text):
        """The waiter's stderr up to and including the line that has `text`; the waiter is killed after 60 s."""
        guard = threading.Timer(60, process.kill)
        guard.start()
        seen = ""
        try:
            while text not in seen:
                line = process.stderr.readline()
                self.assertTrue(line, f"{text!r} never came; stderr: {seen}")
                seen += line
        finally:
            guard.cancel()
        return seen

    def await_status(self, text):
        deadline = time.time() + 10
        while text not in self.gate("status").stdout:
            self.assertLess(time.time(), deadline, f"{text} never appeared in status")
            time.sleep(0.1)

    def test_nested_gate_runs_inside_its_parents_slot(self):
        started = time.time()
        nested = self.gate("run", "--", sys.executable, str(GATE), "run", "--wait", "--max-wait", "6", "--", "echo", "hi")
        self.assertEqual((nested.returncode, nested.stdout.strip()), (0, "hi"), nested.stderr)
        self.assertLess(time.time() - started, 4)

    def test_forged_lease_variable_does_not_bypass_the_gate(self):
        holder = self.hold_slot()
        try:
            forged = subprocess.run([sys.executable, str(GATE), "run", "--", "true"], capture_output=True, text=True,
                                    env={**self.env, "GATE_LEASE": f"heavy-1:{holder.pid}"}, timeout=60)
            self.assertEqual(forged.returncode, gate.REFUSED, forged.stderr)
        finally:
            holder.kill()
            holder.wait()

    def test_plain_run_is_refused_while_others_wait(self):
        # The waiter must still be queued after the holder ends: it does not look again during this test.
        self.limits(RELAXED, heavy_slots=1, wait_poll_s=60, stale_wait_s=120)
        holder = self.hold_slot()
        log = Path(self.directory.name) / "order"
        waiter = self.waiter("first", log)
        try:
            self.await_status("wait:heavy")
            holder.kill()
            holder.wait()
            refused = self.gate("run", "--", "true")
            self.assertEqual(refused.returncode, gate.REFUSED)
            self.assertIn("1 earlier request is waiting for a heavy slot", refused.stderr)
            self.assertIn("waiting for a heavy slot", self.hook("npm test")["permissionDecisionReason"])
        finally:
            waiter.kill()
            waiter.communicate()

    def test_oldest_waiter_takes_the_freed_slot(self):
        log = Path(self.directory.name) / "order"
        holder = self.hold_slot()
        older = self.waiter("older", log)
        self.await_status("older")
        newer = self.waiter("newer", log)
        self.await_status("newer")
        # Hold both waiters still while the slot frees, so they are still queued when the plain run asks.
        for process in (older, newer):
            os.kill(process.pid, signal.SIGSTOP)
        holder.terminate()
        holder.wait()
        self.assertEqual(self.gate("run", "--", "true").returncode, gate.REFUSED)
        for process in (older, newer):
            os.kill(process.pid, signal.SIGCONT)
        for process in (older, newer):
            process.communicate(timeout=60)
            self.assertEqual(process.returncode, 0)
        self.assertEqual(log.read_text().split(), ["older", "newer"])

    def test_a_stopped_waiter_does_not_hold_the_line(self):
        log = Path(self.directory.name) / "order"
        holder = self.hold_slot("2")
        stopped = self.waiter("stopped", log)
        self.await_status("wait:heavy")
        os.kill(stopped.pid, signal.SIGSTOP)
        newer = self.waiter("newer", log)
        try:
            holder.wait()
            newer.communicate(timeout=FAST_WAITS["stale_wait_s"] + 30)
            self.assertEqual((newer.returncode, log.read_text().split()), (0, ["newer"]))
        finally:
            os.kill(stopped.pid, signal.SIGCONT)
            stopped.kill()
            stopped.communicate()

    def test_waiter_keeps_its_place_across_a_gate_update(self):
        home = Path(self.directory.name) / "home"
        installed = home / ".local/share/herdr-tools/resource-gate.py"
        installed.parent.mkdir(parents=True)
        installed.write_text(GATE.read_text())
        env = {**self.env, "HOME": str(home)}
        log = Path(self.directory.name) / "order"
        holder = subprocess.Popen([sys.executable, str(installed), "run", "--name", "holder", "--", "sleep", "60"],
                                  env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.await_status("holder")
        older = self.waiter("older", log, env, installed)
        self.await_status("older")
        newer = self.waiter("newer", log, env, installed)
        self.await_status("newer")
        installed.write_text(GATE.read_text() + "\n# updated\n")
        seen = {process: self.read_until(process, "updated while waiting") for process in (older, newer)}
        holder.terminate()  # only now: each waiter has moved to the new version
        for process in (older, newer):
            _, err = process.communicate(timeout=60)
            self.assertEqual(process.returncode, 0, seen[process] + err)
            self.assertIn("updated while waiting", seen[process] + err)
        holder.wait()
        self.assertEqual(log.read_text().split(), ["older", "newer"])

    def test_timed_out_waiter_does_not_list_itself(self):
        holder = self.hold_slot()
        try:
            refused = self.gate("run", "--wait", "--max-wait", "1", "--", "true")
            self.assertEqual(refused.returncode, gate.REFUSED)
            self.assertIn("holder", refused.stderr)
            self.assertNotIn("wait:heavy", refused.stderr)
        finally:
            holder.kill()
            holder.wait()

    def test_long_holders_are_flagged(self):
        holder = self.hold_slot()
        try:
            fresh = json.loads(self.gate("status", "--json").stdout)["leases"][0]
            self.assertFalse(fresh["long"])
            self.limits(RELAXED, heavy_slots=1, long_hold_minutes=0.01)
            time.sleep(1)
            lease = json.loads(self.gate("status", "--json").stdout)["leases"][0]
            self.assertTrue(lease["long"])
            self.assertGreaterEqual(lease["age_s"], 1)
            self.assertIn("LONG", self.gate("status").stdout)
            refused = self.gate("run", "--", "true").stderr
            self.assertIn("LONG: held over 0.01m", refused)
            self.assertIn("hc send t9z", refused)
        finally:
            holder.kill()
            holder.wait()

    def test_waiter_continues_on_a_gate_updated_while_it_waits(self):
        home = Path(self.directory.name) / "home"
        installed = home / ".local/share/herdr-tools/resource-gate.py"
        installed.parent.mkdir(parents=True)
        installed.write_text(GATE.read_text())
        env = {**self.env, "HOME": str(home)}
        holder = subprocess.Popen([sys.executable, str(installed), "run", "--name", "holder", "--", "sleep", "60"],
                                  env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.await_status("holder")
        waiter = subprocess.Popen([sys.executable, str(installed), "run", "--wait", "--", "echo", "ran"],
                                  env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.await_status("wait:heavy")
        installed.write_text(GATE.read_text() + "\n# updated\n")
        seen = self.read_until(waiter, "updated while waiting")
        holder.terminate()  # only now: the waiter has moved to the new version
        out, err = waiter.communicate(timeout=60)
        err = seen + err
        holder.wait()
        self.assertEqual((waiter.returncode, out.strip()), (0, "ran"), err)
        self.assertIn("updated while waiting", err)

    def test_crashed_holder_lease_is_reclaimed(self):
        holder = self.hold_slot()
        holder.kill()
        holder.wait()
        self.assertNotIn("holder", self.gate("status").stdout)
        self.assertEqual(self.gate("run", "--", "true").returncode, 0)

    def test_overloaded_host_refuses_heavy_and_spawn_but_admits_after_recovery(self):
        self.limits(OVERLOADED)
        self.assertEqual(self.gate("run", "--", "true").returncode, gate.REFUSED)
        spawn = self.gate("check", "spawn")
        self.assertEqual(spawn.returncode, gate.REFUSED)
        self.assertIn("gate wait spawn", spawn.stdout)
        self.assertEqual(self.hook("hc run --bg claude 'task'")["permissionDecision"], "deny")
        self.limits(RELAXED)
        self.assertEqual(self.gate("check", "spawn").returncode, 0)
        self.assertIsNone(self.hook("hc run --bg claude 'task'"))

    def test_worktree_add_refused_only_when_disk_is_full(self):
        self.limits(OVERLOADED)
        self.assertIsNone(self.hook("git worktree add ../wt"))
        self.limits({**RELAXED, "max_disk_used_pct": 0})
        refused = self.hook("git worktree add ../wt")["permissionDecisionReason"]
        self.assertIn("disk", refused)
        self.assertIn("git worktree remove", refused)

    def test_run_handles_env_prefix_and_reports_signals_like_a_shell(self):
        ran = self.gate("run", "--", "GREETING=hi", "sh", "-c", "echo $GREETING")
        self.assertEqual((ran.returncode, ran.stdout.strip()), (0, "hi"))
        self.assertEqual(self.gate("run", "--", "sh", "-c", "kill -TERM $$").returncode, 128 + 15)

    def test_systemd_run_is_redirected_without_wrapping_systemd_run(self):
        reason = self.hook("systemd-run --user ./launch_full.sh")["permissionDecisionReason"]
        self.assertIn("gate job <short-name> '<job command>'", reason)
        self.assertNotIn("gate job <short-name> 'systemd-run", reason)

    def test_install_tolerates_null_hooks_and_keeps_other_hooks(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "settings.json"
            path.write_text(json.dumps({"hooks": None, "model": "x"}))
            self.assertTrue(gate.edit_hooks(path, True))
            other = {"matcher": "Write", "hooks": [{"type": "command", "command": "other-hook"}]}
            data = json.loads(path.read_text())
            data["hooks"]["PreToolUse"].insert(0, other)
            path.write_text(json.dumps(data))
            self.assertTrue(gate.edit_hooks(path, False))
            self.assertEqual(json.loads(path.read_text())["hooks"]["PreToolUse"], [other])
            self.assertEqual(json.loads(path.read_text())["model"], "x")

    def test_kill_switch_passes_everything(self):
        self.limits(OVERLOADED)
        self.gate("off", "testing")
        self.assertIsNone(self.hook("npx jest"))
        self.assertEqual(self.gate("run", "--", "true").returncode, 0)
        self.gate("on")
        self.assertEqual(self.gate("run", "--", "true").returncode, gate.REFUSED)


def psi_text(avg10: float, avg60: float, full60: float = 0.0) -> str:
    return (f"some avg10={avg10:.2f} avg60={avg60:.2f} avg300=1.00 total=123\n"
            f"full avg10=0.00 avg60={full60:.2f} avg300=0.00 total=4\n")


class SpawnPressureTest(unittest.TestCase):
    """Spawn admission reads PSI `some avg60` at 60% by default; heavy runs keep `avg10` at 40%. Fake PSI files."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(dir=os.environ.get("TMPDIR")))
        self.addCleanup(shutil.rmtree, self.root, True)
        self.files = {scope: self.root / f"{scope}.pressure" for scope in ("agents", "gate", "host")}
        patcher = unittest.mock.patch.object(gate, "PSI_FILES", self.files)
        patcher.start()
        self.addCleanup(patcher.stop)

    def reasons(self, pool: str, **config) -> list[str]:
        cfg = {**gate.DEFAULTS, "min_mem_available_pct": 0, "max_disk_used_pct": 101, **config}
        return gate.overloads(gate.snapshot(), cfg, pool)

    def test_a_short_spike_refuses_heavy_work_but_not_a_new_session(self):
        self.files["agents"].write_text(psi_text(avg10=84, avg60=48))
        self.assertEqual(self.reasons("heavy"), ["CPU pressure 84% (limit 40%)"])
        self.assertEqual(self.reasons("spawn"), [])

    def test_a_sharp_spike_refuses_a_new_session_before_avg60_rises(self):
        self.files["agents"].write_text(psi_text(avg10=85, avg60=30))
        self.assertEqual(self.reasons("spawn"), ["CPU pressure 85% (spike limit 85%)"])
        self.assertEqual(gate.reason_codes(self.reasons("spawn")), ["cpu_pressure"])
        self.assertEqual(self.reasons("spawn", spawn_pressure_spike_pct=90), [])
        self.files["agents"].write_text(psi_text(avg10=90, avg60=70))
        self.assertEqual(self.reasons("spawn"), ["CPU pressure 70% over 60 s (limit 60%)"])

    def test_sustained_pressure_refuses_a_new_session(self):
        self.files["agents"].write_text(psi_text(avg10=30, avg60=60))
        self.assertEqual(self.reasons("spawn"), ["CPU pressure 60% over 60 s (limit 60%)"])
        self.assertEqual(self.reasons("heavy"), [])

    def test_the_old_rule_is_one_setting_away(self):
        self.files["agents"].write_text(psi_text(avg10=45, avg60=20))
        self.assertEqual(self.reasons("spawn"), [])
        self.assertEqual(self.reasons("spawn", spawn_pressure_window="avg10", spawn_pressure_pct=40),
                         ["CPU pressure 45% (limit 40%)"])

    def test_without_the_agents_slice_it_reads_the_host(self):
        self.files["host"].write_text(psi_text(avg10=10, avg60=75))
        snap = gate.snapshot()
        self.assertEqual((snap["cpu_pressure_scope"], snap["cpu_pressure_avg60_pct"]), ("host", 75.0))
        self.assertEqual(len(self.reasons("spawn")), 1)

    def test_a_bad_window_falls_back_to_avg60_with_a_warning(self):
        config = self.root / "config"
        config.mkdir()
        (config / "config.json").write_text(json.dumps({"spawn_pressure_window": "avg5"}))
        with unittest.mock.patch.object(gate, "CONFIG", config), \
                unittest.mock.patch("sys.stderr", new_callable=io.StringIO) as err:
            self.assertEqual(gate.settings()["spawn_pressure_window"], "avg60")
        self.assertIn("spawn_pressure_window 'avg5'", err.getvalue())


class MetricsLogTest(unittest.TestCase):
    """The metrics log in-process: line format and limits, retention, the sample event and the aggregates."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(dir=os.environ.get("TMPDIR")))
        self.addCleanup(shutil.rmtree, self.root, True)
        self.state = self.root / "state"
        self.files = {scope: self.root / f"{scope}.pressure" for scope in ("agents", "gate", "host")}
        self.stat = self.root / "stat"
        self.sessions = [{"agent": "claude", "status": "working"}, {"agent": "codex", "status": "done"},
                         {"agent": "claude", "status": "working", "machine": "elsewhere"}]
        for target, value in (("STATE", self.state), ("PSI_FILES", self.files), ("PROC_STAT", self.stat),
                              ("SAMPLE_CPU", self.state / "sample-cpu.last"), ("_CONTEXT", {}),
                              ("agent_sessions", self.fake_sessions)):
            patcher = unittest.mock.patch.object(gate, target, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def fake_sessions(self, label=None):
        return [t for t in self.sessions if t.get("machine") in (None, gate.HOST)]

    def events(self) -> list[dict]:
        return [json.loads(line) for path in sorted(self.state.glob("metrics-*.jsonl"))
                for line in path.read_text().splitlines()]

    def test_a_spawn_refusal_names_cpu_first_then_the_first_other_reason(self):
        cpu, load = "CPU pressure 80% (limit 60%)", "load 30 on 8 CPUs (limit 16)"
        memory, disk = "memory 5% available (limit 10%)", "disk 95% used (limit 90%)"
        self.assertEqual(gate.spawn_refusal_outcome([cpu]), "refused_cpu")
        self.assertEqual(gate.spawn_refusal_outcome([load]), "refused_cpu")
        self.assertEqual(gate.spawn_refusal_outcome([memory, cpu]), "refused_cpu")
        self.assertEqual(gate.spawn_refusal_outcome([memory, load]), "refused_cpu")
        self.assertEqual(gate.spawn_refusal_outcome([memory]), "refused_memory")
        self.assertEqual(gate.spawn_refusal_outcome([memory, disk]), "refused_disk")

    def test_every_event_carries_the_common_fields_in_a_private_monthly_file(self):
        gate.log_event("admit", pool="heavy", outcome="admitted")
        [path] = self.state.glob("metrics-*.jsonl")
        self.assertEqual(path.name, time.strftime("metrics-%Y-%m.jsonl", time.gmtime()))
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        [event] = self.events()
        self.assertEqual(set(event) - {"pool", "outcome"},
                         {"v", "ts", "host", "ev", "term", "desk", "role", "item"})
        self.assertEqual((event["v"], event["ev"], event["host"]), (1, "admit", gate.HOST))
        self.assertRegex(event["ts"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")

    def test_the_terminal_labels_give_desk_role_and_item(self):
        labels = {"labels": {"desk": "/home/someone/desks/tooling", "role": "worker", "item": "tlxo"}}
        with unittest.mock.patch.dict(os.environ, {"HC_TERMINAL_ID": "t13n"}), \
                unittest.mock.patch.object(gate, "hc_json", return_value=labels) as asked:
            gate.log_event("sample")
            gate.log_event("sample")
        asked.assert_called_once_with("get", "t13n")  # once per process
        self.assertEqual({k: self.events()[0][k] for k in ("term", "desk", "role", "item")},
                         {"term": "t13n", "desk": "tooling", "role": "worker", "item": "tlxo"})

    def test_only_well_formed_labels_reach_the_log(self):
        cases = [("t13n", {"desk": "/home/someone/desks/tooling", "item": "^tlxo"},
                  {"term": "t13n", "desk": "tooling", "item": "tlxo"}),
                 ("t13n", {"desk": "/d/Bad Desk", "item": "tl xo"}, {"term": "t13n", "desk": None, "item": None}),
                 ("t13n", {"desk": "d" * 33, "item": "TLXO"}, {"term": "t13n", "desk": None, "item": None}),
                 ("t13n", {"desk": "my_desk-2", "item": "^^x"}, {"term": "t13n", "desk": "my_desk-2", "item": None}),
                 ("t13n;x", {"desk": "tooling", "item": "a"}, {"term": None, "desk": None, "item": None}),
                 ("T13N", {}, {"term": None, "desk": None, "item": None})]
        for term, labels, expected in cases:
            with self.subTest(term=term, labels=labels):
                gate._CONTEXT.clear()
                with unittest.mock.patch.dict(os.environ, {"HC_TERMINAL_ID": term}), \
                        unittest.mock.patch.object(gate, "hc_json", return_value={"labels": labels}):
                    context = gate.terminal_context()
                self.assertEqual({k: context[k] for k in expected}, expected)

    def test_a_short_write_never_leaves_a_line_without_its_newline(self):
        real, calls = os.write, []
        def short(fd, data):
            calls.append(data)
            return real(fd, data[:20] if len(calls) == 1 else data)
        with unittest.mock.patch.object(gate.os, "write", short):
            gate.log_event("sample", n=1)
        gate.log_event("sample", n=2)
        text = (self.state / time.strftime("metrics-%Y-%m.jsonl", time.gmtime())).read_text()
        self.assertTrue(text.endswith("\n"))
        self.assertEqual(json.loads(text.splitlines()[-1])["n"], 2)

    def test_a_line_stays_under_4_kb_and_whole(self):
        gate.log_event("spawn", outcome="started", live_by_role={f"r{i}": i for i in range(2000)}, attempt=3)
        [line] = (self.state / time.strftime("metrics-%Y-%m.jsonl", time.gmtime())).read_text().splitlines()
        self.assertLess(len(line.encode()) + 1, gate.METRICS_LINE_MAX)
        event = json.loads(line)
        self.assertEqual((event["truncated"], event["attempt"], "live_by_role" in event), (1, 3, False))

    def test_concurrent_writers_leave_whole_lines(self):
        script = (f"import importlib.util,sys; s=importlib.util.spec_from_file_location('g', {str(GATE)!r}); "
                  "g=importlib.util.module_from_spec(s); s.loader.exec_module(g); g._CONTEXT.update(term=None); "
                  "[g.log_event('sample', pad='x'*3000, i=i) for i in range(200)]")
        env = {**os.environ, "XDG_STATE_HOME": str(self.root / "xdg")}
        env.pop("HC_TERMINAL_ID", None)
        writers = [subprocess.Popen([sys.executable, "-c", script], env=env) for _ in range(4)]
        self.assertEqual([w.wait(timeout=60) for w in writers], [0] * 4)
        [path] = (self.root / "xdg/resource-gate").glob("metrics-*.jsonl")
        lines = path.read_text().splitlines()
        self.assertEqual(len(lines), 800)
        self.assertTrue(all(json.loads(line)["pad"] == "x" * 3000 for line in lines))

    def test_three_months_are_kept(self):
        self.state.mkdir()
        for month in ("2026-08", "2026-09", "2026-10", "2026-11"):
            (self.state / f"metrics-{month}.jsonl").write_text("")
        (self.state / "heavy-1.lock").write_text("")
        with unittest.mock.patch.object(gate.time, "time", return_value=1796515200.0):  # 2026-12-05
            gate.log_event("sample")
        self.assertEqual(sorted(p.name for p in self.state.iterdir()),
                         ["heavy-1.lock", "metrics-2026-10.jsonl", "metrics-2026-11.jsonl", "metrics-2026-12.jsonl"])

    def test_a_sample_reads_cpu_since_the_last_one_and_pressure_of_each_slice(self):
        self.files["agents"].write_text(psi_text(70, 62.5))
        self.files["gate"].write_text(psi_text(20, 11))
        self.files["host"].write_text(psi_text(75, 66, full60=3.5))
        self.stat.write_text("cpu  100 0 100 700 100 0 0 0 0 0\ncpu0 1 2 3\n")
        gate.sample(None)
        self.stat.write_text("cpu  250 0 150 900 100 0 0 100 0 0\ncpu0 1 2 3\n")  # +150 +50 +200 idle +100 steal
        gate.sample(None)
        first, second = self.events()
        self.assertEqual((first["cpu_busy_pct"], first["steal_pct"]), (None, None))
        self.assertEqual({k: second[k] for k in ("cpu_busy_pct", "steal_pct", "psi_some_avg60_app",
                                                 "psi_some_avg60_gate", "psi_some_avg60_host", "psi_full_avg60",
                                                 "sessions_working", "sessions_live", "heavy_used", "bg_used",
                                                 "waiters")},
                         {"cpu_busy_pct": 60.0, "steal_pct": 20.0, "psi_some_avg60_app": 62.5,
                          "psi_some_avg60_gate": 11.0, "psi_some_avg60_host": 66.0, "psi_full_avg60": 3.5,
                          "sessions_working": 1, "sessions_live": 2, "heavy_used": 0, "bg_used": 0, "waiters": 0})
        self.assertEqual(sorted(p.name for p in self.state.glob("*.json")), [])  # nothing leases() would read

    def test_aggregates_cover_the_window_only(self):
        now = time.time()
        stamp = lambda ago: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - ago))
        self.state.mkdir()
        rows = [
            {"ts": stamp(9 * 86400), "ev": "admit", "pool": "heavy", "outcome": "refused", "reasons": ["memory"]},
            {"ts": stamp(60), "ev": "admit", "pool": "heavy", "outcome": "admitted", "wait_s": 0, "reasons": []},
            {"ts": stamp(50), "ev": "admit", "pool": "heavy", "outcome": "admitted", "wait_s": 120,
             "reasons": ["slots_full"]},
            {"ts": stamp(40), "ev": "admit", "pool": "heavy", "outcome": "refused", "reasons": ["cpu_pressure"]},
            {"ts": stamp(30), "ev": "end", "placement": "local", "exit": 1, "run_s": 30, "cpu_s": 20, "oom": 0},
            {"ts": stamp(30), "ev": "remote", "target": "bot-a", "pick": "first_free", "path_error": "none"},
            {"ts": stamp(20), "ev": "spawn", "outcome": "refused_cpu", "attempt": 1},
            {"ts": stamp(10), "ev": "spawn", "outcome": "started", "attempt": 2, "since_first_s": 65},
        ]
        busy = [{"ts": f"2026-11-01T{h}:0{m}:00Z", "ev": "sample", "heavy_used": used, "heavy_total": 2}
                for h, m, used in ((10, 1, 2), (10, 2, 1), (11, 1, 0))]
        rows += busy  # outside the 7-day window
        self.assertEqual(gate.heavy_busy_by_hour(busy), {"2026-11-01T10": 75.0, "2026-11-01T11": 0.0})
        self.assertEqual(gate.metrics_summary(busy)["sample"]["heavy_busy_pct_hour_max"], 75.0)
        (self.state / time.strftime("metrics-%Y-%m.jsonl", time.gmtime(now))).write_text(
            "".join(json.dumps(row) + "\n" for row in rows) + "not json\n")
        out = io.StringIO()
        with unittest.mock.patch("sys.stdout", out):
            gate.metrics(argparse.Namespace(since="7d", json=True))
        found = json.loads(out.getvalue())
        self.assertEqual(found["events"], 7)
        self.assertEqual(found["admit"]["heavy"]["outcomes"], {"admitted": 2, "refused": 1})
        self.assertEqual(found["admit"]["heavy"]["wait_s"]["max"], 120)
        self.assertEqual(found["refusal_reasons"], {"cpu_pressure": 1})
        self.assertEqual((found["runs"]["placement"], found["runs"]["failed"]), ({"local": 1}, 1))
        self.assertEqual(found["spawn"]["outcomes"], {"refused_cpu": 1, "started": 1})
        self.assertEqual((found["spawn"]["retried"], found["spawn"]["since_first_s_started"]["p50"]), (1, 65))
        self.assertEqual(found["remote"]["pick"], {"first_free": 1})
        self.assertEqual(found["admit"]["heavy"]["refused_wait_s"], {"sum": 120, "n": 1})
        self.assertEqual(sum(day["events"] for day in found["by_day"].values()), 7)
        self.assertNotIn("by_day", next(iter(found["by_day"].values())))
        out = io.StringIO()
        with unittest.mock.patch("sys.stdout", out):
            gate.metrics(argparse.Namespace(since="7d", json=False))
        self.assertIn("Admission, heavy: admitted 2, refused 1", out.getvalue())

    def test_reason_codes(self):
        self.assertEqual(gate.reason_codes(["CPU pressure 50% (limit 40%)", "load 9 on 2 CPUs (limit 3)",
                                            "memory 5% available (limit 10%)", "disk 95% used (limit 90%)",
                                            "all 2 heavy slots are in use", "1 earlier request is waiting"]),
                         ["cpu_pressure", "disk", "memory", "queue_ahead", "slots_full"])


class CodexTrustTest(unittest.TestCase):
    """`gate install` records Codex's approval of the gate's own hook, so a new Codex home runs the gate at once."""

    OTHER = {"matcher": "Edit|Write", "hooks": [{"type": "command", "command": "/h/other-tool-hook", "timeout": 10}]}
    OTHER_TRUST = '[hooks.state."/elsewhere/hooks.json:pre_tool_use:0:0"]\ntrusted_hash = "sha256:other"\n'

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.home = Path(self.directory.name).resolve() / "home"
        self.codex = self.home / ".codex"
        self.codex.mkdir(parents=True)
        self.account = self.home / ".config/ai-accounts/accounts/work/codex"
        self.account.mkdir(parents=True)
        (self.home / ".config/ai-accounts/profiles").mkdir()
        (self.home / ".config/ai-accounts/profiles/work.json").write_text(json.dumps({"codex": str(self.account)}))
        self.empty_path = Path(self.directory.name) / "bin"  # no systemctl: a Linux run writes no real slices
        self.empty_path.mkdir()
        self.handler = {"type": "command", "command": str(self.home / ".local/share/herdr-tools/resource-gate-hook"),
                        "timeout": 30}
        self.digest = gate.codex_hook_hash("pre_tool_use", "Bash", self.handler)

    def tearDown(self):
        self.directory.cleanup()

    def gate(self, action):
        result = subprocess.run([sys.executable, str(GATE), action], capture_output=True, text=True, timeout=60,
                                env={**os.environ, "HOME": str(self.home), "PATH": str(self.empty_path)})
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def record(self, home, index, digest=None):
        return (f'[hooks.state."{home}/hooks.json:pre_tool_use:{index}:0"]\n'
                f'trusted_hash = "{digest or self.digest}"\n')

    def snapshot(self):
        return {str(path): path.read_bytes() for path in self.home.rglob("*") if path.is_file()}

    def test_codex_trust_hash_matches_a_record_codex_wrote(self):
        # From mmc-bot's ~/.codex/config.toml, written by Codex's own /hooks review of the gate's hook.
        handler = {"type": "command", "command": "/home/ubuntu/.local/share/herdr-tools/resource-gate-hook",
                   "timeout": 30}
        self.assertEqual(gate.codex_hook_hash("pre_tool_use", "Bash", handler),
                         "sha256:c881ba9910c657a252b498c8c42accb8af1cbf6b2b2f5c89a07ea990d99eaf7c")

    def test_install_trusts_the_gate_hook_in_every_codex_home_and_a_reinstall_changes_nothing(self):
        config = 'model = "m"\n\n' + self.OTHER_TRUST
        (self.codex / "config.toml").write_text(config)
        changed = self.gate("install")["changed"]
        self.assertIn(str(self.codex / "config.toml"), changed)
        self.assertIn(str(self.account / "config.toml"), changed)
        self.assertEqual((self.codex / "config.toml").read_text(), config + "\n" + self.record(self.codex, 0))
        self.assertEqual((self.account / "config.toml").read_text(), self.record(self.account, 0))
        self.assertEqual(Path(str(self.codex / "config.toml") + ".before-resource-gate").read_text(), config)
        self.assertFalse(Path(str(self.account / "config.toml") + ".before-resource-gate").exists())
        before = self.snapshot()
        self.assertEqual(self.gate("install")["changed"], [])
        self.assertEqual(self.snapshot(), before)

    def test_another_tools_hooks_and_trust_records_are_untouched(self):
        gate_entry = {"matcher": "Bash", "hooks": [self.handler]}
        (self.codex / "hooks.json").write_text(json.dumps({"hooks": {"PreToolUse": [gate_entry, self.OTHER]}}))
        others = (self.OTHER_TRUST + "\n" + self.record(self.codex, 1, "sha256:other-tool")
                  + '\n[hooks.state."plugin@market:hooks/hooks.json:pre_tool_use:0:0"]\n'
                  + f'trusted_hash = "{self.digest}"\nenabled = true\n')
        (self.codex / "config.toml").write_text(others)
        self.gate("install")
        groups = json.loads((self.codex / "hooks.json").read_text())["hooks"]["PreToolUse"]
        self.assertEqual(groups, [gate_entry, self.OTHER])  # still in place, so the other tool's key still fits
        self.assertEqual((self.codex / "config.toml").read_text(), others + "\n" + self.record(self.codex, 0))

    def test_a_changed_hook_command_gets_a_fresh_record(self):
        old = {"type": "command", "command": "/old/home/.local/share/herdr-tools/resource-gate-hook", "timeout": 30}
        (self.codex / "hooks.json").write_text(json.dumps({"hooks": {"PreToolUse": [
            {"matcher": "Bash", "hooks": [old]}, self.OTHER]}}))
        old_digest = gate.codex_hook_hash("pre_tool_use", "Bash", old)
        (self.codex / "config.toml").write_text(self.record(self.codex, 0, old_digest).rstrip("\n")
                                                + "\nenabled = true\n\n" + self.OTHER_TRUST)
        self.gate("install")
        groups = json.loads((self.codex / "hooks.json").read_text())["hooks"]["PreToolUse"]
        self.assertEqual(groups, [{"matcher": "Bash", "hooks": [self.handler]}, self.OTHER])
        self.assertEqual((self.codex / "config.toml").read_text(),
                         self.record(self.codex, 0) + "enabled = true\n\n" + self.OTHER_TRUST)

    def test_a_record_the_owner_turned_off_stays_off(self):
        disabled = self.record(self.codex, 0, "sha256:old") + "enabled = false\n"
        (self.codex / "config.toml").write_text(disabled)
        self.gate("install")
        self.assertEqual((self.codex / "config.toml").read_text(), disabled)

    def test_a_record_left_at_an_old_position_moves_with_the_gate_entry(self):
        (self.codex / "hooks.json").write_text(json.dumps({"hooks": {"PreToolUse": [self.OTHER]}}))
        (self.codex / "config.toml").write_text(self.OTHER_TRUST + "\n" + self.record(self.codex, 0))
        self.gate("install")
        self.assertEqual((self.codex / "config.toml").read_text(), self.OTHER_TRUST + "\n" + self.record(self.codex, 1))

    def test_uninstall_removes_exactly_what_install_added(self):
        (self.codex / "hooks.json").write_text(json.dumps({"hooks": {"PreToolUse": [self.OTHER]}}))
        config = 'model = "m"\n\n' + self.OTHER_TRUST
        (self.codex / "config.toml").write_text(config)
        self.gate("install")
        self.assertIn(str(self.codex / "config.toml"), self.gate("uninstall")["removed_hooks_from"])
        self.assertEqual((self.codex / "config.toml").read_text(), config)
        self.assertFalse((self.account / "config.toml").exists())  # install created it, so it goes
        self.assertEqual(json.loads((self.codex / "hooks.json").read_text())["hooks"]["PreToolUse"], [self.OTHER])
        self.assertEqual(self.gate("uninstall")["removed_hooks_from"], [])


FAKE_HC = r'''#!/usr/bin/env python3
"""hc for tests: `machine ls` from $FAKE_HC_MACHINES; `exec --on M` runs locally with HOME=$FAKE_HC_ROOT/m/M."""
import json, os, subprocess, sys
args = sys.argv[1:]
if args[:2] == ["machine", "ls"]:
    names = [m for m in os.environ.get("FAKE_HC_MACHINES", "").split(",") if m]
    print(json.dumps({"machines": [{"name": m, "state": "connected"} for m in names]}))
    sys.exit(0)
args, on, piped = args[1:], None, False
while args and args[0] != "--":
    arg = args.pop(0)
    if arg == "--on":
        on = args.pop(0)
    elif arg in ("--timeout", "--cwd", "--env"):
        args.pop(0)
    elif arg == "-i":
        piped = True
if on in os.environ.get("FAKE_HC_DOWN", "").split(","):
    sys.exit("hc: machine is not connected")
home = os.path.join(os.environ["FAKE_HC_ROOT"], "m", on)
env = {**os.environ, "HOME": home}
with open(os.path.join(os.environ["FAKE_HC_ROOT"], "calls.jsonl"), "a") as trace:
    trace.write(json.dumps({"argv": args[1:], "stdin": piped}) + "\n")
sys.exit(subprocess.run(args[1:], cwd=home, env=env, stdin=None if piped else subprocess.DEVNULL).returncode)
'''

REMOTE_TEST_RUNNER = r"""
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys

source = sys.argv.pop(1)
spec = importlib.util.spec_from_file_location("test_gate", source)
gate = importlib.util.module_from_spec(spec)
spec.loader.exec_module(gate)
config = json.loads((Path.home() / ".config/resource-gate/config.json").read_text())
gate.HEARTBEAT_S = float(config.get("test_heartbeat_s", 60))
gate.REMOTE_LOG_BYTES = int(config.get("test_log_bytes", gate.REMOTE_LOG_BYTES))

def sandbox(work, limits=None):
    gate.REMOTE_JOB_ROOT = work
    (work / "tree").rename(work / "input")
    env = {"PATH": gate.REMOTE_PATH, "HOME": str(work / "home"), "TMPDIR": "/tmp", "LANG": "C.UTF-8"}
    return ["env", "-i", *(f"{key}={value}" for key, value in env.items()),
            "sh", "-c", 'cd "$1" && shift && exec "$@"', "sh", str(work)]

launch_systemd = gate.launch_remote_unit
def launch(unit, runner):
    if config.get("test_real_systemd"):
        return launch_systemd(unit, runner)
    subprocess.Popen(runner, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     start_new_session=True)
    print(json.dumps({"launch": "test"}))
    return 0

def problem():
    if gate.OFF.exists():
        return "destination resource gate is off"
    return ""

gate.sandbox_argv = sandbox
gate.launch_remote_unit = launch
gate.remote_support_problem = problem
if not config.get("test_real_systemd"):
    gate.require_remote_unit = lambda _run_id: None
sys.exit(gate.main())
"""


def metric_lines(home: Path) -> list[dict]:
    """Every event in a fake home's metrics log, which must be private and hold whole lines."""
    events = []
    for path in sorted((home / ".local/state/resource-gate").glob("metrics-*.jsonl")):
        assert path.stat().st_mode & 0o777 == 0o600, oct(path.stat().st_mode)
        events += [json.loads(line) for line in path.read_text().splitlines()]
    return events


USER_SYSTEMD = gate.LINUX and bool(shutil.which("systemd-run")) and subprocess.run(
    ["systemctl", "--user", "show-environment"], capture_output=True).returncode == 0


class RemoteRunTest(unittest.TestCase):
    """`gate run --remote` against machines faked by an hc that runs `exec --on M` here, with M's own HOME."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp()).resolve()  # macOS: /var is /private/var
        self.addCleanup(subprocess.run, ["rm", "-rf", str(self.root)])
        self.local = self.home(self.root / "local", heavy_slots=1)
        hc = self.local / ".local/bin/hc"
        hc.write_text(FAKE_HC)
        hc.chmod(0o755)
        (self.local / ".config/desk").mkdir(parents=True)
        (self.local / ".config/desk/machine").write_text("caller-box\n")  # the desk machine name beats the hostname
        self.bots = {"bot-a": self.home(self.root / "m/bot-a", heavy_slots=1),
                     "bot-b": self.home(self.root / "m/bot-b", heavy_slots=3)}
        self.repo = self.root / "work/telegram-control"
        self.repo.mkdir(parents=True)
        git = lambda *a: subprocess.run(["git", "-C", str(self.repo), *a], check=True, capture_output=True)
        git("init", "-q")
        git("remote", "add", "origin", "https://github.com/someone/telegram-control.git")
        (self.repo / ".gitignore").write_text("*.log\n")
        (self.repo / "committed.txt").write_text("old\n")
        (self.repo / "gone.txt").write_text("gone\n")
        inner = self.repo / "vendor/lib"  # a submodule's checkout: a gitlink in the outer repo
        inner.mkdir(parents=True)
        (inner / "inner.txt").write_text("inner\n")
        subprocess.run(["git", "-C", str(inner), "init", "-q"], check=True)
        subprocess.run(["git", "-C", str(inner), "add", "-A"], check=True)
        subprocess.run(["git", "-C", str(inner), "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "i"], check=True)
        git("add", "-A")
        git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init")
        (self.repo / "committed.txt").write_text("changed\n")
        (self.repo / "gone.txt").unlink()
        (self.repo / "new.txt").write_text("new\n")
        (self.repo / "ignored.log").write_text("ignored\n")
        self.env = {key: value for key, value in os.environ.items()
                    if key not in ("XDG_STATE_HOME", "XDG_CONFIG_HOME", gate.NESTED)}
        self.env.update(HOME=str(self.local), FAKE_HC_ROOT=str(self.root), FAKE_HC_MACHINES="bot-a,bot-b",
                        SECRET_TOKEN="leaked-secret")

    def home(self, path: Path, heavy_slots: int) -> Path:
        (path / ".local/bin").mkdir(parents=True)
        (path / ".config/resource-gate").mkdir(parents=True)
        (path / ".config/resource-gate/config.json").write_text(json.dumps({**RELAXED, "heavy_slots": heavy_slots}))
        wrapper = path / ".local/bin/gate"
        shim = path / "test_runner.py"
        shim.write_text(REMOTE_TEST_RUNNER)
        wrapper.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{shim}" "{GATE}" "$@"\n')
        wrapper.chmod(0o755)
        return path

    def gate(self, *args: str, **env: str) -> subprocess.CompletedProcess:
        return subprocess.run([sys.executable, str(GATE), "run", *args], cwd=self.repo, env={**self.env, **env},
                              capture_output=True, text=True, timeout=60)

    def leftovers(self, bot: str) -> list[str]:
        return sorted(path.name for path in (self.bots[bot] / ".cache/gate-remote-v2").glob("*")
                      if gate.RUN_ID.fullmatch(path.name))

    def test_auto_ships_the_working_tree_to_the_freest_machine_and_returns_its_exit_code(self):
        stale = self.bots["bot-b"] / ".cache/gate-remote-v2/20200101T000000-deadbeef"
        (stale / "work").mkdir(parents=True)
        os.utime(stale, (0, 0))
        state = self.bots["bot-b"] / ".local/state/resource-gate/heavy-1.json"
        done = self.gate("--remote", "auto", f"cat vendor/lib/inner.txt committed.txt new.txt; ls; git status --short | wc -l | tr -d ' '; cat {state}; exit 3")
        self.assertEqual(done.returncode, 3, done.stderr)
        self.assertIn("running on bot-b: 3 free heavy slot(s) of 3", done.stderr)
        self.assertIn("inner\nchanged\nnew\n", done.stdout)
        listed = done.stdout.split("new\n", 1)[1]
        self.assertNotIn("ignored.log", listed)
        self.assertNotIn("gone.txt", listed)
        self.assertIn("\n0\n", listed)  # a clean one-commit git repo of the shipped tree
        lease = json.loads(done.stdout.strip().splitlines()[-1])
        self.assertEqual((lease["source"], lease["name"]), (f"caller-box:{self.repo}", "telegram-control@caller-box"))
        self.assertEqual(self.leftovers("bot-b"), [])  # its own run dir and the stale one
        self.assertEqual(self.leftovers("bot-a"), [])
        sent = metric_lines(self.local)
        remote = next(e for e in sent if e["ev"] == "remote")
        self.assertEqual((remote["host"], remote["target"], remote["pick"], remote["exit"], remote["path_error"]),
                         ("caller-box", "bot-b", "first_free", 3, "none"))
        self.assertIsNotNone(remote["remote_wait_s"])  # the destination's poll says when its slot was held
        for key in ("probe_ms", "upload_kb", "upload_s", "start_s", "run_s"):
            self.assertIsInstance(remote[key], (int, float), key)
        self.assertIn({"ev": "end", "placement": "remote:bot-b", "exit": 3, "run_id": remote["run_id"]},
                      [{k: e.get(k) for k in ("ev", "placement", "exit", "run_id")} for e in sent])
        there = metric_lines(self.bots["bot-b"])
        self.assertEqual([(e["ev"], e["run_id"]) for e in there if e["ev"] in ("admit", "end")],
                         [("admit", remote["run_id"]), ("end", remote["run_id"])])
        end = next(e for e in there if e["ev"] == "end")
        self.assertEqual((end["placement"], end["source"], end["exit"]), ("local", "caller-box", 3))
        for event in sent + there:
            self.assertNotIn("wc -l", json.dumps(event))

    def test_uses_the_installed_runner_and_sends_only_request_data(self):
        result = self.gate("--remote", "bot-a", "echo from-installed-runner")
        self.assertEqual((result.returncode, result.stdout), (0, "from-installed-runner\n"), result.stderr)
        calls = [json.loads(row) for row in (self.root / "calls.jsonl").read_text().splitlines()]
        self.assertTrue(all(call["argv"][:4] == [
            "sh", "-c", 'exec "$HOME/.local/bin/gate" remote-v2 "$@"', "sh"] for call in calls))
        self.assertEqual([call["argv"][4] for call in calls if call["stdin"]], ["upload", "start"])

    def test_incompatible_runner_refuses_before_staging(self):
        (self.bots["bot-a"] / ".local/bin/gate").write_text("#!/bin/sh\necho 'unsupported protocol' >&2\nexit 2\n")
        done = self.gate("--remote", "bot-a", "echo should-not-run")
        self.assertEqual((done.returncode, done.stdout), (1, ""))
        self.assertIn("unsupported protocol", done.stderr)
        calls = [json.loads(row) for row in (self.root / "calls.jsonl").read_text().splitlines()]
        self.assertEqual([call["argv"][4] for call in calls], ["probe"])
        self.assertEqual(self.leftovers("bot-a"), [])
        done = self.gate("--remote", "auto", "echo should-not-run", FAKE_HC_MACHINES="bot-a")
        self.assertEqual((done.returncode, done.stdout), (1, ""))
        self.assertIn("unsupported protocol", done.stderr)

    def test_destination_without_write_limits_is_refused_before_staging(self):
        lost = self.bots["bot-a"] / ".local/bin/gate"
        probe = {"protocol": 2, "host": "bot-a", "cpus": 2, "heavy_slots": 1, "free": 1, "sandbox": True}
        lost.write_text("#!/bin/sh\necho '" + json.dumps(probe) + "'\n")
        done = self.gate("--remote", "bot-a", "echo should-not-run")
        self.assertEqual((done.returncode, done.stdout), (1, ""))
        self.assertIn("does not enforce workspace and log limits", done.stderr)
        calls = [json.loads(row) for row in (self.root / "calls.jsonl").read_text().splitlines()]
        self.assertEqual([call["argv"][4] for call in calls], ["probe"])
        self.assertEqual(self.leftovers("bot-a"), [])

    def test_disabled_destination_gate_refuses_before_staging(self):
        (self.bots["bot-a"] / ".config/resource-gate/off").touch()
        done = self.gate("--remote", "bot-a", "echo should-not-run")
        self.assertEqual((done.returncode, done.stdout), (1, ""))
        self.assertIn("destination resource gate is off", done.stderr)
        self.assertEqual(self.leftovers("bot-a"), [])

    def test_destination_rejects_a_worktree_larger_than_its_archive_limit(self):
        # Make only the fake installed destination stricter than the caller.
        shim = self.bots["bot-a"] / "test_runner.py"
        shim.write_text(shim.read_text().replace("gate.HEARTBEAT_S =", "gate.REMOTE_EXPANDED_BYTES = 1\ngate.HEARTBEAT_S ="))
        done = self.gate("--remote", "bot-a", "echo should-not-run")
        self.assertEqual(done.returncode, 1, done.stderr)
        self.assertIn("expanded worktree is too large", done.stdout)
        self.assertNotIn("should-not-run", done.stdout)
        self.assertEqual(self.leftovers("bot-a"), [])

    def test_remote_order_takes_the_first_machine_with_a_free_slot_then_the_local_gate(self):
        config = self.local / ".config/resource-gate/config.json"
        config.write_text(json.dumps({**RELAXED, "remote_order": ["bot-a", "bot-b"]}))
        done = self.gate("--remote", "auto", "true")
        self.assertIn("running on bot-a:", done.stderr)  # bot-b has more free slots, bot-a comes first
        state = self.bots["bot-a"] / ".local/state/resource-gate"
        held = subprocess.Popen([sys.executable, str(GATE), "run", "sleep 30"], cwd=self.bots["bot-a"],
                                env={**self.env, "HOME": str(self.bots["bot-a"])})
        self.addCleanup(held.wait)
        self.addCleanup(held.kill)
        deadline = time.time() + 10
        while not (state / "heavy-1.json").exists() and time.time() < deadline:
            time.sleep(0.1)
        done = self.gate("--remote", "auto", "true")
        self.assertIn("running on bot-b:", done.stderr)  # bot-a's only slot is held
        down = self.gate("--remote", "auto", "echo local", FAKE_HC_DOWN="bot-b")
        self.assertEqual((down.returncode, down.stdout), (1, ""))
        self.assertIn("no free heavy slot on bot-a, bot-b", down.stderr)

    def test_the_command_sees_a_clean_environment(self):
        done = self.gate("--remote", "bot-a", "--", "env")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertNotIn("leaked-secret", done.stdout)
        found = dict(line.split("=", 1) for line in done.stdout.splitlines())
        self.assertLessEqual(set(found), {"PATH", "HOME", "TMPDIR", "LANG", "PWD", "OLDPWD", "SHLVL", "_"})
        self.assertEqual(found["PATH"], gate.REMOTE_PATH)
        self.assertTrue(found["HOME"].startswith(str(self.bots["bot-a"] / ".cache/gate-remote-v2/")))

    def test_no_reachable_machine_falls_back_to_the_local_gate(self):
        done = self.gate("--remote", "auto", "echo here; exit 4", FAKE_HC_MACHINES="")
        self.assertEqual((done.returncode, done.stdout), (4, "here\n"), done.stderr)
        self.assertIn("running on caller-box's gate instead", done.stderr)
        logged = metric_lines(self.local)
        self.assertEqual([(e["ev"], e.get("pick") or e.get("outcome") or e.get("placement")) for e in logged],
                         [("remote", "local_fallback"), ("admit", "admitted"), ("end", "local")])
        self.assertEqual(len({e["run_id"] for e in logged}), 1)  # one run id ties the three together
        down = self.gate("--remote", "auto", "echo here", FAKE_HC_DOWN="bot-a,bot-b")
        self.assertEqual((down.returncode, down.stdout), (1, ""))
        self.assertIn("cannot run remotely:", down.stderr)
        self.assertEqual({k: metric_lines(self.local)[-1][k] for k in ("ev", "pick", "path_error", "exit")},
                         {"ev": "remote", "pick": "unreachable", "path_error": "start_failed", "exit": 1})
        config = self.local / ".config/resource-gate/config.json"
        config.write_text(json.dumps({**RELAXED, "remote_order": ["caller-box"]}))
        done = self.gate("--remote", "auto", "echo here")
        self.assertEqual(done.stdout, "here\n")
        self.assertIn("remote_order lists no machine but caller-box", done.stderr)

    def test_a_named_machine_that_cannot_run_it_fails_with_the_reason(self):
        done = self.gate("--remote", "bot-a", "echo here", FAKE_HC_DOWN="bot-a")
        self.assertEqual((done.returncode, done.stdout), (1, ""))
        self.assertIn("cannot run remotely: bot-a: exit 1: hc: machine is not connected", done.stderr)

    def test_network_is_refused(self):
        done = self.gate("--remote", "bot-a", "--net", "echo here")
        self.assertEqual((done.returncode, done.stdout), (1, ""))
        self.assertIn("remote runs have no network; run locally if a test needs it", done.stderr)
        self.assertEqual(self.leftovers("bot-a"), [])
        done = self.gate("--net", "echo here")
        self.assertEqual((done.returncode, done.stdout), (1, ""))
        self.assertIn("a local run already has the network, so drop --net", done.stderr)

    @unittest.skipUnless(USER_SYSTEMD, "needs a user systemd manager")
    def test_the_command_runs_in_the_runs_own_unit_while_the_hosts_gate_holds_a_slot(self):
        units = self.bots["bot-a"] / ".config/systemd/user"
        units.mkdir(parents=True)
        (units / "gate.slice").write_text("[Slice]\n")  # so the bot's gate runs what it admits in a scope of gate.slice
        state = self.bots["bot-a"] / ".local/state/resource-gate/heavy-1.json"
        config = self.bots["bot-a"] / ".config/resource-gate/config.json"
        config.write_text(json.dumps({**RELAXED, "heavy_slots": 1, "test_real_systemd": True}))
        env = dict(self.env)
        done = subprocess.run([sys.executable, str(GATE), "run", "--remote", "bot-a",
                               f"cat /proc/$$/cgroup; cat {state}"],
                              cwd=self.repo, env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual(done.returncode, 0, done.stderr + done.stdout)
        lines = done.stdout.splitlines()
        self.assertRegex(lines[0], r"/gate-background\.slice/gate-remote-[0-9]{8}T[0-9]{6}-[0-9a-f]{8}\.service$")
        lease = json.loads(lines[1])
        self.assertEqual((lease["pool"], lease["name"]), ("heavy", "telegram-control@caller-box"))
        self.assertFalse(state.exists())
        self.assertEqual(self.leftovers("bot-a"), [])

    @unittest.skipUnless(sys.platform.startswith("linux"), "Linux launches every remote run in a systemd unit")
    def test_a_linux_host_whose_systemd_run_fails_refuses_the_run(self):
        fake = self.root / "fake-bin"
        fake.mkdir()
        (fake / "systemd-run").write_text("#!/bin/sh\necho 'Failed to connect to bus' >&2\nexit 1\n")
        (fake / "systemd-run").chmod(0o755)
        config = self.bots["bot-a"] / ".config/resource-gate/config.json"
        config.write_text(json.dumps({**RELAXED, "heavy_slots": 1, "test_real_systemd": True}))
        env = dict(self.env)
        env["PATH"] = f"{fake}:{env['PATH']}"
        done = subprocess.run([sys.executable, str(GATE), "run", "--remote", "bot-a", "echo ran"],
                              cwd=self.repo, env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual((done.returncode, done.stdout), (1, ""), done.stderr)
        self.assertIn("could not start the run on bot-a: systemd-run failed on", done.stderr)
        self.assertIn("(Failed to connect to bus); refusing to run without the unit's MemoryMax and TasksMax", done.stderr)
        self.assertEqual(self.leftovers("bot-a"), [])

    def test_only_tooling_repos_may_run_remotely(self):
        subprocess.run(["git", "-C", str(self.repo), "remote", "set-url", "origin", "git@github.com:x/private-app.git"], check=True)
        done = self.gate("--remote", "bot-a", "true")
        self.assertEqual(done.returncode, 1)
        self.assertIn("only for the tooling repos", done.stderr)
        self.assertEqual(self.leftovers("bot-a"), [])

    def test_excess_combined_output_stops_only_the_job_and_reports_the_limit(self):
        config = self.bots["bot-a"] / ".config/resource-gate/config.json"
        config.write_text(json.dumps({**RELAXED, "heavy_slots": 1, "test_log_bytes": 4096}))
        done = self.gate("--remote", "bot-a",
                         "python3 -c 'import os,time; os.write(1,b\"a\"*2300); os.write(2,b\"b\"*2300); time.sleep(40)'")
        self.assertEqual(done.returncode, gate.REMOTE_OUTPUT_EXCEEDED, done.stderr)
        self.assertEqual(len(done.stdout.encode()), 4096)
        self.assertIn("aaa", done.stdout)
        self.assertIn("bbb", done.stdout)
        self.assertIn("remote output exceeded the 4096-byte log limit", done.stdout)
        self.assertEqual(self.leftovers("bot-a"), [])
        followup = self.gate("--remote", "bot-a", "echo next-job")
        self.assertEqual((followup.returncode, followup.stdout), (0, "next-job\n"), followup.stderr)

    def test_time_limit_ends_the_run_and_cleans_up(self):
        done = self.gate("--remote", "bot-a", "--time-limit", "0.03", "sleep 30")
        self.assertEqual(done.returncode, 124, done.stderr)
        self.assertIn("time limit of 1s", done.stdout)
        self.assertEqual(self.leftovers("bot-a"), [])

    def test_a_remote_refusal_is_relayed(self):
        config = self.bots["bot-a"] / ".config/resource-gate/config.json"
        config.write_text(json.dumps({**OVERLOADED, "heavy_slots": 1}))
        done = self.gate("--remote", "bot-a", "true")
        self.assertEqual(done.returncode, gate.REFUSED)
        self.assertIn("heavy work refused", done.stdout)
        self.assertEqual(self.leftovers("bot-a"), [])

    def test_killing_the_caller_stops_the_remote_command_and_cleans_up(self):
        caller = subprocess.Popen([sys.executable, str(GATE), "run", "--remote", "bot-a", "echo $$; exec sleep 60"],
                                  cwd=self.repo, env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        pid = int(caller.stdout.readline())
        self.assertTrue(gate.alive(pid))
        caller.send_signal(signal.SIGTERM)
        self.assertEqual(caller.wait(timeout=40), 128 + signal.SIGTERM)
        caller.stdout.close()
        caller.stderr.close()
        deadline = time.time() + 10
        while gate.alive(pid) and time.time() < deadline:
            time.sleep(0.1)
        self.assertFalse(gate.alive(pid))
        self.assertEqual(self.leftovers("bot-a"), [])

    def test_a_caller_that_stops_polling_ends_the_remote_run_and_its_run_dir(self):
        config = self.bots["bot-a"] / ".config/resource-gate/config.json"
        config.write_text(json.dumps({**RELAXED, "heavy_slots": 1, "test_heartbeat_s": 3}))
        env = dict(self.env)
        caller = subprocess.Popen([sys.executable, str(GATE), "run", "--remote", "bot-a", "echo $$; exec sleep 60"],
                                  cwd=self.repo, env=env, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
        pid = int(caller.stdout.readline())
        caller.kill()
        caller.wait()
        caller.stdout.close()
        deadline = time.time() + 30
        while (gate.alive(pid) or self.leftovers("bot-a")) and time.time() < deadline:
            time.sleep(0.2)
        self.assertFalse(gate.alive(pid))
        self.assertEqual(self.leftovers("bot-a"), [])


class SandboxTest(unittest.TestCase):
    def test_bwrap_shows_only_usr_some_of_etc_and_the_scratch_dir(self):
        work = Path("/scratch/run")
        with unittest.mock.patch.object(gate.shutil, "which", return_value="/usr/bin/bwrap"), \
                unittest.mock.patch.dict(os.environ, {"GATE_REMOTE_SANDBOX": "bwrap"}):
            argv = gate.sandbox_argv(work)
        binds = [argv[i + 1] for i, arg in enumerate(argv) if arg in ("--bind", "--ro-bind", "--ro-bind-try")]
        self.assertEqual(binds, ["/usr", *(f"/etc/{name}" for name in gate.SANDBOX_ETC), str(work / "tree")])
        self.assertNotIn("--bind", argv)
        mount = argv.index("--size")
        self.assertEqual(argv[mount:mount + 4], ["--size", str(gate.REMOTE_WORKSPACE_BYTES), "--tmpfs", "/tmp"])
        self.assertEqual([argv[i + 1] for i, arg in enumerate(argv) if arg == "--remount-ro"], ["/", "/dev", "/proc"])
        self.assertEqual([argv[i + 1] for i, arg in enumerate(argv) if arg == "--tmpfs"], ["/tmp"])
        self.assertEqual(argv[argv.index(str(work / "tree")) + 1], "/tmp/.gate/input")
        self.assertIn("--disable-userns", argv)
        for flag in ("--unshare-user", "--unshare-net", "--unshare-pid", "--clearenv", "--die-with-parent"):
            self.assertIn(flag, argv)
        self.assertNotIn("--unshare-user-try", argv)  # RLIMIT_NPROC counts per user namespace
        self.assertNotIn("--share-net", argv)
        self.assertEqual(argv[:3], ["env", "-i", "/usr/bin/bwrap"])  # bwrap is PID 1 inside; its environ is visible
        env = {argv[i + 1]: argv[i + 2] for i, arg in enumerate(argv) if arg == "--setenv"}
        self.assertEqual(env["HOME"], "/tmp/.gate/home")
        self.assertEqual(env["TMPDIR"], "/tmp")
        with unittest.mock.patch.object(gate.shutil, "which", return_value="/usr/bin/bwrap"), \
                unittest.mock.patch.dict(os.environ, {"GATE_REMOTE_SANDBOX": "bwrap"}):
            limited = gate.sandbox_argv(work, (gate.memory_bytes("2G"), 512))
        self.assertEqual(limited[len(argv):], ["--", "prlimit", f"--as={2 << 30}", "--nproc=512", "--"])

    def test_a_node_linked_from_outside_usr_shows_only_its_own_install(self):
        root = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, root)
        (root / "opt/node-v1/bin").mkdir(parents=True)
        (root / "opt/node-v1/bin/node").touch()
        (root / "opt/other").mkdir()
        (root / "node").symlink_to(root / "opt/node-v1/bin/node")
        which = lambda name, path=None: str(root / "node") if name == "node" else "/usr/bin/bwrap"
        with unittest.mock.patch.object(gate.shutil, "which", side_effect=which), \
                unittest.mock.patch.dict(os.environ, {"GATE_REMOTE_SANDBOX": "bwrap"}):
            argv = gate.sandbox_argv(Path("/scratch/run"))
        self.assertIn(["--ro-bind", str(root / "opt/node-v1"), str(root / "opt/node-v1")],
                      [argv[i:i + 3] for i in range(len(argv))])
        self.assertNotIn(str(root / "opt"), argv)

    def test_a_remote_unit_must_enforce_memory_process_and_swap_limits(self):
        with tempfile.TemporaryDirectory() as tmp:
            group = Path(tmp)
            limits = {"memory.max": str(2 << 30), "pids.max": "512", "memory.swap.max": "0"}
            for name, value in limits.items():
                (group / name).write_text(value)
            with unittest.mock.patch.object(gate, "remote_cgroup", return_value=group), \
                    unittest.mock.patch.object(gate, "settings", return_value=gate.DEFAULTS):
                gate.require_remote_unit("fixture")
                for name, wrong in (("memory.max", "max"), ("pids.max", "1024"), ("memory.swap.max", "1")):
                    with self.subTest(name=name):
                        (group / name).write_text(wrong)
                        with self.assertRaises(ValueError):
                            gate.require_remote_unit("fixture")
                        (group / name).write_text(limits[name])

    def test_memory_sizes_read_like_systemds(self):
        self.assertEqual([gate.memory_bytes(v) for v in ("2G", "512M", "1.5G", "4096", 1024)],
                         [2 << 30, 512 << 20, 3 << 29, 4096, 1024])
        with self.assertRaises(ValueError):
            gate.memory_bytes("lots")

    @unittest.skipUnless(gate.LINUX and shutil.which("bwrap") and not gate.sandbox_problem(), "needs a working bwrap")
    def test_workspace_home_and_tmp_share_a_budget_and_leave_host_tree_unchanged(self):
        with tempfile.TemporaryDirectory() as directory:
            work = Path(directory)
            (work / "tree").mkdir()
            (work / "tree/old").write_text("test")
            with unittest.mock.patch.object(gate, "REMOTE_WORKSPACE_BYTES", 1 << 20):
                argv = gate.sandbox_argv(work)
            script = ("mkdir -p /tmp/.gate/tree /tmp/.gate/home; "
                      "test \"$(realpath \"$TMPDIR\")\" = /tmp; "
                      "test -f /tmp/.gate/input/old; "
                      "if touch /tmp/.gate/input/new; then exit 1; fi; "
                      "dd if=/dev/zero of=/tmp/.gate/tree/a bs=1024 count=700 status=none; "
                      "dd if=/dev/zero of=$HOME/b bs=1024 count=200 status=none; "
                      "! dd if=/dev/zero of=/tmp/c bs=1024 count=200 status=none")
            out = subprocess.run([*argv, "sh", "-ec", script], capture_output=True, text=True, timeout=20)
            self.assertEqual(out.returncode, 0, out.stderr)
            self.assertIn("No space left on device", out.stderr)
            self.assertEqual(sorted(p.name for p in (work / "tree").iterdir()), ["old"])

    @unittest.skipUnless(gate.LINUX and shutil.which("bwrap") and not gate.sandbox_problem(), "needs a working bwrap")
    def test_bwrap_hides_home_and_network(self):
        with tempfile.TemporaryDirectory() as directory:
            work = Path(directory)
            (work / "tree").mkdir()
            script = ("import os, socket\nprint(os.path.exists(%r))\nprint(repr(open('/proc/1/environ').read()))\n"
                      "try:\n    socket.create_connection(('1.1.1.1', 53), 2)\nexcept OSError:\n    print('offline')") % str(Path.home())
            out = subprocess.run([*gate.sandbox_argv(work), "python3", "-c", script],
                                 capture_output=True, text=True, timeout=20)
        self.assertEqual((out.returncode, out.stdout), (0, "False\n''\noffline\n"), out.stderr)

    @unittest.skipUnless(gate.LINUX and shutil.which("bwrap") and not gate.sandbox_problem(), "needs a working bwrap")
    def test_bwrap_limits_processes_and_address_space_and_shows_the_cgroup(self):
        with tempfile.TemporaryDirectory() as directory:
            work = Path(directory)
            (work / "tree").mkdir()
            script = ("import resource\nfor name in ('RLIMIT_NPROC', 'RLIMIT_AS'):\n"
                      "    print(*resource.getrlimit(getattr(resource, name)))\nprint(open('/proc/self/cgroup').read().strip())")
            out = subprocess.run([*gate.sandbox_argv(work, (1 << 30, 64)), "python3", "-c", script],
                                 capture_output=True, text=True, timeout=20)
        self.assertEqual(out.stdout.splitlines()[:2], ["64 64", f"{1 << 30} {1 << 30}"], out.stderr)
        self.assertEqual(out.stdout.splitlines()[2], Path("/proc/self/cgroup").read_text().strip())  # no cgroup namespace


class PlacementNeedsTest(unittest.TestCase):
    """Which commands placement may send elsewhere, and what they need there."""

    def setUp(self):
        self.top = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.top)
        subprocess.run(["git", "-C", str(self.top), "init", "-q"], check=True)
        (self.top / "desk").mkdir()

    def needs(self, command: str, cwd: Path | None = None):
        try:
            return gate.placement_needs(command, self.top, cwd or self.top)
        except gate.Unplaceable as exc:
            return exc.code

    def test_test_runs_qualify_with_the_tools_they_need(self):
        cases = {
            "python3 -m unittest discover -s tests": {"python3"},
            "cd desk && python3 -m pytest -q": {"python3", "py:pytest"},
            "CI=1 timeout 600 python3 -m unittest 2>&1 | tail -40": {"timeout", "python3", "tail"},
            "python3 -m unittest >/dev/null": {"python3"},
            "bash -c 'cd desk && pytest -x'": {"bash", "pytest"},
            "cd desk && python3 tests/run.py -q test_status": {"python3"},
            "node --test": {"node"},
            "npm test": {"npm", "node"},
        }
        for command, wanted in cases.items():
            self.assertEqual(self.needs(command), wanted, command)

    def test_anything_else_stays_here_with_its_reason(self):
        cases = {
            "echo hi": "not_a_test_run",
            "python3 build.py": "not_a_test_run",
            "python3 -c 'import x' tests/a.py": "not_a_test_run",
            "make test": "not_a_test_run",
            "bash run-tests.sh": "not_a_test_run",
            "python3 -m unittest > out.txt": "writes_file",
            "python3 -m unittest | tee out.txt": "not_a_test_run",
            "cd /home/ubuntu/other && pytest": "path_outside",
            "pytest --rootdir=/srv/app": "path_outside",
            "pytest ~/x": "path_outside",
            "cd .. && pytest": "path_outside",
            "python3 -m unittest $(ls tests)": "shell",
        }
        for command, wanted in cases.items():
            self.assertEqual(self.needs(command), wanted, command)
        self.assertEqual(self.needs("cd .. && pytest", cwd=self.top / "desk"), {"pytest"})  # still inside the tree

    def test_node_runs_stay_here_when_the_tree_needs_node_modules(self):
        (self.top / "package.json").write_text(json.dumps({"devDependencies": {"jest": "1"}}))
        subprocess.run(["git", "-C", str(self.top), "add", "package.json"], check=True)
        self.assertEqual(self.needs("npm test"), "node_modules")
        self.assertEqual(self.needs("python3 -m unittest"), {"python3"})


class PlacementTest(unittest.TestCase):
    """`gate run` without --remote: here when this host admits it, else a machine that qualifies, else here."""

    setUp, home, gate, leftovers = RemoteRunTest.setUp, RemoteRunTest.home, RemoteRunTest.gate, RemoteRunTest.leftovers

    def busy_here(self, **extra):
        config = self.local / ".config/resource-gate/config.json"
        config.write_text(json.dumps({**RELAXED, "min_mem_available_pct": 101, **extra}))  # every run refused here

    def calls(self) -> list[str]:
        trace = self.root / "calls.jsonl"
        return [json.loads(row)["argv"][4] for row in trace.read_text().splitlines()] if trace.exists() else []

    def places(self) -> list[dict]:
        return [e for e in metric_lines(self.local) if e["ev"] == "place"]

    def setUp_test_file(self):
        (self.repo / "test_ok.py").write_text("import unittest\nclass T(unittest.TestCase):\n"
                                              "    def test_ok(self):\n        print('ran-the-test')\n")

    def test_a_free_local_slot_runs_here_without_asking_any_machine(self):
        self.setUp_test_file()
        done = self.gate("python3 -m unittest -q test_ok")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("ran-the-test", done.stdout)
        self.assertEqual(self.calls(), [])
        self.assertEqual([(p["decision"], p["why"]) for p in self.places()], [("local", "local_free")])

    def test_a_busy_host_places_a_test_run_on_the_freest_machine_that_qualifies(self):
        self.setUp_test_file()
        self.busy_here()
        done = self.gate("python3 -m unittest -q test_ok 2>&1 | tail -5")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("placed on bot-b, because caller-box has no room (memory ", done.stderr)
        self.assertIn("ran-the-test", done.stdout)
        place = self.places()[-1]
        self.assertEqual((place["decision"], place["why"], place["target"], place["local"]),
                         ("remote", "local_busy", "bot-b", ["memory"]))
        self.assertEqual(place["candidates"], {"bot-a": "ok", "bot-b": "ok"})
        logged = metric_lines(self.local)
        self.assertIn(("remote", "placed", "bot-b"), [(e["ev"], e.get("pick"), e.get("target")) for e in logged])
        self.assertIn(("end", "remote:bot-b", 0), [(e["ev"], e.get("placement"), e.get("exit")) for e in logged])
        self.assertEqual(len({e["run_id"] for e in logged}), 1)
        self.assertEqual(self.leftovers("bot-b"), [])
        # The answers are kept for PLACE_RECORD_S: the next placement in that time asks no machine.
        before = len([c for c in self.calls() if c == "probe"])
        self.gate("python3 -m unittest -q test_ok")
        self.assertEqual(len([c for c in self.calls() if c == "probe"]), before)

    def test_a_command_that_does_not_qualify_waits_or_is_refused_here_as_before(self):
        self.busy_here()
        done = self.gate("python3 -c 'print(1)'")
        self.assertEqual((done.returncode, done.stdout), (gate.REFUSED, ""))
        self.assertIn("stays on caller-box: python3 is not a test runner", done.stderr)
        self.assertIn("heavy work refused on caller-box", done.stderr)
        self.assertEqual(self.calls(), [])  # eligibility is decided here, before any machine is asked
        self.assertEqual([(p["decision"], p["why"], p["fallback"]) for p in self.places()],
                         [("local", "not_a_test_run", "refuse")])

    def test_no_machine_with_the_tools_or_a_new_runner_means_here(self):
        self.busy_here()
        old = {"protocol": 2, "host": "bot-a", "cpus": 2, "heavy_slots": 1, "free": 1, "sandbox": True,
               "bounded_writes": True}  # a gate from before placement: no tool list
        (self.bots["bot-a"] / ".local/bin/gate").write_text("#!/bin/sh\necho '" + json.dumps(old) + "'\n")
        state = self.local / ".local/state/resource-gate"
        state.mkdir(parents=True, exist_ok=True)
        lacking = {**old, "host": "bot-b", "tools": ["sh", "python3"], "psi_avg60": 0}
        (state / "place-bot-b.rec").write_text(json.dumps({"ts": time.time(), "info": lacking, "why": ""}))
        done = self.gate("python3 -m pytest -q")
        self.assertEqual(done.returncode, gate.REFUSED, done.stderr)
        self.assertIn("stays on caller-box: no other machine qualifies (bot-a old_runner, bot-b tool)", done.stderr)
        self.assertEqual(self.places()[-1]["candidates"], {"bot-a": "old_runner", "bot-b": "tool"})

    def test_a_machine_that_refuses_at_dispatch_sends_the_run_back_here_silently(self):
        self.setUp_test_file()
        self.busy_here()
        bot = self.bots["bot-a"] / ".config/resource-gate/config.json"
        bot.write_text(json.dumps({**RELAXED, "heavy_slots": 1, "min_mem_available_pct": 101}))  # its gate refuses now
        state = self.local / ".local/state/resource-gate"
        state.mkdir(parents=True, exist_ok=True)
        stale = {"protocol": 2, "host": "bot-a", "cpus": 2, "heavy_slots": 1, "free": 1, "sandbox": True,
                 "bounded_writes": True, "tools": list(gate.PLACE_TOOLS), "psi_avg60": 0}
        (state / "place-bot-a.rec").write_text(json.dumps({"ts": time.time(), "info": stale, "why": ""}))
        done = self.gate("python3 -m unittest -q test_ok", FAKE_HC_MACHINES="bot-a")
        self.assertEqual((done.returncode, done.stdout), (gate.REFUSED, ""))  # the bot's refusal text is not shown
        self.assertIn("bot-a could not take it after all (remote_refused); back to caller-box's gate", done.stderr)
        self.assertEqual([(p["decision"], p["why"]) for p in self.places()],
                         [("remote", "local_busy"), ("local", "remote_refused")])
        self.assertNotIn("end", [e["ev"] for e in metric_lines(self.local)])  # it never ran
        self.assertEqual(json.loads((state / "place-bot-a.rec").read_text())["info"]["free"], 0)
        self.assertEqual(self.leftovers("bot-a"), [])

    def test_local_flag_and_placement_off_keep_the_run_here(self):
        self.busy_here()
        done = self.gate("--local", "python3 -m unittest")
        self.assertEqual(done.returncode, gate.REFUSED)
        self.busy_here(placement="off")
        done = self.gate("python3 -m unittest")
        self.assertEqual(done.returncode, gate.REFUSED)
        self.assertEqual((self.calls(), self.places()), ([], []))

    def test_where_prints_the_decision_and_starts_nothing(self):
        self.busy_here()
        done = subprocess.run([sys.executable, str(GATE), "where", "--json", "python3 -m unittest"], cwd=self.repo,
                              env=self.env, capture_output=True, text=True, timeout=60)
        self.assertEqual(done.returncode, 0, done.stderr)
        said = json.loads(done.stdout)
        self.assertEqual((said["decision"], said["target"], said["why"]), ("remote", "bot-b", "local_busy"))
        self.assertEqual(set(self.calls()), {"probe"})
        self.assertEqual(metric_lines(self.local), [])
        done = subprocess.run([sys.executable, str(GATE), "where", "echo hi"], cwd=self.repo, env=self.env,
                              capture_output=True, text=True, timeout=60)
        self.assertIn("Runs here, on caller-box: it starts no test run.", done.stdout)
        self.assertIn("Here: queue with --wait, else refuse.", done.stdout)


class RunTimesTest(unittest.TestCase):
    def test_runs_are_timed_from_submit_and_grouped_by_placement(self):
        ev = lambda ev, run, **f: {"ev": ev, "run_id": run, **f}
        events = [
            ev("admit", "a", pool="heavy", outcome="admitted", wait_s=300), ev("end", "a", run_s=60),  # before
            ev("place", "b", decision="local"), ev("admit", "b", pool="heavy", outcome="admitted", wait_s=0),
            ev("end", "b", run_s=60),
            ev("place", "c", decision="remote"), ev("remote", "c", target="bot", probe_ms=1000, upload_s=2,
                                                       start_s=1, remote_wait_s=1, path_error="none"),
            ev("end", "c", run_s=50),
            ev("admit", "d", pool="heavy", outcome="admitted", wait_s=0), ev("end", "d", source="other-host"),
        ]
        times = gate.run_times(events)
        self.assertEqual(set(times), {"unplaced", "placed_local", "placed_remote"})
        self.assertEqual((times["unplaced"]["start_s"]["p50"], times["unplaced"]["finish_s"]["p50"]), (300, 360))
        self.assertEqual((times["placed_remote"]["start_s"]["p50"], times["placed_remote"]["finish_s"]["p50"]), (5.0, 55.0))
        self.assertEqual(times["placed_local"]["finish_s"]["n"], 1)



if __name__ == "__main__":
    unittest.main()
