# Random Street View operations

The publisher schedules four photo posts per calendar day. A systemd timer starts it every minute. On the first run of the day, it picks a random minute in each of the four intervals and stores the times in SQLite.

| Slot | Posting time in Moscow |
| --- | --- |
| 1 | 12:00–12:44 |
| 2 | 13:15–13:59 |
| 3 | 18:00–19:14 |
| 4 | 19:45–20:59 |

Each pair of slots has a 30-minute break between its intervals. The publisher skips slots whose intervals have ended. Check the `random-street-view.service` journal for scheduled times.

## Photo sources

The publisher shuffles the configured areas and prioritizes areas outside the last two posts. It tries the available street-view sources in each area, then looks for standalone photos in Geograph where enabled and Wikimedia Commons. Each attempt checks up to two areas, then tries global KartaView coverage and the Library of Congress archive in random order. The archive is skipped when either of the last two posts came from it. A source that returns HTTP 429 is skipped for the rest of the attempt. [Area configuration](regions.json)

With FFmpeg and ffprobe available, each panorama source prefers full 360° images and evaluates three angles near the horizon. The publisher randomly chooses among the angles with scores close to the highest score and publishes a 1024 × 640 JPEG. The caption identifies the result as a panorama crop. Standard photos keep their original framing.

The publisher checks a small grayscale sample for contrast, sharp detail in the center, and a broad dark obstruction in the foreground such as a dashboard. The checks run locally in FFmpeg and Python. They apply to all sources, including standalone photos, and use only pixels and simple heuristics. The publisher skips frames that fail the checks and continues with the remaining candidates within the usual source limits. If FFmpeg is unavailable, standard photos can still be selected.

