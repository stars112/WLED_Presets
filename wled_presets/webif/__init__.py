#!/usr/bin/env python3
# -*- coding: utf-8 -*-
#########################################################################
#  Webinterface des WLED Presets Plugins
#########################################################################

import json

import cherrypy

from lib.model.smartplugin import SmartPluginWebIf


class WebInterface(SmartPluginWebIf):

    def __init__(self, webif_dir, plugin):
        self.webif_dir = webif_dir
        self.plugin = plugin
        self.tplenv = self.init_template_environment()

    @cherrypy.expose
    def index(self, reload=None):
        tmpl = self.tplenv.get_template('index.html')
        return tmpl.render(
            p=self.plugin,
            plugin_shortname=self.plugin.get_shortname(),
            plugin_version=self.plugin.get_version(),
            plugin_info=self.plugin.get_info(),
            maintenance=False,
            devices=self.plugin.get_devices(),
            device_list=self.plugin.get_device_table(),
            unknown_devices=self.plugin.get_unknown_devices(),
            storage=self.plugin.get_storage_info(),
            assignments=self.plugin.get_assignments(),
            item_states=self.plugin.get_item_states(),
        )

    @cherrypy.expose
    @cherrypy.tools.json_out()
    def get_status(self):
        """Status aller Geräte und Items, wird vom Webinterface zyklisch abgefragt."""
        return {
            'devices': self.plugin.get_all_status(),
            'items': self.plugin.get_item_states(),
        }

    @cherrypy.expose
    @cherrypy.tools.json_out()
    def test_scene(self, item=None, scene=None):
        """Löst eine Szene von Hand aus (nur POST)."""
        err = self._post_only()
        if err:
            return err
        try:
            scene = int(scene)
        except (TypeError, ValueError):
            cherrypy.response.status = 400
            return {'ok': False, 'message': 'Ungültige Szene'}
        ok = self.plugin.trigger_scene(item, scene, origin='webif')
        return {'ok': ok, 'message': 'Szene ausgelöst' if ok else 'Szene ist diesem Item nicht zugeordnet'}

    @staticmethod
    def _post_only():
        """Gibt eine Fehlerantwort zurück, wenn die Anfrage kein POST ist, sonst None."""
        if cherrypy.request.method != 'POST':
            cherrypy.response.status = 405
            return {'ok': False, 'message': 'nur POST erlaubt'}
        return None

    @cherrypy.expose
    @cherrypy.tools.json_out()
    def scan(self):
        """Sucht WLED-Geräte im Netzwerk (nur POST, dauert einige Sekunden)."""
        err = self._post_only()
        if err:
            return err
        ok, info, found = self.plugin.scan_network()
        if not ok:
            return {'ok': False, 'message': info, 'found': []}
        return {'ok': True, 'network': info, 'found': found}

    @cherrypy.expose
    @cherrypy.tools.json_out()
    def add_device(self, name=None, ip=None):
        err = self._post_only()
        if err:
            return err
        ok, message = self.plugin.add_device(name, ip)
        return {'ok': ok, 'message': message}

    @cherrypy.expose
    @cherrypy.tools.json_out()
    def rename_device(self, old=None, new=None):
        err = self._post_only()
        if err:
            return err
        ok, message = self.plugin.rename_device(old, new)
        return {'ok': ok, 'message': message}

    @cherrypy.expose
    @cherrypy.tools.json_out()
    def remove_device(self, name=None):
        err = self._post_only()
        if err:
            return err
        ok, message = self.plugin.remove_device(name)
        return {'ok': ok, 'message': message}

    @cherrypy.expose
    @cherrypy.tools.json_out()
    def save_item_scenes(self, path=None, offset=None, scenes=None, devices=None):
        """Speichert Zuordnungen und Geräteauswahl eines Items; scenes und devices sind JSON-Texte."""
        err = self._post_only()
        if err:
            return err
        try:
            raw = json.loads(scenes or '')
            selected = json.loads(devices) if devices else None
        except ValueError:
            return {'ok': False, 'message': 'Ungültige Daten'}
        ok, message = self.plugin.set_item_scenes(path, offset, raw, selected)
        return {'ok': ok, 'message': message}

    @cherrypy.expose
    @cherrypy.tools.json_out()
    def reset_item_scenes(self, path=None):
        err = self._post_only()
        if err:
            return err
        ok, message = self.plugin.reset_item_scenes(path)
        return {'ok': ok, 'message': message}
