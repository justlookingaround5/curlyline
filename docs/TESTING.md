# What has been tested

Last full run: December 2026.

## Automated tests

`python3 -m unittest discover -s tests` runs the unit tests with no Asterisk and no network. They cover:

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

## Automated install test

Every change to the repository is tested on GitHub on fresh Ubuntu 24.04 machines (`tests/integration.sh`), once as a cloud server with no domain and once as a home server behind a network address translator:

- the installer runs to the end and every health check passes
- a phone is added the way the admin app does it, the phone system loads it, and its box settings can be fetched with the secret address
- a backup is made, the phone is deleted, the backup is restored and the phone is back
- an update from the repository installs and passes the health check
- a deliberately broken update is refused and the previous code is put back
- the program files belong to root and the app's own account cannot change them; an update keeps it that way and patches an older web server config
- the uninstall command removes the app and saves a final backup, and a fresh install restored from that backup has the phone again

These machines have no public name, so certificates are skipped there. Certificates with the automatic name were tested by hand on real servers.

Not tested for the home server mode: a real home router with forwarded ports, boxes in other houses reaching it, a real change of home address, and DuckDNS updates.

## Server links

Tested between two real servers with software phones (32 unit tests cover the generated configuration):

- Linking: invite created on one server and joined from the other, in both directions. A wrong, reused or expired invite is refused. A server claiming another server's name is refused. Unlinking from either side removes the link on both.
- The link is TLS on its own port (5092) with certificate checking on. Pointing a link at a name that does not match the other server's certificate was refused.
- Connection request: a parent on server A looks up a family on server B by pairing code, requests a connection, and a parent on B approves. A wrong pairing code, a request without a code, and an approval attempted from the requesting side were all refused.
- Calls: before approval the number does not exist. After approval the call was answered across the link, in both directions, and the called phone saw a local number it can dial back. A second phone on the calling server that was not approved was refused.
- A dishonest server: calls sent across the link with a caller ID that was not approved, and to an outside phone number, were hung up by the receiving server before any phone rang.
- Snooze and quiet hours on the called phone block calls from the other server too.
- Parent app, in a browser on both servers: one parent looked up the other family by code and asked to connect; the other parent approved; the call then went through. A parent was refused when acting on another family's phone.
- Revoking from one side removed the connection and the number on both servers.

Not tested: more than two servers, servers behind home routers, audio quality over long distances, and real Grandstream boxes calling across a link (all link calls used software phones).

## Not tested on a clean install

- **A physical Grandstream box against a new server.** Registration and calls were proven with software phones. The box configuration template itself is the one in daily use on the original system.
- **The SIP trunk** (calls to and from regular phone numbers). In daily use on the original system only.
- **Alert delivery.** Saving, validation and a failing route are tested. A real push notification or email has not been sent by the author; use the Send a test button.
- **fail2ban actually banning an attacker.** The jail loads and watches the right log.
- **Certificate renewal.** The renewal hook was run once by hand, not by a real renewal.
- **Anything other than Ubuntu 24.04 with Asterisk 20.**

## In daily use

The original system has run since mid-2026 with several houses, both hardware generations of the HT80x, cable, fiber and cellular home internet, and a Telnyx trunk.

## Independent review (December 2026)

Three reviewers that had not seen the code before read it in full: two for security, one for bugs. They confirmed these and each now has a test:

- a linked server could add its own settings to the phone system through its link password
- a second server with a look-alike name could replace an existing link and keep its approvals
- a deleted phone kept its approvals with other servers, and a reused number inherited them
- the stored form of a login session worked as a login, so a leaked backup gave access
- removing most of the phones at once was undone by the safety rollback, permanently
- scheduled jobs ran as root from files the web app's account could rewrite
- box settings were also served on the app's web name, without the request limit

Reported and not changed, so you know the limits:

- **One shared secret for box settings.** Every box collects its settings from an address containing the same secret. Someone who knows it and can guess another box's serial number can read that phone's password. Per-box secrets are the fix and are not built.
- **A linked server is identified partly by its DNS name.** A hostile linked server could point its name at another address to disrupt that address's registration. Link only with people you trust.
- **Welcome links are used by opening them.** A messaging app that previews links can use one up before the parent does. Send them in a way that does not preview, or reset the password instead.
- **The box-log port (514) is open to the internet.** The log is now size-capped; the port is still open.
- **A failed update restores the program files only**, not the web server or service settings the new version changed.
- **Updates trust the tip of the main branch** of the repository you install from.
