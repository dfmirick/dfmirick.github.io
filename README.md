# dfmirick.github.io

The source of my personal website, served by GitHub Pages at [dfmirick.com](https://dfmirick.com). Behind the page, a map of Cambridge and Boston progresses along a fixed route. The style of the map is based on the Ink Trace template from [Cartology](https://github.com/dfmirick/cartology).

## Setup

The map tiles are not kept in git, and so must be rendered once before serving the site. The renderer needs Python 3.13 and Cairo.

```bash
python3 -m venv map/render/.venv
source map/render/.venv/bin/activate
pip install -r map/render/requirements.txt
python map/render/tiles.py
```

The site can then be served from the repository root.

```bash
python3 -m http.server 8123
```

## Structure

`index.html` and `style.css` make up the page. `map/map.js` progresses the map along the route in `map/route.json` and draws the tiles under `map/tiles/`. The script `map/render/tiles.py` renders those tiles from OpenFreeMap vector data in the style that `map/render/preset.json` sets out, which was exported from Cartology.

## Deployment

Each push to `main` runs `.github/workflows/deploy.yml`, which renders the tiles and publishes the site to GitHub Pages. The workflow reuses the tiles from earlier runs until the route, the preset or the renderer changes. Run the workflow by hand with the re-render option to pick up fresh OpenStreetMap data.

## Attribution

Map data comes from [OpenStreetMap](https://www.openstreetmap.org/copyright) contributors and [OpenMapTiles](https://www.openmaptiles.org), and is served by [OpenFreeMap](https://openfreemap.org).

The page is set in [Inter](https://rsms.me/inter/).

Parts of this project were built with the help of [Claude Code](https://code.claude.com).
