from contextlib import ExitStack
import fcntl
import importlib.util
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

RELAXED = {"cpu_pressure_pct": 101, "load_per_cpu": 10_000, "min_mem_available_pct": 0, "max_disk_used_pct": 101}
OVERLOADED = {**RELAXED, "cpu_pressure_pct": -1, "load_per_cpu": -1}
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
        gate.write_json(self.config / "config.json", {**FAST_WAITS, **values, **extra})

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
        self.env["DESK_ROOT"] = str(home / "desks")
        return ("launch-spawn", "--name", "child", "--cwd", str(home), "--", "claude")

    def account_host(self, signed_in=True):
        """A host with an hfs Claude profile, a routed template and a stand-in CLI that reports sign-in."""
        home = Path(self.env["HOME"])
        profiles = home / ".config/ai-accounts/profiles"
        profiles.mkdir(parents=True)
        profiles.chmod(0o700)
        isolated = (home / "isolated-claude").resolve()
        isolated.mkdir()
        isolated.chmod(0o700)
        (profiles / "hfs.json").write_text(json.dumps({"label": "hfs", "claude": str(isolated), "codex": None}))
        (profiles / "hfs.json").chmod(0o600)
        template = Path(self.env["XDG_CONFIG_HOME"]) / "herdr-core/templates/claude.md"
        template.parent.mkdir(parents=True)
        template.write_text(f"---\ncommand: {home}/.local/bin/herdr-account claude claude\n---\n")
        cli = home / ".local/share/herdr-tools/bin/claude"
        cli.parent.mkdir(parents=True)
        status = json.dumps({"loggedIn": signed_in, "authMethod": "claude.ai"})
        cli.write_text(f"#!/bin/sh\nprintf '%s\\n' '{status}'\n")
        cli.chmod(0o755)
        for desk in ("tooling", "other"):
            (home / "desks" / desk / "work").mkdir(parents=True)
            (home / "desks" / desk / "DESK.md").write_text("# desk\n")
        return isolated

    def cut_over(self, cutover=True):
        policy = Path(self.env["XDG_CONFIG_HOME"]) / "desk/accounts.json"
        policy.parent.mkdir(parents=True, exist_ok=True)
        policy.write_text(json.dumps({"desks": {"tooling": {
            "accounts": ["hfs", "lovely"], "mode": "balance", "cutover": cutover}}}))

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

    def test_account_launch_sends_only_profile_environment_to_core(self):
        launch = self.capacity_launch()
        home = Path(self.env["HOME"])
        isolated = self.account_host()
        hc = home / ".local/bin/hc"
        request = home / "request.json"
        reply = json.dumps({"id": 1, "result": {"address": "t1", "first_message": {"sent": True}}})
        hc.write_text('#!/bin/sh\n[ "$1" = connect ] || exit 4\n'
                      f'cat > "$HOME/request.json"\nprintf "%s\\n" \'{reply}\'\n')
        account = (*launch[:-2], "--account", "hfs", *launch[-2:], "Do work")
        self.limits({**RELAXED, "min_mem_available_pct": 101})
        self.assertEqual(self.gate(*account).returncode, gate.REFUSED)
        self.assertFalse(request.exists())
        self.limits(RELAXED)
        allowed = self.gate(*account)
        self.assertEqual(allowed.returncode, 0, allowed.stderr)
        self.assertEqual(json.loads(allowed.stdout)["address"], "t1")
        sent = json.loads(request.read_text())
        self.assertEqual(sent["method"], "terminal.run")
        self.assertEqual(sent["params"]["env"],
                         {"CLAUDE_CONFIG_DIR": str(isolated), "HERDR_AGENT_HOME": str(isolated)})
        self.assertEqual(sent["params"]["argv"], ["claude", "Do work"])

    def test_capacity_launch_passes_model_options_without_changing_account(self):
        launch = self.capacity_launch()
        isolated = self.account_host()
        home = Path(self.env["HOME"])
        reply = json.dumps({"id": 1, "result": {"address": "t1", "first_message": {"sent": True}}})
        hc = home / ".local/bin/hc"
        hc.write_text('#!/bin/sh\n[ "$1" = connect ] || exit 4\n'
                      'cat > "$HOME/request.json"\n'
                      f"printf '%s\\n' '{reply}'\n")
        opts = ("--model", "fable", "--effort", "high")
        for account in ((), ("--account", "hfs")):
            result = self.gate(*launch[:-2], *opts, *account, *launch[-2:], "Do work")
            self.assertEqual(result.returncode, 0, result.stderr)
            params = json.loads((home / "request.json").read_text())["params"]
            self.assertEqual(params["argv"], ["claude", "Do work"])
            self.assertEqual(params["env"]["HERDR_AGENT_MODEL"], "fable")
            self.assertEqual(params["env"]["HERDR_AGENT_EFFORT"], "high")
            self.assertEqual(params["env"].get("HERDR_AGENT_HOME"), str(isolated) if account else None)
        refused = self.gate(*launch[:-2], "--effort", "ultra", *launch[-2:], "Do work")
        self.assertEqual(refused.returncode, 2)
        self.assertIn("--effort for claude", refused.stderr)

    def test_capacity_launch_passes_one_claude_desk_read_root(self):
        launch = self.capacity_launch()
        self.account_host()
        home = Path(self.env["HOME"]).resolve()
        root = home / "desks" / "other"
        hc = home / ".local/bin/hc"
        request = home / "request.json"
        reply = json.dumps({"id": 1, "result": {"address": "t1"}})
        hc.write_text("#!/bin/sh\n[ \"$1\" = connect ] || exit 4\n"
                      f"cat > \"$HOME/request.json\"\nprintf '%s\\n' '{reply}'\n")
        for agent, scope in (("codex", root), ("claude", root.with_name("oth*"))):
            denied = self.gate(*launch[:-2], "--allow-read", str(scope), "--", agent, "Do work")
            self.assertEqual(denied.returncode, 2, denied.stderr)
            self.assertIn("--allow-read", denied.stderr)
            self.assertFalse(request.exists())
        allowed = self.gate(*launch[:-2], "--allow-read", str(root), *launch[-2:], "Do work")
        self.assertEqual(allowed.returncode, 0, allowed.stderr)
        sent = json.loads(request.read_text())
        self.assertEqual(sent["method"], "terminal.run")
        self.assertEqual(sent["params"]["argv"], ["claude", "Do work"])
        self.assertEqual(sent["params"]["env"], {"HERDR_AGENT_ALLOW_READ": str(root)})

    def test_launch_spawn_refuses_personal_at_a_cut_over_desk(self):
        launch = self.capacity_launch()
        self.account_host(signed_in=False)
        home = Path(self.env["HOME"])

        def at(desk, *account):
            argv = list(launch)
            argv[argv.index("--cwd") + 1] = str(home / "desks" / desk / "work")
            return self.gate(*argv[:-2], *account, *argv[-2:], "Do work")
        for cutover, desk, allowed in ((True, "tooling", False), (True, "other", True), (False, "tooling", True)):
            with self.subTest(cutover=cutover, desk=desk):
                self.cut_over(cutover)
                result = at(desk)
                if allowed:
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertIn("run", result.stdout.splitlines())
                else:
                    self.assertEqual((result.returncode, result.stdout), (2, ""))
                    self.assertIn("runs claude only on hfs or lovely", result.stderr)
        self.cut_over()
        refused = at("tooling", "--account", "hfs")  # hfs is signed out
        self.assertEqual((refused.returncode, refused.stdout), (2, ""))
        self.assertIn("signed out", refused.stderr)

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
        release = Path(self.directory.name) / "release"
        holder_command = (
            "import sys; from pathlib import Path; sys.stdin.read(); "
            "Path(sys.argv[1]).write_text('released')"
        )
        with subprocess.Popen(
            [sys.executable, str(GATE), "run", "--name", "holder", "--",
             sys.executable, "-c", holder_command, str(release)],
            env=self.env, stdin=subprocess.PIPE,
        ) as holder:
            try:
                self.await_status("holder")
                with subprocess.Popen(
                    [sys.executable, str(GATE), "run", "--wait", "--",
                     "cat", str(release)],
                    env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                ) as waiter:
                    try:
                        waiting = self.read_until(waiter, "gate: waiting")
                        holder.stdin.close()
                        stdout, stderr = waiter.communicate(timeout=60)
                        self.assertEqual(waiter.returncode, 0, waiting + stderr)
                        self.assertEqual(stdout, "released")
                        self.assertRegex(waiting + stderr, r"admitted after \d+s\.")
                        self.assertEqual(holder.wait(timeout=10), 0)
                    finally:
                        waiter.kill()
            finally:
                holder.kill()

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

    def test_a_waiter_stopped_inside_snapshot_does_not_hold_the_line(self):
        root = Path(self.directory.name)
        state = Path(self.env["XDG_STATE_HOME"]) / "resource-gate"
        state.mkdir(parents=True)
        instrumented = root / "resource-gate.py"
        instrumented.write_text(GATE.read_text().replace(
            "def snapshot() -> dict:\n",
            "def snapshot() -> dict:\n"
            '    if (STATE / f"wait-{os.getpid()}.json").exists():\n'
            '        print("stopping in snapshot", file=sys.stderr, flush=True)\n'
            "        os.kill(os.getpid(), signal.SIGSTOP)\n",
            1,
        ))
        ran = root / "ran"
        with (state / "heavy-1.lock").open("a") as slot:
            fcntl.flock(slot, fcntl.LOCK_EX)
            stopped = subprocess.Popen([sys.executable, str(instrumented), "run", "--wait", "--", "false"],
                                       env=self.env, stderr=subprocess.PIPE, text=True)
            try:
                self.read_until(stopped, "stopping in snapshot")
                fcntl.flock(slot, fcntl.LOCK_UN)
                newer = subprocess.run([sys.executable, str(GATE), "run", "--wait", "--max-wait", "6",
                                        "--", "touch", str(ran)],
                                       env=self.env, capture_output=True, text=True, timeout=10)
                self.assertEqual((newer.returncode, ran.exists()), (0, True), newer.stderr)
            finally:
                stopped.kill()
                stopped.communicate(timeout=10)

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

    def test_raising_slots_admits_a_queued_waiter_while_the_holder_still_runs(self):
        for pool, key in (("heavy", "heavy_slots"), ("job", "job_slots")):
            with self.subTest(pool=pool):
                self.env["XDG_STATE_HOME"] = str(Path(self.directory.name) / f"state-{pool}")
                self.limits(RELAXED, **{key: 1})
                log = Path(self.directory.name) / f"raised-{pool}"
                holder = subprocess.Popen([sys.executable, str(GATE), "run", "--pool", pool, "--name", "holder",
                                           "--", "sleep", "60"],
                                          env=self.env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                waiter = None
                try:
                    self.await_status("holder")
                    waiter = subprocess.Popen([sys.executable, str(GATE), "run", "--pool", pool, "--wait", "--name",
                                               "queued", "--", "sh", "-c", f"echo queued >> {log}"],
                                              env=self.env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                                              text=True)
                    self.read_until(waiter, "gate: waiting")
                    self.await_status(f"wait:{pool}")
                    self.limits(RELAXED, **{key: 2})
                    _, err = waiter.communicate(timeout=30)
                    self.assertEqual(waiter.returncode, 0, err)
                    self.assertEqual(log.read_text().split(), ["queued"])
                    self.assertIsNone(holder.poll(), "the holder ended, so the raise was not what admitted the waiter")
                finally:
                    if waiter:
                        waiter.kill()
                        waiter.communicate()
                    holder.kill()
                    holder.wait()

    def test_a_config_broken_while_queued_ends_the_wait_without_running(self):
        holder = self.hold_slot()
        ran = Path(self.directory.name) / "ran"
        waiter = subprocess.Popen([sys.executable, str(GATE), "run", "--wait", "--", "touch", str(ran)],
                                  env=self.env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
        try:
            self.read_until(waiter, "gate: waiting")
            (self.config / "config.json").write_text("{not json")
            _, err = waiter.communicate(timeout=30)
            self.assertEqual(waiter.returncode, gate.CONFIG_ERROR, err)
            self.assertIn("is not valid JSON", err)
            self.assertFalse(ran.exists())
            self.assertNotIn("wait:heavy", self.gate("status").stdout + self.gate("status").stderr)
        finally:
            waiter.kill()
            waiter.communicate()
            holder.kill()
            holder.wait()

    def test_invalid_config_during_poll_prevents_admission(self):
        self.assert_invalid_config_at_wake()

    def test_invalid_config_at_max_wait_wins_over_timeout(self):
        self.assert_invalid_config_at_wake(max_wait=0.1)

    def test_invalid_config_at_job_deadline_wins_over_expiry(self):
        self.assert_invalid_config_at_wake(job_lifetime=0.1)

    def assert_invalid_config_at_wake(self, max_wait=None, job_lifetime=None):
        self.limits(OVERLOADED, min_mem_available_pct=101)
        pool = "job" if job_lifetime else "heavy"
        state = Path(self.env["XDG_STATE_HOME"]) / "resource-gate"
        record = gate.lease_record(pool, "queued", "true")
        if job_lifetime:
            record.update(job_control="control-queued", terminal="")
        clock = [100.0]
        record["started"] = clock[0]

        def sleep(seconds):
            (self.config / "config.json").write_text("{not json")
            clock[0] += seconds

        with (unittest.mock.patch.object(gate, "STATE", state),
              unittest.mock.patch.object(gate, "CONFIG", self.config),
              unittest.mock.patch.object(gate, "overloads", return_value=["still busy"] if max_wait else []),
              unittest.mock.patch.object(gate.time, "sleep", side_effect=sleep),
              unittest.mock.patch.object(gate.time, "time", side_effect=lambda: clock[0]),
              unittest.mock.patch.object(gate.time, "monotonic", side_effect=lambda: clock[0]),
              self.assertRaisesRegex(gate.ConfigError, "is not valid JSON")):
            fd = gate.wait_for(pool, record, gate.settings(), ["busy"], max_wait, "true",
                               job_deadline=clock[0] + job_lifetime if job_lifetime else None)
            if fd is not None:
                os.close(fd)
        self.assertFalse(list(state.glob("*.json")))

    def test_invalid_config_during_remote_probe_discards_ready_remote(self):
        state = Path(self.env["XDG_STATE_HOME"]) / "resource-gate"
        record = gate.lease_record("heavy", "queued", "true")
        ship = unittest.mock.Mock(return_value=0)

        def retry_remote():
            (self.config / "config.json").write_text("{not json")
            return ship

        with (unittest.mock.patch.object(gate, "STATE", state),
              unittest.mock.patch.object(gate, "CONFIG", self.config),
              unittest.mock.patch.object(gate, "overloads", return_value=["busy"]),
              self.assertRaisesRegex(gate.ConfigError, "is not valid JSON")):
            result = gate.wait_for("heavy", record, gate.settings(), ["busy"], 3, "true", retry_remote)
            if callable(result):
                result()
        ship.assert_not_called()
        self.assertFalse(list(state.glob("wait-*.json")))

    def test_lowering_slots_counts_a_holder_above_the_new_limit_and_preserves_fifo(self):
        self.limits(RELAXED, heavy_slots=2)
        log = Path(self.directory.name) / "order"
        state = Path(self.env["XDG_STATE_HOME"]) / "resource-gate"
        processes = []
        try:
            first = self.hold_slot()
            processes.append(first)
            second = subprocess.Popen([sys.executable, str(GATE), "run", "--name", "second-holder",
                                       "--", "sleep", "30"], env=self.env)
            processes.append(second)
            self.await_status("second-holder")
            older = self.waiter("older", log)
            processes.append(older)
            self.await_status("older")
            newer = self.waiter("newer", log)
            processes.append(newer)
            self.await_status("newer")
            self.limits(RELAXED, heavy_slots=1)
            first.terminate()
            first.wait(timeout=10)
            self.assertTrue((state / "heavy-2.json").exists())
            marker = state / f"wait-{older.pid}.json"
            # Wait for two polls with the lowered limit before releasing slot 2.
            previous = marker.stat().st_mtime_ns
            deadline = time.monotonic() + 5
            for _ in range(2):
                while time.monotonic() < deadline:
                    self.assertFalse(log.exists(), "a waiter ran while slot 2 was still held")
                    current = marker.stat().st_mtime_ns
                    if current != previous:
                        previous = current
                        break
                    time.sleep(0.02)
                else:
                    self.fail("queued waiter stopped polling")
            second.terminate()
            second.wait(timeout=10)
            for waiter in (older, newer):
                _, err = waiter.communicate(timeout=10)
                self.assertEqual(waiter.returncode, 0, err)
            self.assertEqual(log.read_text().split(), ["older", "newer"])
        finally:
            for process in processes:
                if process.poll() is None:
                    process.terminate()
                process.communicate(timeout=10)

    def test_lowering_slots_counts_held_locks_on_both_sides_of_the_limit(self):
        self.limits(RELAXED, heavy_slots=3)
        state = Path(self.env["XDG_STATE_HOME"]) / "resource-gate"
        state.mkdir(parents=True)
        ran = Path(self.directory.name) / "ran"
        with ExitStack() as locks:
            slots = [locks.enter_context((state / f"heavy-{slot}.lock").open("a")) for slot in (1, 2, 3)]
            for slot in slots:
                fcntl.flock(slot, fcntl.LOCK_EX)
            with subprocess.Popen([sys.executable, str(GATE), "run", "--pool", "heavy", "--wait",
                                   "--max-wait", "2", "--", "touch", str(ran)],
                                  env=self.env, stderr=subprocess.PIPE, text=True) as waiter:
                try:
                    self.read_until(waiter, "gate: waiting")
                    self.limits(RELAXED, heavy_slots=2)
                    fcntl.flock(slots[0], fcntl.LOCK_UN)
                    _, err = waiter.communicate(timeout=10)
                    self.assertEqual((waiter.returncode, ran.exists()), (gate.REFUSED, False), err)
                finally:
                    waiter.kill()

    def test_config_broken_while_waiting_for_admission_mutex_prevents_admission(self):
        state = Path(self.env["XDG_STATE_HOME"]) / "resource-gate"
        state.mkdir(parents=True)
        ran = Path(self.directory.name) / "ran"
        with (state / "heavy-1.lock").open("a") as slot, (state / ".heavy-admission.lock").open("a") as mutex:
            fcntl.flock(slot, fcntl.LOCK_EX)
            with subprocess.Popen([sys.executable, str(GATE), "run", "--pool", "heavy", "--wait",
                                   "--max-wait", "10", "--", "touch", str(ran)],
                                  env=self.env, stderr=subprocess.PIPE, text=True) as waiter:
                try:
                    self.read_until(waiter, "gate: waiting")
                    fcntl.flock(mutex, fcntl.LOCK_EX)
                    marker = state / f"wait-{waiter.pid}.json"
                    previous = marker.stat().st_mtime_ns
                    deadline = time.monotonic() + 5
                    while marker.stat().st_mtime_ns == previous:
                        self.assertLess(time.monotonic(), deadline, "queued waiter stopped polling")
                        time.sleep(0.02)
                    (self.config / "config.json").write_text("{not json")
                    fcntl.flock(slot, fcntl.LOCK_UN)
                    fcntl.flock(mutex, fcntl.LOCK_UN)
                    _, err = waiter.communicate(timeout=10)
                    self.assertEqual((waiter.returncode, ran.exists()), (gate.CONFIG_ERROR, False), err)
                    self.assertIn("is not valid JSON", err)
                    self.assertFalse(list(state.glob("*.json")))
                    fcntl.flock(slot, fcntl.LOCK_EX | fcntl.LOCK_NB)
                finally:
                    waiter.kill()

    def test_max_wait_expires_while_admission_mutex_is_held(self):
        state = Path(self.env["XDG_STATE_HOME"]) / "resource-gate"
        state.mkdir(parents=True)
        ran = Path(self.directory.name) / "ran"
        with (state / ".heavy-admission.lock").open("a") as mutex:
            fcntl.flock(mutex, fcntl.LOCK_EX)
            waiter = subprocess.run([sys.executable, str(GATE), "run", "--wait", "--max-wait", "1",
                                     "--", "touch", str(ran)], env=self.env, capture_output=True,
                                    text=True, timeout=5)
        self.assertEqual((waiter.returncode, ran.exists()), (gate.REFUSED, False), waiter.stderr)
        self.assertFalse(list(state.glob("wait-*.json")))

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

    def test_run_fails_when_a_command_fails_inside_a_pipe(self):
        piped = self.gate("run", "sh -c 'echo ran; exit 7' | tail -n 1")
        self.assertEqual((piped.returncode, piped.stdout.strip()), (7, "ran"))
        self.assertEqual(self.gate("run", "true | tail -n 1").returncode, 0)
        prefixed = self.gate("run", "--", "CODE=6", "sh", "-c", "exit $CODE")
        self.assertEqual(prefixed.returncode, 6)

    def test_run_uses_bash_for_pipefail_when_the_shell_is_plain_sh(self):
        with unittest.mock.patch.dict(os.environ, {"SHELL": "/bin/sh"}), \
                unittest.mock.patch.object(gate.shutil, "which", return_value="/usr/bin/bash"):
            self.assertEqual(gate.command_argv(["false | tail"]), ["/usr/bin/bash", "-o", "pipefail", "-c", "false | tail"])
        with unittest.mock.patch.dict(os.environ, {"SHELL": "/bin/sh"}), \
                unittest.mock.patch.object(gate.shutil, "which", return_value=None):
            self.assertEqual(gate.command_argv(["false | tail"]), ["/bin/sh", "-c", "false | tail"])
        with unittest.mock.patch.dict(os.environ, {"SHELL": "/usr/bin/fish"}):
            self.assertEqual(gate.command_argv(["false | tail"]), ["/usr/bin/fish", "-c", "false | tail"])
        with unittest.mock.patch.dict(os.environ, {"SHELL": "/bin/zsh"}):
            self.assertEqual(gate.command_argv(["A=1", "x y"]), ["/bin/zsh", "-o", "pipefail", "-c", "A=1 'x y'"])
        self.assertEqual(gate.command_argv(["pytest", "-q"]), ["pytest", "-q"])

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


class ConfigFailClosedTest(unittest.TestCase):
    """A config.json that is there but unusable admits nothing; only an absent one means the built-in limits."""

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        root = Path(self.directory.name)
        self.env = {**os.environ, "HOME": str(root), "XDG_STATE_HOME": str(root / "state"),
                    "XDG_CONFIG_HOME": str(root / "config"), "HC_TERMINAL_ID": "t9z"}
        self.env.pop("GATE_LEASE", None)
        self.config = root / "config/resource-gate/config.json"
        self.config.parent.mkdir(parents=True)
        self.ran = root / "ran"

    gate = GateProcessTest.gate
    hook = GateProcessTest.hook

    def assert_refuses(self, needle):
        for args in (("run", "--", "touch", str(self.ran)), ("run", "--pool", "job", "--", "touch", str(self.ran)),
                     ("job", "name", "touch", str(self.ran)), ("check", "spawn"), ("status",)):
            result = self.gate(*args)
            self.assertEqual(result.returncode, 78, (args, result.stdout, result.stderr))
            self.assertIn(str(self.config), result.stderr)
            self.assertIn(needle, result.stderr)
            self.assertNotIn("Traceback", result.stderr)
        self.assertFalse(self.ran.exists())
        for command in ("npx jest", "pytest tests/test_x.py::test_one", "hc run --bg claude 'task'",
                        "git worktree add ../wt"):
            decision = self.hook(command)
            self.assertEqual(decision["permissionDecision"], "deny", command)
            self.assertIn(str(self.config), decision["permissionDecisionReason"])
        self.assertIsNone(self.hook("git status"))
        # The kill switch does not need the limits, so it still works.
        self.assertEqual(self.gate("off", "config under repair").returncode, 0)
        self.assertIsNone(self.hook("npx jest"))
        self.assertEqual(self.gate("on").returncode, 0)

    def test_a_config_that_is_not_json_refuses(self):
        self.config.write_text('{"heavy_slots": 4')
        self.assert_refuses("not valid JSON")

    def test_a_config_that_is_not_an_object_refuses(self):
        for text in ("[]", "null", "3", '"heavy"'):
            with self.subTest(text=text):
                self.config.write_text(text)
                self.assert_refuses("must hold a JSON object")

    @unittest.skipIf(os.geteuid() == 0, "root reads any file")
    def test_a_config_that_cannot_be_read_refuses(self):
        self.config.write_text(json.dumps(RELAXED))
        self.config.chmod(0o000)
        self.addCleanup(self.config.chmod, 0o600)
        self.assert_refuses("cannot read")

    def test_a_config_that_links_to_a_missing_file_refuses(self):
        self.config.symlink_to(self.config.parent / "moved-away.json")
        self.assert_refuses("does not exist")

    @unittest.skipIf(os.geteuid() == 0, "root reads any folder")
    def test_a_config_folder_that_cannot_be_read_refuses(self):
        self.config.write_text(json.dumps(RELAXED))
        self.config.parent.chmod(0o000)
        self.addCleanup(self.config.parent.chmod, 0o700)
        for args in (("run", "--", "touch", str(self.ran)), ("check", "spawn"), ("status",)):
            result = self.gate(*args)
            self.assertEqual(result.returncode, 78, (args, result.stderr))
            self.assertNotIn("Traceback", result.stderr)
        self.assertFalse(self.ran.exists())
        for command in ("npx jest", "hc run --bg claude 'task'", "git worktree add ../wt"):
            self.assertEqual(self.hook(command)["permissionDecision"], "deny", command)
        self.assertIsNone(self.hook("git status"))

    def test_a_value_of_the_wrong_kind_refuses(self):
        for values, needle in (
            ({"cpu_pressure_pct": "40"}, "cpu_pressure_pct"),
            ({"heavy_slots": None}, "heavy_slots"),
            ({"heavy_slots": True}, "heavy_slots"),
            ({"min_mem_available_pct": float("nan")}, "min_mem_available_pct"),
            ({"max_disk_used_pct": [90]}, "max_disk_used_pct"),
            ({"remote_order": "bot-a"}, "remote_order"),
            ({"remote_repos": {"akasha": True}}, "remote_repos"),
            ({"remote_memory_max": "lots"}, "remote_memory_max"),
        ):
            with self.subTest(values=values):
                self.config.write_text(json.dumps({**RELAXED, **values}))
                self.assert_refuses(needle)

    def test_an_absent_config_uses_the_built_in_limits_and_says_so(self):
        with unittest.mock.patch.object(gate, "CONFIG", self.config.parent):
            self.assertEqual(gate.settings(), gate.DEFAULTS)
        status = self.gate("status")
        self.assertEqual(status.returncode, 0, status.stderr)
        self.assertIn("using the built-in limits", status.stdout)
        result = self.gate("run", "--", "touch", str(self.ran))
        # A loaded test host may refuse on the built-in limits; either way the run says which limits it used.
        self.assertIn(result.returncode, (0, 75), result.stderr)
        self.assertIn(f"no {self.config}", result.stderr)
        self.assertIn("using the built-in limits", result.stderr)
        self.assertEqual(self.ran.exists(), result.returncode == 0)

    def test_a_valid_config_is_used_without_a_note(self):
        self.config.write_text(json.dumps({**RELAXED, "heavy_slots": 1}))
        result = self.gate("run", "--", "touch", str(self.ran))
        self.assertEqual((result.returncode, result.stderr), (0, ""))
        self.assertTrue(self.ran.exists())
        self.assertNotIn("built-in limits", self.gate("status").stdout)

    def test_a_lease_file_of_the_wrong_shape_does_not_open_the_hook(self):
        self.config.write_text(json.dumps({**RELAXED, "heavy_slots": 1}))
        state = Path(self.env["XDG_STATE_HOME"]) / "resource-gate"
        state.mkdir(parents=True)
        good = {"pool": "heavy", "slot": 1, "pid": os.getpid(), "terminal": "t1", "name": "n", "command": "c",
                "cwd": "/", "started": time.time(), "source": ""}
        without_started = {key: value for key, value in good.items() if key != "started"}
        shapes = [{}, [], {"pid": "12"}, {"pid": os.getpid()}, {"pid": os.getpid(), "pool": "heavy"},
                  {"pid": os.getpid(), "pool": "wait:heavy"}, without_started, {**good, "started": "x"},
                  {**good, "pid": 10 ** 30}, {**good, "pid": True}, {**good, "terminal": None},
                  {**good, "slot": "1"}, {**good, "acquired": "now"}, {**good, "source": 3}]
        for shape in shapes:
            for name in ("heavy-1.json", "wait-7.json"):
                with self.subTest(shape=shape, name=name):
                    (state / name).write_text(json.dumps(shape))
                    for command in ("npx jest", "pytest tests/test_x.py::test_one"):
                        self.assertEqual(self.hook(command)["permissionDecision"], "deny")
                    status = self.gate("status")
                    self.assertEqual(status.returncode, 0, status.stderr)
                    (state / name).unlink()
        # A lease of the right shape still counts.
        (state / "heavy-1.json").write_text(json.dumps(good))
        self.assertIn("all 1 heavy slots are in use", self.hook("npx jest")["permissionDecisionReason"])

    def test_the_hook_denies_a_gated_command_when_the_gate_itself_fails(self):
        import contextlib
        import io

        def hooked(command):
            out = io.StringIO()
            call = json.dumps({"tool_name": "Bash", "tool_input": {"command": command}})
            with unittest.mock.patch("sys.stdin", io.StringIO(call)), contextlib.redirect_stdout(out), \
                    unittest.mock.patch.object(gate, "snapshot", side_effect=RuntimeError("no host numbers")), \
                    unittest.mock.patch.object(gate, "CONFIG", self.config.parent), \
                    unittest.mock.patch.object(gate, "OFF", self.config.parent / "off"):
                self.assertEqual(gate.hook(), 0)
            return json.loads(out.getvalue())["hookSpecificOutput"] if out.getvalue() else None

        self.config.write_text(json.dumps({**RELAXED, "heavy_slots": 1}))
        for command in ("npx jest", "pytest tests/test_x.py::test_one", "hc run --bg claude 'task'",
                        "git worktree add ../wt"):
            decision = hooked(command)
            self.assertEqual(decision["permissionDecision"], "deny", command)
            self.assertIn("no host numbers", decision["permissionDecisionReason"])
            self.assertIn("gate off", decision["permissionDecisionReason"])
        self.assertIsNone(hooked("git status"))


class BackgroundJobTest(unittest.TestCase):
    # Exercise the real supervisor and process group with a short grace in scratch state.
    limits = GateProcessTest.limits
    gate = GateProcessTest.gate
    tearDown = GateProcessTest.tearDown

    def setUp(self):
        GateProcessTest.setUp(self)
        root = Path(self.directory.name)
        bindir = root / "bin"
        bindir.mkdir()
        self.events = root / "messages"
        self.missing = root / "missing"
        self.ready = root / "ready"
        self.term = root / "term"
        self.survived = root / "survived"
        fake = bindir / "hc"
        fake.write_text(r"""#!/bin/sh
if [ "$1" = get ]; then
    if [ -f "$JOB_MISSING" ]; then
        printf '%s\n' '{"error":{"kind":"not_found"}}' >&2
        exit 3
    fi
    printf '{}\n'
else
    printf '%s\n' "$*" >> "$JOB_MESSAGES"
fi
""")
        fake.chmod(0o755)
        self.env.update(PATH=f"{bindir}:{self.env['PATH']}", JOB_MESSAGES=str(self.events),
                        JOB_MISSING=str(self.missing))

    def supervised(self, seconds, *, leader_exits=False):
        loader = (
            "import importlib.util, sys; "
            f"s = importlib.util.spec_from_file_location('gate', {str(GATE)!r}); "
            "g = importlib.util.module_from_spec(s); s.loader.exec_module(g); "
            "g.JOB_STOP_GRACE = 0.2; sys.exit(g.main())"
        )
        program = (
            "import os, pathlib, signal, time\n"
            "def on_term(*_):\n"
            f"    pathlib.Path({str(self.term)!r} + str(os.getpid())).touch()\n"
            "signal.signal(signal.SIGTERM, on_term)\n"
            "if os.fork() == 0:\n"
            f"    pathlib.Path({str(self.ready)!r}).touch()\n"
            "    time.sleep(4)\n"
            f"    pathlib.Path({str(self.survived)!r}).touch()\n"
            + ("" if leader_exits else "else: time.sleep(4)\n")
        )
        proc = subprocess.Popen([sys.executable, "-c", loader, "run", "--wait", "--pool", "job",
                                 "--job-lifetime", str(seconds), "--name", "poller", "--",
                                 sys.executable, "-c", program], env=self.env,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(proc.wait, 8)
        deadline = time.monotonic() + 3
        while not self.ready.exists():
            self.assertIsNone(proc.poll())
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.01)
        return proc

    def assert_stopped(self, proc, code, reason, *, term_count=2):
        self.assertEqual(proc.wait(timeout=4), code)
        self.assertEqual(len(list(self.term.parent.glob("term*"))), term_count)
        self.assertIn(f"send t9z gate job poller: {reason}", self.events.read_text())
        self.assertEqual(json.loads(self.gate("status", "--json").stdout)["leases"], [])
        self.assertFalse(self.survived.exists())

    def test_job_lifetime_terminates_group_and_releases_lease(self):
        proc = self.supervised(1)
        self.assert_stopped(proc, 124, "maximum lifetime expired")

    def test_job_lifetime_outlasts_the_original_command(self):
        proc = self.supervised(1, leader_exits=True)
        self.assert_stopped(proc, 124, "maximum lifetime expired", term_count=1)

    def test_status_requests_shutdown_when_holder_disappears(self):
        proc = self.supervised(20)
        self.missing.touch()
        self.assertEqual(self.gate("status", "--json").returncode, 0)
        self.assert_stopped(proc, 143, "the holder terminal closed")

    def test_acquire_requests_shutdown_when_holder_disappears(self):
        proc = self.supervised(20)
        self.missing.touch()
        self.assertEqual(self.gate("run", "--pool", "narrow", "--", "true").returncode, 0)
        self.assert_stopped(proc, 143, "the holder terminal closed")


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
import base64, json, os, subprocess, sys
args = sys.argv[1:]
if args[:2] == ["machine", "ls"]:
    names = [m for m in os.environ.get("FAKE_HC_MACHINES", "").split(",") if m]
    print(json.dumps({"machines": [{"name": m, "state": "connected"} for m in names]}))
    sys.exit(0)
def result(code, stdout=b"", stderr=b""):
    print(json.dumps({"code": code, "signal": None, "timed_out": False, "truncated": False,
                      "stdout": base64.b64encode(stdout).decode(), "stderr": base64.b64encode(stderr).decode()}))
    sys.exit(0)  # hc exec --json reports the destination status inside its result

assert args[:2] == ["exec", "--json"], args
args, on, piped = args[2:], None, False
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
if args[5:7] == ["probe", "-"] and on == os.environ.get("FAKE_HC_OPENS"):
    first = os.path.join(home, "first-probe")
    try:
        with open(first, "x"):
            pass
    except FileExistsError:
        pass
    else:
        result(0, json.dumps({"protocol": 2, "sandbox": True, "bounded_writes": True,
                              "free": 0, "heavy_slots": 2, "cpus": 8}).encode())
with open(os.path.join(os.environ["FAKE_HC_ROOT"], "calls.jsonl"), "a") as trace:
    trace.write(json.dumps({"argv": args[1:], "stdin": piped}) + "\n")
done = subprocess.run(args[1:], cwd=home, env=env, stdin=None if piped else subprocess.DEVNULL,
                      capture_output=True)
result(done.returncode, done.stdout, done.stderr)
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
if config.get("test_holder_exits_early") and sys.argv[1:3] == ["run", "--pool"]:
    sys.exit(0)
gate.HEARTBEAT_S = float(config.get("test_heartbeat_s", 60))
gate.REMOTE_LOG_BYTES = int(config.get("test_log_bytes", gate.REMOTE_LOG_BYTES))
if config.get("test_prelude"):
    gate.SNAPSHOT = "printf 'sandbox setup warning\\n' >&2\n" + gate.SNAPSHOT

def sandbox(work, limits=None):
    gate.REMOTE_JOB_ROOT = work
    (work / "tree").rename(work / "input")
    env = {"PATH": gate.REMOTE_PATH, "HOME": str(work / "home"), "TMPDIR": "/tmp", "LANG": "C.UTF-8"}
    if config.get("test_show_as_limit"):
        env["TEST_AS_LIMIT"] = str(limits[0])
    return ["env", "-i", *(f"{key}={value}" for key, value in env.items()),
            "sh", "-c", 'cd "$1" && shift && exec "$@"', "sh", str(work)]

launch_systemd = gate.launch_remote_unit
def launch(unit, runner):
    if config.get("test_real_systemd"):
        return launch_systemd(unit, runner)
    if config.get("test_never_launch"):
        # Simulate a unit acknowledged by systemd that never ran. Skip the startup grace.
        spec_file = gate.REMOTE_DIR / runner[-1] / "spec.json"
        os.utime(spec_file, (0, 0))
    else:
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
        self.bots = {"bot-a": self.home(self.root / "m/bot-a", heavy_slots=2),
                     "bot-b": self.home(self.root / "m/bot-b", heavy_slots=3)}
        for bot, home in self.bots.items():
            (home / ".config/desk").mkdir()
            (home / ".config/desk/machine").write_text(bot + "\n")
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
                    if key not in ("XDG_STATE_HOME", "XDG_CONFIG_HOME", "HC_TERMINAL_ID", gate.NESTED)}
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
        self.assertIn("running on bot-b: 2 free heavy slot(s) of 3", done.stderr)
        self.assertIn("inner\nchanged\nnew\n", done.stdout)
        listed = done.stdout.split("new\n", 1)[1]
        self.assertNotIn("ignored.log", listed)
        self.assertNotIn("gone.txt", listed)
        self.assertIn("\n0\n", listed)  # a clean one-commit git repo of the shipped tree
        lease = json.loads(done.stdout.strip().splitlines()[-1])
        self.assertEqual((lease["source"], lease["name"]), (f"caller-box:{self.repo}", "telegram-control@caller-box"))
        self.assertEqual(self.leftovers("bot-b"), [])  # its own run dir and the stale one
        self.assertEqual(self.leftovers("bot-a"), [])

    def test_a_remote_command_that_fails_inside_a_pipe_fails_the_run(self):
        done = self.gate("--remote", "bot-a", "sh -c 'echo ran; exit 7' | tail -n 1")
        self.assertEqual((done.returncode, done.stdout), (7, "ran\n"), done.stderr)
        self.assertIn("the command runs in its root", done.stderr)
        self.assertEqual(self.gate("--remote", "bot-a", "true | tail -n 1").returncode, 0)

    def test_a_subdirectory_caller_runs_there_and_is_told_so(self):
        sub = self.repo / "pkg/deep"
        sub.mkdir(parents=True)
        (sub / "here.txt").write_text("here\n")
        run = lambda command: subprocess.run([sys.executable, str(GATE), "run", "--remote", "bot-a", command], cwd=sub,
                                             env=self.env, capture_output=True, text=True, timeout=60)
        done = run("cat here.txt; test -f ../../committed.txt")
        self.assertEqual((done.returncode, done.stdout), (0, "here\n"), done.stderr)
        self.assertIn("the command runs in pkg/deep/ (the caller's directory, not the root)", done.stderr)
        (sub / "here.txt").unlink()  # nothing tracked is left there, so the directory is not shipped
        missing = run("true")
        self.assertEqual((missing.returncode, missing.stdout), (1, ""), missing.stderr)
        self.assertIn("the caller's directory (pkg/deep) is not in the shipped tree", missing.stderr)
        self.assertIn("the command did not start", missing.stderr)

    def test_setup_diagnostics_and_command_output_keep_their_streams(self):
        config = self.bots["bot-a"] / ".config/resource-gate/config.json"
        config.write_text(json.dumps({**RELAXED, "heavy_slots": 2, "test_prelude": True}))
        done = self.gate("--remote", "bot-a", "--wait", "echo command-output")
        self.assertEqual((done.returncode, done.stdout), (0, "command-output\n"), done.stderr)
        self.assertIn("sandbox setup warning\n", done.stderr)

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
        self.assertIn("expanded worktree is too large", done.stderr)
        self.assertNotIn("should-not-run", done.stdout)
        self.assertEqual(self.leftovers("bot-a"), [])

    def test_browser_request_prefers_a_free_chromium_host(self):
        browser = self.bots["bot-a"] / (
            ".cache/ms-playwright/chromium_headless_shell-1208/chrome-headless-shell-linux64/chrome-headless-shell"
        )
        browser.parent.mkdir(parents=True)
        browser.touch(mode=0o755)
        config = self.local / ".config/resource-gate/config.json"
        for order in ([], ["bot-b", "bot-a"]):
            with self.subTest(order=order):
                config.write_text(json.dumps({**RELAXED, "remote_order": order}))
                plain = self.gate("--remote", "auto", "echo plain")
                self.assertEqual(plain.returncode, 0, plain.stderr)
                self.assertIn("bot-b:", plain.stderr)
                browser_job = self.gate("--remote", "auto", "--needs", "browser", "echo browser")
                self.assertEqual(browser_job.returncode, 0, browser_job.stderr)
                self.assertIn("bot-a:", browser_job.stderr)

    def test_only_remote_browser_jobs_get_a_larger_address_space(self):
        config = self.bots["bot-a"] / ".config/resource-gate/config.json"
        config.write_text(json.dumps({**RELAXED, "test_show_as_limit": True}))
        for options, expected in (([], str(2 << 30)), (["--needs", "browser"], str(2 << 40))):
            with self.subTest(options=options):
                done = self.gate("--remote", "bot-a", *options, 'printf "%s" "$TEST_AS_LIMIT"')
                self.assertEqual((done.returncode, done.stdout), (0, expected), done.stderr)

    def test_browser_profile_refuses_old_runner_before_staging(self):
        old = self.bots["bot-a"] / ".local/bin/gate"
        probe = {"protocol": 2, "host": "bot-a", "cpus": 2, "heavy_slots": 1, "free": 1, "sandbox": True,
                 "bounded_writes": True}
        old.write_text("#!/bin/sh\necho '" + json.dumps(probe) + "'\n")
        done = self.gate("--remote", "bot-a", "--needs", "browser", "echo should-not-run")
        self.assertEqual((done.returncode, done.stdout), (1, ""))
        self.assertIn("no destination advertises the browser profile", done.stderr)
        calls = [json.loads(row) for row in (self.root / "calls.jsonl").read_text().splitlines()]
        self.assertEqual([call["argv"][4] for call in calls], ["probe"])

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
        self.assertIn("running on bot-b:", done.stderr)  # bot-a's remaining slot is reserved
        down = self.gate("--remote", "auto", "echo local", FAKE_HC_DOWN="bot-b")
        self.assertEqual((down.returncode, down.stdout), (1, ""))
        self.assertIn("bot-a: no free heavy slot (0 of 2): 1 of 2 heavy slots held", down.stderr)
        self.assertIn("bot-b: exit 1: hc: machine is not connected", down.stderr)

    def test_auto_ignores_stale_wait_markers_when_counting_free_slots(self):
        config = self.local / ".config/resource-gate/config.json"
        config.write_text(json.dumps({**RELAXED, "remote_order": ["bot-a"]}))
        state = self.bots["bot-a"] / ".local/state/resource-gate"
        state.mkdir(parents=True)
        pid = os.getpid()
        marker = state / f"wait-{pid}.json"
        marker.write_text(json.dumps({"pool": "wait:heavy", "pid": pid, "started": 1}))
        os.utime(marker, (1, 1))
        done = self.gate("--remote", "auto", "echo ran")
        self.assertEqual((done.returncode, done.stdout), (0, "ran\n"), done.stderr)
        self.assertIn("running on bot-a:", done.stderr)

    def test_auto_wait_checks_again_when_a_remote_slot_opens(self):
        config = self.local / ".config/resource-gate/config.json"
        config.write_text(json.dumps({**RELAXED, "remote_order": ["bot-a"],
                                      "heavy_slots": 1, "min_mem_available_pct": 101,
                                      "wait_poll_s": 0.1}))
        done = self.gate("--remote", "auto", "--wait", "--max-wait", "2", "--pool", "heavy",
                         "echo ran", FAKE_HC_OPENS="bot-a")
        self.assertEqual((done.returncode, done.stdout), (0, "ran\n"), done.stderr)
        self.assertIn("running on bot-a:", done.stderr)
        self.assertIn("bot-a: no free heavy slot", done.stderr)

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
        down = self.gate("--remote", "auto", "echo here", FAKE_HC_DOWN="bot-a,bot-b")
        self.assertEqual((down.returncode, down.stdout), (1, ""))
        self.assertIn("cannot run remotely:", down.stderr)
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
        config.write_text(json.dumps({**RELAXED, "heavy_slots": 2, "test_real_systemd": True}))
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
        config.write_text(json.dumps({**RELAXED, "heavy_slots": 2, "test_real_systemd": True}))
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
        config.write_text(json.dumps({**RELAXED, "heavy_slots": 2, "test_log_bytes": 4096}))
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
        config.write_text(json.dumps({**OVERLOADED, "heavy_slots": 2}))
        done = self.gate("--remote", "bot-a", "--wait", "echo should-not-run")
        self.assertEqual((done.returncode, done.stdout), (gate.REFUSED, ""))
        self.assertIn("heavy work refused", done.stderr)
        self.assertEqual(self.leftovers("bot-a"), [])

    def test_staging_refusal_uses_the_destination_status_and_stderr(self):
        root = self.bots["bot-a"] / ".cache/gate-remote-v2"
        for index in range(gate.REMOTE_MAX_STAGED):
            (root / f"20261210T000000-{index:08x}").mkdir(parents=True)
        done = self.gate("--remote", "bot-a", "--wait", "echo should-not-run")
        self.assertNotEqual(done.returncode, 0)
        self.assertEqual(done.stdout, "")
        self.assertIn("too many staged or running jobs", done.stderr)
        calls = [json.loads(row)["argv"][4] for row in (self.root / "calls.jsonl").read_text().splitlines()]
        self.assertEqual(calls, ["probe", "prepare"])

    def test_a_command_that_never_starts_cannot_pass(self):
        config = self.bots["bot-a"] / ".config/resource-gate/config.json"
        for fault in ("test_never_launch", "test_holder_exits_early"):
            with self.subTest(fault=fault):
                config.write_text(json.dumps({**RELAXED, "heavy_slots": 2, fault: True}))
                done = self.gate("--remote", "bot-a", "--wait", "echo should-not-run")
                self.assertNotEqual(done.returncode, 0)
                self.assertEqual(done.stdout, "")
                self.assertIn("command did not start on bot-a", done.stderr)
                self.assertEqual(self.leftovers("bot-a"), [])

    def test_a_guest_cannot_use_a_single_slot_host(self):
        dest = self.bots["bot-a"]
        (dest / ".config/resource-gate/config.json").write_text(json.dumps({**RELAXED, "heavy_slots": 1}))
        done = self.gate("--remote", "bot-a", "--wait", "echo should-not-run")
        self.assertEqual((done.returncode, done.stdout), (gate.REFUSED, ""), done.stderr)
        self.assertIn("reserves its last free heavy slot", done.stderr)
        local = subprocess.run([sys.executable, str(GATE), "run", "--pool", "heavy", "--", "echo", "local"],
                               env={**self.env, "HOME": str(dest)}, capture_output=True, text=True, timeout=10)
        self.assertEqual((local.returncode, local.stdout), (0, "local\n"), local.stderr)

    def test_a_guest_leaves_a_slot_for_local_work(self):
        dest = self.bots["bot-a"]
        local_env = {**self.env, "HOME": str(dest)}
        hold = subprocess.Popen([sys.executable, str(GATE), "run", "--remote", "bot-a", "--wait",
                                 "echo admitted; exec sleep 40"], cwd=self.repo,
                                env={**self.env, "HC_TERMINAL_ID": "caller-box/t123"},
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            lease = dest / ".local/state/resource-gate/heavy-1.json"
            deadline = time.monotonic() + 10
            while not lease.exists() and hold.poll() is None and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertTrue(lease.exists())
            self.assertEqual(json.loads(lease.read_text())["source"], f"caller-box/t123:{self.repo}")
            done = self.gate("--remote", "bot-a", "--wait", "echo should-not-run")
            self.assertEqual((done.returncode, done.stdout), (gate.REFUSED, ""), done.stderr)
            self.assertIn("reserves its last free heavy slot", done.stderr)
            local = subprocess.run([sys.executable, str(GATE), "run", "--wait", "--max-wait", "5",
                                    "--pool", "heavy", "--", "echo", "local"],
                                   env=local_env, capture_output=True, text=True, timeout=10)
            self.assertEqual((local.returncode, local.stdout), (0, "local\n"), local.stderr)
        finally:
            if hold.poll() is None:
                hold.terminate()
            hold.communicate(timeout=45)

    def test_a_guest_yields_to_a_local_waiter_even_with_two_free_slots(self):
        state = self.bots["bot-a"] / ".local/state/resource-gate"
        state.mkdir(parents=True)
        pid = os.getpid()
        (state / f"wait-{pid}.json").write_text(json.dumps({"pool": "wait:narrow",
            "pid": pid, "started": time.time(), "terminal": "", "name": "local", "command": "test",
            "slot": None}))
        done = self.gate("--remote", "bot-a", "--wait", "echo should-not-run")
        self.assertEqual((done.returncode, done.stdout), (gate.REFUSED, ""), done.stderr)
        self.assertIn("local requests are waiting for the host's gate", done.stderr)
        fallback = self.gate("--remote", "auto", "--wait", "echo local", FAKE_HC_MACHINES="bot-a")
        self.assertEqual((fallback.returncode, fallback.stdout), (0, "local\n"), fallback.stderr)
        self.assertIn("running on caller-box's gate instead", fallback.stderr)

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
        config.write_text(json.dumps({**RELAXED, "heavy_slots": 2, "test_heartbeat_s": 3}))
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
    @unittest.mock.patch.object(gate, "HOME", Path("/nonexistent"))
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

    def test_playwright_cache_is_the_only_host_home_mount_and_is_read_only(self):
        with tempfile.TemporaryDirectory() as tmp, \
                unittest.mock.patch.object(gate, "HOME", Path(tmp).resolve()), \
                unittest.mock.patch.object(gate.shutil, "which", return_value="/usr/bin/bwrap"):
            work = Path("/scratch/run")
            before = gate.sandbox_argv(work)
            cache = gate.HOME / ".cache/ms-playwright"
            cache.parent.mkdir()
            cache.symlink_to(gate.HOME, target_is_directory=True)
            self.assertEqual(gate.sandbox_argv(work), before)
            cache.rename(cache.with_name("symlink-fixture"))
            cache.mkdir()
            argv = gate.sandbox_argv(work)
            cache = str(cache)
            added = [arg for arg in argv if arg not in before]
            self.assertEqual(added, [cache, cache, "PLAYWRIGHT_BROWSERS_PATH", cache])
            self.assertIn(["--ro-bind", cache, cache], [argv[i:i + 3] for i in range(len(argv))])
            self.assertIn(["--setenv", "PLAYWRIGHT_BROWSERS_PATH", cache],
                          [argv[i:i + 3] for i in range(len(argv))])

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
            work = Path(directory).resolve()
            (work / "tree").mkdir()
            host_home = work / "host-home"
            cache = host_home / ".cache/ms-playwright"
            cache.mkdir(parents=True)
            (cache / "fixture").touch()
            private = host_home / "private-fixture"
            private.touch()
            script = ("import errno, os, socket\nprint(os.path.exists(%r))\n"
                      "cache = os.environ['PLAYWRIGHT_BROWSERS_PATH']\n"
                      "print(os.path.isfile(cache + '/fixture'))\n"
                      "try:\n    open(cache + '/new', 'w').close()\n"
                      "except OSError as exc:\n    assert exc.errno == errno.EROFS\n    print('read-only')\n"
                      "print(repr(open('/proc/1/environ').read()))\n"
                      "try:\n    socket.create_connection(('1.1.1.1', 53), 2)\nexcept OSError:\n    print('offline')") % str(private)
            with unittest.mock.patch.object(gate, "HOME", host_home):
                out = subprocess.run([*gate.sandbox_argv(work), "python3", "-c", script],
                                     capture_output=True, text=True, timeout=20)
        self.assertEqual((out.returncode, out.stdout), (0, "False\nTrue\nread-only\n''\noffline\n"), out.stderr)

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


if __name__ == "__main__":
    unittest.main()
