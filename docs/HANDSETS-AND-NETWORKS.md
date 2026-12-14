# Handsets and home networks

Notes from running this in several houses. Brand and model details date quickly; the principles hold up better.

## Before you promise a house a phone

Ask:

- Who is the internet provider, and is it wireless or satellite?
- Is there a free ethernet port and power outlet near the main router (not a guest network)?
- Does the house have its own mesh router on top of the ISP's box?
- What phone will they plug in?
- Who in the house can restart equipment if asked?

## Home networks

Most trouble comes from routers that try to "help" with SIP traffic (often called SIP ALG) and from providers that share one public address among many customers (CGNAT).

| Network type | What to expect |
|---|---|
| Cable or fiber with the customer's own router | Works on plain UDP. |
| ISP-supplied gateway with SIP ALG you cannot turn off | Use the alternate UDP port or TLS. |
| Cellular or fixed-wireless home internet | Hardest case. Use the alternate UDP port, expect occasional audio glitches. |
| Low-orbit satellite | Works. Brief dropouts are normal. |
| Geostationary satellite | Do not deploy. The delay makes conversation unusable. |
| Guest, landlord or community networks | Test on site before promising anything. Device isolation and outbound filtering often block the box entirely. |

The box configuration this project sends is already trimmed to two audio codecs and, on V2 hardware, fewer SIP headers. On one cellular connection the default oversized call setup message was silently dropped by the carrier, which broke outbound calls while everything else looked healthy. Smaller messages removed the problem.

## Handsets

The adapter's phone port can ring any modern tone-dial phone. Failures come from features, not electronics.

**Good choices**

- A basic corded phone with no power adapter. Keep one permanently as your test phone.
- A basic cordless phone with no answering machine and no call screening.
- Big-button or amplified phones for grandparents.
- Push-button reproductions of classic phones, for kids. Check that the model is push-button and not rotary.

**Avoid**

- Rotary or pulse-only phones. They cannot dial `*` or `#`.
- Phones with automatic call screening or call blocking. They intercept family calls.
- Answering-machine bases, unless you turn the machine off.
- Two-line phones, and any "phone" sold for another internet phone service.
- Antique phones with mechanical bell ringers. They need more ring power than the box provides.

**Cordless phone traps**

- On many models only the handset rings. A dead or out-of-range handset means a silent house while the line rings normally.
- Ringer volume can be set to off with only a small icon to show it.
- Scheduled silent modes and block lists suppress ringing without any sign on the server side.

## Five-minute test for every phone

1. Dial tone present.
2. Dial `***` and confirm the box's voice menu responds. This proves tone dialing works.
3. Place a call and check audio both ways.
4. Receive a call. A person hears at least three rings, and caller ID shows between the first and second ring.
5. Cordless: repeat from two rooms away and check the silent and block menus.
6. Hang up from the far end and confirm the line drops cleanly.

## Useful spares

- A second box, so you can test firmware and configuration changes away from houses that depend on the phone.
- A travel router, to imitate a difficult network on your bench.
- A smart plug for houses where nobody can restart the box. A power cycle makes the box fetch its configuration at boot, which is the most reliable remote recovery there is.
