# Backups, restore and updates

## What is backed up

Every night at 3:30 the server saves one file to `/opt/curlyline/backups/` and keeps the newest 14. Each file holds:

- the database: families, phones, users, connections, quiet hours, call permissions and every password
- the box settings, including the secret address the boxes use to collect their configuration
- this server's name and address, and copies of the generated phone system files, for reference

Make one by hand at any time:

```
sudo python3 /opt/curlyline/scripts/backup.py
```

A backup file contains every phone's password. Treat it like a password.

## Keep a copy somewhere else

A backup that lives only on the server is lost with the server. Copy the newest file to your own computer now and then, and always before an update:

```
scp root@<server>:/opt/curlyline/backups/$(ssh root@<server> 'ls -t /opt/curlyline/backups | grep curlyline-backup | head -1') .
```

Your cloud provider's own snapshot or backup feature is a good second layer and costs about a dollar a month.

## Restore

On the same server, or on a new one after running `install.sh`:

```
sudo /opt/curlyline/scripts/restore.sh /path/to/curlyline-backup-YYYYMMDD-HHMMSS.tar.gz
```

It checks the backup, keeps the current database as `data/curlyline.db.before-restore`, puts the backed-up database and box settings in place, rebuilds the phone system configuration and runs the health check.

### Restoring onto a different server

Each box was told one address to collect its settings from, and that address contains the server's name.

- **You use your own domain:** point the domain's DNS records at the new server before or after restoring. Boxes find the new server by themselves, but they check for new settings only once a day. To move a house over sooner, unplug its box for ten seconds and plug it back in.
- **You use the automatic name** (`<ip>.sslip.io`): the name changes with the server's address, so the boxes are pointing at a name that no longer leads anywhere. Someone has to re-enter the Config Server Path on every box. If your boxes are in other people's houses, this is the best reason to buy a domain.

`restore.sh` tells you which case you are in.

## Updates

```
sudo /opt/curlyline/scripts/update.sh --check     # is there a newer version?
sudo /opt/curlyline/scripts/update.sh             # install it
```

The update makes a backup, saves the current code, downloads the new version, runs its tests, installs it and runs the health check. Your database, name and settings are kept. If the health check fails, the previous code is put back automatically.

Phones are offline for about a minute during an update. Run it when nobody is likely to be on a call.

If you changed the code yourself, an update overwrites your changes. Fork the repository and set `CURLYLINE_REPO` to your fork instead.
