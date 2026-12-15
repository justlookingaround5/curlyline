# What it costs and what to buy

Prices change. Treat these as rough figures and check the current price before you buy.

## The short version

| Item | Roughly | How often |
|---|---|---|
| A small cloud server | $4 to $6 | per month |
| or a mini computer at home instead of the cloud server | around $150 | once |
| One Grandstream HT801 box per house | $35 to $50 | once |
| An ordinary corded or cordless home phone per house | $15 to $40, or one you already own | once |
| A domain name (optional) | $10 to $15 | per year |
| An outside phone number (optional) | $1 to $2, plus about a cent a minute | per month |

Two houses with one phone each, calling only each other: about $100 once, then about $5 a month.

## Why it needs a server, and why "serverless" will not work

There are two common ways to run software on the internet.

- A **server** is a computer you rent that stays switched on all day, every day, at a fixed address. You pay the same small amount each month whether or not anything is happening.
- **Serverless** means you upload code and the provider runs it only for the instant a request arrives, then shuts it down. You pay per request. Vercel, Netlify, Cloudflare Workers and AWS Lambda work this way. It is cheap and simple for websites.

CurlyLine needs a server. A phone box stays connected to the phone system around the clock so that it can ring at any moment, and a call is a live stream of audio that can last an hour. Serverless platforms shut code down after seconds, accept only web requests, and cannot hold a phone connection or carry audio. There is no serverless version of this project and no practical way to make one.

The good news is that the server can be the smallest one any provider sells. One virtual CPU and 1 GB of memory handles a dozen houses easily.

## The server

- Ubuntu 24.04, 1 virtual CPU, 1 GB memory, a public IPv4 address.
- Any provider works: DigitalOcean, Hetzner, Linode, Vultr and others. This project was built and tested on DigitalOcean.
- Pick a region near the families who will use it. Distance adds delay to the audio.
- **Or a small computer in your own house.** A mini PC in the basement costs around $150 once instead of about $5 a month. It only works if your internet provider gives your house a real public address, you have to open ports on your router, and every other house depends on your power and internet. This mode is experimental. See `HOME-SERVER.md`.

## The box

- **Grandstream HT801**: one phone port. This is the one to buy for a house.
- **Grandstream HT802**: two phone ports, for two separate extensions in one house.
- Newer "V2" hardware works and needs one extra setting. See `BOX-SETUP.md`.
- Buy new or used. A used box must be factory reset first.
- Other brands of analog telephone adapter are not supported. The automatic configuration is written for Grandstream.

## The phone

Any analog home phone with a standard phone plug. See `HANDSETS-AND-NETWORKS.md` for which kinds behave well. Avoid phones that need their own internet or app.

## A domain name (optional)

Without one, the installer gives the server a free automatic name based on its address. That works, with real security certificates. The names are long and ugly, and they depend on a free outside service (sslip.io) staying up. Buy a domain when you want a name people can remember or you plan to keep the system for years.

## An outside phone number (optional)

Phones on CurlyLine call each other for free. You only need a phone company account if you want a CurlyLine phone to ring someone's cell phone, or a cell phone to call in. This project uses Telnyx. Setting it up is not automated yet.

CurlyLine phones cannot call 911, with or without an outside number.
