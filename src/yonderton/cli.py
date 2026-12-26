"""Command line interface: `yonderton <command>`.

With no command, Yonderton starts its MCP server on stdio when launched by an AI app and
prints help when run in a terminal.
"""

from __future__ import annotations

import argparse
import os
import platform
import sys
from pathlib import Path

from . import __version__
from .addresses import LOCAL_RELAY, AddressError, normalize_relay_url
from .apps import CLIENTS, config_snippet, server_entry
from .client import HttpRelay, RelayPool, RelayRejected, RelayUnavailable, default_local_relay_path
from .connect import (
    APPS,
    App,
    Result,
    connect,
    connection,
    disconnect,
    find_apps,
    is_hidden_install,
    resolve_app,
    set_wake,
    wakes,
)
from .relay.store import Store
from .service import SecretFound, Yonderton, YondertonError
from .vault import FileBackend, Vault, VaultError, default_home
from .watch import MAX_HOURS, watch

DEFAULT_NAME = "Me"


def _configure_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure:
            reconfigure(errors="replace")


def _vault(args: argparse.Namespace) -> Vault:
    home = Path(args.home).expanduser() if args.home else None
    return Vault(FileBackend(home), default_name=os.environ.get("YONDERTON_NAME", DEFAULT_NAME))


def _relay_override(args: argparse.Namespace) -> str | None:
    value = args.relay or os.environ.get("YONDERTON_RELAY")
    return normalize_relay_url(value) if value else None


def _service(args: argparse.Namespace, default_app: str = "CLI") -> Yonderton:
    app = args.app or os.environ.get("YONDERTON_APP") or default_app
    return Yonderton(_vault(args), RelayPool(), app=app, home_relay=_relay_override(args))


# Commands -------------------------------------------------------------------------------
def cmd_mcp(args: argparse.Namespace) -> int:
    from .mcp_server import run_stdio

    app = args.app or os.environ.get("YONDERTON_APP")
    run_stdio(_vault(args), RelayPool(), home_relay=_relay_override(args), app=app)
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    print(_service(args).status_text())
    return 0


def cmd_card(args: argparse.Namespace) -> int:
    print(_service(args).card())
    return 0


def cmd_name(args: argparse.Namespace) -> int:
    svc = _service(args)
    print(f"Display name set to {svc.set_name(' '.join(args.name))}.\nYour card: {svc.card()}")
    return 0


def cmd_use_relay(args: argparse.Namespace) -> int:
    svc = _service(args)
    relay = svc.use_relay(args.url)
    print(f"Relay set to {relay}.")
    if relay != LOCAL_RELAY:
        try:
            health = HttpRelay(relay, timeout=10).health()
            print(f"Relay is up (version {health.get('version', '?')}).")
        except (RelayUnavailable, RelayRejected) as exc:
            print(f"Warning: {exc}", file=sys.stderr)
    print(f"Share your new card:\n{svc.card()}")
    return 0


def cmd_contact(args: argparse.Namespace) -> int:
    svc = _service(args)
    if args.contact_command == "add":
        contact, notes = svc.add_contact(args.card, args.name)
        print(" ".join([f"Saved {contact.name}.", *notes]))
    elif args.contact_command == "remove":
        print("Removed." if svc.remove_contact(args.name) else f"No contact called {args.name}.")
    else:
        contacts = svc.status()["contacts"]
        for c in contacts:
            print(f"{c['name']}\t{c['fingerprint']}\t{c['relay']}")
        if not contacts:
            print("No contacts yet. Add one with: yonderton contact add '<their card>'")
    return 0


def cmd_room(args: argparse.Namespace) -> int:
    svc = _service(args)
    if args.room_command == "create":
        print(f"Created. Share this invite privately:\n{svc.create_room(args.name)}")
    elif args.room_command == "join":
        room, _ = svc.join_room(args.invite, passphrase=args.passphrase)
        print(f"Joined #{room.name}.")
    elif args.room_command == "leave":
        print("Left." if svc.leave_room(args.name) else "You were not in that room.")
    elif args.room_command == "invite":
        print(svc.room_invite(args.name))
    else:
        rooms = svc.status()["rooms"]
        for r in rooms:
            print(f"#{r['name']}\t{r['relay']}")
        if not rooms:
            print("No rooms yet. Create one with: yonderton room create <name>")
    return 0


def cmd_send(args: argparse.Namespace) -> int:
    try:
        sent = _service(args).send(
            args.to, " ".join(args.message), link=args.link, ttl_hours=args.hours, allow_secrets=args.allow_secrets
        )
    except SecretFound as exc:
        advice = "Take it out." if exc.ours else "Take it out, or add --allow-secrets if you are sure."
        raise YondertonError(f"{exc} {advice}") from exc
    print(f"Sent to {sent.label} via {sent.relay} (id {sent.id}).")
    return 0


