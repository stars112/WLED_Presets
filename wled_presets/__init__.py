#!/usr/bin/env python3
# -*- coding: utf-8 -*-
#########################################################################
#  WLED Presets Plugin für SmartHomeNG
#
#  Schaltet WLED-Presets anhand von Szenen-Items (z. B. KNX-Szenen).
#########################################################################

import ast
import ipaddress
import json
import os
import re
import socket
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

import requests

from lib.model.smartplugin import SmartPlugin

from .webif import WebInterface

OFF_WORDS = ('aus', 'off')
PRESET_CACHE_SECONDS = 60
DATA_DIR = 'wled_presets'                  # Unterordner in var/
DEVICES_FILE = 'devices.json'
SCENES_FILE = 'scenes.json'
LEGACY_FILES = {                           # frühere Orte direkt in var/
    DEVICES_FILE: 'wled_presets_devices.json',
    SCENES_FILE: 'wled_presets_scenes.json',
}
NAME_PATTERN = re.compile(r'^[A-Za-z0-9_-]{1,32}$')
MAX_SCAN_HOSTS = 1024


class WledPresets(SmartPlugin):
    """Setzt WLED-Presets, wenn sich ein überwachtes Szenen-Item ändert."""

    PLUGIN_VERSION = '1.0.0'

    def __init__(self, sh):
        super().__init__()

        self._shng = sh
        self._lock = threading.Lock()

        self._yaml_devices = {}     # aus plugin.yaml, nur lesbar
        raw_devices = self.get_parameter_value('devices')
        if isinstance(raw_devices, dict):
            for name, ip in raw_devices.items():
                self._yaml_devices[str(name)] = self._clean_ip(ip)
        else:
            self.logger.error("Parameter 'devices' muss eine Zuordnung Name: IP sein")

        self._web_devices = self._load_web_devices()    # im Webinterface verwaltet
        self._web_scenes = self._load_web_scenes()      # im Webinterface geänderte Zuordnungen
        self._devices = {}
        self._rebuild_devices()
        if not self._devices:
            self.logger.info("Noch keine WLED-Geräte konfiguriert, im Webinterface lassen sie sich suchen")

        self._start_delay = self.get_parameter_value('start_delay')
        self._send_delay = max(0.0, float(self.get_parameter_value('send_delay') or 0))
        self._verify_delay = max(0.0, float(self.get_parameter_value('verify_delay') or 0))
        self._verify_retries = max(0, int(self.get_parameter_value('verify_retries') or 0))
        self._retries = self.get_parameter_value('retries')
        self._retry_pause = self.get_parameter_value('retry_pause')
        self._timeout = self.get_parameter_value('timeout')
        self._status_timeout = self.get_parameter_value('status_timeout')
        self._scan_network_param = str(self.get_parameter_value('scan_network') or '').strip()
        self._scan_timeout = self.get_parameter_value('scan_timeout')

        self._items = {}            # Itempfad -> {'item', 'offset', 'scenes'}
        self._last = {}             # Itempfad -> {'scene', 'time'}
        self._preset_cache = {}     # Gerät -> (Zeitstempel, {id: name})
        self._stop_event = threading.Event()

        self.init_webinterface(WebInterface)

    # ------------------------------------------------------------------
    # Lebenszyklus
    # ------------------------------------------------------------------
    def run(self):
        self.logger.debug('Plugin wird gestartet')
        self._stop_event.clear()
        self.alive = True

    def stop(self):
        self.logger.debug('Plugin wird gestoppt')
        self.alive = False
        self._stop_event.set()

    # ------------------------------------------------------------------
    # Items
    # ------------------------------------------------------------------
    def parse_item(self, item):
        has_scenes = self.has_iattr(item.conf, 'wled_scenes')
        marked = self.has_iattr(item.conf, 'wled_scene_item') and bool(self.get_iattr_value(item.conf, 'wled_scene_item'))
        if not (has_scenes or marked):
            return None

        path = item.property.path
        yaml_scenes = {}
        if has_scenes:
            yaml_scenes = self._normalize_scenes(path, self.get_iattr_value(item.conf, 'wled_scenes'))
            if yaml_scenes is None:
                if not marked:
                    return None
                yaml_scenes = {}

        yaml_offset = 0
        if self.has_iattr(item.conf, 'wled_scene_offset'):
            try:
                yaml_offset = int(self.get_iattr_value(item.conf, 'wled_scene_offset'))
            except (TypeError, ValueError):
                self.logger.error(f"{path}: wled_scene_offset ist keine Zahl, verwende 0")

        scenes, offset, override, selected = yaml_scenes, yaml_offset, False, None
        stored = self._web_scenes.get(path)
        if stored:
            web_scenes = self._normalize_scenes(path, stored.get('scenes'))
            if web_scenes is not None:
                scenes, offset, override = web_scenes, stored.get('offset', 0), True
                selected = stored.get('devices')

        self._items[path] = {
            'item': item, 'offset': offset, 'scenes': scenes, 'devices': selected,
            'yaml_offset': yaml_offset, 'yaml_scenes': yaml_scenes, 'override': override,
        }
        self.logger.debug(f"{path}: {len(scenes)} Szene(n) registriert, Offset {offset}"
                          f"{' (aus dem Webinterface)' if override else ''}")
        return self.update_item

    def update_item(self, item, caller=None, source=None, dest=None):
        if not self.alive or caller == self.get_shortname():
            return

        path = item.property.path
        cfg = self._items.get(path)
        if cfg is None:
            return

        try:
            value = int(item())
        except (TypeError, ValueError):
            self.logger.error(f"{path}: ungültiger Wert {item()!r}, ignoriert")
            return

        self.trigger_scene(path, value + cfg['offset'], origin=f'{caller}/{source}')

    def _parse_scenes_text(self, path, text):
        """Liest wled_scenes als JSON oder als Python-Dict-Schreibweise aus einem Text."""
        text = text.strip()
        try:
            return json.loads(text)
        except ValueError:
            pass
        try:
            return ast.literal_eval(text)
        except (ValueError, SyntaxError):
            self.logger.error(f"{path}: wled_scenes ist kein gültiger Text, erwartet wird z. B. "
                              f"'{{\"5\": {{\"vitrine\": 5}}}}' (JSON)")
            return None

    def _normalize_scenes(self, path, raw):
        if isinstance(raw, str):
            raw = self._parse_scenes_text(path, raw)
            if raw is None:
                return None
        if not isinstance(raw, dict):
            self.logger.error(f"{path}: wled_scenes muss eine Zuordnung sein, ist aber {type(raw).__name__}")
            return None

        scenes = {}
        for scene, mapping in raw.items():
            try:
                scene_nr = int(scene)
            except (TypeError, ValueError):
                self.logger.warning(f"{path}: Szene {scene!r} ist keine Zahl, übersprungen")
                continue
            if not isinstance(mapping, dict):
                self.logger.warning(f"{path}: Szene {scene_nr} braucht eine Zuordnung Gerät: Preset, übersprungen")
                continue

            entry = {}
            for device, preset in mapping.items():
                device = str(device)
                # Geräte können später im Webinterface angelegt werden, daher hier nicht verwerfen
                if device not in self._devices:
                    self.logger.warning(f"{path}: Szene {scene_nr}: Gerät {device!r} ist (noch) nicht konfiguriert")
                parsed = self._parse_preset(preset)
                if parsed is None:
                    self.logger.warning(f"{path}: Szene {scene_nr}, {device}: ungültiges Preset {preset!r}, übersprungen")
                    continue
                entry[device] = parsed
            scenes[scene_nr] = entry
        return scenes

    @staticmethod
    def _parse_preset(preset):
        """Liefert eine Preset-Nummer, 'aus' oder None bei ungültigen Werten."""
        # YAML wandelt unquotiertes off/no teils in False um
        if preset is False:
            return 'aus'
        if isinstance(preset, bool) or preset is None:
            return None
        if isinstance(preset, str):
            text = preset.strip().lower()
            if text in OFF_WORDS:
                return 'aus'
            if text.isdigit():
                preset = int(text)
            else:
                return None
        if isinstance(preset, int) and preset >= 1:
            return preset
        return None

    # ------------------------------------------------------------------
    # Szenen schalten
    # ------------------------------------------------------------------
    def trigger_scene(self, path, scene, origin=''):
        """Startet eine Szene eines Items. Gibt True zurück, wenn sie zugeordnet ist."""
        cfg = self._items.get(path)
        if cfg is None:
            self.logger.warning(f"Item {path} ist nicht registriert")
            return False

        mapping = cfg['scenes'].get(scene)
        if not mapping:
            self.logger.info(f"{path}: Szene {scene} nicht zugeordnet, ignoriert")
            return False

        self._last[path] = {'scene': scene, 'time': datetime.now().strftime('%d.%m.%Y %H:%M:%S')}
        self.logger.info(f"{path}: Szene {scene} ({origin}) -> {mapping}")

        for device, preset in mapping.items():
            threading.Thread(
                target=self._apply, args=(device, preset, path, scene),
                name=f'wled_{device}', daemon=True
            ).start()
        return True

    def _apply(self, device, preset, path, scene):
        ip = self._devices.get(device)
        if ip is None:
            self.logger.error(f"{path}: Szene {scene}: Gerät {device!r} ist nicht konfiguriert, übersprungen")
            return
        if preset == 'aus':
            # Ausschalten: ein einziger Versuch, ohne Wartezeit
            payload = {'on': False}
            try:
                self._post_state(ip, payload)
                self.logger.info(f"WLED {device}: {payload} gesetzt (Szene {scene}, {path})")
            except Exception as e:
                self.logger.warning(f"WLED {device} ({ip}) nicht erreichbar: {e}")
            return

        payload = {'on': True, 'ps': preset}

        # Kurze Wartezeit vor dem ersten Senden, damit ein gerade gestartetes WLED zuerst sein Start-Preset anwenden kann
        if self._send_delay > 0 and self._stop_event.wait(self._send_delay):
            return

        # Erster Versuch: Antwortet das Gerät, gibt es keine weitere Wartezeit
        try:
            self._post_state(ip, payload)
            self.logger.info(f"WLED {device}: {payload} gesetzt (Szene {scene}, {path}, erreichbar)")
            self._confirm(device, ip, preset, payload)
            return
        except Exception as e:
            self.logger.debug(f"WLED {device} ({ip}) antwortet nicht sofort: {e}")

        # Gerät ist offline, vermutlich fährt es nach dem Einschalten der Steckdose gerade hoch
        self.logger.info(f"WLED {device}: nicht erreichbar, warte {self._start_delay} s auf den Start (Szene {scene}, {path})")
        if self._stop_event.wait(self._start_delay):
            return

        attempts = max(1, int(self._retries))
        for attempt in range(1, attempts + 1):
            try:
                self._post_state(ip, payload)
                self.logger.info(f"WLED {device}: {payload} gesetzt (Szene {scene}, {path}, Versuch {attempt} nach der Wartezeit)")
                self._confirm(device, ip, preset, payload)
                return
            except Exception as e:
                if attempt == attempts:
                    self.logger.warning(f"WLED {device} ({ip}) auch nach {self._start_delay} s Wartezeit und {attempts} Versuch(en) nicht erreichbar: {e}")
                elif self._stop_event.wait(self._retry_pause):
                    return

    @staticmethod
    def _preset_active(state, preset):
        """Ist das Preset aktiv? Bei einem normalen Preset steht es in ps, bei einer Playlist in pl."""
        return state.get('ps') == preset or state.get('pl') == preset

    def _read_state(self, ip):
        try:
            r = requests.get(f'http://{ip}/json/state', timeout=self._timeout)
            r.raise_for_status()
            data = r.json()
            return data if isinstance(data, dict) else None
        except Exception as e:
            self.logger.debug(f"Zustand von {ip} nicht lesbar: {e}")
            return None

    def _confirm(self, device, ip, preset, payload):
        """Fragt nach dem Senden den Zustand ab und sendet das Preset erneut, falls ein anderes aktiv ist
        (z. B. weil das WLED nach dem Start noch sein eigenes Start-Preset angewendet hat)."""
        if self._verify_delay <= 0:
            return
        resends = self._verify_retries
        for check in range(resends + 1):
            if self._stop_event.wait(self._verify_delay):
                return
            state = self._read_state(ip)
            if state is not None and self._preset_active(state, preset):
                if check:
                    self.logger.info(f"WLED {device}: Preset {preset} nach {check} erneutem Senden bestätigt")
                else:
                    self.logger.debug(f"WLED {device}: Preset {preset} bestätigt")
                return
            shown = 'nicht lesbar' if state is None else f"ps={state.get('ps')}, pl={state.get('pl')}"
            if check == resends:
                self.logger.error(f"WLED {device}: Preset {preset} nach {resends} erneutem Senden nicht bestätigt (Gerät meldet {shown})")
                return
            self.logger.info(f"WLED {device}: Preset {preset} ist nicht aktiv ({shown}), sende erneut ({check + 1}/{resends})")
            try:
                self._post_state(ip, payload)
            except Exception as e:
                self.logger.debug(f"WLED {device}: erneutes Senden fehlgeschlagen: {e}")

    def _post_state(self, ip, payload):
        r = requests.post(f'http://{ip}/json/state', json=payload, timeout=self._timeout)
        r.raise_for_status()

    # ------------------------------------------------------------------
    # Daten für das Webinterface
    # ------------------------------------------------------------------
    def get_devices(self):
        return dict(self._devices)

    def get_device_table(self):
        """Alle Geräte mit Quelle: 'yaml' (plugin.yaml, nur lesbar) oder 'webif'."""
        with self._lock:
            rows = [{'name': n, 'ip': ip, 'source': 'yaml'} for n, ip in self._yaml_devices.items()]
            rows += [{'name': n, 'ip': ip, 'source': 'webif'}
                     for n, ip in self._web_devices.items() if n not in self._yaml_devices]
        return rows

    def get_unknown_devices(self):
        """Gerätenamen, die Items verwenden, die aber nicht konfiguriert sind."""
        used = {d for cfg in self._items.values() for mapping in cfg['scenes'].values() for d in mapping}
        return sorted(used - set(self._devices))

    # ------------------------------------------------------------------
    # Geräteverwaltung (Webinterface)
    # ------------------------------------------------------------------
    @staticmethod
    def _clean_ip(ip):
        text = str(ip).strip()
        text = re.sub(r'^https?://', '', text)
        return text.rstrip('/')

    @staticmethod
    def _host_of(ip):
        return ip.split(':')[0]

    @staticmethod
    def _norm(ip):
        """Vergleichsform einer Adresse: ein überflüssiges :80 entfällt."""
        return ip[:-3] if ip.endswith(':80') else ip

    def _rebuild_devices(self):
        """Gerätereihenfolge: erst die aus der plugin.yaml, dann die im Webinterface angelegten."""
        merged = dict(self._yaml_devices)
        for name, ip in self._web_devices.items():
            if name in merged:
                self.logger.warning(f"Gerät {name!r} steht in plugin.yaml und im Webinterface, plugin.yaml gilt")
            else:
                merged[name] = ip
        self._devices = merged

    def _devices_path(self):
        return self._var_path(DEVICES_FILE)

    def _vardir(self):
        vardir = None
        try:
            vardir = self._shng.get_vardir()
        except Exception:
            try:
                vardir = os.path.join(self._shng.get_basedir(), 'var')
            except Exception:
                pass
        if not vardir:
            vardir = os.path.dirname(os.path.abspath(__file__))
        return vardir

    def _var_path(self, filename):
        """Pfad einer Datendatei: var/wled_presets/<Datei>."""
        return os.path.join(self._vardir(), DATA_DIR, filename)

    def _read_store(self, filename):
        """Liest eine Datendatei. Eine Datei am früheren Ort in var/ wird übernommen und umbenannt."""
        path = self._var_path(filename)
        legacy = os.path.join(self._vardir(), LEGACY_FILES[filename])
        migrated = False
        if not os.path.exists(path) and os.path.exists(legacy):
            path, migrated = legacy, True
        if not os.path.exists(path):
            return {}
        try:
            with open(path, encoding='utf-8') as f:
                data = json.load(f)
        except Exception as e:
            self.logger.error(f"Datei {path} nicht lesbar: {e}")
            return {}
        if not isinstance(data, dict):
            self.logger.error(f"Datei {path} hat ein ungültiges Format, ignoriert")
            return {}
        if migrated:
            if self._write_json(self._var_path(filename), data, 'Datei'):
                try:
                    os.replace(legacy, legacy + '.old')
                    self.logger.info(f"{legacy} nach {self._var_path(filename)} übernommen, die alte Datei heißt jetzt {legacy}.old")
                except OSError as e:
                    self.logger.warning(f"Alte Datei {legacy} konnte nicht umbenannt werden: {e}")
        return data

    def _load_web_devices(self):
        data = self._read_store(DEVICES_FILE)
        return {str(n): self._clean_ip(ip) for n, ip in data.items() if NAME_PATTERN.match(str(n))}

    def _save_web_devices(self):
        return self._write_json(self._devices_path(), self._web_devices, 'Gerätedatei')

    def _write_json(self, path, data, label):
        """Schreibt atomar und prüft durch Zurücklesen, dass der Inhalt wirklich in der Datei steht."""
        tmp = path + '.tmp'
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            text = json.dumps(data, indent=2, ensure_ascii=False)
            with open(tmp, 'w', encoding='utf-8') as f:
                f.write(text)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, path)
            with open(path, encoding='utf-8') as f:
                if json.load(f) != json.loads(text):
                    raise OSError('Inhalt nach dem Schreiben abweichend')
            self.logger.info(f"{label} gespeichert: {path} ({len(text.encode('utf-8'))} Bytes)")
            return True
        except Exception as e:
            self.logger.error(f"{label} {path} nicht schreibbar: {e}")
            try:
                os.remove(tmp)
            except OSError:
                pass
            return False

    def _load_web_scenes(self):
        data = self._read_store(SCENES_FILE)
        result = {}
        for item_path, cfg in data.items():
            try:
                if isinstance(cfg, dict) and isinstance(cfg.get('scenes'), dict):
                    devices = cfg.get('devices')
                    if not (isinstance(devices, list) and all(isinstance(d, str) for d in devices)):
                        devices = None
                    result[str(item_path)] = {'offset': int(cfg.get('offset', 0)), 'scenes': cfg['scenes'],
                                              'devices': devices}
            except (TypeError, ValueError):
                self.logger.warning(f"Zuordnung für {item_path!r} in {SCENES_FILE} ungültig, ignoriert")
        return result

    def get_storage_info(self):
        """Speicherorte und Zustand der Datendateien, für die Anzeige im Webinterface."""
        rows = []
        for label, filename, entries, unit in (
                ('Geräte', DEVICES_FILE, len(self._web_devices), 'Gerät(e)'),
                ('Zuordnungen', SCENES_FILE, len(self._web_scenes), 'Item(s)')):
            path = self._var_path(filename)
            exists = os.path.exists(path)
            rows.append({
                'label': label, 'path': path, 'exists': exists,
                'size': os.path.getsize(path) if exists else 0,
                'entries': f'{entries} {unit}',
            })
        return rows

    def _validate(self, name, ip=None):
        """Gibt eine Fehlermeldung zurück oder None."""
        if not NAME_PATTERN.match(name or ''):
            return 'Name: 1 bis 32 Zeichen aus Buchstaben, Ziffern, _ und - (ohne Leerzeichen und Umlaute)'
        if ip is not None:
            try:
                addr = ipaddress.ip_address(self._host_of(ip))
            except ValueError:
                return f'{ip!r} ist keine gültige IP-Adresse'
            if not addr.is_private:
                return 'Nur Adressen aus privaten Netzen sind erlaubt'
        return None

    def add_device(self, name, ip):
        name = (name or '').strip()
        ip = self._clean_ip(ip or '')
        error = self._validate(name, ip)
        if error:
            return False, error
        with self._lock:
            if name in self._devices:
                return False, f'Der Name {name!r} ist schon vergeben'
            if self._norm(ip) in {self._norm(v) for v in self._devices.values()}:
                return False, f'Die Adresse {ip} ist schon als Gerät eingetragen'
            self._web_devices[name] = ip
            self._rebuild_devices()
            saved = self._save_web_devices()
        self.logger.info(f"Gerät {name} ({ip}) hinzugefügt")
        return True, 'gespeichert' if saved else 'hinzugefügt, aber die Gerätedatei ist nicht schreibbar (siehe Log)'

    def rename_device(self, old, new):
        new = (new or '').strip()
        error = self._validate(new)
        if error:
            return False, error
        with self._lock:
            if old in self._yaml_devices:
                return False, 'Dieses Gerät steht in der plugin.yaml und lässt sich nur dort ändern'
            if old not in self._web_devices:
                return False, f'Gerät {old!r} nicht gefunden'
            if new == old:
                return True, 'unverändert'
            if new in self._devices:
                return False, f'Der Name {new!r} ist schon vergeben'
            self._web_devices = {(new if n == old else n): ip for n, ip in self._web_devices.items()}
            self._preset_cache.pop(old, None)
            self._rebuild_devices()
            saved = self._save_web_devices()
        self.logger.info(f"Gerät {old} in {new} umbenannt")
        affected = [p for p, cfg in self._items.items() if any(old in m for m in cfg['scenes'].values())]
        note = f' Achtung: Die Items {", ".join(affected)} verwenden noch den Namen {old!r}.' if affected else ''
        return True, ('umbenannt.' if saved else 'umbenannt, aber die Gerätedatei ist nicht schreibbar.') + note

    def remove_device(self, name):
        with self._lock:
            if name in self._yaml_devices:
                return False, 'Dieses Gerät steht in der plugin.yaml und lässt sich nur dort entfernen'
            if name not in self._web_devices:
                return False, f'Gerät {name!r} nicht gefunden'
            del self._web_devices[name]
            self._preset_cache.pop(name, None)
            self._rebuild_devices()
            saved = self._save_web_devices()
        self.logger.info(f"Gerät {name} entfernt")
        return True, 'entfernt' if saved else 'entfernt, aber die Gerätedatei ist nicht schreibbar (siehe Log)'

    # ------------------------------------------------------------------
    # Gerätesuche
    # ------------------------------------------------------------------
    def _scan_hosts_list(self):
        if self._scan_network_param:
            net = ipaddress.ip_network(self._scan_network_param, strict=False)
        else:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            try:
                sock.connect(('10.255.255.255', 1))     # sendet nichts, ermittelt nur die Schnittstelle
                local_ip = sock.getsockname()[0]
            finally:
                sock.close()
            net = ipaddress.ip_network(f'{local_ip}/24', strict=False)
        if not net.is_private:
            raise ValueError(f'{net} ist kein privates Netz')
        if net.num_addresses > MAX_SCAN_HOSTS:
            raise ValueError(f'{net} hat mehr als {MAX_SCAN_HOSTS} Adressen')
        return str(net), [str(h) for h in net.hosts()]

    def scan_network(self):
        """Sucht WLED-Geräte im Netz. Gibt (ok, Netz oder Fehlermeldung, Fundliste) zurück."""
        try:
            network, hosts = self._scan_hosts_list()
        except Exception as e:
            self.logger.error(f"Gerätesuche nicht möglich: {e}")
            return False, str(e), []
        self.logger.info(f"Suche WLED-Geräte in {network}")
        return True, network, self._scan_hosts(hosts)

    def _probe(self, host):
        try:
            r = requests.get(f'http://{host}/json/info', timeout=self._scan_timeout)
            data = r.json()
        except Exception:
            return None
        if not isinstance(data, dict) or 'ver' not in data or 'leds' not in data:
            return None
        return {
            'ip': host,
            'wled_name': str(data.get('name', '')),
            'version': str(data.get('ver', '')),
            'mac': str(data.get('mac', '')),
        }

    def _scan_hosts(self, hosts):
        with ThreadPoolExecutor(max_workers=64) as pool:
            found = [f for f in pool.map(self._probe, hosts) if f]

        known = {self._norm(ip): name for name, ip in self._devices.items()}
        taken = set(self._devices)
        for f in found:
            f['known_as'] = known.get(self._norm(f['ip']))
            if f['known_as'] is None:
                f['suggestion'] = self._suggest_name(f['wled_name'], taken)
                taken.add(f['suggestion'])
        found.sort(key=lambda f: tuple(int(p) if p.isdigit() else 0 for p in re.split(r'[.:]', f['ip'])))
        return found

    @staticmethod
    def _suggest_name(wled_name, taken):
        base = re.sub(r'[^A-Za-z0-9_-]+', '_', wled_name.strip()).strip('_').lower()[:28] or 'wled'
        name, i = base, 2
        while name in taken:
            name = f'{base}_{i}'
            i += 1
        return name

    # ------------------------------------------------------------------
    # Zuordnungen ändern (Webinterface)
    # ------------------------------------------------------------------
    def set_item_scenes(self, path, offset, raw_scenes, devices=None):
        """Ersetzt die Zuordnungen eines Items, ohne Neustart. Gibt (ok, Meldung) zurück."""
        cfg = self._items.get(path)
        if cfg is None:
            return False, f'Item {path!r} ist nicht registriert'
        try:
            offset = int(offset)
        except (TypeError, ValueError):
            return False, 'Offset muss eine ganze Zahl sein'
        if not isinstance(raw_scenes, dict):
            return False, 'Ungültige Szenendaten'

        selected = None
        if devices is not None:
            if not (isinstance(devices, list) and all(isinstance(d, str) for d in devices)):
                return False, 'Ungültige Geräteauswahl'
            # nicht (mehr) konfigurierte Namen sind ohne Bedeutung und werden verworfen, Reihenfolge wie konfiguriert
            selected = [d for d in self._devices if d in devices]

        scenes, errors = {}, []
        for scene, mapping in raw_scenes.items():
            try:
                nr = int(scene)
            except (TypeError, ValueError):
                errors.append(f'Szene {scene!r} ist keine Zahl')
                continue
            if nr < 0:
                errors.append(f'Szene {nr}: Die Nummer darf nicht negativ sein')
                continue
            if nr in scenes:
                errors.append(f'Szene {nr} kommt doppelt vor')
                continue
            if not isinstance(mapping, dict):
                errors.append(f'Szene {nr}: ungültige Zuordnung')
                continue
            entry, before = {}, len(errors)
            for device, preset in mapping.items():
                if device not in self._devices:
                    errors.append(f'Szene {nr}: Gerät {device!r} ist nicht konfiguriert')
                    continue
                if selected is not None and device not in selected:
                    errors.append(f'Szene {nr}: Gerät {device!r} ist für dieses Item nicht ausgewählt')
                    continue
                parsed = self._parse_preset(preset)
                if parsed is None:
                    errors.append(f'Szene {nr}, {device}: ungültiges Preset {preset!r} (Nummer ab 1 oder "aus")')
                    continue
                entry[device] = parsed
            if not entry:
                if len(errors) == before:
                    errors.append(f'Szene {nr} hat keine Zuordnung')
                continue
            scenes[nr] = entry
        if errors:
            self.logger.warning(f"{path}: Änderung aus dem Webinterface abgelehnt: {'; '.join(errors)}")
            return False, '; '.join(errors)

        with self._lock:
            cfg['scenes'], cfg['offset'], cfg['override'] = scenes, offset, True
            if selected is not None:
                cfg['devices'] = selected
            self._web_scenes[path] = {
                'offset': offset,
                'devices': cfg.get('devices'),
                'scenes': {str(n): e for n, e in sorted(scenes.items())},
            }
            saved = self._write_json(self._var_path(SCENES_FILE), self._web_scenes, 'Zuordnungsdatei')
        self.logger.info(f"{path}: {len(scenes)} Szene(n) im Webinterface gespeichert, Offset {offset}")
        return True, 'gespeichert' if saved else 'übernommen, aber die Zuordnungsdatei ist nicht schreibbar (siehe Log)'

    def reset_item_scenes(self, path):
        """Verwirft die Änderungen aus dem Webinterface, es gelten wieder die Werte der Item-Datei."""
        cfg = self._items.get(path)
        if cfg is None:
            return False, f'Item {path!r} ist nicht registriert'
        with self._lock:
            if path not in self._web_scenes:
                return False, 'Für dieses Item gibt es keine Änderungen aus dem Webinterface'
            del self._web_scenes[path]
            cfg['scenes'], cfg['offset'], cfg['override'], cfg['devices'] = cfg['yaml_scenes'], cfg['yaml_offset'], False, None
            saved = self._write_json(self._var_path(SCENES_FILE), self._web_scenes, 'Zuordnungsdatei')
        self.logger.info(f"{path}: zurückgesetzt auf die Item-Datei")
        return True, 'zurückgesetzt' if saved else 'zurückgesetzt, aber die Zuordnungsdatei ist nicht schreibbar (siehe Log)'

    def _effective_devices(self, cfg):
        """Geräte, die für ein Item angezeigt werden: die gewählten, sonst die in Szenen verwendeten, sonst alle."""
        if cfg.get('devices') is not None:
            return list(cfg['devices'])
        used = {d for mapping in cfg['scenes'].values() for d in mapping}
        ordered = [d for d in self._devices if d in used] + sorted(used - set(self._devices))
        return ordered or list(self._devices)

    def get_assignments(self):
        """Zuordnungen für die Tabelle, sortiert nach Item und Szene."""
        rows = []
        for path in sorted(self._items):
            cfg = self._items[path]
            scenes = []
            for scene in sorted(cfg['scenes']):
                scenes.append({
                    'scene': scene,
                    'item_value': scene - cfg['offset'],
                    'devices': [{'device': d, 'preset': p} for d, p in cfg['scenes'][scene].items()],
                })
            shown = self._effective_devices(cfg)
            used = {d for mapping in cfg['scenes'].values() for d in mapping}
            candidates = list(self._devices) + sorted((used | set(shown)) - set(self._devices))
            rows.append({
                'path': path, 'offset': cfg['offset'], 'scenes': scenes,
                'devices': shown, 'candidates': candidates,
                'source': 'webif' if cfg['override'] else 'yaml',
                'config': {
                    'offset': cfg['offset'],
                    'devices': shown,
                    'scenes': {str(s): dict(m) for s, m in sorted(cfg['scenes'].items())},
                },
            })
        return rows

    def get_item_states(self):
        states = {}
        for path, cfg in self._items.items():
            last = self._last.get(path, {})
            states[path] = {
                'value': cfg['item'](),
                'last_scene': last.get('scene'),
                'last_time': last.get('time', ''),
            }
        return states

    def get_all_status(self):
        names = list(self._devices)
        if not names:
            return {}
        with ThreadPoolExecutor(max_workers=len(names)) as pool:
            results = list(pool.map(self._query_device, names))
        return {r['name']: r for r in results}

    def _query_device(self, name):
        ip = self._devices[name]
        result = {
            'name': name, 'ip': ip, 'online': False, 'on': None, 'ps': None, 'pl': None,
            'dev_name': '', 'version': '', 'presets': self._preset_cache.get(name, (0, {}))[1],
        }
        try:
            r = requests.get(f'http://{ip}/json/si', timeout=self._status_timeout)
            r.raise_for_status()
            data = r.json()
            state = data.get('state', {})
            info = data.get('info', {})
            result.update({
                'online': True,
                'on': state.get('on'),
                'ps': state.get('ps'),
                'pl': state.get('pl'),
                'dev_name': info.get('name', ''),
                'version': info.get('ver', ''),
            })
            result['presets'] = self._get_preset_names(name, ip)
        except Exception as e:
            self.logger.debug(f"Status von {name} ({ip}) nicht abrufbar: {e}")
        return result

    def _get_preset_names(self, name, ip):
        cached = self._preset_cache.get(name)
        if cached and time.time() - cached[0] < PRESET_CACHE_SECONDS:
            return cached[1]
        try:
            r = requests.get(f'http://{ip}/presets.json', timeout=self._status_timeout)
            r.raise_for_status()
            names = {
                str(key): value.get('n', '')
                for key, value in r.json().items()
                if key != '0' and isinstance(value, dict)
            }
            self._preset_cache[name] = (time.time(), names)
            return names
        except Exception as e:
            self.logger.debug(f"Presetnamen von {name} nicht abrufbar: {e}")
            return cached[1] if cached else {}
