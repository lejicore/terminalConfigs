#!/usr/bin/env python3
"""Wipe the memory of ONE Hermes profile.

Scope, by tier (all tiers are opt-in; nothing runs without --apply):

  honcho      delete every session in the profile's Honcho workspace, then every
              residual conclusion (both peers), then blank every peer card.
              What this removes: all messages, embeddings, conclusions, cards.
              What it cannot remove: the workspace record itself (admin-only).
  memories    reset $PROFILE/memories/{USER,MEMORY}.md (backed up first).
  transcript  move $PROFILE/state.db aside (local chat history + FTS index).

Usage:
  # dry run (default): prints the inventory, touches nothing
  python3 honcho-profile-wipe.py --profile investigator
  # inspect the stored conclusions WITHOUT putting them in an agent transcript
  python3 honcho-profile-wipe.py --profile investigator --out /tmp/conc.md
  python3 honcho-profile-wipe.py --profile investigator --out /tmp/conc.md --grep group
  # terminal text is opt-in only (it becomes tool output / corpus noise)
  python3 honcho-profile-wipe.py --profile investigator --print 10
  # apply
  python3 honcho-profile-wipe.py --profile investigator --apply honcho
  python3 honcho-profile-wipe.py --profile investigator --apply honcho,memories

Run it as the host user with the runtime interpreter:
  PY=$(ls -d /nix/store/*hermes-agent-env/bin/python3 | head -1)
  RTK_DISABLED=1 $PY honcho-profile-wipe.py --profile investigator
"""

import argparse
import json
import os
import shutil
import sys
import time

HERMES_HOME = os.environ.get("HERMES_HOME", "/var/lib/hermes-agent")
MEMORY_CAP = 4400
USER_CAP = 2750


def profile_dir(name):
    d = os.path.join(HERMES_HOME, "profiles", name)
    if not os.path.isdir(d):
        sys.exit(f"no such profile home: {d}")
    return d


def load_cfg(pdir):
    with open(os.path.join(pdir, "honcho.json")) as f:
        cfg = json.load(f)
    return cfg


def resolve(cfg, profile):
    """Host key for a role profile is `hermes_<profile>`; sparse blocks inherit root.

    A sparse host block must NOT inherit `workspace` from another host: absent
    `workspace` resolves to the host key itself (honcho.config_panel semantics).
    """
    hosts = cfg.get("hosts") or {}
    for candidate in (f"hermes_{profile}", profile, "hermes"):
        if candidate in hosts:
            hostkey = candidate
            break
    else:
        sys.exit(f"no Honcho host block for profile '{profile}' in honcho.json")
    block = hosts[hostkey]
    workspace = block.get("workspace") or hostkey
    tok = block.get("apiKey") or cfg.get("apiKey")
    base = block.get("baseUrl") or cfg.get("baseUrl")
    if not tok or not base:
        sys.exit(f"profile '{profile}' has no Honcho key/base URL")
    return workspace, tok, base, hostkey


def client(workspace, tok, base):
    import glob
    try:
        from honcho import Honcho
    except ModuleNotFoundError:
        # The SDK ships as its own Nix store path, not inside any hermes-agent-env.
        # Do not rely on the caller's PYTHONPATH: an interactive shell has none.
        for cand in sorted(glob.glob("/nix/store/*honcho-ai*-site-packages")):
            if os.path.isdir(os.path.join(cand, "honcho")):
                sys.path.insert(0, cand)
        try:
            from honcho import Honcho
        except ModuleNotFoundError:
            sys.exit(
                "honcho SDK not found. Export the store path first:\n"
                "  PYTHONPATH=$(ls -d /nix/store/*honcho-ai*-site-packages | head -1)"
            )
    return Honcho(base_url=base, api_key=tok, workspace_id=workspace)


def _one_line(text, width=None):
    flat = " ".join(str(text).split())
    if width and len(flat) > width:
        return flat[: width - 1] + "…"
    return flat