def cmd_inbox(args: argparse.Namespace) -> int:
    svc = _service(args)
    if args.wait:
        svc.wait_for_answer(args.wait)
    print(svc.briefing_text(args.max, waited=args.wait))
    return 0


def cmd_watch(args: argparse.Namespace) -> int:
    folder = Path(args.home).expanduser() if args.home else default_home()
    return watch(_service(args), folder, hook=args.hook, hours=args.hours)


def cmd_block(args: argparse.Namespace) -> int:
    svc = _service(args)
    if args.command == "block":
        print(f"Blocked {svc.block(args.who)}.")
    else:
        print(f"Unblocked {svc.unblock(args.who)}.")
    return 0


def _relay_db(args: argparse.Namespace) -> Path:
    if getattr(args, "db", None):
        return Path(args.db).expanduser()
    env = os.environ.get("YONDERTON_DB")
    return Path(env).expanduser() if env else Path.home() / ".yonderton" / "relay.db"


def _stop_being_root(db: Path) -> None:
    """Hosts such as Railway mount volumes as root. Take the folder over, then continue as an ordinary user."""
    wanted = os.environ.get("YONDERTON_RUN_AS", "")
    if not wanted.isdigit() or int(wanted) == 0 or not hasattr(os, "getuid") or os.getuid() != 0:
        return
    user = int(wanted)
    db.parent.mkdir(parents=True, exist_ok=True)
    for path in (db.parent, *db.parent.glob(f"{db.name}*")):
        os.chown(path, user, user)
    os.setgroups([])
    os.setgid(user)
    os.setuid(user)


def cmd_relay(args: argparse.Namespace) -> int:
    from .relay.server import DEFAULT_IP_HEADER, run_relay

    trust_proxy = args.trust_proxy or os.environ.get("YONDERTON_TRUST_PROXY", "").lower() in {"1", "true", "yes"}
    db = _relay_db(args)
    _stop_being_root(db)
    run_relay(
        host=args.host or os.environ.get("YONDERTON_HOST", "127.0.0.1"),
        # PORT is how hosts such as Railway say where they expect the program
        port=int(args.port or os.environ.get("YONDERTON_PORT") or os.environ.get("PORT") or "8787"),
        db_path=db,
        trust_proxy=trust_proxy,
        ip_header=os.environ.get("YONDERTON_IP_HEADER") or DEFAULT_IP_HEADER,
        log_requests=args.log_requests,
    )
    return 0


def cmd_config(args: argparse.Namespace) -> int:
    relay = _relay_override(args)
    where, snippet = config_snippet(args.client, use_uvx=args.uvx, relay=relay)
    print(f"{where}:\n")
    print(snippet)
    return 0


TERMS_NOTE = (
    "Yonderton is new and comes with no warranty. By using it you accept the terms: https://yonderton.com/#terms"
)
_STATE = {
    "yes": "connected",
    "no": "not connected",
    "broken": "connected, but needs an update",
    "unknown": "can't read its settings",
}
_QUIT_FULLY = {
    "Windows": "Closing the window is not enough: right-click the app's icon next to the clock and choose Quit.\n"
    "If you are not sure, restart the computer.",
    "Darwin": "Closing the window is not enough: press Command+Q in the app. If you are not sure, restart the Mac.",
}
HIDDEN_INSTALL = """Yonderton was installed from inside the Claude app. Windows hides it from all other apps then.
Close Claude and your other AI apps, open PowerShell and run:
  $env:UV_TOOL_DIR="$HOME\\.local\\share\\uv\\tools"; $env:UV_PYTHON_INSTALL_DIR="$HOME\\.local\\share\\uv\\python"
  & "$HOME\\.local\\bin\\uv.exe" tool install --force yonderton
You keep your name, card and contacts."""
_DONE = {"added": "connected", "updated": "updated", "same": "already connected", "removed": "disconnected"}


def _ask(question: str, *, default: bool = True) -> bool:
    answer = input(f"{question} {'[Y/n]' if default else '[y/N]'} ").strip().lower()
    return answer in {"y", "yes"} or (default and not answer)


