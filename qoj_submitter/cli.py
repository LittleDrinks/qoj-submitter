"""Interactive, serverless command line interface."""

import argparse
import getpass
import http.cookiejar
import json
import os
import sqlite3
import sys
import tempfile
import warnings
from contextlib import ExitStack
from pathlib import Path
from urllib.parse import urlparse

from .client import ChallengeError, QojClient, QojError, UnknownSubmission, UploadChallenge, base_url, contest_id
from .samples import download, write_archives
from .operations import Operations, baseline, record, timeline, dump
from .browser import open_page
from .workbench import MAX_SOURCE, WorkbenchSession


def state_dir():
    root = Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local/share")) / "qoj-submitter"
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(root, 0o700)
    return root


def atomic_write(path, writer):
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=".tmp-")
    os.close(fd)
    try:
        os.chmod(name, 0o600)
        writer(name)
        os.replace(name, path)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def load_config(root):
    path = root / "config.json"
    if not path.exists():
        return {"host": "https://qoj.ac", "contests": {}}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        base_url(data["host"])
        if not isinstance(data.get("contests"), dict):
            raise ValueError()
        for key in ("browser_accounts", "browser_launchers"):
            values = data.get(key, {})
            if not isinstance(values, dict) or any(not isinstance(value, str) or not value for value in values.values()):
                raise ValueError()
        return data
    except (ValueError, KeyError, TypeError, QojError) as exc:
        raise QojError("Invalid configuration; inspect " + str(path)) from exc


