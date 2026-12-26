# Random Street View

An automated publisher for the Telegram channel [@random_street_view](https://t.me/random_street_view). It posts up to four street and roadside photos a day. Each photo has a short English caption with the place, capture year when available, and photo credit.

## How posting works

1. A systemd timer runs the publisher every minute. On its first run each day, it picks two random times between 12:00 and 14:00 Moscow time and two between 18:00 and 21:00, then saves them in SQLite.
2. When a slot is due, the publisher picks an area and looks for an eligible image across its available street-view sources, including the Panoramax federation. Wikimedia Commons supplies standalone street photos when the area has no usable route frame. A small Library of Congress archive and KartaView's global coverage are fallbacks. The publication history prevents duplicate images and keeps each route out of rotation for seven days.
3. The publisher sends the photo through the Telegram Bot API and records the message ID. If Telegram does not confirm the result, check the channel before retrying.

Tap the source to open the original route, photo, or panorama. When capture coordinates are available, the place name opens the location on a map and the post can show buttons for nearby panoramas. [Operations guide](OPERATIONS.md)

## Local checks

Use Python 3.12. The preview downloads one openly licensed image and prints its caption and any buttons as JSON. A preview needs no Telegram token.

```sh
python3 -B poster.py preview --source kartaview --output /tmp/street-preview.jpg
python3 -B poster.py preview --source commons --region guatemala-city --output /tmp/commons-preview.jpg
python3.12 ci/check.py
```

Submit changes through a GitHub pull request with a passing Python 3.12 check. [Development and deployment](OPERATIONS.md#development-and-deployment)

## Channel launch assets

[Channel avatar](avatar.png) · [Image generation prompt](avatar-prompt.txt)

### Channel description

> Random street views from around the world. One photo, one place, and a few seconds to look around.

### Pinned introduction

> I've wanted a channel where you could spend a few seconds on an unfamiliar street. Here it is.
>
> Expect intersections, courtyards, markets, and roads you might never think to take. Each post has a single photo. The location and source are below it if you'd like to stay a little longer.

### Four photos for manual posting

Attach the JPG and copy the full caption below it, including the links.

#### Tokyo

[01-tokyo.jpg](photos/01-tokyo.jpg)

> 📍 Setagaya, Tokyo, Japan · 2024
>
> The sun has reached the balconies, while the pavement and the construction site are still in shade.
>
> Photo by Syced. [Source](https://commons.wikimedia.org/wiki/File:Street_views_in_Setagaya-ku.jpg) · [CC0 1.0](https://creativecommons.org/publicdomain/zero/1.0/) · [View on map](https://www.openstreetmap.org/?mlat=35.633042&mlon=139.661264#map=19/35.633042/139.661264)

#### Lisbon

[02-lisbon.jpg](photos/02-lisbon.jpg)

> 📍 Alfama, Lisbon, Portugal · 2007
>
> Roof tiles, a cluster of antennas, and a strip of sunlight around the corner.
>
> Photo by Harshil Shah. [Source](https://commons.wikimedia.org/wiki/File:Lisboa_-_Alfama_street_(1260001837).jpg) · [CC BY-SA 2.0](https://creativecommons.org/licenses/by-sa/2.0/) · [View on map](https://www.openstreetmap.org/?mlat=38.711232&mlon=-9.129467#map=19/38.711232/-9.129467)

#### Dakar

[03-dakar.jpg](photos/03-dakar.jpg)

> 📍 Dakar, Senegal
>
> A whole fleet of wooden figures sits on a rug against the wall, leaving the edge of the pavement clear for passers-by.
>
> Photo by Leon Petrosyan. [Source](https://commons.wikimedia.org/wiki/File:Senegal.jpg) · [CC BY-SA 3.0](https://creativecommons.org/licenses/by-sa/3.0/)

#### Valparaíso

[04-valparaiso.jpg](photos/04-valparaiso.jpg)

> 📍 Valparaíso, Chile · archival photo
>
> A person in a hat crosses the street. A line of streetlights follows the slope downhill in the distance.
>
> Photo by the Bureau of Public Roads, U.S. National Archives. [Source and public domain status in the United States](https://commons.wikimedia.org/wiki/File:Chile_-_34671_-_Street_scene_in_Valparaiso.jpg#Licensing)