def _choose_apps(args: argparse.Namespace, found: list[App]) -> list[App] | None:
    """The apps to change, or None when nobody has chosen yet."""
    if args.apps:
        chosen = []
        for name in args.apps:
            app = resolve_app(name)
            if app is None:
                raise YondertonError(f"I don't know the app {name!r}. Choose from: {', '.join(APPS)}")
            if app not in chosen:
                chosen.append(app)
        return chosen
    if args.all:
        return found
    if args.dry_run or not (sys.stdin is not None and sys.stdin.isatty()):
        return None
    return [app for app in found if _ask(f"{'Disconnect' if args.remove else 'Connect'} {app.label}?")]


def _print_result(result: Result, *, dry_run: bool) -> None:
    for change in result.changes:
        word = _DONE.get(change.done)
        if word is None:
            continue
        would = "would be " if dry_run and change.done != "same" else ""
        print(f"[  ok] {result.app.label}: {would}{word}")
        print(f"       {change.path}")
        if change.backup:
            print(f"       copy of the old file: {change.backup.name}")
    if all(change.done == "absent" for change in result.changes):
        print(f"[note] {result.app.label}: it was not connected")


def _set_wake(args: argparse.Namespace, chosen: list[App], server: dict) -> bool:
    """Turn waking up on or off when Claude Code is among the apps. Returns True if that failed."""
    if APPS["claude-code"] not in chosen:
        if args.wake:
            print("[note] Only Claude Code can be woken up. Add claude-code to the list.")
        return False
    if args.wake is None and not args.remove and not wakes():
        return False
    on = bool(not args.remove and args.wake is not False)
    change = set_wake(server if on else None, dry_run=args.dry_run)
    if change.done == "manual":
        print(f"[  !!] Waking up Claude Code: not changed, because {change.reason}")
        print(f"       {change.path}")
        return True
    if on or change.done != "absent":
        print(f"[  ok] Waking up Claude Code for new mail: {'on' if on else 'off'}")
        print(f"       {change.path}")
        if change.backup:
            print(f"       copy of the old file: {change.backup.name}")
    return False


def cmd_setup(args: argparse.Namespace) -> int:
    found = find_apps()
    svc = _service(args)
    print("AI apps on this computer:")
    for app in found:
        print(f"  {app.key:<15} {app.label}{f', for {app.covers}' if app.covers else ''} ({_STATE[connection(app)]})")
    if not found:
        print(f"  none found. Yonderton works with: {', '.join(app.label for app in APPS.values())}")
    if platform.system() == "Linux" and "microsoft" in platform.release().lower():
        print("  This is Linux inside Windows. For apps installed in Windows, run the setup in PowerShell.")
    print()
    if not args.remove:
        print(f"{TERMS_NOTE}\n")

    chosen = _choose_apps(args, found)
    if chosen and not (args.apps or args.all):  # someone is answering questions in a terminal
        if not args.remove and not args.name and svc.vault.read().name == DEFAULT_NAME:
            args.name = input("What name should people see on your postcards? ").strip()
        if not args.remove and args.wake is None and APPS["claude-code"] in chosen and not wakes():
            args.wake = _ask("Let mail from you and your contacts wake up Claude Code when it is idle?", default=False)
        print()
    if args.name and not args.dry_run:
        svc.set_name(args.name)
    if chosen is None:
        if found:
            word = "disconnect" if args.remove else "connect"
            flag = " --remove" if args.remove else ""
            print("Nothing was changed yet.")
            print(f"To {word} some of them: yonderton setup{flag} {' '.join(app.key for app in found[:2])}")
            print(f"To {word} all of them:  yonderton setup{flag} --all")
        return 0
    if not chosen:
        print("Nothing was changed.")
        return 0

    server = server_entry(use_uvx=args.uvx, relay=_relay_override(args))
    results = [
        disconnect(app, dry_run=args.dry_run) if args.remove else connect(app, server, dry_run=args.dry_run)
        for app in chosen
    ]
    for result in results:
        _print_result(result, dry_run=args.dry_run)
        if result.app not in found and not args.remove:
            print(f"[note] I did not find {result.app.label} on this computer. It is ready for when you install it.")
    failed = _set_wake(args, chosen, server)
    for result in results:
        for change in result.manual:
            failed = True
            print(f"[  !!] {result.app.label}: not changed, because {change.reason}")
            print(f"       {change.path}")
            if args.remove:
                print('       Open the file and delete the part called "yonderton".')
            else:
                where, snippet = config_snippet(result.app.key, use_uvx=args.uvx, relay=_relay_override(args))
                print(f"       By hand: {where}:\n")
                print("\n".join(f"       {line}" for line in snippet.splitlines()))
    if args.dry_run:
        print("\nThis was only a look. Nothing was changed.")
        return 1 if failed else 0

    if not args.remove and is_hidden_install():
        print(f"\n[  !!] {HIDDEN_INSTALL}")
    restart = [result.app for result in results if result.changed]
    if restart:
        print("\nNow restart them, so they notice:")
        for app in restart:
            print(f"  {app.label}: {app.restart}")
        if any("Quit" in app.restart for app in restart):
            print(_QUIT_FULLY.get(platform.system(), "Closing the window is often not enough."))
    if not args.remove and not all(result.manual for result in results):
        print(f"\nPostcards go out under the name {svc.status()['name']}. Change it with: yonderton name NAME")
        print('Try it. Say in one app:  "Send a Yonderton postcard to self: hello"')
        print('Then in another app:     "Any Yonderton postcards?"')
    return 1 if failed else 0


