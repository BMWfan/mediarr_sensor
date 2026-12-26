"""Plex integration for Mediarr using TMDB images."""
import hashlib
import logging
import xml.etree.ElementTree as ET
import re
import aiohttp
import async_timeout
import voluptuous as vol
from tempfile import NamedTemporaryFile
from typing import Any
from pathlib import Path
from datetime import datetime
from urllib.parse import urlparse
from homeassistant.const import CONF_TOKEN, CONF_URL
import homeassistant.helpers.config_validation as cv
from ..plex_policy import trusted_origin
from ..plex_routes import plex_get
from ..artwork_policy import MAX_IMAGE, SIZES, resize
from ..common.const import CONF_MAX_ITEMS, DEFAULT_MAX_ITEMS
from ..common.tmdb_sensor import TMDBMediaSensor
from homeassistant.helpers.aiohttp_client import async_get_clientsession

_LOGGER = logging.getLogger(__name__)


def _image_filename(base_url, item_id, image_type, source):
    """Use the same raw thumb/art revision as library.plex_item."""
    server = hashlib.sha256(("scaled-v1:" + base_url).encode()).hexdigest()[:16]
    revision = hashlib.sha256(source.encode()).hexdigest()[:16]
    return f"plex_{server}_{item_id}_{image_type}_{revision}.jpg"