def render_conclusions(workspace, peers, show, out, pattern=None):
    """Dump conclusions to a file; print them only when `show` is explicitly set."""
    limit = None if show == "all" else (int(show) if show else 0)
    if pattern:
        peers = [(pid, [r for r in rows if pattern.lower() in str(r.content).lower()])
                 for pid, rows in peers]
    if pattern:
        kept = sum(len(rows) for _pid, rows in peers)
        print(f"\n[filter] {kept} conclusions match {pattern!r}")
    if out:
        stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        with open(out, "w", encoding="utf-8") as f:
            f.write(f"# Honcho conclusions — workspace `{workspace}`\n\n")
            f.write(f"Generated: {stamp}\n")
            if pattern:
                f.write(f"Filter: `{pattern}`\n")
            total = sum(len(rows) for _pid, rows in peers)
            f.write(f"Total: {total} conclusions across {len(peers)} peers\n")
            for pid, rows in peers:
                f.write(f"\n## {pid} — {len(rows)}\n\n")
                for r in rows:
                    ts = str(getattr(r, "created_at", ""))[:10]
                    cid = getattr(r, "id", "")
                    f.write(f"- `{ts}` `{cid}` {_one_line(r.content)}\n")
        print(f"[dump] wrote {total} conclusions to {out}")
        if not show:
            return

    for pid, rows in peers:
        chosen = rows if limit is None else rows[:limit]
        suffix = "" if limit is None else f", showing {len(chosen)}"
        print(f"\n[{pid}] {len(rows)} conclusions{suffix}")
        for r in chosen:
            ts = str(getattr(r, "created_at", ""))[:10]
            print(f"  - {ts}  {_one_line(r.content)}")


def inventory(h, workspace, show=None, out=None, pattern=None):
    peers = []
    sessions = list(h.sessions())
    for p in h.peers():
        pid = getattr(p, "id", None)
        try:
            rows = list(h.peer(pid).conclusions.list())
        except Exception as exc:  # noqa: BLE001
            rows = []
            print(f"  ! {pid}: conclusion list failed: {type(exc).__name__}: {exc}")
        peers.append((pid, rows))
    print(f"workspace: {workspace}")
    print(f"  sessions   : {len(sessions)}")
    print(f"  peers      : {len(peers)}")
    for pid, rows in peers:
        print(f"    - {pid:<22} conclusions={len(rows)}")
    if out or show or pattern:
        render_conclusions(workspace, peers, show, out, pattern)
    return sessions, peers


def wipe_honcho(h, workspace, sessions, peers, delay=0.15):
    print(f"\n[honcho] deleting {len(sessions)} sessions in {workspace}")
    gone = missing = failed = 0
    for s in sessions:
        sid = getattr(s, "id", None)
        try:
            s.delete()
            gone += 1
        except Exception as exc:  # noqa: BLE001
            name = type(exc).__name__
            if "NotFound" in name:
                missing += 1
            else:
                failed += 1
                print(f"  ! {sid}: {name}: {exc}")
        if delay:
            time.sleep(delay)
        if (gone + missing + failed) % 25 == 0:
            print(f"  ... {gone + missing + failed}/{len(sessions)}")
    print(f"  sessions deleted={gone} already-absent={missing} failed={failed}")

    print("[honcho] deleting residual conclusions")
    total = 0
    for pid, _ in peers:
        p = h.peer(pid)
        try:
            rows = list(p.conclusions.list())
        except Exception as exc:  # noqa: BLE001
            print(f"  ! {pid}: {type(exc).__name__}: {exc}")
            continue
        ok = 0
        for r in rows:
            cid = getattr(r, "id", None)
            try:
                p.conclusions.delete(cid)
                ok += 1
            except Exception as exc:  # noqa: BLE001
                if "NotFound" not in type(exc).__name__:
                    print(f"  ! {pid}/{cid}: {type(exc).__name__}: {exc}")
        total += ok
        print(f"  {pid:<22} deleted={ok} of {len(rows)}")
    print(f"  conclusions deleted={total}")

    print("[honcho] blanking peer cards")
    for pid, _ in peers:
        try:
            h.peer(pid).set_card([])
            print(f"  {pid:<22} card -> []")
        except Exception as exc:  # noqa: BLE001
            print(f"  ! {pid}: {type(exc).__name__}: {exc}")


