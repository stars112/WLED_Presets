.. index:: Plugins; wled_presets
.. index:: wled_presets

============
wled_presets
============

Das Plugin schaltet WLED-Presets anhand von Szenen-Items, zum Beispiel KNX-Szenen.
Pro Item wird festgelegt, welche Szenennummer welches Preset auf welchem WLED-Gerät
auslöst. Mehrere Geräte werden parallel angesprochen. Ist ein Gerät nicht erreichbar,
werden die anderen trotzdem geschaltet.

Das Webinterface zeigt alle WLED-Geräte mit Status und eine Tabelle mit den Zuordnungen
von Items, Szenen und Presets.

Voraussetzungen
===============

* SmartHomeNG ab 1.9.3 mit aktiviertem Webinterface
* Python-Modul ``requests`` (``pip3 install requests``)
* WLED-Geräte mit aktivierter JSON-API (Standard)

Konfiguration
=============

Plugin in ``etc/plugin.yaml``
-----------------------------

.. code-block:: yaml

    wled_presets:
        plugin_name: wled_presets
        devices:
            vitrine: 192.168.178.123
            saeule: 192.168.178.189
            tv: 192.168.178.120
        # optional
        send_delay: 0.5      # kurze Wartezeit vor dem ersten Senden, auch bei erreichbaren Geräten
        verify_delay: 1.0    # Sekunden nach dem Senden bis zur Zustandsprüfung, 0 = aus
        verify_retries: 3    # wie oft höchstens erneut gesendet wird
        start_delay: 5       # Sekunden Wartezeit, nur wenn das Gerät beim ersten Versuch nicht antwortet
        retries: 10          # maximale Versuche pro Gerät
        retry_pause: 2.0     # Sekunden zwischen den Versuchen
        timeout: 2.0         # HTTP-Timeout beim Setzen
        status_timeout: 1.5  # HTTP-Timeout für die Statusanzeige im Webinterface
        scan_network: ''     # Netz für die Gerätesuche, z. B. 192.168.178.0/24 (leer: automatisch /24)
        scan_timeout: 0.7    # Timeout pro Adresse bei der Gerätesuche

Der Parameter ``devices`` ist optional. Geräte lassen sich auch im Webinterface suchen und
benennen (siehe unten).

Items
-----

Jedes Szenen-Item (z. B. die KNX-Szene) wird mit ``wled_scene_item: true`` markiert. Welche
Szene welches Preset auf welchem Gerät auslöst, legst du danach im Webinterface im Tab
„Zuordnungen" fest (siehe unten).

.. code-block:: yaml

    EG:
        Raum7:
            szenen_knx_Licht:
                type: num
                knx_dpt: 17
                knx_listen: 5/1/20
                enforce_updates: true
                wled_scene_item: true
                wled_scene_offset: 1     # KNX DPT 17 zählt ab 0

Weitere Items (Taster, Visu, Zeitschaltung) werden genauso markiert und im Webinterface
eigenen Zuordnungen zugewiesen. Dieselbe Szenennummer kann je nach Item etwas anderes bewirken.

.. warning::

   Die Zuordnung darf **nicht** als verschachteltes YAML unter dem Item stehen
   (``wled_scenes:`` mit eingerückten Szenennummern darunter). SmartHomeNG liest das als
   Unter-Items und meldet ``item starts with digits``. Entweder im Webinterface pflegen
   (empfohlen) oder als Text angeben.

Optional lässt sich eine Vorgabe als Text (JSON) in der Item-Datei hinterlegen. Sie gilt, solange
im Webinterface nichts geändert wurde:

.. code-block:: yaml

    wled_scenes: '{"4": {"vitrine": 4}, "5": {"vitrine": 5, "saeule": 5, "tv": 2}, "6": {"vitrine": "aus", "saeule": "aus", "tv": "aus"}}'

Attribute
---------

``wled_scene_item``
    ``true`` markiert das Item als Szenen-Item. Die Zuordnungen werden im Webinterface
    angelegt.

``wled_scenes``
    Optionale Vorgabe der Zuordnung als Text (JSON): Szenennummer -> {Gerätename: Preset}.
    Preset ist eine Nummer oder ``"aus"``. Die Gerätenamen müssen konfiguriert sein, in der
    ``plugin.yaml`` oder im Webinterface. Änderungen im Webinterface haben Vorrang.

``wled_scene_offset``
    Wird zum Item-Wert addiert, um die Szenennummer zu erhalten. Für KNX DPT 17 gilt 1,
    weil KNX-Szene 1 als Wert 0 ankommt. Standard ist 0. Im Webinterface änderbar.

Verhalten
=========

* Beim Setzen eines Presets wird ``{"on": true, "ps": <Nummer>}`` an ``/json/state`` des
  Geräts gesendet. ``aus`` sendet ``{"on": false}``.