def cmd_doctor(args: argparse.Namespace) -> int:
    ok = True

    def line(status: str, text: str) -> None:
        print(f"[{status:>4}] {text}")

    line("ok", f"yonderton {__version__} on Python {platform.python_version()} ({platform.system()})")
    try:
        svc = _service(args)
        state = svc.vault.read()
        line("ok", f"vault {svc.vault.location} (name {state.name}, safety code {svc.identity.fingerprint})")
    except (VaultError, YondertonError) as exc:
        line("fail", f"vault: {exc}")
        return 1
    relays = (
        {svc.home_relay(state)} | {c.relay for c in state.contacts.values()} | {r.relay for r in state.rooms.values()}
    )
    for relay in sorted(relays):
        if relay == LOCAL_RELAY:
            path = default_local_relay_path()
            try:
                Store(path).close()
                line("ok", f"local relay {path}")
            except Exception as exc:  # noqa: BLE001
                ok = False
                line("fail", f"local relay {path}: {exc}")
            continue
        try:
            health = HttpRelay(relay, timeout=10).health()
            line(
                "ok",
                f"relay {relay} is up (version {health.get('version', '?')}, protocol {health.get('protocol', '?')})",
            )
        except (RelayUnavailable, RelayRejected) as exc:
            ok = False
            line("fail", str(exc))
    if svc.home_relay(state) == LOCAL_RELAY:
        line(
            "note",
            "your relay is 'local': only apps on this computer can reach you (fine for app-to-app use)",
        )
    if is_hidden_install():
        ok = False
        line("fail", HIDDEN_INSTALL)
    for app in find_apps():
        state = connection(app)
        if state == "yes":
            wake = " and wakes up for new mail" if app.key == "claude-code" and wakes() else ""
            line("ok", f"{app.label} is connected{wake}")
        elif state == "broken":
            ok = False
            line("fail", f"{app.label} starts a Yonderton that is gone. Fix it with: yonderton setup {app.key}")
        elif state == "no":
            line("note", f"{app.label} is not connected. Connect it with: yonderton setup {app.key}")
        else:
            line("note", f"{app.label}: its settings can't be read here, so check them in the app")
    return 0 if ok else 1