def reset_memories(pdir, apply):
    mem = os.path.join(pdir, "memories")
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    for fname, cap in (("MEMORY.md", MEMORY_CAP), ("USER.md", USER_CAP)):
        path = os.path.join(mem, fname)
        if not os.path.exists(path):
            print(f"  {fname}: absent")
            continue
        text = open(path, encoding="utf-8").read()
        body = text.strip()
        print(f"  {fname}: {len(text)} chars, {body.count(chr(10) + '\u00a7' + chr(10)) + 1 if body else 0} entries")
        if apply:
            backup = f"{path}.bak-wipe-{stamp}"
            shutil.copy2(path, backup)
            empty = ""
            assert len(empty) <= cap
            with open(path, "w", encoding="utf-8") as f:
                f.write(empty)
            print(f"    backed up -> {os.path.basename(backup)}; file emptied")


def park_transcript(pdir, apply):
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    db = os.path.join(pdir, "state.db")
    if not os.path.exists(db):
        print("  state.db absent")
        return
    print(f"  state.db: {os.path.getsize(db)/1e6:.1f} MB")
    if apply:
        for suffix in ("", "-wal", "-shm"):
            src = db + suffix
            if os.path.exists(src):
                dst = f"{db}{suffix}.parked-{stamp}"
                shutil.move(src, dst)
                print(f"    moved {os.path.basename(src)} -> {os.path.basename(dst)}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--profile", required=True)
    ap.add_argument("--apply", default="", help="comma list: honcho,memories,transcript")
    ap.add_argument("--delay", type=float, default=0.15, help="sleep between session deletes")
    ap.add_argument(
        "--print",
        dest="show",
        nargs="?",
        const="all",
        default=None,
        help="OPT-IN: print conclusion text to stdout (--print N or --print for all). "
        "Preferred: --out FILE — stdout text becomes tool output and corpus noise.",
    )
    ap.add_argument("--out", default=None, help="write conclusions to a markdown file (safe path)")
    ap.add_argument("--grep", default=None, help="keep only conclusions containing this substring")
    args = ap.parse_args()
    if args.show not in (None, "all"):
        if not args.show.isdigit() or int(args.show) < 1:
            sys.exit(f"--print takes a positive integer or nothing, got '{args.show}'")
    if args.show and not args.out:
        print(
            "[warn] printing conclusion text to stdout: in an agent session this lands in the "
            "transcript and is mined by the memory deriver. Use --out to keep it out.",
            file=sys.stderr,
        )
    tiers = [t.strip() for t in args.apply.split(",") if t.strip()]
    for t in tiers:
        if t not in ("honcho", "memories", "transcript"):
            sys.exit(f"unknown tier: {t}")

    pdir = profile_dir(args.profile)
    cfg = load_cfg(pdir)
    workspace, tok, base, hostkey = resolve(cfg, args.profile)
    if workspace != hostkey and not tiers:
        print(f"note: workspace '{workspace}' is not the host key '{hostkey}'")

    h = client(workspace, tok, base)
    sessions, peers = inventory(h, workspace, show=args.show, out=args.out, pattern=args.grep)

    print(f"\nmode: {'APPLY ' + ','.join(tiers) if tiers else 'DRY RUN (nothing written)'}")

    if "honcho" in tiers:
        wipe_honcho(h, workspace, sessions, peers, delay=args.delay)
    if "memories" in tiers:
        print("\n[memories]")
        reset_memories(pdir, apply=True)
    if "transcript" in tiers:
        print("\n[transcript]")
        park_transcript(pdir, apply=True)

    if not tiers:
        print("\n[memories]")
        reset_memories(pdir, apply=False)
        print("\n[transcript]")
        park_transcript(pdir, apply=False)
        print("\nre-run with --apply honcho,memories,transcript to execute.")


if __name__ == "__main__":
    main()
