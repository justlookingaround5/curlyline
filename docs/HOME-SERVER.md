# Running CurlyLine on a computer at home

You can run the server on a small always-on computer in your house instead of renting one. It saves about $5 a month. It is also harder to set up, and every other house then depends on your power and your internet. A rented cloud server is the easier choice; read this page before deciding.

This mode passes its automated install tests on a machine behind a network address translator. It has **not** been tested with a real home router and boxes in other houses. Treat it as experimental.

## Will it work at your house?

Check these before buying anything.

1. **You need a real public address.** Look at the "WAN" or "Internet" address on your router's status page, then search the web for "what is my IP". If the two differ, your provider shares one address among many customers (called CGNAT). Nothing outside can reach your house and this will not work. Cellular and fixed wireless home internet (T-Mobile, Verizon 5G Home, Starlink's standard plan) are almost always like this.
2. **You must be able to forward ports on your router.** That needs the router's admin password.
3. **Your upload speed matters.** A call uses about 0.1 Mbit/s each way, so nearly any wired connection is enough.

## What you need

- A small computer that stays on: a mini PC (Intel N100 class, around $150) or an old laptop. 2 GB of memory is plenty. A Raspberry Pi 4 or 5 should work but is not tested.
- **Ubuntu Server 24.04** installed on it, connected to the router by cable, not Wi-Fi.
- A name that follows your home address. Your home address changes now and then, so the boxes are pointed at a name instead. A free [DuckDNS](https://www.duckdns.org) name works: sign in, create a name such as `smithphones`, and copy the token shown on the page.
- A battery backup (UPS) for the computer and the router is worth having. When your power or internet is out, no house can call any other.

## Steps

1. **Give the computer a fixed address on your home network.** In your router, find the DHCP reservation or "static lease" setting and reserve the computer's current address for it. Write it down (for example `192.168.1.50`).
2. **Forward these ports** from the router to that address:

   | Port | Type | What for |
   |---|---|---|
   | 80, 443 | TCP | The parent app, the admin app and security certificates |
   | 5060 | UDP | Phone boxes |
   | 35777 | UDP | Phone boxes on awkward networks |
   | 5091 | TCP | Phone boxes using encryption |
   | 5092 | TCP | Links to other CurlyLine servers (only if you use them) |
   | 10000 to 20000 | UDP | The sound of the calls |

   Without the last row, calls connect and are silent.
3. **Install.** On the computer:

   ```
   git clone https://github.com/justlookingaround5/curlyline.git && cd curlyline
   sudo ./install.sh --home --domain smithphones.duckdns.org --duckdns-token <your token>
   ```

   The installer looks up your public address, works out your home network range, points the DuckDNS name at your house and fetches certificates. If the certificate step fails, the ports in step 2 are not forwarded yet; fix that and run the same command again.
4. **Check.** `sudo /opt/curlyline/scripts/doctor.sh`. A home server gets three extra lines: the public address is current, the name points at your house, and the phone system knows its public address.
5. **Test from outside.** On a cell phone with Wi-Fi turned off, open `https://app.<your name>`. If the sign-in page appears, the outside world can reach your server.

If you have your own domain instead of DuckDNS, leave out `--duckdns-token` and use your DNS provider's dynamic DNS feature, or your router's, to keep the name pointed at your house.

## Things that behave differently at home

- **When your address changes**, the server notices within 5 minutes, updates DuckDNS, and restarts the phone system as soon as no call is in progress. Boxes in other houses reconnect by themselves, usually within a few minutes. Calls in progress during the change drop.
- **The phone box in your own house** is on the same network as the server. It is told to connect to your public name, and some routers refuse to loop that traffic back inside (this is called NAT loopback or hairpinning). If your own box never comes online while other houses work, look for a "NAT loopback" setting in the router, or add a local DNS entry in the router that points your name at the computer's home address.
- **You are opening your home network to the internet.** The installer turns on a firewall and blocks repeated login failures, the same as on a cloud server. Keep the computer updated (`sudo apt update && sudo apt upgrade`, and `scripts/update.sh`), and do not use it for anything else.
- **Moving later is easy.** Take a backup, install on a cloud server with the same name, restore, and point the name at the new server. See `BACKUP-RESTORE.md`.