def _store_image(path, content):
    """Publish only complete downloads to the local image cache."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        temp = Path(stream.name)
        try:
            stream.write(content)
            stream.close()
            temp.replace(path)
        finally:
            temp.unlink(missing_ok=True)


def _scaled_file(path, previous, kind, body=None):
    if path.is_file():
        return True
    if body is None:
        if previous.is_symlink() or not previous.is_file() or previous.stat().st_size > MAX_IMAGE:
            return False
        body = previous.read_bytes()
    scaled = resize(body, kind)
    if not scaled:
        return False
    _store_image(path, scaled)
    return True


def _normalize_base_url(url: str) -> str:
    """Normalize Plex base URL and add default scheme when omitted."""
    value = str(url or "").strip()
    if not value:
        return value
    if not value.startswith(("http://", "https://")):
        value = f"http://{value}"
    return value.rstrip("/")


def _resolve_ha_plex_connection(hass, entry_id: str | None = None) -> dict[str, Any] | None:
    """Resolve URL/token from an existing Home Assistant Plex config entry."""
    entries = hass.config_entries.async_entries("plex")
    if not entries:
        return None

    selected_entry = None
    if entry_id:
        selected_entry = hass.config_entries.async_get_entry(entry_id)
        if not selected_entry or selected_entry.domain != "plex":
            return None
    else:
        selected_entry = entries[0]

    server_config = selected_entry.data.get("server_config") or {}
    base_url = _normalize_base_url(server_config.get("url") or selected_entry.data.get("url"))
    token = str(server_config.get("token") or selected_entry.data.get("token") or "").strip()
    verify_ssl = bool(
        server_config.get("verify_ssl", selected_entry.data.get("verify_ssl", True))
    )
    if not base_url or not token:
        return None

    return {
        "entry_id": selected_entry.entry_id,
        "plex_server": selected_entry.data.get("server_id") or getattr(selected_entry, "unique_id", None),
        "url": base_url,
        "token": token,
        "verify_ssl": verify_ssl,
    }


def _resolve_connection_config(hass, config: dict[str, Any]) -> dict[str, Any] | None:
    """Resolve effective Plex connection config (HA Plex auth or manual)."""
    auth_method = str(config.get("auth_method") or "").strip()
    use_ha_plex = bool(config.get("use_ha_plex"))

    if auth_method == "home_assistant_plex" or use_ha_plex:
        resolved = _resolve_ha_plex_connection(
            hass,
            str(config.get("plex_entry_id") or "").strip() or None,
        )
        if resolved:
            return resolved

    manual_url = _normalize_base_url(config.get(CONF_URL) or "")
    manual_token = str(config.get(CONF_TOKEN) or "").strip()
    verify_ssl = bool(config.get("verify_ssl", True))
    if auth_method == "plex_account":
        if not trusted_origin(manual_url):
            _LOGGER.warning("Re-link the Plex account to select a secure Plex Direct address")
            return None
        verify_ssl = True
    if not manual_url or not manual_token:
        return None

    return {
        "entry_id": None,
        **({"plex_server": config.get("plex_server")}
           if auth_method in ("plex_account", "home_assistant_plex") or use_ha_plex else {}),
        "url": manual_url,
        "token": manual_token,
        "verify_ssl": verify_ssl,
    }


PLEX_SCHEMA = {
    vol.Required(CONF_TOKEN): cv.string,
    vol.Required('tmdb_api_key'): cv.string,
    vol.Required(CONF_URL): cv.url,
    vol.Optional(CONF_MAX_ITEMS, default=DEFAULT_MAX_ITEMS): cv.positive_int,
    vol.Optional('language', default='en'): cv.string,  # Language parameter
}

class PlexMediarrSensor(TMDBMediaSensor):
    """Representation of a Plex recently added sensor using TMDB images."""

    def __init__(self, hass, session, config, sections):
        """Initialize the sensor."""
        super().__init__(session, config['tmdb_api_key'], config.get('language', 'en'))
        self.hass = hass  # Add hass reference
        self._base_url = _normalize_base_url(config[CONF_URL])
        self._route_source = config.get("_route_source") or {"url": self._base_url}
        self._token = config[CONF_TOKEN]
        self._verify_ssl = bool(config.get("verify_ssl", True))
        self._max_items = config[CONF_MAX_ITEMS]
        self._name = "Plex Mediarr"
        self._sections = sections
        self._session = session
        self._state = 0
        self._attributes = {'data': []}
        self._available = True
        self._current_images = set()

    @property
    def name(self):
        """Return the name of the sensor."""
        return self._name

    @property
    def unique_id(self):
        """Return a unique ID for the sensor."""
        return "plex_mediarr"

    @property
    def available(self):
        """Return True if entity is available."""
        return self._available

    @property
    def state(self):
        """Return the state of the sensor."""
        return self._state

    @property
    def extra_state_attributes(self):
        """Return the state attributes."""
        return self._attributes
    
    async def _enhanced_tmdb_search(self, title, year=None, media_type='movie'):
        """Enhanced TMDB search with multiple strategies."""
        
        
        # Try exact match first
        tmdb_id = await self._search_tmdb(title, year, media_type)
        if tmdb_id:
            return tmdb_id
            
        # Try without year suffix in title
        title_no_year = re.sub(r'\s*\(\d{4}\)\s*$', '', title).strip()
        if title_no_year != title:
            tmdb_id = await self._search_tmdb(title_no_year, year, media_type)
            if tmdb_id:
                return tmdb_id
        
        # Try removing any text in parentheses
        title_no_parens = re.sub(r'\s*\([^)]*\)\s*', ' ', title).strip()
        if title_no_parens != title and title_no_parens != title_no_year:
            tmdb_id = await self._search_tmdb(title_no_parens, year, media_type)
            if tmdb_id:
                return tmdb_id
        
        # Try first part of title (before colon)
        if ':' in title:
            first_part = title.split(':', 1)[0].strip()
            if len(first_part) > 3:  # Avoid too short titles
                tmdb_id = await self._search_tmdb(first_part, year, media_type)
                if tmdb_id:
                    return tmdb_id
        
        return None

    def _format_added_date(self, timestamp):
        """Format the added date from Unix timestamp."""
        try:
            if timestamp:
                dt = datetime.fromtimestamp(int(timestamp))
                return dt.strftime("%Y-%m-%d")
        except Exception as err:
            _LOGGER.error("Error formatting date: %s", err)
        return ""

    async def _fetch_recently_added(self, section_id):
        """Fetch recently added items from a Plex section."""
        url = f"{self._base_url}/library/sections/{section_id}/recentlyAdded"
        headers = {"X-Plex-Token": self._token}
        try:
            async with async_timeout.timeout(10):
                async with plex_get(
                    self.hass, self._session, self._route_source, url[len(self._base_url):],
                    headers=headers,
                    ssl=self._verify_ssl,
                ) as response:
                    if response.status == 200:
                        xml_content = await response.text()
                        tree = ET.fromstring(xml_content)
                        videos = tree.findall(".//Video")
                        _LOGGER.debug("Found %d items in Plex section %s", len(videos), section_id)
                        return tree
                    else:
                        raise Exception(f"Failed to fetch recently added: {response.status}")
        except Exception as err:
            _LOGGER.error("Error fetching recently added: %s", type(err).__name__)
            return None

    async def _download_and_cache_image(self, source, item_id, image_type):
        """Cache Plex images by server and revision, independently of access headers."""
        if not re.fullmatch(r"[1-9][0-9]{0,18}", item_id):
            return None
        url = self._base_url + source if source.startswith("/") else source
        parsed = urlparse(url)
        base = urlparse(self._base_url)
        if (parsed.scheme, parsed.netloc) != (base.scheme, base.netloc):
            return None

        file_name = _image_filename(self._base_url, item_id, image_type, source)
        cached_path = Path(self.hass.config.path("www/mediarr/cache")) / file_name
        self._current_images.add(file_name)
        local_url = f"/local/mediarr/cache/{file_name}"
        legacy = hashlib.sha256(self._base_url.encode()).hexdigest()[:16]
        previous = cached_path.with_name("plex_" + legacy + "_" + file_name.split("_", 2)[2])
        kind = "thumb" if image_type == "poster" else "art"
        try:
            if await self.hass.async_add_executor_job(_scaled_file, cached_path, previous, kind):
                return local_url
            width, height = SIZES[kind]
            # Never send arbitrary XML URLs to the Plex transcoder.
            choices = [(url, None)]
            if re.fullmatch(r"/library/metadata/[0-9]+/(?:thumb|art)(?:/[0-9]+)?", parsed.path):
                choices.append((self._base_url + "/photo/:/transcode", {
                    "url": parsed.path, "width": width, "height": height,
                    "minSize": 0, "upscale": 0,
                }))
            async with async_timeout.timeout(10):
                for route, params in choices:
                    async with plex_get(
                        self.hass, self._session, self._route_source, route[len(self._base_url):], params=params,
                        headers={"X-Plex-Token": self._token},
                        allow_redirects=False, ssl=self._verify_ssl,
                    ) as response:
                        if response.status == 413:
                            continue
                        if response.status != 200 or not response.content_type.startswith("image/"):
                            break
                        if (response.content_length or 0) > MAX_IMAGE:
                            continue
                        content = bytearray()
                        async for chunk in response.content.iter_chunked(65536):
                            if len(content) + len(chunk) > MAX_IMAGE:
                                break
                            content.extend(chunk)
                        else:
                            if await self.hass.async_add_executor_job(
                                _scaled_file, cached_path, previous, kind, bytes(content)
                            ):
                                return local_url
        except Exception as err:
            _LOGGER.warning("Plex %s download failed for %s (%s)", image_type, item_id, type(err).__name__)
        # Keep a matching working file during an unsuccessful migration.
        if await self.hass.async_add_executor_job(
            lambda: not previous.is_symlink() and previous.is_file()
        ):
            self._current_images.add(previous.name)
            return f"/local/mediarr/cache/{previous.name}"
        return None

    async def _clean_unused_images(self, current_images):
        """Retire old versions for this server and unversioned legacy files."""
        cache_dir = Path(self.hass.config.path("www/mediarr/cache"))
        server = hashlib.sha256(self._base_url.encode()).hexdigest()[:16]
        scaled = hashlib.sha256(("scaled-v1:" + self._base_url).encode()).hexdigest()[:16]
        owned = re.compile(
            rf"plex_(?:(?:{server}|{scaled})_[0-9]+_(?:poster|backdrop)_[0-9a-f]{{16}}|[0-9]+_(?:poster|backdrop))\.jpg"
        )

        def _do_cleanup():
            for image_file in cache_dir.glob("plex_*.jpg"):
                if image_file.name not in current_images and owned.fullmatch(image_file.name):
                    try:
                        image_file.unlink(missing_ok=True)
                    except OSError:
                        _LOGGER.warning("Could not remove unused Plex image")

        try:
            await self.hass.async_add_executor_job(_do_cleanup)
        except OSError:
            _LOGGER.warning("Could not enumerate cached Plex images")

    async def _get_plex_images(self, item, item_id, is_show=False):
        """Get and cache images from Plex."""
        try:
            if is_show:
                thumb = item.get('grandparentThumb')
                art = item.get('grandparentArt')
            else:
                thumb = item.get('thumb')
                art = item.get('art')
            
            poster_url = backdrop_url = main_backdrop_url = None
            
            if thumb:
                poster_url = await self._download_and_cache_image(thumb, item_id, "poster")
            if art:
                backdrop_url = await self._download_and_cache_image(art, item_id, "backdrop")
                main_backdrop_url = backdrop_url
            
            return poster_url, backdrop_url, main_backdrop_url
        except Exception as err:
            _LOGGER.error("Error getting Plex images: %s", err)
            return None, None, None

    async def _process_item(self, item):
        """Process a single Plex item and get TMDB images."""
        try:
            added_at = item.get('addedAt', '0')
            added_date = self._format_added_date(added_at)
            is_episode = item.get('type') == 'episode'
            item_id = item.get('ratingKey', '')  # Use Plex rating key as unique ID
            
            # Episode keys identify a single episode, never its series.
            key = item.get('grandparentRatingKey', '') if is_episode else item_id
            identity = {}
            if item.get('type') in ('movie', 'episode') and re.fullmatch(r'[1-9][0-9]{0,18}', key):
                identity = {'plex_id': key, 'media_type': 'tv' if is_episode else 'movie'}

            poster_url = backdrop_url = main_backdrop_url = None
            
            if is_episode:
                show_title = item.get('grandparentTitle', '')
                tmdb_id = None
                
                # Try to get TMDB ID from Guid tags
                guid_list = item.findall('.//Guid')
                for guid in guid_list:
                    guid_str = guid.get('id', '')
                    if 'themoviedb://' in guid_str:
                        tmdb_id = guid_str.split('themoviedb://')[1].split('?')[0]
                        break
                
                # First, try getting local (Plex/Jellyfin) images
                local_poster, local_backdrop, local_main = await self._get_plex_images(item, item_id, is_show=True)
                poster_url = local_poster
                backdrop_url = local_backdrop
                main_backdrop_url = local_main
                
                # Only if no local images, try TMDB
                if not poster_url or not backdrop_url or not main_backdrop_url:
                    if not tmdb_id:
                        tmdb_id = await self._enhanced_tmdb_search(show_title, None, 'tv')
                    
                    if tmdb_id:
                        try:
                            tmdb_poster, tmdb_backdrop, tmdb_main = await self._get_tmdb_images(tmdb_id, 'tv')
                            
                            # Use TMDB images only for missing local images
                            if not poster_url and tmdb_poster:
                                poster_url = tmdb_poster
                            if not backdrop_url and tmdb_backdrop:
                                backdrop_url = tmdb_backdrop
                            if not main_backdrop_url and tmdb_main:
                                main_backdrop_url = tmdb_main
                        except Exception as err:
                            _LOGGER.error("Error getting TMDB images for %s: %s", show_title, err)

                return {
                    **identity,
                    'title': str(show_title)[:100],
                    'episode': str(item.get('title', ''))[:100],
                    'release': self._format_date(item.get('originallyAvailableAt', '')),
                    'added': added_date,
                    'number': f"S{int(item.get('parentIndex', 0)):02d}E{int(item.get('index', 0)):02d}",
                    'runtime': str(int(item.get('duration', 0)) // 60000),
                    'genres': ', '.join(str(genre.get('tag', '')) for genre in item.findall('.//Genre'))[:50],
                    'poster': str(poster_url or ""),
                    'fanart': str(main_backdrop_url or backdrop_url or ""),
                    'banner': str(backdrop_url or ""),
                    'flag': 1,
                    'added_at': added_at
                }
            else:
                title = str(item.get('title', ''))
                year = item.get('year')
                
                tmdb_id = None
                guid_list = item.findall('.//Guid')
                for guid in guid_list:
                    guid_str = guid.get('id', '')
                    if 'themoviedb://' in guid_str:
                        tmdb_id = guid_str.split('themoviedb://')[1].split('?')[0]
                        break

                # First, try getting local (Plex) images
                local_poster, local_backdrop, local_main = await self._get_plex_images(item, item_id)
                poster_url = local_poster
                backdrop_url = local_backdrop
                main_backdrop_url = local_main
                
                # Only if no local images, try TMDB
                if not poster_url or not backdrop_url or not main_backdrop_url:
                    if not tmdb_id:
                        tmdb_id = await self._enhanced_tmdb_search(title, year, 'movie')

                    if tmdb_id:
                        try:
                            tmdb_poster, tmdb_backdrop, tmdb_main = await self._get_tmdb_images(tmdb_id, 'movie')
                            
                            # Use TMDB images only for missing local images
                            if not poster_url and tmdb_poster:
                                poster_url = tmdb_poster
                            if not backdrop_url and tmdb_backdrop:
                                backdrop_url = tmdb_backdrop
                            if not main_backdrop_url and tmdb_main:
                                main_backdrop_url = tmdb_main
                        except Exception as err:
                            _LOGGER.error("Error getting TMDB images for %s: %s", title, err)

                summary = str(item.get('summary', 'N/A'))
                if len(summary) > 97:
                    summary = summary[:97] + '...'

                return {
                    **identity,
                    'title': title[:100],
                    'episode': summary,
                    'release': self._format_date(item.get('originallyAvailableAt', '')),
                    'added': added_date,
                    'number': str(year or ''),
                    'runtime': str(int(item.get('duration', 0)) // 60000),
                    'genres': ', '.join(str(genre.get('tag', '')) for genre in item.findall('.//Genre'))[:50],
                    'poster': str(poster_url or ""),
                    'fanart': str(main_backdrop_url or backdrop_url or ""),
                    'banner': str(backdrop_url or ""),
                    'flag': 1,
                    'added_at': added_at
                }

        except Exception as err:
            _LOGGER.error("Error processing item %s: %s", item.get('title', 'Unknown'), err)
            return None

    async def async_update(self):
        """Update sensor data."""
        try:
            recently_added = []
            card_json = []
            show_episodes = {}
            self._current_images = set()
            complete = bool(self._sections)
            for section_id in self._sections:
                try:
                    data = await self._fetch_recently_added(section_id)
                    if data is not None:
                        for item in data.findall(".//Video"):
                            processed_item = await self._process_item(item)
                            if processed_item:
                                if processed_item.get('number', '').startswith('S'):
                                    show_title = ('plex', processed_item['plex_id']) if 'plex_id' in processed_item else ('title', processed_item['title'])
                                    if show_title not in show_episodes:
                                        show_episodes[show_title] = {
                                            **processed_item,
                                            'episodes': [processed_item['number']],
                                            'added_at': processed_item['added_at']
                                        }
                                    else:
                                        show_episodes[show_title]['episodes'].append(processed_item['number'])
                                        if int(processed_item['added_at']) > int(show_episodes[show_title]['added_at']):
                                            show_episodes[show_title]['added_at'] = processed_item['added_at']
                                            show_episodes[show_title]['episode'] = processed_item['episode']
                                            show_episodes[show_title]['number'] = processed_item['number']
                                else:
                                    recently_added.append(processed_item)
                    else:
                        complete = False
                except Exception as section_err:
                    complete = False
                    _LOGGER.error("Error updating section %s: %s", section_id, section_err)

            # Process grouped shows
            for show_data in show_episodes.values():
                episode_count = len(show_data['episodes'])
                if episode_count > 1:
                    show_data['episode'] = f"{episode_count} new episodes ({show_data['number']})"
                del show_data['episodes']
                recently_added.append(show_data)

            # Sort by added date
            recently_added.sort(key=lambda x: int(x.get('added_at', 0)), reverse=True)
            card_json.extend(recently_added[:self._max_items])

            if not card_json:
                card_json.append({
                    'title_default': '$title',
                    'line1_default': '$episode',
                    'line2_default': '$release',
                    'line3_default': '$number - $rating - $runtime',
                    'line4_default': '$genres',
                    'icon': 'mdi:eye-off'
                })

            self._state = len(recently_added)
            self._attributes = {'data': card_json}
            self._available = True
            if complete:
                await self._clean_unused_images(self._current_images)
        except Exception as err:
            _LOGGER.error("Error updating Plex sensor: %s", err)
            self._state = 0
            self._attributes = {'data': []}
            self._available = False

    @classmethod
    async def create_sensors(cls, hass, config):
        """Create a single Plex sensor for all sections."""
        try:
            resolved_connection = _resolve_connection_config(hass, config)
            if not resolved_connection:
                raise Exception("No valid Plex connection found (HA Plex entry or manual URL/token)")

            raw_base_url = str(resolved_connection["url"]).strip()
            base_url = _normalize_base_url(raw_base_url)
            token = resolved_connection["token"]
            verify_ssl = bool(resolved_connection.get("verify_ssl", True))
            headers = {"X-Plex-Token": token, "Accept": "application/xml"}
            session = async_get_clientsession(hass)

            async def sections_xml():
                async with plex_get(
                    hass, session, resolved_connection,
                    "/library/sections", headers=headers, ssl=verify_ssl,
                ) as response:
                    if response.status != 200:
                        raise RuntimeError(f"Plex library sections unavailable ({response.status})")
                    return await response.text()

            try:
                async with async_timeout.timeout(12):
                    xml_content = await sections_xml()
            except (aiohttp.ClientConnectionError, TimeoutError, ConnectionError):
                parsed = urlparse(base_url)
                if ("plex_server" in resolved_connection or parsed.port is not None
                        or not parsed.hostname or parsed.username is not None):
                    raise
                # Preserve the legacy manual sensor port without changing TLS or host.
                base_url = parsed._replace(netloc=parsed.netloc + ":32400").geturl()
                resolved_connection["url"] = base_url
                async with async_timeout.timeout(10):
                    xml_content = await sections_xml()

            # Parse XML
            root = ET.fromstring(xml_content)
            sections = [directory.get("key") for directory in root.findall(".//Directory") 
                    if directory.get("key")]

            effective_config = dict(config)
            effective_config[CONF_URL] = base_url
            effective_config[CONF_TOKEN] = token
            effective_config["verify_ssl"] = verify_ssl
            effective_config["_route_source"] = resolved_connection

            # Pass hass as the first argument
            return [cls(hass, async_get_clientsession(hass), effective_config, sections)]

        except Exception as error:
            _LOGGER.error("Error initializing Plex sensors: %s", type(error).__name__)
            return []

async def async_setup_platform(hass, config, async_add_entities, discovery_info=None):
    """Set up the Plex sensor."""
    sensors = await PlexMediarrSensor.create_sensors(hass, config)
    async_add_entities(sensors, True)
