# CurlyLine

**A landline for kids, that you run yourself.** Each house gets an ordinary corded or cordless home phone plugged into a small adapter box. Kids pick it up and dial a three-digit number to reach cousins, grandparents and friends. They can call, and be called by, only the people their parents have approved. There is no screen, no texting, no apps and no strangers.

Parents get a simple web app: approve who can call whom, set quiet hours, and silence a phone for the evening. One person runs a small server (about $5 a month, or a mini computer at home) that connects the houses. Calls between houses are free.

If you have seen kids' landline services such as Tin Can, this is the same idea as a free, open-source, do-it-yourself project: you own the server, the phones and the data, and you do the setup. CurlyLine is not affiliated with Tin Can or any other company.

This is the code behind one family's working system, published as a **reference implementation**.

**No help is offered.** There is no support, no issue tracker, and no promise that questions, pull requests or emails will be answered. The [Discussions](https://github.com/justlookingaround5/curlyline/discussions) tab is open for people who run it to help each other; the author does not answer there. Take it, fork it, and make it yours.

The code runs one real system every day. Expect to read code, and expect to adapt it. What has and has not been tested is listed in [docs/TESTING.md](docs/TESTING.md).

## Read this first

- **No 911.** This system cannot place emergency calls. Dialing 911 plays a recorded message saying so. Do not make it anyone's only phone, and tell every household that uses it.
- **Caller ID is not authentication.** Inbound calls from regular phone numbers are allowed by matching the caller's number against an approved list. Caller ID can be forged. Treat the approved list as a spam filter for a kids' phone, not as security.
- **You run a server on the public internet.** You are responsible for patching it, backing it up, and paying for it.
- **You pay for phone service.** Calls between houses are free. Calls to and from regular phone numbers go through a SIP trunk provider that bills you.

<p>
<img src="docs/img/parent-home.png" width="250" alt="The parent app: one family's phone, with ringing controls">
<img src="docs/img/admin-checklist.png" width="250" alt="The admin app's getting-started checklist">
<img src="docs/img/box-setup.png" width="250" alt="Step-by-step box setup with the exact values to enter">
</p>

## What it does

- Three-digit extensions between houses, with no reach to the outside world by default.
- Parent-approved connections: two phones can call each other only when both families agree. Families pair with a code before they can see or request each other's phones.
- Quiet hours and snooze per phone. A parent can choose callers who still ring through quiet hours.
- A caller who cannot get through hears why in plain words: quiet hours, do not disturb, or not connected yet.
- Optional inbound calls from approved cell numbers, and optional "dial 9" outbound calling for chosen phones (grandparents, for example).
- A parent web app (installable on a phone's home screen) and an admin app.
- Remote configuration of the adapter boxes, so you never need to visit a house after setup.
- Monitoring that emails you when a box or the trunk goes offline.

## How it fits together

```
 phone ── adapter box ──┐
 phone ── adapter box ──┼── internet ── your server ── SIP trunk ── regular phone network
 phone ── adapter box ──┘                (Asterisk + this app)
```

| Piece | What this project uses |
|---|---|
| Server | A small Linux VPS (1 GB RAM is plenty), Ubuntu 24.04 |
| Phone system | Asterisk 20 (PJSIP) |
| Adapter boxes | Grandstream HT801 / HT802 (analog phone to SIP) |
| SIP trunk (optional) | Telnyx; any provider that supports SIP registration should work with small changes |
| App | Python, FastAPI, SQLite, plain HTML and JavaScript, behind nginx |

The app owns Asterisk's `pjsip.conf` and `extensions.conf`. Every change in the web app regenerates both files and reloads Asterisk. If a reload loses most of the dial plan, the app restores the previous files automatically.

## Code layout

| File | Purpose |
|---|---|
| `server.py` | Web app and API routes |
| `clcore.py` | Paths, database, sessions, shared helpers |
| `cldialplan.py` | Generates the Asterisk configuration and applies it safely |
| `clprovision.py` | Generates Grandstream box configuration |
| `clpstn.py` | Approved-number and contact helpers |
| `clpeer.py` | Links between separately run servers |
| `static/` | Parent app, admin app, landing page |
| `scripts/` | Setup, box onboarding, monitoring, backup |
| `deploy/` | Sample nginx, systemd, cron and environment files |
| `tests/` | Unit tests with snapshot files of the generated configuration |

## Getting started

Not technical? Read [docs/START-HERE.md](docs/START-HERE.md). It lists what to buy and gives you a prompt to hand to Claude. For prices, and for why this needs an always-on server, see [docs/COSTS.md](docs/COSTS.md).

On a fresh Ubuntu 24.04 server:

```
git clone https://github.com/justlookingaround5/curlyline.git && cd curlyline
sudo ./install.sh                          # free automatic name, no domain needed
sudo ./install.sh --domain example.com    # or your own domain, already pointed at the server
```

The installer prints your first login and runs a health check. Run `sudo scripts/doctor.sh` at any time to repeat the check.

Working with an AI coding agent? Point it at [AGENTS.md](AGENTS.md).

1. [Build guide](docs/BUILD-GUIDE.md): what the installer does, step by step, and how to do it by hand.
2. [Box setup](docs/BOX-SETUP.md): prepare an adapter box and get its first call working.
3. [Handsets and home networks](docs/HANDSETS-AND-NETWORKS.md): which phones work, and which internet providers cause trouble.
4. [Backups, restore and updates](docs/BACKUP-RESTORE.md): `scripts/update.sh`, nightly backups and `scripts/restore.sh`.
5. [Running it on a computer at home](docs/HOME-SERVER.md): an experimental alternative to renting a server.
6. [When something is not working](docs/TROUBLESHOOTING.md): plain-language fixes, starting from what you see or hear.

To remove it again: `sudo /opt/curlyline/scripts/uninstall.sh --yes`. It saves a final backup first.

Run the tests with:

```
python3 -m unittest discover -s tests
```

After an intended change to the generated configuration, refresh the snapshots with `UPDATE_GOLDEN=1 python3 -m unittest discover -s tests` and review the diff before committing.

## Linking servers

Two families who each run their own CurlyLine can let chosen phones call each other, with no central service in between. The admins link the two servers once with an invite. After that, parents on each side connect phones from the app's Connect tab, and both sides must approve. See [docs/SERVER-LINKS.md](docs/SERVER-LINKS.md).

## Known rough edges

- The SIP trunk is configured by editing one database row; there is no screen for it.
- Alerts go to a push notification address (ntfy, Slack, Discord, Google Chat) or to email through any ordinary mail account. Set them up in the admin app under Settings, Alerts. Nothing is sent until you do.
- Scripts assume the install lives at `/opt/curlyline`.
- The box configuration template has been bench-tested on specific firmware versions noted in `clprovision.py`. Grandstream setting numbers differ between hardware generations; verify on a spare box before trusting a change.
- Grandstream firmware and configuration templates are not included. Get them from Grandstream.

## License

MIT. See [LICENSE](LICENSE).
