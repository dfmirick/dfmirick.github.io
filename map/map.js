/*
map.js
*/

// Distances are in metres, speeds in metres per second, times in seconds and angles in degrees.
const TOP_SPEED = 50;
const SHARP_TURN_SPEED = 25;
const SHARP_TURN_ANGLE = 70;
const TURN_LOOK_BEHIND = 30;
const TURN_LOOK_AHEAD = 60;
const SPEED_EASE_TIME = 1.5;
const BEARING_EASE_TIME = 1.2;
const MAX_FRAME_TIME = 0.1;

const POINT_SPACING = 3;
const SMOOTH_POINTS = 12;
const HEADING_LOOK = 45;
const METRES_PER_DEGREE_LATITUDE = 110540;
const METRES_PER_DEGREE_LONGITUDE_AT_EQUATOR = 111320;

const MAX_PIXEL_RATIO = 3; // Past a ratio of 3, more canvas pixels cost memory without looking sharper.
const STANDARD_TILES_MAX_SCALE = 1.25; // Screens up to this scale get the 1x tiles, which look as sharp there as the 2x tiles at about a third of the size.
const PRELOAD_DISTANCE = 128; // The map moves at most about 7 CSS px a second, so tiles this many CSS px off screen start to load about 18 s before they come into view.
const MAX_CACHED_TILES = 160;
const STALE_AFTER_DRAWS = 600;
const TRIM_EVERY_DRAWS = 120;
const ZOOM_STEPS = [0.25, 1 / 3, 0.5, 2 / 3, 0.75, 0.8, 0.9, 1, 1.1, 1.25, 1.5, 1.75, 2, 2.5, 3, 4, 5]; // Chrome's zoom levels, of which 33% and 67% are exactly a third and two thirds.
const ZOOM_TOLERANCE = 0.015;
const REDUCED_MOTION_QUERY = window.matchMedia('(prefers-reduced-motion: reduce)');

const CREDITS_HTML = 'Data from <a href="https://www.openstreetmap.org/copyright" target="_blank" rel="noopener">&copy; OpenStreetMap contributors</a>, <a href="https://www.openmaptiles.org/" target="_blank" rel="noopener">&copy; OpenMapTiles</a> &middot; Tiles by <a href="https://openfreemap.org" target="_blank" rel="noopener">OpenFreeMap</a>';
const GITHUB_URL = 'https://github.com/dfmirick/dfmirick.github.io';
const INFO_SVG = '<svg aria-hidden="true" width="28" height="28" viewBox="0 0 28 28" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round"><circle cx="14" cy="14" r="6.25"/><path d="M14 13v4"/><circle cx="14" cy="10.6" r=".45" fill="currentColor"/></svg>';
const GITHUB_SVG = '<svg aria-hidden="true" width="14" height="14" viewBox="0 0 16 16" fill="currentColor"><path d="M8 0C3.58 0 0 3.58 0 8c0 3.54 2.29 6.53 5.47 7.59.4.07.55-.17.55-.38 0-.19-.01-.82-.01-1.49-2.01.37-2.53-.49-2.69-.94-.09-.23-.48-.94-.82-1.13-.28-.15-.68-.52-.01-.53.63-.01 1.08.58 1.23.82.72 1.21 1.87.87 2.33.66.07-.52.28-.87.51-1.07-1.78-.2-3.64-.89-3.64-3.95 0-.87.31-1.59.82-2.15-.08-.2-.36-1.02.08-2.12 0 0 .67-.21 2.2.82.64-.18 1.32-.27 2-.27.68 0 1.36.09 2 .27 1.53-1.04 2.2-.82 2.2-.82.44 1.1.16 1.92.08 2.12.51.56.82 1.27.82 2.15 0 3.07-1.87 3.75-3.65 3.95.29.25.54.73.54 1.48 0 1.07-.01 1.93-.01 2.2 0 .21.15.46.55.38A8.013 8.013 0 0016 8c0-4.42-3.58-8-8-8z"/></svg>';

// -----------------------------------------------------------------------------

class Route {
    #points;
    #start;
    #metresPerDegreeLongitude;