def save_config(root, data):
    atomic_write(root / "config.json", lambda path: Path(path).write_text(
        json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"))


def make_client(root, base):
    jar = http.cookiejar.MozillaCookieJar(str(root / (urlparse(base).hostname + ".cookies")))
    if Path(jar.filename).exists():
        try:
            jar.load(ignore_discard=True, ignore_expires=False)
        except (OSError, http.cookiejar.LoadError) as exc:
            raise QojError("Cannot read saved session; run qoj login") from exc
    client = QojClient(base, diagnostics=root)
    client.session.cookies = jar
    return client


def save_cookies(root, client):
    jar = client.session.cookies
    if isinstance(client.session, WorkbenchSession):
        return
    atomic_write(Path(jar.filename), lambda path: jar.save(path, ignore_discard=True, ignore_expires=False))


def import_session(client, path):
    jar = http.cookiejar.MozillaCookieJar(str(path))
    try:
        # The standard loader can include the rejected cookie row in a warning.
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", UserWarning)
            jar.load(ignore_discard=True, ignore_expires=True)
    except (OSError, UnicodeError):
        raise QojError("Cannot read session file; expected a Netscape cookies file") from None
    hostname = urlparse(client.base).hostname
    for cookie in jar:
        if cookie.domain.lstrip(".").lower() != hostname:
            continue
        if cookie.name.lower().startswith(("cf_", "__cf", "_cf")):
            continue
        if cookie.expires == 0:
            cookie.expires = None
            cookie.discard = True
        if not cookie.is_expired():
            client.session.cookies.set_cookie(cookie)
    if not client.session.cookies:
        raise QojError(f"Session file contains no current session cookies for {hostname}")
    try:
        username = client.status()
    except ChallengeError as exc:
        raise QojError(f"Cloudflare blocked session verification at {exc.url}.") from exc
    if not username:
        raise QojError(f"{hostname} did not accept the imported session")
    return username


def choose_language(languages, requested, filename):
    requested = requested or Path(filename).suffix.lower().lstrip(".")
    aliases = {"cpp": "c++20", "cc": "c++20", "cxx": "c++20", "c++": "c++20",
               "c": "c11", "java": "java21", "py": "python3", "py3": "python3",
               "kt": "kotlin", "kts": "kotlin", "rs": "rust"}
    desired = aliases.get(requested.lower(), requested.lower())
    normalize = lambda value: "".join(c for c in value.lower() if c.isalnum() or c == "+")
    matches = [value for value in languages if normalize(value) == normalize(desired)]
    if len(matches) != 1:
        raise QojError("Language not found or ambiguous: " + requested + "; available: " + ", ".join(languages))
    return matches[0]


def parser():
    p = argparse.ArgumentParser(prog="qoj", description="Direct QOJ contest submissions")
    sub = p.add_subparsers(dest="command", required=True)
    login = sub.add_parser("login", help="Log in and save the session locally")
    login.add_argument("--url", default="https://qoj.ac", choices=["https://qoj.ac", "https://contest.ucup.ac"])
    login_method = login.add_mutually_exclusive_group()
    login_method.add_argument("--session-file", type=Path, metavar="FILE",
                              help="import an existing Netscape cookies file")
    login_method.add_argument("--with-browser", action="store_true", help="use the account signed in through QOJ VP")
    add_browser_args(login)
    contest = sub.add_parser("contest", help="Bind a contest by ID or URL")
    contest.add_argument("contest")
    status = sub.add_parser("status", help="Show current site, verified login and bound contest")
    add_browser_args(contest)
    add_browser_args(status)
    samples = sub.add_parser("samples", help="Download samples for the bound contest")
    samples.add_argument("-c", "--contest", help="contest ID or URL (overrides binding)")
    samples.add_argument("-o", "--output-dir", default=".", help="output directory (default: current directory)")
    samples.add_argument("--force", action="store_true", help="replace existing archives")
    submit = sub.add_parser("submit", help="Submit a source file")
    add_submit_args(submit)
    recover = sub.add_parser("recover", help="Recover a saved submission receipt using reads only")
    recover.add_argument("operation", nargs="?", type=int, help="operation number (default: sole pending operation)")
    recover.add_argument("--abandon", action="store_true", help="end verification of this operation and allow a new upload")
    add_browser_args(recover)
    diagnostics = sub.add_parser("diagnostics", help="Show the local event log for submissions")
    diagnostics.add_argument("operation", nargs="?", type=int, help="operation number (default: all events)")
    diagnostics.add_argument("--lines", type=int, default=200, metavar="N", help="how many recent events to show (default: 200)")
    diagnostics.add_argument("--export", metavar="PATH", help="copy the local database to PATH for sharing")
    return p


def positive_timeout(value):
    seconds = int(value)
    if not 1 <= seconds <= 1800:
        raise argparse.ArgumentTypeError('Use 1 to 1800 seconds')
    return seconds


def add_browser_args(p):
    choice = p.add_mutually_exclusive_group()
    choice.add_argument('--browser', metavar='PATH', help='open the handoff link in this browser')
    choice.add_argument('--no-browser', action='store_true', help='print the handoff link without opening it')
    # Accept the old option in scripts. The handoff no longer waits for the browser.
    p.add_argument('--browser-timeout', type=positive_timeout, help=argparse.SUPPRESS)


def add_submit_args(p):
    p.add_argument("-c", "--contest", help="contest ID or URL (overrides binding)")
    p.add_argument("-p", "--problem", help="problem label, e.g. A")
    p.add_argument("-l", "--language", "--lang", help="exact QOJ language name or file extension")
    p.add_argument("-y", "--assume-yes", "--yes", action="store_true", help="skip confirmation")
    p.add_argument("--dry-run", action="store_true", help="validate without submitting")
    p.add_argument("filename", help="source file")
    add_browser_args(p)


def check_contest_host(value, host):
    if "://" in value and f"{urlparse(value).scheme}://{urlparse(value).netloc}" != host:
        raise QojError("Contest URL host differs from the current login; run qoj login --url first")
    return contest_id(value)


def browser_client(root, host, args, config, stack):
    session = stack.enter_context(WorkbenchSession(
        executable=getattr(args, "browser", None) or config.get("browser_launchers", {}).get(host),
        manual=getattr(args, "no_browser", False),
        connect_timeout=getattr(args, "browser_timeout", None) or 90))
    return QojClient(host, session=session, diagnostics=root)


def site_client(root, host, config, args, stack):
    if host in config.get("browser_accounts", {}):
        return browser_client(root, host, args, config, stack)
    return make_client(root, host)


def run_submit(args, root, config):
    with ExitStack() as stack:
        client = site_client(root, config["host"], config, args, stack)
        run_submission(args, root, config, client)


def run_submission(args, root, config, client):
    try:
        submit_with_client(args, root, config, client)
    except ChallengeError as exc:
        open_page(exc.url, executable=getattr(args, 'browser', None),
                  disabled=getattr(args, 'no_browser', False))
        if args.dry_run:
            action = "You can check the problem page there."
        elif args.contest:
            action = f"Open the problem and check for an earlier upload before submitting {args.filename}."
        else:
            action = f"You can submit the file there ({args.filename})."
        raise QojError(
            f"{exc} No source was uploaded by this command. "
            f"Complete verification or sign in if prompted. {action}"
        ) from exc
    save_submission_cookies(root, client)


def submit_with_client(args, root, config, client):
    host = config["host"]
    bound = config["contests"].get(host)
    if args.contest:
        contest = client.contest(check_contest_host(args.contest, host))
    elif bound:
        contest = bound
    else:
        raise QojError("No contest bound; run qoj contest CONTEST_ID")
    label = (args.problem or Path(args.filename).stem).upper()
    problem = contest["problems"].get(label)
    if not problem:
        raise QojError("Unknown problem " + label + "; available: " + ", ".join(contest["problems"]))
    path = Path(args.filename)
    try:
        contents = path.read_bytes()
    except OSError as exc:
        raise QojError("Cannot read source file: " + str(exc)) from exc
    if not contents:
        raise QojError("Source file is empty")
    browser_account = config.get("browser_accounts", {}).get(host)
    if browser_account and len(contents) > MAX_SOURCE and not args.dry_run:
        raise QojError("Browser submissions support source files up to 512 KiB")
    with Operations(root) as operations:
        pending = operations.pending(host, contest["id"], problem["id"])
        if pending and not args.dry_run:
            operation = pending[0]
            language = choose_language([operation["language"]], args.language, path.name)
            if operation["source"] != contents or operation["language"] != language:
                raise QojError(f"Operation {operation['id']} has a saved source; run qoj recover {operation['id']} "
                               f"or qoj recover {operation['id']} --abandon before a new upload")
            recover_operation(client, operations, operation, args)
        else:
            form = client.form(contest["id"], problem["id"])
            language = choose_language(form.languages, args.language, path.name)
            print(f"File: {path}\nContest: {contest['name']} ({contest['id']})\nProblem: {label} - {problem['name']}\nLanguage: {language}\nSite: {host}")
            if args.dry_run:
                print("Dry run: no submission sent.")
            elif args.assume_yes or input("Submit? [y/N] ").strip().lower() in ("y", "yes"):
                try:
                    before = client.submission_snapshot(contest["id"])
                except ChallengeError as exc:
                    raise ChallengeError(f"{host}/contest/{contest['id']}/problem/{problem['id']}") from exc
                if form.account and form.account != before[0]:
                    raise QojError("The QOJ account changed before upload; retry with the intended account")
                if browser_account and browser_account != before[0]:
                    raise QojError(f"QOJ VP is signed in as {before[0]}. Run qoj login --with-browser to select that account.")
                operation = operations.start(host, contest["id"], problem["id"], form, language, contents, before)
                client.log('operation', f"start {contest['id']}/{problem['id']} {language}", operation['id'])
                print(f"Operation {operation['id']} saved. Resume verification: qoj recover {operation['id']}", flush=True)
                try:
                    receipt = client.submit(form, path.name, contents, language, contest["id"], recover_receipt=False)
                except UnknownSubmission as exc:
                    client.log('operation', f"upload outcome unknown: {exc}", operation['id'])
                    recover_operation(client, operations, operation, args,
                                      upload_challenged=isinstance(exc, UploadChallenge))
                except QojError as exc:
                    client.log('operation', f"rejected: {exc}", operation['id'])
                    operations.finish(operation['id'], 'rejected')
                    raise
                else:
                    confirm_operation(operations, operation, receipt)
            else:
                print("Cancelled.")


def confirm_operation(operations, operation, receipt):
    record(operations.root, operation['id'], 'receipt', receipt)
    print("Submission received: " + receipt, flush=True)
    try:
        operations.finish(operation['id'], 'confirmed', receipt)
    except (OSError, sqlite3.Error) as exc:
        print(f"Receipt is confirmed; save it above. Local state update failed: {type(exc).__name__}", file=sys.stderr)


def recover_operation(client, operations, operation, args, *, upload_challenged=False):
    print(f"Recovering operation {operation['id']} ({operation['host']}, contest {operation['cid']})", flush=True)
    client.log('recover', f"{operation['cid']}/{operation['pid']}", operation['id'])
    try:
        receipt = client.recover_submission(operation['action'], operation['source'], operation['language'],
                                            operation['cid'], baseline(operation))
    except UnknownSubmission as exc:
        client.log('recover-paused', str(exc), operation['id'])
        url = f"{operation['host']}/contest/{operation['cid']}/submissions"
        reason = str(exc)
        lookup_challenged = isinstance(exc.__cause__, ChallengeError)
        if lookup_challenged:
            reason = "Cloudflare blocked receipt lookup"
        elif upload_challenged:
            reason = f"Cloudflare challenged the upload response. {exc}"
        if upload_challenged or lookup_challenged:
            open_page(url, executable=args.browser, disabled=args.no_browser)
        raise UnknownSubmission(
            f"{reason}. Open {url} and sign in if prompted. "
            f"Check for the upload in your browser before submitting again. "
            f"To retry the read-only lookup, run qoj recover {operation['id']}."
        ) from exc
    confirm_operation(operations, operation, receipt)


def save_submission_cookies(root, client):
    try:
        save_cookies(root, client)
    except OSError as exc:
        print(f"Session save failed: {type(exc).__name__}; run qoj login to refresh the saved session", file=sys.stderr)


def run_diagnostics(args, root):
    if args.export:
        target = Path(args.export)
        dump(root, str(target))
        print("Database copied to " + str(target))
    if args.lines < 1:
        raise QojError("Use a positive number of lines")
    rows = timeline(root, args.operation, args.lines)
    if not rows:
        print("No events recorded yet.")
        return
    for row in rows:
        stamp = row['at'][5:19].replace('T', ' ')
        scope = '' if row['operation_id'] is None else f" op {row['operation_id']}"
        detail = '' if row['detail'] is None else ' ' + row['detail']
        print(f"{stamp}{scope} {row['event']}{detail}")


def run_recover(args, root, config, stack):
    with Operations(root) as operations:
        if args.operation is None:
            if args.abandon:
                raise QojError("Choose the operation to end: qoj recover NUMBER --abandon")
            pending = operations.pending()
            if not pending:
                print("All saved operations are resolved.")
                return
            if len(pending) != 1:
                raise QojError("Choose qoj recover NUMBER from pending operations: " +
                               ", ".join(str(row['id']) for row in pending))
            operation = pending[0]
        else:
            operation = operations.get(args.operation)
        if operation['state'] == 'confirmed':
            print("Submission received: " + operation['receipt'])
            return
        if operation['state'] != 'pending':
            print(f"Operation {operation['id']}: {operation['state']}")
            return
        if args.abandon:
            print(f"Check {operation['host']}/contest/{operation['cid']}/submissions first. "
                  "Ending verification permits another upload of the same code.")
            if input("End verification? [y/N] ").strip().lower() in ("y", "yes"):
                operations.finish(operation['id'], 'abandoned')
                print(f"Operation {operation['id']} released; submit can start a new operation.")
            return
        client = site_client(root, operation['host'], config, args, stack)
        recover_operation(client, operations, operation, args)
        save_submission_cookies(root, client)


def execute(args):
    with ExitStack() as stack:
        execute_command(args, stack)


def execute_command(args, stack):
    root = state_dir()
    config = load_config(root)
    if args.command == "recover":
        run_recover(args, root, config, stack)
    elif args.command == "diagnostics":
        run_diagnostics(args, root)
    elif args.command == "login":
        host = base_url(args.url)
        if args.with_browser:
            if host != "https://qoj.ac":
                raise QojError("QOJ VP browser login currently supports https://qoj.ac")
            client = browser_client(root, host, args, config, stack)
            username = client.status()
            if username in (None, "(account name unavailable)"):
                raise QojError("Sign in to https://qoj.ac in the browser with QOJ VP, then retry qoj login --with-browser")
            config.setdefault("browser_accounts", {})[host] = username
            if args.browser:
                config.setdefault("browser_launchers", {})[host] = args.browser
            config["host"] = host
            save_config(root, config)
            print(f"Logged in to {host} as {username} via QOJ VP")
            return
        client = QojClient(host)
        if args.session_file is not None:
            username = import_session(client, args.session_file)
        else:
            username = input("QOJ username: ").strip()
            password = getpass.getpass("QOJ password: ")
            try:
                if not username or not password:
                    raise QojError("Username and password are required")
                client.login(username, password)
            except ChallengeError as exc:
                raise QojError(f"Cloudflare blocked the terminal login at {exc.url}.") from exc
            finally:
                del password
        jar = http.cookiejar.MozillaCookieJar(str(root / (urlparse(host).hostname + ".cookies")))
        for cookie in client.session.cookies:
            jar.set_cookie(cookie)
        client.session.cookies = jar
        save_cookies(root, client)
        config.get("browser_accounts", {}).pop(host, None)
        config.get("browser_launchers", {}).pop(host, None)
        config["host"] = host
        save_config(root, config)
        print("Logged in to " + host + " as " + username)
    elif args.command == "contest":
        host = config["host"]
        client = site_client(root, host, config, args, stack)
        contest = client.contest(check_contest_host(args.contest, host))
        config["contests"][host] = contest
        save_cookies(root, client)
        save_config(root, config)
        print(f"Bound contest {contest['id']}: {contest['name']}")
        for label, problem in contest["problems"].items():
            print(f"  {label}: {problem['name']} ({problem['id']})")
    elif args.command == "status":
        host = config["host"]
        contest = config["contests"].get(host)
        print("Site: " + host)
        print(f"Contest: {contest['name']} ({contest['id']})" if contest else "Contest: not bound")
        client = site_client(root, host, config, args, stack)
        try:
            username = client.status()
        except QojError as exc:
            print("Login: unknown (" + str(exc) + ")")
            raise QojError("Could not verify login status") from exc
        print("Login: " + ("logged in as " + username if username else "not logged in"))
        browser_account = config.get("browser_accounts", {}).get(host)
        if browser_account and username != browser_account:
            raise QojError(f"QOJ VP was configured for {browser_account}. Sign in as that account or run qoj login --with-browser.")
        save_cookies(root, client)
    elif args.command == "samples":
        host = config["host"]
        client = make_client(root, host)
        if args.contest:
            contest = client.contest(check_contest_host(args.contest, host))
        else:
            contest = config["contests"].get(host)
        if not contest:
            raise QojError("No contest bound; run qoj contest CONTEST_ID")
        output = Path(args.output_dir)
        if not output.is_dir():
            raise QojError(f"Output directory does not exist: {output}")
        if (output / "samples.zip").exists() and not args.force:
            raise QojError(f"{output / 'samples.zip'} already exists; use --force to replace it")
        print(f"Downloading {contest['name']} ({contest['id']}) from {host}")
        with tempfile.TemporaryDirectory(prefix="qoj-download-") as workspace:
            samples, extras, warnings = download(client, contest, Path(workspace))
            for warning in warnings:
                print("WARNING: " + warning, file=sys.stderr)
            for path in write_archives(output, samples, extras, args.force):
                print("Created: " + str(path))
        save_cookies(root, client)
    else:
        run_submit(args, root, config)


def main():
    try:
        execute(parser().parse_args())
    except (QojError, OSError, sqlite3.Error) as exc:
        print("Error: " + str(exc), file=sys.stderr)
        return 2 if isinstance(exc, UnknownSubmission) else 1
    except KeyboardInterrupt:
        print("\nInterrupted. Use qoj recover to check saved submissions.", file=sys.stderr)
        return 130
    return 0


def submit_main():
    p = argparse.ArgumentParser(prog="qoj-submit", description="Submit to a bound QOJ contest")
    add_submit_args(p)
    args = p.parse_args()
    args.command = "submit"
    try:
        execute(args)
    except (QojError, OSError, sqlite3.Error) as exc:
        print("Error: " + str(exc), file=sys.stderr)
        return 2 if isinstance(exc, UnknownSubmission) else 1
    except KeyboardInterrupt:
        print("\nInterrupted. Use qoj recover to check saved submissions.", file=sys.stderr)
        return 130
    return 0