* Vor dem ersten Senden wartet das Plugin ``send_delay`` Sekunden (Standard 0,5), auch bei
  einem Gerät, das gerade erreichbar ist. So kann ein WLED, das eben erst gestartet ist, zuerst
  sein eigenes Start-Preset anwenden, bevor das gewünschte Preset kommt. Mit ``0`` ist die
  Wartezeit abgeschaltet.
* Antwortet das WLED beim ersten Versuch, wird das Preset sofort gesetzt. Nur wenn das Gerät nicht
  antwortet (z. B. weil die Steckdose gerade erst eingeschaltet wurde und das WLED hochfährt),
  wartet das Plugin zusätzlich ``start_delay`` Sekunden und versucht es danach bis zu ``retries``
  Mal im Abstand von ``retry_pause`` Sekunden. Beim Ausschalten gibt es nur einen Versuch, ohne
  Wartezeit und ohne Wiederholung.
* **Zustandsprüfung:** Nach dem Senden wartet das Plugin ``verify_delay`` Sekunden (Standard 1,0) und
  fragt den Zustand des WLED ab (``/json/state``). Ist das gewünschte Preset nicht aktiv, weil das
  Gerät zum Beispiel nach dem Start noch sein eigenes Start-Preset angewendet hat, sendet das Plugin
  es erneut, bis zu ``verify_retries`` Mal (Standard 3). Als aktiv gilt ein Preset, wenn es in
  ``ps`` steht oder, bei einer Playlist, in ``pl``. Bleibt es danach trotzdem anders, steht eine
  Fehlermeldung im Log, mit dem, was das Gerät meldet. Mit ``verify_delay: 0`` ist die Prüfung aus.
  Sie gilt nur für Presets, nicht für „aus".
* Jedes Gerät läuft in einem eigenen Thread, Wartezeiten addieren sich also nicht.
* Wird ein Wert ohne Zuordnung empfangen, schreibt das Plugin einen Hinweis ins Log und
  schaltet nichts.

Webinterface
============

Tab „WLED-Geräte"
    Alle konfigurierten Geräte mit Verbindung, Lichtstatus, aktivem Preset (bei Playlists
    zusätzlich das gerade spielende Preset), Gerätename und WLED-Version. Der Status wird
    alle 5 Sekunden direkt von den Geräten abgefragt.

Tab „Zuordnungen"
    Pro Item eine Tabelle mit einer Zeile je Szene und einer Spalte je Gerät. In den
    Zellen stehen Preset-Nummer und der Name aus der ``presets.json`` des Geräts. Das
    aktuell aktive Preset ist grün hinterlegt. Mit „Auslösen" lässt sich eine Szene von
    Hand testen.

Zuordnungen im Webinterface ändern
==================================

Im Tab „Zuordnungen" öffnet „Bearbeiten" pro Item einen Editor mit einer Zeile je Szene und
einer Spalte je Gerät. Dort lassen sich Szenen anlegen, ändern und entfernen, Presets pro
Gerät setzen (Nummer ab 1 oder ``aus``) und der Offset ändern. Ein leeres Feld bedeutet, dass
die Szene dieses Gerät nicht verändert.

* Die Änderungen gelten sofort, ein Neustart von SmartHomeNG ist nicht nötig.
* Sie werden in ``var/wled_presets/scenes.json`` gespeichert und überstehen einen Neustart.
* Für ein Item mit Änderungen aus dem Webinterface gilt die Datei, nicht mehr das Attribut
  ``wled_scenes``. Die Zuordnung der Item-Datei wird dabei ersetzt, nicht ergänzt. Neben dem
  Itemnamen zeigt ein Hinweis, woher die Zuordnung stammt („Webinterface" oder „Item-Datei").
* „Auf Item-Datei zurücksetzen" verwirft die Änderungen, danach gelten wieder die Werte des
  Items.
* **Geräte pro Item auswählen:** Im Editor wählt das Dropdown „Geräte für dieses Item" per Häkchen
  aus, welche WLED-Geräte ein Item überhaupt verwendet. Nur diese erscheinen als Spalten, im
  Editor und in der Übersicht. Das hält die Tabellen bei vielen Geräten übersichtlich. „Alle" und
  „Keine" setzen alle Häkchen, ab mehr als 8 Geräten gibt es ein Suchfeld. Wird ein Gerät
  abgewählt, das schon Werte hat, weist ein Hinweis darauf hin, dass sie beim Speichern entfallen.
  Ist für ein Item noch nie etwas gewählt worden, zeigt das Plugin die Geräte, die seine Szenen
  verwenden, und bei einem neuen Item ohne Szenen alle Geräte.
