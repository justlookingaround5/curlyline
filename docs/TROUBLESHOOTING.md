# When something is not working

For parents and for whoever runs the server. Start with what you see or hear, try the steps in order, and stop when it works.

In an emergency, use a cell phone. CurlyLine phones cannot call 911.

## First, look at the app

Open the parent app and find the phone on the home screen.

- **Online** means the box is connected. The problem is with permissions, the handset or the other house.
- **Waiting to connect** means the box has never connected. See "A new phone never comes online".
- **Not working** means the box was connected and has dropped off. See "No dial tone" below.

## What you see or hear

| What happens | Most likely reason | Try this |
|---|---|---|
| No dial tone | The box has no power, or the phone is in the wrong socket | Check the box's lights. The phone cord goes in the socket marked PHONE, not the one marked LINE or INTERNET. |
| Dial tone, but the app says "Not working" and calls fail | The box lost its connection to the server | Unplug the box's power for 10 seconds and plug it back in. Wait 3 minutes. |
| "The number you dialed is not in service" | The two phones are not connected to each other, or the number is wrong | In the app, open Connect. Both families must approve a connection before calls work. |
| It rings, they answer, and one side hears nothing | The home router is interfering with the call | Ask whoever runs the server to change that phone's connection setting (see `HANDSETS-AND-NETWORKS.md`). |
| Calls drop after a few seconds or a few minutes | The same router interference | The same fix. Fixed wireless and cellular home internet cause this most often. |
| The phone never rings, and the caller hears "quiet hours" or "do not disturb" | The phone is in quiet hours, or it is snoozed | In the app, check the Quiet Hrs tab and the Ringing buttons on the home screen. On the Quiet Hrs tab you can tick callers who should still ring during quiet hours. |
| The caller hears "that phone is not connected to yours yet" | The two phones have not been connected | Connect them in the app. |
| It worked yesterday and not today, in one house only | That house's internet address changed and the server blocked it by mistake | It normally clears by itself within 5 minutes. If not, ask whoever runs the server to check the block list. |
| Nobody in any house can call | The server is down | Whoever runs the server: run the health check below. |
| A cell phone number added in the app does not ring | Calls to outside numbers need a phone company account on the server | Ask whoever runs the server whether one is set up. |
| Buttons on the handset do nothing while dialing | The handset is set to pulse dialing | Find the Tone/Pulse switch on the handset and set it to Tone. |

## A new phone never comes online

On the box setup screen in the admin app, two lines show progress.

- **Stuck on "Waiting for the box to collect its settings"**: the box has not reached the server. On the box's own settings page, check that the Config Server Path was typed exactly, with no `https://` in front, and that **Config Upgrade Via** is set to HTTPS. Then reboot the box. A brand new box ignores changes for its first few minutes, so if you were quick, enter them again.
- **Settings collected, but stuck on "Waiting for the phone to come online"**: the box can reach the web but not the phone system. This is nearly always the home router. Ask whoever runs the server to switch the phone's connection setting to the alternative port, then reboot the box.
- **The box's settings page asks for a password you do not have**: after setup the box's password is changed for safety. The admin app shows it under the phone's box details.

## For whoever runs the server

```
sudo /opt/curlyline/scripts/doctor.sh          # every line should say ok
python3 /opt/curlyline/scripts/check-box.py 111   # one phone, by its number
sudo fail2ban-client status asterisk           # addresses currently blocked
sudo journalctl -u curlyline-admin -n 50       # recent app messages
```

`AGENTS.md` has a table of failed health checks and their causes. If you use Claude or another AI assistant, give it this repository and the output of the health check.

## Starting over

- Put things back the way they were last night: `scripts/restore.sh` with a backup. See `BACKUP-RESTORE.md`.
- Remove CurlyLine from the server: `sudo /opt/curlyline/scripts/uninstall.sh --yes`. It saves a final backup in `/root` first.