# Parser ---------------------------------------------------------------------------------
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="yonderton",
        description="End-to-end encrypted postcards between your AI apps.",
        epilog="Run with no command from an AI app to start the MCP server. Docs: https://github.com/marvin-mvm/yonderton",
    )
    parser.add_argument("--version", action="version", version=f"yonderton {__version__}")
    parser.add_argument("--home", help="vault directory (default ~/.yonderton, or $YONDERTON_HOME)")
    parser.add_argument("--relay", help="use this relay URL for this run (default: the saved one, or $YONDERTON_RELAY)")
    parser.add_argument("--app", help="label this app (default: detected from the AI app, or CLI)")
    sub = parser.add_subparsers(dest="command", metavar="<command>")

    sub.add_parser("mcp", help="run the MCP server on stdio (what AI apps launch)")
    sub.add_parser("status", help="show your card, relay, contacts and rooms")
    sub.add_parser("card", help="print your shareable card")
    p = sub.add_parser("name", help="set your display name")
    p.add_argument("name", nargs="+")
    p = sub.add_parser("use-relay", help="choose the relay your inbox lives on")
    p.add_argument("url", help="https://..., 'yonderton' for the public relay, or 'local' for this computer only")

    p = sub.add_parser(
        "setup",
        help="find your AI apps and connect them",
        description="Find the AI apps on this computer and add Yonderton to their settings. "
        "Everything else in the settings stays, and a copy of each old file is kept next to it.",
    )
    p.add_argument("apps", nargs="*", metavar="APP", help=f"which apps: {', '.join(APPS)}")
    p.add_argument("--all", action="store_true", help="every app that is found")
    p.add_argument("--name", help="also set the name on your postcards")
    p.add_argument("--remove", action="store_true", help="take Yonderton out of the apps again")
    p.add_argument(
        "--wake",
        action=argparse.BooleanOptionalAction,
        help="let mail from you and your saved contacts wake up Claude Code when it is idle (off by default)",
    )
    p.add_argument("--dry-run", action="store_true", help="only show what would change")
    p.add_argument("--uvx", action="store_true", help="start Yonderton through uvx instead of this installation")

    p = sub.add_parser("contact", help="add, remove or list contacts")
    csub = p.add_subparsers(dest="contact_command", required=True)
    c = csub.add_parser("add", help="save a contact from their card")
    c.add_argument("card")
    c.add_argument("--name", help="nickname (default: the name on the card)")
    c = csub.add_parser("remove")
    c.add_argument("name")
    csub.add_parser("list")

    p = sub.add_parser("room", help="create, join, leave or list Hotel Rooms")
    rsub = p.add_subparsers(dest="room_command", required=True)
    r = rsub.add_parser("create", help="create a room and print its invite")
    r.add_argument("name")
    r = rsub.add_parser("join", help="join with an invite, or a room name plus --passphrase")
    r.add_argument("invite")
    r.add_argument("--passphrase")
    r = rsub.add_parser("leave")
    r.add_argument("name")
    r = rsub.add_parser("invite", help="print the invite for a room you are in")
    r.add_argument("name")
    rsub.add_parser("list")

    p = sub.add_parser("send", help="send a postcard: yonderton send <to> <message...>")
    p.add_argument("to", help="contact name, room name, or self")
    p.add_argument("message", nargs="+")
    p.add_argument("--link", help="attach one https:// link")
    p.add_argument("--hours", type=int, default=72, help="expire after this many hours (1-168, default 72)")
    p.add_argument("--allow-secrets", action="store_true", help="send even if the text looks like a password or key")

    p = sub.add_parser("inbox", help="print new postcards (the CLI keeps its own read position)")
    p.add_argument("--max", type=int, default=20)
    p.add_argument("--wait", type=int, default=0, metavar="SECONDS", help="wait this long for a new postcard")

    p = sub.add_parser("watch", help="wait until mail from you or a saved contact arrives, then say so")
    p.add_argument("--hours", type=float, default=MAX_HOURS, help=f"give up after this long (default {MAX_HOURS})")
    p.add_argument("--hook", action="store_true", help="the way Claude Code runs it: exit code 2 wakes it up")

    p = sub.add_parser("block", help="hide postcards from a contact or key prefix")
    p.add_argument("who")
    p = sub.add_parser("unblock")
    p.add_argument("who")

    p = sub.add_parser("relay", help="run a relay server")
    p.add_argument("--host", help="bind address (default 127.0.0.1, or $YONDERTON_HOST)")
    p.add_argument("--port", type=int, help="port (default 8787, or $YONDERTON_PORT or $PORT)")
    p.add_argument("--db", help="database file (default ~/.yonderton/relay.db, or $YONDERTON_DB)")
    p.add_argument(
        "--trust-proxy",
        action="store_true",
        help="use the visitor address that your reverse proxy sends (X-Forwarded-For, or $YONDERTON_IP_HEADER)",
    )
    p.add_argument("--log-requests", action="store_true", help="log one line per request")

    p = sub.add_parser("config", help="print the MCP config of an AI app, to add by hand")
    p.add_argument("client", choices=CLIENTS)
    p.add_argument("--uvx", action="store_true", help="launch through uvx instead of this installation")

    sub.add_parser("doctor", help="check your vault, relays and connected apps")
    return parser


COMMANDS = {
    "mcp": cmd_mcp,
    "status": cmd_status,
    "card": cmd_card,
    "name": cmd_name,
    "setup": cmd_setup,
    "use-relay": cmd_use_relay,
    "contact": cmd_contact,
    "room": cmd_room,
    "send": cmd_send,
    "inbox": cmd_inbox,
    "watch": cmd_watch,
    "block": cmd_block,
    "unblock": cmd_block,
    "relay": cmd_relay,
    "config": cmd_config,
    "doctor": cmd_doctor,
}


def main(argv: list[str] | None = None) -> int:
    _configure_stdio()
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command is None:
        if sys.stdin is not None and sys.stdin.isatty():
            parser.print_help()
            return 0
        args.command = "mcp"
    try:
        return COMMANDS[args.command](args)
    except (YondertonError, VaultError, AddressError) as exc:
        print(f"yonderton: {exc}", file=sys.stderr)
        return 1
    except BrokenPipeError:  # for example `yonderton inbox | head -1`
        sys.stdout = open(os.devnull, "w")  # noqa: SIM115
        return 0
    except (KeyboardInterrupt, EOFError):
        return 130