* Die Reihenfolge der Geräte ist überall gleich: erst die aus der ``plugin.yaml``, dann die im
  Webinterface angelegten, jeweils in der Reihenfolge ihres Eintrags.
* Beim Speichern prüft das Plugin die Eingaben: Jede Szene braucht eine eindeutige Nummer, ein
  bekanntes Gerät und mindestens eine Zuordnung. Fehler werden angezeigt, gespeichert wird
  dann nichts.
* Ein neues Item lässt sich im Webinterface nicht anlegen. SmartHomeNG meldet Items beim
  Start an das Plugin, deshalb braucht jedes Szenen-Item einmalig das Attribut
  ``wled_scene_item: true`` in der Item-Datei und einen Neustart. Danach läuft alles Weitere
  im Webinterface.

Rückmeldungen und Fehlersuche
-----------------------------

Alle Aktionen im Webinterface melden ihr Ergebnis als Meldung oben rechts auf der Seite:
grün bei Erfolg, rot bei einem Fehler. Rote Meldungen bleiben stehen, bis sie geschlossen
werden. Dazu gehören abgelehnte Eingaben und Fehler der Anfrage mit HTTP-Status. Es werden
bewusst keine Browser-Dialoge (``alert``, ``confirm``) verwendet, weil Browser diese in
eingebetteten Seiten blockieren können. Bestätigungen laufen über einen zweiten Klick auf den
Knopf. Abgelehnte Änderungen an Zuordnungen schreibt das Plugin zusätzlich als Warnung ins Log.

Speicherort
-----------

Alle im Webinterface gespeicherten Daten liegen im Ordner ``var/wled_presets/``:

* ``devices.json``: die im Webinterface angelegten Geräte (Name und IP-Adresse)
* ``scenes.json``: die im Webinterface geänderten Zuordnungen pro Item

Der Ordner wird beim ersten Speichern angelegt. Das Plugin schreibt jede Datei atomar, liest
sie danach zurück und meldet einen Fehler, falls der Inhalt nicht stimmt. Ein erfolgreiches
Speichern steht mit Pfad und Größe im Log. Im Tab „WLED-Geräte" zeigt der Abschnitt „Gespeicherte
Daten" Pfad, Größe und Inhalt beider Dateien an.

Dateien aus früheren Versionen (``var/wled_presets_devices.json`` und
``var/wled_presets_scenes.json``) übernimmt das Plugin beim Start automatisch in den neuen
Ordner. Die alten Dateien heißen danach ``*.json.old``.

Geräte suchen und benennen
==========================

Im Tab „WLED-Geräte" durchsucht „Netzwerk durchsuchen" das Subnetz nach WLED-Geräten
(ca. 5 bis 10 Sekunden). Pro Fund stehen IP-Adresse, der im WLED eingestellte Name, die
Version und die MAC-Adresse in der Liste. Ein Vorschlag für den Namen im Plugin wird aus dem
WLED-Namen gebildet und lässt sich vor dem Hinzufügen ändern.

* Gültige Namen: 1 bis 32 Zeichen aus Buchstaben, Ziffern, ``_`` und ``-``. Mit diesem Namen
  werden die Geräte in ``wled_scenes`` angesprochen.
* Im Webinterface angelegte Geräte lassen sich umbenennen und entfernen. Sie liegen in der
  Datei ``var/wled_presets/devices.json`` und bleiben nach einem Neustart erhalten.
* Geräte aus der ``plugin.yaml`` sind im Webinterface schreibgeschützt. Steht ein Name in
  beiden, gilt die ``plugin.yaml``.
* Beim Umbenennen werden Items nicht angepasst. Sie verwenden weiter den alten Namen im
  Attribut ``wled_scenes``, das Webinterface warnt dann bei den betroffenen Items und zeigt
  die Namen als „nicht konfiguriert" an. Ein Gerät mit genau diesem Namen behebt das, ein
  Neustart ist nicht nötig.
* Die Suche läuft nur in privaten Netzen und höchstens über 1024 Adressen. Ohne
  ``scan_network`` wird das /24-Netz der Netzwerkschnittstelle von SmartHomeNG durchsucht.
  Geräte in anderen Subnetzen oder VLANs findet die Suche nicht, dafür ``scan_network``
  setzen oder die Geräte in der ``plugin.yaml`` eintragen.

Hinweise
========

* Preset-Nummern gelten pro Gerät. Maßgeblich ist die ID in der ``presets.json`` des
  jeweiligen WLED.
* Das Plugin reagiert nur auf Änderungen, die nicht vom Plugin selbst stammen. Mit
  ``enforce_updates: true`` löst auch derselbe Wert erneut aus.
* Unquotiertes ``off`` oder ``no`` wandelt YAML in ``false`` um. Das Plugin erkennt das
  als „aus", sicherer ist ``aus``.
