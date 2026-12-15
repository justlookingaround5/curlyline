# Linking two CurlyLine servers

Two families who each run their own CurlyLine server can let chosen phones call each other. There is no central directory: the two servers talk to each other directly.

## How it works

1. **The admins link the servers.** One admin creates an invite (admin app, Boxes tab, Linked servers) and sends it to the other, who pastes it in. The invite works once and expires after 24 hours. Each server calls the other back over HTTPS to confirm it really is at the name it claims, then they exchange a separate random password for each direction.
2. **A parent requests a connection.** They need the other family's pairing code. Their server asks the other server for that family's phones, and the parent picks one.
3. **A parent on the other server approves.** Only then does each server give the other phone a local 3-digit number (800 upwards). Kids dial that number like any other.
4. **Either side can revoke.** The number stops working on both servers.

## What a linked server can and cannot do

- It can ring only the phones that have an approved connection, and only when the call claims to come from the approved phone on its side.
- It can never reach your phone trunk, cell-forward numbers, or any other phone.
- Deleting a phone, or removing a family, ends that phone's connections with other servers. A new phone given the same number starts with none.
- A server can be linked once. A second link from the same name, or from a name that differs only in dots and dashes, is refused until you unlink the first.
- Snooze and quiet hours on the called phone apply to its calls.
- You are trusting the other server's admin about which of their phones is calling. A dishonest admin could place a call from a different one of their phones while claiming to be the approved one. They cannot reach a phone you did not approve.

## Requirements

- Both servers need a real certificate for their name (Let's Encrypt is fine). The link checks it.
- Port 5092/tcp open on both servers.
- `app.<domain>` must reach the CurlyLine app on both servers.

## In the parent app

Once the servers are linked, a card called "Families on another server" appears on the Connect tab. It shows your family code and server name to give to the other family, a box to enter their code, and the list of connections with Approve, Decline and Remove buttons. An approved connection shows the number to dial, and that number is included on the printable dial card.

Each server picks its own number for the other phone, so the two families will usually dial different numbers to reach each other.

## API

All of these need a signed-in parent. The card is in the parent app only: an admin who wants to connect phones signs in as a parent of that family. Parents can act only on their own family's phones.

| Call | What it does |
|---|---|
| `POST /api/peer-connections/lookup` `{"code":"CODE@their-domain"}` | List the other family's phones |
| `POST /api/peer-connections/request` `{"local_ext","peer_id","remote_ext","code"}` | Ask to connect one of your phones |
| `GET /api/peer-connections` | Your connections and requests, with the number to dial |
| `POST /api/peer-connections/approve` `{"local_ext","peer_id","remote_ext"}` | Approve a request made to you |
| `POST /api/peer-connections/revoke` `{"local_ext","peer_id","remote_ext"}` | Remove a connection or request |
