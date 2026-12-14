# What has been tested

Last full run: December 2026.

## Automated tests

`python3 -m unittest discover -s tests` runs 31 tests with no Asterisk and no network. They cover:

- The generated Asterisk configuration, compared against snapshot files.
- Permission rules in the dial plan: who may call whom, quiet hours, and that post-permission entry points cannot be dialed directly by a phone.
- The approved-number list for inbound calls and number normalization.
- Box configuration output for each transport setting.
- Safe apply: an empty or sharply smaller configuration is refused or rolled back.
- Sign-in rate limiting, password rules, sign-out of other devices on password change, and that a family cannot request connections to families it has not paired with.

## Clean install test

`install.sh` was run on two new 1 GB Ubuntu 24.04 servers with nothing else on them, the second straight from a `git clone` of this repo, and run again on each to confirm a repeat run is harmless. Verified afterwards:

| Check | Result |
|---|---|
| All 15 `scripts/doctor.sh` checks, before and after the first phone is added | Pass |
| Unit tests on the installed copy | All pass |
| Let's Encrypt certificates for all four hostnames, HTTP redirects to HTTPS | Pass |
| The phone TLS port (5091) serves the real certificate | Pass |
| Admin sign-in over HTTPS, create a family, add two phones, connect them | Pass |
| Two software phones register as extensions with their SIP passwords | Pass |
| Call between two connected extensions is answered | Pass |
| Same call after the connection is revoked | Blocked |
| Call to an extension that does not exist | Plays the not-in-service message |
| Call to 911 | Plays the no-emergency-calls message |
| Box onboarding script, then configuration download with the secret token | Pass |
| Configuration download with a wrong token | Refused (404) |
| Backup, monitor, resync, certificate check, password reset scripts | Run without error |

Bugs that test found and fixed: a Python package conflict on stock Ubuntu, the old SIP driver holding port 5060, the first admin account lacking admin rights, a repeat install deleting the saved first-login file, and a new server keeping Asterisk's sample configuration until the first phone was added.

## Server links (in progress)

Tested between two real servers: creating an invite and joining from the other side, in both directions; a wrong, reused or expired invite is refused; a server claiming another server's name is refused; both phone systems report the encrypted link up; unlinking from either side removes it from both. Calls across a link are not implemented yet. The link is encrypted, but the servers do not yet verify each other's certificate.

## Not tested on a clean install

- **A physical Grandstream box against a new server.** Registration and calls were proven with software phones. The box configuration template itself is the one in daily use on the original system.
- **The SIP trunk** (calls to and from regular phone numbers). In daily use on the original system only.
- **Alert email.** It needs your own Google OAuth credentials.
- **fail2ban actually banning an attacker.** The jail loads and watches the right log.
- **Certificate renewal.** The renewal hook was run once by hand, not by a real renewal.
- **Anything other than Ubuntu 24.04 with Asterisk 20.**

## In daily use

The original system has run since mid-2026 with several houses, both hardware generations of the HT80x, cable, fiber and cellular home internet, and a Telnyx trunk.