- **KartaView.** The publisher looks near the chosen area's center. The global fallback samples coarse sectors from the coverage map and checks up to four sectors and two points per sector. Eligible images are active public route photos that have undergone blur processing and carry a capture date and an author name. The publisher searches for spherical images first and falls back to flat photos at the same location. [Photo API](https://kartaview.org/doc/photos) · [Coverage map](https://kartaview.org/doc/maptiles-coverage) · [Terms of use](https://kartaview.org/terms)
- **Panoramax.** The public federation searches every configured area without a key. The publisher checks the configured instance first, then the federation. Each catalog is searched in a random quarter of the area and then in the full area as needed. Flat photos serve as a fallback. Every frame needs an author, capture date, JPEG, and a neighbor from the same sequence 3–150 meters away. The publisher accepts CC BY-SA 4.0 and credits IGN with the last update date for its Open Licence 2.0 frames. The caption links to the original image on its host instance. [Federated catalog](https://docs.panoramax.fr/federated-catalog/overview/) · [IGN terms](https://panoramax.ign.fr/terms-of-service)
- **Mapillary.** Set an application client token in `MAPILLARY_ACCESS_TOKEN` to enable the source. It searches a small bounding box within the chosen area and requires an author, capture date, and sequence ID. If it finds no usable panorama, it searches the same box for flat photos. The caption credits the author and links to the original in Mapillary. [Developer dashboard](https://www.mapillary.com/dashboard/developers) · [Image API](https://www.mapillary.com/developer/api-documentation/#image) · [Image license](https://help.mapillary.com/hc/en-us/articles/115001770409-CC-BY-SA-license-for-open-data)
- **Geograph Britain and Ireland.** Set `GEOGRAPH_API_KEY` in the protected environment to enable direct catalog search in areas marked `geograph`. The publisher looks for road or street photos near the chosen area, checks the coordinates and photographer credit, and downloads the photo through the official API. It links to the original photo and credits it under CC BY-SA 2.0. [Geograph API](https://www.geograph.org.uk/help/api) · [Request an API key](https://www.geograph.org.uk/get-api-key.php)
- **Wikimedia Commons.** The fallback uses GeoSearch and file metadata. It requires primary coordinates within the area, a JPEG, an author, and a recognized CC BY, CC BY-SA, or CC0 license URL for the file. It looks for a street or road in the file title or a street-view category and excludes subjects such as maps, aerial photos, and portraits. It checks the Photo Sphere metadata to verify full equirectangular coverage. Standalone photos, including licensed Geograph imports, serve as a fallback. [GeoSearch](https://www.mediawiki.org/wiki/API:Geosearch) · [File metadata](https://www.mediawiki.org/wiki/API:Imageinfo) · [Photo Sphere metadata](https://developers.google.com/streetview/spherical-metadata)
- **Amsterdam Open Panorama.** The Amsterdam area uses the city's API to retrieve the spherical image. The city's fixed thumbnail serves as a fallback if local rendering is unavailable. The caption credits the City of Amsterdam and links to the original 360° image. [Dataset and license](https://data.overheid.nl/dataset/a6504a84-170a-4b89-910d-7df7f0e60d5a) · [Panorama API](https://api.data.amsterdam.nl/panorama/)
- **Library of Congress.** The archive fallback uses a bundled selection of John Margolies photographs from the Library's published Free to Use and Reuse data package. It downloads the JPEG from the Library's image service without a key. The caption includes the cataloged locality, photographer, and rights notice. Exact capture coordinates are unavailable for this selection. [Data package](https://data.labs.loc.gov/free-to-use/) · [Collection rights](https://www.loc.gov/rr/print/res/723_marg.html)

Image and sequence deduplication uses the same SQLite history. Geograph photos share an ID with their Commons imports. The publisher checks earlier Commons records for matching Geograph IDs before using a direct Geograph result.

Mapilio confirms access and terms for individual data requests. Its team says it currently offers individual downloads through the viewer and is accepting requests for a public imagery API. [Mapilio data access](https://mapilio.com/pricing) · [Mapilio's API update](https://community.openstreetmap.org/t/mapilios-new-map-and-photo-viewer-are-in-beta-feedback-wanted/150374)

## Captions

The first line shows the place and the capture year when available. The place links to the capture coordinates when known. The second line credits the author, links to the original route, photo, or panorama, and links to the license or rights notice. It also credits OpenStreetMap when Photon supplies the place name. Photon requests English place names when available. [Photon API](https://github.com/komoot/photon/blob/master/docs/api-v1.md#reverse) · [OpenStreetMap attribution](https://www.openstreetmap.org/copyright)

The publisher makes at most one new Photon request per slot and caches the result in SQLite. If the lookup fails or returns no result, the caption uses the configured area name or the image coordinates from the global search. The default is Photon's public server for occasional requests. Set `STREET_VIEW_PHOTON_URL` to another compatible `/reverse` endpoint, or leave its value empty to disable geocoding. [Photon demo server usage](https://github.com/komoot/photon#demo-server)

**Nearby on Google Street View** opens a Google Maps panorama near the capture coordinates when one is available. The link needs no key. With `GOOGLE_STREET_VIEW_API_KEY` set, the publisher includes the button only when Street View Metadata confirms a panorama. [Maps URLs](https://developers.google.com/maps/documentation/urls/get-started#displaying-a-street-view-panorama) · [Street View Metadata](https://developers.google.com/maps/documentation/streetview/metadata)

**Panorama map on Yandex** opens the panorama coverage layer in the configured areas in Armenia, Kazakhstan, Russia, Türkiye, and Uzbekistan. [Yandex Maps panoramas](https://yandex.com/support/maps/en/concept/panoramas)

## Setup and local checks

To preview a post locally, use Python 3.12 and network access to the selected source. The preview writes a JPG to a new path and prints the caption and any buttons as JSON. It runs without contacting Telegram.

Install FFmpeg with the `v360` filter and ffprobe on hosts that render panoramas. On Ubuntu both tools are in the `ffmpeg` package.

```sh
sudo apt-get install --no-install-recommends ffmpeg
```

```sh
python3 -B poster.py preview --source panoramax --region lyon --output /tmp/lyon-preview.jpg
python3 -B poster.py preview --source panoramax --region dakar --output /tmp/dakar-preview.jpg
python3 -B poster.py preview --source library-of-congress --output /tmp/archive-preview.jpg
python3 -B poster.py preview --source commons --region stutton --output /tmp/commons-preview.jpg
python3 -B poster.py preview --source geograph --region stutton --output /tmp/geograph-preview.jpg
python3 -B poster.py preview --source amsterdam --region amsterdam --output /tmp/amsterdam-preview.jpg
python3 -B poster.py preview --source kartaview --output /tmp/street-world-preview.jpg
python3.12 ci/check.py
```

On the server, place `poster.py`, `street_sources.py`, `kartaview.py`, and `regions.json` in `/opt/random-street-view`. Give a dedicated bot permission to post in the new channel. Create `/etc/random-street-view.env` from the environment example and restrict access to the server administrator. For the check, supply the token and the public `@username` or numeric channel ID through the protected environment. Run `python3 -B poster.py check-telegram` to verify the chat type and posting permission. Save the verified numeric ID in the service configuration. [Environment example](deploy/random-street-view.env.example) · [Telegram Bot API](https://core.telegram.org/bots/api#getchatmember)

After verifying the target channel, install the publisher service and timer in `/etc/systemd/system`. Enable the timer when the channel is ready to receive posts. The first run may pick the current minute if a posting interval is open. [Service unit](deploy/random-street-view.service) · [Timer unit](deploy/random-street-view.timer)

```sh
sudo systemctl daemon-reload
sudo systemctl enable --now random-street-view.timer
systemctl list-timers random-street-view.timer
sudo journalctl -u random-street-view.service -n 40 --no-pager
```

### One-time launch post

After deploying a verified release, create the launch flag and start the regular publisher service.

```sh
sudo install -o root -g root -m 0644 /dev/null /run/random-street-view.launch
sudo systemctl start random-street-view.service
sudo journalctl -u random-street-view.service -n 20 --no-pager
```

The launch post can run outside the regular schedule. During an open interval, it takes the place of that interval's pending post. The publisher records one launch slot per channel in SQLite and stores the delivery result. Look for `Published … (slot 0) as Telegram message …` to confirm delivery, then remove the flag with `sudo rm -f /run/random-street-view.launch`. On transient errors, the regular timer retries until midnight. If delivery is uncertain, check the channel.

## Development and deployment

Start from an up-to-date `origin/main`, create a branch, run `python3.12 ci/check.py`, and open a pull request. The check compiles the Python files, validates the region list with the production loader, and runs unittest without network access or tokens. Review changes in the GitHub pull request. Merge after **Python 3.12** passes and all review threads are resolved. Coverage is available in the CI summary and the `coverage-python-3.12` artifact.

After a merge, GitHub Actions checks the new `main` commit and publishes its SHA to `ci-verified`. A separate server timer checks both branches every minute and installs a release only when they point to the same commit. The next invocation of the publisher uses the new release. The environment file, SQLite database, and scheduled slots are shared across releases. GitHub Actions runs without access to the server or Telegram token.

To enable automatic deployment, install the updater from a verified checkout on a server with the publisher timer already set up. [Publisher setup](#setup-and-local-checks)

```sh
sudo install -o root -g root -m 0644 deploy/update_release.py /usr/local/sbin/random-street-view-deploy.py
sudo install -o root -g root -m 0644 deploy/random-street-view-deploy.service deploy/random-street-view-deploy.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now random-street-view-deploy.timer
systemctl list-timers random-street-view-deploy.timer
sudo journalctl -u random-street-view-deploy.service -n 40 --no-pager
systemctl show -p WorkingDirectory random-street-view.service
```

Release files are stored in `/opt/random-street-view/releases/<SHA>/`. Automatic deployment updates the application files. Reinstall the updater and unit files manually when they change. To pause deployments, stop the deployment timer and service. To roll back to the original installation, remove `/etc/systemd/system/random-street-view.service.d/10-release.conf` and run `sudo systemctl daemon-reload`. To switch to another saved release, set its directory in `WorkingDirectory` and the absolute path to its `poster.py` in `ExecStart` in the same drop-in.

## Recovery

SQLite state lives under `/var/lib/random-street-view`. A file lock limits the publisher to one process at a time. When an image source fails or has no eligible photo, the publisher retries after ten minutes if the slot is still open. On a Telegram 429 response, the `retry_after` delay applies to the whole channel, including subsequent slots. A timeout, an unknown Telegram response, or an interrupted send marks the slot `uncertain`. Check the channel before sending manually. Other explicit Telegram 4xx responses mark the slot as failed. History from the previous daily schedule still contributes to image and route deduplication.

To stop automatic publishing, run `sudo systemctl disable --now random-street-view.timer`. Check whether the publisher is running with `systemctl status random-street-view.service`.
