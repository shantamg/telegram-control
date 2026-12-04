import importlib.util
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time
import unittest

GATE = Path(__file__).resolve().parents[1] / "deploy/resource-gate.py"
SPEC = importlib.util.spec_from_file_location("resource_gate", GATE)
gate = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(gate)

RELAXED = {"cpu_pressure_pct": 101, "load_per_cpu": 10_000, "min_mem_available_pct": 0, "max_disk_used_pct": 101}
OVERLOADED = {**RELAXED, "cpu_pressure_pct": -1, "load_per_cpu": -1}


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


def project(root, files):
    for name, content in files.items():
        path = Path(root) / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content if isinstance(content, str) else json.dumps(content))
    (Path(root) / ".git").mkdir(parents=True, exist_ok=True)
    return Path(root)


DEV_CONFIG = """import { defineConfig } from '@playwright/test';
export default defineConfig({
  testDir: './e2e',
  testMatch: '**/*.spec.ts',
  webServer: {
    command: 'npm run dev',
    url: 'http://localhost:5173',
  },
});
"""


def config_with(command):
    return DEV_CONFIG.replace("npm run dev", command)


SCAFFOLD_CONFIG = """import { defineConfig, devices } from '@playwright/test';

/**
 * Read environment variables from file.
 * https://github.com/motdotla/dotenv
 */
// import dotenv from 'dotenv';
// import path from 'path';
// dotenv.config({ path: path.resolve(__dirname, '.env') });

export default defineConfig({
  testDir: './tests',
  use: {
    /* Base URL to use in actions like `await page.goto('/')`. */
    // baseURL: 'http://127.0.0.1:3000',
    trace: 'on-first-retry',
  },
  projects: [
    { name: 'chromium', use: { ...devices['Desktop Chrome'] } },
    // {
    //   name: 'Mobile Safari',
    //   use: { ...devices['iPhone 12'] },
    // },
  ],
  webServer: {
    command: 'npm run dev',
    url: 'http://localhost:5173',
    reuseExistingServer: !process.env.CI,
  },
});
"""
VITE_PROCESS = "node /srv/app/node_modules/.bin/vite --port 5173"


def no_listeners(ports):
    raise AssertionError("listeners scanned without a local base URL")


def fake_proc(root):
    """A /proc tree: vite listens on 5173 (tcp), a python server on 4173 (tcp6), and a socket nobody wanted."""
    header = "  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt   uid  timeout inode\n"
    row = "   0: {address}:{port:04X} 00000000:0000 {state} 00000000:00000000 00:00000000 00000000  1000        0 {inode} 1\n"
    proc = Path(root)
    (proc / "net").mkdir(parents=True)
    (proc / "net/tcp").write_text(header + row.format(address="0100007F", port=5173, state="0A", inode=1001)
                                  + row.format(address="0100007F", port=4173, state="01", inode=1002)
                                  + row.format(address="00000000", port=9999, state="0A", inode=1003))
    (proc / "net/tcp6").write_text(header + row.format(address="0" * 32, port=4173, state="0A", inode=1004))
    for pid, cmdline, fds in (("100", VITE_PROCESS.replace(" ", "\0") + "\0", {"3": "socket:[1001]", "4": "pipe:[7]"}),
                              ("200", "python3\0-m\0http.server\0", {"5": "socket:[1004]", "6": None, "7": "socket:[1002]"}),
                              ("300", "secret\0", {"8": "socket:[1003]"})):
        (proc / pid / "fd").mkdir(parents=True)
        (proc / pid / "cmdline").write_text(cmdline)
        for fd, target in fds.items():
            if target is None:
                (proc / pid / "fd" / fd).write_text("an fd that closed and whose slot is not a link")
            else:
                os.symlink(target, proc / pid / "fd" / fd)
    (proc / "self").mkdir()
    (proc / "400/fd").mkdir(parents=True)
    os.symlink("socket:[1001]", proc / "400/fd/9")
    (proc / "400/fd").chmod(0)
    return proc