    constructor(lngLats) {
        this.#start = lngLats[0];
        const [startLng, startLat] = this.#start;
        this.#metresPerDegreeLongitude = Math.cos((startLat * Math.PI) / 180) * METRES_PER_DEGREE_LONGITUDE_AT_EQUATOR;
        const vertices = lngLats.map(([lng, lat]) => [(lng - startLng) * this.#metresPerDegreeLongitude, (lat - startLat) * METRES_PER_DEGREE_LATITUDE]);

        // Resampling at an even spacing makes the time that the car drives map to distance.
        let points = [];
        let carry = 0;
        for (let i = 0; i < vertices.length - 1; i++) {
            const [ax, ay] = vertices[i];
            const [bx, by] = vertices[i + 1];
            const legLength = Math.hypot(bx - ax, by - ay);
            let along = carry;
            while (along < legLength) {
                points.push([ax + ((bx - ax) * along) / legLength, ay + ((by - ay) * along) / legLength]);
                along += POINT_SPACING;
            }
            carry = along - legLength;
        }

        // Two passes of a moving average round the corners into arcs, and the average wraps around because the route is a loop.
        for (let pass = 0; pass < 2; pass++) {
            const previous = points;
            const n = previous.length;
            points = previous.map((_, i) => {
                let sumX = 0;
                let sumY = 0;
                for (let k = -SMOOTH_POINTS; k <= SMOOTH_POINTS; k++) {
                    const [x, y] = previous[(i + k + n) % n];
                    sumX += x;
                    sumY += y;
                }
                return [sumX / (2 * SMOOTH_POINTS + 1), sumY / (2 * SMOOTH_POINTS + 1)];
            });
        }
        this.#points = points;
    }

    get length() {
        return this.#points.length * POINT_SPACING;
    }

    getLngLat(distance) {
        const [startLng, startLat] = this.#start;
        const [x, y] = this.#getPoint(distance);
        return [startLng + x / this.#metresPerDegreeLongitude, startLat + y / METRES_PER_DEGREE_LATITUDE];
    }

    getHeading(distance) {
        const [ax, ay] = this.#getPoint(distance - HEADING_LOOK);
        const [bx, by] = this.#getPoint(distance + HEADING_LOOK);
        return (Math.atan2(bx - ax, by - ay) * 180) / Math.PI;
    }

    #getPoint(distance) {
        const n = this.#points.length;
        const index = (((distance / POINT_SPACING) % n) + n) % n;
        const i = Math.floor(index);
        const t = index - i;
        const [ax, ay] = this.#points[i];
        const [bx, by] = this.#points[(i + 1) % n];
        return [ax + (bx - ax) * t, ay + (by - ay) * t];
    }
}

class TileMap {
    static #fallbackScale = null;
    #manifest;
    #tilesUrl;
    #tileKeys;
    #tileCache = new Map();
    #container = document.createElement('div');
    #credits;
    #canvas = document.createElement('canvas');
    #context = this.#canvas.getContext('2d', { alpha: false });
    #scale = 1; // This many canvas pixels cover one CSS pixel of the tiles.
    #view = null; // The position and bearing of the last draw, which a resize draws again.
    #drawCount = 0;
    #isReady = false;
    #pageShown;

    constructor(manifest, tilesUrl, pageShown) {
        this.#manifest = manifest;
        this.#pageShown = pageShown;
        this.#tilesUrl = tilesUrl;
        this.#tileKeys = new Set(manifest.tiles);

        this.#container.className = 'map';
        this.#container.setAttribute('aria-hidden', 'true');
        this.#container.append(this.#canvas);
        document.body.prepend(this.#container);
        // The map is aria-hidden and lies behind the page, so the credits sit outside it, where clicks and screen readers can reach them.
        this.#credits = this.#makeCredits();
        document.body.append(this.#credits);

        window.addEventListener('resize', () => this.#resize());
        this.#resize();
    }

    draw(lngLat, bearing) {
        this.#view = [lngLat, bearing];
        this.#drawCount++;
        const context = this.#context;
        const { width, height } = this.#canvas;
        const { tileSize, bleed, paper } = this.#manifest;
        const [x, y] = this.#getPoint(lngLat);
        context.setTransform(1, 0, 0, 1, 0, 0);
        context.fillStyle = paper;
        context.fillRect(0, 0, width, height);
        context.setTransform(1, 0, 0, 1, width / 2, height / 2);
        context.rotate((-bearing * Math.PI) / 180);
        context.scale(this.#scale, this.#scale);
        context.translate(-x, -y);

        // A tile that lies within half the screen diagonal of the camera can
        // come on screen at any bearing. Until the map has faded in, it loads
        // only those tiles, so that they arrive first, and after that it also
        // preloads the tiles up to PRELOAD_DISTANCE beyond them.
        const screenReach = Math.hypot(width, height) / 2 / this.#scale;
        const reach = this.#isReady ? screenReach + PRELOAD_DISTANCE : screenReach;
        let isScreenReady = true;
        for (let row = Math.floor((y - reach) / tileSize); row <= Math.floor((y + reach) / tileSize); row++) {
            for (let col = Math.floor((x - reach) / tileSize); col <= Math.floor((x + reach) / tileSize); col++) {
                const key = `${col}_${row}`;
                // The distance runs from the camera to the nearest point of the tile.
                const distance = Math.hypot(Math.max(col * tileSize - x, 0, x - (col + 1) * tileSize), Math.max(row * tileSize - y, 0, y - (row + 1) * tileSize));
                if (distance > reach || !this.#tileKeys.has(key)) continue;
                const tile = this.#getTile(key);
                if (!tile.isReady) {
                    if (distance <= screenReach) isScreenReady = false;
                    continue;
                }
                // Each tile carries a few pixels of its neighbours that overlap
                // when drawn, so that no hairline seams show as the map turns.
                // The manifest calls these pixels the bleed.
                context.drawImage(tile.image, col * tileSize - bleed, row * tileSize - bleed, tileSize + 2 * bleed, tileSize + 2 * bleed);
            }
        }
        if (isScreenReady && !this.#isReady) {
            this.#isReady = true;
            this.#pageShown.then(() => {
                this.#container.classList.add('ready');
                this.#credits.classList.add('ready');
            });
        }
        if (this.#drawCount % TRIM_EVERY_DRAWS === 0) this.#trimTileCache();
    }

    // A page zoom changes the size of the canvas in CSS pixels but hardly
    // changes it in device pixels, so the method sizes the canvas from the
    // fractional CSS size and resets it only when its pixel size changes. The
    // scale then follows from the pixels that the canvas really has, so that
    // the map keeps its size on screen when the pixel ratio passes
    // MAX_PIXEL_RATIO or the rounding shifts the canvas by a pixel.
    #resize() {
        const { width: cssWidth, height: cssHeight } = this.#canvas.getBoundingClientRect();
        if (cssWidth === 0 || cssHeight === 0) return;
        const devicePixelRatio = window.devicePixelRatio || 1;
        const pixelRatio = Math.min(devicePixelRatio, MAX_PIXEL_RATIO);
        const width = Math.round(cssWidth * pixelRatio);
        const height = Math.round(cssHeight * pixelRatio);
        if (width !== this.#canvas.width || height !== this.#canvas.height) {
            this.#canvas.width = width;
            this.#canvas.height = height;
            // Resizing the canvas resets its context, so the smoothing has to be set again.
            this.#context.imageSmoothingQuality = 'high';
        }
        this.#scale = (TileMap.getScreenScale() * (width / cssWidth)) / devicePixelRatio;
        // Resizing clears the canvas, so the map is drawn again at once rather than at the next frame.
        if (this.#view) this.draw(...this.#view);
    }

    // Browser zoom changes devicePixelRatio, so a map that is drawn in CSS
    // pixels would shrink as the page zooms out. This method estimates how
    // many device pixels one CSS pixel covers at 100% zoom, so that the map
    // keeps its size on screen while the text zooms.
    //
    // Chrome and Safari give outerWidth in screen points and innerWidth in
    // zoomed CSS pixels, so their ratio is the page zoom. The method trusts
    // the ratio only when it matches one of ZOOM_STEPS, because a docked side
    // panel also changes the ratio and Firefox keeps it at 1. Otherwise it
    // keeps the devicePixelRatio from the last exact 100% zoom or from its
    // first call, so that a zoom that it cannot read leaves the map alone.
    static getScreenScale() {
        const pixelRatio = window.devicePixelRatio || 1;
        const zoom = ZOOM_STEPS.find((step) => Math.abs(window.outerWidth / window.innerWidth / step - 1) < ZOOM_TOLERANCE);
        if (zoom !== undefined && zoom !== 1) return pixelRatio / zoom;
        if (zoom === 1 || TileMap.#fallbackScale === null) TileMap.#fallbackScale = pixelRatio;
        return TileMap.#fallbackScale;
    }

    #getPoint([lng, lat]) {
        const { worldSize, origin } = this.#manifest;
        const sin = Math.sin((lat * Math.PI) / 180);
        return [((lng + 180) / 360) * worldSize - origin[0], (0.5 - Math.log((1 + sin) / (1 - sin)) / (4 * Math.PI)) * worldSize - origin[1]];
    }

    #getTile(key) {
        let tile = this.#tileCache.get(key);
        if (!tile) {
            tile = { image: new Image(), isReady: false, lastDraw: 0 };
            tile.image.decoding = 'async';
            tile.image.onload = () => (tile.isReady = true);
            tile.image.src = new URL(`${key}.webp`, this.#tilesUrl);
            this.#tileCache.set(key, tile);
        }
        tile.lastDraw = this.#drawCount;
        return tile;
    }

    #trimTileCache() {
        if (this.#tileCache.size < MAX_CACHED_TILES) return;
        for (const [key, tile] of this.#tileCache) if (this.#drawCount - tile.lastDraw > STALE_AFTER_DRAWS) this.#tileCache.delete(key);
    }

    #makeCredits() {
        const credits = document.createElement('div');
        credits.className = 'map-credits';
        credits.innerHTML = `
            <div class="map-credits-fold" id="map-credits-text"><div class="map-credits-scroll"><span>${CREDITS_HTML}</span></div></div>
            <button type="button" class="map-credits-info" aria-expanded="false" aria-controls="map-credits-text" title="Map credits" aria-label="Map credits">${INFO_SVG}</button>
            <a class="map-credits-github" href="${GITHUB_URL}" target="_blank" rel="noopener" title="Source on GitHub" aria-label="Source on GitHub">${GITHUB_SVG}</a>`;
        const button = credits.querySelector('.map-credits-info');
        const fold = credits.querySelector('.map-credits-fold');
        const scroll = credits.querySelector('.map-credits-scroll');
        fold.inert = true;
        // The page width leaves out a classic scrollbar, which 100vw would count, so style.css reads it from --page-w to fit the credits on the screen.
        const setPageWidth = () => credits.style.setProperty('--page-w', `${document.documentElement.clientWidth}px`);
        window.addEventListener('resize', setPageWidth);
        button.addEventListener('click', () => {
            const isOpen = button.getAttribute('aria-expanded') !== 'true';
            setPageWidth();
            // The text keeps its own width while clipped, and that width changes once the web fonts load, so each click measures it again.
            fold.style.setProperty('--open-w', `${scroll.firstElementChild.offsetWidth}px`);
            if (isOpen) scroll.scrollLeft = 0;
            button.setAttribute('aria-expanded', String(isOpen));
            credits.classList.toggle('open', isOpen);
            fold.inert = !isOpen;
        });
        this.#makeDraggable(scroll);
        return credits;
    }

    // Touch and trackpads scroll the credits on their own, but a mouse cannot drag a scroll box, so a mouse drag here moves the text by hand.
    #makeDraggable(scroll) {
        let startX = 0;
        let startLeft = 0;
        let hasMoved = false;
        const move = (event) => {
            const distance = event.clientX - startX;
            if (Math.abs(distance) > 3) hasMoved = true;
            scroll.scrollLeft = startLeft - distance;
        };
        const end = () => {
            window.removeEventListener('pointermove', move);
            window.removeEventListener('pointerup', end);
            window.removeEventListener('pointercancel', end);
            scroll.classList.remove('dragging');
        };
        scroll.addEventListener('pointerdown', (event) => {
            if (event.pointerType !== 'mouse' || event.button !== 0 || scroll.scrollWidth <= scroll.clientWidth) return;
            // Without this the press would start a text selection or a drag of the link under it.
            event.preventDefault();
            startX = event.clientX;
            startLeft = scroll.scrollLeft;
            hasMoved = false;
            scroll.classList.add('dragging');
            window.addEventListener('pointermove', move);
            window.addEventListener('pointerup', end);
            window.addEventListener('pointercancel', end);
        });
        // A drag that ends over a link should not also follow that link.
        scroll.addEventListener('click', (event) => {
            if (!hasMoved) return;
            event.preventDefault();
            hasMoved = false;
        }, true);
    }
}

// -----------------------------------------------------------------------------

// Resolves once index.html has removed the loading class and the content has finished fading in.
function waitForPageFade() {
    const root = document.documentElement;
    const content = document.querySelector('main');
    const shown = new Promise((resolve) => {
        if (!root.classList.contains('loading')) return resolve();
        const observer = new MutationObserver(() => {
            if (root.classList.contains('loading')) return;
            observer.disconnect();
            resolve();
        });
        observer.observe(root, { attributes: true, attributeFilter: ['class'] });
    });
    return shown.then(() => {
        // Reading the opacity makes the browser start the transition, so that getAnimations finds it.
        getComputedStyle(content).opacity;
        return Promise.allSettled(content.getAnimations().map((animation) => animation.finished));
    });
}

async function main() {
    // The map fades in only after the content has, so that the two fades run one after the other.
    const pageShown = waitForPageFade();

    const fetchJson = async (url) => {
        const response = await fetch(url);
        if (!response.ok) throw new Error(`Invalid url=${url}`);
        return response.json();
    };
    const getTurn = (fromBearing, toBearing) => ((((toBearing - fromBearing) % 360) + 540) % 360) - 180;

    // Skip the map in data-saving mode, since the map is only decoration.
    if (navigator.connection?.saveData) return;

    // Wait for the web fonts, so that the tiles never slow the text down.
    await document.fonts.ready;

    // Load the route and the map, from the tile set that suits the screen.
    const tileScale = TileMap.getScreenScale() > STANDARD_TILES_MAX_SCALE ? 2 : 1;
    const tilesUrl = new URL(`tiles/${tileScale}x/`, import.meta.url);
    const [lngLats, manifest] = await Promise.all([fetchJson(new URL('route.json', import.meta.url)), fetchJson(new URL('manifest.json', tilesUrl))]);
    const route = new Route(lngLats);
    const tileMap = new TileMap(manifest, tilesUrl, pageShown);

    // Drive the car around the route.
    let distance = Math.random() * route.length;
    let speed = TOP_SPEED;
    let bearing = route.getHeading(distance);
    let last = performance.now();
    const drive = (now) => {
        // The clamp keeps the car from jumping ahead when a background tab becomes visible again.
        const elapsed = Math.min(MAX_FRAME_TIME, (now - last) / 1000);
        last = now;
        if (!REDUCED_MOTION_QUERY.matches) {
            // The car slows in proportion to how much the road turns around it, down to SHARP_TURN_SPEED at SHARP_TURN_ANGLE.
            const turn = Math.abs(getTurn(route.getHeading(distance - TURN_LOOK_BEHIND), route.getHeading(distance + TURN_LOOK_AHEAD)));
            const targetSpeed = TOP_SPEED - (TOP_SPEED - SHARP_TURN_SPEED) * Math.min(1, turn / SHARP_TURN_ANGLE);
            speed += (targetSpeed - speed) * (1 - Math.exp(-elapsed / SPEED_EASE_TIME));
            distance = (distance + speed * elapsed) % route.length;
        }
        bearing += getTurn(bearing, route.getHeading(distance)) * (1 - Math.exp(-elapsed / BEARING_EASE_TIME));
        tileMap.draw(route.getLngLat(distance), bearing);
        requestAnimationFrame(drive);
    };
    requestAnimationFrame(drive);
}

main();
