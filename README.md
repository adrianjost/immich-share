# immich-share

Automatically share photos between two [Immich](https://immich.app) servers, by face or by album.

- **By face:** photos of the other person go into a share album on your server.
- **By hand:** anything else you put into that album is shared too.
- **Add-only:** deletions are never synced, in either direction.

Both people run the same small container. Example with Alice and Bob:

```
Alice's Immich                                  Bob's Immich
  face "Bob" ──> album "→ Bob" ── Bob's container pulls ──> album "From Alice"
  album "From Bob" <── Alice's container pulls ── album "→ Alice" <── face "Alice"
```

> [!NOTE]
> This is an unofficial project and new. It is tested against the Immich 4.0.1 and 3.4.3 API
> specs with mock servers, not yet widely on real ones. Keep `DRY_RUN=true` until the log looks right.

## Requirements

- Two Immich servers, 3.4.3 or 4.0.1 (other versions are untested)
- Docker with Compose on both
- Each server can reach the other one, e.g. over Tailscale or a public https URL

## Setup

Both people do this. The steps are written for Alice; Bob swaps the names.

### 1. Prepare Immich

1. In **People**, name Bob's face `Bob`.
2. Create an album called `→ Bob`.

### 2. Create a key for the other person

An API key can read everything its user can see, so don't hand out one from your main account:

1. Create an extra Immich user, e.g. `share-bob`.
2. Share the album `→ Bob` with that user as **viewer**.
3. Log in as `share-bob` and create an API key with these permissions:
   `asset.read`, `asset.download`, `album.read`
4. Send the key to Bob over a private channel. It is his `REMOTE_API_KEY`.

### 3. Create your own key

In your main account, create an API key with these permissions. It is your `LOCAL_API_KEY`.

`asset.read`, `asset.upload`, `person.read`, `album.read`, `album.create`, `albumAsset.create`

### 4. Start the container

```bash
mkdir -p immich-share/data && cd immich-share
curl -fsSL -o compose.yml https://raw.githubusercontent.com/adrianjost/immich-share/main/compose.example.yml
curl -fsSL -o data/config.env https://raw.githubusercontent.com/adrianjost/immich-share/main/config.example.env
```

Fill in `data/config.env`, then:

```bash
docker compose up -d
docker compose logs -f
```

The log lists what would be shared and copied. If it looks right, set `DRY_RUN=false`.

## Configuration

Settings live in `data/config.env`. The container notices changes within seconds (or right
after the current run) and applies them without a restart.

| Setting | Meaning | Default |
| --- | --- | --- |
| `DRY_RUN` | Only log, change nothing | `true` |
| `LOCAL_URL`, `LOCAL_API_KEY` | Your Immich | required |
| `REMOTE_URL`, `REMOTE_API_KEY` | The other Immich | required |
| `SHARE_PEOPLE` | Faces in your Immich to share, comma-separated | none |
| `SHARE_ALBUM` | Your album they are added to | none |
| `SINCE` | Ignore face matches taken before this date | no limit |
| `REMOTE_ALBUMS` | Albums to copy from the other Immich, comma-separated | see below |
| `REMOTE_PEOPLE` | Faces in the other Immich to copy directly, without the album. Needs a key from their main account with `person.read` too | none |
| `LOCAL_ALBUM` | Your album for the copies | none |
| `INTERVAL` | Seconds between runs; `0` runs once and exits | `900` |

Albums and people can be given by name or by ID. IDs keep working after a rename; you find them
in the address bar when you open the album or person in Immich (`/albums/<id>`, `/people/<id>`).
A missing `SHARE_ALBUM` or `LOCAL_ALBUM` is created if you gave a name. If two albums share a name,
the script stops and asks for the ID.

Set at least one of `REMOTE_ALBUMS` and `REMOTE_PEOPLE`. Settings can also be passed as
environment variables; the file wins.

## Updating

Every change on `main` is tested and published as `ghcr.io/adrianjost/immich-share:latest`
(amd64 and arm64). To update:

```bash
docker compose pull && docker compose up -d
```

## Good to know

- **Deleted photos stay deleted.** A photo you delete isn't pulled again. One you remove from
  the share album isn't put back.
- **Wrong face matches are shared too.** Removing one from the album only helps if the other
  side hasn't copied it yet.
- **Originals are copied**, with embedded EXIF data and live photos. Edits made inside Immich
  (dates, descriptions, crops) are not.
- **Locked, hidden and trashed photos are never shared.** Archived ones are.
- **Nothing bounces back.** Copies carry a hidden marker and are never returned to the sender.
- **Keep `data/state.db`.** It remembers what was handled; without it, deleted photos come back.

## Development

```bash
pip install -r requirements.txt
python -m unittest discover tests
```

To also validate all requests against an Immich API spec, `pip install jsonschema` and set
`IMMICH_SPEC` to a downloaded `immich-openapi-specs.json`.

## License

[MIT](LICENSE)
