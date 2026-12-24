# Smart Photo Frame

A self-hosted Linux tabletop frame for family photos, calendars and weather.

[Put an app change on the frame](os/README.md#which-build-to-use) (app-only build, no OS update)

[Build the frame OS image](os/README.md)

[Publish and install signed frame updates](os/releases.md)

## Place names

The frame finds the city of an iCloud photo offline, so photo locations never leave it. City data: [GeoNames](https://www.geonames.org/), [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/), filtered and reformatted.

To make the data file again:

```sh
dir=$(mktemp -d)
for file in cities500.zip admin1CodesASCII.txt countryInfo.txt; do
  curl -fsS -o "$dir/$file" "https://download.geonames.org/export/dump/$file"
done
python3 -I app/tools/build_cities.py "$dir"
```
