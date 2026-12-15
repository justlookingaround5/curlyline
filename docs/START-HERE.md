# Start here

This page is for a person who wants their own CurlyLine and plans to have Claude (or another AI coding assistant) do the technical work. You do the parts that need a credit card or a screwdriver.

Nobody supports this project. Read the notices at the top of the README before you spend money.

## What you are building

A private phone network for a few houses. Each house gets a small box and an ordinary home phone. Kids pick up the phone and dial a 3-digit number to reach the other houses. Parents use a web app to decide who can call whom and when.

## What you need to do yourself

1. **Buy the hardware.** One Grandstream HT801 and one home phone per house. See `COSTS.md`.
2. **Rent a server.** Create an account at a cloud provider and create the smallest Ubuntu 24.04 server they sell. Add your computer's SSH key when asked, so Claude can log in from your computer. Write down the server's IP address.
3. **Plug things in.** Later, Claude will give you a short address to type into each box's settings page.

That is all. You do not need a domain name or a phone company account to start.

Would you rather use a small computer in your own house than rent a server? That is possible but harder. Read `HOME-SERVER.md` first.

## What to tell Claude

Open Claude Code on your computer in an empty folder and paste this, with your server's address filled in:

```
I want to set up my own CurlyLine family phone system.
The code is at https://github.com/justlookingaround5/curlyline
My server is a fresh Ubuntu 24.04 machine at <IP ADDRESS> and you can reach it with: ssh root@<IP ADDRESS>

Please clone the repo, read AGENTS.md and follow it. Install CurlyLine on the server, run the health check, and give me the address of the admin app and my first login. I do not have a domain name, so use the automatic one. Then walk me through adding my first phone, one step at a time, and wait for me after each step.
```

Claude will install everything, which takes about ten minutes, and then guide you through the first phone.

## What happens next

- The admin app shows a short checklist: add a family, add a phone, plug in the box, make a test call.
- Set up every box at your own house first and make a test call before it goes to another house.
- To add another house later, ask Claude to add a family and a phone, or do it yourself in the admin app.

## Keeping it running

- **Updates:** `sudo /opt/curlyline/scripts/update.sh` on the server, or ask Claude to run it.
- **Backups:** made on the server every night. Copy them somewhere else now and then. See `BACKUP-RESTORE.md`.
- **Health check:** `sudo /opt/curlyline/scripts/doctor.sh`.
- **Alerts:** in the admin app, Settings, Alerts. Until you set one up, nobody is told when a phone goes offline.
- **Something is not working:** see `TROUBLESHOOTING.md`.
- **Changed your mind:** `sudo /opt/curlyline/scripts/uninstall.sh --yes` removes it and saves a final backup first.

## If you want to connect with another family's CurlyLine

Two separately run servers can be linked so chosen phones can call each other. See `SERVER-LINKS.md`.