class ViteDevTargetTest(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.root = Path(self.directory.name)

    def tearDown(self):
        self.directory.cleanup()

    def target(self, command, files, env=None, listeners=no_listeners, cwd=None):
        root = project(self.root, files)
        return gate.vite_dev_target(command, cwd or root, env or {}, listeners)

    def test_webserver_running_a_vite_dev_script_warns(self):
        reason = self.target("npx playwright test", {
            "playwright.config.ts": DEV_CONFIG, "package.json": {"scripts": {"dev": "vite"}}})
        self.assertIn("playwright.config.ts", reason)
        self.assertIn("npm run dev", reason)

    def test_webserver_running_vite_directly_warns(self):
        for command in ("vite", "npx vite --port 5173", "vite dev", "pnpm exec vite serve",
                        'concurrently -k "vite --port 5173" "node api.js"'):
            with self.subTest(command=command):
                self.assertIsNotNone(self.target("npx playwright test", {"playwright.config.ts": config_with(command)}))

    def test_webserver_serving_a_built_app_does_not_warn(self):
        for command in ("vite preview", "vite build && vite preview --port 4173", "npm run preview", "node server.js"):
            with self.subTest(command=command):
                self.assertIsNone(self.target("npx playwright test", {
                    "playwright.config.mjs": config_with(command),
                    "package.json": {"scripts": {"dev": "vite", "preview": "vite build && vite preview"}}}))

    def test_commented_out_webserver_does_not_warn(self):
        template = """export default defineConfig({
  testMatch: '**/*.spec.ts',
  /* Run your local dev server before starting the tests */
  // webServer: {
  //   command: 'npm run dev',
  //   url: 'http://127.0.0.1:5173',
  // },
});
"""
        self.assertIsNone(self.target("npx playwright test", {
            "playwright.config.ts": template, "package.json": {"scripts": {"dev": "vite"}}}))

    def test_package_script_that_runs_playwright_counts_as_a_playwright_run(self):
        files = {"playwright.config.ts": DEV_CONFIG,
                 "package.json": {"scripts": {"dev": "vite", "e2e": "playwright test", "lint": "eslint ."}}}
        self.assertIsNotNone(self.target("npm run e2e", files))
        self.assertIsNotNone(self.target("pnpm e2e --project chromium", files))
        self.assertIsNone(self.target("npm run lint", files))

    def test_non_playwright_commands_do_not_warn(self):
        files = {"playwright.config.ts": DEV_CONFIG, "package.json": {"scripts": {"dev": "vite"}}}
        for command in ("npx jest", "npm run dev", "npx playwright install chromium"):
            with self.subTest(command=command):
                self.assertIsNone(self.target(command, files, env={"BASE_URL": "http://localhost:5173"}))

    def test_cd_into_the_app_finds_its_config(self):
        files = {"app/playwright.config.ts": DEV_CONFIG, "app/package.json": {"scripts": {"dev": "vite"}}}
        self.assertIsNotNone(self.target("cd app && npx playwright test", files))

    def test_base_url_served_by_a_vite_dev_server_warns(self):
        vite = lambda ports: {5173: VITE_PROCESS, 4173: "node server.js"}
        config = {"playwright.config.ts": "export default { use: { baseURL: process.env.BASE_URL ?? 'http://127.0.0.1:5173' } };\n"}
        for name, command, env, files in (
                ("env", "npx playwright test", {"PLAYWRIGHT_BASE_URL": "http://localhost:5173/app"}, {}),
                ("inline", "BASE_URL=http://[::1]:5173 npx playwright test", {}, {}),
                ("config", "npx playwright test", {}, config)):
            with self.subTest(name):
                reason = project(self.root / name, files) and gate.vite_dev_target(command, self.root / name, env, vite)
                self.assertIn("5173", reason)
                self.assertIn("vite", reason)

    def test_base_url_served_by_something_else_does_not_warn(self):
        served = lambda ports: {5173: "node server.js", 4173: "node /srv/app/node_modules/.bin/vite preview --port 4173"}
        for url in ("http://localhost:5173", "http://localhost:4173", "http://localhost:9999"):
            with self.subTest(url=url):
                self.assertIsNone(self.target("npx playwright test", {}, {"PLAYWRIGHT_BASE_URL": url}, served))
        vite = lambda ports: {5173: "node /srv/app/node_modules/.bin/vite"}
        self.assertIsNone(self.target("npx playwright test", {}, {"PLAYWRIGHT_BASE_URL": "https://example.com:5173"}, vite))

    def test_unreadable_or_malformed_files_return_none(self):
        cases = {
            "garbage": {"package.json": "{not json", "playwright.config.ts": "\x00\x01"},
            "unterminated": {"playwright.config.js": "webServer: { command: 'vite"},
            "scripts-not-a-map": {"package.json": {"scripts": ["vite"]}, "playwright.config.ts": DEV_CONFIG},
        }
        for name, files in cases.items():
            with self.subTest(name):
                directory = project(self.root / name, files)
                env = {"BASE_URL": "http://localhost:${PORT}"}
                self.assertIsNone(gate.vite_dev_target("npm run e2e && npx playwright test", directory, env, no_listeners))
        folder = project(self.root / "folder", {})
        (folder / "playwright.config.ts").mkdir()
        locked = project(self.root / "locked", {"playwright.config.ts": DEV_CONFIG, "package.json": {"scripts": {"dev": "vite"}}})
        (locked / "package.json").chmod(0)
        try:
            for directory in (folder, locked, self.root / "missing"):
                with self.subTest(directory.name):
                    self.assertIsNone(gate.vite_dev_target("npx playwright test", directory, {}, no_listeners))
        finally:
            (locked / "package.json").chmod(0o644)

    def test_scaffold_config_with_commented_lines_above_a_live_webserver_warns(self):
        reason = self.target("npx playwright test", {
            "playwright.config.ts": SCAFFOLD_CONFIG, "package.json": {"scripts": {"dev": "vite"}}})
        self.assertIn("npm run dev", reason)

    def test_trailing_comments_are_ignored_and_urls_in_strings_kept(self):
        files = {"playwright.config.ts": DEV_CONFIG.replace(
                     "command: 'npm run dev',", "command: 'npm run preview', // command: 'npm run dev',"),
                 "package.json": {"scripts": {"dev": "vite", "preview": "vite preview"}}}
        self.assertIsNone(self.target("npx playwright test", files))
        config = "export default { use: { baseURL: 'http://127.0.0.1:5173', // the dev server\n } };\n"
        reason = self.target("npx playwright test", {"playwright.config.ts": config}, listeners=lambda ports: {5173: VITE_PROCESS})
        self.assertIn("http://127.0.0.1:5173", reason)

    def test_ternary_webserver_command_warns_when_a_branch_runs_vite_dev(self):
        scripts = {"package.json": {"scripts": {"dev": "vite", "preview": "vite preview"}}}
        for command, warns in (("process.env.CI ? 'npm run preview' : 'npm run dev'", True),
                               ('process.env.CI ? "npm run preview" : `node server.js`', False)):
            with self.subTest(command=command):
                config = DEV_CONFIG.replace("'npm run dev'", command)
                reason = self.target("npx playwright test", {"playwright.config.ts": config, **scripts})
                self.assertEqual(reason is not None, warns, reason)

    def test_package_manager_running_the_playwright_binary_counts(self):
        files = {"playwright.config.ts": DEV_CONFIG, "package.json": {"scripts": {"dev": "vite"}}}
        for command in ("pnpm playwright test", "yarn playwright test", "bun playwright test",
                        "yarn run playwright test", "npm exec playwright test", "npm exec -- playwright test",
                        "pnpm -C . exec playwright test", "bun x playwright test"):
            with self.subTest(command=command):
                self.assertIsNotNone(self.target(command, files))

    def test_workspace_directory_options_find_that_packages_scripts_and_config(self):
        files = {"package.json": {"scripts": {"web": "playwright test", "dev": "vite"}},
                 "apps/web/playwright.config.ts": DEV_CONFIG,
                 "apps/web/package.json": {"scripts": {"dev": "vite", "e2e": "playwright test"}}}
        for command in ("pnpm -C apps/web e2e", "pnpm --dir apps/web e2e", "npm --prefix apps/web run e2e",
                        "npm --prefix=apps/web run e2e", "yarn --cwd apps/web e2e", "pnpm -C apps/web playwright test"):
            with self.subTest(command=command):
                self.assertIn("playwright.config.ts", self.target(command, files))
        self.assertIsNone(self.target("pnpm --filter web lint", files))

    def test_config_option_selects_the_config_file(self):
        files = {"playwright.config.ts": config_with("npm run preview"), "e2e/dev.config.ts": DEV_CONFIG,
                 "package.json": {"scripts": {"dev": "vite", "preview": "vite preview"}}}
        for command in ("npx playwright test --config e2e/dev.config.ts", "npx playwright test -c e2e/dev.config.ts",
                        "npx playwright test --config=e2e/dev.config.ts", "cd e2e && npx playwright test -c dev.config.ts"):
            with self.subTest(command=command):
                self.assertIn("dev.config.ts", self.target(command, files))
        self.assertIsNone(self.target("npx playwright test", files))
        self.assertIsNone(self.target("cd e2e && npx playwright test -c ../playwright.config.ts", files))

    def test_other_vite_based_dev_servers_warn(self):
        for command in ("astro dev", "npx astro dev --port 4321", "nuxt dev", "npx nuxi dev", "remix vite:dev",
                        "react-router dev", "svelte-kit dev", "vite serve", "dotenv -e .env.test -- vite",
                        "npx dotenv -- vite --port 5173", "cross-env NODE_ENV=development vite"):
            with self.subTest(command=command):
                self.assertIsNotNone(self.target("npx playwright test", {"playwright.config.ts": config_with(command)}))
        for command in ("astro build", "astro preview", "nuxt build", "react-router build", "remix vite:build",
                        "dotenv -- vite build", "devite", "vite-node server.ts"):
            with self.subTest(command=command):
                self.assertIsNone(self.target("npx playwright test", {"playwright.config.ts": config_with(command)}))

    def test_quoted_text_counts_as_a_command_only_inside_a_command_running_wrapper(self):
        files = {"playwright.config.ts": DEV_CONFIG,
                 "package.json": {"scripts": {"dev": "vite", "e2e": "playwright test", "preview": "vite preview"}}}
        for command in ("git commit -m 'playwright test fix'", "npx vitest -t 'playwright test helper'",
                        "echo 'npx playwright test'"):
            with self.subTest(command=command):
                self.assertIsNone(self.target(command, files))
        for command in ("sh -c 'npx playwright test'", "bash -lc 'cd . && playwright test'",
                        "cross-env CI=1 playwright test", 'concurrently -k "npm run dev" "playwright test"',
                        "run-s e2e", "npm-run-all --parallel e2e"):
            with self.subTest(command=command):
                self.assertIsNotNone(self.target(command, files))
        self.assertIsNone(self.target("npx playwright test", {
            "playwright.config.ts": config_with("cd vite && npm run preview"), "vite/package.json": files["package.json"]}))

    def test_self_referencing_scripts_end_quickly(self):
        scripts = {"a": " && ".join(["npm run a"] * 40), "dev": "vite",
                   "e2e": "npm run lint && playwright test", "lint": "npm run e2e"}
        files = {"playwright.config.ts": DEV_CONFIG, "package.json": {"scripts": scripts}}
        started = time.monotonic()
        self.assertIsNone(self.target("npm run a", files))
        self.assertLess(time.monotonic() - started, 1)
        self.assertIsNotNone(self.target("npm run e2e", files))

    def test_config_reads_stop_at_64_kb(self):
        padded = "const notes = '" + "x" * 70_000 + "';\n" + DEV_CONFIG
        self.assertIsNone(self.target("npx playwright test", {
            "playwright.config.ts": padded, "package.json": {"scripts": {"dev": "vite"}}}))

    def test_unclosed_comments_are_scanned_quickly(self):
        started = time.monotonic()
        self.assertIsNone(self.target("npx playwright test", {"playwright.config.ts": "/*a" * 21_000}))
        self.assertLess(time.monotonic() - started, 0.5)

    def test_vite_options_before_the_command_do_not_hide_it(self):
        for command in ("vite --port 4173 preview", "vite -c x.ts preview", "vite --config v.ts build",
                        "vite --mode=test preview", "vite --strictPort --host 0.0.0.0 preview", "astro --root site build"):
            with self.subTest(command=command):
                self.assertIsNone(self.target("npx playwright test", {"playwright.config.ts": config_with(command)}))
        for command in ("vite --port 5173", "vite --host 0.0.0.0 --port 5173 dev", "vite --strictPort -c x.ts serve",
                        "vite --host", "astro --root site dev"):
            with self.subTest(command=command):
                self.assertIsNotNone(self.target("npx playwright test", {"playwright.config.ts": config_with(command)}))
        served = lambda ports: {5173: "node /srv/app/node_modules/.bin/vite --port 5173 preview"}
        self.assertIsNone(self.target("npx playwright test", {"playwright.config.ts": "export default {};\n"},
                                      {"BASE_URL": "http://localhost:5173"}, served))

    def test_directory_options_count_wherever_they_appear(self):
        files = {"apps/web/playwright.config.ts": DEV_CONFIG,
                 "apps/web/package.json": {"scripts": {"dev": "vite", "e2e": "playwright test"}}}
        for command in ("npm run e2e --prefix apps/web", "npm run --prefix apps/web e2e", "pnpm run -C apps/web e2e",
                        "npm run e2e --prefix=apps/web -- --headed"):
            with self.subTest(command=command):
                self.assertIn("playwright.config.ts", self.target(command, files))

    def test_a_double_dash_after_the_wrapped_command_belongs_to_it(self):
        files = {"playwright.config.ts": DEV_CONFIG, "package.json": {"scripts": {"dev": "vite", "e2e": "playwright test"}}}
        for command in ("cross-env CI=1 npm run e2e -- --headed", "dotenv -e .env -- npm run e2e -- --headed",
                        "cross-env CI=1 playwright test -- --headed"):
            with self.subTest(command=command):
                self.assertIsNotNone(self.target(command, files))

    def test_pathological_configs_are_scanned_quickly(self):
        size = 64 * 1024
        for index, unit in enumerate(("a`", "command:`", "'\\\\`", "\\`", "baseURL: ", "command: '", 'baseURL: "', "/*`")):
            with self.subTest(unit=unit):
                config = (unit * size)[:size]
                root = project(self.root / str(index), {"playwright.config.ts": config})
                started = time.monotonic()
                gate.vite_dev_target("npx playwright test", root, {}, lambda ports: {})
                self.assertLess(time.monotonic() - started, 0.5)

    def test_a_config_that_is_not_a_regular_file_is_not_read(self):
        import contextlib, threading
        root = project(self.root, {"package.json": {"scripts": {"dev": "vite"}}})
        fifo = root / "pipe.config.ts"
        os.mkfifo(fifo)
        results = []
        worker = threading.Thread(target=lambda: results.append(gate.vite_dev_target(
            "npx playwright test --config pipe.config.ts", root, {}, no_listeners)), daemon=True)
        worker.start()
        worker.join(5)
        if worker.is_alive():
            with contextlib.suppress(OSError):
                os.close(os.open(fifo, os.O_WRONLY | os.O_NONBLOCK))
        self.assertEqual(results, [None])

    def test_common_launch_forms_are_followed(self):
        files = {"playwright.config.ts": DEV_CONFIG, "e2e/playwright.config.ts": DEV_CONFIG,
                 "package.json": {"scripts": {"dev": "vite", "e2e": "xvfb-run -a playwright test"}}}
        for command in ("xvfb-run -a npx playwright test", "xvfb-run --auto-servernum npx playwright test",
                        "xvfb-run -s '-screen 0 1280x720x24' playwright test",
                        "xvfb-run --server-args='-screen 0 1280x720x24' -a playwright test", "npm run e2e",
                        "node node_modules/.bin/playwright test", "node node_modules/@playwright/test/cli.js test",
                        "npx -y playwright@1.49 test", "npx playwright test -c e2e"):
            with self.subTest(command=command):
                self.assertIsNotNone(self.target(command, files))
        chosen = {"playwright.config.ts": config_with("npm run preview"), "e2e/playwright.config.ts": DEV_CONFIG,
                  "e2e/package.json": {"scripts": {"dev": "vite"}},
                  "package.json": {"scripts": {"preview": "vite preview"}}}
        self.assertIsNotNone(self.target("npx playwright test -c e2e", chosen))
        self.assertIsNone(self.target("npx playwright test", chosen))

    def test_package_json_up_to_1_mb_is_read(self):
        package = {"description": "x" * 200_000, "scripts": {"dev": "vite", "e2e": "playwright test"}}
        self.assertIsNotNone(self.target("npm run e2e", {"playwright.config.ts": DEV_CONFIG, "package.json": package}))

    def test_a_config_in_a_parent_directory_is_not_blamed(self):
        files = {"playwright.config.ts": DEV_CONFIG, "package.json": {"scripts": {"dev": "vite"}},
                 "packages/api/package.json": {"scripts": {"e2e": "playwright test"}}}
        self.assertIsNone(self.target("npx playwright test", files, cwd=self.root / "packages/api"))
        self.assertIsNone(self.target("npm run e2e", files, cwd=self.root / "packages/api"))
        self.assertIsNone(self.target("cd packages/api && npx playwright test", files))
        self.assertIsNotNone(self.target("npx playwright test", files))

    def test_an_undecodable_byte_does_not_hide_the_config(self):
        root = project(self.root, {"package.json": {"scripts": {"dev": "vite"}}})
        (root / "playwright.config.ts").write_bytes(b"// \xff\xfe\nexport default { webServer: { command: 'npm run dev' } };\n")
        self.assertIsNotNone(gate.vite_dev_target("npx playwright test", root, {}, no_listeners))

    def test_warning_swallows_any_error(self):
        import contextlib, io
        from unittest import mock
        with mock.patch.object(gate, "vite_dev_target", side_effect=RuntimeError("boom")), \
                contextlib.redirect_stderr(io.StringIO()) as err:
            gate.warn_if_vite_dev("npx playwright test")
        self.assertEqual(err.getvalue(), "")

    @unittest.skipIf(sys.version_info < (3, 13), "pathlib imports urllib.parse itself before 3.13")
    def test_loading_the_gate_leaves_url_parsing_unloaded(self):
        probe = ("import importlib.util, pathlib, sys\n"
                 "loaded = 'urllib.parse' in sys.modules\n"
                 f"spec = importlib.util.spec_from_file_location('resource_gate', {str(GATE)!r})\n"
                 "spec.loader.exec_module(importlib.util.module_from_spec(spec))\n"
                 "print(loaded or 'urllib.parse' not in sys.modules)\n")
        self.assertEqual(subprocess.run([sys.executable, "-c", probe], capture_output=True, text=True).stdout.strip(), "True")

    def test_local_listeners_reads_a_proc_tree(self):
        from unittest import mock
        proc = fake_proc(self.root / "proc")
        try:
            self.assertEqual(gate.local_listeners({5173, 4173}, proc),
                             {5173: "node /srv/app/node_modules/.bin/vite --port 5173", 4173: "python3 -m http.server"})
            with mock.patch.object(gate, "fd_target", side_effect=AssertionError("walked /proc/*/fd")):
                self.assertEqual(gate.local_listeners({8080}, proc), {})
            self.assertEqual(gate.local_listeners({5173}, self.root / "no-proc"), {})
        finally:
            (proc / "400/fd").chmod(0o755)

    @unittest.skipUnless(gate.LINUX, "reads /proc")
    def test_local_listeners_maps_a_listening_port_to_its_command_line(self):
        import socket
        with socket.socket() as server:
            server.bind(("127.0.0.1", 0))
            server.listen()
            port = server.getsockname()[1]
            self.assertIn("python", gate.local_listeners({port}).get(port, ""))

class ViteWarningRunTest(unittest.TestCase):
    """The real `gate run` from an app whose Playwright config starts a Vite dev server."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        (root / "config/resource-gate").mkdir(parents=True)
        (root / "config/resource-gate/config.json").write_text(json.dumps({**RELAXED, "heavy_slots": 1}))
        self.app = project(root / "app", {
            "playwright.config.ts": DEV_CONFIG, "package.json": {"scripts": {"dev": "vite"}},
            "bin/playwright": "#!/bin/sh\necho ran \"$@\"\nexit 3\n"})
        (self.app / "bin/playwright").chmod(0o755)
        self.env = {**os.environ, "XDG_STATE_HOME": str(root / "state"), "XDG_CONFIG_HOME": str(root / "config"),
                    "HC_TERMINAL_ID": "t9z", "PATH": f"{self.app / 'bin'}{os.pathsep}{os.environ['PATH']}"}
        self.env.pop("GATE_LEASE", None)

    def gate(self, *args):
        return subprocess.run([sys.executable, str(GATE), *args], cwd=self.app, env=self.env,
                              capture_output=True, text=True, timeout=60)

    def test_playwright_run_against_vite_dev_warns_but_runs_with_its_own_exit_code(self):
        for command, code, out, warned in ((["playwright", "test"], 3, "ran test", True),
                                           (["sh", "-c", "echo plain; exit 4"], 4, "plain", False)):
            ran = self.gate("run", "--", *command)
            self.assertEqual((ran.returncode, ran.stdout.strip()), (code, out), ran.stderr)
            self.assertEqual("looks aimed at a Vite dev server (playwright.config.ts webServer runs `npm run dev`"
                             in ran.stderr, warned, ran.stderr)

    def test_vite_warning_prints_once_after_admission(self):
        holder = GateProcessTest.hold_slot(self, "3")
        refused = self.gate("run", "--", "playwright", "test")
        self.assertEqual(refused.returncode, gate.REFUSED, refused.stderr)
        self.assertNotIn("Vite dev server", refused.stderr)
        waited = self.gate("run", "--wait", "--", "playwright", "test")
        self.assertEqual(waited.returncode, 3, waited.stderr)
        self.assertEqual(waited.stderr.count("gate: warning:"), 1, waited.stderr)
        self.assertLess(waited.stderr.index("admitted after"), waited.stderr.index("gate: warning:"), waited.stderr)
        holder.wait()

    def test_a_failing_vite_check_still_runs_the_command_with_its_exit_code(self):
        probe = ("import importlib.util, sys\n"
                 f"spec = importlib.util.spec_from_file_location('resource_gate', {str(GATE)!r})\n"
                 "gate = importlib.util.module_from_spec(spec)\n"
                 "spec.loader.exec_module(gate)\n"
                 "def boom(*args):\n    raise RuntimeError('boom')\n"
                 "gate.vite_dev_target = boom\n"
                 "sys.argv = ['gate', 'run', '--', 'playwright', 'test']\n"
                 "raise SystemExit(gate.main())\n")
        ran = subprocess.run([sys.executable, "-c", probe], cwd=self.app, env=self.env, capture_output=True,
                             text=True, timeout=60)
        self.assertEqual((ran.returncode, ran.stdout.strip()), (3, "ran test"), ran.stderr)
        self.assertNotIn("boom", ran.stderr)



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
        (self.config / "config.json").write_text(json.dumps({**values, **extra}))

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
        holder = self.hold_slot("7")
        older = self.waiter("older", log)
        time.sleep(3)
        newer = self.waiter("newer", log)
        holder.wait()
        self.assertEqual(self.gate("run", "--", "true").returncode, gate.REFUSED)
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
            newer.communicate(timeout=gate.STALE_WAIT_S + 30)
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
        holder = subprocess.Popen([sys.executable, str(installed), "run", "--name", "holder", "--", "sleep", "11"],
                                  env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.await_status("holder")
        older = self.waiter("older", log, env, installed)
        time.sleep(2)
        newer = self.waiter("newer", log, env, installed)
        time.sleep(4)
        installed.write_text(GATE.read_text() + "\n# updated\n")
        for process in (older, newer):
            _, err = process.communicate(timeout=60)
            self.assertEqual(process.returncode, 0, err)
            self.assertIn("updated while waiting", err)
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
        holder = subprocess.Popen([sys.executable, str(installed), "run", "--name", "holder", "--", "sleep", "8"],
                                  env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        time.sleep(1)
        waiter = subprocess.Popen([sys.executable, str(installed), "run", "--wait", "--", "echo", "ran"],
                                  env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        time.sleep(2)
        installed.write_text(GATE.read_text() + "\n# updated\n")
        out, err = waiter.communicate(timeout=60)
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


if __name__ == "__main__":
    unittest.main()
