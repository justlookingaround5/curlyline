# Box setup: Grandstream HT801 / HT802

The box turns an ordinary analog phone into an extension on your server. You tell it once where the server is. After that it pulls its own configuration, so every later change happens on the server.

Set up and test every box at your own house before it goes anywhere.

## 1. Create the phone on the server

1. In the admin app, add the phone (name, family, extension).
2. Find the box's MAC address on its label.
3. In the admin app's Boxes tab, choose Onboard and enter the MAC. Or on the server:

   ```
   python3 scripts/onboard-box.py <ext> <mac>
   ```

Either one generates a random SIP password and a random box admin password, reloads the phone system, and shows the **Config Server Path** to enter on the box. That path contains the secret token. Treat it like a password.

If the box is the newer V2 hardware (HT801 V2 / HT802 V2), add its MAC, lowercase with no separators, to the `v2_macs` list in `data/provision-config.json`. V2 boxes get two extra settings: a nightly reboot and a trimmed set of SIP headers.

## 2. Point the box at the server

1. Plug the box into power and your network, plug a phone into it, and wait for a dial tone. A new box is busy for a few minutes after first boot and rejects changes during that time.
2. Find its address: dial `***` then `02` on the phone and it reads the IP aloud, or look in your router's device list.
3. Open `http://<box-ip>` in a browser and log in as `admin` with the password printed on the box label.
4. **Change the admin password when asked.** V2 boxes silently undo your settings on reboot until the factory password is changed. V2 requires upper case, lower case and a digit.
5. Under Maintenance, in the upgrade and provisioning settings, set:
   - **Firmware Upgrade Via:** HTTPS
   - **Config Upgrade Via:** HTTPS. This is a separate setting and easy to miss. If only the firmware one is set, the box never fetches its configuration.
   - **Config Server Path:** the path from step 1, with no `https://` and no trailing slash
   - **Send HTTP/HTTPS Basic Auth:** No
   - **Automatic Upgrade:** check at a period of time, every 60 minutes. The factory default is off, which means the box never checks again on its own.
6. Save, apply, and reboot the box.

## 3. Verify

```
python3 scripts/check-box.py <ext>
```

It should report the box as registered. The admin app's Boxes tab shows when the box last pulled its configuration.

Then prove that remote changes reach the box before it leaves your house:

1. Change something harmless on the server, such as the phone's name.
2. Trigger a pull from the admin app, or wait for the box's own timer.
3. Confirm the pull shows up in the Boxes tab.

A box that has not been seen pulling a change on its own is a box you may have to drive to.

## 4. Choose how the box talks to the server

Each phone has a transport setting in the admin app.

| Setting | Use it when |
|---|---|
| UDP, port 5060 | The house has an ordinary cable or fiber connection and a router you control. Simplest. |
| UDP, port 35777 | The house router or ISP interferes with standard SIP traffic. Fixed wireless and cellular home internet are the usual cases. |
| TLS, port 5091 | Same situations as above. Encrypted, so nothing in between can rewrite it, but the box holds a long-lived connection that can stall. |

If calls ring but have no audio, or the box drops offline every few hours, change the transport before you change anything else.

## 5. Handing it over

- Label the box "PHONE BOX, DO NOT UNPLUG" with your number on it.
- Leave a printed card listing the extensions the house can dial.
- Call the house after it is installed and have a person confirm they heard it ring. Cordless phones with a dead handset, a silenced ringer, or call screening turned on are the most common reason a working line seems dead.

## Firmware

Firmware and configuration templates are Grandstream's. Download them from Grandstream and read the release notes for every version you skip. Some releases change factory defaults, and some cannot be downgraded. Upgrade one spare box first and let it run for a week or two before touching boxes in other houses.
